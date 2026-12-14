# Decisions

Every meaningful choice in SyncWatch, with the reasoning, the alternatives and the tradeoff.
Entries marked **Open** still need a manual step (an account, a deploy or a live check).

| # | Decision | Status |
|---|---|---|
| D-001 | Python 3.13, managed by uv | Made |
| D-002 | Private GitHub repo (plan said public) | **Open**: go public before applying? |
| D-003 | Synchronous FastAPI routes, SQLAlchemy and httpx | Made |
| D-004 | Call SnapTrade with httpx, not the SnapTrade SDK | Made |
| D-005 | Connection status *is* readable with an OAuth token | Made; confirmed live |
| D-006 | Render free web service + Neon Postgres, Ohio region | Made; deployed |
| D-007 | How sync freshness is read from `/accounts/all` | Made (plan corrected) |
| D-008 | Health rules (48h stale, 24h grace, oldest sync in header) | Made |
| D-009 | "Refresh status" only re-reads; never calls the billed refresh endpoint | Made |
| D-010 | Server-side sessions with hashed IDs | Made |
| D-011 | Webhook verification and a 4-hour replay window | Made; key confirmed live, body format open |
| D-012 | Token storage, expiry and refresh coordination | Made |
| D-013 | ID-token verification with PyJWT (+ `azp` rule) | Made |
| D-014 | Check the `iss` callback parameter (RFC 9207) | Made |
| D-015 | No JavaScript, strict CSP, plain CSS, WCAG AA contrast | Made |
| D-016 | In-memory rate limiting | Made |
| D-017 | Public demo page with fixture data | Made (built) |
| D-018 | Error and log hygiene (no query strings in logs) | Made |
| D-019 | Disconnect semantics | Made |
| D-020 | Cold starts on Render's free tier | **Open**: needs an uptime-monitor account |
| D-021 | Dashboard auto-refresh after 15 minutes (`last_synced_at`) | Made |
| D-022 | Optional email alerts (opt-in, verified email, SMTP) | Made (off until SMTP is configured) |
| D-023 | Plain-language timeline and 30-day outage history | Made |
| D-024 | Tests run on SQLite and Postgres; 90% coverage floor | Made |
| D-025 | Refuse to start with unsafe production config | Made |
| D-026 | Dependabot updates applied as my own commits | Made |
| D-027 | Local tooling and private notes stay out of the repo | Made |
| D-028 | Fail safe on outages and bad data | Made |
| D-029 | Signing keys refresh daily | Made |
| D-030 | Short-lived anonymous sessions | Made |
| D-031 | Caching: immutable versioned assets, no-store pages, no gzip | Made |
| D-032 | Dashboard and landing-page polish | Made |
| D-033 | Disconnect needs explicit confirmation | Made |
| D-034 | Operational edges: HEAD support, friendly 500s, random test order | Made |
| D-035 | Webhook events kept for 90 days | Made |
| D-036 | Abandoned accounts deleted after 30 days | Made |
| D-037 | 30-day history strip (support-ticket details cut) | Made |
| D-038 | Overlapping work on one user, and SnapTrade being slow | Made |
| D-039 | `/healthz` doesn't touch the database | Made |
| D-040 | Written threat model, security policy and secret scanning | Made |

---

## D-001 — Python 3.13, managed by uv
- **What:** The project uses Python 3.13 installed by `uv` (`uv python install 3.13`). Dependencies are pinned in `uv.lock`; `.python-version` tells uv and Render which Python to use.
- **Why:** My machine had no Python, but `uv` was already installed. uv installs Python per user without touching system settings, and one tool covers Python, virtualenvs, locking and running commands. 3.13 is current and fully supported by FastAPI, SQLAlchemy, PyJWT and cryptography.
- **Alternatives:** python.org installer + pip/venv (more steps, no lock file); Poetry (slower, another tool).
- **Tradeoff:** Reviewers need uv to run it locally. The README gives the one-line install.

## D-002 — Private GitHub repo — open
- **What:** Code lives in the private repo `snider967/syncwatch`, since 2026-12-05. I first planned it as public.
- **Why:** It stays private until the app is ready to show. SnapTrade's application asks for the **app URL**, not the code, so a private repo doesn't block applying.
- **Open question:** In the deep dive they may want to read the code. Options: make it public before applying (best for my GitHub profile, and the repo history contains no secrets), or keep it private and add the reviewer as a collaborator when asked.

