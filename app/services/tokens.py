"""Token storage, refresh coordination and the "401 -> refresh once -> retry once" rule.

SnapTrade rotates refresh tokens on every refresh and invalidates the old one. If two
requests refreshed at the same time, the loser would send an already-dead token, get
`invalid_grant`, and log the user out. So only one refresh per user may run at a time:

* inside one process: a per-user `threading.Lock`;
* across processes/instances: `SELECT ... FOR UPDATE` on the user's token row (Postgres).
  SQLite ignores FOR UPDATE, but SQLite is only used locally with one process.

Whoever gets the lock second re-reads the row and reuses the fresh token instead of
refreshing again ("concurrent requests share that result").
"""

import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import OAuthToken, utcnow
from app.security import TokenCipher, get_cipher
from app.services.oauth import (
    InvalidGrantError,
    SnapTradeOAuthClient,
    TokenResponse,
    oauth_client,
)

# Refresh a little early so a token doesn't expire mid-request.
EXPIRY_MARGIN = timedelta(seconds=60)
# SnapTrade doesn't document the access-token lifetime; if `expires_in` is missing, assume short.
DEFAULT_LIFETIME = timedelta(minutes=5)


class ReauthRequired(RuntimeError):
    """No usable tokens: the user has to sign in with SnapTrade again."""


class ApiUnauthorized(RuntimeError):
    """Raised by API call functions when SnapTrade answers 401."""


_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


def user_lock(user_id: int) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(user_id, threading.Lock())


def save_tokens(
    db: Session,
    user_id: int,
    tokens: TokenResponse,
    received_at: datetime | None = None,
    cipher: TokenCipher | None = None,
    *,
    is_refresh: bool = False,
) -> OAuthToken:
    """Store the full pair atomically (caller commits). Expiry = time received + expires_in."""
    cipher = cipher or get_cipher()
    received_at = received_at or utcnow()
    lifetime = timedelta(seconds=tokens.expires_in) if tokens.expires_in else DEFAULT_LIFETIME
    row = db.get(OAuthToken, user_id)
    if row is None:
        row = OAuthToken(user_id=user_id)
        db.add(row)
    row.access_token_encrypted = cipher.encrypt(tokens.access_token)
    # SnapTrade rotates refresh tokens, so a refresh response should carry a new one. If it ever
    # doesn't, keep the old one (RFC 6749 §6: a new refresh token is optional). If it was in fact
    # invalidated, the next refresh gets invalid_grant and asks for sign-in, as dropping it would.
    # A new sign-in is a new grant, so there an old refresh token is never kept.
    if tokens.refresh_token:
        row.refresh_token_encrypted = cipher.encrypt(tokens.refresh_token)
    elif not is_refresh:
        row.refresh_token_encrypted = None
    row.expires_at = received_at + lifetime
    # RFC 6749 §5.1: `scope` may be omitted when it's the scope already granted (refresh) or the
    # one requested (code exchange). Saving "" would make the dashboard say "no webhook permission".
    row.scope = tokens.scope or row.scope or get_settings().oauth_scopes
    row.updated_at = received_at
    return row


def clear_tokens(db: Session, user_id: int) -> None:
    row = db.get(OAuthToken, user_id)
    if row is not None:
        db.delete(row)


def load_refresh_token(db: Session, user_id: int, cipher: TokenCipher | None = None) -> str | None:
    """The stored refresh token, or None if there isn't a usable one (missing or undecryptable)."""
    row = db.get(OAuthToken, user_id)
    if row is None or row.refresh_token_encrypted is None:
        return None
    try:
        return (cipher or get_cipher()).decrypt(row.refresh_token_encrypted)
    except RuntimeError:
        return None


def _decrypt_or_reauth(db: Session, row: OAuthToken, ciphertext: str, cipher: TokenCipher) -> str:
    """If TOKEN_ENCRYPTION_KEY changed, stored tokens are unreadable: drop them and ask to sign in again."""
    try:
        return cipher.decrypt(ciphertext)
    except RuntimeError:
        db.delete(row)
        db.commit()
        raise ReauthRequired("Stored tokens can't be decrypted (encryption key changed).") from None


def get_access_token(
    db: Session,
    user_id: int,
    *,
    rejected_token: str | None = None,
    oauth: SnapTradeOAuthClient | None = None,
    cipher: TokenCipher | None = None,
) -> str:
    """Return a usable access token, refreshing if it's expired (or was just rejected with 401)."""
    oauth = oauth or oauth_client
    cipher = cipher or get_cipher()

    row = db.get(OAuthToken, user_id)
    if row is None:
        raise ReauthRequired("No tokens stored.")
    current = _decrypt_or_reauth(db, row, row.access_token_encrypted, cipher)
    if rejected_token is None and row.expires_at - EXPIRY_MARGIN > utcnow():
        return current

    with user_lock(user_id):
        # Re-read under the lock (and lock the row in Postgres): another request may have refreshed.
        db.expire_all()
        row = db.scalars(select(OAuthToken).where(OAuthToken.user_id == user_id).with_for_update()).first()
        if row is None:
            db.rollback()
            raise ReauthRequired("No tokens stored.")
        current = _decrypt_or_reauth(db, row, row.access_token_encrypted, cipher)
        still_valid = row.expires_at - EXPIRY_MARGIN > utcnow()
        if still_valid and (rejected_token is None or current != rejected_token):
            db.rollback()  # release the row lock
            return current
        if row.refresh_token_encrypted is None:
            db.delete(row)
            db.commit()
            raise ReauthRequired("No refresh token stored.")

        refresh_token = _decrypt_or_reauth(db, row, row.refresh_token_encrypted, cipher)
        try:
            new_tokens = oauth.refresh(refresh_token=refresh_token)
        except InvalidGrantError:
            # Expired or revoked: these tokens can never work again.
            db.delete(row)
            db.commit()
            raise ReauthRequired("Refresh token rejected (invalid_grant).") from None
        except Exception:
            # Network/5xx/other: keep the saved tokens so we can retry later.
            db.rollback()
            raise
        save_tokens(db, user_id, new_tokens, cipher=cipher, is_refresh=True)
        db.commit()
        return new_tokens.access_token


def call_with_token[T](
    db: Session,
    user_id: int,
    fn: Callable[[str], T],
    *,
    oauth: SnapTradeOAuthClient | None = None,
    cipher: TokenCipher | None = None,
) -> T:
    """Call `fn(access_token)`. On a 401: refresh once, retry once, never loop."""
    token = get_access_token(db, user_id, oauth=oauth, cipher=cipher)
    try:
        return fn(token)
    except ApiUnauthorized:
        token = get_access_token(db, user_id, rejected_token=token, oauth=oauth, cipher=cipher)
        return fn(token)  # a second 401 propagates; we don't clear tokens just for that
