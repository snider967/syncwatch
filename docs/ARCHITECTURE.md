# How SyncWatch works

Diagrams for the deep dive: the three flows that matter, plus where data lives. Every box maps to a
file you can open. GitHub renders the diagrams.

## 1. Sign in with SnapTrade (OAuth 2.0 + OIDC)

```mermaid
sequenceDiagram
    autonumber
    actor U as Browser
    participant A as SyncWatch<br/>(app/routes/auth.py)
    participant D as DB
    participant S as SnapTrade OAuth
    participant API as SnapTrade API

    U->>A: GET /auth/login
    A->>D: create pre-login session (1h) + auth attempt<br/>(state, PKCE verifier, nonce, 10 min)
    A-->>U: 303 to authorize URL (from discovery)<br/>code_challenge=S256, state, nonce, scope
    U->>S: consent screen
    S-->>U: 303 /auth/callback?code&state&iss
    U->>A: GET /auth/callback
    A->>D: UPDATE attempt SET consumed WHERE state AND this session<br/>AND not consumed AND not expired (atomic)
    Note over A: reject if 0 rows. Checked BEFORE looking at ?error
    A->>A: iss must be https://api.snaptrade.com (RFC 9207)
    A->>S: POST token (code + verifier, HTTP Basic client auth)
    S-->>A: access + refresh + id_token
    A->>S: JWKS (cached 24h; refetch on unknown kid, max 1/min)
    A->>A: verify id_token: RS256 pinned, iss, aud/azp, exp, iat≤5min, nonce
    A->>D: upsert user by sub; store tokens Fernet-encrypted;<br/>rotate session (new ID, 12h)
    A->>API: GET /authorizations, /accounts/all (Bearer)
    A->>D: snapshots
    A-->>U: 303 /dashboard + new session cookie
```

Why each step exists: [DECISIONS](DECISIONS.md) D-010 (sessions), D-012 (tokens), D-013 (ID token), D-014 (`iss`).

## 2. Using and refreshing tokens

```mermaid
flowchart TD
    call[API call needed] --> valid{access token valid<br/>for 60s more?}
    valid -- yes --> use[call SnapTrade with Bearer]
    valid -- no --> lock[per-user lock +<br/>SELECT ... FOR UPDATE]
    lock --> reread{someone else<br/>refreshed already?}
    reread -- yes --> use
    reread -- no --> refresh[POST refresh_token]
    refresh -- ok --> save[save NEW pair atomically<br/>old refresh token is now dead] --> use
    refresh -- invalid_grant --> clear[delete tokens → 'sign in again']
    refresh -- network / 5xx --> keep[keep tokens → 'try again']
    use -- 401 --> once[refresh once, retry once] --> stop[second 401: show error,<br/>keep tokens]
```

File: `app/services/tokens.py`. The lock matters because SnapTrade rotates refresh tokens: two
simultaneous refreshes would log the user out. A test proves only one refresh reaches SnapTrade.

## 3. Webhooks → timeline, status and alerts

```mermaid
sequenceDiagram
    autonumber
    participant S as SnapTrade
    participant W as /webhooks/snaptrade<br/>(app/routes/webhooks.py)
    participant D as DB
    participant API as SnapTrade API
    participant M as SMTP (optional)

    S->>W: POST oauth_v1 event + Signature header
    W->>W: body ≤ 64 KiB (streamed), rate limit per IP
    W->>W: HMAC-SHA256(consumer key) over canonical JSON<br/>(or raw body; see D-011)
    W->>W: schemaVersion, oauthClientId, timestamp within 4h, not >60s ahead
    W->>D: INSERT event (webhookId UNIQUE → duplicates ignored)<br/>only an allow-listed summary of details
    W-->>S: 200 (fast)
    par after the response
        W->>API: re-read connections/accounts (≤2 per user per minute)
        W->>D: update snapshots
    and if CONNECTION_BROKEN
        W->>M: email (opt-in, verified address, ≤1 per connection per 6h)
    end
```

Unknown users and untracked event types get 200 too: a retry could never succeed.

## 4. How a status is decided

```mermaid
flowchart TD
    start[connection snapshot + accounts<br/>+ latest BROKEN/FIXED webhook] --> newer{webhook newer than<br/>our last check?}
    newer -- "yes, BROKEN" --> broken[Broken]
    newer -- "yes, FIXED" --> stalecheck
    newer -- no --> disabled{snapshot says<br/>disabled?}
    disabled -- yes --> broken
    disabled -- no --> stalecheck{any open account:<br/>holdings > 48h old, or first sync<br/>unfinished after 24h?}
    stalecheck -- yes --> stale[Stale]
    stalecheck -- no --> healthy[Healthy]
```

File: `app/services/health.py` (pure functions, unit-tested). "Most recent evidence wins" means a
missed FIXED webhook can't leave a connection stuck on Broken (D-008).

## 5. Where data lives

| Table | Holds | Lifetime |
|---|---|---|
| `users` | SnapTrade `sub`, email + verified flag, alert opt-in, last sync time | until Disconnect |
| `oauth_tokens` | access + refresh token, **Fernet-encrypted**, expiry, scope | until Disconnect / `invalid_grant` |
| `web_sessions` | SHA-256 of the session ID, CSRF token | 1h anonymous / 12h signed in |
| `auth_attempts` | state, PKCE verifier, nonce | 10 minutes, single use |
| `connections_snapshot` | brokerage name, disabled flag/date, last checked | replaced on every sync |
| `accounts_snapshot` | name, last 4 digits, sync times | replaced on every sync |
| `webhook_events` | type, time, IDs, allow-listed summary | 90 days |

Nothing stores balances, positions, transactions, full account numbers or brokerage credentials.

## 6. Deployment

```mermaid
flowchart LR
    user[Browser] -->|HTTPS| render[Render web service<br/>uvicorn, 1 instance, free tier]
    snaptrade[SnapTrade] -->|signed webhooks| render
    render -->|OAuth + REST, Bearer| snaptrade
    render -->|TLS| neon[(Neon Postgres<br/>us-east-2)]
    monitor[Uptime monitor] -->|HEAD /healthz every 10 min| render
```

Start command: `alembic upgrade head` → uvicorn with `--proxy-headers --no-access-log`. The app
refuses to start on HTTPS with missing or weak secrets or SQLite (D-025).