## D-003 — Synchronous routes, SQLAlchemy and httpx
- **What:** Route handlers are plain `def` functions. FastAPI runs them in a thread pool. DB access is synchronous SQLAlchemy 2; HTTP calls use `httpx.Client`.
- **Why:** Simpler to read and explain. Async would only help at much higher concurrency than a job-application app will see. It also lets refresh coordination use an ordinary `threading.Lock` (D-012).
- **Alternatives:** Async SQLAlchemy + `httpx.AsyncClient`.
- **Tradeoff:** Each in-flight request holds a thread (the pool defaults to 40). Fine for this scale; the webhook route is `async` only to read the raw body.

## D-004 — httpx instead of the SnapTrade SDK
- **What:** The plan said to use `snaptrade-python-sdk` for the OAuth helpers and data calls. I read the SDK source (v13.4.20) and implemented the same requests directly with httpx instead. The SDK dependency was removed.
- **Why:**
  1. The SDK's OAuth helper turns *every* HTTP error into a generic `RuntimeError("OAuth request failed with status 400: ...")`. SnapTrade's rules depend on telling `invalid_grant` (clear tokens, sign in again) apart from network/5xx errors (keep tokens, retry). With the SDK that means parsing exception strings.
  2. The SDK uses `urllib`, which `respx` can't mock. Every OAuth edge case is tested offline with `respx`.
  3. For data calls we only need two GET requests. The generated client is large, and its typed response objects are harder to explain than a dict.
- **How it stays faithful:** `app/services/oauth.py` copies the SDK's request shapes exactly: form-encoded bodies, `client_secret_basic` auth, the same parameters for exchange, refresh and revoke, and a 32-byte S256 PKCE verifier.
- **Alternatives:** Use the SDK and parse its error strings; or use Authlib's OAuth client.
- **Tradeoff:** We own about 150 lines of HTTP code. The deep-dive answer is: "I read the SDK, kept its exact wire format, and wrote it myself so I could classify errors correctly and test every failure path."

## D-005 — Connection status is readable with an OAuth token
- **What:** The dashboard reads `GET /authorizations` (connections: `disabled`, `disabled_date`, brokerage) and `GET /accounts/all` (accounts with `sync_status`).
- **Evidence:** The OAuth guide says that after sign-in apps can "use the supported read and connection endpoints to list the user's connections". The SDK's generated code for both operations lists `"oauth"` among their auth modes (`snaptrade_client/paths/authorizations/get.py`, `_auth_modes`). Both paths answer 401 (not 404) unauthenticated at `https://api.snaptrade.com`.
- **Confirmed (2026-12-06):** with a real OAuth token, both `/authorizations` and `/accounts/all` returned the Sandbox connection and its accounts, locally and on the deployed app.

## D-006 — Render free web service + Neon Postgres
- **What:** `render.yaml` defines one free Python web service in the **Ohio** region, with a `/healthz` health check. The database is Neon's free Postgres (choose AWS **us-east-2 (Ohio)** when creating it so the app and DB are close).
- **Why (from the plan):** Render's free Postgres is deleted 30 days after creation, and the application may be reviewed later than that. The filesystem is ephemeral, so no SQLite in production.
- **Migrations:** Free instances can't run Render's pre-deploy command, so the start command runs `alembic upgrade head` before starting uvicorn. It's idempotent, so running it on every start is safe.
- **Proxy:** uvicorn runs with `--proxy-headers` so it knows requests arrived over HTTPS.
- **Deployed (2026-12-06):** Render's URL got a suffix (`syncwatch-crac.onrender.com`), so `BASE_URL` was set after the first deploy, as DEPLOY.md describes. Migrations run through Neon's pooled connection without prepared-statement errors (Neon runs Postgres 18; CI uses 17).

## D-007 — How freshness is read from `/accounts/all` (plan corrected)
- **What the plan assumed:** `sync_status.holdings.last_successful_sync` and `holdings.initial_sync_completed`.
- **What the live OpenAPI spec says:** `/accounts/all` returns `ConnectionAccount` objects whose `sync_status` has `positions`, `balances` and `orders` timestamps plus `transactions.{initial_sync_completed, last_successful_sync}`. Deposit and credit accounts omit `positions`/`orders`. The account also carries `connection_id` and `masked_account_number`.
- **So:** "Holdings last synced" = the most recent of whichever of positions/balances/orders the account reports. "Initial sync finished" = `transactions.initial_sync_completed`. Account numbers are re-masked to the last 4 characters defensively.

