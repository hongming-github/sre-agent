"""OpenAI adapter tests against recorded Responses API responses.

Shapes (checked 2026-12-19 on developers.openai.com): function tool definition,
`function_call` output items (call_id, name, arguments as a JSON string),
`function_call_output` input items, reasoning items passed back unchanged,
usage.input_tokens_details.cached_tokens, status and incomplete_details.reason.
"""

import copy
from typing import Any

import httpx2
import openai
import pytest

from llm_fakes import load, mock_http
from sre_agent.llm import Conversation, ToolResult, ToolSpec
from sre_agent.llm_openai import OpenAIClient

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


def client_for(responses: list[Any]) -> tuple[OpenAIClient, list[dict[str, Any]]]:
    http, bodies = mock_http(responses)
    sdk = openai.OpenAI(api_key="test-key", http_client=http, max_retries=0)
    return OpenAIClient("gpt-6-luna", sdk), bodies


def ask(client: OpenAIClient, max_tokens: int = 100) -> Any:
    convo = Conversation()
    convo.add_user("q")
    return client.complete("sys", convo, TOOLS, max_tokens)


def test_provider_and_model() -> None:
    client, _ = client_for([])
    assert (client.provider, client.model) == ("openai", "gpt-6-luna")


def test_tool_call_turn_is_normalized_with_json_arguments_parsed() -> None:
    client, _ = client_for([load("openai_tool_use.json")])
    resp = ask(client)
    assert resp.stop == "tool_use"
    assert resp.text == ""
    (call,) = resp.tool_calls
    assert (call.id, call.name, call.arguments) == ("call_9xYz", "read_file", {"path": "proxy.ts"})
    assert call.arguments_error is None
    assert (resp.usage.input_tokens, resp.usage.output_tokens) == (1600, 50)


def test_request_shape() -> None:
    client, bodies = client_for([load("openai_final.json")])
    ask(client, 321)
    body = bodies[0]
    assert body["model"] == "gpt-6-luna"
    assert body["instructions"] == "sys"
    assert body["max_output_tokens"] == 321
    assert body["input"] == [{"role": "user", "content": "q"}]
    assert body["tools"] == [
        {
            "type": "function",
            "name": "read_file",
            "description": "Read a file",
            "parameters": TOOLS[0].input_schema,
            "strict": False,
        }
    ]
    assert body["store"] is False
    assert body["include"] == ["reasoning.encrypted_content"]
    for forbidden in ("temperature", "top_p", "tool_choice", "previous_response_id"):
        assert forbidden not in body


def test_second_request_replays_output_items_and_sends_function_call_output() -> None:
    first = load("openai_tool_use.json")
    client, bodies = client_for([first, load("openai_final.json")])
    convo = Conversation()
    convo.add_user("q")
    resp = client.complete("sys", convo, TOOLS, 100)
    convo.add_assistant(resp)
    convo.add_tool_results([ToolResult(call_id="call_9xYz", content="1: x", is_error=False)])
    final = client.complete("sys", convo, TOOLS, 100)

    items = bodies[1]["input"]
    assert items[0] == {"role": "user", "content": "q"}
    # reasoning item and function_call come back unchanged
    assert items[1:3] == first["output"]
    assert items[3] == {"type": "function_call_output", "call_id": "call_9xYz", "output": "1: x"}
    assert final.stop == "end"
    assert final.text.startswith("Exposed:")
    # OpenAI input_tokens includes cached tokens; ours is the uncached part
    assert (final.usage.input_tokens, final.usage.cache_read_tokens) == (40, 1000)


def test_tool_error_result_is_marked_in_output_text() -> None:
    client, bodies = client_for([load("openai_tool_use.json"), load("openai_final.json")])
    convo = Conversation()
    convo.add_user("q")
    convo.add_assistant(client.complete("sys", convo, TOOLS, 100))
    convo.add_tool_results(
        [ToolResult(call_id="call_9xYz", content="file not found", is_error=True)]
    )
    client.complete("sys", convo, TOOLS, 100)
    assert bodies[1]["input"][-1]["output"] == "Error: file not found"


def test_bad_json_arguments_become_empty_dict_with_error_flag() -> None:
    body = copy.deepcopy(load("openai_tool_use.json"))
    body["output"][1]["arguments"] = "{not json"
    client, _ = client_for([body])
    (call,) = ask(client).tool_calls
    assert call.arguments == {}
    assert call.arguments_error is not None


def test_non_object_json_arguments_are_flagged() -> None:
    body = copy.deepcopy(load("openai_tool_use.json"))
    body["output"][1]["arguments"] = "[1, 2]"
    client, _ = client_for([body])
    (call,) = ask(client).tool_calls
    assert call.arguments == {} and call.arguments_error is not None


def test_incomplete_max_output_tokens() -> None:
    body = copy.deepcopy(load("openai_final.json"))
    body["status"] = "incomplete"
    body["incomplete_details"] = {"reason": "max_output_tokens"}
    client, _ = client_for([body])
    assert ask(client).stop == "max_tokens"


def test_incomplete_content_filter_is_refusal() -> None:
    body = copy.deepcopy(load("openai_final.json"))
    body["status"] = "incomplete"
    body["incomplete_details"] = {"reason": "content_filter"}
    client, _ = client_for([body])
    assert ask(client).stop == "refusal"


def test_refusal_content_item_is_refusal() -> None:
    body = copy.deepcopy(load("openai_final.json"))
    body["output"][0]["content"] = [{"type": "refusal", "refusal": "I can't help with that."}]
    client, _ = client_for([body])
    resp = ask(client)
    assert resp.stop == "refusal"
    assert resp.text == ""


def test_failed_status_is_other() -> None:
    body = copy.deepcopy(load("openai_final.json"))
    body["status"] = "failed"
    client, _ = client_for([body])
    assert ask(client).stop == "other"


def test_cache_write_tokens_are_not_double_counted_as_uncached_input() -> None:
    body = copy.deepcopy(load("openai_final.json"))
    body["usage"]["input_tokens_details"] = {"cached_tokens": 300, "cache_write_tokens": 200}
    client, _ = client_for([body])
    usage = ask(client).usage
    assert (usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens) == (
        540,
        300,
        200,
    )


def test_api_error_propagates() -> None:
    http = httpx2.Client(transport=httpx2.MockTransport(lambda _r: httpx2.Response(500, json={})))
    sdk = openai.OpenAI(api_key="test-key", http_client=http, max_retries=0)
    with pytest.raises(openai.APIStatusError):
        ask(OpenAIClient("gpt-6-luna", sdk))


def test_tools_parameter_is_omitted_when_there_are_no_tools() -> None:
    client, bodies = client_for([load("openai_final.json")])
    convo = Conversation()
    convo.add_user("q")
    client.complete("sys", convo, (), 100)
    assert "tools" not in bodies[0]


def test_tools_parameter_is_sent_when_there_are_tools() -> None:
    client, bodies = client_for([load("openai_final.json")])
    ask(client)
    assert len(bodies[0]["tools"]) == 1


SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}


def test_text_format_is_sent_only_when_a_schema_is_given() -> None:
    client, bodies = client_for([load("openai_final.json"), load("openai_final.json")])
    convo = Conversation()
    convo.add_user("q")
    client.complete("sys", convo, TOOLS, 100)
    client.complete("sys", convo, TOOLS, 100, output_schema=SCHEMA)
    assert "text" not in bodies[0]
    assert bodies[1]["text"] == {
        "format": {"type": "json_schema", "name": "answer", "schema": SCHEMA, "strict": True}
    }
