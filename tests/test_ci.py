"""ci_status tests against fixtures shaped like the GitHub REST responses.

Shapes come from the official docs (checked 2026-12-19; the docs publish field
schemas, not sample bodies, so fixtures are built from those schemas and trimmed
to the fields the module reads):
- Workflow runs for a repo (head_sha filter): https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-repository
- Jobs for a run (steps[].name/conclusion): https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run
- Job logs (302 to a plain-text download): https://docs.github.com/en/rest/actions/workflow-jobs#download-job-logs-for-a-workflow-run
- Deployments (sha filter, environment): https://docs.github.com/en/rest/deployments/deployments#list-deployments
- Deployment statuses (state, environment_url): https://docs.github.com/en/rest/deployments/statuses#list-deployment-statuses
"""

import copy
from typing import Any

import httpx
import pytest

from github_fakes import FIXTURES, fake_client, json_ok, load
from sre_agent.ci import ci_status
from sre_agent.config import Ci
from sre_agent.github import GitHubClient

SHA = "0123456789abcdef0123456789abcdef01234567"
OK_URL = "https://o-r-git-dependabot-x.vercel.app"


def setup(
    runs: dict[str, Any] | None = None,
    deployments: list[Any] | None = None,
    statuses: dict[int, list[Any]] | None = None,
    jobs: dict[int, dict[str, Any]] | None = None,
    log: httpx.Response | None = None,
) -> tuple[GitHubClient, list[str]]:
    runs = load("actions_runs_green.json") if runs is None else runs
    deployments = load("deployments_preview.json") if deployments is None else deployments
    statuses = {901: load("deployment_statuses_success.json")} if statuses is None else statuses
    jobs = {5002: load("actions_jobs_smoke_failed.json")} if jobs is None else jobs
    log = (
        httpx.Response(200, text=(FIXTURES / "job_log_failed.txt").read_text("utf-8"))
        if log is None
        else log
    )
    routes: dict[str, Any] = {
        "/repos/o/r/actions/runs": lambda _: json_ok(runs),
        "/repos/o/r/deployments": lambda _: json_ok(deployments),
        "/repos/o/r/actions/jobs/6001/logs": lambda _: log,
    }
    for dep_id, items in statuses.items():
        routes[f"/repos/o/r/deployments/{dep_id}/statuses"] = lambda _, i=items: json_ok(i)
    for run_id, body in jobs.items():
        routes[f"/repos/o/r/actions/runs/{run_id}/jobs"] = lambda _, b=body: json_ok(b)
    return fake_client(routes)


def with_run(runs: dict[str, Any], name: str, **changes: Any) -> dict[str, Any]:
    out = copy.deepcopy(runs)
    for r in out["workflow_runs"]:
        if r["name"] == name:
            r.update(changes)
    return out


def without_run(runs: dict[str, Any], name: str) -> dict[str, Any]:
    out = copy.deepcopy(runs)
    out["workflow_runs"] = [r for r in out["workflow_runs"] if r["name"] != name]
    return out


def check(client: GitHubClient, settings: Ci | None = None) -> Any:
    return ci_status(client, "o/r", SHA, settings or Ci())


def test_green() -> None:
    client, seen = setup()
    status = check(client)
    assert status.state == "green"
    assert (status.build, status.smoke) == ("success", "success")
    assert status.preview_url == OK_URL
    assert status.head_sha == SHA
    assert status.failing_step is None and status.error_lines == ()
    # Actions runs filtered by sha; the Checks API is never used (PAT cannot get it).
    assert any(s.startswith("/repos/o/r/actions/runs?") and f"head_sha={SHA}" in s for s in seen)
    assert not any("check-runs" in s or "check-suites" in s for s in seen)


def test_preview_deployment_is_the_preview_environment_not_production() -> None:
    client, seen = setup(statuses={901: load("deployment_statuses_success.json")})
    check(client)
    assert any("/deployments/901/statuses" in s for s in seen)
    assert not any("/deployments/902/statuses" in s for s in seen)  # Production


