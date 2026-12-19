# ADR 0001: Use Dependabot and GitHub Actions for scanning, build only the explain-and-approve layer

Status: Accepted
Date: 2026-12-19

## Context
Phase 1 needs: detect vulnerable npm dependencies, open an upgrade change, test it, explain it, get my approval, deploy. GitHub already provides vulnerability detection and upgrade PRs for npm (Dependabot security updates), and Vercel already builds a preview per PR and deploys production on merge.

## Decision
Use Dependabot security updates to detect and open PRs, GitHub Actions in each site repo to build and smoke test, and Vercel for preview and production deploys. The sre-agent code only does what none of these do: explain each PR in plain Chinese, notify me on Telegram, and merge or close on my tap.

Rejected:
- Own scanner with `npm audit` plus scripted upgrades: rewrites what Dependabot does, more to maintain, nothing to show for it.
- Renovate: more configurable, but needs an app install or self-hosting; Dependabot security updates are enough for three repos.

## Consequences
- Most of the pipeline is configuration, so Phase 1 is small.
- Upgrade behaviour (grouping, timing, which version) is Dependabot's, not ours.
- The agent depends on Dependabot's PR format and alerts API; a format change could break PR-to-alert matching (covered by fixture tests).
