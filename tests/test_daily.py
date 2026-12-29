# ruff: noqa: RUF001  (expected texts are Chinese; full-width punctuation is intended)
import io
import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from github_fakes import Route, fake_client, json_ok
from sre_agent.callback import decode_callback
from sre_agent.config import Config, RepoRef, load_config
from sre_agent.daily import (
    DailyDeps,
    DailyReport,
    DailyStore,
    TelegramSender,
    main,
    render_summary,
    run_daily,
)
from sre_agent.explainer import ToolDispatcher
from sre_agent.formatter import format_daily_failed, format_heartbeat
from sre_agent.llm import Conversation, LLMResponse, ToolSpec, Usage
from sre_agent.models import (
    CiState,
    Deployment,
    DeploymentState,
    LLMRun,
    MergedPR,
    NotificationKind,
    NotificationRecord,
    SecurityPR,
)
from sre_agent.store import Store, StoreError
from sre_agent.telegram import TelegramClient, TelegramError
from sre_agent.tools import ToolOutput

ROOT = Path(__file__).resolve().parent.parent
CONFIG: Config = load_config(ROOT / "config.yaml")
_WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
# Driven by config, not hard-coded: the first date from 2026-12-21 on that is / is not the heartbeat day.
HEARTBEAT_DAY = next(
    d
    for d in (date(2026, 12, 21) + timedelta(days=n) for n in range(7))
    if _WEEKDAYS[d.weekday()] in CONFIG.schedule.heartbeat_weekdays
)
OTHER_DAY = HEARTBEAT_DAY + timedelta(days=1)
NOW = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
SHA = "a" * 40
SHA2 = "b" * 40
MARKER = "ADVISORY-SUMMARY-MARKER"
PKG = "secretpkg"
CHAT = 4242

# The real classes satisfy the Protocols the runner depends on.
_store_ok: type[DailyStore] = Store
_tg_ok: type[TelegramSender] = TelegramClient


def slug(index: int) -> str:
    r = CONFIG.repos[index]
    return f"{r.owner}/{r.name}"


