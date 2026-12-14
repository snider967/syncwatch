"""SnapTrade webhook verification and storage.

Order of checks for POST /webhooks/snaptrade:
1. Signature: HMAC-SHA256 of the canonical JSON, base64, keyed with the Commercial
   consumer key (not the OAuth client secret). SnapTrade's example canonicalizes with
   json.dumps(payload, separators=(",", ":"), sort_keys=True), so we do exactly that.
   We also accept a signature over the raw body bytes, in case SnapTrade signs those
   directly (to be confirmed against a real delivery; see DECISIONS D-011).
2. Schema: only `oauth_v1`, and `oauthClientId` must be our client ID.
3. Replay: `eventTimestamp` no older than WEBHOOK_MAX_AGE_SECONDS (default 4h, so SnapTrade's
   retries still land) and not far in the future. See DECISIONS D-011.
4. Idempotency: `webhookId` is unique in the DB; duplicates are acknowledged and ignored.
5. Unknown users are acknowledged and ignored (nothing stored).
"""

import base64
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import User, WebhookEvent, utcnow
from app.security import constant_time_equals
from app.services.snaptrade_api import parse_timestamp
from app.services.timeline import ATTEMPT_RESULTS

log = logging.getLogger("syncwatch.webhooks")

MAX_FUTURE_SKEW = timedelta(seconds=60)

# The events SyncWatch shows on the timeline. Others are acknowledged and ignored.
TRACKED_EVENTS = {
    "CONNECTION_ADDED",
    "CONNECTION_ATTEMPTED",
    "CONNECTION_BROKEN",
    "CONNECTION_FIXED",
    "CONNECTION_UPDATED",
    "CONNECTION_DELETED",
    "CONNECTION_FAILED",
    "NEW_ACCOUNT_AVAILABLE",
    "ACCOUNT_REMOVED",
    "ACCOUNT_HOLDINGS_UPDATED",
    "ACCOUNT_TRANSACTIONS_INITIAL_UPDATE",
    "ACCOUNT_TRANSACTIONS_UPDATED",
}

# Events after which the dashboard's snapshot is probably out of date.
RESYNC_EVENTS = {
    "CONNECTION_ADDED",
    "CONNECTION_BROKEN",
    "CONNECTION_FIXED",
    "CONNECTION_UPDATED",
    "CONNECTION_DELETED",
    "NEW_ACCOUNT_AVAILABLE",
    "ACCOUNT_REMOVED",
    "ACCOUNT_HOLDINGS_UPDATED",
    "ACCOUNT_TRANSACTIONS_INITIAL_UPDATE",
}


class WebhookRejected(ValueError):
    def __init__(self, reason: str, status_code: int = 400):
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


@dataclass
class WebhookOutcome:
    stored: bool
    reason: str
    user_id: int | None = None
    event_type: str | None = None


# Known parts of an ACCOUNT_HOLDINGS_UPDATED `details` object; anything else is stored as "other".
HOLDINGS_PARTS = {"positions", "balances", "orders", "total_value"}
MAX_ID_LENGTH = 64  # matches the DB columns; SnapTrade's IDs are 36-character UUIDs


def _short_id(value: Any) -> str | None:
    """Accept an ID only if it's a non-empty string that fits the column (else store nothing).
    NUL is refused too: Postgres can't store it in a text column."""
    if isinstance(value, str) and 0 < len(value) <= MAX_ID_LENGTH and "\x00" not in value:
        return value
    return None


def _sign(key: str, message: bytes) -> str:
    return base64.b64encode(hmac.new(key.encode(), message, hashlib.sha256).digest()).decode()


def canonical_json(payload: Any) -> bytes:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()


def signature_valid(raw_body: bytes, payload: Any, signature: str | None, consumer_key: str) -> bool:
    if not signature or not consumer_key:
        return False
    candidates = {"canonical": _sign(consumer_key, canonical_json(payload)), "raw": _sign(consumer_key, raw_body)}
    # compare_digest takes constant time, so timing doesn't leak how much of the signature matched.
    # Both are always checked and the log says which matched, so a real delivery shows which one SnapTrade signs.
    matched = [name for name, c in candidates.items() if constant_time_equals(c, signature.strip())]
    if matched:
        log.info("signature matched: %s", "+".join(matched))
    return bool(matched)


