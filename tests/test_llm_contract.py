"""Plan task 13p verify: one scripted conversation, two adapters, same normalized output."""

from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import openai

from llm_fakes import load, mock_http
from sre_agent.config import load_config
from sre_agent.llm import (
    Conversation,
    LLMClient,
    LLMResponse,
    ToolResult,
    ToolSpec,
    Usage,
    cost_usd,
)
from sre_agent.llm_anthropic import AnthropicClient
from sre_agent.llm_openai import OpenAIClient

CONFIG = load_config(Path(__file__).resolve().parent.parent / "config.yaml")
TOOLS = [
    ToolSpec(
        name="read_file",
        description="Read a file",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
    )
]


def anthropic_client() -> LLMClient:
    http, _ = mock_http([load("anthropic_tool_use.json"), load("anthropic_final.json")])
    return AnthropicClient("claude-haiku-5-5", anthropic.Anthropic(api_key="k", http_client=http))


def openai_client() -> LLMClient:
    http, _ = mock_http([load("openai_tool_use.json"), load("openai_final.json")])
    return OpenAIClient("gpt-6-luna", openai.OpenAI(api_key="k", http_client=http))


def run_script(client: LLMClient) -> tuple[LLMResponse, LLMResponse]:
    """User asks, model calls read_file once, we answer, model gives the final text."""
    convo = Conversation()
    convo.add_user("Is this site exposed to the middleware bypass?")
    first = client.complete("system", convo, TOOLS, 1000)
    convo.add_assistant(first)
    convo.add_tool_results(
        [
            ToolResult(call_id=c.id, content="3: if (!session) redirect()", is_error=False)
            for c in first.tool_calls
        ]
    )
    return first, client.complete("system", convo, TOOLS, 1000)


def normalized(resp: LLMResponse) -> tuple[str, list[tuple[str, dict[str, Any]]], str, Usage]:
    return (resp.text, [(c.name, c.arguments) for c in resp.tool_calls], resp.stop, resp.usage)


def test_both_adapters_give_identical_normalized_output() -> None:
    a_first, a_final = run_script(anthropic_client())
    o_first, o_final = run_script(openai_client())
    assert normalized(a_first) == normalized(o_first)
    assert normalized(a_final) == normalized(o_final)
    assert a_first.raw_assistant != o_first.raw_assistant  # but each keeps its own items
    assert a_first.tool_calls[0].name == "read_file"
    assert a_first.tool_calls[0].arguments == {"path": "proxy.ts"}
    assert a_first.stop == "tool_use" and a_final.stop == "end"


def test_cost_matches_hand_calculation() -> None:
    # Both providers' prices are 0.10 in / 0.50 out / 0.01 cached read per 1M tokens.
    # Turn 1: 1600 uncached in, 50 out. Turn 2: 40 uncached in, 1000 cache read, 30 out.
    # in:    1640 * 0.10 / 1e6 = 0.000164
    # read:  1000 * 0.01 / 1e6 = 0.000010
    # out:     80 * 0.50 / 1e6 = 0.000040
    expected = Decimal("0.000214")
    for client, model in (
        (anthropic_client(), "claude-haiku-5-5"),
        (openai_client(), "gpt-6-luna"),
    ):
        first, final = run_script(client)
        total = sum(
            (cost_usd(r.usage, CONFIG.llm.prices[model]) for r in (first, final)), Decimal(0)
        )
        assert total == expected
