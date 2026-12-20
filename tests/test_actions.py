# ruff: noqa: RUF001  (expected texts are Chinese; full-width punctuation is intended)
"""Approval actions: fakes for the store and Telegram, GitHub over MockTransport."""

import json
import logging
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from github_fakes import Route, fake_client, load
from sre_agent.actions import (
    ApprovalStore,
    Outcome,
    TelegramReplies,
    deny_reply,
    handle,
    snapshot_from_pr,
)
from sre_agent.callback import Action
from sre_agent.config import RepoRef
from sre_agent.guard import Allowed, Callback, Denied, DenyReason, PRSnapshot, check_pr
from sre_agent.models import (
    ApprovalRecord,
    CiStatus,
    Decision,
    MergeResult,
    PRState,
    StoredSecurityPR,
)
from sre_agent.store import ApprovalExists, Store, StoreError

SHA = "1" * 40
MERGE_SHA = "9" * 40
CHAT = 42
NOW = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)
REPO = RepoRef(owner="o", name="a")
PULL = "/repos/o/a/pulls/7"


def stored_pr() -> StoredSecurityPR:
    return StoredSecurityPR(
        id=5,
        repo="o/a",
        pr_number=7,
        head_sha=SHA,
        package="next",
        ecosystem="npm",
        from_version="16.5.1",
        to_version="16.5.2",
        severity="high",
        ghsa_ids=("GHSA-aaaa-aaaa-aaaa",),
        cve_ids=(),
        scope=None,
        relationship=None,
        advisory_published_at=None,
        pr_opened_at=NOW,
        state="open",
        first_seen_at=NOW,
        updated_at=NOW,
        merged_at=None,
        closed_at=None,
    )


def approval(
    decision: Decision = "approve",
    result: MergeResult = "pending",
    *,
    merge_sha: str | None = None,
    reason: str | None = None,
) -> ApprovalRecord:
    return ApprovalRecord(
        id=11,
        security_pr_id=5,
        head_sha=SHA,
        decision=decision,
        telegram_user_id=CHAT,
        decided_at=NOW,
        merge_result=result,
        refusal_reason=reason,
        merge_sha=merge_sha,
        updated_at=NOW,
    )


class FakeStore:
    def __init__(self) -> None:
        self.pr: StoredSecurityPR | None = stored_pr()
        self.create_error: StoreError | None = None
        self.finish_error: StoreError | None = None
        self.mark_error: StoreError | None = None
        self.calls: list[tuple[Any, ...]] = []

    def get_security_pr(self, repo: str, pr_number: int) -> StoredSecurityPR | None:
        self.calls.append(("get", repo, pr_number))
        return self.pr

    def create_approval(
        self, pr_id: int, head_sha: str, decision: Decision, telegram_user_id: int
    ) -> ApprovalRecord:
        self.calls.append(("create", pr_id, head_sha, decision, telegram_user_id))
        if self.create_error:
            raise self.create_error
        return approval(decision)

    def finish_approval(
        self,
        approval_id: int,
        merge_result: MergeResult,
        merge_sha: str | None = None,
        refusal_reason: str | None = None,
    ) -> ApprovalRecord:
        self.calls.append(("finish", approval_id, merge_result, merge_sha, refusal_reason))
        if self.finish_error:
            raise self.finish_error
        return approval(result=merge_result)

    def mark_pr_state(self, pr_id: int, state: PRState, at: datetime) -> None:
        self.calls.append(("mark", pr_id, state, at))
        if self.mark_error:
            raise self.mark_error

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def call(self, name: str) -> tuple[Any, ...]:
        return next(c for c in self.calls if c[0] == name)


class FakeTelegram:
    def __init__(self) -> None:
        self.answers: list[tuple[str, str]] = []
        self.edits: list[tuple[int, int, str]] = []
        self.fail = False

    def answer_callback(self, callback_query_id: str, text: str) -> None:
        if self.fail:
            raise RuntimeError("telegram down")
        self.answers.append((callback_query_id, text))

    def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        if self.fail:
            raise RuntimeError("telegram down")
        self.edits.append((chat_id, message_id, text))


def allowed(action: Action = "a") -> Allowed:
    return Allowed(
        callback=Callback(
            action=action,
            repo=REPO,
            pr_number=7,
            sha=SHA,
            telegram_user_id=CHAT,
            callback_query_id="cbq-1",
            message_id=99,
        )
    )


def ok(body: dict[str, Any], status: int = 200) -> Route:
    return lambda _: httpx.Response(status, json=body)


def fail(status: int) -> Route:
    return lambda _: httpx.Response(status, json={"message": "nope"})


