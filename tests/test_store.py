"""Store integration tests, run AS THE LIMITED ROLE so the grants are proven enough.

Locally: docker run -d --rm --name sre-pg-test2 -e POSTGRES_PASSWORD=postgres \
    -p 55433:5432 postgres:17
"""

import os
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql

from sre_agent import migrate
from sre_agent.models import Advisory, LLMRun, SecurityPR
from sre_agent.store import ApprovalExists, Store, StoreError

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("SRE_TEST_DATABASE_URL"),
        reason="SRE_TEST_DATABASE_URL not set (needs a throwaway Postgres admin URL)",
    ),
]

T0 = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
SHA1 = "a" * 40
SHA2 = "b" * 40


def _role_url(password: str) -> str:
    parts = urlsplit(os.environ["SRE_TEST_DATABASE_URL"])
    host = parts.hostname or "localhost"
    netloc = f"sre_agent:{password}@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))


@pytest.fixture(scope="module")
def admin() -> Iterator[psycopg.Connection[Any]]:
    """Fresh schema once per module; rows are truncated between tests."""
    with psycopg.connect(os.environ["SRE_TEST_DATABASE_URL"], autocommit=True) as conn:
        conn.execute("drop schema if exists sre cascade")
        migrate.apply_migrations(conn)
        yield conn


@pytest.fixture(scope="module")
def role_url(admin: psycopg.Connection[Any]) -> Iterator[str]:
    password = secrets.token_urlsafe(24)
    admin.execute(sql.SQL("alter role sre_agent login password {}").format(sql.Literal(password)))
    try:
        yield _role_url(password)
    finally:
        admin.execute("alter role sre_agent nologin")


@pytest.fixture
def store(admin: psycopg.Connection[Any], role_url: str) -> Iterator[Store]:
    admin.execute(
        "truncate sre.deployments, sre.approvals, sre.llm_runs, sre.notifications,"
        " sre.security_prs restart identity cascade"
    )
    s = Store.connect(role_url)
    try:
        yield s
    finally:
        s.close()


def make_pr(number: int = 1, head_sha: str = SHA1, severity: str = "high", **kw: Any) -> SecurityPR:
    adv = Advisory(
        ghsa_id=f"GHSA-{number:04d}-aaaa-bbbb",
        cve_ids=(f"CVE-2025-{number:04d}",),
        severity=severity,
        summary="s",
        vulnerable_range="< 2",
        patched_version="2",
        published_at=T0 - timedelta(days=2),
        scope="runtime",
        relationship="direct",
    )
    return SecurityPR(
        repo="o/r",
        pr_number=number,
        head_sha=head_sha,
        package="next",
        ecosystem="npm",
        from_version="1",
        to_version="2",
        pr_opened_at=T0 - timedelta(days=1),
        advisories=(adv,),
        **kw,
    )


# --- security_prs -------------------------------------------------------


