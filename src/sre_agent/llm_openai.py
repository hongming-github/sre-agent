"""OpenAI Responses API adapter."""

import json
from collections.abc import Mapping, Sequence
from typing import Any

import openai

from sre_agent.llm import (
    AssistantTurn,
    Conversation,
    LLMResponse,
    Stop,
    ToolCall,
    ToolResultsTurn,
    ToolSpec,
    Usage,
    UserTurn,
)


class OpenAIClient:
    provider = "openai"

    def __init__(self, model: str, client: openai.OpenAI) -> None:
        self.model = model
        self._client = client

    def complete(
        self,
        system: str,
        conversation: Conversation,
        tools: Sequence[ToolSpec],
        max_tokens: int,
        output_schema: Mapping[str, Any] | None = None,
    ) -> LLMResponse:
        # store=False keeps prompts and code snippets out of OpenAI's stored
        # responses; the encrypted reasoning items let us replay reasoning
        # statelessly, as the API requires between tool calls.
        response = self._client.responses.create(
            model=self.model,
            instructions=system,
            input=_input_items(conversation),  # type: ignore[arg-type]
            # No tools: leave the parameter out rather than send an empty list.
            tools=[
                {
                    "type": "function",
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.input_schema,
                    "strict": False,
                }
                for t in tools
            ]
            or openai.omit,
            text=(
                {
                    "format": {
                        "type": "json_schema",
                        "name": "answer",
                        "schema": dict(output_schema),
                        "strict": True,
                    }
                }
                if output_schema is not None
                else openai.omit
            ),
            max_output_tokens=max_tokens,
            store=False,
            include=["reasoning.encrypted_content"],
        )
        items = [item.model_dump(exclude_none=True) for item in response.output]
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        refused = False
        for item in items:
            if item["type"] == "function_call":
                calls.append(_tool_call(item))
            elif item["type"] == "message":
                for part in item["content"]:
                    if part["type"] == "output_text":
                        text_parts.append(part["text"])
                    elif part["type"] == "refusal":
                        refused = True

        usage = response.usage
        assert usage is not None  # always present on a completed, non-streamed response
        cached = usage.input_tokens_details.cached_tokens
        written = usage.input_tokens_details.cache_write_tokens
        reason = response.incomplete_details.reason if response.incomplete_details else None
        return LLMResponse(
            text="".join(text_parts),
            tool_calls=tuple(calls),
            stop=_stop(response.status, reason, refused, bool(calls)),
            usage=Usage(
                # OpenAI's input_tokens includes cached and cache-write tokens.
                input_tokens=usage.input_tokens - cached - written,
                output_tokens=usage.output_tokens,
                cache_read_tokens=cached,
                cache_write_tokens=written,
            ),
            raw_assistant=items,
        )


def _stop(status: str | None, reason: str | None, refused: bool, has_calls: bool) -> Stop:
    if status == "incomplete":
        if reason == "max_output_tokens":
            return "max_tokens"
        return "refusal" if reason == "content_filter" else "other"
    if status != "completed":
        return "other"
    if refused:
        return "refusal"
    return "tool_use" if has_calls else "end"


def _tool_call(item: dict[str, Any]) -> ToolCall:
    try:
        arguments = json.loads(item["arguments"])
    except json.JSONDecodeError:
        return ToolCall(
            id=item["call_id"], name=item["name"], arguments={}, arguments_error="invalid JSON"
        )
    if not isinstance(arguments, dict):
        return ToolCall(
            id=item["call_id"],
            name=item["name"],
            arguments={},
            arguments_error="arguments are not a JSON object",
        )
    return ToolCall(id=item["call_id"], name=item["name"], arguments=arguments)


def _input_items(conversation: Conversation) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for turn in conversation.turns:
        if isinstance(turn, UserTurn):
            items.append({"role": "user", "content": turn.text})
        elif isinstance(turn, AssistantTurn):
            items.extend(turn.response.raw_assistant)
        elif isinstance(turn, ToolResultsTurn):
            # function_call_output has no error flag, so mark errors in the text.
            items.extend(
                {
                    "type": "function_call_output",
                    "call_id": r.call_id,
                    "output": f"Error: {r.content}" if r.is_error else r.content,
                }
                for r in turn.results
            )
    return items


def make_openai_client(
    model: str, timeout_seconds: float = 60.0, max_retries: int = 2
) -> OpenAIClient:
    # The SDK reads OPENAI_API_KEY itself; this code never touches the key.
    return OpenAIClient(model, openai.OpenAI(timeout=timeout_seconds, max_retries=max_retries))
