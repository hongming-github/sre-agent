"""The daily run (PRD criteria 3 to 6, 9; plan tasks 15 to 17).

Per repo: collect Dependabot security PRs, upsert them, look up CI, decide
whether anything changed since the last message, explain (this costs money, so
only when a message will be sent), send one Telegram message and record it
after the send succeeded. Then the deploy report, then the heartbeat
(config `heartbeat_weekdays`), only when nothing else was sent.

Per PR the rules are, in order:
1. CI pending: skip today (no message, no record); a later run reports the
   final state instead of a "pending" message followed by a green one.
2. `should_notify` says unchanged: skip, no LLM call.
3. Explain (any exception means fallback), format, send, record. Kind: red CI
   "ci_failed"; no explanation or a fallback "fallback"; else "approval_request".

Failure handling: GitHub calls are retried with backoff (config `daily`).
A database that cannot be reached stops the run before anything is sent except
one "daily run failed" message. GitHub still failing for a repo, a Telegram send
failing and the deploy lookup failing are recorded as failure stages; the run
finishes what it can, then sends exactly one `format_daily_failed` message
(best effort) and `main` exits 1. Nothing else is recorded for a failed run.

Privacy: this repo's Actions logs are public, so `DailyReport`, the job summary,
logs and stdout carry counts, cost and stage names only. Never repo code,
summaries, paths, PR titles, advisory text or error messages. Which repo failed
with which HTTP status goes to the private Telegram message only.
"""

import logging
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from sre_agent.ci import ci_status
from sre_agent.collector import collect_repo
from sre_agent.config import Config, RepoRef, load_config
from sre_agent.deploy_report import DeployCounts, DeployStore, plan_deploys, record_deploys
from sre_agent.explainer import ExplainResult, LLMRunRecorder, ToolDispatcher, explain
from sre_agent.formatter import (
    TelegramMessage,
    format_daily_failed,
    format_deploy_report,
    format_heartbeat,
    format_security_pr,
)
from sre_agent.github import GitHubClient, GitHubError
from sre_agent.llm import LLMClient, make_llm_client
from sre_agent.models import NotificationKind, SecurityPR
from sre_agent.notify import NotificationSink, should_notify
from sre_agent.retry import Retry, make_retry
from sre_agent.store import Store, StoreError
from sre_agent.telegram import TelegramClient, TelegramError
from sre_agent.tools import RepoTools

log = logging.getLogger(__name__)

SINGAPORE = ZoneInfo("Asia/Singapore")
_WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
# Cron day-of-week field: 0 and 7 are Sunday.
_CRON_DOW = {
    "0": "SUN",
    "1": "MON",
    "2": "TUE",
    "3": "WED",
    "4": "THU",
    "5": "FRI",
    "6": "SAT",
    "7": "SUN",
}


def _is_heartbeat_run(config: Config, today: date, schedule: str | None) -> bool:
    """The cron that fired decides, so a run GitHub starts hours late keeps its day.

    Without a readable single-day cron (manual dispatch, or a range such as 1-5)
    the Singapore date the run started on decides.
    """
    fields = (schedule or "").split()
    weekday = _CRON_DOW.get(fields[4]) if len(fields) == 5 else None
    if weekday is None:
        weekday = _WEEKDAYS[today.weekday()]
    return weekday in config.schedule.heartbeat_weekdays


class DailyStore(NotificationSink, DeployStore, LLMRunRecorder, Protocol):
    def upsert_security_pr(self, pr: SecurityPR) -> int: ...

    def close(self) -> None: ...


class TelegramSender(Protocol):
    def send_message(self, chat_id: int | str, payload: dict[str, Any]) -> int: ...


