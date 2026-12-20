"""One-time database setup (plan task 9c). Run by the owner, in their own terminal.

    uv run python scripts/setup_database.py [--allow-any-host] [--no-secret] [--copy-url]

Steps:
  1. Ask (hidden input) for the Supabase *session pooler* admin URI.
  2. Apply migrations.
  3. Give the limited role ``sre_agent`` a fresh random password.
  4. Verify the limited role can do its job and nothing more.
  5. Store the limited URL as the GitHub Actions secret SRE_DATABASE_URL.
  6. With --copy-url: copy the same URL to the clipboard for Vercel (SRE_DATABASE_URL,
     Production), wait for Enter, then clear the clipboard.

Every run rotates the sre_agent password, so GitHub and Vercel must get the same new
URL in one go: use --copy-url on every rerun.

Output is PASS/FAIL lines only. Neither URL, nor any password, is ever printed;
the limited URL reaches ``gh`` through stdin so it never appears in ``ps``.
"""

from __future__ import annotations

import argparse
import getpass
import re
import secrets
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import psycopg
from psycopg import errors, sql

from sre_agent.migrate import MigrationError, apply_migrations

REPO = "hongming-github/sre-agent"
SECRET_NAME = "SRE_DATABASE_URL"
ROLE = "sre_agent"
POOLER_SUFFIX = ".pooler.supabase.com"
SESSION_PORT = 5432
# Schemas whose tables the limited role may legitimately see (or that are system).
# Readable by every role on Supabase, and harmless: the pg_stat_statements
# extension grants SELECT on its statistics views to PUBLIC, and a role without
# pg_read_all_stats sees only its own query texts (others show as
# "<insufficient privilege>"). Changing Supabase's grants could break the
# dashboard's query performance page, so these are accepted by name. Anything
# else readable outside sre still fails the check.
KNOWN_HARMLESS = frozenset({"extensions.pg_stat_statements", "extensions.pg_stat_statements_info"})

SYSTEM_SCHEMAS = ("sre", "pg_catalog", "information_schema", "pg_toast")


class SetupError(Exception):
    """User-facing configuration problem. The message never contains the URI."""


@dataclass(frozen=True)
class AdminTarget:
    host: str
    port: int
    dbname: str
    project_ref: str  # "" when connecting directly (local testing)


