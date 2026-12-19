"""Shared helpers for tests that fake the GitHub API with httpx.MockTransport."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from sre_agent.config import GitHub
from sre_agent.github import GitHubClient

FIXTURES = Path(__file__).parent / "fixtures" / "github"

Route = Callable[[httpx.Request], httpx.Response]


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def json_ok(body: Any, link_next: str | None = None) -> httpx.Response:
    headers = {"Link": f'<{link_next}>; rel="next"'} if link_next else {}
    return httpx.Response(200, json=body, headers=headers)


def fake_client(routes: dict[str, Route]) -> tuple[GitHubClient, list[str]]:
    """Client whose requests are answered by `routes` keyed on URL path.

    Returns the client and the list of requested "path?query" strings. An
    unrouted path fails the test loudly with a 599 instead of reaching a network.
    """
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        route = routes.get(request.url.path)
        if route is None:
            return httpx.Response(599, text=f"unrouted {request.url.path}")
        return route(request)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return GitHubClient("test-token", GitHub(), http=http), seen
