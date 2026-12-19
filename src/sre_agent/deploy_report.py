"""Production deploy report for PRs this agent merged (PRD criterion 9).

Flow: `plan_deploys` reads the merges of the last `deploy.lookback_hours` from
the store, looks each one up on GitHub and returns a plan (what to tell the
owner, what to write). The caller sends ONE message and only then calls
`record_deploys`, so a failed send leaves the deployments table untouched and
the same facts are reported on the next run.

State of a merge, from GitHub deployments for the merge SHA:
- only deployments in `deploy.production_environment` count (Vercel names it
  "Production"); the latest by created_at is used, and its latest status:
  success -> success; failure/error -> failed; anything else, no status yet, or
  no deployment yet -> building. An "inactive" status (superseded by a newer
  deployment) counts as success if the deployment had succeeded earlier.
- A merge whose stored state is already final (success/failed) is not reported
  again; "building" is re-checked and re-reported on every run in the lookback.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from sre_agent.config import Config
from sre_agent.formatter import DeployItem
from sre_agent.github import GitHubClient
from sre_agent.models import Deployment, DeploymentState, MergedPR
from sre_agent.retry import Retry


class DeployStore(Protocol):
    def merged_since(self, since: datetime) -> list[MergedPR]: ...

    def get_deployment(self, pr_id: int, merge_sha: str) -> Deployment | None: ...

    def upsert_deployment(
        self,
        pr_id: int,
        merge_sha: str,
        state: DeploymentState,
        vercel_deployment_id: str | None,
        url: str | None,
        finished_at: datetime | None,
    ) -> int: ...


class DeployCounts(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    success: int = 0
    failed: int = 0
    building: int = 0
    already_reported: int = 0

    @property
    def total_reported(self) -> int:
        return self.success + self.failed + self.building


@dataclass(frozen=True)
class DeployUpdate:
    pr_id: int
    merge_sha: str
    state: DeploymentState
    reference: str | None
    url: str | None


@dataclass(frozen=True)
class DeployPlan:
    items: tuple[DeployItem, ...]
    updates: tuple[DeployUpdate, ...]
    counts: DeployCounts


def _latest(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    return max(items, key=lambda i: (i["created_at"], i["id"]), default=None)


def _state(statuses: list[dict[str, Any]]) -> DeploymentState:
    latest = _latest(statuses)
    if latest is None:
        return "building"
    raw = latest["state"]
    if raw == "success":
        return "success"
    if raw in ("failure", "error"):
        return "failed"
    if raw == "inactive" and any(s["state"] == "success" for s in statuses):
        return "success"
    return "building"


def _lookup(
    client: GitHubClient, merged: MergedPR, config: Config, retry: Retry
) -> tuple[DeploymentState, str | None, str | None]:
    """(state, reference id, url) for one merge commit."""
    deployments = retry(
        lambda: client.get_paged(f"/repos/{merged.repo}/deployments", {"sha": merged.merge_sha})
    )
    production = [
        d for d in deployments if d.get("environment") == config.deploy.production_environment
    ]
    deployment = _latest(production)
    if deployment is None:
        return "building", None, None
    statuses = retry(
        lambda: client.get_paged(f"/repos/{merged.repo}/deployments/{deployment['id']}/statuses")
    )
    latest = _latest(statuses)
    url = (latest.get("environment_url") or latest.get("target_url")) if latest else None
    # The GitHub deployment id is the reference: Vercel's own id is not exposed here.
    return _state(statuses), str(deployment["id"]), url


def plan_deploys(
    client: GitHubClient, store: DeployStore, config: Config, now: datetime, retry: Retry
) -> DeployPlan:
    since = now - timedelta(hours=config.deploy.lookback_hours)
    items: list[DeployItem] = []
    updates: list[DeployUpdate] = []
    counts = {"success": 0, "failed": 0, "building": 0, "already_reported": 0}
    for merged in store.merged_since(since):
        existing = store.get_deployment(merged.security_pr_id, merged.merge_sha)
        if existing is not None and existing.state in ("success", "failed"):
            counts["already_reported"] += 1
            continue
        state, reference, url = _lookup(client, merged, config, retry)
        counts[state] += 1
        items.append(
            DeployItem(
                repo=merged.repo,
                pr_number=merged.pr_number,
                package=merged.package,
                to_version=merged.to_version,
                state=state,
                url=url,
            )
        )
        updates.append(DeployUpdate(merged.security_pr_id, merged.merge_sha, state, reference, url))
    return DeployPlan(tuple(items), tuple(updates), DeployCounts(**counts))


def record_deploys(store: DeployStore, plan: DeployPlan, now: datetime) -> None:
    """Write the plan. Call after the report message was sent."""
    for update in plan.updates:
        store.upsert_deployment(
            update.pr_id,
            update.merge_sha,
            update.state,
            update.reference,
            update.url,
            now if update.state in ("success", "failed") else None,
        )
