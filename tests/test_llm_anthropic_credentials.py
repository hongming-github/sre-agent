"""make_anthropic_client: explicit per-exchange OIDC credentials only inside Actions."""

from typing import Any

import anthropic
import pytest

from sre_agent import llm_anthropic

ACTIONS = {
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://pipelines.example/token?api-version=2.0",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req-secret",
}
IDS = {
    "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1",
    "ANTHROPIC_ORGANIZATION_ID": "org-uuid",
    "ANTHROPIC_SERVICE_ACCOUNT_ID": "svac_1",
    "ANTHROPIC_WORKSPACE_ID": "wrkspc_1",
}


class FakeCreds:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


class FakeSdk:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(anthropic, "Anthropic", FakeSdk)
    monkeypatch.setattr(llm_anthropic, "WorkloadIdentityCredentials", FakeCreds)


def sdk_of(client: llm_anthropic.AnthropicClient) -> FakeSdk:
    return client._client  # type: ignore[return-value]


@pytest.mark.usefixtures("fakes")
def test_in_actions_uses_explicit_credentials() -> None:
    client = llm_anthropic.make_anthropic_client(
        "m", 12.0, 3, "https://aud", env={**ACTIONS, **IDS}
    )
    kwargs = sdk_of(client).kwargs
    assert (kwargs["timeout"], kwargs["max_retries"]) == (12.0, 3)
    creds = kwargs["credentials"]
    assert isinstance(creds, FakeCreds)
    assert creds.kwargs["federation_rule_id"] == "fdrl_1"
    assert creds.kwargs["organization_id"] == "org-uuid"
    assert creds.kwargs["service_account_id"] == "svac_1"
    assert creds.kwargs["workspace_id"] == "wrkspc_1"
    assert callable(creds.kwargs["identity_token_provider"])


@pytest.mark.usefixtures("fakes")
def test_optional_ids_may_be_absent() -> None:
    env = {**ACTIONS, **IDS}
    del env["ANTHROPIC_SERVICE_ACCOUNT_ID"], env["ANTHROPIC_WORKSPACE_ID"]
    creds = sdk_of(llm_anthropic.make_anthropic_client("m", env=env)).kwargs["credentials"]
    assert creds.kwargs["service_account_id"] is None and creds.kwargs["workspace_id"] is None


@pytest.mark.usefixtures("fakes")
def test_identity_provider_fetches_audience_each_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_provider(audience: str, _env: Any, _http: Any = None) -> Any:
        def provider() -> str:
            calls.append(audience)
            return f"jwt-{len(calls)}"

        return provider

    monkeypatch.setattr(
        llm_anthropic,
        "github_oidc_token_provider",
        fake_provider,
    )
    client = llm_anthropic.make_anthropic_client(
        "m", oidc_audience="https://aud", env={**ACTIONS, **IDS}
    )
    provider = sdk_of(client).kwargs["credentials"].kwargs["identity_token_provider"]
    assert [provider(), provider()] == ["jwt-1", "jwt-2"]
    assert calls == ["https://aud", "https://aud"]


@pytest.mark.parametrize(
    "env",
    [
        IDS,  # not in Actions
        ACTIONS,  # no federation ids
        {**IDS, "ACTIONS_ID_TOKEN_REQUEST_URL": "https://x"},  # request token missing
        {**ACTIONS, "ANTHROPIC_ORGANIZATION_ID": "org"},  # rule id missing
        {},
    ],
)
@pytest.mark.usefixtures("fakes")
def test_otherwise_default_chain_unchanged(env: dict[str, str]) -> None:
    client = llm_anthropic.make_anthropic_client("m", 9.0, 1, env=env)
    assert sdk_of(client).kwargs == {"timeout": 9.0, "max_retries": 1}


def test_real_sdk_accepts_the_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    client = llm_anthropic.make_anthropic_client("m", env={**ACTIONS, **IDS})
    assert isinstance(client._client, anthropic.Anthropic)
    assert isinstance(
        client._client.credentials, anthropic.lib.credentials.WorkloadIdentityCredentials
    )
