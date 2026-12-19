"""Integration tests: need a throwaway Postgres (admin) in SRE_TEST_DATABASE_URL.

Locally: docker run -d --rm --name sre-pg-test -e POSTGRES_PASSWORD=postgres \
    -p 55432:5432 postgres:17
"""

import os
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import errors, sql

from sre_agent import migrate

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("SRE_TEST_DATABASE_URL"),
        reason="SRE_TEST_DATABASE_URL not set (needs a throwaway Postgres admin URL)",
    ),
]

TABLES = {"security_prs", "notifications", "llm_runs", "approvals", "deployments"}


def _admin_url() -> str:
    return os.environ["SRE_TEST_DATABASE_URL"]


def _role_url(password: str) -> str:
    parts = urlsplit(_admin_url())
    host = parts.hostname or "localhost"
    netloc = f"sre_agent:{password}@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))


@pytest.fixture
def admin() -> Iterator[psycopg.Connection[Any]]:
    """Admin connection on a database reset to empty (schemas only; roles stay)."""
    with psycopg.connect(_admin_url(), autocommit=True) as conn:
        for schema in ("sre", "auth"):
            conn.execute(sql.SQL("drop schema if exists {} cascade").format(sql.Identifier(schema)))
        conn.execute("drop table if exists public.secret_stuff")
        yield conn


@pytest.fixture
def migrated(
    admin: psycopg.Connection[Any],
) -> psycopg.Connection[Any]:
    migrate.apply_migrations(admin)
    # Emulate Supabase: other schemas that hold data the role must not see.
    admin.execute("create schema auth")
    admin.execute("create table auth.users (id int primary key, email text)")
    admin.execute("create table public.secret_stuff (id int primary key, note text)")
    return admin


@pytest.fixture
def role(migrated: psycopg.Connection[Any]) -> Iterator[psycopg.Connection[Any]]:
    password = secrets.token_urlsafe(24)
    migrated.execute(
        sql.SQL("alter role sre_agent login password {}").format(sql.Literal(password))
    )
    try:
        with psycopg.connect(_role_url(password), autocommit=True) as conn:
            yield conn
    finally:
        migrated.execute("alter role sre_agent nologin")


def _insert_pr(conn: psycopg.Connection[Any]) -> int:
    row = conn.execute(
        "insert into sre.security_prs (repo, pr_number, head_sha, package, ecosystem,"
        " severity, pr_opened_at) values ('o/r', 1, 'abc', 'next', 'npm', 'high', now())"
        " returning id"
    ).fetchone()
    assert row is not None
    return int(row[0])


def test_apply_creates_tables_and_records_version(
    admin: psycopg.Connection[Any],
) -> None:
    assert migrate.apply_migrations(admin) == ["0001_init.sql"]
    names = {
        r[0]
        for r in admin.execute(
            "select table_name from information_schema.tables where table_schema = 'sre'"
        ).fetchall()
    }
    assert TABLES | {"schema_migrations"} <= names
    versions = admin.execute("select version from sre.schema_migrations").fetchall()
    assert versions == [("0001_init.sql",)]


def test_rerun_is_idempotent(admin: psycopg.Connection[Any]) -> None:
    migrate.apply_migrations(admin)
    before = admin.execute("select version, checksum, applied_at from sre.schema_migrations")
    first = before.fetchall()
    assert migrate.apply_migrations(admin) == []
    after = admin.execute("select version, checksum, applied_at from sre.schema_migrations")
    assert after.fetchall() == first


def test_running_the_sql_twice_outside_the_runner_fails_whole(
    migrated: psycopg.Connection[Any],
) -> None:
    # Role creation and grants are guarded; tables are not and must fail whole.
    sql_text = (migrate.DEFAULT_DIR / "0001_init.sql").read_text()
    with pytest.raises(errors.DuplicateTable):
        migrated.execute(sql_text.encode())


def test_changed_checksum_of_applied_file_fails(
    admin: psycopg.Connection[Any], tmp_path: Path
) -> None:
    d = tmp_path
    (d / "0001_x.sql").write_text("create table sre.x (i int)")
    migrate.apply_migrations(admin, d)
    (d / "0001_x.sql").write_text("create table sre.x (i int, j int)")
    with pytest.raises(migrate.MigrationError, match="checksum changed"):
        migrate.apply_migrations(admin, d)


