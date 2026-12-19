"""Tests for scripts/setup_database.py (plan task 9c).

The script lives outside the package, so it is loaded by path. The pure
functions are unit tested; the full flow is an integration test against a
throwaway Postgres (SRE_TEST_DATABASE_URL), see test_migrations_postgres.py.
"""

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import psycopg
import pytest
from psycopg import sql

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "setup_database.py"
_spec = importlib.util.spec_from_file_location("setup_database", _PATH)
assert _spec is not None and _spec.loader is not None
setup_database: Any = importlib.util.module_from_spec(_spec)
sys.modules["setup_database"] = setup_database
_spec.loader.exec_module(setup_database)

POOLER = "aws-0-ap-southeast-1.pooler.supabase.com"


def _url(
    user: str = "postgres.abcdefgh", host: str = POOLER, port: int = 5432, pw: str = "pw"
) -> str:
    return f"postgresql://{user}:{pw}@{host}:{port}/postgres"


def test_parse_valid_pooler_url() -> None:
    t = setup_database.parse_admin_url(_url(), allow_any_host=False)
    assert (t.host, t.port, t.dbname, t.project_ref) == (POOLER, 5432, "postgres", "abcdefgh")


def test_parse_accepts_postgres_scheme() -> None:
    url = _url().replace("postgresql://", "postgres://")
    assert setup_database.parse_admin_url(url, allow_any_host=False).project_ref == "abcdefgh"


def test_parse_rejects_wrong_host() -> None:
    with pytest.raises(setup_database.SetupError, match=r"pooler\.supabase\.com"):
        setup_database.parse_admin_url(_url(host="db.abcdefgh.supabase.co"), allow_any_host=False)


def test_parse_rejects_transaction_mode_port() -> None:
    with pytest.raises(setup_database.SetupError, match="session mode"):
        setup_database.parse_admin_url(_url(port=6543), allow_any_host=False)


def test_parse_rejects_username_without_ref() -> None:
    with pytest.raises(setup_database.SetupError, match=r"postgres\.<project_ref>"):
        setup_database.parse_admin_url(_url(user="postgres"), allow_any_host=False)


def test_parse_rejects_wrong_scheme_and_never_echoes_password() -> None:
    with pytest.raises(setup_database.SetupError) as exc:
        setup_database.parse_admin_url(_url(pw="hunter2").replace("postgresql", "mysql"), False)
    assert "hunter2" not in str(exc.value)


def test_parse_rejects_missing_password() -> None:
    with pytest.raises(setup_database.SetupError, match="password"):
        setup_database.parse_admin_url(f"postgresql://postgres.abc@{POOLER}:5432/postgres", False)


def test_parse_local_mode_allows_plain_postgres() -> None:
    url = "postgresql://postgres:postgres@localhost:55435/postgres"
    t = setup_database.parse_admin_url(url, allow_any_host=True)
    assert (t.host, t.port, t.project_ref) == ("localhost", 55435, "")


def test_limited_url_remote_has_ref_and_sslmode() -> None:
    t = setup_database.parse_admin_url(_url(), allow_any_host=False)
    parts = urlsplit(setup_database.limited_url(t, "secret", require_ssl=True))
    assert parts.username == "sre_agent.abcdefgh"
    assert (parts.hostname, parts.port, parts.path) == (POOLER, 5432, "/postgres")
    assert parts.query == "sslmode=require"


def test_limited_url_percent_encodes_password() -> None:
    t = setup_database.parse_admin_url(_url(), allow_any_host=False)
    pw = "a/b@c:d?e#f%g h"
    url = setup_database.limited_url(t, pw, require_ssl=True)
    assert quote(pw, safe="") in url
    assert urlsplit(url).hostname == POOLER  # specials did not leak into the authority


def test_limited_url_local_mode() -> None:
    t = setup_database.parse_admin_url(
        "postgresql://postgres:x@localhost:55435/postgres", allow_any_host=True
    )
    url = setup_database.limited_url(t, "pw", require_ssl=False)
    assert url == "postgresql://sre_agent:pw@localhost:55435/postgres"


