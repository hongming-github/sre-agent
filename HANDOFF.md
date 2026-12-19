# HANDOFF

Last updated: 2026-12-19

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
- Note: verify-credentials installs `anthropic` unpinned via `uv run --with`; switch to the locked dependency once task 13p adds it.

- Task 4 done 2026-12-19: Dependabot alerts and security updates enabled on all three site repos (no dependabot.yml, so no version updates). Right after enabling: 0 open alerts and 0 Dependabot PRs on each; the first scan may still have been running. The credential check now PASSes the Dependabot alerts endpoint, so the PAT permission is correct.

## Next
- Next: task 3 (Vercel Python spike, needs owner to create the Vercel project; no custom domain, the default vercel.app URL is used) and tasks 5 to 8 (Vercel automation bypass, build and smoke workflows in the three site repos).
- Idea for later (not in plan): enable Dependabot on sre-agent itself (uv + github-actions), and pin CI actions to commit SHAs.
