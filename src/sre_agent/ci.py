"""CI state of a PR head commit: `build` + `smoke` results and the preview URL.

Data comes from the Actions API (`/actions/runs?head_sha=`), not the Checks API:
a fine-grained PAT cannot be granted Checks permission. Runs are identified by
workflow name (config `ci.build_workflow` / `ci.smoke_workflow`); when a name has
several runs for the sha (re-runs, redeploys) the latest by `created_at` wins.
The preview URL is the latest status of the latest deployment for the sha whose
environment starts with `ci.preview_environment_prefix`.

CiState rules, evaluated in this order:
1. red: build or smoke concluded with anything but success (failure, cancelled,
   timed_out, action_required, ...). Also red: the preview deployment ended in
   failure/error, because smoke can never run against it (an extension of the
   brief, so a dead preview is not reported as "pending" forever).
2. pending: build is missing or not completed; or smoke exists and is not
   completed; or the preview deployment exists but is not in a final state
   (no status yet, queued, pending, in_progress).
3. missing_smoke: build succeeded, the preview is ready (success) or there is no
   preview deployment at all, and no smoke run exists.
4. green: build and smoke both succeeded.

On red the failing job's steps give the failing step name and the job log
(`/actions/jobs/{id}/logs`, a redirect to plain text) gives the error lines:
lines containing `##[error]`, else the last lines; at most `max_error_lines`
lines of at most `max_error_line_chars` chars, timestamp prefix stripped.
Failures while fetching jobs or logs never raise: the state stays red and the
details stay empty, so a Telegram "CI failed" message is still sent.
"""

import logging
import re
from typing import Any, cast

from sre_agent.config import Ci
from sre_agent.github import GitHubClient, GitHubError
from sre_agent.models import CiState, CiStatus, JobConclusion

logger = logging.getLogger(__name__)

_FINAL_DEPLOYMENT_STATES = {"success", "failure", "error", "inactive"}
_FAILED_DEPLOYMENT_STATES = {"failure", "error"}
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z ?")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_ERROR_MARK = "##[error]"
# Conclusions GitHub can report that CiStatus does not model, mapped to the closest one.
_CONCLUSION_ALIASES = {"startup_failure": "failure", "stale": "cancelled"}
_KNOWN_CONCLUSIONS = {
    "success", "failure", "cancelled", "skipped", "timed_out", "neutral", "action_required",
}  # fmt: skip


def _conclusion(run: dict[str, Any] | None) -> JobConclusion | None:
    raw = run.get("conclusion") if run else None
    if raw is None:
        return None
    raw = _CONCLUSION_ALIASES.get(raw, raw)
    return cast(JobConclusion, raw if raw in _KNOWN_CONCLUSIONS else "failure")


def _latest(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    # ISO-8601 UTC strings sort chronologically; id breaks ties.
    return max(items, key=lambda i: (i["created_at"], i["id"]), default=None)


def _latest_run(runs: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    return _latest([r for r in runs if r.get("name") == name])


def _is_red(run: dict[str, Any] | None) -> bool:
    return run is not None and run["status"] == "completed" and run["conclusion"] != "success"


def _preview(
    client: GitHubClient, repo: str, head_sha: str, settings: Ci
) -> tuple[str | None, str | None]:
    """(latest status state, environment_url) of the latest preview deployment."""
    deployments = client.get_paged(f"/repos/{repo}/deployments", {"sha": head_sha})
    previews = [
        d for d in deployments if d["environment"].startswith(settings.preview_environment_prefix)
    ]
    deployment = _latest(previews)
    if deployment is None:
        return None, None
    statuses = client.get_paged(f"/repos/{repo}/deployments/{deployment['id']}/statuses")
    status = _latest(statuses)
    if status is None:
        return "pending", None  # created, nothing reported yet
    return status["state"], status.get("environment_url")


def _failure_details(
    client: GitHubClient, repo: str, run: dict[str, Any], settings: Ci
) -> tuple[str | None, tuple[str, ...]]:
    try:
        jobs = client.get_paged(f"/repos/{repo}/actions/runs/{run['id']}/jobs", items_key="jobs")
    except GitHubError as exc:
        logger.warning("could not list jobs for run %s: %s", run["id"], exc)
        return None, ()
    failed = next(
        (j for j in jobs if j.get("conclusion") not in (None, "success", "skipped")), None
    )
    if failed is None:
        return None, ()
    step = next(
        (s["name"] for s in failed.get("steps", []) if s.get("conclusion") == "failure"), None
    )
    try:
        log = client.get_text(f"/repos/{repo}/actions/jobs/{failed['id']}/logs")
    except GitHubError as exc:
        logger.warning("could not download log for job %s: %s", failed["id"], exc)
        return step, ()
    return step, _error_lines(log, settings)


def _error_lines(log: str, settings: Ci) -> tuple[str, ...]:
    lines = []
    for raw in log.lstrip("\ufeff").splitlines():
        line = _ANSI_RE.sub("", _TIMESTAMP_RE.sub("", raw)).rstrip()
        if line.strip():
            lines.append(line)
    errors = [ln.replace(_ERROR_MARK, "", 1) for ln in lines if _ERROR_MARK in ln]
    chosen = errors[: settings.max_error_lines] if errors else lines[-settings.max_error_lines :]
    return tuple(ln[: settings.max_error_line_chars] for ln in chosen)


def ci_status(
    client: GitHubClient, repo: str, head_sha: str, settings: Ci | None = None
) -> CiStatus:
    """CI state for `head_sha` of `repo` ("owner/name"); rules in the module docstring."""
    settings = settings or Ci()
    runs = client.get_paged(
        f"/repos/{repo}/actions/runs", {"head_sha": head_sha}, items_key="workflow_runs"
    )
    build = _latest_run(runs, settings.build_workflow)
    # The smoke workflow fires on every deployment_status event and skips its
    # job unless the event is a successful Preview deployment, so a skipped
    # smoke run means "did not run for this event", not a failure. Ignore those.
    smoke = _latest(
        [
            r
            for r in runs
            if r.get("name") == settings.smoke_workflow and r.get("conclusion") != "skipped"
        ]
    )
    preview_state, preview_url = _preview(client, repo, head_sha, settings)

    def status(state: CiState, step: str | None = None, lines: tuple[str, ...] = ()) -> CiStatus:
        return CiStatus(
            head_sha=head_sha,
            state=state,
            build=_conclusion(build),
            smoke=_conclusion(smoke),
            failing_step=step,
            error_lines=lines,
            preview_url=preview_url,
        )

    failed_run = next((r for r in (build, smoke) if _is_red(r)), None)
    if failed_run is not None:
        step, lines = _failure_details(client, repo, failed_run, settings)
        return status("red", step, lines)
    if preview_state in _FAILED_DEPLOYMENT_STATES:
        return status("red", "Preview deployment")

    preview_building = preview_state is not None and preview_state not in _FINAL_DEPLOYMENT_STATES
    if (
        build is None
        or build["status"] != "completed"
        or (smoke is not None and smoke["status"] != "completed")
        or preview_building
    ):
        return status("pending")
    if smoke is None:
        return status("missing_smoke")
    return status("green")
