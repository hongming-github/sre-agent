from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from github_fakes import fake_client, json_ok
from sre_agent.config import Config, load_config
from sre_agent.deploy_report import DeployPlan, plan_deploys, record_deploys
from sre_agent.github import GitHubError
from sre_agent.models import Deployment, DeploymentState, MergedPR
from sre_agent.retry import make_retry

NOW = datetime(2026, 12, 21, 0, 0, tzinfo=UTC)
SHA = "c" * 40


def config() -> Config:
    from pathlib import Path

    return load_config(Path(__file__).resolve().parent.parent / "config.yaml")


def merged(pr_id: int = 1, sha: str = SHA, repo: str = "o/r", pr_number: int = 5) -> MergedPR:
    return MergedPR(
        approval_id=pr_id,
        security_pr_id=pr_id,
        repo=repo,
        pr_number=pr_number,
        package="next",
        to_version="16.5.2",
        merge_sha=sha,
        merged_at=NOW - timedelta(hours=20),
    )


def stored(state: DeploymentState, pr_id: int = 1, sha: str = SHA) -> Deployment:
    return Deployment(
        id=1,
        security_pr_id=pr_id,
        merge_sha=sha,
        state=state,
        created_at=NOW - timedelta(hours=10),
    )


class FakeStore:
    def __init__(
        self, merged_prs: list[MergedPR], existing: dict[tuple[int, str], Deployment] | None = None
    ) -> None:
        self.merged_prs = merged_prs
        self.existing = existing or {}
        self.since: list[datetime] = []
        self.upserts: list[dict[str, Any]] = []

    def merged_since(self, since: datetime) -> list[MergedPR]:
        self.since.append(since)
        return self.merged_prs

    def get_deployment(self, pr_id: int, merge_sha: str) -> Deployment | None:
        return self.existing.get((pr_id, merge_sha))

    def upsert_deployment(
        self,
        pr_id: int,
        merge_sha: str,
        state: DeploymentState,
        vercel_deployment_id: str | None,
        url: str | None,
        finished_at: datetime | None,
    ) -> int:
        self.upserts.append(
            {
                "pr_id": pr_id,
                "sha": merge_sha,
                "state": state,
                "ref": vercel_deployment_id,
                "url": url,
                "finished_at": finished_at,
            }
        )
        return len(self.upserts)


def deployment(
    dep_id: int, environment: str = "Production", created: str = "2026-12-20T01:00:00Z"
) -> dict[str, Any]:
    return {"id": dep_id, "sha": SHA, "environment": environment, "created_at": created}


def status(
    state: str, created: str = "2026-12-20T01:02:00Z", url: str | None = "https://site.test"
) -> dict[str, Any]:
    return {
        "id": int(created[-3:-1]) + len(state),
        "state": state,
        "environment_url": url,
        "target_url": "https://vercel.com/inspect/x",
        "created_at": created,
    }


def client_for(deployments: list[dict[str, Any]], statuses: dict[int, list[dict[str, Any]]]) -> Any:
    routes: dict[str, Any] = {"/repos/o/r/deployments": lambda _: json_ok(deployments)}
    for dep_id, items in statuses.items():
        routes[f"/repos/o/r/deployments/{dep_id}/statuses"] = lambda _, items=items: json_ok(items)
    return fake_client(routes)


def run(store: FakeStore, client: Any) -> DeployPlan:
    retry = make_retry(1, 1.0, lambda _: None)
    return plan_deploys(client, store, config(), NOW, retry)


def test_lookback_is_config_hours() -> None:
    store = FakeStore([])
    client, _ = client_for([], {})
    run(store, client)
    assert store.since == [NOW - timedelta(hours=config().deploy.lookback_hours)]


def test_success_reports_and_records_with_url_and_github_id() -> None:
    store = FakeStore([merged()])
    client, seen = client_for([deployment(90)], {90: [status("success")]})
    plan = run(store, client)
    assert plan.counts.success == 1
    assert [(i.state, i.url, i.package, i.to_version, i.pr_number) for i in plan.items] == [
        ("success", "https://site.test", "next", "16.5.2", 5)
    ]
    assert any(path.startswith("/repos/o/r/deployments?") and f"sha={SHA}" in path for path in seen)
    assert store.upserts == []  # nothing is written until the message was sent
    record_deploys(store, plan, NOW)
    assert store.upserts == [
        {
            "pr_id": 1,
            "sha": SHA,
            "state": "success",
            "ref": "90",
            "url": "https://site.test",
            "finished_at": NOW,
        }
    ]


