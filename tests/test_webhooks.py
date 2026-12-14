"""Webhook receiver: signature, schema, replay window, idempotency, unknown users."""

import base64
import hashlib
import hmac
import json
from datetime import timedelta
from typing import Any

import pytest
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
    old = (utcnow() - timedelta(hours=4, seconds=1)).isoformat()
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


def test_zulu_timestamp_format_from_openapi_example_is_accepted(client: TestClient) -> None:
    add_user()
    ts = utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"  # e.g. 2026-08-18T14:31:55.858Z
    assert send(client, payload(eventTimestamp=ts)).json()["result"] == "stored"


def test_canonical_json_matches_snaptrade_python_example_with_non_ascii() -> None:
    # SnapTrade's example uses json.dumps(sort_keys=True, separators=(",", ":")) with the default
    # ensure_ascii=True, so "é" must be signed as "\u00e9", not as raw UTF-8.
    p = {"b": 1, "a": {"name": "Société Générale"}}
    assert canonical_json(p) == rb'{"a":{"name":"Soci\u00e9t\u00e9 G\u00e9n\u00e9rale"},"b":1}'


def test_retry_thirty_minutes_later_is_accepted(client: TestClient) -> None:
    # SnapTrade's first retry comes 30 minutes after a failed delivery, with the original timestamp.
    add_user()
    late = (utcnow() - timedelta(minutes=31)).isoformat()
    assert send(client, payload(eventTimestamp=late)).json()["result"] == "stored"


def test_late_broken_event_does_not_override_newer_snapshot(client: TestClient) -> None:
    """A delayed CONNECTION_BROKEN older than our last check must not flip the status."""
    from app.models import ConnectionSnapshot
    from app.services.sync import build_dashboard

    uid = add_user()
    with SessionLocal() as db:
        db.add(ConnectionSnapshot(user_id=uid, connection_id="conn-1", brokerage_name="X", last_checked_at=utcnow()))
        db.commit()
    late = (utcnow() - timedelta(hours=2)).isoformat()
    send(client, payload(eventTimestamp=late))
    with SessionLocal() as db:
        [health] = build_dashboard(db, uid)
    assert health.status.value == "healthy"


def test_signature_checker_script(tmp_path: Any, capsys: Any) -> None:
    from scripts.check_webhook_signature import main

    body = json.dumps(payload(), indent=2).encode()
    f = tmp_path / "body.json"
    f.write_bytes(body)
    assert main(["x", str(f), sign(canonical_json(json.loads(body)))]) == 0
    out = capsys.readouterr().out
    assert out.count(" MATCH") == 1
    assert "The app's canonical check works" in out
    assert main(["x", str(f), sign(body)]) == 0
    assert "SnapTrade signs the raw body" in capsys.readouterr().out
    assert main(["x", str(f), "nope"]) == 1


def test_signature_checker_finds_a_different_key_or_encoding(tmp_path: Any, capsys: Any) -> None:
    # B3 is settled from a single captured delivery, so the script must spot any plausible scheme,
    # not just the one the app expects (consumer key, base64).
    from scripts.check_webhook_signature import main

    f = tmp_path / "body.json"
    f.write_bytes(json.dumps(payload()).encode())
    hex_with_secret = hmac.new(b"test-secret", f.read_bytes(), hashlib.sha256).hexdigest()
    assert main(["x", str(f), hex_with_secret]) == 0
    out = capsys.readouterr().out
    assert "signs differently" in out and "('raw body bytes', 'client secret', 'hex')" in out

    # A truncated capture and a pasted non-ASCII character report "no match" instead of crashing.
    f.write_bytes(b'{"webhookId": "w-1", "type"')
    assert main(["x", str(f), "sig" + chr(0x2019)]) == 1
    out = capsys.readouterr().out
    assert "isn't valid JSON" in out and "Nothing matches" in out


