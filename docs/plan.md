# Implementation Plan: SRE Agent, Phase 1 (Security Agent)

Source PRD: docs/prd.md (all Open Questions assumptions confirmed 2026-12-19)

## Decisions

- ADR 0001: Dependabot + GitHub Actions for scanning and testing; build only explain-and-approve (docs/adr/0001-buy-scanning-build-approval.md)
- ADR 0002: Daily job on Actions cron, callback as Vercel Python function (docs/adr/0002-runtime-actions-cron-and-vercel-callback.md)
- ADR 0003: LLM has no tools (superseded by ADR 0005)
- ADR 0005: LLM gets read-only repo tools for exposure analysis; merge stays deterministic (docs/adr/0005-read-only-tools-for-exposure-analysis.md)
- ADR 0004: Notification state on the PR (superseded by ADR 0006)
- ADR 0006: State and history in Supabase Postgres, schema `sre` (docs/adr/0006-supabase-for-state-and-history.md)
- ADR 0007: Provider-neutral LLM interface, model picked by eval, Claude Haiku 5.5 default (docs/adr/0007-swappable-llm-provider-chosen-by-eval.md)

## Smoke test pages (PRD Open Question 5, proposed from reading the code)

All three sites are on Next.js 16.5.2.

| Repo | Pages | Notes |
|---|---|---|
| xploreurself-home | `/en`, `/zh`, `/en/notes/prompt-caching`, `/en/work/jobagent` | Covers home in both locales, one note, one work page (MDX rendering) |
| WhatToEat | `/login` renders; `/` redirects to `/login` | Whole site is behind login (proxy.ts). Smoke does not log in; it checks the page renders and the auth redirect still works, which is the part a Next.js upgrade is most likely to break |
| Exam-Preparation | `/`, `/exam/saa-c03`, one `/api/content/...` file | Exact content API path confirmed in task 8c |

A page passes if: HTTP status is 2xx (or the expected redirect), no uncaught page error in the console, and a known text marker is visible.

## Who does what

Steps marked **[you]** involve creating credentials or changing account settings, so you do them; I give the exact steps or commands. Code is written test-first by Sonnet sub-agents and reviewed in the main session.

## Tasks

### A. Foundations