def test_failure_and_error_map_to_failed() -> None:
    for raw in ("failure", "error"):
        store = FakeStore([merged()])
        client, _ = client_for([deployment(90)], {90: [status(raw)]})
        plan = run(store, client)
        assert plan.counts.failed == 1
        assert plan.items[0].state == "failed"
        record_deploys(store, plan, NOW)
        assert store.upserts[0]["state"] == "failed"
        assert store.upserts[0]["finished_at"] == NOW


@pytest.mark.parametrize("raw", ["in_progress", "queued", "pending"])
def test_unfinished_status_is_building_without_finished_at(raw: str) -> None:
    store = FakeStore([merged()])
    client, _ = client_for([deployment(90)], {90: [status(raw, url=None)]})
    plan = run(store, client)
    assert plan.counts.building == 1
    assert plan.items[0].state == "building"
    record_deploys(store, plan, NOW)
    assert store.upserts[0]["state"] == "building"
    assert store.upserts[0]["finished_at"] is None


def test_latest_status_wins() -> None:
    store = FakeStore([merged()])
    client, _ = client_for(
        [deployment(90)],
        {
            90: [
                status("in_progress", "2026-12-20T01:01:00Z"),
                status("success", "2026-12-20T01:03:00Z"),
            ]
        },
    )
    assert run(store, client).items[0].state == "success"


def test_no_deployment_yet_is_building_with_no_reference() -> None:
    store = FakeStore([merged()])
    client, _ = client_for([], {})
    plan = run(store, client)
    assert plan.items[0].state == "building"
    assert plan.items[0].url is None
    record_deploys(store, plan, NOW)
    assert store.upserts[0]["ref"] is None


def test_deployment_with_no_status_yet_is_building() -> None:
    store = FakeStore([merged()])
    client, _ = client_for([deployment(90)], {90: []})
    assert run(store, client).items[0].state == "building"


def test_only_the_production_environment_counts() -> None:
    store = FakeStore([merged()])
    client, _ = client_for(
        [deployment(91, "Preview", "2026-12-20T02:00:00Z"), deployment(90)],
        {90: [status("success")], 91: [status("failure")]},
    )
    assert run(store, client).items[0].state == "success"


def test_latest_production_deployment_wins() -> None:
    store = FakeStore([merged()])
    client, _ = client_for(
        [
            deployment(90, created="2026-12-20T01:00:00Z"),
            deployment(95, created="2026-12-20T03:00:00Z"),
        ],
        {90: [status("failure")], 95: [status("success")]},
    )
    assert run(store, client).items[0].state == "success"


def test_inactive_after_success_counts_as_success() -> None:
    store = FakeStore([merged()])
    client, _ = client_for(
        [deployment(90)],
        {
            90: [
                status("success", "2026-12-20T01:00:00Z"),
                status("inactive", "2026-12-20T05:00:00Z"),
            ]
        },
    )
    assert run(store, client).items[0].state == "success"


@pytest.mark.parametrize("final", ["success", "failed"])
def test_already_reported_final_state_is_skipped_without_github_calls(
    final: DeploymentState,
) -> None:
    store = FakeStore([merged()], {(1, SHA): stored(final)})
    client, seen = client_for([deployment(90)], {90: [status("success")]})
    plan = run(store, client)
    assert plan.items == ()
    assert plan.counts.already_reported == 1
    assert seen == []


def test_previously_building_is_checked_again() -> None:
    store = FakeStore([merged()], {(1, SHA): stored("building")})
    client, _ = client_for([deployment(90)], {90: [status("success")]})
    plan = run(store, client)
    assert plan.counts.success == 1 and plan.counts.already_reported == 0


def test_nothing_merged_gives_empty_plan() -> None:
    plan = run(FakeStore([]), client_for([], {})[0])
    assert plan.items == ()
    assert plan.counts.total_reported == 0


def test_github_failure_propagates_after_retries() -> None:
    store = FakeStore([merged()])
    calls = {"n": 0}

    def fail(_: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(502)

    client, _ = fake_client({"/repos/o/r/deployments": fail})
    sleeps: list[float] = []
    with pytest.raises(GitHubError):
        plan_deploys(client, store, config(), NOW, make_retry(3, 1.0, sleeps.append))
    assert calls["n"] == 3 and sleeps == [1.0, 2.0]