def test_overlong_or_odd_ids_do_not_crash_storage(client: TestClient) -> None:
    add_user()
    resp = send(client, payload(webhookId="w-ok", connectionId="x" * 500, accountId=12345))
    assert resp.status_code == 200 and resp.json()["result"] == "stored"
    [e] = events()
    assert e.connection_id is None and e.account_id is None


def test_deeply_nested_json_is_rejected_not_a_500(client: TestClient) -> None:
    # Fits under the 64 KiB cap, but exhausts the JSON parser's stack (RecursionError).
    resp = client.post("/webhooks/snaptrade", content=b"[" * 60_000, headers={"Signature": "x"})
    assert resp.status_code == 400 and resp.json()["error"] == "invalid JSON"


def test_nul_in_ids_does_not_reach_the_database(client: TestClient) -> None:
    add_user()
    assert send(client, payload(webhookId="w\x001")).status_code == 400
    resp = send(client, payload(webhookId="w-2", connectionId="c\x001", accountId="a\x00"))
    assert resp.status_code == 200 and resp.json()["result"] == "stored"
    [e] = events()
    assert e.connection_id is None and e.account_id is None


@pytest.mark.parametrize("user_id", [12345, ["sub-1"], {"id": "sub-1"}, "s" * 65, "sub-1\x00"])
def test_odd_user_id_is_treated_as_unknown_user(client: TestClient, user_id: Any) -> None:
    add_user()
    resp = send(client, payload(userId=user_id))
    assert resp.status_code == 200 and resp.json()["result"] == "unknown user"
    assert events() == []


def test_overlong_webhook_id_is_rejected_cleanly(client: TestClient) -> None:
    add_user()
    resp = send(client, payload(webhookId="w" * 65))
    assert resp.status_code == 400 and "webhookId" in resp.json()["error"]


def test_unknown_holdings_parts_are_stored_as_other(client: TestClient) -> None:
    add_user()
    send(
        client,
        payload(
            eventType="ACCOUNT_HOLDINGS_UPDATED",
            details={"positions": {"success": False}, "secret_field_name": {"success": False}},
        ),
    )
    [e] = events()
    assert e.details_json == json.dumps({"failed": ["other", "positions"]})


def _on_event_loop() -> bool:
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_webhook_database_work_runs_off_the_event_loop(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # The handler is async; a synchronous DB call inside it would stall every other request while
    # the database answers (a waking Neon compute can take seconds).
    from app.services import webhooks as webhook_service

    real = webhook_service.store_event
    seen: list[bool] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(_on_event_loop())
        return real(*args, **kwargs)

    monkeypatch.setattr(webhook_service, "store_event", spy)
    add_user()
    assert send(client, payload()).json()["result"] == "stored"
    assert seen == [False]


def test_error_page_viewer_lookup_runs_off_the_event_loop(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # During a DB outage (the likely cause of a 500) this lookup can wait 10 s for a connection.
    import app.main as main

    real = main.get_viewer
    seen: list[bool] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(_on_event_loop())
        return real(*args, **kwargs)

    monkeypatch.setattr(main, "get_viewer", spy)
    assert client.get("/no-such-page").status_code == 404
    assert seen == [False]


@pytest.mark.parametrize("variant", ["canonical", "raw"])
def test_log_says_which_signature_variant_matched(
    client: TestClient, caplog: pytest.LogCaptureFixture, variant: str
) -> None:
    # D-011 accepts both until a real delivery shows which one SnapTrade signs (B3).
    add_user()
    body = json.dumps(payload()).encode()  # ", " separators: never canonical, so only one variant matches
    sig = sign(canonical_json(json.loads(body))) if variant == "canonical" else sign(body)
    with caplog.at_level("INFO", logger="syncwatch.webhooks"):
        assert send(client, {}, signature=sig, raw=body).status_code == 200
    assert f"signature matched: {variant}" in caplog.messages  # exact: "canonical+raw" must not pass