def test_failed_migration_applies_nothing(admin: psycopg.Connection[Any], tmp_path: Path) -> None:
    d = tmp_path
    (d / "0001_bad.sql").write_text("create table sre.half (i int); select 1/0;")
    with pytest.raises(errors.DivisionByZero):
        migrate.apply_migrations(admin, d)
    assert admin.execute("select to_regclass('sre.half')").fetchone() == (None,)
    assert admin.execute("select count(*) from sre.schema_migrations").fetchone() == (0,)


def test_role_can_insert_select_update(role: psycopg.Connection[Any]) -> None:
    pr_id = _insert_pr(role)
    role.execute("update sre.security_prs set state = 'merged' where id = %s", (pr_id,))
    row = role.execute("select state from sre.security_prs where id = %s", (pr_id,)).fetchone()
    assert row == ("merged",)
    # unqualified names resolve through the role's search_path
    assert role.execute("select count(*) from security_prs").fetchone() == (1,)
    role.execute(
        "insert into sre.approvals (security_pr_id, head_sha, decision, telegram_user_id)"
        " values (%s, 'abc', 'approve', 42)",
        (pr_id,),
    )
    role.execute("insert into sre.notifications (kind) values ('heartbeat')")


def test_role_cannot_delete_or_truncate(role: psycopg.Connection[Any]) -> None:
    _insert_pr(role)
    with pytest.raises(errors.InsufficientPrivilege):
        role.execute("delete from sre.security_prs")
    with pytest.raises(errors.InsufficientPrivilege):
        role.execute("truncate sre.security_prs")


def test_role_cannot_touch_schema_migrations(role: psycopg.Connection[Any]) -> None:
    with pytest.raises(errors.InsufficientPrivilege):
        role.execute("select * from sre.schema_migrations")
    with pytest.raises(errors.InsufficientPrivilege):
        role.execute("insert into sre.schema_migrations (version, checksum) values ('x', 'y')")


def test_role_cannot_create_tables(role: psycopg.Connection[Any]) -> None:
    with pytest.raises(errors.InsufficientPrivilege):
        role.execute("create table sre.evil (i int)")
    with pytest.raises(errors.InsufficientPrivilege):
        role.execute("create table public.evil (i int)")


def test_role_is_refused_on_auth_and_public(role: psycopg.Connection[Any]) -> None:
    with pytest.raises(errors.InsufficientPrivilege):
        role.execute("select * from auth.users")
    with pytest.raises(errors.InsufficientPrivilege):
        role.execute("select * from public.secret_stuff")


def test_tables_created_later_get_the_same_grants(
    migrated: psycopg.Connection[Any], role: psycopg.Connection[Any]
) -> None:
    migrated.execute("create table sre.later (id bigint generated always as identity, v text)")
    role.execute("insert into sre.later (v) values ('ok')")
    with pytest.raises(errors.InsufficientPrivilege):
        role.execute("delete from sre.later")


def test_check_constraint_rejects_bad_state(role: psycopg.Connection[Any]) -> None:
    with pytest.raises(errors.CheckViolation):
        role.execute(
            "insert into sre.security_prs (repo, pr_number, head_sha, package, ecosystem,"
            " severity, pr_opened_at, state)"
            " values ('o/r', 2, 'abc', 'next', 'npm', 'high', now(), 'bogus')"
        )


def test_one_approval_decision_per_pr_sha(role: psycopg.Connection[Any]) -> None:
    pr_id = _insert_pr(role)
    insert = (
        "insert into sre.approvals (security_pr_id, head_sha, decision, telegram_user_id)"
        " values (%s, 'abc', %s, 42)"
    )
    role.execute(insert, (pr_id, "approve"))
    with pytest.raises(errors.UniqueViolation):
        role.execute(insert, (pr_id, "reject"))


def test_eval_run_needs_no_pr_but_explain_run_does(role: psycopg.Connection[Any]) -> None:
    base = (
        "insert into sre.llm_runs (purpose, provider, model, complete) values (%s, 'a', 'm', true)"
    )
    role.execute(base, ("eval",))
    with pytest.raises(errors.CheckViolation):
        role.execute(base, ("explain",))
