# ruff: noqa: RUF001  (owner-facing text is Chinese; full-width punctuation is intended)
"""Telegram webhook core (plan task 20): testable, no HTTP server code.

`handle_webhook(headers, body, deps, config)` returns a status and a body.
Order, which is the safety property:

1. Secret header. Wrong or missing: 403 and nothing else (no JSON parsing, no
   Telegram, GitHub or database call).
2. Parse the update, `guard.check_update` (chat, repo allowlist, callback_data).
3. Fetch the PR and its CI, `guard.check_pr`.
4. Open the store, `actions.handle`, close the store.

Once the secret matched, the answer is always 200 (400 for a body that is not a
JSON object), so Telegram does not retry a callback that was already handled.
A misconfigured deploy is the opposite: `build_webhook_deps` raises
MissingEnvError and the caller answers 503 to every POST.

Logging: one INFO line per request, category only. Never ids, tokens, bodies or
headers. Exceptions are logged by class name only (messages can echo URLs).
"""

import hmac
import html
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from sre_agent.actions import ApprovalStore, deny_reply, handle, snapshot_from_pr
from sre_agent.ci import ci_status
from sre_agent.config import Config
from sre_agent.github import GitHubClient, GitHubError
from sre_agent.guard import Allowed, Callback, Denied, check_pr, check_update
from sre_agent.store import Store, StoreError
from sre_agent.telegram import TelegramClient

log = logging.getLogger(__name__)

SECRET_HEADER = "x-telegram-bot-api-secret-token"

_GITHUB_DOWN = "GitHub 暂时不可用，什么都没改"
_DB_DOWN = "数据库不可用，什么都没改"
_UNEXPECTED = "出错了，请到 GitHub 看 PR 状态"  # may come after a merge


