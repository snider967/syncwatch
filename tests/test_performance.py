"""Query-count regression tests: work per page must not grow with the number of connections (N+1)."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import event

from app.db import SessionLocal, engine
from app.models import AccountSnapshot, ConnectionSnapshot, User, WebhookEvent, utcnow
from app.services import sync as sync_service
from app.services.snaptrade_api import Account, Connection, SnapTradeApi


@contextmanager
def count_queries() -> Iterator[list[str]]:
    statements: list[str] = []

    def before(conn, cursor, statement, params, context, executemany):  # type: ignore[no-untyped-def]
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", before)


def seed(n: int) -> int:
    with SessionLocal() as db:
        user = User(snaptrade_sub=f"perf-{n}")
        db.add(user)
        db.flush()
        for i in range(n):
            db.add(ConnectionSnapshot(user_id=user.id, connection_id=f"c{i}", brokerage_name=f"B{i}"))
            db.add(AccountSnapshot(user_id=user.id, account_id=f"a{i}", connection_id=f"c{i}"))
            db.add(
                WebhookEvent(
                    webhook_id=f"w{n}-{i}",
                    user_id=user.id,
                    event_type="CONNECTION_FIXED",
                    connection_id=f"c{i}",
                    event_timestamp=utcnow(),
                )
            )
        db.commit()
        return user.id


def dashboard_queries(n: int) -> int:
    uid = seed(n)
    with SessionLocal() as db, count_queries() as q:
        sync_service.build_dashboard(db, uid)
        sync_service.recent_events(db, uid)
    return len(q)


def test_dashboard_query_count_is_constant() -> None:
    assert dashboard_queries(2) == dashboard_queries(20)


class FakeApi(SnapTradeApi):
    def __init__(self, n: int):
        self.n = n

    def list_connections(self, access_token: str) -> list[Connection]:
        return [Connection(f"c{i}", f"B{i}", None, False, False, False, None, None) for i in range(self.n)]

    def list_accounts(self, access_token: str) -> list[Account]:
        return [
            Account(f"a{i}", f"c{i}", "investment", None, None, "open", utcnow(), None, True) for i in range(self.n)
        ]


def sync_queries(n: int) -> int:
    from app.services.oauth import TokenResponse
    from app.services.tokens import save_tokens

    uid = seed(n)
    with SessionLocal() as db:
        save_tokens(db, uid, TokenResponse("a", "r", 3600, "read", raw={}))
        db.commit()
    with SessionLocal() as db, count_queries() as q:
        sync_service.refresh_user_snapshots(db, uid, api=FakeApi(n))
    # INSERT/UPDATE statements scale with changed rows by nature; reads must not.
    return sum(1 for s in q if s.lstrip().upper().startswith("SELECT"))


def test_sync_read_queries_are_constant() -> None:
    assert sync_queries(2) == sync_queries(20)
