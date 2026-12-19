from datetime import UTC, datetime
from typing import Any

import pytest

from sre_agent.models import CiState, NotificationKind, NotificationRecord
from sre_agent.notify import NotificationSink, notify_once, should_notify
from sre_agent.store import Store

SHA = "a" * 40
OTHER_SHA = "b" * 40


class FakeStore:
    def __init__(self, last: NotificationRecord | None = None) -> None:
        self.last = last
        self.recorded: list[dict[str, Any]] = []

    def last_notification(self, pr_id: int) -> NotificationRecord | None:  # noqa: ARG002
        return self.last

    def record_notification(
        self,
        pr_id: int | None,
        kind: NotificationKind,
        head_sha: str | None = None,
        ci_state: CiState | None = None,
        telegram_message_id: int | None = None,
        sent_at: datetime | None = None,  # noqa: ARG002
    ) -> int:
        self.recorded.append(
            {
                "pr_id": pr_id,
                "kind": kind,
                "head_sha": head_sha,
                "ci_state": ci_state,
                "telegram_message_id": telegram_message_id,
            }
        )
        return len(self.recorded)


def record(sha: str = SHA, ci_state: CiState = "green") -> NotificationRecord:
    return NotificationRecord(
        id=1,
        security_pr_id=7,
        kind="approval_request",
        head_sha=sha,
        ci_state=ci_state,
        telegram_message_id=55,
        sent_at=datetime(2026, 12, 19, tzinfo=UTC),
    )


class Sender:
    def __init__(self, message_id: int = 99, error: Exception | None = None) -> None:
        self.calls = 0
        self.message_id = message_id
        self.error = error

    def __call__(self) -> int:
        self.calls += 1
        if self.error:
            raise self.error
        return self.message_id


def test_store_satisfies_sink_protocol() -> None:
    # mypy proves this: the real Store must be assignable to the Protocol.
    def accepts(sink: NotificationSink) -> None: ...

    def check(store: Store) -> None:
        accepts(store)

    assert callable(check)


def test_should_notify_rules() -> None:
    assert should_notify(None, SHA, "green").reason == "first"
    assert should_notify(record(), OTHER_SHA, "green").reason == "new_sha"
    assert should_notify(record(), SHA, "red").reason == "ci_changed"
    assert should_notify(record(), OTHER_SHA, "red").reason == "new_sha"
    skip = should_notify(record(), SHA, "green")
    assert (skip.send, skip.reason) == (False, "unchanged")
    assert should_notify(None, SHA, "green").send is True


def test_first_notification_sends_and_records() -> None:
    store, send = FakeStore(), Sender(message_id=123)
    decision = notify_once(store, 7, "approval_request", SHA, "green", send)
    assert (decision.send, decision.reason) == (True, "first")
    assert send.calls == 1
    assert store.recorded == [
        {
            "pr_id": 7,
            "kind": "approval_request",
            "head_sha": SHA,
            "ci_state": "green",
            "telegram_message_id": 123,
        }
    ]


def test_unchanged_skips_without_sending_or_recording() -> None:
    store, send = FakeStore(record()), Sender()
    decision = notify_once(store, 7, "approval_request", SHA, "green", send)
    assert (decision.send, decision.reason) == (False, "unchanged")
    assert send.calls == 0
    assert store.recorded == []


def test_new_sha_sends() -> None:
    store, send = FakeStore(record()), Sender()
    decision = notify_once(store, 7, "approval_request", OTHER_SHA, "green", send)
    assert decision.reason == "new_sha"
    assert send.calls == 1
    assert store.recorded[0]["head_sha"] == OTHER_SHA


def test_ci_change_sends() -> None:
    store, send = FakeStore(record(ci_state="pending")), Sender()
    decision = notify_once(store, 7, "approval_request", SHA, "green", send)
    assert decision.reason == "ci_changed"
    assert store.recorded[0]["ci_state"] == "green"


def test_send_failure_records_nothing_and_propagates() -> None:
    store, send = FakeStore(), Sender(error=RuntimeError("telegram down"))
    with pytest.raises(RuntimeError, match="telegram down"):
        notify_once(store, 7, "approval_request", SHA, "green", send)
    assert store.recorded == []