class World:
    """Fake GitHub for all configured repos."""

    def __init__(self) -> None:
        self.pulls: dict[str, list[dict[str, Any]]] = {}
        self.alerts: dict[str, list[dict[str, Any]]] = {}
        self.runs: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.deployments: dict[str, list[dict[str, Any]]] = {}
        self.statuses: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.pulls_status: dict[str, list[int]] = {}  # scripted failure statuses per repo
        self.mergeable: dict[tuple[str, int], bool | None] = {}  # default True
        self.detail_status: dict[tuple[str, int], list[int]] = {}  # scripted detail failures
        self.detail_requests = 0
        self.requests = 0

    def add_pr(
        self,
        index: int,
        number: int = 11,
        sha: str = SHA,
        ci: str = "green",
        alert: bool = True,
        title: str | None = None,
    ) -> None:
        s = slug(index)
        self.pulls.setdefault(s, []).append(
            {
                "number": number,
                "title": title or f"Bump {PKG} from 1.0.0 to 1.0.1",
                "body": "Fixes GHSA-aaaa-aaaa-aaaa",
                "user": {"login": "dependabot[bot]"},
                "head": {"sha": sha},
                "created_at": "2026-12-18T00:00:00Z",
            }
        )
        if alert:
            self.alerts.setdefault(s, []).append(
                {
                    "number": 1,
                    "dependency": {
                        "package": {"ecosystem": "npm", "name": PKG},
                        "manifest_path": "package-lock.json",
                        "scope": "runtime",
                        "relationship": "direct",
                    },
                    "security_advisory": {
                        "ghsa_id": "GHSA-aaaa-aaaa-aaaa",
                        "cve_id": "CVE-2026-0001",
                        "summary": MARKER,
                        "severity": "high",
                        "identifiers": [],
                        "published_at": "2026-12-02T00:00:00Z",
                    },
                    "security_vulnerability": {
                        "vulnerable_version_range": "< 1.0.1",
                        "first_patched_version": {"identifier": "1.0.1"},
                    },
                }
            )
        build = {"green": "success", "red": "failure", "pending": None}[ci]
        runs = [
            {
                "id": 1,
                "name": "build",
                "head_sha": sha,
                "status": "completed" if build else "in_progress",
                "conclusion": build,
                "created_at": "2026-12-19T01:00:00Z",
            }
        ]
        if ci == "green":
            runs.append(
                {
                    "id": 2,
                    "name": "smoke",
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": "2026-12-19T01:05:00Z",
                }
            )
        self.runs[(s, sha)] = runs

    def routes(self) -> dict[str, Route]:
        routes: dict[str, Route] = {}
        for i in range(len(CONFIG.repos)):
            s = slug(i)

            def pulls(_: httpx.Request, s: str = s) -> httpx.Response:
                self.requests += 1
                script = self.pulls_status.get(s, [])
                if script:
                    return httpx.Response(script.pop(0))
                return json_ok(self.pulls.get(s, []))

            def alerts(_: httpx.Request, s: str = s) -> httpx.Response:
                return json_ok(self.alerts.get(s, []))

            def runs(req: httpx.Request, s: str = s) -> httpx.Response:
                sha = req.url.params["head_sha"]
                found = self.runs.get((s, sha), [])
                return json_ok({"total_count": len(found), "workflow_runs": found})

            def deployments(req: httpx.Request, s: str = s) -> httpx.Response:
                sha = req.url.params["sha"]
                return json_ok([d for d in self.deployments.get(s, []) if d["sha"] == sha])

            def detail(req: httpx.Request, s: str = s) -> httpx.Response:
                self.detail_requests += 1
                number = int(req.url.path.rsplit("/", 1)[1])
                script = self.detail_status.get((s, number), [])
                if script:
                    return httpx.Response(script.pop(0))
                return json_ok(
                    {"number": number, "mergeable": self.mergeable.get((s, number), True)}
                )

            routes[f"/repos/{s}/pulls"] = pulls
            for number in {p["number"] for p in self.pulls.get(s, [])}:
                routes[f"/repos/{s}/pulls/{number}"] = detail
            routes[f"/repos/{s}/dependabot/alerts"] = alerts
            routes[f"/repos/{s}/actions/runs"] = runs
            routes[f"/repos/{s}/deployments"] = deployments
            for (rs, dep_id), items in self.statuses.items():
                if rs == s:

                    def statuses(
                        _: httpx.Request, items: list[dict[str, Any]] = items
                    ) -> httpx.Response:
                        return json_ok(items)

                    routes[f"/repos/{s}/deployments/{dep_id}/statuses"] = statuses
        return routes


class FakeStore:
    def __init__(self) -> None:
        self.ids: dict[tuple[str, int], int] = {}
        self.notifications: list[NotificationRecord] = []
        self.llm_runs: list[LLMRun] = []
        self.merged: list[MergedPR] = []
        self.deployments: dict[tuple[int, str], Deployment] = {}
        self.closed = False

    def upsert_security_pr(self, pr: SecurityPR) -> int:
        return self.ids.setdefault((pr.repo, pr.pr_number), len(self.ids) + 1)

    def last_notification(self, pr_id: int) -> NotificationRecord | None:
        mine = [n for n in self.notifications if n.security_pr_id == pr_id]
        return mine[-1] if mine else None

    def record_notification(
        self,
        pr_id: int | None,
        kind: NotificationKind,
        head_sha: str | None = None,
        ci_state: CiState | None = None,
        telegram_message_id: int | None = None,
        sent_at: datetime | None = None,
    ) -> int:
        self.notifications.append(
            NotificationRecord(
                id=len(self.notifications) + 1,
                security_pr_id=pr_id,
                kind=kind,
                head_sha=head_sha,
                ci_state=ci_state,
                telegram_message_id=telegram_message_id,
                sent_at=sent_at or NOW,
            )
        )
        return len(self.notifications)

    def record_llm_run(self, run: LLMRun) -> int:
        self.llm_runs.append(run)
        return len(self.llm_runs)

    def merged_since(self, since: datetime) -> list[MergedPR]:  # noqa: ARG002
        return self.merged

    def get_deployment(self, pr_id: int, merge_sha: str) -> Deployment | None:
        return self.deployments.get((pr_id, merge_sha))

    def upsert_deployment(
        self,
        pr_id: int,
        merge_sha: str,
        state: DeploymentState,
        vercel_deployment_id: str | None,
        url: str | None,
        finished_at: datetime | None,
    ) -> int:
        self.deployments[(pr_id, merge_sha)] = Deployment(
            id=len(self.deployments) + 1,
            security_pr_id=pr_id,
            merge_sha=merge_sha,
            state=state,
            vercel_deployment_id=vercel_deployment_id,
            url=url,
            created_at=NOW,
            finished_at=finished_at,
        )
        return len(self.deployments)

    def close(self) -> None:
        self.closed = True


