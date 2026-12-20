from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from sre_agent.config import ModelPrice, load_config
from sre_agent.llm import (
    Conversation,
    LLMResponse,
    ToolCall,
    ToolResult,
    Usage,
    cost_usd,
    make_llm_client,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def response(*calls: ToolCall, raw: object = None) -> LLMResponse:
    return LLMResponse(
        text="",
        tool_calls=calls,
        stop="tool_use" if calls else "end",
        usage=Usage(input_tokens=1, output_tokens=1),
        raw_assistant=raw,
    )


def test_models_are_frozen() -> None:
    usage = Usage(input_tokens=1, output_tokens=2)
    with pytest.raises(ValidationError):
        usage.input_tokens = 5  # type: ignore[misc]


def test_usage_defaults_cache_to_zero_and_rejects_negative() -> None:
    usage = Usage(input_tokens=1, output_tokens=2)
    assert (usage.cache_read_tokens, usage.cache_write_tokens) == (0, 0)
    with pytest.raises(ValidationError):
        Usage(input_tokens=-1, output_tokens=0)


def test_equality_ignores_raw_assistant() -> None:
    assert response(raw=[{"a": 1}]) == response(raw=[{"b": 2}])
    assert response(raw=1) != LLMResponse(
        text="x", tool_calls=(), stop="end", usage=Usage(input_tokens=1, output_tokens=1)
    )


def test_cost_with_explicit_cache_prices_is_exact_decimal() -> None:
    price = ModelPrice(
        input_per_mtok_usd=0.10,
        output_per_mtok_usd=0.50,
        cache_read_per_mtok_usd=0.01,
        cache_write_per_mtok_usd=0.125,
    )
    usage = Usage(
        input_tokens=1000, output_tokens=200, cache_read_tokens=5000, cache_write_tokens=800
    )
    # 1000*0.10 + 200*0.50 + 5000*0.01 + 800*0.125 = 100+100+50+100 = 350 per 1e6
    cost = cost_usd(usage, price)
    assert cost == Decimal("0.00035")
    assert isinstance(cost, Decimal)


def test_cost_cache_prices_fall_back_to_input_price() -> None:
    price = ModelPrice(input_per_mtok_usd=0.10, output_per_mtok_usd=0.50)
    usage = Usage(input_tokens=0, output_tokens=0, cache_read_tokens=1000, cache_write_tokens=1000)
    assert cost_usd(usage, price) == Decimal("0.0002")


def test_conversation_builds_turns_in_order() -> None:
    call = ToolCall(id="c1", name="read_file", arguments={"path": "a"})
    convo = Conversation()
    convo.add_user("hi")
    convo.add_assistant(response(call))
    convo.add_tool_results([ToolResult(call_id="c1", content="x", is_error=False)])
    assert [type(t).__name__ for t in convo.turns] == [
        "UserTurn",
        "AssistantTurn",
        "ToolResultsTurn",
    ]


def test_tool_results_must_answer_every_call_of_the_last_assistant_turn() -> None:
    calls = (
        ToolCall(id="c1", name="read_file", arguments={}),
        ToolCall(id="c2", name="read_file", arguments={}),
    )
    convo = Conversation()
    convo.add_user("hi")
    convo.add_assistant(response(*calls))
    with pytest.raises(ValueError, match="tool results"):
        convo.add_tool_results([ToolResult(call_id="c1", content="x", is_error=False)])
    with pytest.raises(ValueError, match="tool results"):
        convo.add_tool_results(
            [ToolResult(call_id=i, content="x", is_error=False) for i in ("c1", "c2", "c3")]
        )


def test_tool_results_without_preceding_tool_calls_rejected() -> None:
    convo = Conversation()
    convo.add_user("hi")
    with pytest.raises(ValueError, match="tool results"):
        convo.add_tool_results([ToolResult(call_id="c1", content="x", is_error=False)])


def test_factory_picks_adapter_by_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    cfg = load_config(REPO_ROOT / "config.yaml")
    client = make_llm_client(cfg)
    assert (client.provider, client.model) == ("anthropic", "claude-haiku-5-5")
    openai_cfg = cfg.model_copy(
        update={"llm": cfg.llm.model_copy(update={"provider": "openai", "model": "gpt-6-luna"})}
    )
    client = make_llm_client(openai_cfg)
    assert (client.provider, client.model) == ("openai", "gpt-6-luna")


def test_new_llm_tunables_have_defaults_and_are_in_config_yaml() -> None:
    cfg = load_config(REPO_ROOT / "config.yaml")
    assert cfg.llm.max_output_tokens == 4000
    assert cfg.llm.timeout_seconds == 60
    assert cfg.llm.max_retries == 2
    assert cfg.llm.oidc_audience == "https://api.anthropic.com"


@pytest.mark.parametrize(
    "provider,model", [("anthropic", "claude-haiku-5-5"), ("openai", "gpt-6-luna")]
)
def test_factory_plumbs_timeout_and_retries(
    monkeypatch: pytest.MonkeyPatch, provider: str, model: str
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    cfg = load_config(REPO_ROOT / "config.yaml")
    llm = cfg.llm.model_copy(
        update={"provider": provider, "model": model, "timeout_seconds": 12.5, "max_retries": 4}
    )
    client = make_llm_client(cfg.model_copy(update={"llm": llm}))
    sdk = client._client  # type: ignore[attr-defined]
    assert sdk.timeout == 12.5
    assert sdk.max_retries == 4
