"""Fresh GitHub OIDC JWT per call: Actions tokens are short-lived and single-use here."""

import httpx
import pytest

from sre_agent.oidc import OidcError, fetch_github_oidc_token, github_oidc_token_provider

URL = "https://pipelines.example/token?api-version=2.0"
ENV = {"ACTIONS_ID_TOKEN_REQUEST_URL": URL, "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req-secret"}
AUD = "https://api.anthropic.com"


def http_with(handler: object) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


def test_fetches_jwt_with_audience_and_bearer() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"value": "jwt-1"})

    assert fetch_github_oidc_token(AUD, env=ENV, http=http_with(handler)) == "jwt-1"
    (req,) = seen
    assert req.headers["Authorization"] == "Bearer req-secret"
    assert req.url.params["api-version"] == "2.0"
    assert req.url.params["audience"] == AUD


def test_provider_fetches_a_new_jwt_on_every_call() -> None:
    count = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        return httpx.Response(200, json={"value": f"jwt-{count}"})

    provider = github_oidc_token_provider(AUD, env=ENV, http=http_with(handler))
    assert [provider(), provider()] == ["jwt-1", "jwt-2"]
    assert count == 2


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, text="forbidden req-secret jwt-leak"),
        httpx.Response(200, text="not json req-secret"),
        httpx.Response(200, json={"nope": "jwt-leak"}),
        httpx.Response(200, json={"value": ""}),
        httpx.Response(200, json={"value": 5}),
    ],
)
def test_failures_raise_without_leaking(response: httpx.Response) -> None:
    with pytest.raises(OidcError) as info:
        fetch_github_oidc_token(AUD, env=ENV, http=http_with(lambda _r: response))
    text = str(info.value)
    assert "req-secret" not in text and "jwt-leak" not in text and "pipelines.example" not in text


def test_transport_error_does_not_leak() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom req-secret", request=request)

    with pytest.raises(OidcError) as info:
        fetch_github_oidc_token(AUD, env=ENV, http=http_with(handler))
    assert "req-secret" not in str(info.value) and info.value.__cause__ is None


def test_missing_env_raises() -> None:
    with pytest.raises(OidcError):
        fetch_github_oidc_token(AUD, env={}, http=http_with(lambda _r: httpx.Response(200)))
