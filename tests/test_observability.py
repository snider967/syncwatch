"""Request logging never records query strings; unsafe production config refuses to start."""

import logging

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.observability import ConfigError, check_settings, validate_settings

GOOD = {
    "snaptrade_client_id": "c",
    "snaptrade_client_secret": "s",
    "snaptrade_consumer_key": "k",
    "token_encryption_key": "key",
    "session_secret": "x" * 40,
    "base_url": "https://syncwatch.example",
    "database_url": "postgresql://u:p@h/db",
}


def app_log(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("syncwatch"))


def test_request_log_has_path_but_never_query(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="syncwatch.request"):
        resp = client.get("/auth/callback", params={"code": "SECRET-CODE", "state": "SECRET-STATE"})
    text = app_log(caplog)
    assert "/auth/callback" in text
    assert "SECRET-CODE" not in text and "SECRET-STATE" not in text
    assert resp.headers["x-request-id"] in text


def test_sane_upstream_request_id_is_reused(client: TestClient) -> None:
    assert client.get("/", headers={"X-Request-ID": "render-abc12345"}).headers["x-request-id"] == "render-abc12345"


def test_weird_upstream_request_id_is_replaced(client: TestClient) -> None:
    rid = client.get("/", headers={"X-Request-ID": "bad id\nwith newline"}).headers["x-request-id"]
    assert rid != "bad id\nwith newline" and len(rid) == 16


def test_healthz_is_not_logged(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="syncwatch.request"):
        client.get("/healthz")
    assert "/healthz" not in app_log(caplog)


def test_good_production_config_has_no_problems() -> None:
    assert check_settings(Settings(**GOOD)) == []


@pytest.mark.parametrize(
    ("override", "fragment"),
    [
        ({"token_encryption_key": ""}, "TOKEN_ENCRYPTION_KEY"),
        ({"session_secret": "short"}, "SESSION_SECRET"),
        ({"database_url": "sqlite:///./x.db"}, "DATABASE_URL"),
        ({"base_url": "https://syncwatch.example/"}, "BASE_URL"),
    ],
)
def test_unsafe_production_config_refuses_to_start(override: dict[str, str], fragment: str) -> None:
    with pytest.raises(ConfigError, match=fragment):
        validate_settings(Settings(**{**GOOD, **override}))


def test_missing_snaptrade_credentials_only_warn_in_production(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        validate_settings(Settings(**{**GOOD, "snaptrade_client_secret": "", "snaptrade_consumer_key": ""}))
    assert "sign-in will be disabled" in caplog.text and "webhooks will be rejected" in caplog.text


def test_local_http_config_never_refuses_to_start() -> None:
    validate_settings(Settings(**{**GOOD, "base_url": "http://localhost:8000", "session_secret": ""}))


def test_framework_telemetry_is_disabled() -> None:
    from app.main import app

    cfg = app._telemetry  # type: ignore[attr-defined]
    assert cfg.get("tracing") is False and cfg.get("auto_configure") is False


REQUIRED = ("content-security-policy", "x-content-type-options", "referrer-policy", "x-frame-options", "cache-control")


def _assert_headers(resp: object) -> None:
    headers = resp.headers  # type: ignore[attr-defined]
    missing = [h for h in REQUIRED if h not in headers]
    assert not missing, f"{resp.status_code} response is missing {missing}"  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "status"),
    [
        ("get", "/", {}, 200),
        ("get", "/dashboard", {}, 303),
        ("get", "/auth/callback", {}, 400),
        ("post", "/webhooks/snaptrade", {"content": b"{}"}, 401),
        ("post", "/auth/logout", {"data": {"csrf_token": "x"}}, 403),
        ("get", "/nope", {}, 404),
        ("post", "/webhooks/snaptrade", {"content": b"x" * 70000}, 413),
    ],
)
def test_security_headers_on_every_kind_of_response(
    client: TestClient, method: str, path: str, kwargs: dict, status: int
) -> None:
    resp = getattr(client, method)(path, **kwargs)
    assert resp.status_code == status
    _assert_headers(resp)


def test_security_headers_on_rate_limited_responses(client: TestClient) -> None:
    from app.security import auth_limiter

    for _ in range(auth_limiter.limit):
        auth_limiter.allow("callback:testclient")
    resp = client.get("/auth/callback")
    assert resp.status_code == 429
    _assert_headers(resp)