class FakeTelegram:
    def __init__(self, fail_on: Callable[[int, dict[str, Any]], bool] | None = None) -> None:
        self.sent: list[tuple[int | str, dict[str, Any]]] = []
        self.fail_on = fail_on
        self.attempts = 0

    def send_message(self, chat_id: int | str, payload: dict[str, Any]) -> int:
        self.attempts += 1
        if self.fail_on and self.fail_on(self.attempts, payload):
            raise TelegramError("sendMessage", 500)
        self.sent.append((chat_id, payload))
        return 100 + len(self.sent)

    @property
    def texts(self) -> list[str]:
        return [p["text"] for _, p in self.sent]


class FakeLLM:
    provider = "anthropic"
    model = "claude-haiku-5-5"

    def __init__(self) -> None:
        self.calls = 0

    def complete(
        self,
        system: str,
        conversation: Conversation,
        tools: Sequence[ToolSpec],
        max_tokens: int,
        output_schema: Mapping[str, Any] | None = None,
    ) -> LLMResponse:
        del system, conversation, tools, max_tokens, output_schema
        self.calls += 1
        body = {
            "summary": "没有用到中间件。",
            "verdict": "unknown",  # the fake never looks, and "not_exposed" needs a lookup
            "evidence": [],
            "upgrade_risk": "low",
            "complete": True,
        }
        return LLMResponse(
            text=json.dumps(body, ensure_ascii=False),
            tool_calls=(),
            stop="end",
            usage=Usage(input_tokens=1000, output_tokens=100),
        )


class NoTools:
    def dispatch(self, name: str, arguments: Any) -> ToolOutput:
        del name, arguments
        raise AssertionError("not used")


_tools_ok: type[ToolDispatcher] = NoTools


class Env:
    def __init__(self) -> None:
        self.world = World()
        self.store = FakeStore()
        self.tg = FakeTelegram()
        self.llm = FakeLLM()
        self.sleeps: list[float] = []
        self.connect_error: Exception | None = None
        self.tools_error: Exception | None = None
        self.llm_factory_calls = 0

    def deps(self) -> DailyDeps:
        client, _ = fake_client(self.world.routes())

        def connect() -> DailyStore:
            if self.connect_error:
                raise self.connect_error
            return self.store

        def make_llm() -> FakeLLM:
            self.llm_factory_calls += 1
            return self.llm

        def make_tools(repo: RepoRef, head_sha: str) -> ToolDispatcher:
            del repo, head_sha
            if self.tools_error:
                raise self.tools_error
            return NoTools()

        return DailyDeps(
            github=client,
            connect_store=connect,
            telegram=self.tg,
            chat_id=CHAT,
            make_llm=make_llm,
            make_tools=make_tools,
            now=lambda: NOW,
            sleep=self.sleeps.append,
        )

    def run(self, today: date = OTHER_DAY, schedule: str | None = None) -> DailyReport:
        return run_daily(self.deps(), CONFIG, today, schedule)


PER_PR_COST = Decimal("0.00015")  # 1000 in * 0.10 + 100 out * 0.50 per million