def test_upsert_inserts_and_get_reads_back(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    got = store.get_security_pr("o/r", 1)
    assert got is not None
    assert got.id == pr_id
    assert (got.severity, got.ghsa_ids, got.cve_ids) == (
        "high",
        ("GHSA-0001-aaaa-bbbb",),
        ("CVE-2025-0001",),
    )
    assert got.scope == "runtime" and got.relationship == "direct"
    assert got.state == "open" and got.merged_at is None


def test_get_unknown_pr_is_none(store: Store) -> None:
    assert store.get_security_pr("o/r", 999) is None


def test_upsert_is_idempotent_and_keeps_first_seen_at(
    store: Store, admin: psycopg.Connection[Any]
) -> None:
    first_id = store.upsert_security_pr(make_pr())
    before = store.get_security_pr("o/r", 1)
    assert before is not None
    # Same PR after a force-push: new head and a higher severity.
    second_id = store.upsert_security_pr(make_pr(head_sha=SHA2, severity="critical"))
    after = store.get_security_pr("o/r", 1)
    assert after is not None
    assert second_id == first_id
    assert after.head_sha == SHA2 and after.severity == "critical"
    assert after.first_seen_at == before.first_seen_at
    assert after.updated_at >= before.updated_at
    count = admin.execute("select count(*) from sre.security_prs").fetchone()
    assert count == (1,)


def test_mark_pr_state_sets_merged_and_closed_at(store: Store) -> None:
    merged = store.upsert_security_pr(make_pr(1))
    closed = store.upsert_security_pr(make_pr(2))
    store.mark_pr_state(merged, "merged", T0)
    store.mark_pr_state(closed, "closed", T0 + timedelta(hours=1))
    m, c = store.get_security_pr("o/r", 1), store.get_security_pr("o/r", 2)
    assert m is not None and c is not None
    assert (m.state, m.merged_at, m.closed_at) == ("merged", T0, None)
    assert (c.state, c.closed_at, c.merged_at) == ("closed", T0 + timedelta(hours=1), None)


def test_mark_pr_state_rejects_open_and_unknown_pr(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    with pytest.raises(ValueError):
        store.mark_pr_state(pr_id, "open", T0)
    with pytest.raises(StoreError):
        store.mark_pr_state(pr_id + 100, "merged", T0)


# --- notifications (task 12) ---------------------------------------------


def test_first_notification_is_none(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    assert store.last_notification(pr_id) is None


def test_last_notification_returns_newest_by_sent_at(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    store.record_notification(pr_id, "approval_request", SHA1, "green", 10, sent_at=T0)
    # Inserted second but sent earlier: must not win.
    store.record_notification(pr_id, "ci_failed", SHA1, "red", 9, sent_at=T0 - timedelta(hours=5))
    newest = store.record_notification(
        pr_id, "approval_request", SHA2, "pending", 11, sent_at=T0 + timedelta(hours=1)
    )
    last = store.last_notification(pr_id)
    assert last is not None
    assert (last.id, last.head_sha, last.ci_state, last.telegram_message_id) == (
        newest,
        SHA2,
        "pending",
        11,
    )


def test_notification_without_pr_and_default_sent_at(store: Store) -> None:
    nid = store.record_notification(None, "heartbeat")
    assert nid > 0


def test_notifications_are_per_pr(store: Store) -> None:
    a, b = store.upsert_security_pr(make_pr(1)), store.upsert_security_pr(make_pr(2))
    store.record_notification(a, "fallback", SHA1, "green", None, sent_at=T0)
    assert store.last_notification(b) is None


# --- llm_runs ------------------------------------------------------------


def test_record_llm_run_for_pr_and_eval(store: Store, admin: psycopg.Connection[Any]) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    run = LLMRun(
        security_pr_id=pr_id,
        head_sha=SHA1,
        purpose="explain",
        provider="anthropic",
        model="claude-haiku-5-5",
        tool_calls=3,
        input_tokens=1000,
        output_tokens=100,
        cost_usd=Decimal("0.0016"),
        verdict="exposed",
        complete=True,
        duration_ms=1200,
    )
    run_id = store.record_llm_run(run)
    eval_id = store.record_llm_run(
        LLMRun(
            purpose="eval", eval_case="cve-2025-29927", provider="openai", model="m", complete=False
        )
    )
    assert run_id != eval_id
    row = admin.execute(
        "select tool_calls, cost_usd, verdict, complete from sre.llm_runs where id = %s", (run_id,)
    ).fetchone()
    assert row == (3, Decimal("0.001600"), "exposed", True)


def test_record_llm_run_unknown_pr_is_store_error(store: Store) -> None:
    run = LLMRun(security_pr_id=424242, purpose="explain", provider="a", model="m", complete=True)
    with pytest.raises(StoreError):
        store.record_llm_run(run)


# --- approvals (task 19) ---------------------------------------------------


def test_create_and_get_approval(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    rec = store.create_approval(pr_id, SHA1, "approve", 42)
    assert (rec.decision, rec.merge_result, rec.telegram_user_id) == ("approve", "pending", 42)
    assert store.get_approval(pr_id, SHA1) == rec
    assert store.get_approval(pr_id, SHA2) is None


def test_double_approve_raises_approval_exists_with_existing(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    first = store.create_approval(pr_id, SHA1, "approve", 42)
    with pytest.raises(ApprovalExists) as exc:
        store.create_approval(pr_id, SHA1, "approve", 42)
    assert exc.value.existing == first
    assert isinstance(exc.value, StoreError)


def test_approve_after_reject_reports_the_reject(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    store.create_approval(pr_id, SHA1, "reject", 42)
    with pytest.raises(ApprovalExists) as exc:
        store.create_approval(pr_id, SHA1, "approve", 42)
    assert exc.value.existing.decision == "reject"
    # And the stored decision was not flipped.
    stored = store.get_approval(pr_id, SHA1)
    assert stored is not None and stored.decision == "reject"


def test_new_sha_allows_a_new_decision(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    store.create_approval(pr_id, SHA1, "reject", 42)
    assert store.create_approval(pr_id, SHA2, "approve", 42).decision == "approve"


def test_approval_for_unknown_pr_is_store_error_not_exists(store: Store) -> None:
    with pytest.raises(StoreError) as exc:
        store.create_approval(31337, SHA1, "approve", 42)
    assert not isinstance(exc.value, ApprovalExists)


def test_finish_approval_merged_sets_fields(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    rec = store.create_approval(pr_id, SHA1, "approve", 42)
    done = store.finish_approval(rec.id, "merged", merge_sha=SHA2)
    assert (done.merge_result, done.merge_sha, done.refusal_reason) == ("merged", SHA2, None)
    assert done.updated_at >= rec.updated_at
    assert store.get_approval(pr_id, SHA1) == done


def test_finish_approval_refused_keeps_reason(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    rec = store.create_approval(pr_id, SHA1, "approve", 42)
    done = store.finish_approval(rec.id, "refused", refusal_reason="CI not green")
    assert (done.merge_result, done.refusal_reason, done.merge_sha) == (
        "refused",
        "CI not green",
        None,
    )


def test_finish_approval_rejects_bad_calls(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    rec = store.create_approval(pr_id, SHA1, "approve", 42)
    with pytest.raises(ValueError):
        store.finish_approval(rec.id, "pending")
    with pytest.raises(ValueError):
        store.finish_approval(rec.id, "merged")  # merged needs the merge sha
    with pytest.raises(StoreError):
        store.finish_approval(rec.id + 100, "failed")


def test_finish_approval_twice_is_an_error_and_keeps_first_result(store: Store) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    rec = store.create_approval(pr_id, SHA1, "approve", 42)
    store.finish_approval(rec.id, "merged", merge_sha=SHA2)
    with pytest.raises(StoreError):
        store.finish_approval(rec.id, "failed")
    stored = store.get_approval(pr_id, SHA1)
    assert stored is not None and stored.merge_result == "merged"


# --- merged_since (task 16) ---------------------------------------------


def _merge(store: Store, number: int, at: datetime, admin: psycopg.Connection[Any]) -> int:
    pr_id = store.upsert_security_pr(make_pr(number))
    rec = store.create_approval(pr_id, SHA1, "approve", 42)
    store.finish_approval(rec.id, "merged", merge_sha=SHA2)
    # Pin the timestamp (the store stamps now()) so window boundaries are exact.
    admin.execute("update sre.approvals set updated_at = %s where id = %s", (at, rec.id))
    return pr_id


def test_merged_since_window_boundaries(store: Store, admin: psycopg.Connection[Any]) -> None:
    since = T0
    _merge(store, 1, since - timedelta(seconds=1), admin)  # just before: out
    on_edge = _merge(store, 2, since, admin)  # exactly at since: in
    inside = _merge(store, 3, since + timedelta(hours=3), admin)
    got = store.merged_since(since)
    assert [m.security_pr_id for m in got] == [on_edge, inside]
    first = got[0]
    assert (first.repo, first.pr_number, first.merge_sha, first.package) == ("o/r", 2, SHA2, "next")
    assert first.merged_at == since


def test_merged_since_ignores_non_merged_and_rejected(store: Store) -> None:
    a = store.upsert_security_pr(make_pr(1))
    b = store.upsert_security_pr(make_pr(2))
    c = store.upsert_security_pr(make_pr(3))
    store.create_approval(a, SHA1, "approve", 42)  # still pending
    store.finish_approval(store.create_approval(b, SHA1, "approve", 42).id, "failed")
    store.create_approval(c, SHA1, "reject", 42)
    assert store.merged_since(T0 - timedelta(days=365)) == []


# --- deployments (task 16) ------------------------------------------------


def test_upsert_deployment_updates_state_on_conflict(
    store: Store, admin: psycopg.Connection[Any]
) -> None:
    pr_id = store.upsert_security_pr(make_pr())
    d1 = store.upsert_deployment(pr_id, SHA2, "building", "dpl_1", "https://x.vercel.app", None)
    finished = T0 + timedelta(minutes=2)
    # Later poll: no id/url in this call must not erase what we already know.
    d2 = store.upsert_deployment(pr_id, SHA2, "success", None, None, finished)
    assert d1 == d2
    row = admin.execute(
        "select state, vercel_deployment_id, url, finished_at from sre.deployments where id = %s",
        (d1,),
    ).fetchone()
    assert row == ("success", "dpl_1", "https://x.vercel.app", finished)
    count = admin.execute("select count(*) from sre.deployments").fetchone()
    assert count == (1,)


def test_upsert_deployment_unknown_pr_is_store_error(store: Store) -> None:
    with pytest.raises(StoreError):
        store.upsert_deployment(777, SHA2, "building", None, None, None)


# --- transactions and errors ---------------------------------------------


def test_transaction_commits_together_and_rolls_back_together(store: Store) -> None:
    with pytest.raises(RuntimeError), store.transaction():
        store.upsert_security_pr(make_pr(1))
        raise RuntimeError("boom")
    assert store.get_security_pr("o/r", 1) is None
    with store.transaction():
        store.upsert_security_pr(make_pr(2))
    assert store.get_security_pr("o/r", 2) is not None


def test_failure_inside_transaction_is_store_error_and_rolls_back(store: Store) -> None:
    with pytest.raises(StoreError), store.transaction():
        pr_id = store.upsert_security_pr(make_pr(1))
        store.mark_pr_state(pr_id + 100, "merged", T0)
    assert store.get_security_pr("o/r", 1) is None


def test_store_error_keeps_the_cause_on_a_closed_connection(role_url: str) -> None:
    s = Store.connect(role_url)
    s.close()
    with pytest.raises(StoreError) as exc:
        s.get_security_pr("o/r", 1)
    assert isinstance(exc.value.__cause__, psycopg.Error)


def test_connect_failure_is_store_error() -> None:
    with pytest.raises(StoreError) as exc:
        Store.connect("postgresql://nobody@127.0.0.1:1/none?connect_timeout=2")
    assert isinstance(exc.value.__cause__, psycopg.Error)
    # The URL (which could carry a password) must not leak into the message.
    assert "nobody" not in str(exc.value)
