# ruff: noqa: RUF001, ARG002  (Chinese full-width punctuation is intended; fakes mirror full signatures)
"""Webhook core: fakes for the store and Telegram, GitHub over MockTransport."""

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from github_fakes import Route, fake_client, json_ok, load
from sre_agent.config import Config, load_config
from sre_agent.github import GitHubClient
from sre_agent.models import ApprovalRecord, Decision, MergeResult, PRState, StoredSecurityPR
from sre_agent.store import StoreError
from sre_agent.telegram import TelegramError
from sre_agent.webhook import (
    MissingEnvError,
    TelegramReplyAdapter,
    WebhookDeps,
    WebhookResponse,
    build_webhook_deps,
    handle_webhook,
)
from test_actions import approval, stored_pr

CONFIG = load_config(Path(__file__).resolve().parent.parent / "config.yaml")
REPO = CONFIG.repos[0]
FULL = f"{REPO.owner}/{REPO.name}"
SHA = "0123456789abcdef0123456789abcdef01234567"  # head sha of the CI fixtures
PR_SHA = "1111111111111111111111111111111111111111"  # head sha in pull_detail.json
SECRET = "s3cret-webhook-value"
CHAT = 42
NOW = datetime(2026, 12, 20, 2, 0, tzinfo=UTC)
PULL = f"/repos/{FULL}/pulls/7"
HEADER = "X-Telegram-Bot-Api-Secret-Token"


class FakeStore:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.closed = False

    def get_security_pr(self, repo: str, pr_number: int) -> StoredSecurityPR | None:
        self.calls.append(("get", repo, pr_number))
        return stored_pr()

    def create_approval(
        self, pr_id: int, head_sha: str, decision: Decision, telegram_user_id: int
    ) -> ApprovalRecord:
        self.calls.append(("create", pr_id, head_sha, decision))
        return approval(decision)

    def finish_approval(
        self,
        approval_id: int,
        merge_result: MergeResult,
        merge_sha: str | None = None,
        refusal_reason: str | None = None,
    ) -> ApprovalRecord:
        self.calls.append(("finish", approval_id, merge_result))
        return approval("approve", merge_result)

    def mark_pr_state(self, pr_id: int, state: PRState, at: datetime) -> None:
        self.calls.append(("mark", pr_id, state))

    def close(self) -> None:
        self.closed = True


class FakeTelegram:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.fail_all = False

    def _do(self, *call: Any) -> None:
        self.calls.append(call)
        if self.fail_all:
            raise TelegramError("x", 500)

    def answer_callback(self, callback_query_id: str, text: str) -> None:
        self._do("answer", callback_query_id, text)

    def remove_buttons(self, chat_id: int, message_id: int) -> None:
        self._do("remove_buttons", chat_id, message_id)

    def send_message(self, chat_id: int | str, payload: dict[str, Any]) -> int:
        self._do("send", chat_id, payload)
        return 1

    def answers(self) -> list[str]:
        return [c[2] for c in self.calls if c[0] == "answer"]


def callback_update(
    action: str = "a",
    sha: str = PR_SHA,
    *,
    chat: int = CHAT,
    user: int = CHAT,
    data: str | None = None,
) -> dict[str, Any]:
    return {
        "update_id": 1,
        "callback_query": {
            "id": "cbq-1",
            "from": {"id": user},
            "message": {"message_id": 99, "chat": {"id": chat}},
            "data": data if data is not None else f"{action}:0:7:{sha}",
        },
    }


def ci_routes() -> dict[str, Route]:
    runs = load("actions_runs_green.json")
    deployments = load("deployments_preview.json")
    statuses = load("deployment_statuses_success.json")
    base = f"/repos/{FULL}"
    return {
        f"{base}/actions/runs": lambda _: json_ok(runs),
        f"{base}/deployments": lambda _: json_ok(deployments),
        f"{base}/deployments/901/statuses": lambda _: json_ok(statuses),
    }


