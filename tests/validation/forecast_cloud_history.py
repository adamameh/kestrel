"""Saved states of the fake cloud (test_forecast_cloud.Cloud), so that the official days
before an edge case are run once and copied, not run again for every test."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from tests.validation import test_forecast_cloud as h

from kestrel_core.audit import InMemoryAuditLog


@dataclass(frozen=True)
class State:
    forward: dict[str, bytes]
    ledger: dict[str, bytes]
    queue: tuple[bytes, ...]
    now: datetime


def save(c: h.Cloud) -> State:
    return State(dict(c.forward.data), dict(c.ledger.data), tuple(c.queue), c.clock.now())


def restore(c: h.Cloud, s: State) -> None:
    c.forward.data, c.ledger.data = dict(s.forward), dict(s.ledger)
    c.queue, c.posts = list(s.queue), []
    c.clock.set(s.now)
    c.audit = InMemoryAuditLog(c.clock)


def steps(c: h.Cloud, day: date, *todo: tuple[int, str]) -> None:
    for minutes, cmd in todo:
        c.at(day, minutes)
        assert c.run(cmd) == 0, (day, minutes, cmd)


def official_day(c: h.Cloud, day: date) -> None:
    """The passes that matter to the ledger, without the repeats and the digest."""
    steps(c, day, (20, "ingest"), (23, "govern"), (26, "forecast"), (33, "govern"), (63, "govern"))


_DAYS = (h.D1, h.D2, h.D3)
_SAVED: dict[int, State] = {}


def after(c: h.Cloud, days: int) -> None:
    """A fresh ``c`` as it is after init and the first ``days`` official days."""
    have = max((n for n in _SAVED if n <= days), default=None)
    if have is None:
        assert c.run("init") == 0
        _SAVED[0], have = save(c), 0
    restore(c, _SAVED[have])
    for n in range(have, days):
        official_day(c, _DAYS[n])
        _SAVED[n + 1] = save(c)