def test_red_smoke_extracts_failing_step_and_error_lines() -> None:
    runs = with_run(load("actions_runs_green.json"), "smoke", conclusion="failure")
    client, _ = setup(runs=runs)
    status = check(client)
    assert status.state == "red"
    assert (status.build, status.smoke) == ("success", "failure")
    assert status.failing_step == "Run smoke tests"
    assert status.error_lines == (
        "Error: expected text 'Welcome' not found",
        "    at pages.spec.ts:12",
        "Process completed with exit code 1.",
    )
    assert status.preview_url == OK_URL


def test_red_build_uses_the_build_run_jobs() -> None:
    runs = with_run(load("actions_runs_green.json"), "build", conclusion="failure")
    jobs = copy.deepcopy(load("actions_jobs_smoke_failed.json"))
    jobs["jobs"][0].update(run_id=5001, name="build")
    jobs["jobs"][0]["steps"][2]["name"] = "Build"
    client, _ = setup(runs=runs, jobs={5001: jobs})
    status = check(client)
    assert status.state == "red"
    assert status.failing_step == "Build"
    assert status.build == "failure"


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "action_required"])
def test_red_conclusions(conclusion: str) -> None:
    runs = with_run(load("actions_runs_green.json"), "smoke", conclusion=conclusion)
    client, _ = setup(runs=runs)
    status = check(client)
    assert status.state == "red"
    assert status.smoke == conclusion


def test_error_lines_fall_back_to_last_lines_without_error_markers() -> None:
    log = "\n".join(f"2026-12-19T01:06:0{i}.0000000Z line {i}" for i in range(8)) + "\n"
    runs = with_run(load("actions_runs_green.json"), "smoke", conclusion="failure")
    client, _ = setup(runs=runs, log=httpx.Response(200, text=log))
    assert check(client, Ci(max_error_lines=3)).error_lines == ("line 5", "line 6", "line 7")


def test_error_lines_are_limited_in_count_and_length() -> None:
    log = "".join(f"2026-12-19T01:06:00.0000000Z ##[error]{'x' * 50} {i}\n" for i in range(10))
    runs = with_run(load("actions_runs_green.json"), "smoke", conclusion="failure")
    client, _ = setup(runs=runs, log=httpx.Response(200, text=log))
    lines = check(client, Ci(max_error_lines=2, max_error_line_chars=20)).error_lines
    assert lines == ("x" * 20, "x" * 20)  # the first N, each cut to M chars


def test_log_download_failure_still_red_with_no_error_lines() -> None:
    runs = with_run(load("actions_runs_green.json"), "smoke", conclusion="failure")
    client, _ = setup(runs=runs, log=httpx.Response(410))
    status = check(client)
    assert status.state == "red"
    assert status.failing_step == "Run smoke tests"
    assert status.error_lines == ()


def test_jobs_lookup_failure_still_red() -> None:
    runs = with_run(load("actions_runs_green.json"), "smoke", conclusion="failure")
    client, _ = setup(runs=runs, jobs={})  # route missing -> 599
    status = check(client)
    assert status.state == "red"
    assert status.failing_step is None and status.error_lines == ()


def test_pending_when_build_still_running() -> None:
    runs = with_run(load("actions_runs_green.json"), "build", status="in_progress", conclusion=None)
    client, _ = setup(runs=runs)
    status = check(client)
    assert status.state == "pending"
    assert status.build is None


def test_pending_when_build_missing() -> None:
    client, _ = setup(runs=without_run(load("actions_runs_green.json"), "build"))
    assert check(client).state == "pending"


def test_pending_when_smoke_in_progress() -> None:
    runs = with_run(load("actions_runs_green.json"), "smoke", status="in_progress", conclusion=None)
    client, _ = setup(runs=runs)
    status = check(client)
    assert status.state == "pending"
    assert status.smoke is None


def test_pending_when_preview_deployment_still_building() -> None:
    client, _ = setup(statuses={901: load("deployment_statuses_building.json")})
    status = check(client)
    assert status.state == "pending"
    assert status.preview_url is None


def test_pending_when_preview_deployment_has_no_status_yet() -> None:
    client, _ = setup(statuses={901: []})
    assert check(client).state == "pending"


