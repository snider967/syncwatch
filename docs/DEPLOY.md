# Deploying SyncWatch (Render + Neon)

About 30 minutes. Steps marked **(manual)** need your own accounts; nothing here costs money.

## 1. Neon database (manual)
1. Sign up at https://neon.tech (free plan) and create a project named `syncwatch`.
2. Region: **AWS US East 2 (Ohio)**, next to the Render service (DECISIONS D-006).
3. Copy the **connection string** (`postgresql://...neon.tech/neondb?sslmode=require`). That's `DATABASE_URL`.

## 2. Generate the two app secrets (any computer with uv)
```bash
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"   # TOKEN_ENCRYPTION_KEY
uv run python -c "import secrets; print(secrets.token_urlsafe(48))"                                # SESSION_SECRET
```
Keep both in your password manager. **If TOKEN_ENCRYPTION_KEY is lost or changed, stored tokens can't be decrypted**: each user is simply asked to sign in again (no crash, no data exposed). `SESSION_SECRET` must be at least 32 characters, or the app refuses to start.

## 3. Render web service (manual)
1. Sign up at https://render.com with GitHub and give Render access to the private `snider967/syncwatch` repo.
2. **New → Blueprint**, pick the repo; Render reads `render.yaml`.
3. Fill in the environment variables it asks for:
   - `BASE_URL`: the service URL Render shows, e.g. `https://syncwatch.onrender.com` (no trailing slash). If you don't know it yet, deploy once, then set it and redeploy.
   - `DATABASE_URL`: from Neon.
   - `SNAPTRADE_CLIENT_ID`, `SNAPTRADE_CLIENT_SECRET`: Dashboard → OAuth Apps → your Test app.
   - `SNAPTRADE_CONSUMER_KEY`: your Commercial consumer key (only used to verify webhooks).
   - `TOKEN_ENCRYPTION_KEY`, `SESSION_SECRET`: from step 2.
4. Deploy. The start command runs the database migrations first. Check `https://<your-url>/healthz/db` returns `{"status":"ok",...}` (that one also checks the database; plain `/healthz` doesn't, on purpose: D-039).

## 4. Tell SnapTrade about the URLs (manual)
In the SnapTrade Dashboard:
- **OAuth Apps → your app → Callback URLs:** add `https://<your-url>/auth/callback`. Matching is exact: scheme, host, path, no trailing slash. Keep `http://localhost:8000/auth/callback` for local work.
- **Webhooks:** set the listener URL to `https://<your-url>/webhooks/snaptrade`.

## 5. Smoke test
1. Open the URL in a private window → **Sign in with SnapTrade** → approve → you land on the dashboard.
2. Your Sandbox connection appears with a status.
3. In the SnapTrade Dashboard, refresh or reconnect the Sandbox connection. A webhook should appear in the timeline within a minute.
4. Settings → tick "I understand" → Disconnect. You should see "SnapTrade confirmed…", and signing in again starts fresh.

## 6. Cold starts
See DECISIONS D-020. Point a free uptime monitor (cron-job.org or UptimeRobot) at `https://<your-url>/healthz` every 10 minutes. Both GET and HEAD work. `/healthz` isn't written to the request log, so pings don't drown it, and it doesn't query the database, so pings don't keep Neon awake (D-039). Don't point the monitor at `/healthz/db`.
