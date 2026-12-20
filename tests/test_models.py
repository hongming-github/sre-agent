"""Unit tests for domain models, plus a guard that Literals match the schema CHECKs."""

import json
import re
import typing
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from sre_agent import models
from sre_agent.migrate import DEFAULT_DIR

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> dict[str, Any]:
    data = json.loads((FIXTURES / f"{name}.json").read_text())
    assert isinstance(data, dict)
    return data


def test_advisory_from_fixture() -> None:
    a = models.Advisory.model_validate(load("advisory"))
    assert a.cve_ids == ("CVE-2025-29927",)
    assert a.severity == "critical"


def test_advisory_rejects_bad_severity_and_extra_field() -> None:
    with pytest.raises(ValidationError):
        models.Advisory.model_validate({**load("advisory"), "severity": "urgent"})
    with pytest.raises(ValidationError):
        models.Advisory.model_validate({**load("advisory"), "surprise": 1})


def test_advisory_rejects_naive_datetime() -> None:
    with pytest.raises(ValidationError):
        models.Advisory.model_validate({**load("advisory"), "published_at": "2025-03-21T15:00:00"})


def test_models_are_frozen() -> None:
    a = models.Advisory.model_validate(load("advisory"))
    with pytest.raises(ValidationError):
        a.severity = "low"  # type: ignore[misc]


def test_security_pr_derives_severity_and_ids() -> None:
    pr = models.SecurityPR.model_validate(load("security_pr"))
    assert pr.severity == "critical"  # highest of low + critical
    assert pr.ghsa_ids == ("GHSA-aaaa-bbbb-cccc", "GHSA-f82v-jwr5-mffw")
    assert pr.cve_ids == ("CVE-2025-29927",)
    assert pr.scope == "runtime"
    assert pr.relationship == "direct"
    assert pr.advisory_published_at is not None
    assert pr.advisory_published_at.isoformat().startswith("2025-03-20")  # earliest


def test_security_pr_scope_runtime_wins_over_development() -> None:
    data = load("security_pr")
    data["advisories"] = [load("advisory_low_dev"), load("advisory")]
    pr = models.SecurityPR.model_validate(data)
    assert pr.scope == "runtime"
    assert pr.relationship == "direct"


def test_security_pr_dev_only_transitive() -> None:
    data = load("security_pr")
    data["advisories"] = [load("advisory_low_dev")]
    pr = models.SecurityPR.model_validate(data)
    assert (pr.scope, pr.relationship, pr.severity) == ("development", "transitive", "low")


def test_security_pr_needs_an_advisory() -> None:
    with pytest.raises(ValidationError):
        models.SecurityPR.model_validate({**load("security_pr"), "advisories": []})


def test_security_pr_rejects_bad_state_and_pr_number() -> None:
    with pytest.raises(ValidationError):
        models.SecurityPR.model_validate({**load("security_pr"), "state": "bogus"})
    with pytest.raises(ValidationError):
        models.SecurityPR.model_validate({**load("security_pr"), "pr_number": 0})


def test_ci_status_from_fixture_and_rejects_bad_state() -> None:
    ci = models.CiStatus.model_validate(load("ci_status"))
    assert ci.state == "red"
    assert ci.error_lines[0].startswith("Error")
    with pytest.raises(ValidationError):
        models.CiStatus.model_validate({**load("ci_status"), "state": "yellow"})


def test_ci_status_minimal_pending() -> None:
    ci = models.CiStatus(head_sha="abc", state="pending")
    assert ci.build is None and ci.error_lines == () and ci.preview_url is None


def test_explanation_from_fixture() -> None:
    e = models.Explanation.model_validate(load("explanation"))
    assert e.verdict == "exposed"
    assert e.evidence[0].path == "proxy.ts" and e.evidence[0].line == 12


def test_explanation_rejects_bad_verdict_and_line() -> None:
    with pytest.raises(ValidationError):
        models.Explanation.model_validate({**load("explanation"), "verdict": "safe"})
    bad = load("explanation")
    bad["evidence"][0]["line"] = 0
    with pytest.raises(ValidationError):
        models.Explanation.model_validate(bad)


def test_explanation_exposed_verdict_needs_evidence() -> None:
    # ADR 0005: a verdict must cite file and line. "unknown" may have none.
    with pytest.raises(ValidationError):
        models.Explanation.model_validate({**load("explanation"), "evidence": []})
    ok = models.Explanation.model_validate(
        {**load("explanation"), "verdict": "unknown", "evidence": [], "complete": False}
    )
    assert ok.complete is False


