from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from sre_agent.config import Config, load_config

REPO_ROOT = Path(__file__).resolve().parent.parent

MINIMAL: dict[str, Any] = {
    "repos": [{"owner": "o", "name": "a"}],
    "llm": {
        "prices": {
            "claude-haiku-5-5": {"input_per_mtok_usd": 0.1, "output_per_mtok_usd": 0.5},
            "gpt-6.2-sol": {"input_per_mtok_usd": 2.0, "output_per_mtok_usd": 10.0},
        },
    },
}


def write(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def test_real_config_loads_with_repos_in_order() -> None:
    cfg = load_config(REPO_ROOT / "config.yaml")
    assert [f"{r.owner}/{r.name}" for r in cfg.repos] == [
        "hongming-github/xploreurself-home",
        "hongming-github/WhatToEat",
        "hongming-github/Exam-Preparation",
        "hongming-github/sre-sandbox",
    ]
    assert cfg.llm.model == "claude-haiku-5-5"
    assert cfg.llm.max_tool_calls == 12


def test_minimal_config_gets_defaults(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MINIMAL))
    assert cfg.schedule.heartbeat_weekdays == ("MON",)
    assert cfg.telegram.chat_id_env == "TELEGRAM_CHAT_ID"
    assert cfg.llm.provider == "anthropic"
    assert cfg.llm.max_tool_calls == 12
    assert cfg.database.url_env == "SRE_DATABASE_URL"
    assert cfg.database.schema_name == "sre"


def test_config_is_frozen(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MINIMAL))
    with pytest.raises(ValidationError):
        cfg.schedule = cfg.schedule.model_copy()  # type: ignore[misc]


def test_repo_order_cannot_change_at_runtime(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MINIMAL))
    assert isinstance(cfg.repos, tuple)


def test_missing_required_field_rejected(tmp_path: Path) -> None:
    data = {k: v for k, v in MINIMAL.items() if k != "repos"}
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, data))


def test_unknown_field_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, {**MINIMAL, "surprise": 1}))


def test_unknown_nested_field_rejected(tmp_path: Path) -> None:
    data = {**MINIMAL, "telegram": {"chat_id": "123"}}
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, data))


@pytest.mark.parametrize("value", [0, 21])
def test_max_tool_calls_out_of_range_rejected(tmp_path: Path, value: int) -> None:
    data = {**MINIMAL, "llm": {**MINIMAL["llm"], "max_tool_calls": value}}
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, data))


def test_empty_repos_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, {**MINIMAL, "repos": []}))


def test_duplicate_repo_rejected(tmp_path: Path) -> None:
    repo = {"owner": "o", "name": "a"}
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, {**MINIMAL, "repos": [repo, repo]}))


def test_selected_model_without_price_rejected(tmp_path: Path) -> None:
    data = {**MINIMAL, "llm": {**MINIMAL["llm"], "model": "gpt-6-luna"}}
    with pytest.raises(ValidationError, match="gpt-6-luna"):
        load_config(write(tmp_path, data))


def test_negative_price_rejected(tmp_path: Path) -> None:
    prices = {"claude-haiku-5-5": {"input_per_mtok_usd": -1, "output_per_mtok_usd": 0.5}}
    data = {**MINIMAL, "llm": {"prices": prices}}
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, data))


def test_invalid_heartbeat_weekday_rejected(tmp_path: Path) -> None:
    data = {**MINIMAL, "schedule": {"heartbeat_weekdays": ["FUNDAY"]}}
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, data))


def test_load_config_returns_config_type(tmp_path: Path) -> None:
    assert isinstance(load_config(write(tmp_path, MINIMAL)), Config)


def test_github_and_ci_defaults(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MINIMAL))
    assert cfg.github.per_page == 100
    assert cfg.github.token_env == "SRE_GITHUB_TOKEN"
    assert (cfg.ci.build_workflow, cfg.ci.smoke_workflow) == ("build", "smoke")
    assert cfg.ci.preview_environment_prefix == "Preview"


def test_real_config_has_github_and_ci_sections() -> None:
    cfg = load_config(REPO_ROOT / "config.yaml")
    assert cfg.github.api_version == "2022-11-28"
    assert cfg.ci.max_error_lines == 5