def pr_body(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = load("pull_detail.json")
    body.update(changes)
    return body


class Env:
    def __init__(self, routes: dict[str, Route] | None = None) -> None:
        self.store = FakeStore()
        self.telegram = FakeTelegram()
        self.connect_calls = 0
        self.store_error: Exception | None = None
        self.routes: dict[str, Route] = {
            PULL: lambda _: json_ok(pr_body()),
            f"{PULL}/merge": lambda _: httpx.Response(200, json={"sha": "9" * 40, "merged": True}),
            **ci_routes(),
            **(routes or {}),
        }
        self.github: GitHubClient
        self.seen: list[str]
        self.github, self.seen = fake_client(self.routes)

    def connect(self) -> FakeStore:
        self.connect_calls += 1
        if self.store_error:
            raise self.store_error
        return self.store

    def deps(self, secret: str = SECRET) -> WebhookDeps:
        return WebhookDeps(
            github=self.github,
            connect_store=self.connect,
            telegram=self.telegram,
            chat_id=CHAT,
            expected_secret=secret,
            now=lambda: NOW,
        )

    def post(
        self,
        update: Any,
        headers: Mapping[str, str] | None = None,
        config: Config = CONFIG,
        raw: bytes | None = None,
    ) -> WebhookResponse:
        hdrs = {HEADER: SECRET} if headers is None else headers
        body = raw if raw is not None else json.dumps(update).encode()
        return handle_webhook(hdrs, body, self.deps(), config)

    def writes(self) -> list[str]:
        return [p for p in self.seen if "merge" in p or "comments" in p]


# -- secret ------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers", [{}, {HEADER: "wrong"}, {HEADER: ""}, {"X-Other": SECRET}], ids=str
)
def test_bad_secret_is_403_and_touches_nothing(headers: dict[str, str]) -> None:
    env = Env()
    resp = env.post(callback_update(), headers)
    assert resp == WebhookResponse(status=403, body=b"")
    assert env.seen == []
    assert env.telegram.calls == []
    assert env.connect_calls == 0


def test_bad_secret_beats_json_parsing() -> None:
    env = Env()
    assert env.post(None, {HEADER: "nope"}, raw=b"{not json").status == 403


def test_secret_header_lookup_is_case_insensitive() -> None:
    env = Env()
    resp = env.post({"update_id": 0}, {"x-telegram-bot-api-secret-token": SECRET})
    assert resp.status == 200


def test_empty_expected_secret_denies_everything() -> None:
    env = Env()
    resp = handle_webhook({HEADER: ""}, b"{}", env.deps(secret=""), CONFIG)
    assert resp.status == 403


def test_invalid_json_with_right_secret_is_400() -> None:
    env = Env()
    assert env.post(None, raw=b"{not json").status == 400
    assert env.post(None, raw=b"[1, 2]").status == 400
    assert env.post(None, raw=b"\xff\xfe").status == 400
    assert env.telegram.calls == []


# -- ignored / denied at the Telegram step -----------------------------------


def test_plain_message_is_ignored_silently() -> None:
    env = Env()
    resp = env.post({"update_id": 3, "message": {"text": "hi"}})
    assert resp.status == 200
    assert env.telegram.calls == []
    assert env.seen == []
    assert env.connect_calls == 0


def test_wrong_chat_gets_200_and_no_reply() -> None:
    env = Env()
    resp = env.post(callback_update(chat=777, user=777))
    assert resp.status == 200
    assert env.telegram.calls == []
    assert env.seen == []


@pytest.mark.parametrize("data", ["garbage", f"a:9:7:{PR_SHA}"], ids=["malformed", "repo-index"])
def test_malformed_or_unlisted_callback_is_answered_and_200(data: str) -> None:
    env = Env()
    resp = env.post(callback_update(data=data))
    assert resp.status == 200
    assert len(env.telegram.answers()) == 1
    assert "什么都没改" in env.telegram.answers()[0]
    assert env.seen == []
    assert env.connect_calls == 0


def test_denied_reply_failure_is_swallowed() -> None:
    env = Env()
    env.telegram.fail_all = True
    assert env.post(callback_update(data="garbage")).status == 200


# -- GitHub step -------------------------------------------------------------