@dataclass(frozen=True)
class DailyDeps:
    github: GitHubClient
    # Called once, first thing: an unreachable database must stop the run before
    # any notification (PRD failure modes).
    connect_store: Callable[[], DailyStore]
    telegram: TelegramSender
    chat_id: int | str
    # Lazy: a quiet day needs no LLM credentials and costs nothing.
    make_llm: Callable[[], LLMClient]
    make_tools: Callable[[RepoRef, str], ToolDispatcher]
    now: Callable[[], datetime]
    sleep: Callable[[float], None]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RepoReport(_Model):
    index: int
    repo: str  # owner/name, public in config.yaml
    open_prs: int = 0
    matched: int = 0
    skipped: int = 0
    notified: int = 0
    skipped_unchanged: int = 0
    pending: int = 0


class DailyReport(_Model):
    """Counts only: no repo code, summaries, paths, titles or error text."""

    repos: tuple[RepoReport, ...]
    cost_usd: Decimal
    fallbacks: int
    deploys: DeployCounts
    heartbeat_sent: bool
    messages_sent: int
    failures: tuple[str, ...]  # stage names: database, github, telegram, deploy_report, unexpected

    @property
    def ok(self) -> bool:
        return not self.failures


class _TelegramFailedError(Exception):
    """Internal: a send failed; the run stops processing and reports it."""


class _Tally:
    def __init__(self, config: Config) -> None:
        self.repos = [
            RepoReport(index=i, repo=f"{r.owner}/{r.name}") for i, r in enumerate(config.repos)
        ]
        self.cost = Decimal(0)
        self.fallbacks = 0
        self.deploys = DeployCounts()
        self.heartbeat = False
        self.sent = 0
        self.failures: list[str] = []
        # (repo or step, HTTP status): for the private Telegram message only, never logged.
        self.github_errors: list[tuple[str, int]] = []
        self.other_repos_done = 0

    def bump(self, index: int, **add: int) -> None:
        current = self.repos[index]
        self.repos[index] = current.model_copy(
            update={k: getattr(current, k) + v for k, v in add.items()}
        )

    def fail(self, stage: str) -> None:
        if stage not in self.failures:
            self.failures.append(stage)

    def fail_github(self, stage: str, name: str, status: int) -> None:
        self.fail(stage)
        if (name, status) not in self.github_errors:
            self.github_errors.append((name, status))

    def report(self) -> DailyReport:
        return DailyReport(
            repos=tuple(self.repos),
            cost_usd=self.cost,
            fallbacks=self.fallbacks,
            deploys=self.deploys,
            heartbeat_sent=self.heartbeat,
            messages_sent=self.sent,
            failures=tuple(self.failures),
        )


def _send(deps: DailyDeps, tally: _Tally, message: TelegramMessage) -> int:
    message_id = deps.telegram.send_message(deps.chat_id, message.payload())
    tally.sent += 1
    return message_id


def _explain(
    deps: DailyDeps, config: Config, store: DailyStore, repo: RepoRef, pr: SecurityPR, pr_id: int
) -> ExplainResult | None:
    try:
        tools = deps.make_tools(repo, pr.head_sha)
        return explain(pr, pr_id, deps.make_llm(), tools, config, store)
    except Exception as exc:  # any failure here must not stop the message: raw facts go out
        log.warning("explain failed: %s", type(exc).__name__)
        return None


def _mergeable(deps: DailyDeps, retry: Retry, pr: SecurityPR) -> bool | None:
    """GitHub's `mergeable` for the PR; None (unknown) if it is not computed or the call fails."""
    try:
        body = retry(lambda: deps.github.get_json(f"/repos/{pr.repo}/pulls/{pr.pr_number}"))
    except GitHubError as exc:  # a missing conflict hint must not stop the message
        log.warning("mergeable lookup failed: status %d", exc.status)
        return None
    value = body.get("mergeable") if isinstance(body, dict) else None
    return value if isinstance(value, bool) else None


