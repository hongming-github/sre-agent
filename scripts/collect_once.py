"""Read-only manual run of the collector and CI lookup (plan tasks 10 and 11).

    SRE_GITHUB_TOKEN=... uv run python scripts/collect_once.py

Prints one line per repo and one per matched PR. Makes GET requests only. It
never prints the token or request/response bodies; a failed call prints just
the status and path from GitHubError.
"""

import logging
import os
import sys
from pathlib import Path

from sre_agent.ci import ci_status
from sre_agent.collector import collect_repo
from sre_agent.config import load_config
from sre_agent.github import GitHubClient, GitHubError

REPO_ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    cfg = load_config(REPO_ROOT / "config.yaml")
    token = os.environ.get(cfg.github.token_env)
    if not token:
        print(f"set {cfg.github.token_env} in the environment", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # httpx logs every request URL at INFO; keep the output to our own lines.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    client = GitHubClient(token, cfg.github)
    exit_code = 0
    for repo in cfg.repos:
        slug = f"{repo.owner}/{repo.name}"
        try:
            result = collect_repo(client, repo)
            print(
                f"{slug}: open dependabot PRs={result.open_dependabot_prs} "
                f"matched={len(result.matched)} skipped={len(result.skipped)}"
            )
            for pr in result.matched:
                ci = ci_status(client, slug, pr.head_sha, cfg.ci)
                print(
                    f"  #{pr.pr_number} {pr.package} {pr.from_version}->{pr.to_version} "
                    f"severity={pr.severity} ci={ci.state}"
                )
        except GitHubError as exc:
            print(f"{slug}: ERROR {exc}", file=sys.stderr)
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