@pytest.mark.parametrize("per_page", [0, 101])
def test_github_per_page_out_of_range_rejected(tmp_path: Path, per_page: int) -> None:
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, {**MINIMAL, "github": {"per_page": per_page}}))


def test_cache_prices_default_to_none_and_search_cap_defaults(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MINIMAL))
    price = cfg.llm.prices["claude-haiku-5-5"]
    assert price.cache_read_per_mtok_usd is None
    assert price.cache_write_per_mtok_usd is None
    assert cfg.explainer.max_search_results == 20


def test_real_config_has_cache_prices_and_search_cap() -> None:
    cfg = load_config(REPO_ROOT / "config.yaml")
    haiku = cfg.llm.prices["claude-haiku-5-5"]
    assert haiku.cache_read_per_mtok_usd == 0.01
    assert haiku.cache_write_per_mtok_usd == 0.125
    assert cfg.llm.prices["gpt-6-luna"].cache_read_per_mtok_usd == 0.01
    assert cfg.explainer.max_search_results == 20


def test_daily_telegram_and_deploy_defaults(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MINIMAL))
    assert cfg.telegram.token_env == "TELEGRAM_BOT_TOKEN"
    assert cfg.deploy.lookback_hours == 120
    assert cfg.deploy.production_environment == "Production"
    assert cfg.daily.github_retry_attempts == 3
    assert cfg.daily.github_retry_base_seconds > 0


def test_real_config_sets_daily_sections() -> None:
    cfg = load_config(REPO_ROOT / "config.yaml")
    assert cfg.telegram.token_env == "TELEGRAM_BOT_TOKEN"
    assert cfg.deploy.production_environment == "Production"


def test_webhook_secret_env_default_and_shipped_config() -> None:
    assert load_config(REPO_ROOT / "config.yaml").telegram.webhook_secret_env == (
        "TELEGRAM_WEBHOOK_SECRET"
    )


def test_eval_settings_default_and_real_config(tmp_path: Path) -> None:
    assert load_config(REPO_ROOT / "config.yaml").eval.max_usd == 0.60
    assert load_config(REPO_ROOT / "config.yaml").eval.judge_model == "gpt-6.2-sol"
    assert load_config(write(tmp_path, MINIMAL)).eval.judge_model == "gpt-6.2-sol"


def test_judge_model_price_in_real_config() -> None:
    price = load_config(REPO_ROOT / "config.yaml").llm.prices["gpt-6.2-sol"]
    assert price.input_per_mtok_usd == 2.00
    assert price.output_per_mtok_usd == 10.00
    assert price.cache_read_per_mtok_usd == 0.10
    assert price.cache_write_per_mtok_usd == 2.50


def test_judge_output_budget_leaves_room_for_reasoning(tmp_path: Path) -> None:
    assert load_config(REPO_ROOT / "config.yaml").eval.judge_max_output_tokens == 4000
    assert load_config(write(tmp_path, MINIMAL)).eval.judge_max_output_tokens == 4000


def test_advisory_description_limit_default_and_real_config(tmp_path: Path) -> None:
    real = load_config(REPO_ROOT / "config.yaml")
    assert real.explainer.max_advisory_description_chars == 3000
    assert load_config(write(tmp_path, MINIMAL)).explainer.max_advisory_description_chars == 3000
    with pytest.raises(ValidationError):
        load_config(
            write(tmp_path, {**MINIMAL, "explainer": {"max_advisory_description_chars": 0}})
        )


def test_github_rate_limit_settings(tmp_path: Path) -> None:
    for cfg in (load_config(REPO_ROOT / "config.yaml"), load_config(write(tmp_path, MINIMAL))):
        assert cfg.github.rate_limit_retries == 2
        assert cfg.github.rate_limit_max_wait_seconds == 65


@pytest.mark.parametrize("bad", [{"rate_limit_retries": -1}, {"rate_limit_max_wait_seconds": -1}])
def test_github_rate_limit_settings_reject_negatives(tmp_path: Path, bad: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, {**MINIMAL, "github": bad}))


def test_eval_judge_model_needs_a_price(tmp_path: Path) -> None:
    data = {**MINIMAL, "eval": {"judge_model": "no-such-model"}}
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, data))


def test_eval_cap_must_be_positive(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_config(write(tmp_path, {**MINIMAL, "eval": {"max_usd": 0}}))
