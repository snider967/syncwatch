# First live test against SnapTrade (≈45 minutes)

Everything so far is tested against mocks built from SnapTrade's docs. This checklist breaks the
first live run into concrete steps, in order. Tick each box and write down anything surprising.

## 0. Before you start
- [ ] SnapTrade Commercial account, **Test OAuth app** created, client ID + secret saved.
- [ ] Commercial **consumer key** found.
- [ ] A SnapTrade **Personal** workspace with the **Sandbox brokerage** connected.
- [ ] In the OAuth app, callback URL `http://localhost:8000/auth/callback` registered (exact match).

## 1. Local sign-in
```bash
# put SNAPTRADE_CLIENT_ID / SNAPTRADE_CLIENT_SECRET / SNAPTRADE_CONSUMER_KEY in .env
rm -f syncwatch.db && uv run alembic upgrade head
uv run uvicorn app.main:app --reload --no-access-log
```
- [ ] Open http://localhost:8000 → **Sign in with SnapTrade**.
- [ ] The consent page lists exactly: sign-in (openid), email, read access, webhooks. No trading.
- [ ] Approve → you land on `/dashboard` and the Sandbox connection appears. **This confirms D-005**
      (`GET /authorizations` works with an OAuth token). If you get an error instead, note the status code and stop: the dashboard's design depends on this call (D-005).
- [ ] Settings shows your email and whether it's verified.
- [ ] If sign-in instead says **"We couldn't verify your identity"**, the terminal logs `id token rejected: <reason>`.
      If the reason mentions `azp`, SnapTrade sets `azp` to something other than the client ID: note the value it uses; the fix is a one-line change in `app/services/id_token.py`.

## 2. OAuth edge cases (SnapTrade's own checklist)
- [ ] **Consent denial:** sign out, sign in again, click Deny → "Access not granted", nothing stored.
- [ ] **Refresh:** wait for the access token to expire (or set `oauth_tokens.expires_at` in the past with a DB tool such as DB Browser for SQLite), then press **Refresh status**. It should work, and the stored refresh token should change (rotation). Note whether the refresh response includes `scope`; either way `oauth_tokens.scope` should still contain `webhook` afterwards. Also note whether it includes a new `refresh_token` (if not, the app keeps the old one and the next refresh shows whether it still works).
- [ ] **Revocation:** Settings → tick "I understand" → Disconnect → "SnapTrade confirmed…". In the SnapTrade Dashboard, SyncWatch's access is gone, but the Sandbox connection is still there and can be granted to another app.
- [ ] **User slots:** note the Test app's user count in the Dashboard before and after that Disconnect. If it doesn't go down, reviewers' slots are used up for good: note it, and say so in the application.
- [ ] **Unregistered redirect URI:** temporarily set `BASE_URL=http://127.0.0.1:8000`, restart, try signing in → SnapTrade should refuse before the consent page. Set it back.
- [ ] **`email read` without `openid` is rejected:** set `OAUTH_SCOPES="email read"`, restart, try signing in → SnapTrade refuses. Set it back.

## 3. Webhooks (settles D-011)
```bash
cloudflared tunnel --url http://localhost:8000     # or: ngrok http 8000
```
- [ ] Put `https://<tunnel-host>/webhooks/snaptrade` in the Dashboard's Webhooks section.
- [ ] In the SnapTrade Dashboard, refresh or reconnect the Sandbox connection.
- [ ] The timeline shows the event within a minute. The terminal shows `POST /webhooks/snaptrade -> 200`.
- [ ] If it's `-> 200` but nothing appears in the timeline, check the response body in the tunnel's inspector:
      `"result": "unknown user"` means the webhook's `userId` isn't the ID token's `sub` (an assumption from the docs).
      Note both values (the `sub` is `users.snaptrade_sub` in the database) and stop there: the user lookup needs changing.
- [ ] If it shows `-> 401` (bad signature): capture the body and Signature header from the tunnel's inspector and run
      `uv run python -m scripts.check_webhook_signature body.json "<signature>"`. It tries the consumer key and client secret, base64 and hex, and tells you which one SnapTrade uses.
- [ ] Either way, once you know, remove the unused variant from `app/services/webhooks.py` and its test.
- [ ] **Broken connection:** SnapTrade's `POST /authorizations/{id}/disable` works on test keys and sends `CONNECTION_BROKEN`. Trigger it on the Sandbox connection (from the API reference "Try it" panel), then check the card turns **Broken** and the timeline shows "Connection broke". Reconnect afterwards.
      If the "Try it" panel can't call it for this connection (it normally authenticates with a consumer key and `userSecret`, which OAuth users don't have), note that and move on: ask SnapTrade support how to break a Sandbox connection for an OAuth app.
- [ ] While it's broken, today's square on the card's 30-day strip is red and the outage summary counts from about when you disabled it (it uses the connection's `disabled_date`).
- [ ] If the tunnel's inspector shows SnapTrade **retrying** a delivery, note whether `eventTimestamp` stays the same as the first attempt.

## 4. Deploy and repeat (see DEPLOY.md)
- [ ] Deploy to Render + Neon; add the production callback and webhook URLs.
- [ ] **Client IP for rate limits:** open `/auth/login` 21 times in a minute from your phone on mobile data (not Wi-Fi). The 21st should be refused, then a laptop on another network should still sign in. If the laptop is refused too, everyone shares one bucket: the fix is switching `client_ip` to `CF-Connecting-IP` or `True-Client-IP`.
- [ ] If Render's log shows `prepared statement ... does not exist`, switch `DATABASE_URL` to Neon's **direct** (non-pooled) connection string.
- [ ] Repeat sections 1 and 3 on the live URL from a private window.
- [ ] Open `/demo` on the live URL; take a fresh screenshot for the README if anything changed.

## 5. Write down what happened
- [x] Write a short note: what worked first time, what didn't, what you changed. This is your best deep-dive material ("what was hardest?").

### Results, 2026-12-06
Worked first time, with no code changes:
- Sign-in, ID-token checks (`azp` included) and the dashboard, locally and on Render. `/authorizations` accepts an OAuth token (D-005).
- Token refresh rotates both the access and refresh tokens and keeps the `webhook` scope. Access tokens last about 10 hours.
- Revoking access in SnapTrade, then pressing Refresh status, gets `invalid_grant` and asks the user to sign in again.
- Consent denial shows "Access not granted". SnapTrade refuses an unregistered callback and a scope list without `openid`.
- Disconnect is confirmed by SnapTrade and deletes the local data.
- Neon's pooled connection runs migrations and the app without prepared-statement errors.
- The Dashboard's test webhook (oauth_v1) reached the deployed app and passed the signature check.

Confirmed 2026-12-09:
- Real "Holdings synced" events from SnapTrade's daily sync reached the deployed app, passed the signature check and appeared on the signed-in user's timeline, so the webhook `userId` matches the ID token's `sub`.

Still open:
- Which body variant SnapTrade signs, canonical JSON or the raw body (§3). Both verify the same key, and the app accepts either until a real delivery shows which one matched (D-011).
- The Test app's user-slot count isn't shown in the Dashboard, so it's unknown whether Disconnect frees a slot.
- Client IP behind Render's proxy (§4).
- A broken connection (§3, last items).