def test_sha_mismatch_is_denied_before_the_store_opens() -> None:
    env = Env()
    resp = env.post(callback_update(sha="2" * 40))
    assert resp.status == 200
    assert "新提交" in env.telegram.answers()[0]
    assert env.connect_calls == 0
    assert env.writes() == []


def test_closed_pr_is_denied() -> None:
    env = Env({PULL: lambda _: json_ok(pr_body(state="closed"))})
    env.post(callback_update())
    assert "已经关闭" in env.telegram.answers()[0]
    assert env.connect_calls == 0


def test_ci_not_green_blocks_approve() -> None:
    runs = load("actions_runs_green.json")
    for run in runs["workflow_runs"]:
        if run["name"] == "smoke":
            run["status"] = "in_progress"
            run["conclusion"] = None
    env = Env({f"/repos/{FULL}/actions/runs": lambda _: json_ok(runs)})
    resp = env.post(callback_update("a"))
    assert resp.status == 200
    assert "检查还没全部通过" in env.telegram.answers()[0]
    assert env.writes() == []
    assert env.connect_calls == 0


def test_github_error_fetching_the_pr_says_nothing_changed() -> None:
    env = Env({PULL: lambda _: httpx.Response(500, json={})})
    resp = env.post(callback_update())
    assert resp.status == 200
    assert env.telegram.answers() == ["GitHub 暂时不可用，什么都没改"]
    assert env.connect_calls == 0
    assert env.writes() == []


def test_malformed_pr_body_says_github_unavailable() -> None:
    env = Env({PULL: lambda _: json_ok({"number": 7})})
    resp = env.post(callback_update())
    assert resp.status == 200
    assert env.telegram.answers() == ["GitHub 暂时不可用，什么都没改"]


# -- store step ----------------------------------------------------------------


def test_store_unavailable_means_no_merge() -> None:
    env = Env()
    env.store_error = StoreError("down")
    resp = env.post(callback_update())
    assert resp.status == 200
    assert env.telegram.answers() == ["数据库不可用，什么都没改"]
    assert env.writes() == []


# -- allowed path ------------------------------------------------------------


def test_approve_merges_closes_store_and_replies_under_the_original() -> None:
    env = Env()
    resp = env.post(callback_update("a"))
    assert resp.status == 200
    assert f"{PULL}/merge" in env.seen
    assert env.store.closed
    assert [c[0] for c in env.store.calls] == ["get", "create", "finish", "mark"]
    names = [c[0] for c in env.telegram.calls]
    assert names == ["answer", "remove_buttons", "send"]
    assert env.telegram.calls[1] == ("remove_buttons", CHAT, 99)
    _, chat, payload = env.telegram.calls[2]
    assert chat == CHAT
    assert payload["reply_parameters"] == {"message_id": 99}
    assert payload["parse_mode"] == "HTML"
    assert "已合并" in payload["text"]


def test_reply_adapter_escapes_html_and_replies_to_the_original() -> None:
    tg = FakeTelegram()
    TelegramReplyAdapter(tg).edit_message(CHAT, 99, "a<b>&")
    assert tg.calls == [
        ("remove_buttons", CHAT, 99),
        (
            "send",
            CHAT,
            {
                "text": "a&lt;b&gt;&amp;",
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "reply_parameters": {"message_id": 99},
            },
        ),
    ]


def test_reply_adapter_still_sends_when_removing_buttons_fails() -> None:
    class Flaky(FakeTelegram):
        def remove_buttons(self, chat_id: int, message_id: int) -> None:
            raise TelegramError("editMessageReplyMarkup", 400)

    tg = Flaky()
    TelegramReplyAdapter(tg).edit_message(CHAT, 99, "ok")
    assert [c[0] for c in tg.calls] == ["send"]


def test_reject_closes_the_pr() -> None:
    env = Env(
        {
            f"/repos/{FULL}/issues/7/comments": lambda _: httpx.Response(201, json={"id": 1}),
            PULL: lambda r: (
                json_ok(pr_body()) if r.method == "GET" else json_ok({"state": "closed"})
            ),
        }
    )
    resp = env.post(callback_update("r"))
    assert resp.status == 200
    assert "已拒绝" in next(c for c in env.telegram.calls if c[0] == "send")[2]["text"]