def run(
    action: Action = "a",
    *,
    routes: dict[str, Route] | None = None,
    store: FakeStore | None = None,
    telegram: FakeTelegram | None = None,
) -> tuple[Outcome, FakeStore, FakeTelegram, list[str]]:
    store = store or FakeStore()
    telegram = telegram or FakeTelegram()
    client, seen = fake_client(routes or {})
    outcome = handle(allowed(action), CHAT, store, client, telegram, lambda: NOW)
    return outcome, store, telegram, seen


MERGE_OK = {f"{PULL}/merge": ok({"sha": MERGE_SHA, "merged": True, "message": "merged"})}
REJECT_OK = {"/repos/o/a/issues/7/comments": ok({"id": 1}, 201), PULL: ok({"state": "closed"})}


# -- protocols ---------------------------------------------------------------


def test_store_and_fakes_conform_to_the_protocols() -> None:
    def takes(_: ApprovalStore) -> None: ...

    def takes_tg(_: TelegramReplies) -> None: ...

    takes(FakeStore())
    takes_tg(FakeTelegram())

    # Store itself: a typed assignment mypy checks (never called, no database).
    def widen(s: Store) -> ApprovalStore:
        return s

    assert callable(widen)


# -- snapshot_from_pr -----------------------------------------------------------


def test_snapshot_from_a_real_pull_body_passes_the_guard() -> None:
    snap = snapshot_from_pr(REPO, load("pull_detail.json"))
    assert snap == PRSnapshot(
        repo="o/a",
        number=7,
        state="open",
        merged=False,
        author_login="dependabot[bot]",
        head_sha=SHA,
        mergeable=True,
    )
    cb = allowed().callback
    ci = CiStatus(head_sha=SHA, state="green")
    assert isinstance(check_pr(cb, snap, ci), Allowed)


def test_snapshot_repo_comes_from_config_not_the_body() -> None:
    body = load("pull_detail.json")
    body["head"]["repo"]["full_name"] = "fork/elsewhere"
    assert snapshot_from_pr(REPO, body).repo == "o/a"


@pytest.mark.parametrize(("raw", "expected"), [(True, True), (False, False), (None, None)])
def test_snapshot_records_mergeable_as_given(raw: bool | None, expected: bool | None) -> None:
    body = load("pull_detail.json")
    body["mergeable"] = raw
    assert snapshot_from_pr(REPO, body).mergeable is expected


def test_snapshot_without_mergeable_field_is_none() -> None:
    body = load("pull_detail.json")
    del body["mergeable"]
    assert snapshot_from_pr(REPO, body).mergeable is None


def test_not_mergeable_reply_is_plain_and_fits_a_toast() -> None:
    text = deny_reply(Denied(reason="not_mergeable"))
    assert text == "PR 和主分支有冲突，等 Dependabot 更新后会收到新通知。什么都没改"
    assert len(text) <= 200


@pytest.mark.parametrize("breaker", ["number", "state", "merged", "user", "head"])
def test_snapshot_rejects_malformed_bodies(breaker: str) -> None:
    body = load("pull_detail.json")
    del body[breaker]
    with pytest.raises(ValueError, match="pull request body"):
        snapshot_from_pr(REPO, body)


# -- approve -----------------------------------------------------------------------


def test_approve_writes_approval_then_squash_merges_with_sha() -> None:
    requests: list[httpx.Request] = []

    def merge(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"sha": MERGE_SHA, "merged": True})

    out, store, tg, seen = run(routes={f"{PULL}/merge": merge})
    assert out.kind == "merged" and out.merge_sha == MERGE_SHA
    assert seen == [f"{PULL}/merge"]
    assert requests[0].method == "PUT"
    assert json.loads(requests[0].content) == {"merge_method": "squash", "sha": SHA}
    assert store.names() == ["get", "create", "finish", "mark"]  # approval row before the merge
    assert store.call("get")[1:] == ("o/a", 7)
    assert store.call("create")[1:] == (5, SHA, "approve", CHAT)
    assert store.call("finish")[1:] == (11, "merged", MERGE_SHA, None)
    assert store.call("mark")[1:] == (5, "merged", NOW)
    assert tg.answers[0][0] == "cbq-1"
    assert tg.edits == [(CHAT, 99, out.message)]
    assert "已合并" in out.message and MERGE_SHA[:7] in out.message


def test_merge_is_not_attempted_before_the_approval_row_exists() -> None:
    store = FakeStore()
    order: list[str] = []
    create = store.create_approval

    def spy(*a: Any, **k: Any) -> ApprovalRecord:
        order.append("create")
        return create(*a, **k)

    store.create_approval = spy  # type: ignore[method-assign]

    def merge(_: httpx.Request) -> httpx.Response:
        order.append("merge")
        return httpx.Response(200, json={"sha": MERGE_SHA})

    run(routes={f"{PULL}/merge": merge}, store=store)
    assert order == ["create", "merge"]