## D-008 — Health rules
Implemented as pure functions in `app/services/health.py`, so they can be unit-tested and explained.
- **Broken:** the connection is disabled, or a `CONNECTION_BROKEN` webhook arrived *after* our last check.
- **Refinement over the plan — "most recent evidence wins":** the plan said "broken if the latest webhook is `CONNECTION_BROKEN` with no `CONNECTION_FIXED` after it". That breaks if we miss the FIXED webhook (for example while Render is asleep): the connection would show Broken forever even though the API says it's fine. Now a webhook only overrides the snapshot if it's newer than the snapshot, and a newer `CONNECTION_FIXED` overrides a "disabled" snapshot. After any connection webhook we re-read the API in the background, so the snapshot catches up quickly.
- **Stale:** not broken, but an open account's holdings are older than `STALE_AFTER_HOURS` (default **48**), or its initial sync hasn't finished / it has never synced `INITIAL_SYNC_GRACE_HOURS` (default **24**) after the connection was created.
- **Ignored:** accounts whose status is closed, archived or unavailable.
- **Broken connection → accounts show "Frozen: no new data"**, not "Up to date". Found while reviewing the UI: the sync times look recent right up until the break, which was misleading.
- **Notes, not status:** a brokerage in maintenance mode or reported as degraded adds a note but doesn't change the badge.
- **Why 48h:** SnapTrade syncs holdings once a day, so 24h would flag normal timing jitter. 48h means "at least one daily sync was missed". Kept as the default (configurable).
- **Header shows the *oldest* open-account sync** (changed after the first version). Showing the newest let one fresh account hide a stale one: a Stale card read "last synced 5 hours ago". Now it reads "2 days ago", and "never" if any open account has never synced.
- **First sync in progress** gets its own summary ("The first sync is still in progress") instead of "syncing normally".

## D-009 — "Refresh status" never calls the billed refresh endpoint
- **What:** The button re-reads `/authorizations` and `/accounts/all`. It doesn't call `POST /authorizations/{id}/refresh`.
- **Why:** That endpoint is charged on every call, is disabled on real-time plans, and isn't what the user means. They want to see the current status, not force the brokerage to sync.
- **Abuse limit:** a 60-second per-user cooldown (`REFRESH_COOLDOWN_SECONDS`).

## D-010 — Server-side sessions with hashed IDs
- The cookie holds a random 256-bit ID signed with `SESSION_SECRET` (itsdangerous). The DB stores only `SHA-256(ID)`, so a leaked database can't be replayed as live session cookies.
- `HttpOnly`; `Secure` and the `__Host-` prefix when served over HTTPS; `SameSite=Lax`. Lax rather than Strict because the redirect back from SnapTrade is a cross-site top-level navigation, and with Strict the cookie wouldn't be sent.
- A **pre-login session** is created at `/auth/login`, and the auth attempt is bound to it. A callback from a different browser is rejected (login-CSRF defence; tested).
- The session is **rotated at login** (session-fixation defence) and expires after 12 hours.
- CSRF: synchronizer token in every POST form (logout, refresh, disconnect), compared in constant time.

