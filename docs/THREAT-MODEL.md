# Threat model

SyncWatch holds OAuth tokens that can read a person's brokerage connections, and it accepts
webhooks from the internet. This page lists what an attacker would want, where they could reach it,
and what stops them. Each control names the test that fails if the control is removed.
The reasoning behind each choice is in [DECISIONS.md](DECISIONS.md).

## What's worth protecting

| Asset | Why it matters | Where it lives |
|---|---|---|
| SnapTrade access and refresh tokens | Read access to a user's connections and accounts until revoked | `oauth_grants`, Fernet-encrypted |
| Client secret, consumer key, encryption key, session secret | Impersonate the app, forge webhooks, decrypt every token, forge sessions | Environment variables only |
| Session cookies | Act as a signed-in user | Browser; the server stores only a SHA-256 hash of the ID |
| Connection and account metadata | Which brokerages someone uses; masked account numbers | Postgres |
| Integrity of the status shown | A forged "all good" hides a broken connection; a forged "broken" causes false alarms | `connections`, `webhook_events` |

Balances, positions and full account numbers are **never stored**, so they can't leak from here.

## Trust boundaries

```
 Browser ──(1)── SyncWatch (Render) ──(3)── SnapTrade API / OAuth server
                     │   ▲
                 (4) │   └──(2)── SnapTrade webhooks (anyone on the internet can POST)
                     ▼
               Postgres (Neon)
```

1. **Browser → app:** untrusted input in every request: cookies, form fields, query strings, headers.
2. **Webhooks → app:** an unauthenticated public endpoint. Only the signature makes a request trustworthy.
3. **App → SnapTrade:** trusted over TLS, but responses can be malformed, slow or missing.
4. **App → database:** trusted, but anything written there came from (1), (2) or (3).

## Threats and controls

STRIDE category in brackets: **S**poofing, **T**ampering, **R**epudiation, **I**nformation disclosure, **D**enial of service, **E**levation of privilege.

### Sign-in (OAuth 2.0 + OpenID Connect)

| Threat | Control | Test |
|---|---|---|
| Login CSRF: attacker makes a victim's browser finish the attacker's sign-in [S] | Single-use `state`, bound to the browser session, expires in 10 min; checked before handling error callbacks | `test_state_from_another_browser_is_rejected`, `test_reused_state_is_rejected`, `test_expired_state_is_rejected`, `test_error_callback_with_bad_state_is_rejected_first` |
| Intercepted authorization code is redeemed [S] | PKCE S256, plus a confidential client (secret never leaves the server) | `test_login_redirect_has_pkce_state_nonce_and_scopes` |
| Mix-up attack: response from a different authorization server [S] | RFC 9207 `iss` parameter must match | `test_wrong_iss_parameter_is_rejected` |
| Forged or replayed ID token [S] | RS256 pinned before decoding (blocks `alg: none` and HS256 key confusion); `iss`, `aud`, `azp`, `exp`, recent `iat`, nonce in constant time | `test_unsigned_token_is_rejected`, `test_wrong_algorithm_is_rejected_before_any_key_lookup`, `test_bad_nonce_is_rejected`, `test_azp_naming_another_client_is_rejected_even_with_one_audience`, `test_old_iat_is_rejected` |
| Withdrawn signing key keeps working [S] | JWKS refreshed daily and on an unknown `kid`, at most once a minute | `test_jwks_is_refreshed_daily_and_withdrawn_keys_stop_working`, `test_unknown_kid_refetch_is_throttled` |
| Tampered or downgraded discovery document [T] | The issuer must match, every endpoint must be HTTPS, and PKCE S256 must be supported | `test_non_https_endpoint_in_discovery_is_refused`, `test_bad_discovery_documents_are_refused` |
| Error page reflects attacker-chosen text [T] | `error_description` from the callback is never shown | `test_oauth_error_does_not_echo_error_description` |

### Sessions and forms

| Threat | Control | Test |
|---|---|---|
| Session theft through script [I] | `HttpOnly`, `Secure`, `SameSite=Lax`; there is no JavaScript at all, and the CSP forbids inline script | `test_session_cookie_is_httponly_and_lax`, `test_security_headers_on_every_kind_of_response` |
| Session fixation [S] | Session rotated at sign-in; a pre-login session lives 1 hour | `test_anonymous_session_is_short_lived` |
| Database leak exposes live sessions [I] | Only a hash of the session ID is stored | `test_session_id_is_not_stored_in_plain_text` |
| Tampered cookie [T] | Signed; a bad signature is treated as signed out | `test_tampered_cookie_is_ignored` |
| CSRF on Disconnect, Refresh or Sign out [T] | CSRF token on every POST, compared in constant time | `test_disconnect_requires_csrf`, `test_refresh_requires_csrf`, `test_logout_requires_csrf_and_clears_session` |
| Clickjacking the Disconnect button [T] | `frame-ancestors 'none'` and `X-Frame-Options: DENY`; Disconnect also needs a checkbox | `test_security_headers`, `test_disconnect_without_confirmation_changes_nothing` |