def summarize_details(event_type: str, details: Any, attempt_result: Any = None) -> dict[str, Any] | None:
    """Keep only what the timeline shows. Never store raw details (they can contain account data)."""
    if event_type == "CONNECTION_ATTEMPTED" and isinstance(attempt_result, str):
        return {"result": attempt_result if attempt_result in ATTEMPT_RESULTS else "OTHER"}
    if not isinstance(details, dict):
        return None
    if event_type == "ACCOUNT_HOLDINGS_UPDATED":
        failed = sorted(
            {
                k if k in HOLDINGS_PARTS else "other"
                for k, v in details.items()
                if isinstance(v, dict) and v.get("success") is False
            }
        )
        return {"failed": failed} if failed else None
    return None


def verify_and_parse(raw_body: bytes, signature: str | None, now: datetime | None = None) -> dict[str, Any]:
    settings = get_settings()
    now = now or utcnow()
    try:
        payload = json.loads(raw_body)
    # RecursionError: a small body of deeply nested brackets ("[[[[...") exhausts the parser's
    # stack. It isn't a ValueError, and it happens before the signature check, so anyone could
    # turn it into a 500 without this.
    except (ValueError, RecursionError):
        raise WebhookRejected("invalid JSON") from None
    if not isinstance(payload, dict):
        raise WebhookRejected("payload is not an object")

    if not signature_valid(raw_body, payload, signature, settings.snaptrade_consumer_key):
        raise WebhookRejected("bad signature", status_code=401)

    if payload.get("schemaVersion") != "oauth_v1":
        raise WebhookRejected("unsupported schemaVersion")
    if payload.get("oauthClientId") != settings.snaptrade_client_id:
        raise WebhookRejected("wrong oauthClientId", status_code=403)

    ts = parse_timestamp(payload.get("eventTimestamp"))
    if ts is None:
        raise WebhookRejected("missing eventTimestamp")
    if now - ts > timedelta(seconds=settings.webhook_max_age_seconds):
        raise WebhookRejected("event too old (possible replay)")
    if ts - now > MAX_FUTURE_SKEW:
        raise WebhookRejected("event timestamp is in the future")

    # Tolerate the "webookId" misspelling seen in some of SnapTrade's examples.
    webhook_id = _short_id(payload.get("webhookId") or payload.get("webookId"))
    if webhook_id is None:
        raise WebhookRejected("missing or invalid webhookId")
    payload["webhookId"] = webhook_id
    payload["_parsed_timestamp"] = ts
    return payload


def store_event(db: Session, payload: dict[str, Any]) -> WebhookOutcome:
    event_type = str(payload.get("eventType") or "")
    if event_type not in TRACKED_EVENTS:
        return WebhookOutcome(False, "event type not tracked", event_type=event_type)

    # Validate like the other IDs: a non-string userId bound against the varchar column is a
    # type error on Postgres (500, so SnapTrade would retry forever).
    sub = _short_id(payload.get("userId"))
    user = db.scalars(select(User).where(User.snaptrade_sub == sub)).first() if sub else None
    if user is None:
        return WebhookOutcome(False, "unknown user", event_type=event_type)

    summary = summarize_details(event_type, payload.get("details"), payload.get("connectionAttemptedResult"))
    event = WebhookEvent(
        webhook_id=payload["webhookId"],
        user_id=user.id,
        event_type=event_type,
        connection_id=_short_id(payload.get("connectionId")),
        account_id=_short_id(payload.get("accountId")),
        event_timestamp=payload["_parsed_timestamp"],
        details_json=json.dumps(summary) if summary else None,
    )
    db.add(event)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return WebhookOutcome(False, "duplicate", user_id=user.id, event_type=event_type)
    # Log only non-sensitive fields.
    log.info("webhook stored type=%s webhook_id=%s", event_type, payload["webhookId"])
    return WebhookOutcome(True, "stored", user_id=user.id, event_type=event_type)