## D-011 — Webhook verification and the replay window
- **Signature:** HMAC-SHA256, base64, keyed with the **Commercial consumer key**. We canonicalize exactly as SnapTrade's example does (`json.dumps(payload, separators=(",", ":"), sort_keys=True)`). Because the docs don't say whether SnapTrade signs that or the raw bytes, we also accept a signature over the raw body. **Verify against a real Sandbox delivery**, and drop whichever variant doesn't match.
- **Checks, in order:** signature → `schemaVersion == "oauth_v1"` → `oauthClientId` is ours → `eventTimestamp` no more than 300s old and no more than 60s in the future → `webhookId` present (also accepting the misspelt `webookId`).
- **Idempotency:** `webhook_id` has a unique constraint. Duplicates return 200 `"duplicate"`.
- **Unknown users and untracked event types** return 200 and store nothing. A non-2xx response would make SnapTrade retry something that can never succeed.
- **Privacy:** raw `details` are never stored. Only the names of the holdings parts that failed are kept (for example `{"failed": ["positions"]}`); a test proves an account number inside an error message isn't stored.
- **Replay window: 4 hours** (`WEBHOOK_MAX_AGE_SECONDS`). Started at SnapTrade's sample value of 300 seconds; changed in the second session. SnapTrade retries a failed delivery starting 30 minutes later, then exponentially, 3 times. If retries keep the original `eventTimestamp` (unconfirmed), a 300-second window rejects every one of them. Widening is safe here because (1) `webhookId` is unique, so a delivery we stored can't be replayed, and (2) the health rules only let a webhook override the snapshot if it's *newer* than our last check, so a late or replayed old event can't flip a status (tested). Another public SnapTrade integration reached the same conclusion and chose 24 hours. Events more than 60 seconds in the future are still rejected.
- **Live (2026-12-06):** the SnapTrade Dashboard's test webhook (oauth_v1 format) was accepted by the deployed app, which confirms the consumer key and base64. A compact test body can't tell canonical JSON from raw bytes, so both variants stay until a real event decides it. The app logs which variant matched ("signature matched: raw", "canonical", or "canonical+raw" if both), so the first real delivery in Render's logs settles it.
- **Research:** a production open-source integration (Cobalt) verifies with the same sorted-key canonical JSON, which supports the main path. `scripts/check_webhook_signature.py` settles it from one captured real delivery (see docs/LIVE-TEST.md).
- **Fast acknowledgement:** the event is stored, the response is sent, and the API re-read runs as a background task, throttled to twice a minute per user.

## D-012 — Token storage, expiry and refresh coordination
- Both tokens are encrypted at rest with Fernet (AES + HMAC); the key lives only in `TOKEN_ENCRYPTION_KEY`. The raw `id_token` is never stored.
- Expiry = time received + `expires_in`; if `expires_in` is missing, assume 5 minutes. Refresh 60 seconds early.
- **Only one refresh per user at a time:** a per-user `threading.Lock` (one process) plus `SELECT ... FOR UPDATE` on the token row (Postgres, across instances). Whoever gets the lock second re-reads the row and reuses the fresh token. A test with two threads proves only one refresh reaches SnapTrade, and fails if the lock is removed.
- **Failures:** `invalid_grant` → delete the tokens, send the user to sign in again. Network/5xx → keep the tokens, show a retry message. API 401 → refresh once and retry once; a second 401 propagates without clearing tokens.

## D-013 — ID-token verification with PyJWT
- The algorithm is pinned to RS256 *before* decoding (blocks `alg: none` and HS256 key-confusion attacks). The key is the JWKS key whose `kid` matches. Required claims: `iss`, `sub`, `aud`, `exp`, `iat`, `nonce`. `iat` must be within 5 minutes (30s leeway). The nonce is compared in constant time. `email` is only treated as verified when `email_verified` is exactly `true`.
- **Multiple audiences:** if `aud` is a list with more than one entry, `azp` must equal our client ID (OIDC Core 3.1.3.7). Added in a security review. Later tightened: whenever `azp` is present, even with one audience, it must be our client ID.
- **JWKS caching:** keys are cached; an unknown `kid` triggers one refetch (key rotation), at most once a minute, so forged tokens can't make us hammer SnapTrade. The first version also throttled the very first rotation after startup; the test for key rotation caught it and it was fixed.

## D-014 — `iss` callback parameter (RFC 9207)
SnapTrade's discovery document advertises `authorization_response_iss_parameter_supported: true`. If the callback includes `iss`, it must equal `https://api.snaptrade.com`, which defends against mix-up attacks. A missing `iss` is tolerated.

## D-015 — No JavaScript, strict CSP, plain CSS, accessible colours
- Server-rendered Jinja templates with plain HTML forms; no HTMX and no JS at all. The CSP is `default-src 'self'; script-src 'self'; ... frame-ancestors 'none'`, and `img-src` allows `https:` for brokerage logos from SnapTrade's S3 bucket.
- The plan suggested Pico.css; we hand-wrote about 120 lines of CSS instead, so there's no CDN or vendored framework. It supports light and dark mode, a mobile layout (account rows get labels), a skip link and visible focus outlines.
- `form-action` is `'self'` only (tightened in a security review).
- **Contrast:** every text/background pair was measured against WCAG AA (4.5:1). Light-mode Healthy/Stale badges (4.4:1) and dark-mode primary/danger buttons (white on light colours, 2.3:1) failed and were fixed; the lowest pair is now 5.4:1.
- The look stays neutral and professional on purpose: the product's message is trust and clarity. Kept the name "SyncWatch".

