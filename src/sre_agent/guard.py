"""Approval guard: pure checks run before anything is merged. No I/O.

Two steps because the PR snapshot can only be fetched after the callback is
parsed: check_update (Telegram side) then check_pr (GitHub side).
"""

import hmac
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sre_agent.callback import Action, decode_callback
from sre_agent.config import Config, RepoRef
from sre_agent.models import CiStatus

DEPENDABOT = "dependabot[bot]"

DenyReason = Literal[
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
]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Callback(_Model):
    action: Action
    repo: RepoRef
    pr_number: int
    sha: str
    telegram_user_id: int
    callback_query_id: str
    message_id: int


class PRSnapshot(_Model):
    """The fields of GET /repos/{o}/{r}/pulls/{n} the guard needs."""

    repo: str = Field(pattern=r"^[^/\s]+/[^/\s]+$")  # 'owner/name'
    number: int
    state: Literal["open", "closed"]
    merged: bool
    author_login: str
    head_sha: str
    # GitHub's `mergeable`: False = conflicts, None = not computed yet (it is lazy).
    mergeable: bool | None = None


class Allowed(_Model):
    callback: Callback


class Denied(_Model):
    reason: DenyReason
    # Short and safe to log or show: never contains the webhook secret.
    detail: str = ""


def check_update(
    update: Mapping[str, Any],
    header_secret: str | None,
    expected_secret: str,
    chat_id: int,
    config: Config,
) -> Callback | Denied:
    # Secret first: an unauthenticated caller learns nothing about later checks.
    # Bytes, because compare_digest raises TypeError on non-ASCII str.
    # An empty configured secret would let an empty header through: treat it as a deny.
    if (
        not expected_secret
        or header_secret is None
        or not hmac.compare_digest(header_secret.encode("utf-8"), expected_secret.encode("utf-8"))
    ):
        return Denied(reason="bad_secret", detail="missing or wrong webhook secret")

    query = update.get("callback_query")
    if not isinstance(query, Mapping):
        return Denied(reason="not_a_callback", detail="update has no callback_query")
    message = query.get("message")
    sender = query.get("from")
    chat = message.get("chat") if isinstance(message, Mapping) else None
    msg_chat_id = chat.get("id") if isinstance(chat, Mapping) else None
    user_id = sender.get("id") if isinstance(sender, Mapping) else None
    data = query.get("data")
    query_id = query.get("id")
    message_id = message.get("message_id") if isinstance(message, Mapping) else None
    if (
        not _is_int(msg_chat_id)
        or not _is_int(user_id)
        or not isinstance(data, str)
        or not isinstance(query_id, str)
        or not _is_int(message_id)
    ):
        return Denied(reason="not_a_callback", detail="callback_query is missing fields")

    # The owner's private chat: chat id equals the owner's user id.
    if msg_chat_id != chat_id or user_id != chat_id:
        return Denied(reason="wrong_chat", detail=f"chat {msg_chat_id} user {user_id}")

    decoded = decode_callback(data)
    if decoded is None:
        return Denied(reason="malformed_callback", detail="callback_data did not parse")
    if decoded.repo_index >= len(config.repos):
        return Denied(reason="repo_not_allowlisted", detail=f"repo index {decoded.repo_index}")

    return Callback(
        action=decoded.action,
        repo=config.repos[decoded.repo_index],
        pr_number=decoded.pr_number,
        sha=decoded.sha,
        telegram_user_id=user_id,
        callback_query_id=query_id,
        message_id=message_id,
    )


def check_pr(callback: Callback, pr: PRSnapshot, ci: CiStatus) -> Allowed | Denied:
    full_name = f"{callback.repo.owner}/{callback.repo.name}"
    if pr.repo != full_name or pr.number != callback.pr_number:
        return Denied(reason="pr_mismatch", detail=f"got {pr.repo}#{pr.number}")
    if pr.merged or pr.state != "open":
        return Denied(reason="pr_not_open", detail=f"state {pr.state}, merged {pr.merged}")
    if pr.author_login != DEPENDABOT:
        return Denied(reason="author_not_dependabot", detail=f"author {pr.author_login}")
    if pr.head_sha != callback.sha:
        return Denied(reason="sha_mismatch", detail="a new commit was pushed after the message")
    # Only a definite False denies: None means GitHub has not computed it yet, and
    # the merge call itself is still safe (it refuses on its own).
    if callback.action == "a" and pr.mergeable is False:
        return Denied(reason="not_mergeable", detail="pull request has conflicts")
    # Rejecting is harmless, so only approve needs green checks on this exact sha.
    if callback.action == "a" and (ci.head_sha != callback.sha or ci.state != "green"):
        return Denied(reason="checks_not_green", detail=f"ci {ci.state} on {ci.head_sha[:7]}")
    return Allowed(callback=callback)


def _is_int(value: object) -> bool:
    # bool is an int subclass; a JSON true must not pass as a chat id.
    return isinstance(value, int) and not isinstance(value, bool)