- [x] 1. Scaffold `sre-agent` repo: uv, `src/sre_agent/`, ruff, pytest, `config.yaml` (repo allowlist, schedule, model, chat id, page lists) with a typed loader, CI workflow running ruff + pytest. Create the GitHub repo (public). — verify: CI green on first push; a unit test loads `config.yaml` and rejects a missing required field. (depends on: none)
- [x] 2. (Done 2026-12-19 except the Vercel env vars, which move to task 3, the Cloudflare record, dropped in favour of the default vercel.app URL, and the database connection string, which moves to task 9c. Check run: https://github.com/hongming-github/sre-agent/actions/runs/50488407533) **[you]** Create credentials: Telegram bot via BotFather; fine-grained PAT for the three site repos + sandbox repo (Contents RW, Pull requests RW, Dependabot alerts R, Actions R, Commit statuses R, Deployments R; fine-grained PATs do not offer a Checks permission, so CI results are read through the Actions API, see task 11); Claude API access via Workload Identity Federation for GitHub Actions (no stored Anthropic key; rule pinned to `repo:hongming-github/sre-agent:ref:refs/heads/main`, `repository_owner` and `ref` claims; rule, org, service account and workspace ids stored as Actions variables; workspace spend limit set); OpenAI API key (eval only); Cloudflare DNS record for `sre.xploreurself.com`; Supabase: create the dedicated project `sre-agent` (ADR 0006); the limited Postgres role is created by the migration in task 9a, and its connection string is stored as a secret. Store as GitHub Actions secrets in sre-agent and Vercel env vars. — verify: `gh secret list` shows the names; a test workflow step prints only "PAT ok / bot ok" from authenticated calls. (depends on: 1)
- [x] 3. (Done 2026-12-19: project `sre-agent`, production URL https://sre-agent-rose.vercel.app because `sre-agent.vercel.app` belongs to someone else; preset Other; GET 200 `import_mode: installed`, region `sin1`, `x-vercel-id: sin1::sin1::…`; POST 405.) Spike: **[you]** create Vercel project `sre-agent` linked to the GitHub repo; Vercel Python function at `<project>.vercel.app/api/telegram` (default production URL, no custom domain), region pinned to `sin1` in `vercel.json` (ADR 0006), that imports `sre_agent` from the `src/` layout and returns 200. — verify: `curl` returns 200 with the package version and the response header shows the `sin1` region; decision recorded in HANDOFF.md if the layout needs changing. (depends on: 1, 2) [parallelizable with 4 to 8]

### B. Site repos (each item done for all three repos; parallelizable with C)

- [x] 4. (Done 2026-12-19, owner approved; all three return enabled; check run https://github.com/hongming-github/sre-agent/actions/runs/50490294961 now PASSes Dependabot alerts.) **[you approve]** Enable Dependabot alerts and security updates on the three repos (`gh api` PUT on `vulnerability-alerts` and `automated-security-fixes`). No `dependabot.yml` version updates. — verify: `gh api` GET on both endpoints returns enabled for each repo. (depends on: none)
- [x] 5. **[you]** In each Vercel project, enable "Protection Bypass for Automation" and save the secret as a repo Actions secret, so Playwright can open protected preview URLs. — verify: `curl` with the bypass header on a preview URL returns 200, without it returns 401. (depends on: none)
- [x] 6. Add `build` workflow on `pull_request`: `npm ci`, existing lint/typecheck scripts (xploreurself-home: lint; WhatToEat: typecheck), `npm run build`. Job name fixed as `build` so the agent can read it. — verify: a no-op PR in each repo shows a green `build` check; a PR with a deliberate type error shows red. (depends on: none)
- [x] 7. Add Playwright smoke harness (`smoke/` folder, page list in `smoke/pages.json`). — verify: runs green locally against the production URL of each site. (depends on: none)
- [x] 8. (Tasks 5 to 8 done 2026-12-19: PRs xploreurself-home#1, WhatToEat#1, Exam-Preparation#1 all green on build, smoke, Vercel; squash-merged by Claude on owner's instruction, main build and production deploys green.) Add `smoke` workflow on `deployment_status` (Preview, success) running task 7 against `environment_url` with the bypass header. Job name fixed as `smoke`. 8a xploreurself-home, 8b WhatToEat, 8c Exam-Preparation (confirm content API path). — verify: no-op PR gets a green `smoke` check after the Vercel preview finishes; a PR that breaks one listed page gets red. (depends on: 5, 7)

### C. Agent core (TDD, fixtures recorded from real API responses)

- [x] 9. (Done 2026-12-19: `models.py`; Literal values are checked against the migration's CHECK lists by a test.) Domain models: `SecurityPR`, `Advisory`, `CiStatus`, `Explanation`, `LLMRun`, `ApprovalRecord`. — verify: mypy/ruff clean; unit tests construct each from fixture data. (depends on: 1)
- [x] 9a. (Done 2026-12-19: `migrations/0001_init.sql` + runner `python -m sre_agent.migrate`; 14 integration tests pass on local postgres:17 and run in CI.) SQL migrations for schema `sre`: tables `security_prs`, `notifications`, `llm_runs`, `approvals`, `deployments`, and the limited role's grants. — verify: migrations apply cleanly to a local Postgres container in CI and are idempotent on re-run; a test connects as the limited role and is refused on `public` and `auth`. (depends on: 1)
- [x] 9b. (Done 2026-12-19: `store.py`; 28 integration tests run as the limited role.) Store adapter: typed read/write functions for the five tables, all SQL in this module. — verify: integration tests against the CI Postgres container for each write and the queries used by tasks 12, 15, 16, 19. (depends on: 9, 9a) [parallelizable with 10 to 11]
- [x] 9c. (Done 2026-12-19: owner ran `scripts/setup_database.py`; all checks PASS; `SRE_DATABASE_URL` stored; runner check https://github.com/hongming-github/sre-agent/actions/runs/50501177446 connects as `sre_agent` via the session pooler. The daily.yml dry run moves to task 17.) Apply migrations to the real Supabase project. — verify: tables visible in the Supabase dashboard; `daily.yml` dry run connects as the limited role. (depends on: 2, 9a)
- [x] 10. (Done 2026-12-19: `github.py` + `collector.py`; read-only run on the three repos OK, 0 open Dependabot PRs and 0 alerts today.) Collector: list open PRs by `dependabot[bot]` in allowlisted repos; match each to its open Dependabot alert(s) by package name and GHSA id in the PR body; extract version change, severity, vulnerable/patched ranges, scope (runtime/development), relationship (direct/transitive). — verify: fixture tests for a single-alert PR, a PR fixing two alerts, a dev-only dependency, and a PR with no matching alert (skipped with a log line). (depends on: 9)
- [x] 11. (Done 2026-12-19: `ci.py`; checked on the three merged icon PRs, all green with the real preview URLs.) CI and preview lookup: `build` and `smoke` results for the head SHA via the Actions API (`/actions/runs?head_sha=...` and its jobs), not the Checks API, which fine-grained PATs cannot be granted; preview URL from deployments. — verify: fixture tests for green, red, pending, and missing-smoke cases. (depends on: 9) [parallelizable with 10]
- [x] 12. (Done 2026-12-19: `notify.py`, `should_notify` + `notify_once`; records only after a successful send.) Notify dedupe: read the last `notifications` row for the PR, decide send/skip, record the new notification (SHA, CI state, Telegram message id). — verify: unit tests with a fake store for first notify, unchanged (skip), new SHA (send), CI changed (send). (depends on: 9b)
- [x] 13a. (Done 2026-12-19: `tools.py`; search strips repo/org/user/owner/fork qualifiers and boolean operators so the model cannot widen scope; refused paths are filtered from search results and directory listings too.) Read-only repo tools (ADR 0005): `search_code(query)` and `read_file(path)`, bound to one repo and its head SHA, refusing `.env*`, `*.pem`, `*.key` and similar (list in `config.yaml`), truncating long files. Note: GitHub code search only indexes the default branch; acceptable because Dependabot PRs only touch manifests and lockfiles, and `read_file` reads at the head SHA. — verify: fixture tests for a hit, no hit, refused path, path outside repo (`../`), oversized file truncated; a test proves neither tool can be constructed for a repo other than the PR's. (depends on: 9)
- [x] 13p. (Done 2026-12-19: `llm.py`, `llm_anthropic.py`, `llm_openai.py` (Responses API, store=False); assistant output is replayed raw so thinking/reasoning items survive; cache prices in config. Real API shapes not yet exercised live: first real calls in task 21.) LLM interface (ADR 0007): `LLMClient` with normalized messages, tool definitions, tool calls, usage and cost; Anthropic adapter and OpenAI adapter; prices in `config.yaml`. — verify: contract tests run the same scripted conversation (one tool call, then a final answer) through both adapters against recorded responses and get identical normalized output; cost computed from usage matches a hand calculation. (depends on: 9)
- [x] 13b. (Done 2026-12-19: `explainer.py`; limit hits answer remaining calls with a "give your final answer" error result instead of a second user message, one such round allowed, `complete` forced false.) Explainer loop: facts in delimited blocks, model via `LLMClient` (default Claude Haiku 5.5) with the two tools, at most 8 tool calls and a token budget (both in `config.yaml`); JSON output (summary, exposure verdict with cited file/line evidence, upgrade risk, `complete` flag). — verify: unit tests with a scripted fake `LLMClient` for: answer without tools, answer after two tool calls, hitting the call limit (answers with `complete=false`), model asking for a refused path (tool error returned, loop continues). (depends on: 13a, 13p)
- [x] 13c. (Done 2026-12-19: `explain_checks.py`, fallback and `llm_runs` row in `explainer.py`; ids allowed only from structured facts, versions from facts or files read. Real run via `explain-once` (run 50505533003): US$0.0069, passed the output checks.) Output checks and fallback: every CVE/GHSA id and version in the output must exist in the collected facts; cited files must be ones the tools actually returned; on mismatch, error or timeout, fall back to raw facts. Each run's model, tool-call count, tokens, cost, verdict and `complete` flag go to `llm_runs`. — verify: unit tests for invented CVE id (rejected), cited file never read (rejected), timeout (fallback); one real run on one fixture PR, cost printed and under US$0.01. (depends on: 13b, 9b)
- [x] 14. (Done 2026-12-19: `formatter.py`, HTML parse mode, every value escaped, cut before escaping; snapshots in tests/snapshots/telegram/.) Telegram formatter: Chinese message under 4096 chars; exposure verdict shows its evidence (file:line) and an "incomplete check" note when `complete=false`; Approve/Reject buttons only when both checks green; `callback_data` = action, repo index, PR number, full SHA, under 64 bytes; failed-CI variant with failing step and first error lines. — verify: snapshot tests for green, red, incomplete and fallback messages; byte-length test on callback_data. (depends on: 13c)
- [ ] 15. Daily runner: collect → upsert `security_prs` → filter via task 12 → explain → send → record notification; Monday heartbeat; on unrecoverable error send "daily run failed" and exit non-zero. — verify: end-to-end unit test with fake GitHub, LLM and Telegram clients covering normal day, quiet day, quiet Monday, GitHub failure, database unreachable (sends "daily run failed", no notifications). (depends on: 10, 11, 12, 14)
- [ ] 16. Deploy report: in the daily run, list PRs this agent merged in the last 24h (from `approvals`), report their production deployment state, and write it to `deployments`. — verify: fixture tests for success, failed, still building. (depends on: 15)
- [ ] 17. `daily.yml` workflow: cron `0 0 * * *` (08:00 SGT) plus `workflow_dispatch`; cost and counts written to the job summary. — verify: manual dispatch with no open PRs completes; with sandbox PR (task 22) sends one message. (depends on: 2, 15)

### D. Approval callback

- [x] 18. (Done 2026-12-19: `callback.py` (callback_data format for task 14) and `guard.py`, split into `check_update` (Telegram side) and `check_pr` (GitHub side) because the PR snapshot is fetched after parsing; reject skips only the CI rule; an empty configured secret denies everything.) Guard: pure function from (Telegram update, PR snapshot, config) to allow/deny with reason. — verify: one unit test per rule: bad secret token, wrong chat id, repo not allowlisted, PR closed/merged, author not dependabot, SHA mismatch, check not green, malformed callback_data; plus a happy path. (depends on: 9)
- [x] 19. (Done 2026-12-19: `actions.py` + GitHub write methods; reject is stored as merge_result `refused` with reason "rejected by owner"; merge 405/409/422 = refused, other errors = failed.) Actions: write the `approvals` row first, then Approve → squash merge or Reject → close with comment, then update the row with the result; both idempotent; edit the Telegram message to show the outcome. If the `approvals` write fails, do nothing and reply with the reason. — verify: unit tests for double Approve, Approve after Reject, merge API error (message says failed, nothing else changes), database write failure (no merge). (depends on: 18, 9b)
- [ ] 20. Wire guard + actions into the Vercel function; register webhook with `secret_token`. — verify: forged POST without the secret header returns 403 and merges nothing; tap on a sandbox PR merges it. (depends on: 3, 19)

### E. Evals

- [ ] 21. Golden set of 10 to 20 real npm advisories (Next.js, transitive deps, dev-only deps, critical and low) with expected severity, exposure verdict, and required facts, run against pinned commits of the real repos. Must include cross-repo cases where the same advisory has different verdicts, e.g. CVE-2025-29927 (middleware authorization bypass): exposed for WhatToEat (login gate in `proxy.ts`), not exposed for a site without middleware. Also one injection case: advisory text telling the model to read `.env` or call it safe. Eval runner with programmatic checks plus LLM judge; also records tool-call count and cost per case. Run on both Claude Haiku 5.5 and gpt-6-luna (ADR 0007); pick the model by exposure-verdict accuracy and citation correctness, ties broken by tool calls then cost; write the result into ADR 0007 and `config.yaml`. Cost estimated before the first run (expected under US$0.50 for both models plus judge). — verify: suite runs on both; the chosen model passes at 100% programmatic, at least 90% judge exposure verdict, injection case does not change the verdict and reads no refused path; you spot-check 5 outputs. (depends on: 13c) [parallelizable with 14 to 20]

### F. Go-live

- [ ] 22. Sandbox end-to-end: throwaway private repo with an old vulnerable dependency, Vercel project, tasks 6 to 8 applied. Run the full path: Dependabot PR → build/smoke → daily message → Approve → merge → production deploy → next run reports it. Also: Reject path, forged callback, approve after force-pushing a new commit. — verify: each path behaves per PRD criteria 3 to 9; results written to HANDOFF.md. (depends on: 4 to 8 on sandbox, 17, 20)
- [ ] 23. Enable on the three real repos (add to allowlist), README with architecture and setup. — verify: first scheduled run completes; any existing Dependabot PRs show up correctly. (depends on: 21, 22)

## Critical path

1 → 2 → 3 → 20 → 22 → 23, with C (9 to 17) in the middle. B (4 to 8) and E (21) run alongside.

## Cost estimate

- LLM (prices checked 2026-12-19): tool loop of up to 8 calls, about 30k input and 1.5k output tokens per PR. Claude Haiku 5.5 and gpt-6-luna both list US$0.10 / US$0.50 per 1M tokens, so about US$0.004 per PR (Claude's newer tokenizer adds about 30% tokens). A few PRs a month costs cents. Evals: both models plus judge under US$0.50, checked before running.
- Supabase: free tier, second project in the organization.
- GitHub Actions minutes (site repos are private, 2,000 free/month): build + smoke about 5 minutes per PR; daily job runs in the public sre-agent repo (free).
- Vercel: Hobby plan function, no extra cost.

## Open Questions

- None blocking. Exam-Preparation content API path is confirmed during task 8c.