## D-016 — In-memory rate limiting
- Sliding-window limits: `/auth/*` 20/min per IP, webhooks 300/min per IP, refresh 1/min per user (stored in the DB).
- The limiter keys on the **last** `X-Forwarded-For` entry (the one Render's proxy adds). The first entry is client-supplied and forgeable; that was the original code, caught while writing the Render config.
- **Limitation:** per process. Scaling to several instances would need Redis or similar. This is a documented known limitation.

## D-017 — Public demo page with fixture data
- `scripts/seed_local.py` fills the local SQLite DB with fake connections in every state and prints a session cookie, so the UI can be reviewed without SnapTrade. It refuses to run against anything but SQLite.
- **Demo mode (stretch 2) is built:** `/demo` shows fictional brokerages in every state (broken, stale, healthy, first sync, maintenance, a closed account, failed and successful connection attempts) with a clear "Demo" banner and no actions. It never touches the database or SnapTrade (tested).
- **Why:** Test apps are capped at 5 users, and a reviewer without a brokerage connection would otherwise only see "No connections yet". The landing page links to it ("See a demo first"). Brokerage names are made up so it can't be mistaken for real data.

## D-018 — Error and log hygiene
- OAuth errors surface only the error *code*, never `error_description` (it can echo request data). `TokenResponse.__repr__` hides the tokens so they can't leak into tracebacks.
- Logs record event types and webhook IDs only: no tokens, codes, emails or account numbers.
- `/docs` and `/openapi.json` are disabled; this is a website, not a public API.
- **Request logs never include query strings**, because the OAuth callback carries `code` and `state` there. uvicorn's own access log prints full URLs, so it's turned off (`--no-access-log`), and the app logs one line per request: request ID, method, path, status, duration. httpx's per-request URL logging is quieted. Each response carries `X-Request-ID` (reusing Render's when it looks sane), so a user's report can be matched to a log line.
- **Framework telemetry is off.** This FastAPI version ships OpenTelemetry hooks whose request spans record `url.query`. They're no-ops without an exporter, but setting `FASTAPI_OTEL_AUTO_CONFIGURE=true` would start exporting OAuth codes. `FastAPI(telemetry={...})` disables tracing, metrics, logs and auto-configuration explicitly (tested).

## D-019 — Disconnect semantics
- Disconnect takes the same per-user lock as refresh, so a refresh can't rotate in a new token pair halfway through.
- It revokes the **refresh** token with `token_type_hint=refresh_token`, which also kills the paired access token.
- **If revocation fails, nothing is deleted** and the page says access is still active. It never claims a disconnect that didn't happen.
- If there's no refresh token to revoke (already expired), local data is still deleted and the page says there was no active access.
- Deletion is explicit per table, because SQLite doesn't enforce foreign-key cascades by default.

## D-020 — Cold starts on Render's free tier — open
- A free service sleeps after 15 minutes idle and takes about a minute to wake. Effects: a slow first page load for a reviewer, and a webhook that arrives while asleep waits through the wake-up (still within the 300s replay window).
- **Options:** (a) accept it and document it; (b) an external ping to `/healthz` every 10–14 minutes (for example cron-job.org or an UptimeRobot free plan). One always-on service fits in the 750 free hours a month.
- **Decision:** (b) while the application is under review, so a reviewer's first impression isn't a one-minute spinner. It needs a free account with an uptime service (cron-job.org or UptimeRobot), which is a manual step. Pointing GitHub Actions at it was considered and rejected: on a private repo each run bills at least a minute, and pinging every 14 minutes (~3,100 runs a month) would exceed the 2,000 free minutes.

## D-021 — Dashboard auto-refresh after 15 minutes
- `users.last_synced_at` records the last successful read from SnapTrade. The dashboard re-reads on load only if that's older than `AUTO_REFRESH_MINUTES` (default 15) or has never happened, and shows "Checked with SnapTrade N minutes ago".
- **Why:** the first version re-read whenever the user had no stored snapshots, so a user with zero connections hit the API on *every* page load. Now the cost is at most one read per 15 minutes per user, plus webhook-triggered re-reads.

