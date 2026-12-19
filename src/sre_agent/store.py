"""Postgres store: every SQL statement of the project lives in this module.

Callers never import psycopg; any database failure surfaces as StoreError, so
the ADR 0006 fail-closed rules ("no approvals row, no merge"; "database down,
send 'daily run failed'") are written against one exception type.

Queries are parameterised only (``LiteralString`` makes mypy reject a query
built with an f-string). The connection is autocommit: each write is its own
transaction, and ``transaction()`` groups several into one. No triggers exist,
so ``updated_at`` is set explicitly wherever a row is updated.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, LiteralString, Self

import psycopg
from psycopg.rows import dict_row

from sre_agent.models import (
    ApprovalRecord,
    CiState,
    Decision,
    Deployment,
    DeploymentState,
    LLMRun,
    MergedPR,
    MergeResult,
    NotificationKind,
    NotificationRecord,
    PRState,
    SecurityPR,
    StoredSecurityPR,
)

Row = dict[str, Any]


class StoreError(Exception):
    """A database operation failed. The psycopg error is kept as ``__cause__``."""


class ApprovalExists(StoreError):  # noqa: N818 - reads as a condition, per the task 19 contract
    """A decision already exists for this (PR, head SHA); ``existing`` is that record.

    Covers double Approve (same decision, already handled) and Approve after
    Reject (different decision: the caller must not merge).
    """

    def __init__(self, existing: ApprovalRecord) -> None:
        super().__init__(
            f"approval already recorded for pr {existing.security_pr_id} "
            f"sha {existing.head_sha}: {existing.decision}"
        )
        self.existing = existing


_PR_COLUMNS: LiteralString = (
    "id, repo, pr_number, head_sha, package, ecosystem, from_version, to_version,"
    " severity, ghsa_ids, cve_ids, scope, relationship, advisory_published_at,"
    " pr_opened_at, state, first_seen_at, updated_at, merged_at, closed_at"
)
_APPROVAL_COLUMNS: LiteralString = (
    "id, security_pr_id, head_sha, decision, telegram_user_id, decided_at,"
    " merge_result, refusal_reason, merge_sha, updated_at"
)
_NOTIFICATION_COLUMNS: LiteralString = (
    "id, security_pr_id, kind, head_sha, ci_state, telegram_message_id, sent_at"
)


class Store:
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        # Without autocommit psycopg would silently open a transaction on the
        # first statement and our "each write is its own transaction" promise
        # (and the approvals-before-merge ordering) would not hold.
        if not conn.autocommit:
            raise ValueError("Store needs an autocommit connection")
        self._conn = conn

    @classmethod
    def connect(cls, url: str) -> Self:
        try:
            return cls(psycopg.connect(url, autocommit=True))
        except psycopg.Error as exc:
            # Class name only: a connection error message can echo the URL.
            raise StoreError(f"could not connect to database ({type(exc).__name__})") from exc

    def close(self) -> None:
        try:
            self._conn.close()
        except psycopg.Error as exc:
            raise StoreError("close failed") from exc

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group several store calls into one transaction (rolled back on any exception)."""
        try:
            with self._conn.transaction():
                yield
        except StoreError:
            raise
        except psycopg.Error as exc:
            raise StoreError(f"transaction failed ({type(exc).__name__})") from exc

    # -- plumbing ---------------------------------------------------------

    def _run(
        self, query: LiteralString, params: Sequence[Any] = (), *, fetch: bool = True
    ) -> list[Row]:
        try:
            with self._conn.cursor(row_factory=dict_row) as cur:
                cur.execute(query, params)
                return cur.fetchall() if fetch and cur.description else []
        except psycopg.Error as exc:
            raise StoreError(f"query failed ({type(exc).__name__})") from exc

    def _one(self, query: LiteralString, params: Sequence[Any] = ()) -> Row | None:
        rows = self._run(query, params)
        return rows[0] if rows else None

    # -- security_prs -----------------------------------------------------

    def upsert_security_pr(self, pr: SecurityPR) -> int:
        """Insert or refresh a PR by (repo, pr_number); returns its id.

        first_seen_at is deliberately absent from the update list so the
        advisory-to-notification clock keeps its original start.
        """
        row = self._one(
            "insert into sre.security_prs (repo, pr_number, head_sha, package, ecosystem,"
            " from_version, to_version, severity, ghsa_ids, cve_ids, scope, relationship,"
            " advisory_published_at, pr_opened_at, state)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " on conflict (repo, pr_number) do update set"
            " head_sha = excluded.head_sha, package = excluded.package,"
            " ecosystem = excluded.ecosystem, from_version = excluded.from_version,"
            " to_version = excluded.to_version, severity = excluded.severity,"
            " ghsa_ids = excluded.ghsa_ids, cve_ids = excluded.cve_ids,"
            " scope = excluded.scope, relationship = excluded.relationship,"
            " advisory_published_at = excluded.advisory_published_at,"
            " state = excluded.state, updated_at = now()"
            " returning id",
            (
                pr.repo,
                pr.pr_number,
                pr.head_sha,
                pr.package,
                pr.ecosystem,
                pr.from_version,
                pr.to_version,
                pr.severity,
                list(pr.ghsa_ids),
                list(pr.cve_ids),
                pr.scope,
                pr.relationship,
                pr.advisory_published_at,
                pr.pr_opened_at,
                pr.state,
            ),
        )
        assert row is not None  # insert ... returning always yields a row
        return int(row["id"])

    def get_security_pr(self, repo: str, pr_number: int) -> StoredSecurityPR | None:
        row = self._one(
            "select " + _PR_COLUMNS + " from sre.security_prs where repo = %s and pr_number = %s",
            (repo, pr_number),
        )
        return StoredSecurityPR.model_validate(row) if row else None

    def mark_pr_state(self, pr_id: int, state: PRState, at: datetime) -> None:
        """Record that a PR was merged or closed (reopening is not tracked)."""
        if state == "open":
            raise ValueError("mark_pr_state records merged or closed only")
        row = self._one(
            "update sre.security_prs set state = %s,"
            " merged_at = case when %s = 'merged' then %s else merged_at end,"
            " closed_at = case when %s = 'closed' then %s else closed_at end,"
            " updated_at = now() where id = %s returning id",
            (state, state, at, state, at, pr_id),
        )
        if row is None:
            raise StoreError(f"security_pr {pr_id} not found")

    # -- notifications ----------------------------------------------------

    def last_notification(self, pr_id: int) -> NotificationRecord | None:
        """Newest notification for the PR; id breaks ties on equal sent_at."""
        row = self._one(
            "select " + _NOTIFICATION_COLUMNS + " from sre.notifications"
            " where security_pr_id = %s order by sent_at desc, id desc limit 1",
            (pr_id,),
        )
        return NotificationRecord.model_validate(row) if row else None

    def record_notification(
        self,
        pr_id: int | None,
        kind: NotificationKind,
        head_sha: str | None = None,
        ci_state: CiState | None = None,
        telegram_message_id: int | None = None,
        sent_at: datetime | None = None,
    ) -> int:
        row = self._one(
            "insert into sre.notifications (security_pr_id, kind, head_sha, ci_state,"
            " telegram_message_id, sent_at) values (%s, %s, %s, %s, %s, coalesce(%s, now()))"
            " returning id",
            (pr_id, kind, head_sha, ci_state, telegram_message_id, sent_at),
        )
        assert row is not None
        return int(row["id"])

    # -- llm_runs ---------------------------------------------------------

    def record_llm_run(self, run: LLMRun) -> int:
        row = self._one(
            "insert into sre.llm_runs (security_pr_id, eval_case, head_sha, purpose, provider,"
            " model, tool_calls, input_tokens, output_tokens, cache_read_tokens,"
            " cache_write_tokens, cost_usd, verdict, complete, fallback, fallback_reason,"
            " duration_ms) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
            " %s, %s, %s) returning id",
            (
                run.security_pr_id,
                run.eval_case,
                run.head_sha,
                run.purpose,
                run.provider,
                run.model,
                run.tool_calls,
                run.input_tokens,
                run.output_tokens,
                run.cache_read_tokens,
                run.cache_write_tokens,
                run.cost_usd,
                run.verdict,
                run.complete,
                run.fallback,
                run.fallback_reason,
                run.duration_ms,
            ),
        )
        assert row is not None
        return int(row["id"])

    # -- approvals --------------------------------------------------------

    def create_approval(
        self, pr_id: int, head_sha: str, decision: Decision, telegram_user_id: int
    ) -> ApprovalRecord:
        """Write the decision row. Raises ApprovalExists if one exists for (PR, SHA).

        ON CONFLICT DO NOTHING (not catching UniqueViolation) so a caller inside
        ``transaction()`` is not left with an aborted transaction.
        """
        row = self._one(
            "insert into sre.approvals (security_pr_id, head_sha, decision, telegram_user_id)"
            " values (%s, %s, %s, %s)"
            " on conflict (security_pr_id, head_sha) do nothing returning " + _APPROVAL_COLUMNS,
            (pr_id, head_sha, decision, telegram_user_id),
        )
        if row is not None:
            return ApprovalRecord.model_validate(row)
        existing = self.get_approval(pr_id, head_sha)
        if existing is None:  # rows are never deleted (no DELETE grant), so this is a bug
            raise StoreError("approval conflict but no existing row")
        raise ApprovalExists(existing)

    def get_approval(self, pr_id: int, head_sha: str) -> ApprovalRecord | None:
        row = self._one(
            "select " + _APPROVAL_COLUMNS + " from sre.approvals"
            " where security_pr_id = %s and head_sha = %s",
            (pr_id, head_sha),
        )
        return ApprovalRecord.model_validate(row) if row else None

    def finish_approval(
        self,
        approval_id: int,
        merge_result: MergeResult,
        merge_sha: str | None = None,
        refusal_reason: str | None = None,
    ) -> ApprovalRecord:
        """Record the outcome of a pending approval.

        Only a 'pending' row can be finished: the audit record of a result must
        not be overwritten by a retry. Otherwise raises StoreError.
        """
        if merge_result == "pending":
            raise ValueError("finish_approval needs a final merge_result")
        if merge_result == "merged" and not merge_sha:
            raise ValueError("a merged result needs merge_sha")
        row = self._one(
            "update sre.approvals set merge_result = %s, merge_sha = %s, refusal_reason = %s,"
            " updated_at = now() where id = %s and merge_result = 'pending' returning "
            + _APPROVAL_COLUMNS,
            (merge_result, merge_sha, refusal_reason, approval_id),
        )
        if row is None:
            raise StoreError(f"approval {approval_id} not found or already finished")
        return ApprovalRecord.model_validate(row)

    def merged_since(self, since: datetime) -> list[MergedPR]:
        """Approvals that ended in a merge at or after ``since`` (oldest first).

        updated_at is when finish_approval recorded the merge, i.e. the merge time.
        """
        rows = self._run(
            "select a.id as approval_id, a.security_pr_id, p.repo, p.pr_number, p.package,"
            " p.to_version, a.merge_sha, a.updated_at as merged_at"
            " from sre.approvals a join sre.security_prs p on p.id = a.security_pr_id"
            " where a.merge_result = 'merged' and a.merge_sha is not null"
            " and a.updated_at >= %s order by a.updated_at, a.id",
            (since,),
        )
        return [MergedPR.model_validate(r) for r in rows]

    # -- deployments ------------------------------------------------------

    def upsert_deployment(
        self,
        pr_id: int,
        merge_sha: str,
        state: DeploymentState,
        vercel_deployment_id: str | None,
        url: str | None,
        finished_at: datetime | None,
    ) -> int:
        """Insert or update by (PR, merge SHA).

        coalesce: a later poll that lacks the id or url must not erase what an
        earlier poll learned.
        """
        row = self._one(
            "insert into sre.deployments (security_pr_id, merge_sha, state,"
            " vercel_deployment_id, url, finished_at) values (%s, %s, %s, %s, %s, %s)"
            " on conflict (security_pr_id, merge_sha) do update set"
            " state = excluded.state,"
            " vercel_deployment_id = coalesce(excluded.vercel_deployment_id,"
            " sre.deployments.vercel_deployment_id),"
            " url = coalesce(excluded.url, sre.deployments.url),"
            " finished_at = coalesce(excluded.finished_at, sre.deployments.finished_at)"
            " returning id",
            (pr_id, merge_sha, state, vercel_deployment_id, url, finished_at),
        )
        assert row is not None
        return int(row["id"])

    def get_deployment(self, pr_id: int, merge_sha: str) -> Deployment | None:
        row = self._one(
            "select id, security_pr_id, merge_sha, vercel_deployment_id, url, state,"
            " created_at, finished_at from sre.deployments"
            " where security_pr_id = %s and merge_sha = %s",
            (pr_id, merge_sha),
        )
        return Deployment.model_validate(row) if row else None
