"""Read-only calls to SnapTrade's data API with an OAuth bearer token.

Per the OAuth guide: send only `Authorization: Bearer <access_token>`. No clientId,
consumerKey, userId, userSecret, timestamp or Signature, and never the id_token.

Endpoints (both marked as supporting the "oauth" auth mode in SnapTrade's SDK):
* GET /authorizations  -> list of connections (`disabled`, `disabled_date`, `brokerage`)
* GET /accounts/all    -> {"results": [...]} accounts across connections, with `sync_status`
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from app.config import get_settings
from app.services.tokens import ApiUnauthorized


class SnapTradeApiError(RuntimeError):
    pass


@dataclass
class Connection:
    id: str
    brokerage_name: str
    brokerage_logo_url: str | None
    brokerage_degraded: bool
    brokerage_maintenance: bool
    disabled: bool
    disabled_date: datetime | None
    created_date: datetime | None


@dataclass
class Account:
    id: str
    connection_id: str
    kind: str
    name: str | None
    masked_number: str | None
    status: str | None
    holdings_last_sync: datetime | None
    transactions_last_sync: str | None
    transactions_initial_sync_completed: bool | None


def parse_timestamp(value: Any) -> datetime | None:
    """SnapTrade uses both '2024-06-28T18:42:46Z' and '2024-06-28 18:42:46.561408+00:00'."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # OverflowError: a valid string at the edge of the calendar with an offset
        # ("9999-12-31T23:59:59-23:59") can't be converted to UTC.
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _no_nul(value: str) -> str:
    """Postgres can't store NUL in a text column; one in API data would fail the whole sync."""
    return value.replace("\x00", "")


def _mask(number: Any) -> str | None:
    # The API already masks (e.g. "****8443"); re-mask defensively so a full number is never shown.
    if not isinstance(number, str) or not number:
        return None
    return "****" + _no_nul(number)[-4:]


def _text(value: Any, max_len: int) -> str | None:
    """A string that fits its DB column, or None. API data is trusted, but not to fit our schema."""
    if not isinstance(value, str):
        return None
    return _no_nul(value)[:max_len] or None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _https_url(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith("https://") and len(value) <= 1024:
        return value
    return None


def _date_only(value: Any) -> str | None:
    """Transactions sync is documented as YYYY-MM-DD; accept a full timestamp by keeping the date."""
    if isinstance(value, str) and len(value) >= 10 and value[4] == "-" and value[7] == "-":
        return _no_nul(value[:10])
    return None


def parse_connection(item: dict[str, Any]) -> Connection:
    brokerage = _dict(item.get("brokerage"))
    return Connection(
        id=_no_nul(str(item["id"]))[:64],
        brokerage_name=_text(brokerage.get("display_name"), 255)
        or _text(brokerage.get("name"), 255)
        or "Unknown brokerage",
        brokerage_logo_url=_https_url(brokerage.get("aws_s3_square_logo_url"))
        or _https_url(brokerage.get("aws_s3_logo_url")),
        brokerage_degraded=brokerage.get("is_degraded") is True,
        brokerage_maintenance=brokerage.get("maintenance_mode") is True,
        disabled=item.get("disabled") is True,
        disabled_date=parse_timestamp(item.get("disabled_date")),
        created_date=parse_timestamp(item.get("created_date")),
    )


def parse_account(item: dict[str, Any]) -> Account:
    sync = _dict(item.get("sync_status"))
    # Holdings freshness = most recent of the per-data-type sync times the institution reports.
    # Which keys exist depends on the account kind (deposit accounts have no positions/orders).
    holdings_times = [t for t in (parse_timestamp(v) for k, v in sync.items() if k != "transactions") if t is not None]
    tx = _dict(sync.get("transactions"))
    initial = tx.get("initial_sync_completed")
    return Account(
        id=_no_nul(str(item["id"]))[:64],
        connection_id=_no_nul(str(item.get("connection_id") or item.get("brokerage_authorization") or ""))[:64],
        kind=_text(item.get("kind"), 32) or "investment",
        name=_text(item.get("display_name"), 255) or _text(item.get("name"), 255),
        masked_number=_mask(item.get("masked_account_number") or item.get("number")),
        status=_text(item.get("status"), 32),
        holdings_last_sync=max(holdings_times) if holdings_times else None,
        transactions_last_sync=_date_only(tx.get("last_successful_sync")),
        transactions_initial_sync_completed=initial if isinstance(initial, bool) else None,
    )


class SnapTradeApi:
    def __init__(self, http: httpx.Client | None = None):
        # Listing accounts can be slow; connecting shouldn't be.
        self._http = http or httpx.Client(timeout=httpx.Timeout(20.0, connect=5.0))

    def _get(self, path: str, access_token: str) -> Any:
        url = f"{get_settings().snaptrade_api_base.rstrip('/')}{path}"
        try:
            resp = self._http.get(
                url, headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
            )
        except httpx.HTTPError as exc:
            raise SnapTradeApiError("Could not reach SnapTrade.") from exc
        if resp.status_code == 401:
            raise ApiUnauthorized()
        if resp.status_code == 429:
            raise SnapTradeApiError("SnapTrade rate limit reached; try again shortly.")
        if resp.status_code >= 400:
            raise SnapTradeApiError(f"SnapTrade returned {resp.status_code} for {path}.")
        try:
            return resp.json()
        except ValueError as exc:
            raise SnapTradeApiError("SnapTrade returned a non-JSON response.") from exc

    def list_connections(self, access_token: str) -> list[Connection]:
        data = self._get("/authorizations", access_token)
        if not isinstance(data, list):
            raise SnapTradeApiError("Unexpected response shape from /authorizations.")
        return [parse_connection(item) for item in data if isinstance(item, dict) and item.get("id")]

    def list_accounts(self, access_token: str) -> list[Account]:
        data = self._get("/accounts/all", access_token)
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            raise SnapTradeApiError("Unexpected response shape from /accounts/all.")
        return [parse_account(item) for item in results if isinstance(item, dict) and item.get("id")]


snaptrade_api = SnapTradeApi()