def test_normal_day_one_green_pr_one_message_with_buttons() -> None:
    env = Env()
    env.world.add_pr(1)
    report = env.run()
    assert len(env.tg.sent) == 1
    chat, payload = env.tg.sent[0]
    assert chat == CHAT
    buttons = payload["reply_markup"]["inline_keyboard"][0]
    decoded = decode_callback(buttons[0]["callback_data"])
    assert decoded is not None and (decoded.repo_index, decoded.pr_number, decoded.sha) == (
        1,
        11,
        SHA,
    )
    assert [
        (n.kind, n.head_sha, n.ci_state, n.telegram_message_id) for n in env.store.notifications
    ] == [("approval_request", SHA, "green", 101)]
    assert report.cost_usd == PER_PR_COST
    assert report.fallbacks == 0 and report.ok
    repo = report.repos[1]
    assert (repo.open_prs, repo.matched, repo.skipped, repo.notified) == (1, 1, 0, 1)
    assert env.store.closed


def test_conflicting_pr_is_messaged_without_buttons_and_with_a_reason() -> None:
    env = Env()
    env.world.add_pr(1)
    env.world.mergeable[(slug(1), 11)] = False
    report = env.run()
    _, payload = env.tg.sent[0]
    assert "reply_markup" not in payload
    assert "合并：有冲突" in payload["text"]
    assert report.ok and report.repos[1].notified == 1
    assert env.store.notifications[0].kind == "approval_request"


def test_mergeable_not_computed_yet_still_has_buttons() -> None:
    env = Env()
    env.world.add_pr(1)
    env.world.mergeable[(slug(1), 11)] = None
    env.run()
    assert "reply_markup" in env.tg.sent[0][1] and "冲突" not in env.tg.sent[0][1]["text"]


def test_one_detail_fetch_per_messaged_pr_only() -> None:
    env = Env()
    env.world.add_pr(1)
    env.run()
    assert env.world.detail_requests == 1
    env.run()  # unchanged: no message, no extra call
    assert env.world.detail_requests == 1 and len(env.tg.sent) == 1


def test_pending_pr_does_not_fetch_detail() -> None:
    env = Env()
    env.world.add_pr(1, ci="pending")
    env.run()
    assert env.world.detail_requests == 0


def test_detail_fetch_failure_is_treated_as_unknown_and_run_still_ok() -> None:
    env = Env()
    env.world.add_pr(1)
    env.world.detail_status[(slug(1), 11)] = [404]
    report = env.run()
    assert report.ok and report.failures == ()
    assert "reply_markup" in env.tg.sent[0][1]


def test_detail_fetch_transient_error_is_retried() -> None:
    env = Env()
    env.world.add_pr(1)
    env.world.detail_status[(slug(1), 11)] = [502]
    env.world.mergeable[(slug(1), 11)] = False
    env.run()
    assert "reply_markup" not in env.tg.sent[0][1]
    assert env.sleeps == [CONFIG.daily.github_retry_base_seconds]


def test_pr_that_turns_conflicting_later_without_new_sha_is_not_resent() -> None:
    env = Env()
    env.world.add_pr(1)
    env.run()
    env.world.mergeable[(slug(1), 11)] = False
    env.run()
    assert len(env.tg.sent) == 1


def test_quiet_day_sends_nothing() -> None:
    env = Env()
    report = env.run(OTHER_DAY)
    assert env.tg.sent == [] and env.store.notifications == []
    assert report.ok and not report.heartbeat_sent
    assert env.llm_factory_calls == 0


def test_quiet_heartbeat_day_sends_and_records_heartbeat() -> None:
    env = Env()
    report = env.run(HEARTBEAT_DAY)
    assert env.tg.texts == [format_heartbeat(0)]
    assert [(n.kind, n.security_pr_id, n.telegram_message_id) for n in env.store.notifications] == [
        ("heartbeat", None, 101)
    ]
    assert report.heartbeat_sent


def test_heartbeat_day_with_only_unchanged_prs_heartbeat_counts_open_prs() -> None:
    env = Env()
    env.world.add_pr(0)
    env.store.notifications.append(
        NotificationRecord(
            id=1,
            security_pr_id=1,
            kind="approval_request",
            head_sha=SHA,
            ci_state="green",
            telegram_message_id=5,
            sent_at=NOW,
        )
    )
    env.store.ids[(slug(0), 11)] = 1
    env.run(HEARTBEAT_DAY)
    assert env.tg.texts == [format_heartbeat(1)]


