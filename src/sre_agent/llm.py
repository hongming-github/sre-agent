"""Provider-neutral LLM interface (ADR 0007).

Domain code (the explainer loop) depends only on this module. Each provider
adapter converts a `Conversation` to its own wire format and the response back
to `LLMResponse`.
"""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from sre_agent.config import Config, ModelPrice

_Count = Annotated[int, Field(ge=0)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolSpec(_Model):
    name: str
    description: str
    input_schema: dict[str, Any]


class ToolCall(_Model):
    id: str
    name: str
    arguments: dict[str, Any]
    # Set when the provider sent arguments that are not a JSON object (OpenAI
    # sends a JSON string that can be malformed). `arguments` is then {} and the
    # caller answers the call with an error result.
    arguments_error: str | None = None


class ToolResult(_Model):
    call_id: str
    content: str
    is_error: bool


class Usage(_Model):
    # Uncached input only: cache reads and writes are counted separately, so the
    # four fields add up to the tokens billed and cost_usd needs no provider rules.
    input_tokens: _Count
    output_tokens: _Count
    cache_read_tokens: _Count = 0
    cache_write_tokens: _Count = 0


Stop = Literal["end", "tool_use", "max_tokens", "refusal", "other"]


class LLMResponse(_Model):
    text: str
    tool_calls: tuple[ToolCall, ...]
    stop: Stop
    usage: Usage
    # The provider's own assistant output items, replayed unchanged on the next
    # turn (Anthropic thinking blocks and OpenAI reasoning items must come back).
    raw_assistant: Any = None

    def __eq__(self, other: object) -> bool:
        # raw_assistant differs per provider by design; contract tests compare the rest.
        if not isinstance(other, LLMResponse):
            return NotImplemented
        return self.model_dump(exclude={"raw_assistant"}) == other.model_dump(
            exclude={"raw_assistant"}
        )

    __hash__ = None  # type: ignore[assignment]


class UserTurn(_Model):
    text: str


class AssistantTurn(_Model):
    response: LLMResponse


class ToolResultsTurn(_Model):
    results: tuple[ToolResult, ...]


Turn = UserTurn | AssistantTurn | ToolResultsTurn


class Conversation:
    """The caller appends turns; adapters read `turns`."""

    def __init__(self) -> None:
        self._turns: list[Turn] = []

    @property
    def turns(self) -> tuple[Turn, ...]:
        return tuple(self._turns)

    def add_user(self, text: str) -> None:
        self._turns.append(UserTurn(text=text))

    def add_assistant(self, response: LLMResponse) -> None:
        self._turns.append(AssistantTurn(response=response))

    def add_tool_results(self, results: Sequence[ToolResult]) -> None:
        last = self._turns[-1] if self._turns else None
        expected = (
            sorted(c.id for c in last.response.tool_calls)
            if isinstance(last, AssistantTurn)
            else []
        )
        if not expected or sorted(r.call_id for r in results) != expected:
            raise ValueError(
                "tool results must answer exactly the calls of the last assistant turn"
            )
        self._turns.append(ToolResultsTurn(results=tuple(results)))


class LLMClient(Protocol):
    provider: str
    model: str

    def complete(
        self,
        system: str,
        conversation: Conversation,
        tools: Sequence[ToolSpec],
        max_tokens: int,
        output_schema: Mapping[str, Any] | None = None,
    ) -> LLMResponse: ...


def cost_usd(usage: Usage, price: ModelPrice) -> Decimal:
    # Decimal(str(x)) keeps 0.1 as 0.1 instead of the float's binary expansion.
    def rate(value: float | None) -> Decimal:
        return Decimal(str(value if value is not None else price.input_per_mtok_usd))

    total = (
        usage.input_tokens * rate(price.input_per_mtok_usd)
        + usage.output_tokens * Decimal(str(price.output_per_mtok_usd))
        + usage.cache_read_tokens * rate(price.cache_read_per_mtok_usd)
        + usage.cache_write_tokens * rate(price.cache_write_per_mtok_usd)
    )
    return total / Decimal(1_000_000)


def make_llm_client(config: Config) -> LLMClient:
    # Imported here so using one provider never needs the other SDK loaded.
    if config.llm.provider == "anthropic":
        from sre_agent.llm_anthropic import make_anthropic_client

        return make_anthropic_client(
            config.llm.model,
            config.llm.timeout_seconds,
            config.llm.max_retries,
            config.llm.oidc_audience,
        )
    from sre_agent.llm_openai import make_openai_client

    return make_openai_client(config.llm.model, config.llm.timeout_seconds, config.llm.max_retries)


_OAUTH_CODE_MAX = 40


def error_category(exc: BaseException) -> str:
    """Class name, HTTP status and OAuth `error` code (RFC 6749) of an SDK error.

    Never the message, `error_description` or any other body field: those can
    quote request content or credentials, and Actions logs here are public.
    """
    parts = [type(exc).__name__]
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        parts.append(str(status))
    body = getattr(exc, "body", None)
    code = body.get("error") if isinstance(body, dict) else None
    if isinstance(code, str):
        code = re.sub(r"[^a-z_]", "", code[:_OAUTH_CODE_MAX])
        if code:
            parts.append(code)
    return " ".join(parts)
