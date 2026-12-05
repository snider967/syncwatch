"""Webhook receiver: signature, schema, replay window, idempotency, unknown users."""

import base64
import hashlib
import hmac
import json
from datetime import timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal
from app.models import User, WebhookEvent, utcnow
from app.services.webhooks import canonical_json

KEY = "test-consumer-key"


def payload(**overrides: Any) -> dict[str, Any]:
    p: dict[str, Any] = {
        "schemaVersion": "oauth_v1",
        "webhookId": "wh-1",
        "oauthClientId": "test-client",
        "eventTimestamp": utcnow().isoformat(),
        "userId": "sub-1",
        "eventType": "CONNECTION_BROKEN",
        "brokerageId": "b-1",
        "connectionId": "conn-1",
    }
    p.update(overrides)
    return p


def sign(body: bytes) -> str:
    return base64.b64encode(hmac.new(KEY.encode(), body, hashlib.sha256).digest()).decode()


def send(client: TestClient, p: dict[str, Any], signature: str | None = None, raw: bytes | None = None) -> Any:
    # Send non-canonical JSON (spaces, unsorted) to prove we canonicalize before verifying.
    body = raw if raw is not None else json.dumps(p, indent=2).encode()
    sig = signature if signature is not None else sign(canonical_json(json.loads(body)))
    return client.post(
        "/webhooks/snaptrade", content=body, headers={"Signature": sig, "Content-Type": "application/json"}
    )


def add_user() -> int:
    with SessionLocal() as db:
        u = User(snaptrade_sub="sub-1")
        db.add(u)
        db.commit()
        return u.id


def events() -> list[WebhookEvent]:
    with SessionLocal() as db:
        return list(db.scalars(select(WebhookEvent)))


def test_valid_webhook_is_stored(client: TestClient) -> None:
    add_user()
    resp = send(client, payload())
    assert resp.status_code == 200 and resp.json()["result"] == "stored"
    [e] = events()
    assert e.event_type == "CONNECTION_BROKEN" and e.connection_id == "conn-1"


def test_signature_over_raw_body_is_also_accepted(client: TestClient) -> None:
    add_user()
    body = json.dumps(payload()).encode()
    resp = send(client, {}, signature=sign(body), raw=body)
    assert resp.status_code == 200 and resp.json()["result"] == "stored"


def test_bad_signature_is_rejected(client: TestClient) -> None:
    add_user()
    resp = send(client, payload(), signature=base64.b64encode(b"x" * 32).decode())
    assert resp.status_code == 401
    assert events() == []


def test_missing_signature_is_rejected(client: TestClient) -> None:
    body = json.dumps(payload()).encode()
    resp = client.post("/webhooks/snaptrade", content=body)
    assert resp.status_code == 401


def test_tampered_body_is_rejected(client: TestClient) -> None:
    add_user()
    original = payload()
    sig = sign(canonical_json(original))
    tampered = dict(original, eventType="CONNECTION_FIXED")
    assert send(client, tampered, signature=sig).status_code == 401


def test_old_event_is_rejected_as_replay(client: TestClient) -> None:
    add_user()
    old = (utcnow() - timedelta(seconds=301)).isoformat()
    resp = send(client, payload(eventTimestamp=old))
    assert resp.status_code == 400 and "too old" in resp.json()["error"]


def test_future_event_is_rejected(client: TestClient) -> None:
    add_user()
    future = (utcnow() + timedelta(minutes=10)).isoformat()
    assert send(client, payload(eventTimestamp=future)).status_code == 400


def test_duplicate_webhook_is_ignored(client: TestClient) -> None:
    add_user()
    assert send(client, payload()).json()["result"] == "stored"
    second = send(client, payload())
    assert second.status_code == 200 and second.json()["result"] == "duplicate"
    assert len(events()) == 1


def test_misspelled_webook_id_is_tolerated(client: TestClient) -> None:
    add_user()
    p = payload()
    p["webookId"] = p.pop("webhookId")
    assert send(client, p).json()["result"] == "stored"


def test_wrong_client_id_is_rejected(client: TestClient) -> None:
    add_user()
    assert send(client, payload(oauthClientId="another-app")).status_code == 403


def test_api_key_schema_is_rejected(client: TestClient) -> None:
    p = payload()
    del p["schemaVersion"]
    assert send(client, p).status_code == 400


def test_unknown_user_is_acknowledged_but_not_stored(client: TestClient) -> None:
    resp = send(client, payload(userId="stranger"))
    assert resp.status_code == 200 and resp.json()["result"] == "unknown user"
    assert events() == []


def test_holdings_failures_are_summarized_not_stored_raw(client: TestClient) -> None:
    add_user()
    p = payload(
        eventType="ACCOUNT_HOLDINGS_UPDATED",
        accountId="acct-1",
        details={
            "positions": {"success": False, "error": "Brokerage API down, account 123456789"},
            "balances": {"success": True, "error": None},
        },
    )
    send(client, p)
    [e] = events()
    assert e.details_json == json.dumps({"failed": ["positions"]})
    assert "123456789" not in (e.details_json or "")


def test_untracked_event_is_acknowledged(client: TestClient) -> None:
    add_user()
    assert send(client, payload(eventType="TRADE_UPDATE")).json()["result"] == "event type not tracked"


def test_invalid_json_is_rejected(client: TestClient) -> None:
    assert client.post("/webhooks/snaptrade", content=b"{not json", headers={"Signature": "x"}).status_code == 400
