"""Run the golden-set eval (plan task 21, ADR 0007).

    uv run python scripts/run_eval.py --cases evals-data/cases/golden.yaml \
        --out evals-data --models claude-haiku-5-5,gpt-6-luna

The golden set and all model output are private (a private repo checked out at
run time); this repo's Actions logs are public. So stdout carries aggregate
lines only (counts, percentages, mean tool calls, cost). Case-level results go
to `--out/results/<UTC timestamp>/` and, as summary.md, to Telegram.

Exit code: 0 when the run completed, even if cases failed (this is a
measurement); 1 on setup errors (bad arguments, missing env, bad golden set).
"""

import argparse
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sre_agent import evaluation as ev
from sre_agent.config import Config, RepoRef, load_config
from sre_agent.explainer import ToolDispatcher
from sre_agent.github import GitHubClient, GitHubError
from sre_agent.llm import LLMClient, make_llm_client
from sre_agent.telegram import TelegramClient, TelegramError
from sre_agent.tools import RepoTools

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODELS = "claude-haiku-5-5,gpt-6-luna"


class DocumentSender(Protocol):
    def send_document(
        self, chat_id: int | str, filename: str, content: bytes, caption: str = ""
    ) -> int: ...


@dataclass(frozen=True)
class Deps:
    fetch: Callable[[str], ev.AdvisoryFacts]
    make_tools: Callable[[RepoRef, str], ToolDispatcher]
    make_llm: Callable[[str], LLMClient]
    judge: LLMClient
    telegram: DocumentSender
    chat_id: str


def build_deps(config: Config, env: Mapping[str, str]) -> Deps:
    def need(name: str) -> str:
        value = env.get(name)
        if not value:
            raise ev.EvalSetupError(f"set {name} in the environment")
        return value

    github = GitHubClient(need(config.github.token_env), config.github)
    token = need(config.telegram.token_env)
    chat_id = need(config.telegram.chat_id_env)

    def make_llm(model: str) -> LLMClient:
        llm = config.llm.model_copy(update={"provider": ev.provider_for(model), "model": model})
        return make_llm_client(config.model_copy(update={"llm": llm}))

    return Deps(
        fetch=lambda ghsa: ev.fetch_advisory(github, ghsa),
        make_tools=lambda repo, sha: RepoTools(github, config, repo, sha),
        make_llm=make_llm,
        judge=make_llm(config.eval.judge_model),
        telegram=TelegramClient(token),
        chat_id=chat_id,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    build: Callable[[Config, Mapping[str, str]], Deps] = build_deps,
    config_path: Path = REPO_ROOT / "config.yaml",
) -> int:
    env = os.environ if env is None else env
    # httpx logs every request URL at INFO (Telegram URLs hold the bot token).
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="Run the golden-set eval.")
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--models", default=DEFAULT_MODELS)
    parser.add_argument("--hints", type=Path, help="YAML of search hints per advisory")
    parser.add_argument("--no-judge", action="store_true", help="programmatic checks only")
    args = parser.parse_args(argv)
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    config = load_config(config_path)
    try:
        if not models or len(set(models)) != len(models):
            raise ev.EvalSetupError("--models needs one or more distinct model names")
        for model in models:
            if model not in config.llm.prices or not ev.SAFE_NAME.fullmatch(model):
                raise ev.EvalSetupError("a model in --models has no price in config.yaml")
        golden = ev.load_golden(args.cases, config)
        hints = ev.load_hints(args.hints, golden) if args.hints else None
        deps = build(config, env)
        run = ev.run_eval(
            golden,
            config,
            models=models,
            fetch=deps.fetch,
            make_tools=deps.make_tools,
            make_llm=deps.make_llm,
            judge=None if args.no_judge else deps.judge,
            hints=hints,
        )
    except ev.EvalSetupError as exc:
        print(f"eval setup error: {exc}", file=sys.stderr)
        return 1
    except GitHubError as exc:  # the path would name an advisory; status is enough
        print(f"eval setup error: GitHub request failed (status {exc.status})", file=sys.stderr)
        return 1
    except Exception as exc:  # SDK messages can quote request content: class name only
        print(f"eval setup error: {type(exc).__name__}", file=sys.stderr)
        return 1

    timestamp = ev.timestamp_now()
    ev.write_results(args.out, run, timestamp)
    lines = ev.aggregate_lines(run)
    print("\n".join(lines))
    summary_path = env.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write("## Eval run\n\n```\n" + "\n".join(lines) + "\n```\n")
    try:
        deps.telegram.send_document(
            deps.chat_id,
            f"eval-{timestamp}.md",
            ev.render_summary_md(run, timestamp).encode("utf-8"),
            f"Eval run {timestamp}",
        )
        print("telegram: summary sent")
    except TelegramError as exc:
        print(f"telegram: send failed (status {exc.status})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