class MissingEnvError(Exception):
    """A required environment variable is missing or unusable. Only its name is kept."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


@dataclass(frozen=True)
class WebhookResponse:
    status: int
    body: bytes = b""


class ClosableStore(ApprovalStore, Protocol):
    def close(self) -> None: ...


class WebhookTelegram(Protocol):
    def answer_callback(self, callback_query_id: str, text: str) -> None: ...

    def remove_buttons(self, chat_id: int, message_id: int) -> None: ...

    def send_message(self, chat_id: int | str, payload: dict[str, Any]) -> int: ...


@dataclass(frozen=True)
class WebhookDeps:
    github: GitHubClient
    connect_store: Callable[[], ClosableStore]
    telegram: WebhookTelegram
    chat_id: int
    expected_secret: str
    now: Callable[[], datetime]


class TelegramReplyAdapter:
    """`actions.TelegramReplies` that keeps the original message.

    "Edit the message" means: drop its buttons, then send the outcome as a new
    message replying to it, so the facts and the explanation stay readable.
    """

    def __init__(self, telegram: WebhookTelegram) -> None:
        self._telegram = telegram

    def answer_callback(self, callback_query_id: str, text: str) -> None:
        self._telegram.answer_callback(callback_query_id, text)

    def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        try:
            self._telegram.remove_buttons(chat_id, message_id)
        except Exception as exc:  # the outcome message matters more than the keyboard
            log.warning("webhook: remove_buttons failed: %s", type(exc).__name__)
        self._telegram.send_message(
            chat_id,
            {
                "text": html.escape(text),
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "reply_parameters": {"message_id": message_id},
            },
        )


def _require(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not value:
        raise MissingEnvError(name)
    return value


def build_webhook_deps(config: Config, env: Mapping[str, str]) -> WebhookDeps:
    github_token = _require(env, config.github.token_env)
    telegram_token = _require(env, config.telegram.token_env)
    chat_id_raw = _require(env, config.telegram.chat_id_env)
    database_url = _require(env, config.database.url_env)
    secret = _require(env, config.telegram.webhook_secret_env)
    try:
        chat_id = int(chat_id_raw)
    except ValueError:
        raise MissingEnvError(config.telegram.chat_id_env) from None  # never echo the value
    return WebhookDeps(
        github=GitHubClient(github_token, config.github),
        connect_store=lambda: Store.connect(database_url),
        telegram=TelegramClient(telegram_token),
        chat_id=chat_id,
        expected_secret=secret,
        now=lambda: datetime.now(UTC),
    )


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _secret_ok(header: str | None, expected: str) -> bool:
    # Same rule as guard.check_update: bytes (compare_digest rejects non-ASCII str),
    # and an empty configured secret never matches.
    return (
        bool(expected)
        and header is not None
        and hmac.compare_digest(header.encode("utf-8"), expected.encode("utf-8"))
    )


def _query_id(update: Mapping[str, Any]) -> str | None:
    query = update.get("callback_query")
    value = query.get("id") if isinstance(query, Mapping) else None
    return value if isinstance(value, str) else None


def _answer(deps: WebhookDeps, query_id: str | None, text: str) -> None:
    if query_id is None:
        return
    try:
        deps.telegram.answer_callback(query_id, text)
    except Exception as exc:  # best effort: the owner just sees a spinner
        log.warning("webhook: answer failed: %s", type(exc).__name__)


def handle_webhook(
    headers: Mapping[str, str], body: bytes, deps: WebhookDeps, config: Config
) -> WebhookResponse:
    header_secret = _header(headers, SECRET_HEADER)
    if not _secret_ok(header_secret, deps.expected_secret):
        log.info("webhook: denied bad_secret")
        return WebhookResponse(403)

    try:
        update = json.loads(body)
    except ValueError:  # includes UnicodeDecodeError
        update = None
    if not isinstance(update, dict):
        log.info("webhook: bad_body")
        return WebhookResponse(400)

    query_id = _query_id(update)
    try:
        _process(update, header_secret, deps, config, query_id)
    except Exception as exc:
        log.error("webhook: unexpected %s", type(exc).__name__)
        _answer(deps, query_id, _UNEXPECTED)
    return WebhookResponse(200)


def _process(
    update: dict[str, Any],
    header_secret: str | None,
    deps: WebhookDeps,
    config: Config,
    query_id: str | None,
) -> None:
    checked = check_update(update, header_secret, deps.expected_secret, deps.chat_id, config)
    if isinstance(checked, Denied):
        log.info("webhook: denied %s", checked.reason)
        # Strangers get no reply; messages to the bot are ignored silently.
        if checked.reason not in ("wrong_chat", "not_a_callback", "bad_secret"):
            _answer(deps, query_id, deny_reply(checked))
        return

    allowed = _check_pr(checked, deps, config)
    if allowed is None:
        return
    if isinstance(allowed, Denied):
        log.info("webhook: denied %s", allowed.reason)
        _answer(deps, query_id, deny_reply(allowed))
        return

    try:
        store = deps.connect_store()
    except StoreError as exc:
        log.error("webhook: db_error %s", type(exc).__name__)
        _answer(deps, query_id, _DB_DOWN)
        return
    try:
        outcome = handle(
            allowed,
            deps.chat_id,
            store,
            deps.github,
            TelegramReplyAdapter(deps.telegram),
            deps.now,
        )
    finally:
        try:
            store.close()
        except Exception as exc:  # the work is done; a failed close changes nothing
            log.warning("webhook: store close failed: %s", type(exc).__name__)
    log.info("webhook: %s", outcome.kind)


def _check_pr(callback: Callback, deps: WebhookDeps, config: Config) -> Allowed | Denied | None:
    """Guard's GitHub step. None means GitHub failed (already answered)."""
    repo = f"{callback.repo.owner}/{callback.repo.name}"
    try:
        body = deps.github.get_json(f"/repos/{repo}/pulls/{callback.pr_number}")
        snapshot = snapshot_from_pr(callback.repo, body)
        ci = ci_status(deps.github, repo, snapshot.head_sha, config.ci)
    except (GitHubError, ValueError) as exc:
        log.info("webhook: github_error %s", type(exc).__name__)
        _answer(deps, callback.callback_query_id, _GITHUB_DOWN)
        return None
    return check_pr(callback, snapshot, ci)
