"""Tests for scripts/run_eval.py (plan task 21): fakes only, no network."""

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from eval_fakes import (
    BASE,
    CONFIG,
    FACTS,
    JUDGE_OK,
    REASON,
    FakeTools,
    JudgeLLM,
    PolicyLLM,
    case,
    golden_data,
)
from sre_agent.config import Config
from sre_agent.github import GitHubError
from sre_agent.llm import LLMClient
from sre_agent.telegram import TelegramError

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_eval.py"
_spec = importlib.util.spec_from_file_location("run_eval", _PATH)
assert _spec is not None
assert _spec.loader is not None
run_eval: Any = importlib.util.module_from_spec(_spec)
sys.modules["run_eval"] = run_eval
_spec.loader.exec_module(run_eval)


class FakeTelegram:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[tuple[Any, str, bytes, str]] = []
        self.fail = fail

    def send_document(self, chat_id: Any, filename: str, content: bytes, caption: str = "") -> int:
        if self.fail:
            raise TelegramError("sendDocument", 500)
        self.sent.append((chat_id, filename, content, caption))
        return 1


def deps_for(telegram: FakeTelegram, fetch: Any = None) -> Any:
    return run_eval.Deps(
        fetch=fetch or (lambda _ghsa: FACTS),
        make_tools=lambda _repo, _sha: FakeTools(),
        make_llm=lambda m: PolicyLLM(m, "exposed" if "claude" in m else "not_exposed"),
        judge=JudgeLLM(JUDGE_OK),
        telegram=telegram,
        chat_id="42",
    )


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    # CONFIG with the invented repos, written as a config file the script can load.
    path = tmp_path / "config.yaml"
    data = json.loads(CONFIG.model_dump_json(by_alias=True))
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def cases_file(tmp_path: Path) -> Path:
    path = tmp_path / "golden.yaml"
    data = golden_data(
        [
            case("zq-one", evidence_any=["src/mw.ts"]),
            case("zq-two", repo="b", verdict="not_exposed"),
        ]
    )
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def invoke(
    tmp_path: Path,
    config_path: Path,
    telegram: FakeTelegram,
    extra: list[str] | None = None,
    env: dict[str, str] | None = None,
    cases: Path | None = None,
    fetch: Any = None,
) -> int:
    return int(
        run_eval.main(
            ["--cases", str(cases or cases_file(tmp_path)), "--out", str(tmp_path / "out")]
            + (extra or ["--models", "claude-haiku-5-5,gpt-6-luna"]),
            env=env or {},
            build=lambda _c, _e: deps_for(telegram, fetch),
            config_path=config_path,
        )
    )


