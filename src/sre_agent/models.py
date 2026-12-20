"""Domain models shared by the collector, explainer, store and callback.

Literal values mirror the CHECK constraints in migrations/0001_init.sql
exactly; tests/test_models.py parses the migration and fails if they drift.
Timestamps are timezone-aware only: a naive datetime would be silently
interpreted in the database session's zone.
"""

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Severity = Literal["low", "medium", "high", "critical"]
Scope = Literal["runtime", "development"]
Relationship = Literal["direct", "transitive"]
PRState = Literal["open", "merged", "closed"]
NotificationKind = Literal["approval_request", "ci_failed", "fallback", "daily_failed", "heartbeat"]
CiState = Literal["green", "red", "pending", "missing_smoke"]
Purpose = Literal["explain", "eval"]
Decision = Literal["approve", "reject"]
MergeResult = Literal["pending", "merged", "refused", "failed"]
DeploymentState = Literal["building", "success", "failed"]

# Not in the database (llm_runs.verdict is free text "as emitted by the model"),
# so the explainer's output is the place that constrains it.
# exposed: the repo uses the vulnerable feature; not_exposed: it does not;
# unknown: the check was inconclusive (limit hit, nothing found either way).
Verdict = Literal["exposed", "not_exposed", "unknown"]
UpgradeRisk = Literal["low", "medium", "high", "unknown"]
# GitHub Actions job conclusions; None while the job has not finished or does not exist.
JobConclusion = Literal[
    "success", "failure", "cancelled", "skipped", "timed_out", "neutral", "action_required"
]

_SEVERITY_ORDER: dict[str, int] = {"low": 0, "medium": 1, "high": 2, "critical": 3}


class _Model(BaseModel):
    # Same stance as config.py: immutable values, and a misspelt field fails loudly.
    model_config = ConfigDict(frozen=True, extra="forbid")


class Advisory(_Model):
    ghsa_id: str = Field(min_length=1)
    cve_ids: tuple[str, ...] = ()
    severity: Severity
    summary: str
    description: str = ""
    vulnerable_range: str
    patched_version: str | None = None
    published_at: AwareDatetime | None = None
    # Optional: Dependabot does not always report them for a given alert.
    scope: Scope | None = None
    relationship: Relationship | None = None


class SecurityPR(_Model):
    repo: str = Field(pattern=r"^[^/\s]+/[^/\s]+$")  # 'owner/name'
    pr_number: Annotated[int, Field(gt=0)]
    head_sha: str = Field(min_length=1)
    package: str = Field(min_length=1)
    ecosystem: str = Field(min_length=1)
    from_version: str | None = None
    to_version: str | None = None
    pr_opened_at: AwareDatetime
    state: PRState = "open"
    advisories: tuple[Advisory, ...] = Field(min_length=1)

    @property
    def severity(self) -> Severity:
        """Highest severity among the advisories this PR fixes."""
        return max((a.severity for a in self.advisories), key=_SEVERITY_ORDER.__getitem__)

    @property
    def ghsa_ids(self) -> tuple[str, ...]:
        return _unique(a.ghsa_id for a in self.advisories)

    @property
    def cve_ids(self) -> tuple[str, ...]:
        return _unique(c for a in self.advisories for c in a.cve_ids)

    @property
    def scope(self) -> Scope | None:
        """'runtime' if any advisory affects runtime code (the worse case)."""
        scopes = {a.scope for a in self.advisories if a.scope}
        return "runtime" if "runtime" in scopes else ("development" if scopes else None)

    @property
    def relationship(self) -> Relationship | None:
        """'direct' if any advisory is on a direct dependency."""
        rels = {a.relationship for a in self.advisories if a.relationship}
        return "direct" if "direct" in rels else ("transitive" if rels else None)

    @property
    def advisory_published_at(self) -> datetime | None:
        """Earliest publication: the start of the advisory-to-fix clock."""
        dates = [a.published_at for a in self.advisories if a.published_at]
        return min(dates) if dates else None


def _unique(items: Iterable[str]) -> tuple[str, ...]:
    # dict keeps first-seen order; a set would make ids order nondeterministic.
    return tuple(dict.fromkeys(items))


class CiStatus(_Model):
    head_sha: str = Field(min_length=1)
    state: CiState
    build: JobConclusion | None = None
    smoke: JobConclusion | None = None
    failing_step: str | None = None
    error_lines: tuple[str, ...] = ()
    preview_url: str | None = None


