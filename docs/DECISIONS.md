# Decisions

Every meaningful choice in SyncWatch, with the reasoning, the alternatives and the tradeoff.
Entries marked **NEEDS VIVIAN** are calls Claude made overnight on 2026-12-05 that Vivian should
confirm or reverse (they're also listed in [vault/QUESTIONS.md](../vault/QUESTIONS.md)).

| # | Decision | Status |
|---|---|---|
| D-001 | Python 3.13, managed by uv | Made |
| D-002 | Private GitHub repo (plan said public) | **NEEDS VIVIAN** |
| D-003 | Synchronous FastAPI routes, SQLAlchemy and httpx | Made |
| D-004 | Call SnapTrade with httpx, not the SnapTrade SDK | **NEEDS VIVIAN** |
| D-005 | Connection status *is* readable with an OAuth token | Verified in SDK; confirm live |
| D-006 | Render free web service + Neon Postgres, Ohio region | Made (from plan) |
| D-007 | How sync freshness is read from `/accounts/all` | Made (plan corrected) |
| D-008 | Health rules | Made; thresholds **NEEDS VIVIAN** |
| D-009 | "Refresh status" only re-reads; never calls the billed refresh endpoint | Made |
| D-010 | Server-side sessions with hashed IDs | Made |
| D-011 | Webhook verification details and the replay window | Made; verify live |
| D-012 | Token storage, expiry and refresh coordination | Made |
| D-013 | ID-token verification with PyJWT | Made |
| D-014 | Check the `iss` callback parameter (RFC 9207) | Made |
| D-015 | No JavaScript, strict CSP, plain CSS | Made; look **NEEDS VIVIAN** |
| D-016 | In-memory rate limiting | Made |
| D-017 | Local seed script now; demo mode only if Vivian agrees | **NEEDS VIVIAN** |
| D-018 | Error and log hygiene | Made |
| D-019 | Disconnect semantics | Made |
| D-020 | Cold starts on Render's free tier | **NEEDS VIVIAN** |

---

## D-001 — Python 3.13, managed by uv
- **What:** The project uses Python 3.13 installed by `uv` (`uv python install 3.13`). Dependencies are pinned in `uv.lock`; `.python-version` tells uv and Render which Python to use.
- **Why:** Vivian's machine had no Python, but `uv` was already installed. uv installs Python per user without touching system settings, and one tool covers Python, virtualenvs, locking and running commands. 3.13 is current and fully supported by FastAPI, SQLAlchemy, PyJWT and cryptography.
- **Alternatives:** python.org installer + pip/venv (more steps, no lock file); Poetry (slower, another tool).
- **Tradeoff:** Reviewers need uv to run it locally. The README gives the one-line install.

## D-002 — Private GitHub repo — NEEDS VIVIAN
- **What:** Code lives in the private repo `snider967/syncwatch`, as Vivian asked on 2026-12-05. The plan originally said public.
- **Why:** Vivian's instruction. SnapTrade's application asks for the **app URL**, not the code, so a private repo doesn't block applying.
- **Open question:** In the deep dive they may want to read the code. Options: make it public before applying (best for her GitHub profile, and the repo history contains no secrets), or keep it private and add the reviewer as a collaborator when asked.

## D-003 — Synchronous routes, SQLAlchemy and httpx
- **What:** Route handlers are plain `def` functions. FastAPI runs them in a thread pool. DB access is synchronous SQLAlchemy 2; HTTP calls use `httpx.Client`.
- **Why:** Simpler to read and explain. Async would only help at much higher concurrency than a job-application app will see. It also lets refresh coordination use an ordinary `threading.Lock` (D-012).
- **Alternatives:** Async SQLAlchemy + `httpx.AsyncClient`.
- **Tradeoff:** Each in-flight request holds a thread (the pool defaults to 40). Fine for this scale; the webhook route is `async` only to read the raw body.

## D-004 — httpx instead of the SnapTrade SDK — NEEDS VIVIAN
- **What:** The plan said to use `snaptrade-python-sdk` for the OAuth helpers and data calls. Claude read the SDK source (v13.4.20) and implemented the same requests directly with httpx instead. The SDK dependency was removed.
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
- **Still to do:** Confirm with a real token in the first live test (see the vault handoff). If `/authorizations` were refused, the fallback is health from account sync times + webhooks only.

## D-006 — Render free web service + Neon Postgres
- **What:** `render.yaml` defines one free Python web service in the **Ohio** region, with a `/healthz` health check. The database is Neon's free Postgres (choose AWS **us-east-2 (Ohio)** when creating it so the app and DB are close).
- **Why (from the plan):** Render's free Postgres is deleted 30 days after creation, and the application may be reviewed later than that. The filesystem is ephemeral, so no SQLite in production.
- **Migrations:** Free instances can't run Render's pre-deploy command, so the start command runs `alembic upgrade head` before starting uvicorn. It's idempotent, so running it on every start is safe.
- **Proxy:** uvicorn runs with `--proxy-headers` so it knows requests arrived over HTTPS.

## D-007 — How freshness is read from `/accounts/all` (plan corrected)
- **What the plan assumed:** `sync_status.holdings.last_successful_sync` and `holdings.initial_sync_completed`.
- **What the live OpenAPI spec says:** `/accounts/all` returns `ConnectionAccount` objects whose `sync_status` has `positions`, `balances` and `orders` timestamps plus `transactions.{initial_sync_completed, last_successful_sync}`. Deposit and credit accounts omit `positions`/`orders`. The account also carries `connection_id` and `masked_account_number`.
- **So:** "Holdings last synced" = the most recent of whichever of positions/balances/orders the account reports. "Initial sync finished" = `transactions.initial_sync_completed`. Account numbers are re-masked to the last 4 characters defensively.

## D-008 — Health rules (thresholds NEEDS VIVIAN)
Implemented as pure functions in `app/services/health.py`, so they can be unit-tested and explained.
- **Broken:** the connection is disabled, or a `CONNECTION_BROKEN` webhook arrived *after* our last check.
- **Refinement over the plan — "most recent evidence wins":** the plan said "broken if the latest webhook is `CONNECTION_BROKEN` with no `CONNECTION_FIXED` after it". That breaks if we miss the FIXED webhook (for example while Render is asleep): the connection would show Broken forever even though the API says it's fine. Now a webhook only overrides the snapshot if it's newer than the snapshot, and a newer `CONNECTION_FIXED` overrides a "disabled" snapshot. After any connection webhook we re-read the API in the background, so the snapshot catches up quickly.
- **Stale:** not broken, but an open account's holdings are older than `STALE_AFTER_HOURS` (default **48**), or its initial sync hasn't finished / it has never synced `INITIAL_SYNC_GRACE_HOURS` (default **24**) after the connection was created.
- **Ignored:** accounts whose status is closed, archived or unavailable.
- **Broken connection → accounts show "Frozen: no new data"**, not "Up to date". Found while reviewing the UI: the sync times look recent right up until the break, which was misleading.
- **Notes, not status:** a brokerage in maintenance mode or reported as degraded adds a note but doesn't change the badge.
- **Why 48h:** SnapTrade syncs holdings once a day, so 24h would flag normal timing jitter. 48h means "at least one daily sync was missed".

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

## D-011 — Webhook verification (verify live)
- **Signature:** HMAC-SHA256, base64, keyed with the **Commercial consumer key**. We canonicalize exactly as SnapTrade's example does (`json.dumps(payload, separators=(",", ":"), sort_keys=True)`). Because the docs don't say whether SnapTrade signs that or the raw bytes, we also accept a signature over the raw body. **Verify against a real Sandbox delivery**, and drop whichever variant doesn't match.
- **Checks, in order:** signature → `schemaVersion == "oauth_v1"` → `oauthClientId` is ours → `eventTimestamp` no more than 300s old and no more than 60s in the future → `webhookId` present (also accepting the misspelt `webookId`).
- **Idempotency:** `webhook_id` has a unique constraint. Duplicates return 200 `"duplicate"`.
- **Unknown users and untracked event types** return 200 and store nothing. A non-2xx response would make SnapTrade retry something that can never succeed.
- **Privacy:** raw `details` are never stored. Only the names of the holdings parts that failed are kept (for example `{"failed": ["positions"]}`); a test proves an account number inside an error message isn't stored.
- **Replay window vs retries (deep-dive material):** SnapTrade retries failed deliveries starting 30 minutes later, but each retry carries the original `eventTimestamp`, so the 300s window rejects all retries. Render's cold start (~1 minute) fits inside 300s, so the first delivery usually works even when the service is asleep. If a webhook is lost, the dashboard still re-reads the API on refresh; only the timeline entry is missed. Widening the window would accept retries, and the `webhookId` uniqueness already blocks replaying a delivery we stored. The window still protects against replaying a captured delivery we *never* stored. Kept at 300s per SnapTrade's guidance (**NEEDS VIVIAN** if she'd rather widen it).
- **Fast acknowledgement:** the event is stored, the response is sent, and the API re-read runs as a background task, throttled to twice a minute per user.

## D-012 — Token storage, expiry and refresh coordination
- Both tokens are encrypted at rest with Fernet (AES + HMAC); the key lives only in `TOKEN_ENCRYPTION_KEY`. The raw `id_token` is never stored.
- Expiry = time received + `expires_in`; if `expires_in` is missing, assume 5 minutes. Refresh 60 seconds early.
- **Only one refresh per user at a time:** a per-user `threading.Lock` (one process) plus `SELECT ... FOR UPDATE` on the token row (Postgres, across instances). Whoever gets the lock second re-reads the row and reuses the fresh token. A test with two threads proves only one refresh reaches SnapTrade, and fails if the lock is removed.
- **Failures:** `invalid_grant` → delete the tokens, send the user to sign in again. Network/5xx → keep the tokens, show a retry message. API 401 → refresh once and retry once; a second 401 propagates without clearing tokens.

## D-013 — ID-token verification with PyJWT
- The algorithm is pinned to RS256 *before* decoding (blocks `alg: none` and HS256 key-confusion attacks). The key is the JWKS key whose `kid` matches. Required claims: `iss`, `sub`, `aud`, `exp`, `iat`, `nonce`. `iat` must be within 5 minutes (30s leeway). The nonce is compared in constant time. `email` is only treated as verified when `email_verified` is exactly `true`.
- **JWKS caching:** keys are cached; an unknown `kid` triggers one refetch (key rotation), at most once a minute, so forged tokens can't make us hammer SnapTrade. The first version also throttled the very first rotation after startup; the test for key rotation caught it and it was fixed.

## D-014 — `iss` callback parameter (RFC 9207)
SnapTrade's discovery document advertises `authorization_response_iss_parameter_supported: true`. If the callback includes `iss`, it must equal `https://api.snaptrade.com`, which defends against mix-up attacks. A missing `iss` is tolerated.

## D-015 — No JavaScript, strict CSP, plain CSS (look NEEDS VIVIAN)
- Server-rendered Jinja templates with plain HTML forms; no HTMX and no JS at all. The CSP is `default-src 'self'; script-src 'self'; ... frame-ancestors 'none'`, and `img-src` allows `https:` for brokerage logos from SnapTrade's S3 bucket.
- The plan suggested Pico.css; we hand-wrote about 120 lines of CSS instead, so there's no CDN or vendored framework. It supports light and dark mode, a mobile layout (account rows get labels), a skip link and visible focus outlines.
- The visual style is a neutral placeholder. Vivian decides the final look.

## D-016 — In-memory rate limiting
- Sliding-window limits: `/auth/*` 20/min per IP, webhooks 300/min per IP, refresh 1/min per user (stored in the DB).
- The limiter keys on the **last** `X-Forwarded-For` entry (the one Render's proxy adds). The first entry is client-supplied and forgeable; that was the original code, caught while writing the Render config.
- **Limitation:** per process. Scaling to several instances would need Redis or similar. This is a documented known limitation.

## D-017 — Local seed script; demo mode needs Vivian (NEEDS VIVIAN)
- `scripts/seed_local.py` fills the local SQLite DB with fake connections in every state and prints a session cookie, so the UI can be reviewed without SnapTrade. It refuses to run against anything but SQLite.
- **Demo mode (stretch 2)** isn't built. Recommendation: build it before applying. Test apps are capped at 5 users, and a reviewer without a brokerage connection would only ever see the empty state.

## D-018 — Error and log hygiene
- OAuth errors surface only the error *code*, never `error_description` (it can echo request data). `TokenResponse.__repr__` hides the tokens so they can't leak into tracebacks.
- Logs record event types and webhook IDs only: no tokens, codes, emails or account numbers.
- `/docs` and `/openapi.json` are disabled; this is a website, not a public API.

## D-019 — Disconnect semantics
- Disconnect takes the same per-user lock as refresh, so a refresh can't rotate in a new token pair halfway through.
- It revokes the **refresh** token with `token_type_hint=refresh_token`, which also kills the paired access token.
- **If revocation fails, nothing is deleted** and the page says access is still active. It never claims a disconnect that didn't happen.
- If there's no refresh token to revoke (already expired), local data is still deleted and the page says there was no active access.
- Deletion is explicit per table, because SQLite doesn't enforce foreign-key cascades by default.

## D-020 — Cold starts on Render's free tier (NEEDS VIVIAN)
- A free service sleeps after 15 minutes idle and takes about a minute to wake. Effects: a slow first page load for a reviewer, and a webhook that arrives while asleep waits through the wake-up (still within the 300s replay window).
- **Options:** (a) accept it and document it; (b) an external ping to `/healthz` every 10–14 minutes (for example cron-job.org or an UptimeRobot free plan). One always-on service fits in the 750 free hours a month.
- **Recommendation:** (b) while the application is under review, so a reviewer's first impression isn't a one-minute spinner.
