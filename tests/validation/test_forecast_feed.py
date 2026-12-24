"""The live feed is SIP, by name, in every job, and only bars the plan allows are asked for."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta

import httpx2
import pytest
from tests.validation import test_forecast_cloud as h
from tests.validation.forecast_cloud_history import after, steps
from tests.validation.test_guards import ROOT

from kestrel_ingest.downloader import SIP_LAG
from kestrel_lake.schemas import FORWARD_FEED
from kestrel_lake.snapshot import read_manifest
from kestrel_validation.forecast_daily import READY_AFTER

c = h.c  # the fixture
D1, D2, D4 = h.D1, h.D2, h.D4


def _bar_requests(c: h.Cloud) -> list[dict[str, str]]:
    return [dict(r.url.params) for r in c.alpaca.requests if r.url.path == "/v2/stocks/bars"]


def _swap_inner(c: h.Cloud, day: date, inner: bytes) -> None:
    """Another feed inside an otherwise consistent snapshot: every hash still matches."""
    m = read_manifest(c.forward, day)
    assert m is not None
    c.forward.data[f"snapshots/{day}/{m.attempt}/manifest.json"] = inner
    files = {**m.files, "manifest.json": hashlib.sha256(inner).hexdigest()}
    body = m.model_copy(update={"files": files}).model_dump_json(exclude_none=True)
    c.forward.data[f"snapshots/{day}.json"] = body.encode()


def test_the_jobs_name_one_feed_and_no_other() -> None:
    assert FORWARD_FEED == "sip"
    for p in (ROOT / "scripts").glob("forecast_*.py"):
        text = p.read_text()
        assert "iex" not in text.lower(), p.name
        assert 'feed="' not in text, p.name  # only the shared constant
    assert READY_AFTER > SIP_LAG > timedelta(minutes=15)


@pytest.mark.parametrize(("day", "close"), [(D1, 21), (D4, 18)])  # D4 closes early
def test_only_sip_bars_the_plan_allows_are_requested(c: h.Cloud, day: date, close: int) -> None:
    c.at(day, 19)
    assert c.run("ingest") == 0
    assert _bar_requests(c) == []  # one minute too early: nothing at all
    c.at(day, 20)
    assert c.run("ingest") == 0
    asked = _bar_requests(c)
    assert asked
    assert {q["feed"] for q in asked} == {"sip"}
    ends = {datetime.fromisoformat(q["end"].replace("Z", "+00:00")) for q in asked}
    assert max(ends) == c.clock.now() - SIP_LAG
    assert max(ends) >= datetime(day.year, day.month, day.day, close, tzinfo=c.clock.now().tzinfo)


def test_a_refused_feed_never_falls_back(c: h.Cloud, capsys: pytest.CaptureFixture[str]) -> None:
    c.alpaca.refuse_feed = "sip"
    c.at(D1, 20)
    assert c.run("ingest") == 1
    assert {q["feed"] for q in _bar_requests(c)} == {"sip"}
    assert h.alerts(capsys) == ["job_failed"]
    assert read_manifest(c.forward, D1) is None
    c.alpaca.refuse_feed = None  # the next scheduled run simply tries again
    c.at(D1, 30)
    assert c.run("ingest") == 0
    assert read_manifest(c.forward, D1) is not None


def test_a_passing_error_is_still_retried_within_the_run(c: h.Cloud) -> None:
    failed: list[str] = []

    def once(request: httpx2.Request) -> httpx2.Response:
        c.alpaca.respond = None
        failed.append(request.url.path)
        return httpx2.Response(503, json={"message": "busy"})

    c.alpaca.respond = once
    c.at(D1, 20)
    assert c.run("ingest") == 0
    assert len(failed) == 1


@pytest.mark.parametrize("inner", [{"feed": "iex"}, {}])
def test_no_job_uses_a_snapshot_of_another_feed(
    c: h.Cloud, capsys: pytest.CaptureFixture[str], inner: dict[str, str]
) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"))
    _swap_inner(c, D2, json.dumps(inner).encode())
    capsys.readouterr()
    ledger = dict(c.ledger.data)
    c.at(D2, 26)
    for cmd in ("forecast", "govern"):
        assert c.run(cmd) == 1, cmd
        assert len(h.alerts(capsys)) == 1, cmd
    assert (c.queue, c.ledger.data) == ([], ledger)
    c.at(h.D3, 20)  # ingest starts from the last snapshot: it must not build on this one
    assert c.run("ingest") == 1
    assert read_manifest(c.forward, h.D3) is None
