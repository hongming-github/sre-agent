import pytest

import sre_agent
from sre_agent import health


def test_status_reports_package_version() -> None:
    assert health.status("installed")["version"] == sre_agent.__version__


def test_status_echoes_import_mode_and_service() -> None:
    result = health.status("sys.path")
    assert result["import_mode"] == "sys.path"
    assert result["service"] == "sre-agent"


def test_status_reads_region_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_REGION", "sin1")
    assert health.status("installed")["region"] == "sin1"


def test_status_region_defaults_to_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VERCEL_REGION", raising=False)
    assert health.status("installed")["region"] == "unknown"


def test_status_exposes_only_expected_keys() -> None:
    # Guard against leaking env values as the endpoint is public.
    assert set(health.status("installed")) == {"service", "version", "import_mode", "region"}