def _process_pr(
    deps: DailyDeps,
    config: Config,
    store: DailyStore,
    retry: Retry,
    tally: _Tally,
    index: int,
    pr: SecurityPR,
) -> None:
    repo = config.repos[index]
    pr_id = store.upsert_security_pr(pr)
    ci = retry(lambda: ci_status(deps.github, pr.repo, pr.head_sha, config.ci))
    if ci.state == "pending":
        tally.bump(index, pending=1)
        return
    if not should_notify(store.last_notification(pr_id), pr.head_sha, ci.state).send:
        tally.bump(index, skipped_unchanged=1)
        return
    mergeable = _mergeable(deps, retry, pr)
    result = _explain(deps, config, store, repo, pr, pr_id)
    if result is not None:
        tally.cost += result.run.cost_usd
    fallback = result is None or result.fallback
    if fallback:
        tally.fallbacks += 1
    kind: NotificationKind = (
        "ci_failed" if ci.state == "red" else ("fallback" if fallback else "approval_request")
    )
    try:
        message_id = _send(deps, tally, format_security_pr(pr, index, ci, result, mergeable))
    except TelegramError:
        raise _TelegramFailedError from None
    # Recorded only after a successful send: a failed send is retried next run.
    store.record_notification(
        pr_id, kind, head_sha=pr.head_sha, ci_state=ci.state, telegram_message_id=message_id
    )
    tally.bump(index, notified=1)


def _process_repos(
    deps: DailyDeps, config: Config, store: DailyStore, retry: Retry, tally: _Tally
) -> None:
    for index, repo in enumerate(config.repos):
        try:
            collection = retry(lambda repo=repo: collect_repo(deps.github, repo))  # type: ignore[misc]
        except GitHubError as exc:
            tally.fail_github("github", tally.repos[index].repo, exc.status)
            continue
        tally.bump(
            index,
            open_prs=collection.open_dependabot_prs,
            matched=len(collection.matched),
            skipped=len(collection.skipped),
        )
        for pr in collection.matched:
            try:
                _process_pr(deps, config, store, retry, tally, index, pr)
            except GitHubError as exc:
                tally.fail_github("github", tally.repos[index].repo, exc.status)
    if tally.github_errors:
        failed = {name for name, _ in tally.github_errors}
        tally.other_repos_done = len(config.repos) - len(failed)


def _deploy_report(
    deps: DailyDeps, config: Config, store: DailyStore, retry: Retry, tally: _Tally
) -> None:
    try:
        plan = plan_deploys(deps.github, store, config, deps.now(), retry)
    except GitHubError as exc:
        tally.fail_github("deploy_report", "部署报告", exc.status)
        return
    tally.deploys = plan.counts
    if not plan.items:
        return
    try:
        _send(deps, tally, TelegramMessage(text=format_deploy_report(list(plan.items))))
    except TelegramError:
        raise _TelegramFailedError from None
    record_deploys(store, plan, deps.now())


def _run_with_store(
    deps: DailyDeps,
    config: Config,
    today: date,
    schedule: str | None,
    store: DailyStore,
    tally: _Tally,
) -> None:
    retry = make_retry(
        config.daily.github_retry_attempts, config.daily.github_retry_base_seconds, deps.sleep
    )
    _process_repos(deps, config, store, retry, tally)
    _deploy_report(deps, config, store, retry, tally)
    if _is_heartbeat_run(config, today, schedule) and tally.sent == 0 and not tally.failures:
        open_prs = sum(r.matched for r in tally.repos)
        try:
            message_id = _send(deps, tally, TelegramMessage(text=format_heartbeat(open_prs)))
        except TelegramError:
            raise _TelegramFailedError from None
        store.record_notification(None, "heartbeat", telegram_message_id=message_id)
        tally.heartbeat = True


