# sre-agent

Phase 1 of a small SRE agent: a security agent that watches Dependabot pull
requests on a fixed allowlist of repos, explains each one on Telegram (what
changed, whether the advisory actually affects the code, CI and smoke results),
and merges or closes the PR only after the owner taps Approve or Reject.

## Docs

- [docs/prd.md](docs/prd.md): what and why
- [docs/plan.md](docs/plan.md): ordered implementation tasks
- [docs/adr/](docs/adr/): architecture decisions

## Development

```sh
uv sync
uv run pytest
```

Lint and type checks (also run in CI): `uv run ruff check`,
`uv run ruff format --check`, `uv run mypy src`.