def test_no_heartbeat_when_another_message_was_sent() -> None:
    env = Env()
    env.world.add_pr(0)
    report = env.run(HEARTBEAT_DAY)
    assert len(env.tg.sent) == 1 and "heartbeat" not in [n.kind for n in env.store.notifications]
    assert not report.heartbeat_sent


def test_unchanged_pr_sends_nothing_and_never_calls_llm() -> None:
    env = Env()
    env.world.add_pr(0)
    env.run()
    assert env.llm.calls == 1
    env.llm.calls = 0
    report = env.run()
    assert len(env.tg.sent) == 1  # still only the first day's message
    assert env.llm.calls == 0
    assert report.repos[0].skipped_unchanged == 1 and report.repos[0].notified == 0


def test_new_sha_sends_again() -> None:
    env = Env()
    env.world.add_pr(0)
    env.run()
    env.world.pulls[slug(0)][0]["head"]["sha"] = SHA2
    env.world.runs[(slug(0), SHA2)] = env.world.runs[(slug(0), SHA)]
    env.run()
    assert len(env.tg.sent) == 2


def test_pending_pr_is_skipped_without_message_or_record() -> None:
    env = Env()
    env.world.add_pr(0, ci="pending")
    report = env.run()
    assert env.tg.sent == [] and env.store.notifications == []
    assert env.llm.calls == 0
    assert report.repos[0].pending == 1
    assert (slug(0), 11) in env.store.ids  # the PR itself is still upserted


def test_red_pr_is_ci_failed_and_still_explained_without_buttons() -> None:
    env = Env()
    env.world.add_pr(0, ci="red")
    env.run()
    assert env.llm.calls == 1
    assert env.store.notifications[0].kind == "ci_failed"
    assert env.store.notifications[0].ci_state == "red"
    assert "reply_markup" not in env.tg.sent[0][1]


def test_explain_exception_becomes_fallback_message() -> None:
    env = Env()
    env.world.add_pr(0)
    env.tools_error = RuntimeError("boom")
    report = env.run()
    assert len(env.tg.sent) == 1
    assert env.store.notifications[0].kind == "fallback"
    assert report.fallbacks == 1 and report.cost_usd == 0 and report.ok
    assert "没有自动解释" in env.tg.texts[0]


def test_llm_factory_failure_is_fallback_too() -> None:
    env = Env()
    env.world.add_pr(0)
    deps = env.deps()

    def broken() -> FakeLLM:
        raise RuntimeError("no key")

    report = run_daily(DailyDeps(**{**deps.__dict__, "make_llm": broken}), CONFIG, OTHER_DAY)
    assert report.fallbacks == 1
    assert env.store.notifications[0].kind == "fallback"


def test_skipped_prs_are_counted_not_messaged() -> None:
    env = Env()
    env.world.add_pr(0, alert=False)
    env.world.add_pr(0, number=12, alert=False, title="Bump the npm group with 3 updates")
    report = env.run()
    assert env.tg.sent == []
    assert (report.repos[0].matched, report.repos[0].skipped, report.repos[0].open_prs) == (0, 2, 2)


def test_two_repos_use_their_own_index() -> None:
    env = Env()
    env.world.add_pr(0, number=3)
    env.world.add_pr(2, number=4)
    report = env.run()
    indexes = [
        decode_callback(p["reply_markup"]["inline_keyboard"][0][0]["callback_data"]).repo_index  # type: ignore[union-attr]
        for _, p in env.tg.sent
    ]
    assert indexes == [0, 2]
    assert report.cost_usd == PER_PR_COST * 2


def test_github_transient_error_is_retried() -> None:
    env = Env()
    env.world.add_pr(0)
    env.world.pulls_status[slug(0)] = [502]
    report = env.run()
    assert report.ok and len(env.tg.sent) == 1
    assert env.sleeps == [CONFIG.daily.github_retry_base_seconds]


