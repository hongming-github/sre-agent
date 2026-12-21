# HANDOFF

Last updated: 2026-12-20

## State
- PRD approved: docs/prd.md (all Open Questions assumptions confirmed by owner).
- Plan written: docs/plan.md, ADRs in docs/adr/.
- 2026-12-19: owner chose read-only tools for the LLM. ADR 0005 supersedes 0003; plan task 13 split into 13a/13b/13c, task 21 adds cross-repo and injection cases; PRD criterion 10 and agent section updated.
- 2026-12-19: owner chose Supabase for state and history (ADR 0006 supersedes 0004) and a provider-neutral LLM interface with a Claude vs OpenAI eval (ADR 0007). Plan adds tasks 9a/9b/9c (migrations, store, apply) and 13p (LLM interface); task 21 runs both models. Cost estimate corrected to about US$0.004 per PR (earlier figure used Haiku 4.5 prices).
- Supabase project `sre-agent` created by owner (ap-southeast-1).
- Task 1 local part done 2026-12-19: uv project, `config.yaml` + typed loader (`src/sre_agent/config.py`), 15 tests, CI workflow. ruff, mypy strict, pytest all pass locally. Review fixes: repos and refused globs are tuples (order immutable at runtime), stale ADR reference removed from config.yaml comment.
- Task 1 done 2026-12-19: public repo https://github.com/hongming-github/sre-agent, first CI run green (https://github.com/hongming-github/sre-agent/actions/runs/50483956612).

- Task 2 done 2026-12-19: secrets SRE_GITHUB_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, OPENAI_API_KEY; Claude via Workload Identity Federation (rule pinned to sre-agent main, any event, 10-minute tokens, workspace `sre-agent` with spend limit), 4 ids as Actions variables. `verify-credentials` workflow (manual) all PASS; Dependabot alerts endpoint returns 403 on all three repos, expected until task 4 (if it persists after task 4, the PAT is missing the Dependabot alerts permission).
- Reminder: the fine-grained PAT expires about 2027-03-19 (90 days); rotate before then.
- Note (resolved with task 13p): verify-credentials now uses the locked `anthropic` dependency.

- Task 4 done 2026-12-19: Dependabot alerts and security updates enabled on all three site repos (no dependabot.yml, so no version updates). Right after enabling: 0 open alerts and 0 Dependabot PRs on each; the first scan may still have been running. The credential check now PASSes the Dependabot alerts endpoint, so the PAT permission is correct.

