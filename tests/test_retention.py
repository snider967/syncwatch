"""Abandoned accounts (no tokens, no sign-in for 30 days) are deleted; monitored ones are kept."""

from datetime import timedelta

import respx
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import ConnectionSnapshot, OAuthToken, User, utcnow
from app.services.oauth import TokenResponse
from app.services.retention import SWEEP_BATCH, purge_abandoned_users
from app.services.tokens import save_tokens


def make_user(sub: str, days_since_login: int, with_tokens: bool) -> int:
    with SessionLocal() as db:
        user = User(snaptrade_sub=sub, last_login_at=utcnow() - timedelta(days=days_since_login))
        db.add(user)
        db.flush()
        db.add(ConnectionSnapshot(user_id=user.id, connection_id=f"c-{sub}"))
        if with_tokens:
            save_tokens(db, user.id, TokenResponse("a", "r", 60, "read", raw={}))
        db.commit()
        return user.id


def remaining_subs() -> set[str]:
    with SessionLocal() as db:
        return set(db.scalars(select(User.snaptrade_sub)))


def test_only_tokenless_long_inactive_users_are_deleted() -> None:
    make_user("abandoned", 31, with_tokens=False)
    make_user("recent-no-tokens", 5, with_tokens=False)
    make_user("monitored-old", 200, with_tokens=True)
    with SessionLocal() as db:
        assert purge_abandoned_users(db, utcnow()) == 1
        db.commit()
    assert remaining_subs() == {"recent-no-tokens", "monitored-old"}
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ConnectionSnapshot)) == 2


def test_sweep_is_bounded_per_call() -> None:
    for i in range(SWEEP_BATCH + 5):
        make_user(f"old-{i}", 40, with_tokens=False)
    with SessionLocal() as db:
        assert purge_abandoned_users(db, utcnow()) == SWEEP_BATCH
        db.commit()
    assert len(remaining_subs()) == 5


def test_sign_in_attempts_run_the_sweep(client: TestClient, snaptrade: respx.MockRouter) -> None:
    make_user("abandoned", 31, with_tokens=False)
    client.get("/auth/login")
    assert remaining_subs() == set()


def test_monitored_users_keep_their_tokens() -> None:
    uid = make_user("monitored", 365, with_tokens=True)
    with SessionLocal() as db:
        purge_abandoned_users(db, utcnow())
        db.commit()
        assert db.get(OAuthToken, uid) is not None