REFUSED_TEXT = {
    405: "GitHub 不允许合并（通常是有冲突或检查没过），什么都没改",
    409: "PR 在你点击时有了新提交，什么都没改",
    422: "GitHub 拒绝了这次合并，什么都没改",
}


@pytest.mark.parametrize("status", [405, 409, 422])
def test_merge_refused_by_github_is_refused(status: int) -> None:
    out, store, tg, seen = run(routes={f"{PULL}/merge": fail(status)})
    assert out.kind == "refused"
    assert "什么都没改" in out.message and str(status) not in out.message
    assert out.message == REFUSED_TEXT[status]
    assert store.call("finish")[1:] == (11, "refused", None, f"github {status}")
    assert "mark" not in store.names()
    assert seen == [f"{PULL}/merge"]
    assert tg.edits[0][2] == out.message


@pytest.mark.parametrize("status", [500, 403, 0])
def test_merge_api_error_is_failed_and_changes_nothing_else(status: int) -> None:
    def route(request: httpx.Request) -> httpx.Response:
        if status == 0:
            raise httpx.ConnectTimeout("boom", request=request)
        return httpx.Response(status)

    out, store, tg, seen = run(routes={f"{PULL}/merge": route})
    assert out.kind == "failed"
    assert "合并失败" in out.message and "什么都没改" in out.message
    assert store.call("finish")[1:] == (11, "failed", None, f"github {status}")
    assert "mark" not in store.names()
    assert seen == [f"{PULL}/merge"]  # no close call, no comment
    assert tg.edits[0][2] == out.message


def test_finish_failure_after_merge_still_reports_merged_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = FakeStore()
    store.finish_error = StoreError("db gone")
    with caplog.at_level(logging.WARNING):
        out, _, tg, seen = run(routes=MERGE_OK, store=store)
    assert out.kind == "merged" and out.merge_sha == MERGE_SHA
    assert "已合并" in tg.edits[0][2]
    assert len(seen) == 1  # no retry
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_mark_pr_state_failure_after_merge_still_reports_merged() -> None:
    store = FakeStore()
    store.mark_error = StoreError("db gone")
    out, _, _, _ = run(routes=MERGE_OK, store=store)
    assert out.kind == "merged"


def test_merge_response_without_sha_still_reports_merged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        out, store, _, _ = run(routes={f"{PULL}/merge": ok({"merged": True})})
    assert out.kind == "merged" and out.merge_sha is None
    assert "finish" not in store.names()  # a merged row needs a merge sha
    assert any(r.levelno == logging.WARNING for r in caplog.records)


# -- reject ------------------------------------------------------------------------


