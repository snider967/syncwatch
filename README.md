# SyncWatch

**Know when your brokerage connections break.** Sign in with SnapTrade and see, for each of your
brokerage connections, whether it's **Healthy**, **Stale** or **Broken**, when it last synced, and
what to do about it. SnapTrade notifies SyncWatch when something breaks or gets fixed, and every
event lands on a timeline.

> Live app: **[syncwatch-crac.onrender.com](https://syncwatch-crac.onrender.com)** ([demo, no sign-in](https://syncwatch-crac.onrender.com/demo)) · Built by Vivian Snider as a SnapTrade Product Engineer application.

<p>
  <img src="docs/images/demo-dashboard.jpg" alt="SyncWatch dashboard on desktop (demo page, fictional brokerages)" width="66%">
  <img src="docs/images/demo-mobile-dark.jpg" alt="The same dashboard on a phone in dark mode" width="30%">
</p>


## Reviewer's 2-minute tour

1. **See it:** open `/demo` on the live app. Every state, with made-up data, no sign-in needed.
2. **How it works:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) has sequence diagrams for sign-in, token refresh, webhooks and the status rules.
3. **Why it's built this way:** [docs/DECISIONS.md](docs/DECISIONS.md), every choice with its tradeoff.
4. **How it's secured:** [docs/THREAT-MODEL.md](docs/THREAT-MODEL.md) maps each threat to its control and the test that proves it.
5. **Proof it works:** [tests/](tests/), with every OAuth edge case, webhook check and failure path mocked, run in random order on SQLite and Postgres, and the security checks mutation-tested.
6. **How it evolved:** [CHANGELOG.md](CHANGELOG.md).

## The problem

When a brokerage connection silently breaks (a password change, an expired brokerage session),
apps keep showing the **last cached data**. SnapTrade's own docs note that a disabled connection
"will continue to return the last cached state". Users don't know their numbers are stale, and
support teams get vague "my balance is wrong" tickets.

I spent three years as a Tier 3 analyst diagnosing exactly this kind of failure between a SaaS
platform and Salesforce/Dynamics. SyncWatch makes connection health visible, so the person
affected knows what's wrong and how to fix it.

I also spent a year on a Master of Applied Cybersecurity at the University of New Brunswick.
That's why SyncWatch treats every webhook and sign-in redirect as hostile until proven otherwise,
and why it ships with a [threat model](docs/THREAT-MODEL.md).

## What it does

- **Sign in with SnapTrade** (OAuth 2.0 + OpenID Connect), asking for read-only access: `openid email read webhook`.
- **Health dashboard:** one card per connection with a status badge, "last successful sync" in plain language, the date it was disabled (if any), and its accounts (masked numbers) with holdings and transaction sync freshness.
- **Fix-it guidance:** for Broken or Stale connections, a plain-language explanation and a link to the SnapTrade Dashboard, where Personal users reconnect. SyncWatch can't repair connections itself because the user owns them.
- **Event timeline** built from signed webhooks, in plain language: "Connection broke", "Connection attempt failed: the two-factor code was wrong or expired", "Holdings sync partly failed: couldn't update positions".
- **Outage history:** "2 outages in the last 30 days, broken for about 27 hours in total", worked out from stored events.
- **Optional email alerts** when a connection breaks: opt-in, verified addresses only, at most one per connection every 6 hours.
- **Demo page** (`/demo`) and a **privacy page** (`/privacy`) that lists exactly what's stored and what never is.
- **Disconnect** (after an "I understand" confirmation) revokes SyncWatch's access at SnapTrade and deletes everything stored about you. If revocation fails, it says so and deletes nothing.

### Health rules

| Status | Rule |
|---|---|
| Broken | Connection is disabled, or a `CONNECTION_BROKEN` webhook arrived after our last check. The most recent evidence wins. |
| Stale | An open account hasn't synced holdings in 48h, or never finished its initial sync 24h after connecting. The card header shows the *oldest* account sync, so one fresh account can't hide a stale one. |
| Healthy | Everything else. |

