# SnapTrade Application Project — Plan & Handoff for Claude Code

_Prepared 2026-12-04 (planning session in claude.ai). Owner: Vivian Snider._

---

## 0. How to use this file (for Vivian)

1. Make an empty folder, e.g. `~/code/syncwatch`, and put this file in it as `PLAN.md`.
2. Open Claude Code in that folder and paste this:

> Read PLAN.md in full. It's the plan and handoff for an app I'm building as my job application to SnapTrade. Follow its ground rules (section 2), set up the markdown vault, then start Phase 1. Before writing any code, check my prerequisites in section 5 with me and verify the "check in the docs" items in section 6 against SnapTrade's live documentation. Explain your decisions as you go: I'll have to defend every one of them in a technical interview.

3. Do the manual prerequisites in section 5 first (about 30 minutes). Claude Code can't do those for you.

---

## 1. Context: why this exists

- **Company:** SnapTrade, a Fredericton fintech backed by Y Combinator. Its unified API connects apps to retail brokerage accounts.
- **Role:** Product Engineer. Two more roles to fill next quarter, per CEO Brendan Wood on LinkedIn, 2026-12-04. Brendan isn't the hiring manager.
- **The application is a build.** You create a free Commercial account, build a focused OAuth app on SnapTrade's API (AI tools allowed), host it publicly (a free plan is fine), then apply by signing in with SnapTrade on the careers page, selecting the project and sharing the app URL.
  - Careers page: https://careers.snaptrade.com/product-engineer
  - OAuth guide: https://docs.snaptrade.com/docs/oauth-apps (Markdown: append `.md`)
  - Docs index for AI agents: https://docs.snaptrade.com/llms.txt and https://docs.snaptrade.com/llms-full.txt
  - OpenAPI spec: https://docs.snaptrade.com/openapi.yaml
  - Webhooks: https://docs.snaptrade.com/docs/webhooks.md
- **What's evaluated:** how you choose the problem, shape the experience and get it working. A possible fit leads to a **deep dive** covering your choices, how the app works internally and what you'd improve. You must be able to explain and defend everything, even the parts AI wrote.
- **Why this idea fits Vivian:** she spent three years as a Tier 3 analyst at Introhive diagnosing sync and API failures between a SaaS platform and Salesforce/Dynamics. A tool that makes brokerage-connection health visible connects that experience directly to SnapTrade's core problem: reliable, secure integrations. Her Master of Applied Cybersecurity should show in how carefully the OAuth flow, tokens and webhooks are handled.

---

## 2. Ground rules for Claude Code