## D-022 — Optional email alerts
- **What:** "Email me when a connection breaks", a checkbox on Settings, **off by default**.
- **Rules:** sent only to an address SnapTrade marks `email_verified`; at most once per connection per 6 hours (`ALERT_COOLDOWN_HOURS`); the email names the brokerage and links to the dashboard and settings, with no account numbers or balances.
- **Triggers:** a `CONNECTION_BROKEN` webhook, *and* a sync that sees a connection we previously saw working become disabled (covers a missed webhook). A connection that's already broken the first time we see it (at sign-in) doesn't email; the user is looking at the dashboard.
- **Transport:** plain SMTP with STARTTLS (587) or implicit TLS (465), so any free provider works (Resend, Brevo, Postmark, Gmail app password). Without `SMTP_HOST` and `ALERT_FROM_EMAIL` the feature hides itself ("Email alerts aren't set up on this deployment").
- **Failure:** best-effort. An SMTP error is logged and never breaks the webhook or sync, and the cooldown isn't consumed, so the next trigger retries.
- **Why build it:** it's what turns a dashboard into a monitor, and it was the first stretch goal in my plan. It's inert until configured, so it adds no risk.

## D-023 — Plain-language timeline and 30-day outage history
- Timeline entries are turned into sentences ("Connection attempt failed: the two-factor code was wrong or expired", "Holdings sync partly failed: couldn't update positions") instead of event names and raw JSON. `CONNECTION_ATTEMPTED` results are stored from SnapTrade's documented list only; anything else is stored as `OTHER`.
- Each connection card shows "N outages in the last 30 days, broken for about X hours", worked out from stored BROKEN/FIXED events, with no scheduler or extra API calls. It only appears when there was an outage.
- **Edge cases (tested):** an open outage counts until now if the connection is broken now; if we missed the FIXED webhook it counts as an incident of unknown length; outages that started before the window are clipped to it; repeated BROKEN events are one outage.

