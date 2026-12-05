"""LOCAL DEVELOPMENT ONLY: fill the SQLite DB with a fake user whose connections are in
every state (healthy, stale, broken), so you can look at the dashboard without SnapTrade.

    uv run python -m scripts.seed_local

It prints a cookie to paste into your browser (DevTools -> Application -> Cookies).
Refuses to run against anything but SQLite, so it can never touch the Neon database.
"""

import sys
from datetime import timedelta

from app.config import get_settings
from app.db import SessionLocal
from app.models import AccountSnapshot, ConnectionSnapshot, User, WebhookEvent, utcnow
from app.security import cookie_name, create_session


def main() -> None:
    settings = get_settings()
    if not settings.database_url.startswith("sqlite"):
        sys.exit("Refusing to seed a non-SQLite database.")
    now = utcnow()
    with SessionLocal() as db:
        user = User(snaptrade_sub="local-demo-user", email="demo@example.com", email_verified=True, last_synced_at=now)
        db.add(user)
        db.flush()
        conns = [
            ("c-healthy", "Questrade", False, None, 3),
            ("c-stale", "Wealthsimple", False, None, 70),
            ("c-broken", "Interactive Brokers", True, now - timedelta(hours=26), 30),
        ]
        for cid, name, disabled, disabled_date, synced_hours in conns:
            db.add(
                ConnectionSnapshot(
                    user_id=user.id,
                    connection_id=cid,
                    brokerage_name=name,
                    disabled=disabled,
                    disabled_date=disabled_date,
                    created_date=now - timedelta(days=60),
                    last_checked_at=now,
                )
            )
            for i, kind in enumerate(("TFSA", "RRSP")):
                db.add(
                    AccountSnapshot(
                        user_id=user.id,
                        account_id=f"{cid}-{i}",
                        connection_id=cid,
                        name=f"{name} {kind}",
                        masked_number=f"****{4000 + i * 17}",
                        status="open",
                        holdings_last_sync=now - timedelta(hours=synced_hours + i),
                        transactions_last_sync=(now - timedelta(days=1)).date().isoformat(),
                        transactions_initial_sync_completed=True,
                    )
                )
        for n, (etype, cid, hours) in enumerate(
            [
                ("CONNECTION_BROKEN", "c-broken", 26),
                ("ACCOUNT_HOLDINGS_UPDATED", "c-healthy", 3),
                ("CONNECTION_FIXED", "c-healthy", 50),
            ]
        ):
            db.add(
                WebhookEvent(
                    webhook_id=f"seed-{user.id}-{n}",
                    user_id=user.id,
                    event_type=etype,
                    connection_id=cid,
                    event_timestamp=now - timedelta(hours=hours),
                )
            )
        cookie, _ = create_session(db, user_id=user.id)
        db.commit()
    print(f"{cookie_name(settings)}={cookie}")


if __name__ == "__main__":
    main()
