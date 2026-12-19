"""Manual real run of the explainer on one fixture PR (plan task 13c).

    SRE_GITHUB_TOKEN=... uv run python scripts/explain_once.py \
        tests/fixtures/explain/next_middleware.json 1 <40-char head sha>

Arguments: fixture JSON (a SecurityPR), repo index in config.yaml, and the real
head SHA that read_file should read. The fixture's repo and head_sha are
overridden by those two arguments. Makes real GitHub GETs and one to a few LLM
calls; does not touch the database. Prints verdict, tool calls, tokens and cost
only: never tokens, headers or response bodies (Actions logs of a public repo
are public).
"""

import os
import sys
from decimal import Decimal
from pathlib import Path

from sre_agent.config import load_config
from sre_agent.explainer import explain
from sre_agent.github import GitHubClient
from sre_agent.llm import make_llm_client
from sre_agent.models import LLMRun, SecurityPR
from sre_agent.tools import RepoTools

REPO_ROOT = Path(__file__).resolve().parent.parent
COST_LIMIT_USD = Decimal("0.01")


class PrintRecorder:
    def record_llm_run(self, run: LLMRun) -> int:
        print(
            f"run: model={run.model} tool_calls={run.tool_calls} "
            f"tokens in={run.input_tokens} out={run.output_tokens} "
            f"cache_read={run.cache_read_tokens} cache_write={run.cache_write_tokens} "
            f"cost_usd={run.cost_usd:.6f} duration_ms={run.duration_ms}"
        )
        return 0


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print("usage: explain_once.py FIXTURE_JSON REPO_INDEX HEAD_SHA", file=sys.stderr)
        return 2
    fixture, index_text, head_sha = Path(argv[1]), argv[2], argv[3]
    cfg = load_config(REPO_ROOT / "config.yaml")
    token = os.environ.get(cfg.github.token_env)
    if not token:
        print(f"set {cfg.github.token_env} in the environment", file=sys.stderr)
        return 2
    try:
        repo = cfg.repos[int(index_text)]
    except (ValueError, IndexError):
        print(f"repo index must be 0 to {len(cfg.repos) - 1}", file=sys.stderr)
        return 2
    pr = SecurityPR.model_validate_json(fixture.read_text(encoding="utf-8")).model_copy(
        update={"repo": f"{repo.owner}/{repo.name}", "head_sha": head_sha}
    )
    tools = RepoTools(GitHubClient(token, cfg.github), cfg, repo, head_sha)
    result = explain(pr, 0, make_llm_client(cfg), tools, cfg, PrintRecorder())
    # The site repos are private but this repo's Actions logs are public: by
    # default print only categories and counts, never summary text, paths or notes.
    details = os.environ.get("SRE_SHOW_DETAILS") == "1"
    if result.explanation is None:
        reason = result.fallback_reason or ""
        print(f"FALLBACK: {reason if details else reason.split(' ', 1)[0]}")
    else:
        e = result.explanation
        print(f"verdict={e.verdict} complete={e.complete} upgrade_risk={e.upgrade_risk}")
        print(f"evidence citations: {len(e.evidence)}")
        if details:
            print(f"summary: {e.summary}")
            for ev in e.evidence:
                print(f"evidence: {ev.path}:{ev.line} {ev.note}")
    over = result.run.cost_usd >= COST_LIMIT_USD
    print(f"cost {'OVER' if over else 'under'} US${COST_LIMIT_USD} limit")
    return 1 if (result.fallback or over) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
