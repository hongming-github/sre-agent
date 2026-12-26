"""Daily reads that keep the free Supabase project from being paused (ADR 0006).

Supabase pauses a free project after 7 days of low database activity, and the
agent itself runs only twice a week. Read-only; the repo's Actions logs are
public, so only counts and exception class names are printed.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Protocol

from sre_agent.config import load_config
from sre_agent.store import Store, StoreError


class ReadableStore(Protocol):
    def get_security_pr(self, repo: str, pr_number: int) -> object: ...

    def close(self) -> None: ...


def main(
    *,
    env_vars: Mapping[str, str] | None = None,
    connect: Callable[[str], ReadableStore] = Store.connect,
) -> int:
    env = os.environ if env_vars is None else env_vars
    config = load_config(Path(os.environ.get("SRE_CONFIG", "config.yaml")))
    url = env.get(config.database.url_env)
    if not url:
        print(f"set {config.database.url_env} in the environment", file=sys.stderr)
        return 2
    queries = config.database.keepalive_queries
    try:
        store = connect(url)
        try:
            for number in range(1, queries + 1):
                store.get_security_pr("example/none", number)
        finally:
            store.close()
    except StoreError as exc:
        print(f"keepalive: FAILED {type(exc).__name__}")
        return 1
    print(f"keepalive: ok queries={queries}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
