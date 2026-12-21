"""Corporate actions (splits and cash dividends) for the adjusted view.

GET https://data.alpaca.markets/v1/corporate-actions with ``types`` in the
documented singular form; the response groups rows under plural keys
(``forward_splits``, ``reverse_splits``, ``cash_dividends``). Fetched one
calendar year at a time to keep each query small.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import date
from typing import Any, Final

import pyarrow as pa

from kestrel_ingest.alpaca_http import CORPORATE_ACTIONS_URL, ReadOnlyAlpacaClient

__all__ = [
    "ACTION_SCHEMA",
    "CorporateActionParseError",
    "fetch_corporate_actions",
    "parse_actions",
]

TYPES_PARAM: Final = "forward_split,reverse_split,cash_dividend"
_GROUPS: Final = {
    "forward_splits": "forward_split",
    "reverse_splits": "reverse_split",
    "cash_dividends": "cash_dividend",
}
PAGE_LIMIT: Final = 1000

ACTION_SCHEMA: Final = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("type", pa.string(), nullable=False),
        pa.field("ex_date", pa.date32(), nullable=False),
        pa.field("process_date", pa.date32(), nullable=True),
        pa.field("old_rate", pa.float64(), nullable=True),
        pa.field("new_rate", pa.float64(), nullable=True),
        pa.field("cash_rate", pa.float64(), nullable=True),
        pa.field("special", pa.bool_(), nullable=True),
    ]
)


class CorporateActionParseError(ValueError):
    """A corporate-action row did not match the documented shape."""


def _date(row: dict[str, Any], key: str, *, required: bool) -> date | None:
    v = row.get(key)
    if v is None and not required:
        return None
    if not isinstance(v, str):
        raise CorporateActionParseError(f"{key} missing or not a string")
    try:
        return date.fromisoformat(v)
    except ValueError:
        raise CorporateActionParseError(f"{key} is not YYYY-MM-DD") from None


def _rate(row: dict[str, Any], key: str) -> float:
    v = row.get(key)
    if isinstance(v, bool) or not isinstance(v, int | float) or v <= 0:
        raise CorporateActionParseError(f"{key} missing or not a positive number")
    return float(v)


def parse_actions(body: Any, symbols: Iterable[str]) -> list[dict[str, Any]]:
    wanted = set(symbols)
    if not isinstance(body, dict) or not isinstance(body.get("corporate_actions"), dict):
        raise CorporateActionParseError("response has no corporate_actions object")
    groups = body["corporate_actions"]
    out: list[dict[str, Any]] = []
    for key, typ in _GROUPS.items():
        rows = groups.get(key) or []
        if not isinstance(rows, list):
            raise CorporateActionParseError(f"{key} is not a list")
        for row in rows:
            if not isinstance(row, dict):
                raise CorporateActionParseError("action row is not an object")
            sym, rid = row.get("symbol"), row.get("id")
            if not isinstance(sym, str) or not isinstance(rid, str):
                raise CorporateActionParseError("action row missing id or symbol")
            if sym not in wanted:
                continue
            rec: dict[str, Any] = {
                "id": rid,
                "symbol": sym,
                "type": typ,
                "ex_date": _date(row, "ex_date", required=True),
                "process_date": _date(row, "process_date", required=False),
                "old_rate": None,
                "new_rate": None,
                "cash_rate": None,
                "special": None,
            }
            if typ == "cash_dividend":
                rec["cash_rate"] = _rate(row, "rate")
                special = row.get("special")
                rec["special"] = special if isinstance(special, bool) else None
            else:
                rec["old_rate"] = _rate(row, "old_rate")
                rec["new_rate"] = _rate(row, "new_rate")
            out.append(rec)
    return out


def fetch_corporate_actions(
    client: ReadOnlyAlpacaClient, symbols: list[str], start: date, end: date
) -> Iterator[dict[str, Any]]:
    """Yield actions for ``symbols`` with dates in [start, end], one year per query."""
    year = start.year
    while year <= end.year:
        lo = max(start, date(year, 1, 1))
        hi = min(end, date(year, 12, 31))
        params: dict[str, str | int] = {
            "symbols": ",".join(symbols),
            "types": TYPES_PARAM,
            "start": lo.isoformat(),
            "end": hi.isoformat(),
            "limit": PAGE_LIMIT,
            "sort": "asc",
        }
        seen: set[str] = set()
        while True:
            body = client.get_json(CORPORATE_ACTIONS_URL, params)
            yield from parse_actions(body, symbols)
            token = body.get("next_page_token") if isinstance(body, dict) else None
            if not token:
                break
            if not isinstance(token, str) or token in seen:
                raise CorporateActionParseError("pagination token repeated or invalid")
            seen.add(token)
            params["page_token"] = token
        year += 1