1. **Vivian must understand everything.** Explain non-obvious code briefly. Log every meaningful decision in `docs/DECISIONS.md` (what, why, alternatives, tradeoff). Prefer simple, readable code over clever code.
2. **Small, focused scope.** SnapTrade explicitly asks for a focused project. Finish the MVP (section 4) before any stretch goal, and ask Vivian before adding scope.
3. **Git authorship:** every commit must be authored by Vivian so it counts on her GitHub contribution graph. Before the first commit, check that `git config user.name` / `user.email` match her GitHub account (github.com/snider967; ask her to confirm the email). A `Co-Authored-By: Claude` trailer is fine, but Vivian must be the author. Use small, meaningful commits with conventional messages.
4. **Never commit secrets.** Use a `.env` (gitignored) and a `.env.example` with placeholder values. Run a secret check before the first push.
5. **Repo:** public GitHub repo under `snider967`. Ask Vivian before creating it or pushing.
6. **Markdown vault (Vivian's standing preference):** keep `vault/` in the repo with `README.md` (project overview, links, status), `handoffs/YYYY-MM-DD.md` session notes and links between notes. At the start of every session, read `vault/README.md` and the latest handoff. "Handoff" = write a session note. "Full handoff" = session over: write a thorough note, update the README, check links and timestamp stale info.
7. **Verify before assuming.** SnapTrade's docs leave some details out (section 6). Read the live docs, the discovery document and the OpenAPI spec rather than guessing endpoint paths or field names.
8. **Ask, don't guess, on Vivian's calls:** app name, visual style, anything that costs money, anything public-facing.

---

## 3. The product: "SyncWatch" (working name; Vivian may rename it)

**One-liner:** Sign in with SnapTrade and instantly see whether each of your brokerage connections is healthy, stale or broken, when it last synced, and what to do about it. Get notified when something breaks.

**The problem:** when a brokerage connection silently breaks (an expired token or a failed handshake), apps keep showing the last cached data. Users don't know their numbers are stale, and support teams get vague "my balance is wrong" tickets. SnapTrade's own docs note that a disabled connection keeps returning its last cached state.

**User:** a SnapTrade Personal user with one or more brokerage connections. (Secondary audience: a developer or support person who wants to see connection health clearly.)

### Core experience
1. Landing page: what it does, a "Sign in with SnapTrade" button and a short note on the read-only access requested.
2. OAuth consent at SnapTrade (scopes: `openid email read webhook`).
3. **Health dashboard:**
   - One card per **connection** (brokerage name and logo if available): status badge **Healthy / Stale / Broken**, "last successful sync" in plain language ("3 hours ago"), and the date it was disabled, if any.
   - Under each connection, its **accounts** (masked number, type), each with holdings and transactions sync freshness and whether the initial sync finished.
   - For Broken or Stale: a plain-language explanation and next step. The app **can't repair connections itself**, because connections are owned by the Personal user, so it links the user to the SnapTrade Dashboard to reconnect.
   - "Refresh status" button (re-reads from the API, rate-limited).
4. **Event timeline:** a per-user history built from webhooks (`CONNECTION_BROKEN`, `CONNECTION_FIXED`, `CONNECTION_UPDATED`, `CONNECTION_DELETED`, `NEW_ACCOUNT_AVAILABLE`, `ACCOUNT_REMOVED`, `ACCOUNT_HOLDINGS_UPDATED`, including any failures listed in `details`). This is what makes it a monitor rather than a snapshot.
5. **Settings:** "Disconnect" (revokes the refresh token), which also deletes all stored data for that user.

### Health rules (start simple; record them in DECISIONS.md)
- **Broken:** the connection is disabled, or the latest webhook for it is `CONNECTION_BROKEN` with no `CONNECTION_FIXED` after it.
- **Stale:** not broken, but the last successful holdings sync is older than 48 hours (a config value), or the initial sync hasn't finished after N hours.
- **Healthy:** everything else.

---

## 4. Scope

### MVP (must ship)
- OAuth 2.0 + OIDC sign-in done properly (PKCE S256, state, nonce, ID-token verification).
- Encrypted token storage, refresh handling, revocation.
- Health dashboard (connections → accounts → status, with a fix link).
- Signed, replay-protected, idempotent webhook receiver feeding the event timeline.
- Disconnect + delete my data.
- Deployed on Render with a public HTTPS URL.
- README written for a reviewer, plus CI.

### Stretch (only after the MVP; ask Vivian)
1. Email alert on `CONNECTION_BROKEN` (e.g. a free transactional email tier).
2. A "demo mode" page with clearly labelled fixture data, so reviewers can see every state (healthy/stale/broken) without connecting accounts. Useful because test apps are limited to 5 users.
3. Health history chart (uptime % per connection over 30 days).
4. Status explanations mapped from `CONNECTION_ATTEMPTED` results.

### Explicitly out of scope
Trading (`trade` scope), creating SnapTrade users with API keys (that's the non-OAuth model), portfolio analytics, mobile apps.

---

## 5. Prerequisites (Vivian, manual)

- [ ] **SnapTrade Commercial account** at https://dashboard.snaptrade.com (free for testing). OAuth apps require an eligible Commercial Pay-as-you-go account with OAuth app registration enabled. If the OAuth Apps option is missing, email jobs@snaptrade.com or support.
- [ ] **Register a Test OAuth app** in the Dashboard → OAuth Apps. Add callback URLs:
  - `http://localhost:8000/auth/callback` (local)
  - `https://<your-render-service>.onrender.com/auth/callback` (add once Render gives you the URL)
  - Matching is exact (scheme, host, port, path, trailing slash), there's a maximum of 10, and production URLs must be HTTPS.
- [ ] **Copy the `client_id` and `client_secret` immediately.** The secret is shown only once (you can rotate it if lost). Store both in a password manager.
- [ ] **Find your Commercial consumer key** (needed to verify webhook signatures; it's not the OAuth client secret).
- [ ] **Webhooks:** later, set the listener URL in the Dashboard's Webhooks section (`https://<render-url>/webhooks/snaptrade`; for local testing use an HTTPS tunnel such as ngrok or cloudflared).
- [ ] **Test user:** a SnapTrade Personal workspace with at least one brokerage connection. The SnapTrade Sandbox brokerage is ideal.
- [ ] **Accounts:** GitHub (snider967), Render (free), Neon (free Postgres; see the hosting notes below).
- [ ] Python 3.12+, git, Claude Code installed.

**Test-app limits to know:** one Test app and one Production app per developer account; Test apps are capped at **5 users**; Production needs SnapTrade's Production Access approval. Reviewers signing in will count toward the 5, so keep your own test sign-ins few and consider stretch item 2 (demo mode).

---

## 6. Technical design

### Stack
| Layer | Choice | Why |
|---|---|---|
| Web | **FastAPI** + Uvicorn | Vivian's strongest language; async; clean |
| Views | Jinja2 templates + a little HTMX, simple CSS (Pico.css or hand-rolled) | No SPA build step; server-rendered keeps tokens on the server |
| SnapTrade | Official `snaptrade-python-sdk` (OAuth helpers + OAuth auth factory) | Use the SDK's tested PKCE/exchange/refresh/revoke instead of hand-rolling |
| ID token | `PyJWT[crypto]` (or `authlib`) with a JWKS client | RS256 verification against SnapTrade's JWKS |
| DB | SQLAlchemy 2 + Alembic; SQLite locally, **Neon Postgres** in production | Render's free Postgres expires after 30 days (see below) |
| Crypto | `cryptography` Fernet for refresh tokens at rest | Encryption key lives in an env var, never in the DB |
| HTTP | `httpx` | Discovery/JWKS fetches |
| Tests | `pytest`, `respx`/mocks for SnapTrade | Test OAuth edge cases offline |
| Quality | `ruff` (lint + format), `mypy` (light) | Plus GitHub Actions CI on every push |
| Deploy | Render web service via `render.yaml` blueprint | Free and on SnapTrade's suggested list |

### Hosting realities (Render free tier) — put these in DECISIONS.md, good deep-dive material
- A free web service **spins down after 15 minutes without traffic**, and waking takes **about a minute**. That means a slow first load, and webhook deliveries may arrive while it's asleep. Options: accept it (and document it), or keep it awake with a scheduled ping. A single always-on service fits within the **750 free instance hours per month**. Decide with Vivian.
- The **filesystem is ephemeral** (lost on redeploy, restart or spin-down), so no SQLite in production.
- **Free Render Postgres expires 30 days after creation** (then a 14-day grace period before deletion). The application may be reviewed weeks later, so use **Neon's free Postgres** (or Supabase) instead.

### OAuth flow (from SnapTrade's OAuth guide; follow it exactly)
- **Confidential client:** the client secret and refresh tokens stay on the backend only, never in browser JS.
- **Discovery:** `https://api.snaptrade.com/.well-known/oauth-authorization-server` and `https://api.snaptrade.com/.well-known/openid-configuration`. Read the authorize, token and revoke endpoints from discovery (the guide doesn't list the paths). JWKS: `https://api.snaptrade.com/.well-known/jwks.json`. Issuer: `https://api.snaptrade.com`.
- **PKCE (S256) is required.** The SDK generates the verifier and challenge.
- **State:** fresh for every attempt, stored server-side with the verifier and a short expiry, consumed once. Reject missing, mismatched, expired or reused state, **including on error callbacks**.
- **Nonce:** required with `openid`. **The SDK helper doesn't add it**, so add it to the authorize URL, store it with the attempt and verify it in the ID token.
- **Callback** returns either `code` + `state` or `error` + `state`. Handle errors without exchanging a code.
- **Scopes:** `openid email read webhook`. `read` is required on every request, and `email` without `openid` is rejected.
- **ID token:** verify the RS256 signature against the JWKS key whose `kid` matches (refetch JWKS on an unknown `kid`), plus `iss`, `aud` = client_id, `exp`, a recent `iat` and `nonce`. Use `sub` as the stable user key. There's **no userinfo endpoint**. Only trust `email` when `email_verified` is true.
- **Tokens:** compute expiry as the time received plus `expires_in` (the lifetime isn't documented). Refresh tokens **rotate on every refresh** and the old one is invalidated, so allow **only one refresh at a time per user** (DB row lock or advisory lock) and save the new pair atomically. Network or 5xx error → keep the old tokens and retry later. `invalid_grant` → clear the tokens and ask the user to sign in again. API 401 → refresh once and retry once. A refresh response never includes an `id_token`.
- **Revoke** with `token_type_hint=refresh_token` for a full disconnect (this also kills the paired access token). If revocation fails, show that and offer a retry. Never claim the disconnect worked when it didn't.
- **Data API calls:** `Authorization: Bearer <access_token>` through the SDK's OAuth auth factory. Don't send `clientId`, `consumerKey`, `userId`, `userSecret`, `timestamp` or a `Signature`. Never send the `id_token` to the API.
- Listing accounts: `list_all_user_accounts` (canonical `/accounts/all`; results in `response.body["results"]`). Filter for `kind == "investment"` where positions matter.

### Webhooks
- Endpoint: `POST /webhooks/snaptrade`.
- OAuth apps receive `schemaVersion: "oauth_v1"` payloads, only while the user's grant includes `webhook`. `userId` = the ID token's `sub`, `connectionId` identifies the connection, and `oauthClientId` identifies the app (check it matches ours).
- **Verify the `Signature` header:** HMAC-SHA256, base64, keyed with the **Commercial consumer key** (not the client secret). SnapTrade's example re-serializes the parsed JSON with sorted keys and compact separators before hashing, so match that exactly and test it against a real delivery.
- **Replay protection:** reject events whose `eventTimestamp` is more than 300 seconds old.
- **Idempotency:** store `webhookId` with a unique constraint and ignore duplicates. Note that the trade examples misspell it as `webookId`; that doesn't affect us, but be tolerant.
- Respond 2xx quickly and do any follow-up work (e.g. refreshing that user's status) after responding.
- Ignore events for unknown users, and log only non-sensitive fields.

### Check in the docs (don't assume) — first task of Phase 1
1. The exact Python SDK names for the OAuth helpers (`create_authorization_url`, `exchange_code`, `refresh_token`, `revoke_token`) and the OAuth auth factory, and how to pass a bearer token to `list_all_user_accounts` and other calls.
2. **Which endpoints expose connection status to an OAuth token**: e.g. listing brokerage authorizations/connections with `disabled`/`disabled_date`, and account `sync_status` (holdings/transactions last successful sync, initial sync completed). Confirm field names in `openapi.yaml`, and confirm they're among the "supported read and connection endpoints" for OAuth apps. **If connection status isn't readable with OAuth, stop and tell Vivian.** The health model may need to lean on account sync status and webhooks instead.
3. The authorize, token and revoke URLs from the discovery document.
4. The webhook signature canonicalization, against a real test delivery.

### Data model (starting point)
- `users`: id, `snaptrade_sub` (unique), email, email_verified, created_at, last_login_at
- `oauth_tokens`: user_id (unique), access_token (encrypted or in-memory cache), refresh_token_encrypted, expires_at, scope, updated_at
- `auth_attempts`: state (PK), code_verifier, nonce, created_at, consumed_at (expire after about 10 minutes)
- `connections_snapshot`: user_id, connection_id, brokerage, status, disabled, disabled_date, last_checked_at
- `accounts_snapshot`: user_id, account_id, connection_id, name/masked number, holdings_last_sync, transactions_last_sync, initial_sync_completed
- `webhook_events`: webhook_id (unique), user_id, event_type, connection_id, account_id, event_timestamp, details_json (redacted), received_at

### App security checklist
- Session: signed, `HttpOnly`, `Secure`, `SameSite=Lax` cookie containing only a session ID. Rotate the session at login.
- CSRF protection on all POST forms (disconnect, refresh).
- Security headers: CSP, HSTS, `X-Content-Type-Options`, `Referrer-Policy`, `frame-ancestors 'none'`.
- No tokens, codes, secrets or full account numbers in logs. Mask account numbers in the UI.
- Rate-limit `/auth/*` and the refresh button.
- Secrets only from env vars: `SNAPTRADE_CLIENT_ID`, `SNAPTRADE_CLIENT_SECRET`, `SNAPTRADE_CONSUMER_KEY`, `TOKEN_ENCRYPTION_KEY`, `SESSION_SECRET`, `DATABASE_URL`, `BASE_URL`.
- Dependency pinning; Dependabot enabled on the repo.

---

## 7. Phases (one or more Claude Code sessions each; handoff at the end of each)

**Phase 1 — Foundations**
- Verify the section 6 "check in the docs" items and report findings to Vivian.
- Scaffold: `app/` (main, config, db, models, routes/, services/, templates/, static/), `tests/`, `docs/DECISIONS.md`, `vault/`, `.env.example`, `pyproject.toml`, `render.yaml`.
- GitHub Actions CI: ruff, mypy, pytest.
- Health-check route `/healthz`; runs locally.

**Phase 2 — Sign in with SnapTrade**
- Discovery + JWKS clients (with caching), auth-attempt storage, `/auth/login`, `/auth/callback`, `/auth/logout`.
- ID-token verification, user upsert by `sub`, session.
- Token encryption, refresh service with locking, 401-retry wrapper.
- Tests for: mismatched/expired/reused state, error callback, bad nonce, wrong `aud`/`iss`, an unknown `kid` triggering a JWKS refetch, refresh rotation, `invalid_grant`.

**Phase 3 — Health dashboard**
- Fetch connections and accounts with the OAuth token, save snapshots, compute status per the rules.
- Dashboard template: cards, badges, relative times, fix-it guidance with a link to the SnapTrade Dashboard. Clear empty state ("No connections yet").
- Rate-limited "Refresh status" button.

**Phase 4 — Webhooks + timeline**
- Receiver with signature check, replay window, idempotency, `oauthClientId` check.
- Status updates driven by webhook events, plus the timeline UI.
- Local testing through an HTTPS tunnel and the Sandbox brokerage.

**Phase 5 — Disconnect, polish, accessibility**
- Disconnect = revoke the refresh token, then delete the user's data. Show failures honestly.
- Error pages, loading states, a mobile-friendly layout, basic accessibility (contrast, labels, keyboard).

**Phase 6 — Deploy**
- Neon database, Render blueprint, env vars, Alembic migrations on deploy.
- Add the production callback URL and webhook URL in the SnapTrade Dashboard.
- Decide on cold starts (accept or keep-alive) and document it.

**Phase 7 — Test against SnapTrade's checklist** (from the OAuth guide)
- The full flow with `openid email read webhook`; consent page looks right.
- ID token verified; `email_verified` correct.
- A refresh response has no `id_token`.
- `email read` without `openid` is rejected.
- Refresh rotation, a forced 401, consent denial, mismatched state, expired codes, unregistered redirect URIs.
- Revocation affects only the intended token pair.
- A webhook arrives from a Sandbox connection and shows up in the timeline.

**Phase 8 — Write-up + deep-dive prep**
- `README.md` for a reviewer: the problem, a screenshot or GIF, the live URL, how it works (architecture diagram), security decisions, health rules, known limitations (Render cold starts, test-app 5-user cap, can't repair connections), and "what I'd do next".
- `docs/DEEP-DIVE-PREP.md`: likely questions with Vivian's answers in her own words. For example: why this problem; why PKCE plus a confidential client; how refresh races are prevented; why the consumer key signs webhooks; what happens when a webhook arrives while the service is asleep; how to scale past one instance (locks, a queue); what I'd measure (time to detect a broken connection).
- Vivian rehearses explaining every file.

**Phase 9 — Apply (Vivian)**
- Sign in with SnapTrade on the careers page, select the project, share the URL.
- Then tell Claude in the "LinkedIn Cold Messages" project, so the vault tracker gets updated and a short note to Brendan can be drafted if appropriate.

---

## 8. Definition of done
- Public HTTPS URL works from a fresh browser; sign-in → dashboard in under 3 clicks.
- Every MVP item works against the SnapTrade Sandbox brokerage.
- CI is green; the tests cover the OAuth edge cases above.
- No secrets in the repo history.
- README and DEEP-DIVE-PREP are complete, and Vivian can explain every design decision without notes.
- All commits authored by Vivian.

---

## 9. Handoff log
- **2026-12-04 (claude.ai planning session):** Brendan Wood (SnapTrade CEO) pointed Vivian to the Product Engineer application. We chose the Connection Health Monitor idea, Python + FastAPI, hosted on Render (with Neon Postgres because Render's free DB expires). This plan was written. **Next:** Vivian does the section 5 prerequisites, then starts Claude Code on Phase 1.