def run_daily(
    deps: DailyDeps, config: Config, today: date, schedule: str | None = None
) -> DailyReport:
    """Run once. `today` is the Asia/Singapore date the run started on; `schedule` is
    the cron that fired it (`github.event.schedule`), None or empty for a manual run."""
    tally = _Tally(config)
    store: DailyStore | None = None
    try:
        store = deps.connect_store()
        _run_with_store(deps, config, today, schedule, store, tally)
    except StoreError:
        tally.fail("database")
    except _TelegramFailedError:
        tally.fail("telegram")
    except Exception as exc:  # a bug or an odd payload must still produce the failed message
        log.error("daily run hit an unexpected error: %s", type(exc).__name__)
        tally.fail("unexpected")
    finally:
        if store is not None:
            try:
                store.close()
            except StoreError:
                log.warning("could not close the database connection")
    if tally.failures:
        text = format_daily_failed(
            ", ".join(tally.failures), tally.github_errors, tally.other_repos_done
        )
        try:
            deps.telegram.send_message(deps.chat_id, TelegramMessage(text=text).payload())
            tally.sent += 1
        except TelegramError:
            log.error("could not send the daily-failed message")
    report = tally.report()
    log.info(
        "daily run finished ok=%s sent=%d fallbacks=%d failures=%s",
        report.ok,
        report.messages_sent,
        report.fallbacks,
        ",".join(report.failures) or "-",
    )
    return report


def render_summary(report: DailyReport, config: Config) -> str:
    """Markdown for $GITHUB_STEP_SUMMARY. Counts, cost and stage names only."""
    del config
    lines = [
        "## Daily run",
        "",
        "| Repo | Open Dependabot PRs | Matched | Skipped | Notified | Unchanged | Pending |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in report.repos:
        lines.append(
            f"| {r.index} {r.repo} | {r.open_prs} | {r.matched} | {r.skipped} | "
            f"{r.notified} | {r.skipped_unchanged} | {r.pending} |"
        )
    d = report.deploys
    lines += [
        "",
        f"- LLM cost: US${report.cost_usd:.6f}",
        f"- Fallbacks: {report.fallbacks}",
        f"- Deploys: {d.success} success, {d.failed} failed, {d.building} building, "
        f"{d.already_reported} already reported",
        f"- Messages sent: {report.messages_sent}"
        + (" (heartbeat)" if report.heartbeat_sent else ""),
        f"- Failures: {', '.join(report.failures) if report.failures else 'none'}",
        "",
    ]
    return "\n".join(lines)


class MissingEnvError(Exception):
    """A required environment variable is not set (only its name is kept)."""


def _require(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not value:
        raise MissingEnvError(name)
    return value


def build_deps(config: Config, env: Mapping[str, str]) -> DailyDeps:
    github_token = _require(env, config.github.token_env)
    telegram_token = _require(env, config.telegram.token_env)
    chat_id = _require(env, config.telegram.chat_id_env)
    database_url = _require(env, config.database.url_env)
    github = GitHubClient(github_token, config.github)
    return DailyDeps(
        github=github,
        connect_store=lambda: Store.connect(database_url),
        telegram=TelegramClient(telegram_token),
        chat_id=chat_id,
        make_llm=lambda: make_llm_client(config),
        make_tools=lambda repo, sha: RepoTools(github, config, repo, sha),
        now=lambda: datetime.now(SINGAPORE).astimezone(ZoneInfo("UTC")),
        sleep=time.sleep,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    env_vars: Mapping[str, str] | None = None,
    build_deps: Callable[[Config, Mapping[str, str]], DailyDeps] = build_deps,
    today: Callable[[], date] = lambda: datetime.now(SINGAPORE).date(),
) -> int:
    del argv
    env = os.environ if env_vars is None else env_vars
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # httpx logs every request URL at INFO (Telegram URLs hold the bot token).
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = load_config(Path(os.environ.get("SRE_CONFIG", "config.yaml")))
    try:
        deps = build_deps(config, env)
    except MissingEnvError as exc:
        print(f"set {exc} in the environment", file=sys.stderr)
        return 2
    report = run_daily(deps, config, today(), env.get("SRE_SCHEDULE"))
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(render_summary(report, config))
    print(
        f"daily run: {'ok' if report.ok else 'FAILED'} messages={report.messages_sent} "
        f"cost_usd={report.cost_usd:.6f} fallbacks={report.fallbacks}"
        + ("" if report.ok else f" failures={','.join(report.failures)}")
    )
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