## D-024 — Tests on SQLite and Postgres
- The suite honours `TEST_DATABASE_URL`. CI has a second job running all tests plus `alembic upgrade → check → downgrade` on a Postgres 17 service container. That matters because SQLite ignores `SELECT ... FOR UPDATE` (refresh locking) and accepts boolean defaults Postgres rejects. It caught one: Alembic autogenerated `server_default='0'` for a boolean, which Postgres refuses.
- Coverage is measured with branch coverage; CI fails under 90%.
- Verified locally against a disposable `postgres:17-alpine` Docker container, including a production-like start (migrations, then uvicorn with Render's flags and an HTTPS `BASE_URL`), which fetched SnapTrade's live discovery document.

## D-025 — Refuse to start with unsafe production config
- When `BASE_URL` is HTTPS (deployed), startup fails if `TOKEN_ENCRYPTION_KEY` is missing, `SESSION_SECRET` is under 32 characters, `DATABASE_URL` is SQLite (wiped on every Render deploy), or `BASE_URL` ends in `/` (the callback would never match). Missing SnapTrade credentials only log warnings, so the landing and demo pages still work while setting up.
- **Why:** a misconfigured deploy should fail loudly at deploy time rather than quietly lose data or lock users out later.

## D-026 — Dependabot updates as my own commits
- Merging a Dependabot PR adds a commit authored by the bot. I keep every commit in my own name, so I apply the same version bump in my own commit, and Dependabot closes its PR automatically (it did for #1 and #2).

## D-027 — Local tooling and private notes stay out of the repo
- Editor and tooling configuration (`.claude/`) and personal working notes (`vault/`) are git-ignored. The repo holds only what a reader needs: the app, its tests, and the docs in `docs/`.
- Early commits that contained the private notes were rewritten to drop them (2026-12-05). Commit messages were left unchanged.

## D-028 — Fail safe on outages and bad data
A line-by-line review found several ways a SnapTrade outage, a configuration change or unexpected
data could produce an HTTP 500. The rule applied everywhere: **external failures become a clear
message or a quiet skip, never a crash**, and nothing unexpected reaches a database column.
- A discovery outage during code exchange, refresh or revoke → "try again" (not 500).
- A changed `TOKEN_ENCRYPTION_KEY` → tokens dropped, "Please sign in again" (not 500).
- Unexpected API shapes or over-long strings → parsed defensively and clipped to column sizes.
- Over-long or odd IDs in webhooks and ID tokens → rejected or stored as null.
- `hmac.compare_digest` raises on non-ASCII `str`, so all constant-time comparisons go through `constant_time_equals` (UTF-8 bytes).
- A background re-sync never recreates data for a user who disconnected mid-sync.
The commits are in `git log`.

## D-029 — Signing keys refresh daily
The JWKS was cached until an unknown `kid` appeared, so a key SnapTrade *withdrew* (e.g. after a
compromise) stayed trusted forever. It now refreshes every 24 hours. If the refresh fails, the
cached keys stay in use, choosing availability during a SnapTrade outage over refusing all sign-ins;
24 hours bounds how long a withdrawn key could be accepted.

## D-030 — Short-lived anonymous sessions
Visiting `/auth/login` creates a pre-login session (to bind the OAuth attempt to the browser).
Those now expire after 1 hour instead of 12, and expired sessions are purged on every sign-in
attempt rather than only on successful logins, so bots hitting the sign-in button can't grow the
table indefinitely (also rate-limited to 20/min per IP).

## D-031 — Caching: immutable versioned assets, no-store pages, no gzip
- Static files are linked as `/static/<file>?v=<first 10 hex chars of SHA-256>` and served with `Cache-Control: public, max-age=31536000, immutable`. The hash changes whenever the file does, so long caching is safe and a deploy can't show stale CSS.
- HTML responses send `Cache-Control: no-store`: they can show account information and always contain a CSRF token, so no browser or proxy should keep a copy.
- **No response compression.** Compressing pages that contain a secret (the CSRF token) together with attacker-influenced content is the BREACH pattern. SyncWatch reflects almost nothing, but the pages are only a few KB, so the gain isn't worth the risk. Render's edge may still compress static files.

## D-032 — Dashboard and landing-page polish
- A summary strip of status badges opens the dashboard.
- Relative times carry the exact UTC time in a tooltip (no JavaScript, so it can't be localized without one; UTC is stated explicitly).
- Unmonitored (closed/archived) accounts are grey and excluded from the Stale count.
- The landing page shows three steps and an example card, so a visitor sees the product before signing in.

## D-033 — Disconnect needs explicit confirmation
Disconnect revokes access and permanently deletes the user's data, and used to be one click. It now
needs an "I understand this can't be undone" checkbox: `required` in the HTML (so the browser blocks
the submit) and checked on the server (so scripts and old pages can't skip it). Without it, nothing is
revoked or deleted and the page says so. A JavaScript `confirm()` dialog was rejected: the app has no
JavaScript (D-015), and a checkbox is more accessible.

## D-034 — Operational edges
- **HEAD requests:** `/` and `/healthz` accept HEAD. Uptime monitors (including UptimeRobot's free plan, the D-020 recommendation) probe with HEAD, and FastAPI's default 405 would read as downtime.
- **Friendly 500s:** unexpected exceptions render the normal error page; the traceback goes to the logs only. `/webhooks/*` returns a JSON 500 so SnapTrade retries.
- **Random test order:** `pytest-randomly` shuffles the suite on every run (the seed is printed), so tests can't quietly depend on each other. Third-party deprecation warnings are filtered by exact message; `SyntaxWarning` is an error.

## D-035 — Webhook events kept for 90 days
Events were stored until the user disconnected. Now each sync deletes that user's events older than
`EVENT_RETENTION_DAYS` (default 90, minimum 31 because the outage history looks back 30 days).
Why: storing less is the privacy default, and Neon's free tier is 0.5 GB. Deleting during the sync
avoids needing a scheduler on Render's free plan. The privacy page states the 90 days.

## D-036 — Abandoned accounts deleted after 30 days
A user whose tokens are gone (expired, revoked in the SnapTrade Dashboard, or `invalid_grant`) can't
be monitored any more, but their email and snapshots would otherwise stay forever. Such users are
deleted 30 days after their last sign-in. Users who still have working tokens are kept however long
it's been, because SyncWatch keeps monitoring them (webhooks, alerts).
- **When:** during the housekeeping that runs on every `/auth/login`, at most 50 users per request, since Render's free tier has no scheduler.
- **Where:** `app/services/retention.py`, which also now owns `delete_user_data` (shared with Disconnect).
- Stated on the privacy page.

## D-037 — 30-day history strip (support-ticket details cut)
- **Support details (cut 2026-12-15):** I removed them to keep the app focused, as SnapTrade asked; the status, times and fix-it link on each card already answer what a ticket needs. What they were: each connection card had a collapsed "Details for a support ticket" block: brokerage, connection ID, status, exact UTC times and per-account sync state, selectable in one click. It targets the vague "my balance is wrong" tickets from the problem statement. Only masked account numbers; nothing a support agent couldn't already see.
- **History strip:** 30 cells, one per day, red where the connection was broken at any point that day. Built from the stored BROKEN/FIXED events (the same data as the outage summary), rendered with plain HTML/CSS: no chart library, no JavaScript, and a text alternative ("Last 30 days: 2 days with an outage") for screen readers. An outage with a missed FIXED webhook counts on the day it started only.
- This was the third stretch goal in my plan ("health history chart"), reduced to what the data honestly supports.

## D-038 — Overlapping work on one user, and SnapTrade being slow
Found in code review on 2026-12-05; each fix has a test that failed before it.
- **One sync write per user at a time.** A page-load sync and a webhook re-sync can overlap. Both used to insert the same new connection (unique constraint, a 500 on the dashboard). The write is now serialized per user; the SnapTrade calls still run in parallel, so a page never waits on another sync's network calls.
- **Disconnect vs a sync.** The sync locks the user row while it writes (`FOR UPDATE`, which also covers several instances on Postgres); Disconnect deletes under the same per-user lock; deleting a user locks the user row first, the same order as a sync, so they can't deadlock. Before, a disconnect mid-write failed the sync (foreign-key violation) or left orphan rows on SQLite.
- **Back-off after a failed sync.** When SnapTrade is down or slow, a page-load sync can take ~40 s (two calls with 20 s timeouts) and nothing recorded the failure, so every page load tried again. After a failure (page load, sign-in or "Refresh status") the dashboard shows the saved snapshot with a warning for 2 minutes. "Refresh status" itself still tries straight away (it has its own 1-minute cooldown).
- **Process-local locks** (like the token-refresh lock, D-012): right for one instance on Render's free tier. With several instances, the row locks above still hold on Postgres; the back-off would simply be per instance.
- **Token responses that omit fields** (RFC 6749 allows it): a refresh without `scope` keeps the granted scope; a refresh without a new `refresh_token` keeps the old one (if it was in fact invalidated, the next refresh gets `invalid_grant` and asks for sign-in, as before). A new sign-in never keeps an old grant's refresh token.

## D-039 — `/healthz` doesn't touch the database
Render health-checks every running web service every few seconds (not configurable), and `/healthz`
ran `SELECT 1`. That would keep Neon's free compute awake around the clock: Neon only scales to zero
after 5 idle minutes, and the free plan has 100 CU-hours a month, so at the smallest size (0.25 CU)
it would run out around day 16 and Neon would suspend the database until the next month, possibly
in the middle of SnapTrade's review. It would also make Render restart a healthy process during a
database outage, which can't help.
- `/healthz`: liveness only (GET/HEAD, version). Render's health check and the uptime monitor (D-020) use it.
- `/healthz/db`: also checks the database; for a manual check after a deploy.
- Idle pooled connections don't keep Neon awake (only open transactions do, per Neon's compute-lifecycle docs); `pool_pre_ping` reconnects after a suspend.
- Neon now wakes only for real traffic. Check the CU-hours used in Neon's console a week after deploying.

## D-040 — Written threat model, security policy and secret scanning
The controls already existed, but a reviewer had to piece them together from the README, this log and the tests.
- **[THREAT-MODEL.md](THREAT-MODEL.md):** assets, trust boundaries and threats (tagged with STRIDE), each mapped to its control and the test that fails without it, plus the risks I accept and why.
- **[SECURITY.md](../SECURITY.md):** how to report a vulnerability privately (GitHub's private reporting), and what's in scope.
- **Secret scanning:** gitleaks runs in CI on every push and pull request. A first full scan on 2026-12-05 (131 commits on all branches, plus the current files) found no leaks.
- **Not added:** a separate bandit step. Ruff already runs the same rules (flake8-bandit, `S`) on every commit, so it would only duplicate them.
