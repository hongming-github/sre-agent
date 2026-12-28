"""Eval-only search hints and the no-judge mode (docs/finetune-search-hints.md, step 0)."""

from pathlib import Path
from typing import Any

import pytest
import yaml

from eval_fakes import CONFIG as EVAL_CONFIG
from eval_fakes import FACTS, JUDGE_OK, REASON, FakeTools, JudgeLLM, PolicyLLM, case, golden
from sre_agent import evaluation as ev
from sre_agent.explainer import SYSTEM_PROMPT, explain, render_facts, render_hints
from sre_agent.llm import LLMClient, UserTurn
from test_explainer import CONFIG, PR, Recorder, ScriptedLLM, answer
from test_explainer import FakeTools as ExplainTools
from test_run_eval import FakeTelegram, config_path, invoke  # noqa: F401 - config_path is a fixture

GHSA = "GHSA-aaaa-bbbb-cccc"
ROOT = Path(__file__).resolve().parent.parent


def first_user_text(hints: tuple[str, ...]) -> str:
    llm = ScriptedLLM([answer()])
    explain(PR, 7, llm, ExplainTools(), CONFIG, Recorder(), hints=hints)
    assert llm.systems == [SYSTEM_PROMPT]
    turn = llm.conversations[0].turns[0]
    assert isinstance(turn, UserTurn)
    return turn.text


def test_without_hints_the_first_message_is_exactly_the_facts() -> None:
    facts = render_facts(PR, CONFIG.explainer.max_advisory_description_chars)
    assert first_user_text(()) == facts


def test_hints_follow_the_facts_and_are_marked_as_suggestions() -> None:
    facts = render_facts(PR, CONFIG.explainer.max_advisory_description_chars)
    text = first_user_text(("alphaFn", "betaOpt"))
    assert text == facts + "\n" + render_hints(("alphaFn", "betaOpt"))
    assert "alphaFn, betaOpt" in text and "may be wrong" in text


def write_hints(tmp_path: Path, data: Any) -> Path:
    path = tmp_path / "hints.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_load_hints_returns_terms_per_advisory(tmp_path: Path) -> None:
    path = write_hints(tmp_path, {GHSA: ["alphaFn", "betaOpt"]})
    assert ev.load_hints(path, golden([case("c1")])) == {GHSA: ("alphaFn", "betaOpt")}


@pytest.mark.parametrize(
    "data",
    [
        {},  # an advisory in the golden set has no hints: the comparison would be mixed
        {GHSA: []},
        {GHSA: ["zq-secret"] * 6},
        {GHSA: "zq-secret"},
        {GHSA: ["zq-secret\nsecond line"]},
        ["zq-secret"],
    ],
)
def test_bad_hints_are_a_setup_error_without_content(tmp_path: Path, data: Any) -> None:
    with pytest.raises(ev.EvalSetupError) as err:
        ev.load_hints(write_hints(tmp_path, data), golden([case("c1")]))
    assert "zq-secret" not in str(err.value) and "GHSA" not in str(err.value)


class SeesFirstMessage(PolicyLLM):
    def __init__(self) -> None:
        super().__init__("m1")
        self.first: list[str] = []

    def complete(self, system: str, conversation: Any, *args: Any, **kw: Any) -> Any:
        if len(conversation.turns) == 1:
            self.first.append(conversation.turns[0].text)
        return super().complete(system, conversation, *args, **kw)


def run(llm: LLMClient, judge: LLMClient | None, hints: dict[str, tuple[str, ...]]) -> ev.EvalRun:
    return ev.run_eval(
        golden([case("c1", evidence_any=["src/mw.ts"])]),
        EVAL_CONFIG,
        models=["m1"],
        fetch=lambda _ghsa: FACTS,
        make_tools=lambda _repo, _sha: FakeTools(),
        make_llm=lambda _m: llm,
        judge=judge,
        hints=hints,
    )


def test_run_eval_gives_the_model_its_hints_but_not_the_judge() -> None:
    llm, judge = SeesFirstMessage(), JudgeLLM(JUDGE_OK)
    result = run(llm, judge, {GHSA: ("alphaFn",)})
    assert "alphaFn" in llm.first[0]
    judged = judge.conversations[0].turns[0]
    assert isinstance(judged, UserTurn) and "alphaFn" not in judged.text
    assert result.hinted and ev.summary_json(result, "t")["hinted"] is True


def test_run_without_a_judge_costs_only_the_candidate_and_says_skipped() -> None:
    result = run(PolicyLLM("m1"), None, {})
    assert result.results[0].judge.status == "skipped"
    assert result.results[0].total_cost == result.results[0].outcome.run.cost_usd
    assert not result.budget_hit and not result.hinted
    text = "\n".join(ev.aggregate_lines(result))
    assert "judge=skipped" in text and "judge=0/1" not in text


def test_script_flags_reach_the_run_and_print_no_hint(
    tmp_path: Path,
    config_path: Path,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    hints = write_hints(tmp_path, {GHSA: ["zqHint"]})
    telegram = FakeTelegram()
    extra = ["--models", "claude-haiku-5-5", "--hints", str(hints), "--no-judge"]
    assert invoke(tmp_path, config_path, telegram, extra) == 0
    out = capsys.readouterr()
    assert "judge=skipped" in out.out and "hinted=True" in out.out
    for private in ("zqHint", "GHSA", REASON):
        assert private not in out.out + out.err


def test_workflow_inputs_default_to_the_normal_eval() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/eval.yml").read_text(encoding="utf-8"))
    inputs = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]
    assert inputs["hints"]["default"] is False and inputs["judge"]["default"] is True


def test_daily_job_never_passes_hints() -> None:
    assert "hints" not in (ROOT / "src/sre_agent/daily.py").read_text(encoding="utf-8")