def parse_admin_url(url: str, allow_any_host: bool) -> AdminTarget:
    """Validate the pasted admin URI. Raises SetupError without echoing it."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise SetupError("the value is not a valid URI") from None
    if parts.scheme not in ("postgresql", "postgres"):
        raise SetupError("scheme must be postgresql:// or postgres://")
    if not host:
        raise SetupError("the URI has no host")
    if not parts.password:
        raise SetupError("the URI has no password")
    if not allow_any_host:
        if not host.endswith(POOLER_SUFFIX):
            raise SetupError(f"host must end in {POOLER_SUFFIX} (use the session pooler)")
        if port != SESSION_PORT:
            raise SetupError(
                f"port must be {SESSION_PORT} (session mode); "
                "6543 is transaction mode, which does not support this script"
            )
    user = unquote(parts.username or "")
    name, _, ref = user.partition(".")
    if name != "postgres":
        raise SetupError("username must be the admin user `postgres.<project_ref>`")
    if not ref and not allow_any_host:
        raise SetupError("username must be of the form postgres.<project_ref>, it has no ref")
    return AdminTarget(host, port or SESSION_PORT, parts.path.lstrip("/") or "postgres", ref)


# The dashboard has shown both [YOUR-PASSWORD] and [YOUR-DATABASE-PASSWORD].
PLACEHOLDER = re.compile(r"\[YOUR-[A-Z-]*PASSWORD\]")


def _has_password(url: str) -> bool:
    try:
        return bool(urlsplit(url.strip()).password)
    except ValueError:
        return False


def with_password(url: str, password: str) -> str:
    """Put the database password into the URI copied from the dashboard.

    Supabase shows the URI with a [YOUR-PASSWORD] placeholder; asking for the
    password separately means the owner never has to assemble the full secret
    in an editor or a note.
    """
    url = url.strip()
    if PLACEHOLDER.search(url):
        encoded = quote(password, safe="")
        return PLACEHOLDER.sub(lambda _: encoded, url)
    parts = urlsplit(url)
    if parts.password:
        return url
    userinfo, _, hostport = parts.netloc.rpartition("@")
    if not userinfo:
        raise SetupError("the URI has no username")
    netloc = f"{userinfo}:{quote(password, safe='')}@{hostport}"
    return urlunsplit(parts._replace(netloc=netloc))


def limited_url(target: AdminTarget, password: str, *, require_ssl: bool) -> str:
    """Connection URL for the limited role on the same host, port and database."""
    user = f"{ROLE}.{target.project_ref}" if target.project_ref else ROLE
    url = f"postgresql://{user}:{quote(password, safe='')}@{target.host}:{target.port}"
    url += f"/{target.dbname}"
    return url + ("?sslmode=require" if require_ssl else "")


def _report(name: str, check: Callable[[], str | None]) -> bool:
    """Run one check. It returns None for PASS or a fixed failure reason."""
    try:
        reason = check()
    except Exception as exc:
        # Class name only: connection errors can echo connection details.
        reason = type(exc).__name__
    print(f"PASS {name}" if reason is None else f"FAIL {name}: {reason}", flush=True)
    return reason is None


def _must_be_refused(conn: psycopg.Connection[Any], statement: str) -> str | None:
    try:
        conn.execute(statement)
    except errors.InsufficientPrivilege:
        return None
    return "statement was allowed"


def _one(conn: psycopg.Connection[Any], query: str) -> Any:
    row = conn.execute(query).fetchone()
    return None if row is None else row[0]


def _insert_select_rolled_back(conn: psycopg.Connection[Any]) -> str | None:
    # The role has no DELETE, so the test row must never be committed.
    with conn.transaction(force_rollback=True):
        conn.execute("insert into sre.notifications (kind) values ('heartbeat')")
        if _one(conn, "select count(*) from sre.notifications where kind = 'heartbeat'") != 1:
            return "inserted row not visible"
    return None


def verify_limited_role(url: str) -> bool:
    """Checks 5a: what the limited role can and cannot do."""
    try:
        conn = psycopg.connect(url, autocommit=True)
    except psycopg.Error as exc:
        print(f"FAIL connects as limited role: {type(exc).__name__}")
        return False
    print("PASS connects as limited role")
    ok = True
    with conn:
        ok &= _report(
            "current_user is sre_agent",
            lambda: None if _one(conn, "select current_user") == ROLE else "wrong user",
        )
        ok &= _report(
            "search_path resolves to sre",
            lambda: conn.execute("select count(*) from security_prs") and None,
        )
        ok &= _report("insert and select (rolled back)", lambda: _insert_select_rolled_back(conn))
        ok &= _report("cannot delete", lambda: _must_be_refused(conn, "delete from sre.llm_runs"))
        ok &= _report(
            "cannot read sre.schema_migrations",
            lambda: _must_be_refused(conn, "select * from sre.schema_migrations"),
        )
        ok &= _report(
            "cannot create table in sre",
            lambda: _must_be_refused(conn, "create table sre.setup_probe (i int)"),
        )
        ok &= _report(
            "cannot create table in public",
            lambda: _must_be_refused(conn, "create table public.setup_probe (i int)"),
        )
    return ok


def readable_reason(names: list[str]) -> str | None:
    """Failure reason for tables the role can read outside sre, or None."""
    unexpected = [n for n in names if n not in KNOWN_HARMLESS]
    return "readable: " + ", ".join(unexpected) if unexpected else None


def verify_admin_view(admin: psycopg.Connection[Any]) -> bool:
    """Checks 5b: grants to PUBLIC (Supabase has many) must not leak to the role."""

    def readable_elsewhere() -> str | None:
        rows = admin.execute(
            "select n.nspname, c.relname from pg_class c"
            " join pg_namespace n on n.oid = c.relnamespace"
            " where c.relkind in ('r', 'v', 'm', 'p', 'f')"
            " and n.nspname <> all(%s) and n.nspname not like 'pg\\_temp%%'"
            " and n.nspname not like 'pg\\_toast\\_temp%%'"
            " and has_table_privilege(%s, c.oid, 'SELECT')"
            " order by 1, 2",
            (list(SYSTEM_SCHEMAS), ROLE),
        ).fetchall()
        names = [f"{s}.{t}" for s, t in rows]
        return readable_reason(names)

    def no_public_create() -> str | None:
        allowed = _one(admin, f"select has_schema_privilege('{ROLE}', 'public', 'CREATE')")
        return "role can CREATE in schema public" if allowed else None

    ok = _report("no other readable tables", readable_elsewhere)
    ok &= _report("no CREATE on schema public", no_public_create)
    return ok


def store_secret(url: str) -> bool:
    """Write the limited URL to the GitHub Actions secret, via stdin only."""
    try:
        proc = subprocess.run(
            ["gh", "secret", "set", SECRET_NAME, "-R", REPO],
            input=url,
            text=True,
            capture_output=True,  # gh output is not shown: keep the log minimal
            check=False,
        )
    except OSError as exc:
        print(f"FAIL store {SECRET_NAME}: {type(exc).__name__}")
        return False
    if proc.returncode == 0:
        print(f"PASS store {SECRET_NAME} in {REPO}")
        return True
    print(f"FAIL store {SECRET_NAME}: gh exit code {proc.returncode}")
    return False


def pbcopy(text: str) -> None:
    """Copy to the macOS clipboard and check it landed (some embedded terminals cannot)."""
    subprocess.run(["pbcopy"], input=text, text=True, check=False)
    if text:
        got = subprocess.run(["pbpaste"], capture_output=True, text=True, check=False).stdout
        if got != text:
            raise SystemExit(
                "FAIL the clipboard is not reachable from this terminal; "
                "run the script in the macOS Terminal app instead"
            )


def copy_url_to_vercel(
    url: str,
    *,
    copy: Callable[[str], None] = pbcopy,
    wait: Callable[[str], str] = input,
) -> None:
    """Put the limited URL on the clipboard for Vercel, wait, then clear the clipboard."""
    copy(url)
    try:
        wait(
            f"The limited URL is on your clipboard (not shown). Paste it into Vercel → Project "
            f"sre-agent → Settings → Environment Variables as {SECRET_NAME} (Production), "
            "then press Enter: "
        )
    finally:
        copy("")
    print("clipboard cleared")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else None)
    ap.add_argument("--allow-any-host", action="store_true", help="local testing: skip host checks")
    ap.add_argument("--no-secret", action="store_true", help="do not store the GitHub secret")
    ap.add_argument(
        "--copy-url",
        action="store_true",
        help=(
            "also copy the limited URL to the clipboard for Vercel (SRE_DATABASE_URL). "
            "Each run rotates the sre_agent password, so GitHub and Vercel must both get "
            "the new URL: use this flag on every rerun"
        ),
    )
    args = ap.parse_args(argv)

    raw = getpass.getpass("Supabase session pooler URI for the postgres admin user (hidden): ")
    try:
        if PLACEHOLDER.search(raw) or not _has_password(raw):
            raw = with_password(raw, getpass.getpass("Database password (hidden): "))
        target = parse_admin_url(raw, args.allow_any_host)
    except SetupError as exc:
        print(f"FAIL admin URI: {exc}")
        return 1

    # Running this script again rotates the sre_agent password, so any stored
    # copy (GitHub secret, Vercel env var) must be updated afterwards.
    password = secrets.token_urlsafe(32)
    try:
        with psycopg.connect(raw.strip(), autocommit=True) as admin:
            done = apply_migrations(admin, Path(__file__).resolve().parent.parent / "migrations")
            for version in done:
                print(f"applied {version}")
            if not done:
                print("nothing to apply")
            # DDL cannot take bind parameters, hence a quoted literal.
            admin.execute(
                sql.SQL("alter role {} login password {}").format(
                    sql.Identifier(ROLE), sql.Literal(password)
                )
            )
            print(f"PASS set password for role {ROLE}")
            url = limited_url(target, password, require_ssl=not args.allow_any_host)
            ok = verify_limited_role(url)
            ok &= verify_admin_view(admin)
    except MigrationError as exc:
        print(f"FAIL migrations: {exc}")
        return 1
    except psycopg.Error as exc:
        print(f"FAIL database: {type(exc).__name__}")
        return 1

    if not ok:
        print("FAILED: at least one check failed; secret not stored")
        return 1
    if not args.no_secret and not store_secret(url):
        print("FAILED: secret not stored")
        return 1
    if args.copy_url:
        copy_url_to_vercel(url)
    print("OK: database ready" + ("" if not args.no_secret else " (secret skipped)"))
    if not args.copy_url:
        print(
            "Vercel needs the same URL: rerun with --copy-url (it rotates the password "
            "and updates the GitHub secret again), or paste it by hand."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