def test_missing_smoke_when_build_green_and_preview_ready() -> None:
    client, _ = setup(runs=without_run(load("actions_runs_green.json"), "smoke"))
    status = check(client)
    assert status.state == "missing_smoke"
    assert status.smoke is None
    assert status.preview_url == OK_URL


def test_missing_smoke_when_there_is_no_preview_deployment_at_all() -> None:
    client, _ = setup(runs=without_run(load("actions_runs_green.json"), "smoke"), deployments=[])
    status = check(client)
    assert status.state == "missing_smoke"
    assert status.preview_url is None


def test_pending_beats_missing_smoke_while_preview_is_building() -> None:
    client, _ = setup(
        runs=without_run(load("actions_runs_green.json"), "smoke"),
        statuses={901: load("deployment_statuses_building.json")},
    )
    assert check(client).state == "pending"


def test_failed_preview_deployment_is_red() -> None:
    # Documented extension: smoke can never run against a failed preview.
    failed = copy.deepcopy(load("deployment_statuses_success.json"))
    failed[0]["state"] = "failure"
    failed[0]["environment_url"] = None
    client, _ = setup(
        runs=without_run(load("actions_runs_green.json"), "smoke"), statuses={901: failed}
    )
    status = check(client)
    assert status.state == "red"
    assert status.failing_step == "Preview deployment"


def test_rerun_latest_run_wins_old_failure_ignored() -> None:
    runs = load("actions_runs_green.json")
    old = copy.deepcopy(runs["workflow_runs"][0])
    old.update(id=4999, conclusion="failure", created_at="2026-12-19T00:30:00Z")
    runs["workflow_runs"].insert(0, old)  # listed first on purpose: order must not matter
    client, _ = setup(runs=runs)
    status = check(client)
    assert status.state == "green"
    assert status.smoke == "success"


def test_rerun_latest_run_wins_new_failure_beats_old_success() -> None:
    runs = with_run(load("actions_runs_green.json"), "smoke", conclusion="failure")
    old = copy.deepcopy(runs["workflow_runs"][0])
    old.update(id=4999, conclusion="success", created_at="2026-12-19T00:30:00Z")
    runs["workflow_runs"].append(old)
    client, _ = setup(runs=runs)
    assert check(client).state == "red"


def test_latest_preview_deployment_and_latest_status_win() -> None:
    deployments = load("deployments_preview.json")
    older = copy.deepcopy(deployments[1])
    older.update(id=900, created_at="2026-12-19T00:00:00Z")
    old_failed = [dict(load("deployment_statuses_success.json")[0], state="failure")]
    client, _ = setup(
        deployments=[older, *deployments],
        statuses={901: list(reversed(load("deployment_statuses_success.json"))), 900: old_failed},
    )
    status = check(client)
    assert status.state == "green"
    assert status.preview_url == OK_URL


def test_workflow_names_come_from_settings() -> None:
    runs = load("actions_runs_green.json")
    for r in runs["workflow_runs"]:
        r["name"] = {"build": "ci-build", "smoke": "ci-smoke"}[r["name"]]
    client, _ = setup(runs=runs)
    assert check(client, Ci(build_workflow="ci-build", smoke_workflow="ci-smoke")).state == "green"
    assert check(client).state == "pending"  # default names find no build run


def test_later_skipped_smoke_run_does_not_hide_the_real_one() -> None:
    # smoke fires on every deployment_status event and skips its job unless it
    # is a successful Preview; a later skipped run must not turn the PR red.
    runs = load("actions_runs_green.json")
    smoke = next(r for r in runs["workflow_runs"] if r["name"] == "smoke")
    skipped = copy.deepcopy(smoke)
    skipped.update(id=smoke["id"] + 100, conclusion="skipped", created_at="2099-01-01T00:00:00Z")
    runs["workflow_runs"].append(skipped)
    client, _ = setup(runs=runs)
    status = check(client)
    assert status.state == "green"
    assert status.smoke == "success"


def test_only_skipped_smoke_runs_count_as_missing_smoke() -> None:
    runs = with_run(load("actions_runs_green.json"), "smoke", conclusion="skipped")
    client, _ = setup(runs=runs)
    assert check(client).state == "missing_smoke"
