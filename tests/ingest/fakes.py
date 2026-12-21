"""A fake Alpaca (bars, calendar, corporate actions) on httpx2.MockTransport.

No network. The fake records every request so tests can count and inspect them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx2
from pydantic import SecretStr

from kestrel_core.market_calendar import EXCHANGE_TZ
from kestrel_ingest.alpaca_http import AlpacaCredentials, RateLimiter, ReadOnlyAlpacaClient

FAKE_KEY_ID = "PKFAKEKEYID0000000000"
FAKE_SECRET = "fakeSecretValue/0123456789abcdefghijklmn"


def creds() -> AlpacaCredentials:
    return AlpacaCredentials(key_id=SecretStr(FAKE_KEY_ID), secret_key=SecretStr(FAKE_SECRET))


def et(d: date, hh: int, mm: int) -> datetime:
    return datetime.combine(d, time(hh, mm), tzinfo=EXCHANGE_TZ).astimezone(UTC)


def z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class FakeAlpaca:
    """Serves bars for every weekday (incl. holidays) 08:00-17:00 ET."""

    sessions: dict[date, tuple[str, str]] = field(default_factory=dict)
    actions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    page_size: int = 500
    bar_days: Callable[[date], bool] = lambda d: d.weekday() < 5
    requests: list[httpx2.Request] = field(default_factory=list)
    refuse_feed: str | None = None
    calendar_max_day: date | None = None
    respond: Callable[[httpx2.Request], httpx2.Response] | None = None  # overrides all

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def _bars(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        out = []
        d = start.astimezone(EXCHANGE_TZ).date()
        while d <= end.astimezone(EXCHANGE_TZ).date():
            if self.bar_days(d):
                t = et(d, 8, 0)
                stop = et(d, 17, 0)
                i = 0
                while t < stop:
                    if start <= t <= end:
                        p = 100.0 + i * 0.01
                        out.append(
                            {
                                "t": z(t),
                                "o": p,
                                "h": p + 0.05,
                                "l": p - 0.05,
                                "c": p + 0.01,
                                "v": 100 + i,
                                "n": 10,
                                "vw": p,
                            }
                        )
                    t += timedelta(minutes=1)
                    i += 1
            d += timedelta(days=1)
        return out

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.respond is not None:
            return self.respond(request)
        q = dict(request.url.params)
        path = request.url.path
        if path == "/v2/stocks/bars":
            if self.refuse_feed and q.get("feed") == self.refuse_feed:
                return httpx2.Response(403, json={"message": "subscription does not permit"})
            sym = q["symbols"]
            start = datetime.fromisoformat(q["start"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(q["end"].replace("Z", "+00:00"))
            bars = self._bars(start, end)
            off = int(q.get("page_token", "0"))
            size = min(int(q["limit"]), self.page_size)
            page = bars[off : off + size]
            nxt = str(off + size) if off + size < len(bars) else None
            return httpx2.Response(
                200, json={"bars": {sym: page} if page else {}, "next_page_token": nxt}
            )
        if path == "/v2/calendar":
            lo, hi = date.fromisoformat(q["start"]), date.fromisoformat(q["end"])
            if self.calendar_max_day is not None:
                hi = min(hi, self.calendar_max_day)
            rows = [
                {"date": d.isoformat(), "open": o, "close": c, "session_open": "0400"}
                for d, (o, c) in sorted(self.sessions.items())
                if lo <= d <= hi
            ]
            return httpx2.Response(200, json=rows)
        if path == "/v1/corporate-actions":
            lo, hi = date.fromisoformat(q["start"]), date.fromisoformat(q["end"])
            groups: dict[str, list[dict[str, Any]]] = {}
            for key, rows in self.actions.items():
                groups[key] = [r for r in rows if lo <= date.fromisoformat(r["ex_date"]) <= hi]
            return httpx2.Response(200, json={"corporate_actions": groups, "next_page_token": None})
        return httpx2.Response(404, json={"message": "not faked"})

    def client(self, **kw: Any) -> ReadOnlyAlpacaClient:
        kw.setdefault("sleep", lambda _s: None)
        kw.setdefault("limiter", RateLimiter(10_000, sleep=lambda _s: None))
        return ReadOnlyAlpacaClient(creds(), transport=httpx2.MockTransport(self.handler), **kw)


def weekday_sessions(
    start: date, end: date, holidays: set[date], early: set[date] | None = None
) -> dict[date, tuple[str, str]]:
    out, d = {}, start
    while d <= end:
        if d.weekday() < 5 and d not in holidays:
            out[d] = ("09:30", "13:00" if early and d in early else "16:00")
        d += timedelta(days=1)
    return out
