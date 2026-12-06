# Changelog

How SyncWatch got here, grouped by what changed and why. Commit-level detail is in `git log`;
the reasoning behind each choice is in [docs/DECISIONS.md](docs/DECISIONS.md).

## Live test and deploy (2026-12-06)
- Deployed to Render with Neon Postgres: [syncwatch-crac.onrender.com](https://syncwatch-crac.onrender.com).
- First run against real SnapTrade: sign-in, connection status, token refresh and rotation, revocation, consent denial and Disconnect all worked with no code changes. Results are in [docs/LIVE-TEST.md](docs/LIVE-TEST.md) §5.
- SnapTrade's test webhook passed the signature check on the deployed app.

## Unreleased — second review pass (2026-12-05)
Another round of review, fix and verify; every fix has a test that failed on the old code (on Postgres where it matters).

**Security**
- Written threat model ([docs/THREAT-MODEL.md](docs/THREAT-MODEL.md)): each threat mapped to its control and test.
- `SECURITY.md` with private vulnerability reporting; gitleaks secret scanning in CI.

**Reliability**
- Two syncs for one user (page load + webhook re-sync) can no longer collide on a new connection (was a 500).
- A disconnect during a sync's write can't fail the sync or leave rows behind.
- When SnapTrade is down or slow, the dashboard backs off for 2 minutes instead of waiting up to ~40 s on every page load (also after a failed sign-in sync or "Refresh status").
- Token responses that omit `scope` or `refresh_token` no longer lose the granted scope or sign the user out early.
- A break seen only by the sync (no webhook) now shows on the 30-day strip and in the outage summary.
- The webhook endpoint and the 404/500 pages no longer run database calls on the event loop, where a slow database stalled every request.

**Operations**
- `/healthz` no longer queries the database. Render checks it every few seconds, which would have kept Neon's free compute awake and used up its monthly allowance mid-month. `/healthz/db` keeps the database check.
- The webhook signature checker (for the live test) tries both keys and both encodings, and no longer crashes on a truncated capture.

**Security**
- Crafted input can't cause 500s: deeply nested webhook JSON, NUL bytes in IDs and the OAuth `state`, out-of-range dates.
- An ID token whose `azp` names another client is rejected.
- No "broken" email for a connection that already works again; one email per cooldown even under concurrent webhooks.

**Quality:** 296 tests (from 265), 96% line and branch coverage.

## 0.3 — Hardening and quality (2026-12-05)
A line-by-line review of every file, then repeated rounds of review, fix and verify.

**Reliability**
- SnapTrade outages (including discovery failures mid-sign-in) and a changed encryption key now produce a clear message, never a 500.
- A background re-sync can't recreate data for a user who disconnected mid-sync.
- API responses are parsed defensively and clipped to their database columns; webhook IDs and ID-token claims are validated.
- 5-second connect timeouts; alert emails are sent after the response, so a slow SMTP server never delays a page.

**Security and privacy**
- Constant-time comparisons no longer crash on non-ASCII input (`hmac.compare_digest` raises on non-ASCII `str`).
- Signing keys refresh daily, so a key SnapTrade withdraws stops being trusted; discovery must list HTTPS endpoints only.
- No OAuth codes in logs: uvicorn's access log and FastAPI's OpenTelemetry spans (which record `url.query`) are both off; request logs carry an ID and the path only.
- 500 pages carry the full security headers; cross-origin isolation headers added.
- Webhook bodies capped while streaming; alert subjects can't inject headers.
- Data minimisation: webhook events deleted after 90 days; abandoned accounts (no tokens, no sign-in for 30 days) deleted automatically.

**Experience**
- Status summary strip, exact-time tooltips, a "What do these statuses mean?" explainer, a landing-page walkthrough, header navigation for visitors.
- Disconnect needs an explicit "I understand" confirmation.
- Dark-mode controls; WCAG AA contrast throughout.

**Operations**
- `/healthz` answers HEAD (uptime monitors) and reports the deployed commit.
- The app refuses to start in production with missing or weak secrets; an ERROR line names the env vars if SnapTrade rejects the client credentials.
- Static assets are content-hashed and cached for a year; pages are `no-store`.

**Quality**
- 257 tests (from 76), 96% line and branch coverage, run in random order on SQLite and Postgres 17.
- 47 security/robustness checks mutation-tested: each was broken on purpose and the suite caught it.
- Automated accessibility audit of every page; query-count tests guard against N+1 regressions.
- `scripts/check.py` runs every CI check locally in one command.

## 0.2 — Monitor, not snapshot (2026-12-05)
- Public `/demo` page with fictional brokerages in every state (no sign-in, doesn't use a Test-app user slot).
- Plain-language event timeline and a 30-day outage history per connection.
- Optional email alerts when a connection breaks (opt-in, verified email, 6-hour cooldown).
- 4-hour webhook replay window so SnapTrade's retries are accepted (deduplication keeps it safe).
- Dashboard re-reads SnapTrade when its data is over 15 minutes old.
- Privacy page; Postgres tested locally and in CI; Dependabot.

## 0.1 — First build (2026-12-05)
- Sign in with SnapTrade: OAuth 2.0 + OIDC with PKCE, state, nonce, `iss` check and full ID-token verification.
- Encrypted token storage, one-refresh-at-a-time coordination, and the "401 → refresh once → retry once" rule.
- Health dashboard: Healthy / Stale / Broken per connection, with fix-it guidance.
- Signed, idempotent webhook receiver; disconnect that revokes first and deletes only on success.
- Render blueprint, Alembic migrations, CI.