Details and reasoning: [docs/DECISIONS.md, D-008](docs/DECISIONS.md#d-008--health-rules).

## How it works

```mermaid
flowchart LR
  B[Browser] -- "1. Sign in" --> A[SyncWatch<br/>FastAPI on Render]
  A -- "2. Authorize (PKCE, state, nonce)" --> S[SnapTrade<br/>OAuth server]
  S -- "3. code + state" --> A
  A -- "4. Exchange code, verify ID token (JWKS)" --> S
  A -- "5. Bearer token: /authorizations, /accounts/all" --> API[SnapTrade API]
  API -. "6. Signed oauth_v1 webhooks" .-> A
  A <--> DB[(Neon Postgres<br/>encrypted tokens,<br/>snapshots, events)]
```

Sequence diagrams for sign-in, token refresh, webhooks and status rules: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

| Path | File |
|---|---|
| OAuth client (authorize URL, exchange, refresh, revoke) | [app/services/oauth.py](app/services/oauth.py) |
| ID-token verification | [app/services/id_token.py](app/services/id_token.py) |
| Token storage, refresh lock, 401 retry | [app/services/tokens.py](app/services/tokens.py) |
| SnapTrade data API | [app/services/snaptrade_api.py](app/services/snaptrade_api.py) |
| Health rules (pure functions) | [app/services/health.py](app/services/health.py) |
| Webhook verification and storage | [app/services/webhooks.py](app/services/webhooks.py) |
| Timeline wording and outage history | [app/services/timeline.py](app/services/timeline.py) |
| Email alerts | [app/services/alerts.py](app/services/alerts.py) |
| Demo fixtures | [app/services/demo.py](app/services/demo.py) |
| Request logging and startup checks | [app/observability.py](app/observability.py) |
| Routes | [app/routes/](app/routes/) |

## Security decisions

The full picture, with each threat mapped to its control and test, is in [docs/THREAT-MODEL.md](docs/THREAT-MODEL.md). To report a vulnerability, see [SECURITY.md](SECURITY.md).

- **Confidential client:** the client secret and tokens never reach the browser. There is no JavaScript at all.
- **OAuth done carefully:** PKCE S256; single-use, 10-minute `state` bound to the browser session and checked *before* handling error callbacks; nonce; RFC 9207 `iss` check; ID token verified (RS256 pinned, `iss`, `aud`/`azp`, `exp`, recent `iat`, nonce), with signing keys refreshed daily and on rotation.
- **Tokens:** Fernet-encrypted at rest. Refresh tokens rotate, so only one refresh per user runs at a time (in-process lock + `SELECT ... FOR UPDATE`). `invalid_grant` → sign in again; network errors → keep the tokens; 401 → refresh once, retry once.
- **Webhooks:** HMAC-SHA256 signature with the consumer key, `oauthClientId` check, idempotent on `webhookId`, a 4-hour replay window (so SnapTrade's retries land; late events can't override newer state), raw `details` never stored.
- **Web:** server-side sessions (only a hash of the ID is stored), rotated at login, `HttpOnly`/`Secure`/`SameSite=Lax`; CSRF tokens on every POST; strict CSP, `frame-ancestors 'none'`, HSTS, `nosniff`, no referrer; rate limits on sign-in, refresh and webhooks.
- **Privacy:** read-only scopes; no balances, positions or full account numbers stored; webhook events deleted after 90 days; accounts that can no longer be monitored deleted 30 days after the last sign-in.
- **Hygiene:** request logs carry an ID but never query strings (the OAuth callback has `code` and `state` there), so uvicorn's access log is off; no tokens or account numbers in logs; the app refuses to start in production with missing or weak secrets; `pip-audit`, Dependabot and gitleaks secret scanning in CI.

All of these are covered by tests: [tests/](tests/) has over 290 tests with 96% line and branch coverage, run in random order; the security checks are also mutation-tested. Every SnapTrade call is mocked, and CI runs the suite on both SQLite and Postgres 17.

## Known limitations

- **Render free tier:** the service sleeps after 15 minutes idle; the first request takes about a minute.
- **Test apps are capped at 5 users** until SnapTrade grants Production Access.
- **SyncWatch can't repair connections:** Personal users own them, so it links to the SnapTrade Dashboard.
- **Rate limits are in-memory:** one instance only. Scaling out needs a shared store.
- **Missed webhooks** (for example during an outage longer than the replay window) only lose a timeline entry: the dashboard re-reads the API every 15 minutes and on refresh.

## Run it locally

```bash
# 1. Install uv: https://docs.astral.sh/uv/  (it installs Python 3.13 for you)
uv sync
cp .env.example .env          # fill in SnapTrade values and generate the two keys
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --no-access-log
# open http://localhost:8000  (register http://localhost:8000/auth/callback in the SnapTrade Dashboard)
```

No SnapTrade credentials yet? `uv run python -m scripts.seed_local` fills the local database with
fake connections in every state and prints a session cookie for the dashboard.

Tests on Postgres: set `TEST_DATABASE_URL=postgresql://...` before `uv run pytest`.

Run every CI check locally in one command:

```bash
uv run python -m scripts.check
uv run python -m scripts.check --postgres postgresql://user:pass@localhost:5432/db   # also on Postgres
```

## Deploy

See [docs/DEPLOY.md](docs/DEPLOY.md): Neon database, Render Blueprint (`render.yaml`), environment
variables, and registering the callback and webhook URLs with SnapTrade. [docs/LIVE-TEST.md](docs/LIVE-TEST.md)
walks through testing against the SnapTrade Sandbox brokerage.

## What I'd do next

- **Measure time-to-detect:** how long from a connection breaking to the user seeing Broken. That's the number this product exists to shrink.
- **Health history chart:** uptime per connection over 30 days, building on the outage summary.
- **A shared rate limiter and a job queue** for webhook follow-ups, to run more than one instance.
- **Explain more failure causes** using SnapTrade's brokerage-specific error codes, where the API exposes them.