def test_github_failure_after_retries_sends_daily_failed_and_no_notifications() -> None:
    env = Env()
    env.world.add_pr(0)
    env.world.pulls_status[slug(0)] = [502] * 10
    env.world.pulls[slug(1)] = []
    env.world.pulls_status[slug(1)] = [502] * 10
    env.world.pulls_status[slug(2)] = [502] * 10
    report = env.run(HEARTBEAT_DAY)
    assert not report.ok and "github" in report.failures
    failed = [(slug(i), 502) for i in range(3)]
    assert env.tg.texts == [format_daily_failed("github", failed, len(CONFIG.repos) - 3)]
    assert env.store.notifications == []  # no heartbeat either
    base = CONFIG.daily.github_retry_base_seconds
    assert env.sleeps[:2] == [base, base * 2]
    assert env.store.closed


def test_one_repo_failing_does_not_hide_the_others() -> None:
    env = Env()
    env.world.add_pr(0)
    env.world.add_pr(1)
    env.world.pulls_status[slug(0)] = [502] * 10
    report = env.run()
    assert not report.ok
    kinds = [n.kind for n in env.store.notifications]
    assert kinds == ["approval_request"]
    assert len(env.tg.sent) == 2  # the one PR message, then one daily-failed message
    assert env.tg.texts[-1] == format_daily_failed(
        "github", [(slug(0), 502)], len(CONFIG.repos) - 1
    )


def test_two_prs_failing_alike_name_the_repo_once() -> None:
    env = Env()
    env.world.add_pr(0, number=11)
    env.world.add_pr(0, number=12)
    deps = env.deps()
    client, _ = fake_client(
        {**env.world.routes(), f"/repos/{slug(0)}/actions/runs": lambda _: httpx.Response(403)}
    )
    report = run_daily(DailyDeps(**{**deps.__dict__, "github": client}), CONFIG, OTHER_DAY)
    assert report.failures == ("github",)
    assert env.tg.texts == [format_daily_failed("github", [(slug(0), 403)], len(CONFIG.repos) - 1)]


def test_failure_details_go_to_telegram_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env = Env()
    env.world.pulls_status[slug(0)] = [404]
    with caplog.at_level("INFO"):
        code, output, summary = _main(env, tmp_path, monkeypatch)
    assert code == 1 and "404" in env.tg.texts[0]
    assert "404" not in output + summary.read_text() + caplog.text


def test_database_unreachable_sends_only_daily_failed() -> None:
    env = Env()
    env.world.add_pr(0)
    env.connect_error = StoreError("could not connect")
    report = env.run(HEARTBEAT_DAY)
    assert not report.ok and report.failures == ("database",)
    assert env.tg.texts == [format_daily_failed("database")]
    assert env.world.requests == 0  # GitHub never touched
    assert env.llm.calls == 0


def test_unexpected_error_still_sends_daily_failed() -> None:
    env = Env()
    env.world.add_pr(0)
    env.connect_error = RuntimeError("boom")  # stands in for any bug or odd payload
    report = env.run(HEARTBEAT_DAY)
    assert not report.ok and report.failures == ("unexpected",)
    assert env.tg.texts == [format_daily_failed("unexpected")]


def test_database_failing_midway_aborts_with_daily_failed() -> None:
    env = Env()
    env.world.add_pr(0)

    def boom(_: SecurityPR) -> int:
        raise StoreError("query failed")

    env.store.upsert_security_pr = boom  # type: ignore[method-assign,assignment]
    report = env.run()
    assert report.failures == ("database",)
    assert env.tg.texts == [format_daily_failed("database")]


def test_telegram_send_failure_records_nothing_and_fails() -> None:
    env = Env()
    env.world.add_pr(0)
    env.tg.fail_on = lambda *_: True
    report = env.run()
    assert not report.ok and "telegram" in report.failures
    assert env.store.notifications == []
    assert env.tg.attempts == 2  # the PR message, then a best-effort daily-failed that also failed


def test_failed_pr_send_retried_next_run() -> None:
    env = Env()
    env.world.add_pr(0)
    env.tg.fail_on = lambda attempt, _: attempt == 1
    env.run()
    report = env.run()
    assert report.ok and len(env.store.notifications) == 1


# ---- deploy report inside the daily run ---------------------------------------


def _merged(index: int = 0) -> MergedPR:
    return MergedPR(
        approval_id=1,
        security_pr_id=9,
        repo=slug(index),
        pr_number=7,
        package="next",
        to_version="16.5.2",
        merge_sha=SHA2,
        merged_at=NOW - timedelta(hours=5),
    )


