"""Collector tests against fixtures shaped like the GitHub REST responses.

Shapes come from the official docs (checked 2026-12-19; the docs publish field
schemas, not sample bodies, so fixtures are built from those schemas and trimmed
to the fields the collector reads):
- Dependabot alerts: https://docs.github.com/en/rest/dependabot/alerts
  (dependency.scope: development|runtime|null; dependency.relationship:
  unknown|direct|transitive|inconclusive|null; security_advisory.severity:
  low|medium|high|critical; security_vulnerability.first_patched_version.identifier)
- Pull requests: https://docs.github.com/en/rest/pulls/pulls
- Pagination: https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api
"""

import copy
import logging
from typing import Any

import httpx
import pytest

from github_fakes import fake_client, json_ok, load
from sre_agent.collector import collect, collect_repo, parse_dependabot_title, semver_le
from sre_agent.config import RepoRef
from sre_agent.github import GitHubClient, GitHubError

REPO = RepoRef(owner="o", name="r")
PAGE2_URL = "https://api.github.com/repos/o/r/pulls?state=open&per_page=100&page=2"


def client_for(
    pulls1: list[Any] | None = None,
    pulls2: list[Any] | None = None,
    alerts: list[Any] | None = None,
) -> tuple[GitHubClient, list[str]]:
    p1 = load("pulls_page1.json") if pulls1 is None else pulls1
    p2 = load("pulls_page2.json") if pulls2 is None else pulls2
    a = load("dependabot_alerts.json") if alerts is None else alerts

    def pulls(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return json_ok(p2)
        return json_ok(p1, link_next=PAGE2_URL)

    return fake_client(
        {
            "/repos/o/r/pulls": pulls,
            "/repos/o/r/dependabot/alerts": lambda _: json_ok(a),
        }
    )


def by_number(result: Any) -> dict[int, Any]:
    return {pr.pr_number: pr for pr in result.matched}


def test_single_alert_pr_maps_all_fields() -> None:
    client, _ = client_for()
    pr = by_number(collect_repo(client, REPO))[11]
    assert pr.repo == "o/r"
    assert (pr.package, pr.ecosystem) == ("next", "npm")
    assert (pr.from_version, pr.to_version) == ("16.5.1", "16.5.2")
    assert pr.head_sha == f"{11:040x}"
    assert pr.pr_opened_at.isoformat() == "2026-12-11T01:00:00+00:00"
    assert pr.state == "open"
    (adv,) = pr.advisories
    assert adv.ghsa_id == "GHSA-aaaa-aaaa-aaaa"
    assert adv.cve_ids == ("CVE-2026-0001",)  # cve_id and the identifiers entry deduplicated
    assert adv.severity == "high"
    assert adv.vulnerable_range == "< 16.5.2"
    assert adv.patched_version == "16.5.2"
    assert adv.description == "d"
    assert (adv.scope, adv.relationship) == ("runtime", "direct")
    assert adv.published_at is not None


def test_missing_or_null_description_becomes_empty() -> None:
    alerts = load("dependabot_alerts.json")
    del alerts[0]["security_advisory"]["description"]
    alerts[1]["security_advisory"]["description"] = None
    client, _ = client_for(alerts=alerts)
    by = by_number(collect_repo(client, REPO))
    assert by[11].advisories[0].description == ""
    assert all(isinstance(a.description, str) for pr in by.values() for a in pr.advisories)


def test_pr_fixing_two_alerts_collects_both_and_takes_worst_severity() -> None:
    client, _ = client_for()
    pr = by_number(collect_repo(client, REPO))[13]
    assert pr.ghsa_ids == ("GHSA-bbbb-bbbb-bbbb", "GHSA-cccc-cccc-cccc")
    assert pr.severity == "critical"
    assert pr.cve_ids == ("CVE-2026-0002",)  # the second advisory has no CVE
    # relationship "unknown" on one alert maps to None, so the other one decides.
    assert pr.relationship == "transitive"
    assert pr.scope == "runtime"


def test_dev_only_dependency_has_development_scope() -> None:
    client, _ = client_for()
    pr = by_number(collect_repo(client, REPO))[14]
    assert pr.scope == "development"
    assert pr.severity == "low"


def test_unknown_or_missing_scope_and_relationship_become_none() -> None:
    client, _ = client_for()
    (adv,) = by_number(collect_repo(client, REPO))[16].advisories
    assert adv.scope is None and adv.relationship is None
    adv3 = by_number(collect_repo(client, REPO))[13].advisories[1]
    assert adv3.relationship is None  # "unknown" in the fixture


def test_pr_without_matching_alert_is_skipped_with_one_log_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _ = client_for()
    with caplog.at_level(logging.INFO, logger="sre_agent.collector"):
        result = collect_repo(client, REPO)
    assert 15 not in by_number(result)
    skipped = {s.pr_number: s for s in result.skipped}
    assert skipped[15].reason == "no_matching_alert"
    lines = [r.getMessage() for r in caplog.records if "pr=15" in r.getMessage()]
    assert len(lines) == 1
    assert "repo=o/r" in lines[0] and "reason=no_matching_alert" in lines[0]


def test_non_dependabot_pr_is_ignored_entirely() -> None:
    client, _ = client_for()
    result = collect_repo(client, REPO)
    assert 12 not in by_number(result)
    assert 12 not in {s.pr_number for s in result.skipped}
    assert result.open_dependabot_prs == 6  # 11, 13, 14, 15, 16, 17


def test_scoped_package_name() -> None:
    client, _ = client_for()
    pr = by_number(collect_repo(client, REPO))[16]
    assert pr.package == "@next/env"
    assert (pr.from_version, pr.to_version) == ("16.5.1", "16.5.2")


def test_pr_in_subdirectory_only_matches_alerts_under_that_manifest() -> None:
    client, _ = client_for()
    pr = by_number(collect_repo(client, REPO))[17]
    assert pr.ghsa_ids == ("GHSA-ffff-ffff-ffff",)  # not the root-level GHSA-gggg alert


def test_pagination_across_two_pages_collects_everything() -> None:
    client, seen = client_for()
    result = collect_repo(client, REPO)
    assert sorted(by_number(result)) == [11, 13, 14, 16, 17]
    assert sum("/pulls" in s for s in seen) == 2
    assert any("state=open" in s for s in seen if "/dependabot/alerts" in s)


def test_alert_patched_after_pr_version_does_not_match() -> None:
    alerts = load("dependabot_alerts.json")
    alerts[0] = copy.deepcopy(alerts[0])
    alerts[0]["security_vulnerability"]["first_patched_version"]["identifier"] = "16.6.0"
    client, _ = client_for(alerts=alerts)
    result = collect_repo(client, REPO)
    assert 11 not in by_number(result)
    assert {s.pr_number: s.reason for s in result.skipped}[11] == "no_matching_alert"


def test_unparseable_version_does_not_filter() -> None:
    alerts = load("dependabot_alerts.json")
    alerts[0]["security_vulnerability"]["first_patched_version"]["identifier"] = "2024-03-weird"
    client, _ = client_for(alerts=alerts)
    assert 11 in by_number(collect_repo(client, REPO))


def test_alert_without_patch_still_matches_by_package_and_ghsa() -> None:
    alerts = load("dependabot_alerts.json")
    alerts[0]["security_vulnerability"]["first_patched_version"] = None
    client, _ = client_for(alerts=alerts)
    (adv,) = by_number(collect_repo(client, REPO))[11].advisories
    assert adv.patched_version is None


def test_pr_without_ghsa_in_body_matches_on_package_alone() -> None:
    p1 = load("pulls_page1.json")
    p1[0]["body"] = None
    client, _ = client_for(pulls1=p1)
    assert by_number(collect_repo(client, REPO))[11].ghsa_ids == ("GHSA-aaaa-aaaa-aaaa",)


def test_unrelated_ghsa_in_body_falls_back_to_package_match() -> None:
    # Dependabot bodies carry upstream release notes, which can cite advisories that are
    # not alerts here (seen live on the sandbox axios PR, task 22). Such ids must not
    # filter out the alerts the PR does fix.
    p1 = load("pulls_page1.json")
    p1[0]["body"] = "Release notes: see GHSA-zzzz-zzzz-zzzz"  # not an alert of `next`
    client, _ = client_for(pulls1=p1)
    assert by_number(collect_repo(client, REPO))[11].ghsa_ids == ("GHSA-aaaa-aaaa-aaaa",)


def test_ghsa_in_body_narrows_when_it_matches_an_alert() -> None:
    p1 = load("pulls_page1.json")
    p1[0]["body"] = "Fixes GHSA-aaaa-aaaa-aaaa; upstream notes mention GHSA-zzzz-zzzz-zzzz"
    client, _ = client_for(pulls1=p1)
    assert by_number(collect_repo(client, REPO))[11].ghsa_ids == ("GHSA-aaaa-aaaa-aaaa",)


def test_group_pr_title_is_skipped_as_unparseable() -> None:
    p1 = load("pulls_page1.json")
    p1[0]["title"] = "Bump the npm_and_yarn group across 1 directory with 2 updates"
    client, _ = client_for(pulls1=p1)
    result = collect_repo(client, REPO)
    assert {s.pr_number: s.reason for s in result.skipped}[11] == "title_unparseable"


def test_collect_keeps_config_order() -> None:
    client, _ = fake_client_two_repos()
    results = collect(client, [RepoRef(owner="o", name="b"), RepoRef(owner="o", name="a")])
    assert [r.repo for r in results] == ["o/b", "o/a"]


def fake_client_two_repos() -> tuple[GitHubClient, list[str]]:
    empty = lambda _: json_ok([])  # noqa: E731
    return fake_client(
        {
            "/repos/o/a/pulls": empty,
            "/repos/o/a/dependabot/alerts": empty,
            "/repos/o/b/pulls": empty,
            "/repos/o/b/dependabot/alerts": empty,
        }
    )


def test_github_error_propagates() -> None:
    client, _ = fake_client(
        {
            "/repos/o/r/pulls": lambda _: json_ok([]),
            "/repos/o/r/dependabot/alerts": lambda _: httpx.Response(403),
        }
    )
    with pytest.raises(GitHubError) as exc:
        collect_repo(client, REPO)
    assert exc.value.status == 403


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Bump next from 16.5.1 to 16.5.2", ("next", "16.5.1", "16.5.2", None)),
        ("Bump x from 1.0.0 to 1.0.1 in /app", ("x", "1.0.0", "1.0.1", "/app")),
        ("build(deps): bump @next/env from 1.0.0 to 1.0.1", ("@next/env", "1.0.0", "1.0.1", None)),
        ("chore(deps-dev): Bump y from 0.1.0 to 0.2.0 in /a/b", ("y", "0.1.0", "0.2.0", "/a/b")),
        ("Bump the group with 2 updates", None),
        ("Update README", None),
    ],
)
def test_parse_dependabot_title(
    title: str, expected: tuple[str, str, str, str | None] | None
) -> None:
    parsed = parse_dependabot_title(title)
    if expected is None:
        assert parsed is None
    else:
        assert parsed is not None
        assert (
            parsed.package,
            parsed.from_version,
            parsed.to_version,
            parsed.directory,
        ) == expected


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("1.2.3", "1.2.3", True),
        ("1.2.3", "1.2.4", True),
        ("1.10.0", "1.9.0", False),
        ("16.5.2", "16.5.1", False),
        ("v1.0.0", "1.0.0", True),
        ("1.0.0-rc.1", "1.0.0", True),
        ("1.0.0", "1.0.0-rc.1", False),
        ("1.0.0-alpha", "1.0.0-beta", True),
        ("1.0.0-rc.2", "1.0.0-rc.10", True),
        ("2.0", "2.0.1", True),
        ("garbage", "1.0.0", None),
    ],
)
def test_semver_le(a: str, b: str, expected: bool | None) -> None:
    assert semver_le(a, b) is expected
