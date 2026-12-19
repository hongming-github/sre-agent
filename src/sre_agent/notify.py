"""Notification dedupe: send only when something changed since the last message."""

from collections.abc import Callable
from datetime import datetime
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from sre_agent.models import CiState, NotificationKind, NotificationRecord


class NotificationSink(Protocol):
    """The slice of Store that notify_once needs (same signatures, so Store fits)."""

    def last_notification(self, pr_id: int) -> NotificationRecord | None: ...

    def record_notification(
        self,
        pr_id: int | None,
        kind: NotificationKind,
        head_sha: str | None = None,
        ci_state: CiState | None = None,
        telegram_message_id: int | None = None,
        sent_at: datetime | None = None,
    ) -> int: ...


class NotifyDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    send: bool
    reason: Literal["first", "new_sha", "ci_changed", "unchanged"]


def should_notify(
    last: NotificationRecord | None, head_sha: str, ci_state: CiState
) -> NotifyDecision:
    if last is None:
        return NotifyDecision(send=True, reason="first")
    if last.head_sha != head_sha:
        return NotifyDecision(send=True, reason="new_sha")
    if last.ci_state != ci_state:
        return NotifyDecision(send=True, reason="ci_changed")
    return NotifyDecision(send=False, reason="unchanged")


def notify_once(
    store: NotificationSink,
    pr_id: int,
    kind: NotificationKind,
    head_sha: str,
    ci_state: CiState,
    send: Callable[[], int],
) -> NotifyDecision:
    decision = should_notify(store.last_notification(pr_id), head_sha, ci_state)
    if decision.send:
        # Record only after a successful send: a failed send must be retried next run.
        message_id = send()
        store.record_notification(
            pr_id, kind, head_sha=head_sha, ci_state=ci_state, telegram_message_id=message_id
        )
    return decision