def test_llm_run_from_fixture() -> None:
    run = models.LLMRun.model_validate(load("llm_run"))
    assert str(run.cost_usd) == "0.0016"


def test_llm_run_explain_needs_pr_but_eval_does_not() -> None:
    data = load("llm_run")
    with pytest.raises(ValidationError):
        models.LLMRun.model_validate({**data, "security_pr_id": None})
    ok = models.LLMRun.model_validate({**data, "security_pr_id": None, "purpose": "eval"})
    assert ok.purpose == "eval"


def test_llm_run_rejects_negative_numbers() -> None:
    with pytest.raises(ValidationError):
        models.LLMRun.model_validate({**load("llm_run"), "input_tokens": -1})
    with pytest.raises(ValidationError):
        models.LLMRun.model_validate({**load("llm_run"), "cost_usd": "-0.1"})


def test_approval_record_from_fixture_and_rejects_bad_values() -> None:
    rec = models.ApprovalRecord.model_validate(load("approval"))
    assert rec.merge_result == "pending"
    with pytest.raises(ValidationError):
        models.ApprovalRecord.model_validate({**load("approval"), "decision": "maybe"})
    with pytest.raises(ValidationError):
        models.ApprovalRecord.model_validate({**load("approval"), "merge_result": "done"})


def test_deployment_from_fixture_and_rejects_bad_state() -> None:
    d = models.Deployment.model_validate(load("deployment"))
    assert d.state == "building"
    with pytest.raises(ValidationError):
        models.Deployment.model_validate({**load("deployment"), "state": "ready"})


# --- schema drift guard -------------------------------------------------

_LITERALS: dict[tuple[str, str], Any] = {
    ("security_prs", "severity"): models.Severity,
    ("security_prs", "scope"): models.Scope,
    ("security_prs", "relationship"): models.Relationship,
    ("security_prs", "state"): models.PRState,
    ("notifications", "kind"): models.NotificationKind,
    ("notifications", "ci_state"): models.CiState,
    ("llm_runs", "purpose"): models.Purpose,
    ("approvals", "decision"): models.Decision,
    ("approvals", "merge_result"): models.MergeResult,
    ("deployments", "state"): models.DeploymentState,
}


def _check_lists(sql: str) -> dict[tuple[str, str], set[str]]:
    found: dict[tuple[str, str], set[str]] = {}
    tables = re.split(r"create table sre\.(\w+)", sql)
    # split yields [preamble, name1, body1, name2, body2, ...]
    for name, body in zip(tables[1::2], tables[2::2], strict=True):
        for col, values in re.findall(r"check\s*\(\s*(\w+)\s+in\s*\(([^)]*)\)", body):
            found[(name, col)] = set(re.findall(r"'([^']*)'", values))
    return found


def test_literals_match_migration_check_constraints() -> None:
    sql = (DEFAULT_DIR / "0001_init.sql").read_text()
    checks = _check_lists(sql)
    # Every CHECK ... IN list must be covered by a Literal, and vice versa.
    assert set(checks) == set(_LITERALS)
    for key, literal in _LITERALS.items():
        assert set(typing.get_args(literal)) == checks[key], key


_UNSUPPORTED_SCHEMA_KEYWORDS = {
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "oneOf",
    "not",
    "$ref",
    "$defs",
}


def _walk(node: Any) -> Any:
    yield node
    if isinstance(node, dict):
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def test_explanation_schema_matches_the_pydantic_fields() -> None:
    schema = models.EXPLANATION_SCHEMA
    assert set(schema["properties"]) == set(models.Explanation.model_fields)
    assert set(schema["required"]) == set(schema["properties"])
    props = schema["properties"]
    assert set(props["verdict"]["enum"]) == set(typing.get_args(models.Verdict))
    assert set(props["upgrade_risk"]["enum"]) == set(typing.get_args(models.UpgradeRisk))
    item = props["evidence"]["items"]
    assert set(item["properties"]) == set(models.Evidence.model_fields)
    assert set(item["required"]) == set(item["properties"])


def test_explanation_schema_uses_only_supported_keywords() -> None:
    nodes = list(_walk(models.EXPLANATION_SCHEMA))
    assert not any(isinstance(n, dict) and _UNSUPPORTED_SCHEMA_KEYWORDS & n.keys() for n in nodes)
    objects = [n for n in nodes if isinstance(n, dict) and n.get("type") == "object"]
    assert len(objects) == 2
    assert all(o["additionalProperties"] is False for o in objects)
