"""Fresh GitHub Actions OIDC JWTs for Anthropic workload identity federation.

Never log or keep a token, a response body or an exception message here: the
repository is public and so are its Actions logs.
"""

import os
from collections.abc import Callable, Mapping
from urllib.parse import quote

import httpx

_TIMEOUT_SECONDS = 15.0


class OidcError(RuntimeError):
    """Could not get a GitHub OIDC token. The message holds no token or URL."""


def fetch_github_oidc_token(
    audience: str,
    *,
    env: Mapping[str, str] | None = None,
    http: httpx.Client | None = None,
) -> str:
    env = os.environ if env is None else env
    url = env.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    request_token = env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not request_token:
        raise OidcError("GitHub OIDC request environment is not set (needs id-token: write)")
    # The URL already carries a query string; append rather than replace it.
    url = f"{url}{'&' if '?' in url else '?'}audience={quote(audience, safe='')}"
    client = http or httpx.Client(timeout=_TIMEOUT_SECONDS)
    try:
        response = client.get(url, headers={"Authorization": f"Bearer {request_token}"})
    except httpx.HTTPError as exc:
        raise OidcError(f"GitHub OIDC request failed: {type(exc).__name__}") from None
    finally:
        if http is None:
            client.close()
    if response.status_code != 200:
        raise OidcError(f"GitHub OIDC request returned HTTP {response.status_code}")
    try:
        value = response.json()["value"]
    except (ValueError, KeyError, TypeError):
        raise OidcError("GitHub OIDC response has no token") from None
    if not isinstance(value, str) or not value:
        raise OidcError("GitHub OIDC response has no token")
    return value


def github_oidc_token_provider(
    audience: str,
    env: Mapping[str, str] | None = None,
    http: httpx.Client | None = None,
) -> Callable[[], str]:
    """A callable returning a new JWT on every call (the SDK's identity_token_provider)."""

    def provider() -> str:
        return fetch_github_oidc_token(audience, env=env, http=http)

    return provider