def test_reject_comments_then_closes_in_that_order() -> None:
    requests: list[httpx.Request] = []

    def record(body: dict[str, Any], status: int) -> Route:
        def route(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(status, json=body)

        return route

    routes = {
        "/repos/o/a/issues/7/comments": record({"id": 1}, 201),
        PULL: record({"state": "closed"}, 200),
    }
    out, store, tg, seen = run("r", routes=routes)
    assert seen == ["/repos/o/a/issues/7/comments", PULL]
    assert (requests[0].method, requests[1].method) == ("POST", "PATCH")
    assert "Dependabot" in json.loads(requests[0].content)["body"]
    assert json.loads(requests[1].content) == {"state": "closed"}
    assert out.kind == "rejected" and out.message == "已拒绝并关闭"
    assert store.call("create")[3] == "reject"
    assert store.call("finish")[1:] == (11, "refused", None, "rejected by owner")
    assert store.call("mark")[1:] == (5, "closed", NOW)
    assert tg.edits == [(CHAT, 99, out.message)]


def test_reject_comment_error_does_not_close() -> None:
    routes = {"/repos/o/a/issues/7/comments": fail(500), PULL: ok({})}
    out, store, _, seen = run("r", routes=routes)
    assert out.kind == "failed" and "拒绝失败" in out.message
    assert seen == ["/repos/o/a/issues/7/comments"]
    assert store.call("finish")[1:] == (11, "failed", None, "github 500")
    assert "mark" not in store.names()


def test_reject_close_error_is_failed() -> None:
    routes = {"/repos/o/a/issues/7/comments": ok({"id": 1}, 201), PULL: fail(422)}
    out, store, _, _ = run("r", routes=routes)
    assert out.kind == "failed"
    assert store.call("finish")[1:] == (11, "failed", None, "github 422")
    assert "mark" not in store.names()


# -- idempotency / store failures -------------------------------------------------------


@pytest.mark.parametrize(
    ("existing", "expect"),
    [
        (approval("approve", "merged", merge_sha=MERGE_SHA), "已合并"),
        (approval("approve", "pending"), "处理中"),
        (approval("approve", "refused", reason="github 409"), "github 409"),
        (approval("approve", "failed", reason="github 500"), "github 500"),
        (approval("reject", "refused", reason="rejected by owner"), "已拒绝"),
    ],
)
@pytest.mark.parametrize("action", ["a", "r"])
def test_existing_decision_touches_nothing_and_reports_it(
    existing: ApprovalRecord, expect: str, action: Action
) -> None:
    store = FakeStore()
    store.create_error = ApprovalExists(existing)
    out, _, tg, seen = run(action, store=store)
    assert out.kind == "duplicate"
    assert expect in out.message
    assert seen == []  # no GitHub call at all
    assert store.names() == ["get", "create"]
    assert tg.answers and tg.edits[0][2] == out.message


def test_approve_after_reject_does_not_merge() -> None:
    store = FakeStore()
    store.create_error = ApprovalExists(approval("reject", "refused", reason="rejected by owner"))
    out, _, _, seen = run("a", store=store)
    assert out.kind == "duplicate" and "已拒绝" in out.message
    assert seen == []


def test_double_approve_second_tap_makes_no_second_merge() -> None:
    store = FakeStore()
    merges: list[int] = []

    def merge(_: httpx.Request) -> httpx.Response:
        merges.append(1)
        return httpx.Response(200, json={"sha": MERGE_SHA})

    client, _ = fake_client({f"{PULL}/merge": merge})
    tg = FakeTelegram()
    first = handle(allowed(), CHAT, store, client, tg, lambda: NOW)
    store.create_error = ApprovalExists(approval("approve", "merged", merge_sha=MERGE_SHA))
    second = handle(allowed(), CHAT, store, client, tg, lambda: NOW)
    assert (first.kind, second.kind) == ("merged", "duplicate")
    assert merges == [1]
    assert MERGE_SHA[:7] in second.message


def test_database_failure_on_create_approval_makes_no_github_call() -> None:
    store = FakeStore()
    store.create_error = StoreError("connection refused")
    out, _, tg, seen = run(store=store)
    assert out.kind == "db_error"
    assert "数据库" in out.message and "没有合并" in out.message
    assert seen == []
    assert store.names() == ["get", "create"]
    assert tg.answers  # the user is told


def test_database_failure_on_lookup_makes_no_github_call() -> None:
    store = FakeStore()

    def boom(_repo: str, _number: int) -> StoredSecurityPR | None:
        raise StoreError("down")

    store.get_security_pr = boom  # type: ignore[method-assign,assignment]
    out, _, _, seen = run(store=store)
    assert out.kind == "db_error" and seen == []


def test_unknown_pr_does_nothing() -> None:
    store = FakeStore()
    store.pr = None
    out, _, tg, seen = run(store=store)
    assert out.kind == "unknown_pr"
    assert store.names() == ["get"]
    assert seen == []
    assert tg.answers


# -- telegram ---------------------------------------------------------------------------


def test_telegram_failure_does_not_raise_and_outcome_is_still_returned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tg = FakeTelegram()
    tg.fail = True
    with caplog.at_level(logging.WARNING):
        out, store, _, _ = run(routes=MERGE_OK, telegram=tg)
    assert out.kind == "merged"
    assert store.call("finish")[2] == "merged"
    assert caplog.records


def test_logs_never_contain_the_token(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        run(routes={f"{PULL}/merge": fail(409)})
    assert "test-token" not in caplog.text


# -- deny_reply ----------------------------------------------------------------------------

ALL_REASONS: tuple[DenyReason, ...] = (
    "bad_secret",
    "not_a_callback",
    "wrong_chat",
    "malformed_callback",
    "repo_not_allowlisted",
    "pr_mismatch",
    "pr_not_open",
    "author_not_dependabot",
    "sha_mismatch",
    "not_mergeable",
    "checks_not_green",
)


@pytest.mark.parametrize("reason", ALL_REASONS)
def test_every_deny_reason_has_a_chinese_reply(reason: DenyReason) -> None:
    text = deny_reply(Denied(reason=reason, detail="x"))
    assert text
    assert any("\u4e00" <= ch <= "\u9fff" for ch in text)


def test_deny_reasons_list_is_complete() -> None:
    from typing import get_args

    assert set(ALL_REASONS) == set(get_args(DenyReason))


def test_deny_reply_never_leaks_the_detail() -> None:
    assert "SECRET-DETAIL" not in deny_reply(Denied(reason="bad_secret", detail="SECRET-DETAIL"))
