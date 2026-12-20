# ruff: noqa: RUF001  (owner-facing text is Chinese; full-width punctuation is intended)
"""Approval actions: what happens after the guard allowed a Telegram tap.

Order is the safety property (PRD): the approvals row is written *before* any
GitHub write, so a database failure means nothing is merged, and a second tap
finds the row and does nothing. The GitHub result is then recorded on the row.

merge_result has only pending/merged/refused/failed, so a rejection is stored as
decision='reject', merge_result='refused', refusal_reason='rejected by owner';
a rejection whose GitHub calls failed is 'failed'.

Dependencies are Protocols so tests use fakes. Logging carries ids and statuses
only: no tokens, no request or response bodies.
"""

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from sre_agent.config import RepoRef
from sre_agent.github import GitHubClient, GitHubError
from sre_agent.guard import Allowed, Denied, DenyReason, PRSnapshot
from sre_agent.models import ApprovalRecord, Decision, MergeResult, PRState, StoredSecurityPR
from sre_agent.store import ApprovalExists, StoreError

log = logging.getLogger(__name__)

# GitHub says "not mergeable" / "head changed" / "validation failed": a refusal,
# not an outage.
_REFUSAL_STATUSES = frozenset({405, 409, 422})
_REFUSED_TEXT = {
    405: "GitHub 不允许合并（通常是有冲突或检查没过），什么都没改",
    409: "PR 在你点击时有了新提交，什么都没改",
    422: "GitHub 拒绝了这次合并，什么都没改",
}
_REJECT_COMMENT = "Rejected via sre-agent. Closing so Dependabot does not reopen this version."
_TOAST_LIMIT = 200  # Telegram answerCallbackQuery text limit

OutcomeKind = Literal[
    "merged", "rejected", "refused", "failed", "duplicate", "db_error", "unknown_pr"
]


class Outcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: OutcomeKind
    message: str  # Chinese, shown to the owner
    merge_sha: str | None = None


class ApprovalStore(Protocol):
    def get_security_pr(self, repo: str, pr_number: int) -> StoredSecurityPR | None: ...

    def create_approval(
        self, pr_id: int, head_sha: str, decision: Decision, telegram_user_id: int
    ) -> ApprovalRecord: ...

    def finish_approval(
        self,
        approval_id: int,
        merge_result: MergeResult,
        merge_sha: str | None = None,
        refusal_reason: str | None = None,
    ) -> ApprovalRecord: ...

    def mark_pr_state(self, pr_id: int, state: PRState, at: datetime) -> None: ...


class TelegramReplies(Protocol):
    def answer_callback(self, callback_query_id: str, text: str) -> None: ...

    def edit_message(self, chat_id: int, message_id: int, text: str) -> None: ...


