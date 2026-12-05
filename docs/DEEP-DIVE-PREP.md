# Deep-dive prep

Likely questions from SnapTrade's review, with **draft** answers Claude wrote on 2026-12-05.
**Rewrite every answer in your own words**, then practise saying them out loud. Each answer
points to the code so you can open it while you rehearse.

---

## Product

**Why this problem?**
Draft: At Introhive I spent three years as Tier 3 support on sync failures between our platform
and Salesforce/Dynamics. The hardest tickets weren't errors; they were silent staleness: the
integration stopped, but the UI still showed old data, and nobody knew until a customer noticed.
SnapTrade's docs say a disabled connection keeps returning its last cached state, so the same
failure exists here. SyncWatch makes it visible to the person who can fix it.

**Who's the user?**
Draft: A SnapTrade Personal user with brokerage connections they rely on. A secondary user is a
support or developer person who wants a clear view of connection health.

**Why can't it fix the connection?**
Draft: With OAuth, connections belong to the Personal user and are managed in the SnapTrade
Dashboard. The API even returns 403 if an OAuth app tries to delete a personal connection. So the
best experience is to explain what's wrong and link straight to where they can fix it.

**How did you choose the health thresholds?**
Draft: SnapTrade syncs holdings once a day, so 24 hours would flag normal timing jitter. 48 hours
means at least one daily sync was missed. New connections get a 24-hour grace period, because the
initial sync can take a while. Both are configuration values. → `app/services/health.py`, D-008.

**What would you measure?**
Draft: Time to detect a broken connection (break → user sees Broken), how many broken connections
get fixed after a user visits, and webhook delivery success. I'd also track false "Stale"
alerts to tune the threshold.

## OAuth and security

**Walk me through sign-in.**
Draft: `/auth/login` creates a pre-login session, generates state, a PKCE verifier and a nonce,
stores them (bound to that session, 10-minute expiry) and redirects to SnapTrade's authorize
endpoint from discovery. On `/auth/callback` I first consume the state atomically with a single
UPDATE, even for error callbacks, then check the `iss` parameter, exchange the code with the
verifier using HTTP Basic client auth, verify the ID token, upsert the user by `sub`, store
encrypted tokens, rotate the session and redirect to the dashboard. → `app/routes/auth.py`.

**Why PKCE if you're a confidential client with a secret?**
Draft: SnapTrade requires it, and it protects against a different attack. The client secret
proves *which app* is exchanging the code. PKCE proves it's the *same party that started this
login*, so an intercepted authorization code is useless without the verifier, which never left
the server.

**Why state *and* nonce?**
Draft: State protects the callback (CSRF: an attacker can't make your browser finish *their*
login). The nonce is inside the signed ID token, so it binds that token to this specific attempt
and stops an old or stolen ID token from being replayed.

**How do you verify the ID token?**
Draft: PyJWT with the algorithm pinned to RS256 before decoding, so a token can't pick `none` or
HS256. The key comes from SnapTrade's JWKS by `kid`; an unknown `kid` triggers one refetch for key
rotation, throttled to once a minute. Then `iss`, `aud` = my client ID, `exp`, `iat` within 5
minutes, and the nonce, compared in constant time. → `app/services/id_token.py`.

**How do you prevent refresh-token races?**
Draft: SnapTrade rotates refresh tokens and kills the old one. If two requests refreshed at once,
one would send a dead token, get `invalid_grant`, and log the user out. I hold a per-user lock
(and `SELECT ... FOR UPDATE` in Postgres for multiple instances). Whoever gets it second re-reads
the row and reuses the new token. A test runs two threads and asserts SnapTrade saw exactly one
refresh. → `app/services/tokens.py`, `tests/test_tokens.py`.

**What happens on a 401 from the API?**
Draft: Refresh once and retry once. If it's still 401, I surface the error but don't clear tokens,
because a transient failure shouldn't log someone out. `invalid_grant` on refresh is different:
those tokens can never work again, so I delete them and ask the user to sign in.

**Why did you skip the SnapTrade SDK?** (D-004)
Draft: I read its source and kept its exact wire format, but its OAuth helper turns every HTTP
error into the same RuntimeError. My refresh logic depends on telling `invalid_grant` from a
network blip. Writing the calls with httpx also let me test every failure path offline.

**How are tokens stored?**
Draft: Both tokens are encrypted with Fernet, using a key that lives only in an environment
variable. The raw ID token is never stored. Sessions store only a SHA-256 of the session ID, so
a DB leak doesn't hand out live sessions.

## Webhooks

**Why does the consumer key sign webhooks, not the client secret?**
Draft: SnapTrade signs all webhooks for a customer with that customer's consumer key. OAuth apps
belong to a Commercial customer and share its webhook URL and key. The client secret identifies
the OAuth app to the token endpoint; it's a different credential with a different job.

**How do you handle duplicates and replays?**
Draft: `webhookId` has a unique constraint, so a duplicate is acknowledged and ignored. Events
older than 300 seconds are rejected as possible replays, and I also check `oauthClientId` matches
my app.

**What happens if a webhook arrives while Render is asleep?**
Draft: The request waits while the service wakes (about a minute), which is inside the 300-second
window, so it's usually processed. SnapTrade's retries start 30 minutes later with the original
timestamp, so they'd be rejected. That's a deliberate tradeoff (D-011). The dashboard also re-reads
the API, so a missed webhook only loses a timeline entry, not the current status.

**Why respond 200 to unknown users?**
Draft: Retrying can never make an unknown user known. A non-2xx would just trigger pointless
retries from SnapTrade.

## Architecture and scaling

**Why sync code instead of async?**
Draft: Simpler to read and explain at this scale. FastAPI runs sync handlers in a thread pool,
and it lets me use a normal lock for refresh coordination. (D-003)

**How would you scale past one instance?**
Draft: Three changes: (1) the in-memory rate limiter moves to Redis; (2) the refresh lock already
uses `SELECT ... FOR UPDATE`, which works across instances on Postgres; (3) webhook follow-up
work moves from FastAPI background tasks to a queue, so it survives restarts and can be retried.

**Why Neon instead of Render's Postgres?**
Draft: Render's free Postgres is deleted 30 days after creation, and reviews can take longer than
that. (D-006)

**What would you improve next?**
Draft: Demo mode for reviewers, email alerts on broken connections, a 30-day health history, and
measuring time-to-detect.

## Process

**How did you use AI?**
Draft (be honest and specific): I planned the product and scope with Claude, then had Claude
Code build it against a written plan with ground rules: log every decision, explain non-obvious
code, test every OAuth edge case. I reviewed every decision in DECISIONS.md, changed or approved
the open ones, and can explain each file. _(Update this with what you actually changed.)_

**What was hardest?**
_(Your answer, after you've done the live test with the Sandbox brokerage.)_
