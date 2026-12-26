# sre-agent

Phase 1 of a small SRE agent for my own sites: a security agent. Twice a week it
finds the Dependabot security PRs on a fixed list of repos, explains on Telegram
whether each advisory actually affects the site's code, and merges or closes the
PR only after I tap Approve or Reject. Vercel deploys the merge, and the next run
reports the deployment.

The model explains; it never merges. Merging is plain code behind the Telegram
button, with its own checks (CI and smoke green, PR still at the SHA I saw, no
conflict).

## How it works

```mermaid
flowchart LR
    dependabot["Dependabot"] -- "security PR" --> site["site repo<br/>build + smoke CI"]
    site -- "preview" --> vercel["Vercel"]
    daily["daily.yml<br/>Wed 10:07, Sun 20:07 SGT"] -- "PRs, alerts, CI, deploys" --> site
    daily -- "read-only tools" --> llm["Claude Haiku 5.5"]
    daily --> db[("Supabase")]
    daily -- "message + buttons" --> tg["Telegram"]
    tg -- "tap" --> hook["webhook on Vercel<br/>api/telegram.py"]
    hook -- "merge / close" --> site
```

- `daily.yml` (GitHub Actions, this repo) collects open Dependabot PRs and their
  advisories, asks the model whether the vulnerable code is reachable, and sends
  one message per PR head SHA. The model can only list, read and search files in
  the site repo; secret files are refused.
- `api/telegram.py` (Vercel function) handles the button tap. It checks the
  webhook secret, the chat id and the PR state before merging.
- Supabase keeps sent messages, decisions and run history.

More detail: [docs/architecture.md](docs/architecture.md) (diagrams),
[docs/eval.md](docs/eval.md) (how the explainer is evaluated),
[docs/writeup-notes.md](docs/writeup-notes.md) (numbers and lessons, in Chinese),
[docs/prd.md](docs/prd.md), [docs/plan.md](docs/plan.md),
[docs/adr/](docs/adr/).

## Repos it watches

Listed under `repos` in [config.yaml](config.yaml). Telegram buttons refer to a
repo by its index, so only append; never reorder or reuse a slot.

Each site repo needs:

1. Dependabot alerts and Dependabot security updates on (Settings → Code security).
2. `.github/workflows/build.yml` (runs on pull requests) and
   `.github/workflows/smoke.yml` (runs on `deployment_status`, job named `smoke`).
   Copy both, plus the `smoke/` folder, from an existing site and edit the page list.
3. Secret `VERCEL_AUTOMATION_BYPASS_SECRET`, from Vercel → Project → Settings →
   Deployment Protection, as an Actions secret. Smoke runs are started by
   `vercel[bot]`, not Dependabot, so they get Actions secrets even on Dependabot PRs.
4. In Vercel, Settings → Git → `deployment_status` Events on. A new project has
   it off, and then smoke never runs.
5. The fine-grained token behind `SRE_GITHUB_TOKEN` must include the repo
   (Contents and Pull requests read/write; Dependabot alerts, Actions, Commit
   statuses and Deployments read).

## Setup

Secrets go into GitHub and Vercel settings only, never into this repo.

GitHub Actions secrets: `SRE_GITHUB_TOKEN`, `TELEGRAM_BOT_TOKEN`,
`TELEGRAM_CHAT_ID` (your own Telegram user id, not the bot's),
`SRE_DATABASE_URL`, and `OPENAI_API_KEY` if the OpenAI provider or the eval
judge is used.

GitHub Actions variables, for Claude through Workload Identity Federation (no
Anthropic API key): `ANTHROPIC_FEDERATION_RULE_ID`, `ANTHROPIC_ORGANIZATION_ID`,
`ANTHROPIC_SERVICE_ACCOUNT_ID`, `ANTHROPIC_WORKSPACE_ID`.

Vercel environment variables (Production): `SRE_GITHUB_TOKEN`,
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `SRE_DATABASE_URL`,
`TELEGRAM_WEBHOOK_SECRET`.

Then, in macOS Terminal.app (the scripts use the clipboard). Every run of
`setup_database.py` rotates the password, so always pass `--copy-url` and
redeploy Vercel:

```sh
uv run python scripts/setup_database.py --copy-url  # migrations, sre_agent password, GitHub secret, URL for Vercel
uv run python scripts/setup_webhook.py              # webhook secret for Vercel, then setWebhook
```

Check credentials with the `verify-credentials` and `verify-database`
workflows, then run `daily` by hand once (Actions → daily → Run workflow).

Schedules live in `schedule.crons` in config.yaml and must match the cron lines
in `daily.yml` (a test checks this). Every run sends at least one message: when
there is nothing to report it sends a heartbeat (`schedule.heartbeat_weekdays`).
GitHub can start scheduled runs hours late (5 and 6.5 hours seen so far); no
message by the next day means the run did not happen.

`keepalive.yml` reads from the database once a day, because Supabase pauses free
projects after 7 days of low activity.

## Evaluation

`eval.yml` (manual) runs the explainer over a golden set of 16 cases kept in a
private repo, checks the answers in code and with an LLM judge (gpt-6.2-sol),
and commits the results there. The public log prints totals only. Latest
result: verdict right in 63 of 64 answers over four runs, about US$0.06 a run.
See [docs/eval.md](docs/eval.md) and ADR 0007.

## Development

```sh
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
uv run mypy src tests
```

Logs from this repo are public. Code here never logs secrets or the content of
the private site repos: only counts, categories, class names and status codes.
