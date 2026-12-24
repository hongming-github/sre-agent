# PRD: SRE Agent, Phase 1 (Security Agent)

Status: approved 2026-12-19 (all Open Questions assumptions confirmed; Q5 page list proposed in docs/plan.md)

## Problem Statement

I run three Next.js sites on Vercel. When a dependency gets a security advisory, I have to notice it, upgrade each repo by hand, check nothing broke, and redeploy. In practice this gets skipped or delayed, so live sites run with known vulnerabilities. There is also no CI or test in any of these repos, so even a trivial upgrade is a manual "build it and click around" exercise.

## Users

One user: me, the owner of the repos. I receive notifications on my phone and approve from Telegram, usually without opening a laptop.

## User Stories

- As the owner, I want security patches for my sites prepared automatically, so that I don't have to track advisories myself.
- As the owner, I want each patch explained in plain Chinese (what the vulnerability is, whether my site is actually exposed, how risky the upgrade is), so that I can decide in under a minute on my phone.
- As the owner, I want to approve or reject from Telegram with one tap, so that an approved patch goes live through the normal Vercel pipeline without me touching git.
- As the owner, I want to know when an upgrade breaks the build or smoke test, so that I can fix it myself instead of discovering it in production.

## Scope (Phase 1)

Repos covered (all `hongming-github`, npm, Next.js, Vercel):

| Local folder | GitHub repo | Domain |
|---|---|---|
| personal_main | xploreurself-home | xploreurself.com |
| WhatToEat | WhatToEat | eat.xploreurself.com |
| Exam-Preparation | Exam-Preparation | exam.xploreurself.com |

Division of work:

| Step | Done by |
|---|---|
| Detect vulnerable dependencies, open upgrade PR | Dependabot security updates (off-the-shelf) |
| Build and smoke test the PR | GitHub Actions in each repo (new) |
| Preview deployment of the PR | Vercel (existing) |
| Explain, notify, ask for approval | sre-agent daily job (new, Python) |
| Receive approval, merge | sre-agent callback on Vercel (new, Python) |
| Production deploy | Vercel on merge to main (existing) |

## Acceptance Criteria