### Tokens at rest

| Threat | Control | Test |
|---|---|---|
| Database dump reveals tokens [I] | Fernet (AES-128-CBC + HMAC) with a key that lives only in the environment | `test_full_sign_in_creates_user_and_encrypts_tokens`, `test_wrong_encryption_key_cannot_read_tokens` |
| Tokens in logs or tracebacks [I] | Request logs never include query strings (the callback carries `code` and `state`); the token objects' `repr` hides values | `test_request_log_has_path_but_never_query`, `test_token_response_repr_hides_tokens` |
| Refresh-token reuse race (rotation makes a second refresh fail and sign the user out) [D] | One refresh per user: in-process lock plus `SELECT ... FOR UPDATE` | `test_concurrent_requests_share_one_refresh` |
| Over-privileged tokens [E] | Read-only scopes; no trading scope is requested | `test_login_redirect_has_pkce_state_nonce_and_scopes` |
| Stale grants pile up [I] | Disconnect revokes at SnapTrade, then deletes everything; inactive users are deleted after 30 days | `test_disconnect_revokes_then_deletes_everything`, `test_only_tokenless_long_inactive_users_are_deleted` |

### Webhooks

| Threat | Control | Test |
|---|---|---|
| Forged webhook marks a connection fixed or broken [S][T] | HMAC-SHA256 signature, compared in constant time; `oauthClientId` must be ours | `test_bad_signature_is_rejected`, `test_tampered_body_is_rejected`, `test_wrong_client_id_is_rejected` |
| Replay of a captured, validly signed webhook [T] | `eventTimestamp` within 4 hours and at most 60 s in the future; `webhookId` deduplicated | `test_old_event_is_rejected_as_replay`, `test_future_event_is_rejected`, `test_duplicate_webhook_is_ignored` |
| Late event overrides newer state [T] | An older event can't overwrite a newer snapshot | `test_late_broken_event_does_not_override_newer_snapshot` |
| Oversized or deeply nested body [D] | 64 KiB cap read without buffering (chunked bodies too); nesting limit | `test_oversized_chunked_webhook_is_rejected_without_content_length`, `test_deeply_nested_json_is_rejected_not_a_500` |
| Hostile field values (NUL bytes, huge IDs) [T][D] | IDs validated and length-capped before reaching the database | `test_nul_in_ids_does_not_reach_the_database`, `test_overlong_webhook_id_is_rejected_cleanly` |
| Sensitive payload stored [I] | Raw `details` is never stored, only a summary | `test_holdings_failures_are_summarized_not_stored_raw` |

### Availability and abuse

| Threat | Control | Test |
|---|---|---|
| Sign-in flooding [D] | 20 sign-in attempts a minute per client IP; the IP comes from the last `X-Forwarded-For` entry (the one Render's proxy adds) | `test_login_is_rate_limited`, `test_rate_limit_key_ignores_forged_forwarded_for` |
| Webhook and refresh flooding [D] | 300 webhooks a minute; manual refresh cooldown; re-syncs limited per user | `test_refresh_has_cooldown` |
| Rate limiter memory growth [D] | Idle keys are swept | `test_rate_limiter_forgets_idle_keys` |
| Deploying with weak or missing secrets [E] | Over HTTPS, the app refuses to start without an encryption key, a session secret of 32+ characters and a Postgres database | `test_unsafe_production_config_refuses_to_start` |
| Vulnerable dependency [E] | Locked versions, `pip-audit` on every CI run, Dependabot | CI |

## Supply chain and repository

- **Static analysis:** ruff runs the flake8-bandit (`S`) rules on every commit, locally and in CI.
- **Secrets:** none are committed; CI scans the full git history with gitleaks on every push.
- **Dependencies:** pinned in `uv.lock`, audited by `pip-audit`, and updated through Dependabot.
- **Verifying the tests:** 47 security and robustness checks were mutation-tested: each was broken on purpose and the suite caught it.

## Accepted risks

| Risk | Why it's accepted |
|---|---|
| In-process rate limits reset on restart and aren't shared between instances | One instance on Render's free tier; a shared store (Redis) is the fix when scaling out |
| If Render's proxy doesn't append the client IP last, every visitor shares one rate-limit bucket | Checked during the live test; the fix is a one-line header change (`docs/LIVE-TEST.md` §4) |
| Whoever holds the environment variables can read every token | Inherent to a server-side app; the keys live only in Render's environment settings, never in the repo |
| Webhook signature scheme is built from the docs, not yet seen live | Both documented variants are accepted until a real delivery confirms which one SnapTrade uses |
| No audit log of user actions | A read-only monitor whose one destructive action, Disconnect, only touches the signed-in user's own data; every request log line carries a request ID |

## Reporting a vulnerability

See [SECURITY.md](../SECURITY.md).
