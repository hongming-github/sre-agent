"""Helpers for adapter tests: recorded JSON fixtures served over httpx2.MockTransport."""

import json
from pathlib import Path
from typing import Any

import httpx2

FIXTURES = Path(__file__).parent / "fixtures" / "llm"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def mock_http(responses: list[Any]) -> tuple[httpx2.Client, list[dict[str, Any]]]:
    """Client for the Anthropic and OpenAI SDKs, which are built on httpx2, not httpx.

    Returns the client and the decoded request bodies. Running out of scripted
    responses fails the test with a 599 instead of reaching a network.
    """
    bodies: list[dict[str, Any]] = []
    queue = list(responses)

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        if not queue:
            return httpx2.Response(599, text="no scripted response left")
        return httpx2.Response(200, json=queue.pop(0))

    return httpx2.Client(transport=httpx2.MockTransport(handler)), bodies