1. Dependabot security updates are enabled on the three repos. Version updates (non-security) are not enabled.
2. Each repo has a CI workflow that runs on PRs: `npm ci`, the repo's existing lint/typecheck scripts if present, `npm run build`, then a Playwright smoke test against the Vercel preview URL that loads the home page and a short list of key pages per repo and fails on non-2xx or uncaught page errors.
3. A scheduled GitHub Actions job in the `sre-agent` repo runs once a day. It finds every open Dependabot security PR in the three repos and, for each, collects: advisory (GHSA/CVE id, severity, affected and patched ranges), package version change, CI result, preview URL.
4. For each such PR, the agent sends one Telegram message from a new dedicated bot, in Chinese, containing: repo, package and version change, what the vulnerability is, whether this repo is exposed and why, citing the file and line it based that on, upgrade risk (patch/minor/major), CI status, preview link, PR link. CVE ids and version numbers in the message must match the collected data exactly.
5. Messages for PRs with green CI carry Approve and Reject buttons. Messages for PRs with failed CI carry no Approve button; they state which step failed and the first relevant error lines.
6. A PR already notified is not re-sent every day unless its state changed (new commits, CI result changed). Notification state is read from the database.
7. Tapping Approve calls a webhook on Vercel. The webhook merges the PR only if all deterministic checks pass: Telegram secret token header valid, sender chat id is mine, repo is in the allowlist, PR is open, author is `dependabot[bot]`, head SHA equals the SHA in the message, CI is green. Otherwise it merges nothing and replies with the reason.
8. Approve and Reject are idempotent: a second tap does nothing harmful and replies with the current state.
9. After a merge, Vercel deploys production through its existing Git integration. The bot reports the outcome of the production deployment (see Open Questions for mechanism).
10. The LLM never decides whether to merge. It has only read-only tools (code search and file read in the PR's own repo, secrets paths refused, call count capped); its output is only display text. Merge is driven solely by the button plus the checks in criterion 7. (Changed 2026-12-19, ADR 0005.)
11. A golden set of real npm advisories is used to evaluate the explanation step, with a pass threshold agreed before going live. The same set is run on Claude Haiku 5.5 and OpenAI gpt-6-luna, and the model is chosen from the results (ADR 0007).
12. Every PR, notification, LLM run (model, tool calls, tokens, cost, verdict), approval decision and production deployment outcome is recorded in Supabase Postgres, schema `sre`, so that later analysis needs no backfill (ADR 0006).

## Non-Goals

- Automatically fixing code when an upgrade breaks build or smoke test (Phase 1.5).
- Non-security dependency updates.
- Repos that are not deployed on Vercel: finsentinel (Maven), Python/uv projects, jobagent.
- Any auto-merge without my approval, including patch-level upgrades.
- Automatic rollback of a bad production deploy.
- Email notifications.
- An orchestrator or multiple sub agents. Log monitoring and other SRE agents are later phases. Phase 1 only keeps the notifier and approval callback generic enough to reuse.
- Writing unit tests for the three sites beyond the smoke test.
- Analysis views or dashboards over the recorded data. Phase 1 only records it.

## Constraints

- Stack: Python with uv for the agent and the callback (Vercel Python function). Daily job on GitHub Actions cron. Must not depend on my Mac being on.
- Hosting: callback on Vercel at the project's default `*.vercel.app` production URL. No custom domain in Phase 1 (decided 2026-12-19): only Telegram calls it, and moving hosts later means one `setWebhook` call.
- Credentials: one fine-grained GitHub PAT limited to the three repos, with the minimum permissions needed (contents and pull requests read/write, Dependabot alerts read, checks/actions read). Stored only in GitHub Actions secrets and Vercel env vars. Separate Telegram bot token. Anthropic API key, and an OpenAI API key for the model comparison eval. Supabase connection string for a Postgres role limited to schema `sre` (not the service role key). None of these in the repo.
- Cost: LLM spend is small; target under US$1/month. Each run logs token usage and cost. Supabase on the free tier.
- Engineering: strict TDD, tunable values (schedule, allowlist, model, page lists, thresholds) in a config file, HANDOFF.md updated each step.

## AI Agent-Specific

- **Tool boundaries** (revised 2026-12-19, ADR 0005): The model gets two read-only tools, `search_code` and `read_file`, scoped to the PR's repo and head SHA, with `.env*`, keys and similar paths refused and at most 8 calls per PR. It uses them to judge whether the vulnerable feature is actually used. No state-changing tools. All other GitHub calls and all Telegram calls are deterministic code. The only state-changing actions are merging and closing a Dependabot PR, and they happen only in the callback after an explicit tap plus checks.
- **Untrusted input**: Advisory descriptions, PR bodies, and release notes are third-party text and may contain prompt injection. They are passed to the model as clearly delimited data. Injection could steer which files the model reads, but results only go to my own Telegram, secrets paths are refused, and the model has no influence on merging, so the worst case is a misleading explanation, not an action. Output is checked so that CVE ids and versions match the input and cited files were actually read.
- **Failure modes**:
  - GitHub API error or rate limit: retry with backoff; if still failing, send a short "daily run failed" Telegram message and fail the job.
  - LLM error or timeout: still send the message with the raw facts and a note that the explanation is missing.
  - Telegram send fails: the job fails, so GitHub emails me as a fallback.
  - Callback check fails: no merge, reply with the reason.
  - Database unreachable: the daily job sends "daily run failed" instead of notifying; the callback does not merge without first writing its approval record.
- **Autonomy level**: Human in the loop per action. Every merge requires my tap.
- **Eval criteria**: Golden set of 10 to 20 real npm advisories (mix of Next.js, transitive deps, dev-only deps, critical and low). Each case has expected severity, expected "exposed / probably not exposed" verdict for the target repo, and the facts that must appear. Includes cases where the same advisory has different verdicts in different repos, and one prompt-injection case. Checks:
  - Programmatic: CVE ids, package names, versions in output match input exactly; no invented ids.
  - LLM-as-judge: exposure verdict and reasoning are correct and not overstated.
  - Human spot check of a sample before go-live.
- **Cost/latency ceiling**: Small-tier model for explanations. With the tool loop, about 30k input and 1.5k output tokens per PR, about US$0.004 on Claude Haiku 5.5 or gpt-6-luna (both US$0.10 / US$0.50 per 1M tokens, checked 2026-12-19). No latency requirement beyond the job finishing within a few minutes.

## Open Questions

Assumptions are marked; please confirm or correct.

1. Daily run time. Assumed 08:00 Singapore time. Changed by owner 2026-12-19: 10:00 Singapore time; 2026-12-20: 10:07, because GitHub queues top-of-hour schedules (the first 10:00 run had not started by 10:40). 2026-12-20 later: twice a week instead of daily, Wednesday 10:07 and Sunday 20:07; the Sunday evening run carries the heartbeat; deploy lookback raised to 120 h to cover the longest gap.
2. Days with nothing to report. Assumed silent, plus one short heartbeat message each Monday so I can tell the job is alive. Changed by owner 2026-12-19: heartbeat on Sunday, only when the run sent nothing else. 2026-12-24: on Wednesday too, so every run sends at least one message.
3. What Reject does. Assumed: close the PR with a comment, so Dependabot does not reopen it for the same version.
4. Merge method. Assumed squash merge.
5. Smoke test page list per repo. Need from you: which pages matter on each site, or I propose a list after reading the code.
6. End-to-end and adversarial testing were not selected in the interview. Assumed anyway: unit tests for every callback check (including a forged callback and a changed head SHA), plus one manual end-to-end run on a throwaway sandbox repo before enabling on the real three. Flag if you want to skip the sandbox run.
7. Reporting the production deploy outcome. Options: next daily run reports deployments of yesterday's merges (simplest), or Vercel deployment webhook into the callback (real-time, more setup). Assumed the daily-run option.
8. Golden set pass threshold. Proposed: 100% on the programmatic fact checks, at least 90% on the judge's exposure verdict.
9. `sre-agent` repo visibility. Assumed public (portfolio), with all secrets in GitHub/Vercel settings. Repo created as `hongming-github/sre-agent`; callback uses the default `*.vercel.app` URL, no custom subdomain.
10. GitHub Actions minutes. The three site repos are private. Assumed the free 2,000 minutes/month is enough (rough estimate: a few minutes per PR plus about 1 minute per daily run).
