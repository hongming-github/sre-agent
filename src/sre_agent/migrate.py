"""Apply plain SQL migrations from ``migrations/`` to Postgres.

Usage: ``SRE_MIGRATION_DATABASE_URL=... python -m sre_agent.migrate``

The URL is an admin/owner connection, never the limited ``sre_agent`` role.
Each pending file runs in its own transaction, in filename order; its version
and sha256 checksum are recorded in ``sre.schema_migrations`` in the same
transaction, so a failure leaves nothing half applied. An applied file whose
content changed is an error: fix forward with a new migration instead.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg

URL_ENV = "SRE_MIGRATION_DATABASE_URL"
DEFAULT_DIR = Path(__file__).resolve().parents[2] / "migrations"
_NAME = re.compile(r"^\d{4}_[a-z0-9_]+\.sql$")
# Arbitrary constant: serialises concurrent runners (e.g. two CI jobs).
_LOCK_KEY = 7_261_900_001


class MigrationError(Exception):
    """A migration cannot be applied safely."""


@dataclass(frozen=True)
class Migration:
    version: str  # file name, e.g. "0001_init.sql"
    sql: str
    checksum: str


def checksum(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def discover(directory: Path) -> list[Migration]:
    """Read migration files, sorted by file name."""
    migrations = []
    for path in sorted(directory.glob("*.sql")):
        if not _NAME.match(path.name):
            raise MigrationError(f"bad migration file name: {path.name}")
        sql = path.read_text(encoding="utf-8")
        migrations.append(Migration(path.name, sql, checksum(sql)))
    return migrations


def pending(migrations: list[Migration], applied: Mapping[str, str]) -> list[Migration]:
    """Migrations still to apply, in order.

    ``applied`` maps version to recorded checksum. Raises if an applied file's
    content changed or an applied version no longer exists on disk.
    """
    known = {m.version for m in migrations}
    for version in applied:
        if version not in known:
            raise MigrationError(f"applied migration {version} is missing from disk")
    todo = []
    for m in sorted(migrations, key=lambda m: m.version):
        if m.version in applied:
            if applied[m.version] != m.checksum:
                raise MigrationError(f"checksum changed for applied migration {m.version}")
        else:
            todo.append(m)
    return todo


def apply_migrations(conn: psycopg.Connection[Any], directory: Path = DEFAULT_DIR) -> list[str]:
    """Apply pending migrations; returns the versions applied now."""
    migrations = discover(directory)
    conn.autocommit = True
    conn.execute("select pg_advisory_lock(%s)", (_LOCK_KEY,))
    try:
        conn.execute("create schema if not exists sre")
        conn.execute(
            "create table if not exists sre.schema_migrations ("
            "version text primary key, "
            "checksum text not null, "
            "applied_at timestamptz not null default now())"
        )
        rows = conn.execute("select version, checksum from sre.schema_migrations").fetchall()
        applied = {str(v): str(c) for v, c in rows}
        done = []
        for m in pending(migrations, applied):
            with conn.transaction():
                conn.execute(m.sql.encode("utf-8"))
                conn.execute(
                    "insert into sre.schema_migrations (version, checksum) values (%s, %s)",
                    (m.version, m.checksum),
                )
            done.append(m.version)
        return done
    finally:
        conn.execute("select pg_advisory_unlock(%s)", (_LOCK_KEY,))


def main(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    url = env.get(URL_ENV)
    if not url:
        print(f"{URL_ENV} is not set", file=sys.stderr)
        return 2
    try:
        with psycopg.connect(url) as conn:
            done = apply_migrations(conn)
    except MigrationError as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    except psycopg.OperationalError as exc:
        # Class name only: a connection error message can echo the URL.
        print(f"database connection error: {type(exc).__name__}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"database error: {exc}", file=sys.stderr)
        return 1
    for version in done:
        print(f"applied {version}")
    if not done:
        print("nothing to apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