class Evidence(_Model):
    path: str = Field(min_length=1)
    line: Annotated[int, Field(gt=0)]
    note: str = ""


class Explanation(_Model):
    summary: str
    verdict: Verdict
    evidence: tuple[Evidence, ...] = ()
    upgrade_risk: UpgradeRisk = "unknown"
    # False when a limit (tool calls, tokens) cut the check short.
    complete: bool

    @model_validator(mode="after")
    def _exposed_needs_evidence(self) -> Self:
        # ADR 0005: a claim of exposure must point at the code that makes it so.
        if self.verdict == "exposed" and not self.evidence:
            raise ValueError("verdict 'exposed' needs at least one evidence citation")
        return self


# Hand-written JSON schema for the model's final answer (structured outputs). Not
# generated from pydantic: that would emit constraints the API rejects (minimum,
# minLength, ...). Those limits stay enforced in code by Explanation after parsing.
# Keep it a constant: changing the output format invalidates the provider's prompt cache.
EXPLANATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "verdict": {"type": "string", "enum": ["exposed", "not_exposed", "unknown"]},
        "evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "line": {"type": "integer"},
                    "note": {"type": "string"},
                },
                "required": ["path", "line", "note"],
                "additionalProperties": False,
            },
        },
        "upgrade_risk": {"type": "string", "enum": ["low", "medium", "high", "unknown"]},
        "complete": {"type": "boolean"},
    },
    "required": ["summary", "verdict", "evidence", "upgrade_risk", "complete"],
    "additionalProperties": False,
}

_Count = Annotated[int, Field(ge=0)]


class LLMRun(_Model):
    """One row of sre.llm_runs (before insert: no id, created_at defaults in the db)."""

    security_pr_id: int | None = None
    eval_case: str | None = None
    head_sha: str | None = None
    purpose: Purpose
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    tool_calls: _Count = 0
    input_tokens: _Count = 0
    output_tokens: _Count = 0
    cache_read_tokens: _Count = 0
    cache_write_tokens: _Count = 0
    cost_usd: Annotated[Decimal, Field(ge=0)] = Decimal(0)
    verdict: str | None = None
    complete: bool
    fallback: bool = False
    fallback_reason: str | None = None
    duration_ms: _Count | None = None

    @model_validator(mode="after")
    def _explain_needs_pr(self) -> Self:
        # Mirrors the table CHECK so the error appears before a round trip.
        if self.purpose == "explain" and self.security_pr_id is None:
            raise ValueError("an explain run needs security_pr_id")
        return self


class StoredSecurityPR(_Model):
    """A row of sre.security_prs as read back (advisory details are not stored)."""

    id: int
    repo: str
    pr_number: int
    head_sha: str
    package: str
    ecosystem: str
    from_version: str | None
    to_version: str | None
    severity: Severity
    ghsa_ids: tuple[str, ...]
    cve_ids: tuple[str, ...]
    scope: Scope | None
    relationship: Relationship | None
    advisory_published_at: AwareDatetime | None
    pr_opened_at: AwareDatetime
    state: PRState
    first_seen_at: AwareDatetime
    updated_at: AwareDatetime
    merged_at: AwareDatetime | None
    closed_at: AwareDatetime | None


class NotificationRecord(_Model):
    id: int
    security_pr_id: int | None
    kind: NotificationKind
    head_sha: str | None
    ci_state: CiState | None
    telegram_message_id: int | None
    sent_at: AwareDatetime


class ApprovalRecord(_Model):
    id: int
    security_pr_id: int
    head_sha: str
    decision: Decision
    telegram_user_id: int
    decided_at: AwareDatetime
    merge_result: MergeResult
    refusal_reason: str | None = None
    merge_sha: str | None = None
    updated_at: AwareDatetime


class Deployment(_Model):
    id: int
    security_pr_id: int
    merge_sha: str
    vercel_deployment_id: str | None = None
    url: str | None = None
    state: DeploymentState
    created_at: AwareDatetime
    finished_at: AwareDatetime | None = None


class MergedPR(_Model):
    """An approval that ended in a merge, joined to its PR (deploy report, task 16)."""

    approval_id: int
    security_pr_id: int
    repo: str
    pr_number: int
    package: str
    to_version: str | None
    merge_sha: str
    merged_at: AwareDatetime  # approvals.updated_at, set when the merge result was recorded