def _production(env: Env, state: str) -> None:
    s = slug(0)
    env.world.deployments[s] = [
        {"id": 90, "sha": SHA2, "environment": "Production", "created_at": "2026-12-21T00:00:00Z"}
    ]
    env.world.statuses[(s, 90)] = [
        {
            "id": 1,
            "state": state,
            "environment_url": "https://site.test",
            "created_at": "2026-12-21T00:05:00Z",
        }
    ]


def test_deploy_report_sent_once_recorded_and_not_repeated() -> None:
    env = Env()
    env.store.merged = [_merged()]
    _production(env, "success")
    report = env.run(HEARTBEAT_DAY)
    assert len(env.tg.sent) == 1 and "部署成功" in env.tg.texts[0]
    assert report.deploys.success == 1
    assert not report.heartbeat_sent  # the deploy message counts as a message
    assert env.store.deployments[(9, SHA2)].state == "success"
    again = env.run(HEARTBEAT_DAY)
    assert again.deploys.already_reported == 1
    assert "部署成功" not in "".join(env.tg.texts[1:])


def test_deploy_report_not_recorded_when_send_fails() -> None:
    env = Env()
    env.store.merged = [_merged()]
    _production(env, "success")
    env.tg.fail_on = lambda *_: True
    report = env.run()
    assert "telegram" in report.failures
    assert env.store.deployments == {}


def test_deploy_github_failure_is_unrecoverable() -> None:
    env = Env()
    env.store.merged = [_merged()]
    env.world.deployments = {}
    deps = env.deps()
    client, _ = fake_client(
        {**env.world.routes(), f"/repos/{slug(0)}/deployments": lambda _: httpx.Response(502)}
    )
    report = run_daily(DailyDeps(**{**deps.__dict__, "github": client}), CONFIG, OTHER_DAY)
    assert report.failures == ("deploy_report",)
    assert env.tg.texts == [format_daily_failed("deploy_report", [("部署报告", 502)])]


# ---- privacy of the report and the job summary --------------------------------


def test_report_and_summary_hold_no_repo_text() -> None:
    env = Env()
    env.world.add_pr(0)
    env.store.merged = [_merged()]
    _production(env, "success")
    report = env.run()
    blob = report.model_dump_json() + render_summary(report, CONFIG)
    for secret in (MARKER, PKG, "package-lock", "GHSA", "CVE-", "没有用到", "site.test", "next"):
        assert secret not in blob
    summary = render_summary(report, CONFIG)
    assert "| 0 " in summary or "| 0|" in summary or "0" in summary
    assert slug(0) in summary  # repo names are public in config.yaml
    assert "0.00015" in summary


def test_summary_mentions_failures_by_stage_only() -> None:
    env = Env()
    env.connect_error = StoreError("password=hunter2")
    report = env.run()
    summary = render_summary(report, CONFIG)
    assert "database" in summary and "hunter2" not in summary


# ---- CLI ------------------------------------------------------------------------


def _main(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, today: date = OTHER_DAY
) -> tuple[int, str, Path]:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main([], env_vars={}, build_deps=lambda *_: env.deps(), today=lambda: today)
    return code, out.getvalue() + err.getvalue(), summary


def test_main_exit_zero_writes_summary_and_prints_no_repo_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env()
    env.world.add_pr(0)
    code, output, summary = _main(env, tmp_path, monkeypatch)
    assert code == 0
    text = summary.read_text()
    assert slug(0) in text
    for secret in (MARKER, PKG, "没有用到"):
        assert secret not in output + text


def test_main_exit_one_on_unrecoverable_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env()
    env.connect_error = StoreError("x")
    code, _, summary = _main(env, tmp_path, monkeypatch)
    assert code == 1 and "database" in summary.read_text()


def test_main_without_summary_env_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    env = Env()
    code = main([], env_vars={}, build_deps=lambda *_: env.deps(), today=lambda: OTHER_DAY)
    assert code == 0


