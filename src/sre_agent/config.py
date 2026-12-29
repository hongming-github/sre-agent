"""Typed loader for config.yaml.

Only non-secret settings live in the file. Secrets (tokens, API keys, the
Telegram chat id, the database URL) are read from environment variables whose
*names* are configured here, so a leaked config never leaks credentials.
"""

from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator


class _Model(BaseModel):
    # Frozen: config is read once and shared; forbid: a typo in config.yaml
    # must fail loudly instead of silently falling back to a default.
    model_config = ConfigDict(extra="forbid", frozen=True)


class RepoRef(_Model):
    owner: str
    name: str


class Schedule(_Model):
    # Wednesday 10:07 and Sunday 20:07 Asia/Singapore (UTC+8, same calendar day).
    crons: tuple[str, ...] = ("7 2 * * 3", "7 12 * * 0")
    # Days whose run sends "all fine" when it has nothing else to say.
    heartbeat_weekdays: tuple[Literal["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"], ...] = (
        "MON",
    )
    # Daily reads that keep the free Supabase project from being paused.
    keepalive_cron: str = "23 6 * * *"


class Telegram(_Model):
    chat_id_env: str = "TELEGRAM_CHAT_ID"
    token_env: str = "TELEGRAM_BOT_TOKEN"
    webhook_secret_env: str = "TELEGRAM_WEBHOOK_SECRET"


class ModelPrice(_Model):
    input_per_mtok_usd: Annotated[float, Field(ge=0)]
    output_per_mtok_usd: Annotated[float, Field(ge=0)]
    # None means "bill at the input price", which overestimates and never underestimates.
    cache_read_per_mtok_usd: Annotated[float, Field(ge=0)] | None = None
    cache_write_per_mtok_usd: Annotated[float, Field(ge=0)] | None = None


class LLM(_Model):
    provider: Literal["anthropic", "openai"] = "anthropic"
    model: str = "claude-haiku-5-5"
    max_tool_calls: Annotated[int, Field(ge=1, le=20)] = 12
    max_input_tokens_per_pr: PositiveInt = 60000
    max_output_tokens: PositiveInt = 4000  # per call
    timeout_seconds: Annotated[float, Field(gt=0)] = 60.0
    max_retries: Annotated[int, Field(ge=0, le=5)] = 2
    oidc_audience: str = "https://api.anthropic.com"
    prices: dict[str, ModelPrice]

    @model_validator(mode="after")
    def _selected_model_has_price(self) -> Self:
        # Cost is recorded for every run; a model without a price would
        # silently log zero cost.
        if self.model not in self.prices:
            raise ValueError(f"no price configured for model {self.model!r}")
        return self


class Explainer(_Model):
    refused_path_globs: tuple[str, ...] = Field(
        default_factory=lambda: (
            ".env",
            ".env.*",
            "**/.env",
            "**/.env.*",
            "*.pem",
            "*.key",
            "**/*.pem",
            "**/*.key",
            "**/id_rsa*",
            "**/*secret*",
            "*.env",
            "**/.envrc",
            "**/.npmrc",
            "**/.netrc",
            "**/.pgpass",
            "*.p12",
            "*.pfx",
            "**/credentials",
            "**/credentials.json",
            "**/*service-account*.json",
        )
    )
    max_file_bytes: PositiveInt = 100000
    max_search_results: PositiveInt = 20
    max_advisory_description_chars: PositiveInt = 3000


class Database(_Model):
    url_env: str = "SRE_DATABASE_URL"
    # `schema` would shadow a BaseModel attribute, so expose it as schema_name.
    schema_name: str = Field(default="sre", alias="schema")
    keepalive_queries: PositiveInt = 5


class GitHub(_Model):
    api_url: str = "https://api.github.com"
    token_env: str = "SRE_GITHUB_TOKEN"
    # Pinned so a GitHub-side default change cannot alter response shapes under us.
    api_version: str = "2022-11-28"
    timeout_seconds: Annotated[float, Field(gt=0)] = 20.0
    per_page: Annotated[int, Field(ge=1, le=100)] = 100  # GitHub's maximum is 100
    # Rate-limited GETs (429, or 403 with retry-after / exhausted quota) are waited out:
    # at most this many retries, and never a single sleep longer than the max wait.
    rate_limit_retries: Annotated[int, Field(ge=0, le=10)] = 2
    rate_limit_max_wait_seconds: Annotated[float, Field(ge=0)] = 65


class Ci(_Model):
    # Workflow names as set in the site repos' build.yml / smoke.yml (plan tasks 5 to 8).
    build_workflow: str = "build"
    smoke_workflow: str = "smoke"
    # Vercel names preview deployments "Preview" / "Preview - <project>".
    preview_environment_prefix: str = "Preview"
    max_error_lines: PositiveInt = 5
    max_error_line_chars: PositiveInt = 300


class Deploy(_Model):
    # 48h, not 24h: a late or skipped daily run still covers yesterday's merges.
    lookback_hours: PositiveInt = 120
    # Vercel's name for the production environment in GitHub deployments.
    production_environment: str = "Production"


class Daily(_Model):
    # GitHub retries per call: attempts includes the first try; the delay doubles each time.
    github_retry_attempts: Annotated[int, Field(ge=1, le=10)] = 3
    github_retry_base_seconds: Annotated[float, Field(gt=0)] = 2.0


class Eval(_Model):
    # Spend cap for one eval run (candidates plus judge, all models): no new call
    # starts once the total has reached it (plan task 21).
    max_usd: Annotated[float, Field(gt=0)] = 0.60
    # Different vendor from the Claude explainer, so it does not grade its own family.
    # The provider follows the name (gpt-* OpenAI, claude-* Anthropic); no tools.
    judge_model: str = "gpt-6.2-sol"
    # Reasoning models spend output tokens thinking before the answer.
    judge_max_output_tokens: PositiveInt = 4000


class Config(_Model):
    # tuple, not list: frozen=True only blocks attribute assignment, and the
    # repo order must not change at runtime (callback_data uses the index).
    repos: tuple[RepoRef, ...] = Field(min_length=1)
    schedule: Schedule = Schedule()
    telegram: Telegram = Telegram()
    llm: LLM
    explainer: Explainer = Explainer()
    database: Database = Database()
    github: GitHub = GitHub()
    ci: Ci = Ci()
    deploy: Deploy = Deploy()
    daily: Daily = Daily()
    eval: Eval = Eval()

    @model_validator(mode="after")
    def _judge_model_has_price(self) -> Self:
        if self.eval.judge_model not in self.llm.prices:
            raise ValueError(f"no price configured for judge model {self.eval.judge_model!r}")
        return self

    @model_validator(mode="after")
    def _repos_unique(self) -> Self:
        # Repos are addressed by list index in callback_data; a duplicate
        # would make two indexes mean the same repo.
        keys = [(r.owner, r.name) for r in self.repos]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate repo in repos")
        return self


def load_config(path: Path) -> Config:
    # safe_load: config is data, never code.
    return Config.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
