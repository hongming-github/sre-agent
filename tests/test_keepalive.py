"""Daily database keepalive: a few reads so the free Supabase project is not paused."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from sre_agent.config import load_config
from sre_agent.keepalive import main
from sre_agent.store import StoreError

ROOT = Path(__file__).resolve().parents[1]
CONFIG = load_config(ROOT / "config.yaml")
URL = "postgresql://sre_agent.ref:hunter2@db.example:5432/postgres"
ENV = {CONFIG.database.url_env: URL}


class FakeStore:
    def __init__(self, fail_on: int | None = None) -> None:
        self.reads = 0
        self.closed = False
        self._fail_on = fail_on

    def get_security_pr(self, repo: str, pr_number: int) -> None:
        del repo, pr_number
        self.reads += 1
        if self.reads == self._fail_on:
            raise StoreError(f"query failed {URL}")

    def close(self) -> None:
        self.closed = True


def test_runs_the_configured_number_of_reads_and_closes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = FakeStore()
    assert main(env_vars=ENV, connect=lambda _url: store) == 0
    assert store.reads == CONFIG.database.keepalive_queries
    assert store.closed
    assert capsys.readouterr().out == f"keepalive: ok queries={store.reads}\n"


def test_failed_read_exits_1_closes_and_prints_only_the_class(
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = FakeStore(fail_on=2)
    assert main(env_vars=ENV, connect=lambda _url: store) == 1
    assert store.closed
    out = capsys.readouterr()
    assert out.out + out.err == "keepalive: FAILED StoreError\n"


def test_failed_connection_exits_1_without_leaking_the_url(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def connect(url: str) -> FakeStore:
        raise StoreError(f"could not connect {url}")

    assert main(env_vars=ENV, connect=connect) == 1
    out = capsys.readouterr()
    assert out.out + out.err == "keepalive: FAILED StoreError\n"


def test_missing_url_exits_2_and_names_the_variable(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(env_vars={}, connect=lambda _url: FakeStore()) == 2
    assert CONFIG.database.url_env in capsys.readouterr().err


def test_workflow_runs_every_day_and_holds_only_the_database_secret() -> None:
    text = (ROOT / ".github/workflows/keepalive.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    triggers = workflow.get("on", workflow.get(True))  # PyYAML reads the bare key `on` as True
    assert triggers["schedule"] == [{"cron": CONFIG.schedule.keepalive_cron}]
    assert CONFIG.schedule.keepalive_cron.split()[2:] == ["*", "*", "*"]
    assert "workflow_dispatch" in triggers
    assert workflow["permissions"] == {"contents": "read"}
    assert text.count("${{ secrets.") == 1
    assert "SRE_DATABASE_URL: ${{ secrets.SRE_DATABASE_URL }}" in text
    assert "python -m sre_agent.keepalive" in text