def test_telegram_failures_do_not_change_the_response() -> None:
    env = Env()
    env.telegram.fail_all = True
    assert env.post(callback_update("a")).status == 200
    assert f"{PULL}/merge" in env.seen


def test_unexpected_exception_is_caught_answered_and_logged_by_class_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = Env()

    def boom(_: httpx.Request) -> httpx.Response:
        raise RuntimeError("secret detail 123456:ABC")

    env.routes[PULL] = boom
    # fake_client captured the dict by reference, so the new route is live.
    caplog.set_level(logging.INFO)
    resp = env.post(callback_update())
    assert resp.status == 200
    assert env.telegram.answers() == ["出错了，请到 GitHub 看 PR 状态"]
    assert "123456:ABC" not in caplog.text


# -- logging -----------------------------------------------------------------


def test_one_info_line_with_category_only(caplog: pytest.LogCaptureFixture) -> None:
    env = Env()
    caplog.set_level(logging.INFO)
    env.post(callback_update("a"))
    lines = [r.getMessage() for r in caplog.records if r.name == "sre_agent.webhook"]
    assert lines == ["webhook: merged"]


def test_denied_log_has_reason_but_no_ids_or_secret(caplog: pytest.LogCaptureFixture) -> None:
    env = Env()
    caplog.set_level(logging.INFO)
    env.post(None, {HEADER: "bad"}, raw=b"{}")
    env.post(callback_update(chat=777, user=777))
    text = caplog.text
    assert "webhook: denied bad_secret" in text
    assert "webhook: denied wrong_chat" in text
    assert "777" not in text
    assert SECRET not in text


def test_duplicate_is_logged_as_duplicate(caplog: pytest.LogCaptureFixture) -> None:
    from sre_agent.store import ApprovalExists

    env = Env()
    existing = approval("approve", "merged", merge_sha="9" * 40)

    def dup(*_a: Any, **_k: Any) -> ApprovalRecord:
        raise ApprovalExists(existing)

    env.store.create_approval = dup  # type: ignore[method-assign]
    caplog.set_level(logging.INFO)
    env.post(callback_update("a"))
    assert "webhook: duplicate" in caplog.text
    assert env.writes() == []


# -- deps from env -------------------------------------------------------------

FULL_ENV = {
    "SRE_GITHUB_TOKEN": "gh-token",
    "TELEGRAM_BOT_TOKEN": "123:tok",
    "TELEGRAM_CHAT_ID": "42",
    "SRE_DATABASE_URL": "postgresql://u:p@h/db",
    "TELEGRAM_WEBHOOK_SECRET": SECRET,
}


def test_build_deps_reads_all_env_names_from_config() -> None:
    deps = build_webhook_deps(CONFIG, FULL_ENV)
    assert deps.chat_id == 42
    assert deps.expected_secret == SECRET


@pytest.mark.parametrize("name", sorted(FULL_ENV))
def test_missing_env_raises_with_the_name_only(name: str) -> None:
    env = {k: v for k, v in FULL_ENV.items() if k != name}
    with pytest.raises(MissingEnvError) as info:
        build_webhook_deps(CONFIG, env)
    assert info.value.name == name
    assert str(info.value) == name


def test_empty_webhook_secret_counts_as_missing() -> None:
    with pytest.raises(MissingEnvError) as info:
        build_webhook_deps(CONFIG, {**FULL_ENV, "TELEGRAM_WEBHOOK_SECRET": ""})
    assert info.value.name == "TELEGRAM_WEBHOOK_SECRET"


def test_non_numeric_chat_id_is_reported_by_name_not_value() -> None:
    with pytest.raises(MissingEnvError) as info:
        build_webhook_deps(CONFIG, {**FULL_ENV, "TELEGRAM_CHAT_ID": "abc"})
    assert info.value.name == "TELEGRAM_CHAT_ID"
    assert "abc" not in str(info.value)