@pytest.mark.integration
@pytest.mark.skipif(
    not os.environ.get("SRE_TEST_DATABASE_URL"),
    reason="SRE_TEST_DATABASE_URL not set (needs a throwaway Postgres admin URL)",
)
def test_main_flow_against_local_postgres(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    admin_url = os.environ["SRE_TEST_DATABASE_URL"]
    with psycopg.connect(admin_url, autocommit=True) as conn:
        for schema in ("sre", "auth"):
            conn.execute(sql.SQL("drop schema if exists {} cascade").format(sql.Identifier(schema)))
        conn.execute("drop table if exists public.secret_stuff")
        # Revoke leftovers from other tests so only this flow's grants count.
        conn.execute("revoke create on schema public from public")
    monkeypatch.setattr("getpass.getpass", lambda _prompt="": admin_url)

    code = setup_database.main(["--allow-any-host", "--no-secret"])

    out = capsys.readouterr().out
    assert code == 0, out
    assert "FAIL" not in out
    for name in (
        "connects as limited role",
        "current_user is sre_agent",
        "search_path resolves to sre",
        "insert and select (rolled back)",
        "cannot delete",
        "cannot read sre.schema_migrations",
        "cannot create table in sre",
        "cannot create table in public",
        "no other readable tables",
        "no CREATE on schema public",
    ):
        assert f"PASS {name}" in out, name
    assert admin_url not in out


def test_with_password_fills_dashboard_placeholder() -> None:
    url = "postgresql://postgres.abc:[YOUR-PASSWORD]@aws-0-ap-southeast-1.pooler.supabase.com:5432/postgres"
    out = setup_database.with_password(url, "p@ss/word")
    assert (
        out
        == "postgresql://postgres.abc:p%40ss%2Fword@aws-0-ap-southeast-1.pooler.supabase.com:5432/postgres"
    )
    assert setup_database.parse_admin_url(out, False).project_ref == "abc"


def test_with_password_adds_missing_password() -> None:
    url = "postgresql://postgres.abc@aws-0-ap-southeast-1.pooler.supabase.com:5432/postgres"
    out = setup_database.with_password(url, "pw")
    assert (
        out == "postgresql://postgres.abc:pw@aws-0-ap-southeast-1.pooler.supabase.com:5432/postgres"
    )


def test_with_password_keeps_existing_password() -> None:
    url = "postgresql://postgres.abc:pw@h.pooler.supabase.com:5432/postgres"
    assert setup_database.with_password(url, "other") == url


def test_with_password_fills_database_password_placeholder() -> None:
    url = "postgresql://postgres.abc:[YOUR-DATABASE-PASSWORD]@aws-1-ap-southeast-1.pooler.supabase.com:5432/postgres"
    out = setup_database.with_password(url, "p@ss")
    assert (
        out
        == "postgresql://postgres.abc:p%40ss@aws-1-ap-southeast-1.pooler.supabase.com:5432/postgres"
    )
    assert setup_database.parse_admin_url(out, False).project_ref == "abc"


def test_main_asks_for_password_when_uri_has_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "postgresql://postgres.abc:[YOUR-DATABASE-PASSWORD]@bad.example.com:5432/postgres"
    answers = iter([url, "pw"])
    monkeypatch.setattr(setup_database.getpass, "getpass", lambda _prompt: next(answers))
    # Wrong host on purpose: proves the password prompt ran and parsing reached host validation.
    assert setup_database.main([]) == 1
    assert next(answers, None) is None


def test_readable_reason_ignores_pg_stat_statements_views() -> None:
    names = ["extensions.pg_stat_statements", "extensions.pg_stat_statements_info"]
    assert setup_database.readable_reason(names) is None


def test_readable_reason_still_fails_on_anything_else() -> None:
    names = ["extensions.pg_stat_statements", "auth.users"]
    assert setup_database.readable_reason(names) == "readable: auth.users"


def test_readable_reason_none_when_nothing_readable() -> None:
    assert setup_database.readable_reason([]) is None


def test_copy_url_to_vercel_copies_waits_and_clears(capsys: pytest.CaptureFixture[str]) -> None:
    url = "postgresql://sre_agent.abc:topsecret@h.pooler.supabase.com:5432/postgres"
    clipboard: list[str] = []
    prompts: list[str] = []

    def wait(prompt: str = "") -> str:
        prompts.append(prompt)
        return ""

    setup_database.copy_url_to_vercel(url, copy=clipboard.append, wait=wait)
    assert clipboard == [url, ""]  # copied, then cleared
    assert any("SRE_DATABASE_URL" in p for p in prompts)
    out = capsys.readouterr()
    assert url not in out.out + out.err
    assert "topsecret" not in out.out + out.err


def test_copy_url_flag_is_documented_with_rotation_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        setup_database.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "--copy-url" in out
    assert "rotates" in out


def test_main_copies_url_only_when_flag_given_and_checks_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(setup_database, "copy_url_to_vercel", lambda url, **_k: calls.append(url))
    _patch_successful_setup(monkeypatch)
    assert setup_database.main(["--allow-any-host", "--no-secret"]) == 0
    assert calls == []
    assert setup_database.main(["--allow-any-host", "--no-secret", "--copy-url"]) == 0
    assert len(calls) == 1
    assert calls[0].startswith("postgresql://sre_agent")


def test_main_does_not_copy_when_a_check_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(setup_database, "copy_url_to_vercel", lambda url, **_k: calls.append(url))
    _patch_successful_setup(monkeypatch, checks_pass=False)
    assert setup_database.main(["--allow-any-host", "--no-secret", "--copy-url"]) == 1
    assert calls == []


def test_main_does_not_copy_when_storing_the_github_secret_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(setup_database, "copy_url_to_vercel", lambda url, **_k: calls.append(url))
    _patch_successful_setup(monkeypatch)
    monkeypatch.setattr(setup_database, "store_secret", lambda _url: False)
    assert setup_database.main(["--allow-any-host", "--copy-url"]) == 1
    assert calls == []


def _patch_successful_setup(monkeypatch: pytest.MonkeyPatch, *, checks_pass: bool = True) -> None:
    """Run main() without a database: fake connection, migrations and checks."""

    class FakeConn:
        def __enter__(self) -> "FakeConn":
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def execute(self, *_a: object, **_k: object) -> None:
            return None

    monkeypatch.setattr("getpass.getpass", lambda _p="": "postgresql://postgres:pw@localhost/db")
    monkeypatch.setattr(setup_database.psycopg, "connect", lambda *_a, **_k: FakeConn())
    monkeypatch.setattr(setup_database, "apply_migrations", lambda *_a, **_k: [])
    monkeypatch.setattr(setup_database, "verify_limited_role", lambda _url: checks_pass)
    monkeypatch.setattr(setup_database, "verify_admin_view", lambda _admin: True)
