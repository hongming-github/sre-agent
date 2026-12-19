# ADR 0002: Daily job on GitHub Actions cron, approval callback as a Vercel Python function

Status: Accepted
Date: 2026-12-19

## Context
The daily job must run without my Mac being on. Telegram button taps need an HTTPS endpoint that is always reachable. Existing personal projects are hosted on Vercel under xploreurself.com subdomains.

## Decision
Run the daily job as a scheduled GitHub Actions workflow in the sre-agent repo. Serve the Telegram webhook from a Vercel Python function at the project's default production URL, `<project>.vercel.app/api/telegram`. (Amended 2026-12-19: originally `sre.xploreurself.com`; the custom subdomain was dropped because only Telegram calls this endpoint, and changing hosts later is one `setWebhook` call.) Both import the same `sre_agent` package.

Rejected:
- Mac launchd with Telegram long polling: stops when the Mac sleeps or is off.
- An always-on bot process (VPS, Fly.io): one more thing to pay for and patch, which is the opposite of the point.
- Everything in Vercel (cron plus function): Vercel Hobby cron is limited and function time limits make the daily batch fragile; Actions gives logs and failure emails for free.

## Consequences
- No server to run. Failures of the daily job surface as GitHub failure emails.
- Two deployment targets for one codebase. Vercel's Python packaging of a uv `src/` layout is unverified, so it is spiked first (plan task 3).
- Callback must finish within the Vercel function time limit, so it does one merge or close per request and nothing long-running.