def test_run_prints_aggregates_only_writes_results_and_sends_the_summary(
    tmp_path: Path, config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    telegram = FakeTelegram()
    assert invoke(tmp_path, config_path, telegram) == 0
    out = capsys.readouterr()
    assert "claude-haiku-5-5: ran=2/2" in out.out and "gpt-6-luna: ran=2/2" in out.out
    for private in ("zq-one", "zq-two", "src/mw.ts", "pkg", "GHSA", REASON, "o/a"):
        assert private not in out.out and private not in out.err
    runs = list((tmp_path / "out" / "results").iterdir())
    assert len(runs) == 1
    assert (runs[0] / "cases" / "claude-haiku-5-5" / "zq-one.json").exists()
    assert (runs[0] / "summary.json").exists()
    chat_id, filename, content, caption = telegram.sent[0]
    assert chat_id == "42" and filename == f"eval-{runs[0].name}.md"
    assert content == (runs[0] / "summary.md").read_bytes()
    assert b"zq-one" in content  # the private channel does get the table
    assert caption == f"Eval run {runs[0].name}"


def test_failed_cases_still_exit_zero(tmp_path: Path, config_path: Path) -> None:
    data = golden_data([case("c1", verdict="not_exposed")])  # claude-side fake says exposed
    path = tmp_path / "g.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert invoke(tmp_path, config_path, FakeTelegram(), cases=path) == 0


def test_telegram_failure_does_not_fail_the_run(
    tmp_path: Path, config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert invoke(tmp_path, config_path, FakeTelegram(fail=True)) == 0
    assert "telegram: send failed (status 500)" in capsys.readouterr().out
    assert list((tmp_path / "out" / "results").iterdir())  # results were written first


def test_step_summary_gets_aggregates_only(tmp_path: Path, config_path: Path) -> None:
    summary = tmp_path / "step.md"
    assert (
        invoke(tmp_path, config_path, FakeTelegram(), env={"GITHUB_STEP_SUMMARY": str(summary)})
        == 0
    )
    text = summary.read_text(encoding="utf-8")
    assert "ran=2/2" in text and "zq-one" not in text and "GHSA" not in text


def test_unknown_model_is_a_setup_error(
    tmp_path: Path, config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert invoke(tmp_path, config_path, FakeTelegram(), ["--models", "gpt-9-mystery"]) == 1
    assert "eval setup error" in capsys.readouterr().err


def test_duplicate_models_are_a_setup_error(tmp_path: Path, config_path: Path) -> None:
    extra = ["--models", "claude-haiku-5-5,claude-haiku-5-5"]
    assert invoke(tmp_path, config_path, FakeTelegram(), extra) == 1


def test_bad_golden_set_is_a_setup_error_without_content(
    tmp_path: Path, config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(golden_data([case("c1", repo="not-listed")])), encoding="utf-8")
    assert invoke(tmp_path, config_path, FakeTelegram(), cases=path) == 1
    assert "not-listed" not in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_github_failure_is_a_setup_error_with_status_only(
    tmp_path: Path, config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(ghsa: str) -> Any:
        raise GitHubError(404, f"/advisories/{ghsa}")

    assert invoke(tmp_path, config_path, FakeTelegram(), fetch=boom) == 1
    err = capsys.readouterr().err
    assert "status 404" in err and "GHSA" not in err


def test_missing_env_is_a_setup_error(
    tmp_path: Path, config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run_eval.main(
        ["--cases", str(cases_file(tmp_path)), "--out", str(tmp_path / "out")],
        env={},
        config_path=config_path,
    )
    assert code == 1
    assert "set SRE_GITHUB_TOKEN in the environment" in capsys.readouterr().err


def build_with_judge(monkeypatch: pytest.MonkeyPatch, judge_model: str) -> list[tuple[str, str]]:
    made: list[tuple[str, str]] = []

    def fake_make(config: Config) -> LLMClient:
        made.append((config.llm.provider, config.llm.model))
        return PolicyLLM(config.llm.model)

    monkeypatch.setattr(run_eval, "make_llm_client", fake_make)
    env = {"SRE_GITHUB_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_CHAT_ID": "42"}
    config = BASE.model_copy(
        update={"eval": BASE.eval.model_copy(update={"judge_model": judge_model})}
    )
    deps = run_eval.build_deps(config, env)
    assert deps.judge.model == judge_model
    deps.make_llm("claude-haiku-5-5")
    deps.make_llm("gpt-6-luna")
    assert made[-2:] == [("anthropic", "claude-haiku-5-5"), ("openai", "gpt-6-luna")]
    assert deps.chat_id == "42"
    return made[:-2]


def test_build_deps_wires_providers_by_model_name(monkeypatch: pytest.MonkeyPatch) -> None:
    build_with_judge(monkeypatch, "claude-haiku-5-5")


def test_judge_is_built_with_the_provider_of_its_model_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert build_with_judge(monkeypatch, "gpt-6.2-sol") == [("openai", "gpt-6.2-sol")]
    assert build_with_judge(monkeypatch, "claude-haiku-5-5") == [("anthropic", "claude-haiku-5-5")]