def test_main_missing_env_names_the_variable_not_a_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    err = io.StringIO()
    with redirect_stderr(err):
        code = main([], env_vars={"SRE_GITHUB_TOKEN": "tok-secret"}, today=lambda: OTHER_DAY)
    assert code == 2
    assert "TELEGRAM_BOT_TOKEN" in err.getvalue() or "SRE_DATABASE_URL" in err.getvalue()
    assert "tok-secret" not in err.getvalue()


# ---- workflow stays in step with config -----------------------------------------


def test_daily_workflow_cron_matches_config() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/daily.yml").read_text())
    # PyYAML reads the bare key `on` as True.
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["schedule"] == [{"cron": c} for c in CONFIG.schedule.crons]
    assert "workflow_dispatch" in triggers
    assert workflow["concurrency"] == {"group": "daily", "cancel-in-progress": False}
    assert workflow["permissions"] == {"contents": "read", "id-token": "write"}
    assert workflow["jobs"]["daily"]["timeout-minutes"] == 15


def test_schedule_runs_wed_morning_and_sun_evening_with_a_heartbeat_each() -> None:
    # Owner's choice 2026-12-20: Wednesday 10:07 and Sunday 20:07 Singapore time.
    assert CONFIG.schedule.crons == ("7 2 * * 3", "7 12 * * 0")
    # 2026-12-24: a heartbeat on both, so a missing message means a missing run.
    assert CONFIG.schedule.heartbeat_weekdays == ("WED", "SUN")


def test_each_cron_falls_on_the_same_singapore_day_and_every_run_day_has_a_heartbeat() -> None:
    # main() derives the date in Asia/Singapore (UTC+8); a run at 16:00 UTC or later
    # would land on the next Singapore day and miss the heartbeat weekday.
    cron_days = {"0": "SUN", "1": "MON", "2": "TUE", "3": "WED", "4": "THU", "5": "FRI", "6": "SAT"}
    days: set[str] = set()
    for cron in CONFIG.schedule.crons:
        _minute, hour, _dom, _month, dow = cron.split()
        assert int(hour) + 8 < 24
        days.update(cron_days[d] for d in dow.split(","))
    assert set(CONFIG.schedule.heartbeat_weekdays) == days


def test_deploy_lookback_covers_the_longest_gap_between_runs() -> None:
    # Runs are Wed and Sun: the longest gap is Wed 10:07 to Sun 20:07, about 106 hours.
    assert CONFIG.deploy.lookback_hours >= 106


# A scheduled run can start hours late (2026-12-20: the Sunday 20:07 cron started
# 01:05 Monday). The cron that fired, not the start date, decides the heartbeat.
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
HEARTBEAT_CRON = CONFIG.schedule.crons[0]
OTHER_CRON = "7 2 * * 5"  # Friday: not a configured day


@pytest.mark.parametrize("cron", CONFIG.schedule.crons)
def test_every_configured_cron_sends_heartbeat_even_when_it_starts_a_day_late(cron: str) -> None:
    env = Env()
    report = env.run(OTHER_DAY, cron)
    assert env.tg.texts == [format_heartbeat(0)]
    assert report.heartbeat_sent


def test_other_cron_sends_no_heartbeat_even_on_the_heartbeat_day() -> None:
    env = Env()
    report = env.run(HEARTBEAT_DAY, OTHER_CRON)
    assert env.tg.sent == [] and not report.heartbeat_sent


@pytest.mark.parametrize("schedule", [None, "", "7 12 * * 1-5", "not a cron"])
def test_manual_or_unreadable_schedule_falls_back_to_the_start_day(schedule: str | None) -> None:
    on_day = Env()
    assert on_day.run(HEARTBEAT_DAY, schedule).heartbeat_sent
    off_day = Env()
    assert not off_day.run(OTHER_DAY, schedule).heartbeat_sent


def test_main_passes_the_triggering_cron_from_sre_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    env = Env()
    code = main(
        [],
        env_vars={"SRE_SCHEDULE": HEARTBEAT_CRON},
        build_deps=lambda *_: env.deps(),
        today=lambda: OTHER_DAY,
    )
    assert code == 0 and env.tg.texts == [format_heartbeat(0)]


def test_daily_workflow_passes_the_triggering_cron() -> None:
    workflow = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
    assert "SRE_SCHEDULE: ${{ github.event.schedule }}" in workflow
