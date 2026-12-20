"""Anthropic Messages API adapter."""

import os
from collections.abc import Mapping, Sequence
from typing import Any

import anthropic
from anthropic.lib.credentials import WorkloadIdentityCredentials
from anthropic.types import ToolParam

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
from sre_agent.oidc import github_oidc_token_provider

_STOP: dict[str | None, Stop] = {
    "end_turn": "end",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "refusal": "refusal",
}


class AnthropicClient:
    provider = "anthropic"

    def __init__(self, model: str, client: anthropic.Anthropic) -> None:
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
        # No thinking/temperature/sampling/tool_choice: current models run adaptive
        # thinking by default and reject forced tool choice. Top-level cache_control
        # caches the growing prefix automatically.
        message = self._client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=_messages(conversation),
            # An empty tools list is rejected: leave the parameter out entirely.
            tools=[
                ToolParam(name=t.name, description=t.description, input_schema=t.input_schema)
                for t in tools
            ]
            or anthropic.omit,
            # Constrains only the final text, not tool calls. Parse it on end_turn only.
            output_config=(
                {"format": {"type": "json_schema", "schema": dict(output_schema)}}
                if output_schema is not None
                else anthropic.omit
            ),
            cache_control={"type": "ephemeral"},
        )
        blocks = [b.model_dump(exclude_none=True) for b in message.content]
        usage = message.usage
        return LLMResponse(
            text="".join(b["text"] for b in blocks if b["type"] == "text"),
            tool_calls=tuple(
                ToolCall(id=b["id"], name=b["name"], arguments=b["input"])
                for b in blocks
                if b["type"] == "tool_use"
            ),
            stop=_STOP.get(message.stop_reason, "other"),
            usage=Usage(
                input_tokens=usage.input_tokens,  # already uncached on Anthropic
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_input_tokens or 0,
                cache_write_tokens=usage.cache_creation_input_tokens or 0,
            ),
            raw_assistant=blocks,
        )


def _messages(conversation: Conversation) -> list[Any]:
    messages: list[Any] = []
    for turn in conversation.turns:
        if isinstance(turn, UserTurn):
            messages.append({"role": "user", "content": turn.text})
        elif isinstance(turn, AssistantTurn):
            messages.append({"role": "assistant", "content": turn.response.raw_assistant})
        elif isinstance(turn, ToolResultsTurn):
            # All results of one assistant turn in a single user message.
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": r.call_id,
                            "content": r.content,
                            "is_error": r.is_error,
                        }
                        for r in turn.results
                    ],
                }
            )
    return messages


def make_anthropic_client(
    model: str,
    timeout_seconds: float = 60.0,
    max_retries: int = 2,
    oidc_audience: str = "https://api.anthropic.com",
    *,
    env: Mapping[str, str] | None = None,
) -> AnthropicClient:
    # This code never reads or logs an API key. In GitHub Actions (id-token: write)
    # each token exchange gets a fresh GitHub OIDC JWT: one JWT cannot be exchanged
    # twice and expires within minutes. Elsewhere the SDK default chain applies.
    env = os.environ if env is None else env
    if (
        env.get("ACTIONS_ID_TOKEN_REQUEST_URL")
        and env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
        and env.get("ANTHROPIC_FEDERATION_RULE_ID")
        and env.get("ANTHROPIC_ORGANIZATION_ID")
    ):
        credentials = WorkloadIdentityCredentials(
            identity_token_provider=github_oidc_token_provider(oidc_audience, env),
            federation_rule_id=env["ANTHROPIC_FEDERATION_RULE_ID"],
            organization_id=env["ANTHROPIC_ORGANIZATION_ID"],
            service_account_id=env.get("ANTHROPIC_SERVICE_ACCOUNT_ID") or None,
            workspace_id=env.get("ANTHROPIC_WORKSPACE_ID") or None,
        )
        return AnthropicClient(
            model,
            anthropic.Anthropic(
                credentials=credentials, timeout=timeout_seconds, max_retries=max_retries
            ),
        )
    return AnthropicClient(
        model, anthropic.Anthropic(timeout=timeout_seconds, max_retries=max_retries)
    )
