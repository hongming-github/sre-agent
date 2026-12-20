"""Anthropic adapter tests against recorded Messages API responses.

Response shape: https://docs.anthropic.com/en/api/messages (content blocks,
stop_reason, usage with cache_creation_input_tokens / cache_read_input_tokens).
"""

import copy
from typing import Any

import anthropic
import httpx2
import pytest

from llm_fakes import load, mock_http
from sre_agent.llm import Conversation, ToolCall, ToolResult, ToolSpec
from sre_agent.llm_anthropic import AnthropicClient

TOOLS = [
    ToolSpec(
        name="read_file",
        description="Read a file",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    )
]


def client_for(responses: list[Any]) -> tuple[AnthropicClient, list[dict[str, Any]]]:
    http, bodies = mock_http(responses)
    sdk = anthropic.Anthropic(api_key="test-key", http_client=http, max_retries=0)
    return AnthropicClient("claude-haiku-5-5", sdk), bodies


def test_provider_and_model() -> None:
    client, _ = client_for([])
    assert (client.provider, client.model) == ("anthropic", "claude-haiku-5-5")


def test_tool_use_turn_is_normalized() -> None:
    client, _ = client_for([load("anthropic_tool_use.json")])
    convo = Conversation()
    convo.add_user("Is this site exposed?")
    resp = client.complete("sys", convo, TOOLS, 1000)
    assert resp.stop == "tool_use"
    assert resp.text == ""
    assert resp.tool_calls == (
        ToolCall(
            id="toolu_01A09q90qw90lq917835lq9", name="read_file", arguments={"path": "proxy.ts"}
        ),
    )
    assert (resp.usage.input_tokens, resp.usage.output_tokens) == (1600, 50)


def test_request_shape_has_no_forbidden_parameters() -> None:
    client, bodies = client_for([load("anthropic_final.json")])
    convo = Conversation()
    convo.add_user("hello")
    client.complete("be brief", convo, TOOLS, 777)
    body = bodies[0]
    assert body["model"] == "claude-haiku-5-5"
    assert body["max_tokens"] == 777
    assert body["system"] == "be brief"
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["messages"] == [{"role": "user", "content": "hello"}]
    assert body["tools"] == [
        {"name": "read_file", "description": "Read a file", "input_schema": TOOLS[0].input_schema}
    ]
    for forbidden in ("thinking", "temperature", "top_p", "top_k", "tool_choice"):
        assert forbidden not in body


def test_second_request_replays_assistant_content_verbatim_and_sends_tool_result() -> None:
    first = load("anthropic_tool_use.json")
    client, bodies = client_for([first, load("anthropic_final.json")])
    convo = Conversation()
    convo.add_user("Is this site exposed?")
    resp = client.complete("sys", convo, TOOLS, 1000)
    convo.add_assistant(resp)
    convo.add_tool_results(
        [ToolResult(call_id=resp.tool_calls[0].id, content="1: export x", is_error=False)]
    )
    final = client.complete("sys", convo, TOOLS, 1000)

    messages = bodies[1]["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    # thinking block (empty text, signature) comes back unchanged
    assert messages[1]["content"] == first["content"]
    assert messages[2]["content"] == [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_01A09q90qw90lq917835lq9",
            "content": "1: export x",
            "is_error": False,
        }
    ]
    assert final.stop == "end"
    assert final.text.startswith("Exposed:")
    assert (final.usage.input_tokens, final.usage.cache_read_tokens) == (40, 1000)


def test_all_tool_results_of_a_turn_go_in_one_user_message() -> None:
    two = copy.deepcopy(load("anthropic_tool_use.json"))
    two["content"].append(
        {"type": "tool_use", "id": "toolu_02", "name": "read_file", "input": {"path": "b.ts"}}
    )
    client, bodies = client_for([two, load("anthropic_final.json")])
    convo = Conversation()
    convo.add_user("q")
    resp = client.complete("s", convo, TOOLS, 100)
    convo.add_assistant(resp)
    convo.add_tool_results(
        [
            ToolResult(call_id="toolu_01A09q90qw90lq917835lq9", content="a", is_error=False),
            ToolResult(call_id="toolu_02", content="not found", is_error=True),
        ]
    )
    client.complete("s", convo, TOOLS, 100)
    messages = bodies[1]["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    blocks = messages[2]["content"]
    assert [b["tool_use_id"] for b in blocks] == ["toolu_01A09q90qw90lq917835lq9", "toolu_02"]
    assert [b["is_error"] for b in blocks] == [False, True]


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("end_turn", "end"),
        ("tool_use", "tool_use"),
        ("max_tokens", "max_tokens"),
        ("refusal", "refusal"),
        ("stop_sequence", "other"),
        ("pause_turn", "other"),
    ],
)
def test_stop_reason_mapping(reason: str, expected: str) -> None:
    body = copy.deepcopy(load("anthropic_final.json"))
    body["stop_reason"] = reason
    client, _ = client_for([body])
    convo = Conversation()
    convo.add_user("q")
    assert client.complete("s", convo, TOOLS, 10).stop == expected


def test_cache_creation_tokens_and_none_usage_fields() -> None:
    body = copy.deepcopy(load("anthropic_final.json"))
    body["usage"]["cache_creation_input_tokens"] = 700
    body["usage"]["cache_read_input_tokens"] = None
    client, _ = client_for([body])
    convo = Conversation()
    convo.add_user("q")
    usage = client.complete("s", convo, TOOLS, 10).usage
    assert (usage.cache_write_tokens, usage.cache_read_tokens) == (700, 0)


def test_missing_cache_fields_count_as_zero() -> None:
    body = copy.deepcopy(load("anthropic_final.json"))
    del body["usage"]["cache_creation_input_tokens"]
    del body["usage"]["cache_read_input_tokens"]
    client, _ = client_for([body])
    convo = Conversation()
    convo.add_user("q")
    usage = client.complete("s", convo, TOOLS, 10).usage
    assert (usage.cache_write_tokens, usage.cache_read_tokens) == (0, 0)


def test_api_error_propagates() -> None:
    http = httpx2.Client(transport=httpx2.MockTransport(lambda _r: httpx2.Response(500, json={})))
    sdk = anthropic.Anthropic(api_key="test-key", http_client=http, max_retries=0)
    convo = Conversation()
    convo.add_user("q")
    with pytest.raises(anthropic.APIStatusError):
        AnthropicClient("claude-haiku-5-5", sdk).complete("s", convo, TOOLS, 10)


def test_tools_parameter_is_omitted_when_there_are_no_tools() -> None:
    client, bodies = client_for([load("anthropic_final.json")])
    convo = Conversation()
    convo.add_user("hello")
    client.complete("sys", convo, (), 100)
    assert "tools" not in bodies[0]
    assert bodies[0]["cache_control"] == {"type": "ephemeral"}


def test_tools_parameter_is_sent_when_there_are_tools() -> None:
    client, bodies = client_for([load("anthropic_final.json")])
    convo = Conversation()
    convo.add_user("hello")
    client.complete("sys", convo, TOOLS, 100)
    assert len(bodies[0]["tools"]) == 1


SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}


def test_output_config_is_sent_only_when_a_schema_is_given() -> None:
    client, bodies = client_for([load("anthropic_final.json"), load("anthropic_final.json")])
    convo = Conversation()
    convo.add_user("hello")
    client.complete("sys", convo, TOOLS, 100)
    client.complete("sys", convo, TOOLS, 100, output_schema=SCHEMA)
    assert "output_config" not in bodies[0]
    assert bodies[1]["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}}