- Tasks 5 to 8 done 2026-12-19. Each site repo has `VERCEL_AUTOMATION_BYPASS_SECRET` and an open PR (`ci/build-and-smoke`, #1 in each) adding `build.yml`, `smoke.yml` and an isolated `smoke/` Playwright project. All checks green: build, smoke (against the Vercel preview, bypass secret working), Vercel.
  - Lesson: the first push failed everywhere because the apps' tsconfig includes `**/*.ts`, so `tsc` and `next build` (also on Vercel) type-checked `smoke/` without its dependencies. Fixed by excluding `smoke` in each tsconfig (and eslint ignores in xploreurself-home). Local checks had passed only because `smoke/node_modules` existed in the worktree.
  - Bypass secret is attached only to same-origin requests (`context.route`), verified locally that third-party origins do not receive it.
  - Not verified yet: task 8's "a PR that breaks a page gets red" on a real preview (only checked locally); whether smoke gets the bypass secret on Dependabot-authored PRs (check in task 22).
  - Merged 2026-12-19 (squash; xploreurself-home ffca76b, WhatToEat 62d119f, Exam-Preparation 7afb0ba). Build on main and Vercel production deploys green; live sites return 200. Owner's local checkouts are 1 commit behind origin/main (not pulled).

- Task 3 done 2026-12-19. Vercel project `sre-agent` (Hobby, preset **Other**; the auto-detected Python preset would treat the app as one entrypoint and ignore `api/`). Production URL is **https://sre-agent-rose.vercel.app** (`sre-agent.vercel.app` is someone else's project); this is the URL for `setWebhook` in task 20.
  - Result: Vercel installs the project from pyproject/uv.lock, so `import sre_agent` works directly (`import_mode: installed`); the `sys.path` fallback in `api/telegram.py` is unused and can be dropped in task 20. Function runs in `sin1` (Resources tab, and `x-vercel-id: sin1::sin1::…` = edge::function). Python 3.12 (Vercel default; pyproject says >=3.12).
  - Vercel serves every uploaded file as a static asset (it served HANDOFF.md and docs). Added `.vercelignore` for docs, tests, scripts, .github, HANDOFF. README.md must stay: pyproject's `readme` field makes the hatchling build fail without it (first try excluded it and the deploy failed). `config.yaml` and `src/` stay public, which is fine because the repo is public and they hold no secrets; never put secrets in files in this repo.
  - No Vercel env vars yet; they are added in task 20.

- Tasks 12, 13a, 13p, 18 done 2026-12-19. Full suite 350 passed with a throwaway Postgres (307 + 43 skipped without it).
  - New deps: `anthropic`, `openai` (runtime), `httpx2` (dev). Both SDKs are built on httpx2 and reject an `httpx.Client`, so LLM adapter tests use `httpx2.MockTransport` (tests/llm_fakes.py); the GitHub client stays on httpx.
  - OpenAI adapter uses the Responses API with `store=False` and encrypted reasoning replay; replaying reasoning items under store=False is only tested against a recorded fixture. Check it on the first real eval run (task 21).
  - `PRSnapshot.repo` must be built as exactly `owner/name` from config in task 19, since `check_pr` compares strings.
  - `ToolCall.arguments_error` is set when OpenAI sends malformed arguments; task 13b answers such a call with an error result.
- Tasks 13b, 19 done and 13c code done 2026-12-19 (429 passed, 43 DB tests skipped locally).
  - Public logs: this repo's Actions logs are public and the site repos are private. `explain_once.py` prints only verdict, counts and cost unless `SRE_SHOW_DETAILS=1` (local only). Task 21's eval must follow the same rule (no summaries, paths or notes in logs).
  - Output checks are strict: ids only from structured facts, versions only from facts or files read (versions mentioned only in advisory summary text are rejected). Expect some fallbacks; tune with task 21 results, not before.
  - Token budget `max_input_tokens_per_pr` sums input over every call, and each call resends the conversation, so 60000 may be hit before 8 tool calls. Check against the real run and the eval.
  - Known limit (task 19): approvals are unique per (PR, head SHA), so after a failed merge (e.g. GitHub 500) a second tap only reports the earlier failure; retry means merging on GitHub by hand or waiting for a new Dependabot commit. Revisit if it happens in practice.
  - Task 19 edits the Telegram message to the outcome text only (original text is replaced). Task 20 may prepend the original.
  - PAT permissions used by task 19: Contents and Pull requests read/write; comment on a PR via issues endpoint should work with Pull requests write. Confirm on the sandbox in task 22.
- 13c real run 2026-12-19 (explain-once run 50505533003, Claude Haiku 5.5 via WIF, WhatToEat main 89603ec, CVE-2025-29927 fixture): no fallback, output checks passed, verdict `unknown`, complete=false, 5 evidence citations, upgrade_risk high. 8 tool calls (hit the cap), 13.6 s. Tokens: input 14, output 2083, cache read 12677, cache write 45661; cost US$0.0069 (cache writes are most of it).
  - Read: the model used every tool call and still said unknown, on a site whose login gate is in `proxy.ts` (Next.js 16 renamed middleware to proxy). Possibly it does not connect proxy.ts with "middleware"; the fixture's versions (15.2.0) also do not match the site's real Next.js version. Judge in task 21, not by tuning now.
  - Automatic caching writes the growing prefix every turn; reads were small. Compare with caching off in task 21 before deciding.
- Task 14 done 2026-12-19 (455 passed, 43 DB tests skipped locally). Snapshots: `UPDATE_SNAPSHOTS=1 uv run pytest tests/test_formatter.py` rewrites them; read the diff before committing.
  - For task 20: `format_outcome` needs the HTML exactly as sent. The text in a Telegram callback has its formatting stripped, so rebuild the message (or store its HTML) rather than reuse `callback_query.message.text`.
- Tasks 15, 16 done and 17 written 2026-12-19 (526 passed, 43 DB tests skipped locally). Owner changes: daily run 10:00 SGT (cron `0 2 * * *`), heartbeat on Sunday only when nothing else was sent (PRD Open Questions 1 and 2 updated).
  - New: `telegram.py` (bot client, errors never carry the token or URL), `retry.py` (backoff on 0/403/429/5xx), `deploy_report.py`, `daily.py` (`python -m sre_agent.daily`), `.github/workflows/daily.yml`.
  - Pending CI: the PR is skipped for the day, so a PR whose smoke never finishes is never messaged; `missing_smoke` does get a message (no buttons).
  - A merge with no production deployment yet, or still building, is re-reported each run within the 48 h lookback.
  - Deploy messages are not in `notifications` (no such kind); the `deployments` table is their dedupe.
  - A permission 403 is retried like a rate limit (costs about 6 s) before the run reports stage `github`.
  - Not yet seen live: production deployment lookup (environment name `Production`) and the full daily path with a real PR; both come with task 22.
- Task 17 manual dispatch 2026-12-19 (run 50507516366, a Saturday, no open PRs): connected to Supabase, GitHub and Telegram config fine, 0 messages, exit 0. First scheduled run: next day 10:00 SGT.
- Idea for later (not in plan): enable Dependabot on sre-agent itself (uv + github-actions), and pin CI actions to commit SHAs.

## Task 20 owner steps (done 2026-12-20; keep for reruns)
The webhook is `api/telegram.py` + `src/sre_agent/webhook.py`. Until all five Vercel variables exist, every POST answers 503 and logs the missing name.
1. Vercel → Project sre-agent → Settings → Environment Variables (Production). Names only, values never go in this repo:
   - `SRE_GITHUB_TOKEN`: the fine-grained PAT. It needs Contents and Pull requests read/write (merge, comment, close) plus the read permissions from task 2.
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`: same values as the Actions secrets.
   - `SRE_DATABASE_URL`: run `uv run python scripts/setup_database.py --copy-url`. It rotates the `sre_agent` password, updates the GitHub secret, copies the same new URL to the clipboard and waits while you paste it into Vercel.
   - `TELEGRAM_WEBHOOK_SECRET`: created by `scripts/setup_webhook.py` (step 3).
2. Push this code and let Vercel deploy it (or redeploy after changing variables; variables apply to new deployments only).
3. Run `uv run python scripts/setup_webhook.py`. It asks for the bot token (hidden), copies a fresh secret to the clipboard, waits while you paste it into Vercel and redeploy, checks the deployment accepts it (403 = not deployed yet, 503 = another variable missing), then calls `setWebhook` (callback_query only, pending updates dropped) and prints `getWebhookInfo`.
4. Verify: a POST without the secret header returns 403; a tap on a sandbox PR merges it (task 22).
Order matters: step 1 database URL and the other three variables first, webhook script last. Rerunning `setup_database.py` later rotates the password, so always use `--copy-url` and redeploy.

- Task 20 done 2026-12-20. Five Vercel variables set (Production), `sre_agent` password rotated (GitHub secret and Vercel hold the same URL), webhook registered. Live check: no header 403, wrong header 403, GET 200; getWebhookInfo url correct, pending 0, allowed_updates callback_query.
  - Outcome is sent as a reply to the original message and its buttons are removed, so the original facts stay readable (resolves the task 19 note).
  - The Claude desktop app's terminal pane cannot reach the macOS clipboard; run both setup scripts in Terminal.app. The scripts now check the copy landed and fail loudly otherwise.
  - Not yet seen live: a real tap (merge, reject, deny replies). Comes with task 22.
- 2026-12-20: daily cron moved to `7 2 * * *` (10:07 SGT) by owner. The first 10:00 scheduled run had not started by 10:40 (GitHub queues top-of-hour schedules).
- Task 22 done 2026-12-20 on private repo hongming-github/sre-sandbox (Next 16.5.2 site with lodash 4.17.20 used by /greeting, axios 1.7.3 server-side, minimist 1.2.5 dev-only; build/smoke copied from WhatToEat; config.yaml index 3, keep the slot). Daily dispatch runs 50575194812, 50575394364, 50576672421; LLM cost about US$0.009 in total.
  - Approve on #1 (lodash): squash-merged 5d18c5f, reply "已合并", buttons removed; next run reported the Production deployment.
  - Reject on #2 (minimist): PR closed with comment, reply "已拒绝并关闭"; not re-sent.
  - #3 (axios) after a pushed commit: old button answered "PR 在消息发出后有了新提交…", nothing merged; next run sent a new message for the new head SHA (dedupe by SHA works).
  - Forged POST: 403 without or with a wrong header.
  - Approve on the new #3 message: GitHub 405, reply "合并被拒绝：GitHub 405，什么都没改". Cause: merging #1 changed package-lock.json, #3 became `dirty` (conflict). Dependabot normally rebases and the new SHA brings a new message; here it will not, because we pushed to its branch. Refusal is correct.
  - Fixed on the way: collector skipped PRs whose body (upstream release notes) cites an unrelated GHSA (commit 8559065); `setup_webhook.py --info` added.
  - Setup lessons for task 23 and any new site: (1) a new Vercel project has `deployment_status` Events off; turn it on (Settings → Git) or smoke never runs and deploy reports find nothing. (2) `TELEGRAM_CHAT_ID` is the owner's own account id (IDbot: /start or User), not the bot id; a wrong value shows as `webhook: denied wrong_chat` in Vercel logs and taps get no reply by design. (3) The smoke bypass secret works on Dependabot PRs (stored as both Actions and Dependabot secret on the sandbox; which one smoke used is not checked).
  - Follow-ups (not done): show no buttons and a plain reason when a PR is not mergeable (`mergeable_state` dirty), and word the 405 reply as "有冲突，等 Dependabot 更新"; daily log line `skipped dependabot PR repo=... pr=...` prints repo name and PR number in public Actions logs (repo names are already public in config.yaml).
  - Follow-up done 2026-12-20: not-mergeable PRs get no buttons and a plain reason; approve on a conflicting PR is denied before the merge call (`not_mergeable`). Commit 80f99a6; live on sandbox #3: tap showed the conflict reply. The no-buttons daily message is covered by tests only. Architecture diagrams in docs/architecture.md.
- 2026-12-20: schedule changed by owner to twice a week, Wednesday 10:07 and Sunday 20:07 SGT (`schedule.crons`, two cron lines in daily.yml). Heartbeat stays on Sunday, so it rides the Sunday evening run. Deploy lookback 48 h → 120 h (longest gap ~106 h). A PR whose CI is still running is now retried 3 to 4 days later.
- Task 21 done 2026-12-20. Golden set in private repo hongming-github/sre-agent-evals (16 cases); runner `scripts/run_eval.py`, workflow `eval.yml` (manual, results committed to the private repo, summary to Telegram, public log prints aggregates only). Three runs, about US$0.21 in total. Claude Haiku 5.5 kept (result table in ADR 0007); owner spot-checked.
  - Harness fixes found by the real runs: empty `tools` list rejected (omit it); GitHub code search rate limit (retry with wait, `github.rate_limit_*`); a GitHub OIDC JWT works for one WIF exchange only, so each exchange now fetches a fresh one (`oidc.py`). Fallback reasons and judge errors now carry class, status and OAuth error code only.
  - At 8 tool calls: programmatic 8/16, judge 6/16 (Haiku mostly answered `unknown`). Raised `llm.max_tool_calls` to 12 (890fa18): programmatic 13/16, judge 12/16, no `unknown`, US$0.025 per 16 cases. Misses: c04/c05 false exposed (redirect SSRF), c03 fallback. Still under the plan's 90% bar; details in ADR 0007.
  - `uv run mypy scripts` has 5 old errors in setup_database.py and verify_credentials.py (CI checks src and tests only). Not fixed.
- 2026-12-20: structured output for the explainer (c420294). Three Haiku runs: 9, 10, 11 of 16 (mean 10/16); the earlier 13/16 was the high end. Biggest fixable miss: citing a listed directory as evidence → `unread_file` fallback (6/48). One `not_exposed` on an exposed case (c09, run 1). Details in ADR 0007.
- 2026-12-20: root-cause fixes (cae5c75): advisory description passed to the model, directory citations dropped not fatal, judge gpt-6.2-sol. Four Haiku runs: verdict 63/64, programmatic 62/64, judge 47/64, about US$0.06 per run. Open: a directory listing is valid evidence for an absence claim ("no pages/"), currently dropped (c06/c07 judge fails). Eval spend today about US$0.55 in total.
- Task 23 (2026-12-20): the three site repos needed no change. Checked: Dependabot alerts and security updates enabled, build.yml and smoke.yml present, `VERCEL_AUTOMATION_BYPASS_SECRET` as Actions secret, smoke ran on the last Preview deployment of each (so `deployment_status` Events are on), 0 open alerts and 0 Dependabot PRs. The bypass secret is not stored as a Dependabot secret on the site repos, and need not be: smoke runs on Dependabot PR previews are triggered by `vercel[bot]` (checked on the sandbox runs), and GitHub withholds Actions secrets only when the actor is `dependabot[bot]`. README rewritten (20c63e8).
- 2026-12-20 21:54 SGT: no scheduled run has ever started on this repo (0 runs with event `schedule`). Missed: 10:00 SGT (`0 2 * * *`, pushed 12-19 23:53) and Sunday 20:07 SGT (`7 12 * * 0`). All 4 manual dispatches succeeded, workflow is active on main, githubstatus shows no incident. Not a code bug: GitHub schedules are best effort, and daily.yml was pushed twice today (each push re-registers the schedule; a guess, there is no API to check). Owner chose not to dispatch manually tonight. Do not touch daily.yml before Wednesday.
- 2026-12-21: the Sunday 20:07 SGT schedule did start, about 5 h late (run 50654304381, 01:05 SGT Monday), and failed: `failures=github`, the one message sent was the daily-failed notice. Cause: the PAT had lost access to sre-sandbox (verify-credentials run 50707066473: all 5 sre-sandbox checks HTTP 404, everything else PASS). Not intentional; owner re-added sre-sandbox to the PAT (Repository access is exactly the 3 sites + sre-sandbox; sre-agent itself is not needed, it uses the Actions token). Recheck run 50707531565: 24/24 PASS.
  - Found on the way: the heartbeat is decided by the weekday the run actually starts, so a Sunday run delayed past midnight SGT sends no heartbeat. Not changed yet.
- Next: task 23 is ticked once a scheduled run completes and the Sunday heartbeat arrives. Watch Wednesday 2026-12-23 10:07 SGT. If it also does not start, add a backup trigger: a Vercel Cron in the webhook project calling the workflow_dispatch API (needs a new token with Actions write, created by the owner).
- 2026-12-20: next phase discussed, owner chose to let Phase 1 run for a while first. Candidates in recommended order: (1) production incident agent (scheduled smoke on production, diagnose from deploys, logs and code, rollback button after approval); (2) Phase 1.5 auto-fix when an upgrade breaks build or smoke; (3) small items: directory listing as evidence, eval `upgrade_risk` and `complete`, Dependabot and SHA-pinned actions for sre-agent itself, a stats page over Supabase; (4) more repo types (Maven, Python). Nothing started.
