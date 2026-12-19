from pathlib import Path

import pytest

from sre_agent import migrate
from sre_agent.migrate import Migration, MigrationError


def _m(version: str, sql: str = "select 1") -> Migration:
    return Migration(version, sql, migrate.checksum(sql))


def test_checksum_is_sha256_hex() -> None:
    assert migrate.checksum("abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


def test_discover_sorts_by_file_name(tmp_path: Path) -> None:
    (tmp_path / "0002_b.sql").write_text("select 2")
    (tmp_path / "0001_a.sql").write_text("select 1")
    found = migrate.discover(tmp_path)
    assert [m.version for m in found] == ["0001_a.sql", "0002_b.sql"]
    assert found[0].checksum == migrate.checksum("select 1")


def test_discover_rejects_badly_named_file(tmp_path: Path) -> None:
    (tmp_path / "init.sql").write_text("select 1")
    with pytest.raises(MigrationError, match="bad migration file name"):
        migrate.discover(tmp_path)


def test_pending_returns_everything_when_nothing_applied() -> None:
    ms = [_m("0002_b.sql"), _m("0001_a.sql")]
    assert [m.version for m in migrate.pending(ms, {})] == ["0001_a.sql", "0002_b.sql"]


def test_pending_skips_applied_versions() -> None:
    a, b = _m("0001_a.sql"), _m("0002_b.sql")
    assert migrate.pending([a, b], {a.version: a.checksum}) == [b]


def test_pending_is_empty_when_all_applied() -> None:
    a = _m("0001_a.sql")
    assert migrate.pending([a], {a.version: a.checksum}) == []


def test_pending_detects_changed_checksum() -> None:
    a = _m("0001_a.sql")
    with pytest.raises(MigrationError, match="checksum changed"):
        migrate.pending([a], {a.version: "0" * 64})


def test_pending_detects_applied_file_missing_from_disk() -> None:
    with pytest.raises(MigrationError, match="missing from disk"):
        migrate.pending([], {"0001_a.sql": "x"})


def test_main_requires_url_env(capsys: pytest.CaptureFixture[str]) -> None:
    assert migrate.main({}) == 2
    assert migrate.URL_ENV in capsys.readouterr().err


def test_main_never_prints_the_url(capsys: pytest.CaptureFixture[str]) -> None:
    url = "postgresql://admin:hunter2@127.0.0.1:1/db?connect_timeout=1"
    assert migrate.main({migrate.URL_ENV: url}) == 1
    out = capsys.readouterr()
    assert "hunter2" not in out.out + out.err