def snapshot_from_pr(repo: RepoRef, body: Mapping[str, Any]) -> PRSnapshot:
    """Build the guard's snapshot from GET /repos/{o}/{r}/pulls/{n}.

    `repo` comes from config, not the body: the guard compares it as a string
    with the allow-listed repo. Raises ValueError if the body is malformed.
    """
    try:
        return PRSnapshot(
            repo=f"{repo.owner}/{repo.name}",
            number=body["number"],
            state=body["state"],
            merged=body["merged"],
            author_login=body["user"]["login"],
            head_sha=body["head"]["sha"],
            mergeable=body.get("mergeable"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("malformed pull request body") from exc


_DENY_REPLIES: dict[DenyReason, str] = {
    "bad_secret": "请求未通过验证，已忽略。",
    "not_a_callback": "这不是按钮点击，已忽略。",
    "wrong_chat": "这个操作只允许机器人主人在私聊里执行。",
    "malformed_callback": "按钮数据无法识别，什么都没改。",
    "repo_not_allowlisted": "这个仓库不在允许列表里，什么都没改。",
    "pr_mismatch": "GitHub 返回的 PR 和按钮对不上，什么都没改。",
    "pr_not_open": "这个 PR 已经关闭或合并了，什么都没改。",
    "author_not_dependabot": "这个 PR 不是 Dependabot 提的，什么都没改。",
    "sha_mismatch": "PR 在消息发出后有了新提交，请等新的通知再操作，什么都没改。",
    "not_mergeable": "PR 和主分支有冲突，等 Dependabot 更新后会收到新通知。什么都没改",
    "checks_not_green": "检查还没全部通过，不能合并，什么都没改。",
}


def deny_reply(denied: Denied) -> str:
    """Chinese reply for a guard denial. Never includes `detail` (may hold ids)."""
    return _DENY_REPLIES[denied.reason]


def handle(
    allowed: Allowed,
    chat_id: int,
    store: ApprovalStore,
    github: GitHubClient,
    telegram: TelegramReplies,
    now: Callable[[], datetime],
) -> Outcome:
    cb = allowed.callback
    outcome = _decide(allowed, store, github, now)
    # db_error / unknown_pr: leave the message alone so its buttons stay usable
    # for a retry (editing the text would drop the inline keyboard).
    edit = outcome.kind not in ("db_error", "unknown_pr")
    _telegram(telegram.answer_callback, cb.callback_query_id, outcome.message[:_TOAST_LIMIT])
    if edit:
        _telegram(telegram.edit_message, chat_id, cb.message_id, outcome.message)
    return outcome


def _decide(
    allowed: Allowed, store: ApprovalStore, github: GitHubClient, now: Callable[[], datetime]
) -> Outcome:
    cb = allowed.callback
    repo = f"{cb.repo.owner}/{cb.repo.name}"
    try:
        pr = store.get_security_pr(repo, cb.pr_number)
    except StoreError as exc:
        return _db_error(exc)
    if pr is None:
        log.warning("callback for unknown PR %s#%d", repo, cb.pr_number)
        return Outcome(kind="unknown_pr", message="未知的 PR，什么都没改。")

    decision: Decision = "approve" if cb.action == "a" else "reject"
    try:
        record = store.create_approval(pr.id, cb.sha, decision, cb.telegram_user_id)
    except ApprovalExists as exc:
        return _duplicate(exc.existing)
    except StoreError as exc:
        return _db_error(exc)

    if decision == "approve":
        return _approve(record, pr, repo, cb.pr_number, cb.sha, store, github, now)
    return _reject(record, pr, repo, cb.pr_number, store, github, now)


def _approve(
    record: ApprovalRecord,
    pr: StoredSecurityPR,
    repo: str,
    number: int,
    sha: str,
    store: ApprovalStore,
    github: GitHubClient,
    now: Callable[[], datetime],
) -> Outcome:
    try:
        # `sha` makes GitHub refuse the merge if the head moved after the tap.
        body = github.put_json(
            f"/repos/{repo}/pulls/{number}/merge", {"merge_method": "squash", "sha": sha}
        )
    except GitHubError as exc:
        result: MergeResult = "refused" if exc.status in _REFUSAL_STATUSES else "failed"
        reason = f"github {exc.status}"
        _bookkeep(lambda: store.finish_approval(record.id, result, refusal_reason=reason))
        if result == "refused":
            message = _REFUSED_TEXT.get(exc.status, "GitHub 拒绝了这次合并，什么都没改")
        else:
            message = f"合并失败：GitHub {_status(exc.status)}，什么都没改"
        return Outcome(kind=result, message=message)

    raw = body.get("sha") if isinstance(body, dict) else None
    merge_sha = raw if isinstance(raw, str) and raw else None
    if merge_sha is None:
        log.warning("merge of %s#%d succeeded but returned no sha; row left pending", repo, number)
    else:
        _bookkeep(lambda: store.finish_approval(record.id, "merged", merge_sha=merge_sha))
    _bookkeep(lambda: store.mark_pr_state(pr.id, "merged", now()))
    short = merge_sha[:7] if merge_sha else "?"
    return Outcome(kind="merged", message=f"已合并 ✅ {short}", merge_sha=merge_sha)


def _reject(
    record: ApprovalRecord,
    pr: StoredSecurityPR,
    repo: str,
    number: int,
    store: ApprovalStore,
    github: GitHubClient,
    now: Callable[[], datetime],
) -> Outcome:
    try:
        github.post_json(f"/repos/{repo}/issues/{number}/comments", {"body": _REJECT_COMMENT})
        github.patch_json(f"/repos/{repo}/pulls/{number}", {"state": "closed"})
    except GitHubError as exc:
        reason = f"github {exc.status}"
        _bookkeep(lambda: store.finish_approval(record.id, "failed", refusal_reason=reason))
        return Outcome(kind="failed", message=f"拒绝失败：GitHub {_status(exc.status)}")
    _bookkeep(
        lambda: store.finish_approval(record.id, "refused", refusal_reason="rejected by owner")
    )
    _bookkeep(lambda: store.mark_pr_state(pr.id, "closed", now()))
    return Outcome(kind="rejected", message="已拒绝并关闭")


def _duplicate(existing: ApprovalRecord) -> Outcome:
    if existing.decision == "reject":
        text = "已拒绝过，这个 PR 不会再合并"
        if existing.merge_result == "failed":
            text = f"之前的拒绝操作失败了（{existing.refusal_reason}）"
    elif existing.merge_result == "merged":
        short = (existing.merge_sha or "?")[:7]
        text = f"已合并过 ✅ {short}"
    elif existing.merge_result == "pending":
        text = "之前的点击还在处理中，请稍后再看"
    else:
        text = f"之前的合并没有成功（{existing.refusal_reason}），什么都没改"
    return Outcome(kind="duplicate", message=text, merge_sha=existing.merge_sha)


def _db_error(exc: StoreError) -> Outcome:
    log.error("approval store unavailable: %s", type(exc).__name__)
    return Outcome(kind="db_error", message="数据库不可用，没有合并，什么都没改。请稍后再点。")


def _status(status: int) -> str:
    return str(status) if status else "无响应"


def _bookkeep(op: Callable[[], object]) -> None:
    """Record a result after GitHub already acted. A failure must not hide that result."""
    try:
        op()
    except Exception as exc:  # the GitHub outcome stands whatever broke here
        log.warning("recording the GitHub result failed: %s", type(exc).__name__)


def _telegram(call: Callable[..., None], *args: Any) -> None:
    try:
        call(*args)
    except Exception as exc:  # the GitHub action already happened
        log.warning("telegram reply failed: %s", type(exc).__name__)
