"""Edges of the official jobs: closures, the lock to the second, the clock change, what
happens when something cannot be read, and no use of anything after a day's close."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from scripts import forecast_cloud as job
from scripts import forecast_govern, governance_job
from tests.ingest.fakes import FAKE_SECRET, et
from tests.validation import test_forecast_cloud as h
from tests.validation.forecast_cloud_history import (
    after,
    official_day,
    restore,
    save,
    steps,
)

from kestrel_alerts.slack import SlackWebhookSink, load_webhook_url
from kestrel_core.config import ModeAssertionError
from kestrel_core.market_calendar import CalendarSnapshot, SessionSpec
from kestrel_lake.forward import load_forward_policy
from kestrel_lake.snapshot import fetch_snapshot, publish_snapshot, read_manifest
from kestrel_validation.forecast_data import ForwardInputs
from kestrel_validation.forecast_settings import recorded_settings

c = h.c  # the fixture
D1, D2, D3, D4 = h.D1, h.D2, h.D3, h.D4
D28, D29 = date(2026, 12, 28), date(2026, 12, 29)


def _close(cloud: h.Cloud, *days: date) -> None:
    """The exchange announces it will not open on ``days``."""
    for d in days:
        del cloud.alpaca.sessions[d]
    cloud.alpaca.bar_days = lambda d: d.weekday() < 5 and d not in days


# ------------------------------------------------------------------ closures
@pytest.mark.slow
def test_a_closure_after_a_holiday_weekend_is_voided_on_the_next_open_day(
    c: h.Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    after(c, 3)
    official_day(c, D4)  # its target is Monday the 28th
    capsys.readouterr()
    _close(c, D28)
    steps(c, D28, (20, "ingest"), (23, "govern"), (63, "govern"))
    assert c.of("void") == []
    official_day(c, D29)
    assert c.of("void") == [{"session": str(D28), "calendar_fetched_on": str(D29)}]
    assert c.of("missed") == []
    assert h.alerts(capsys) == ["void"]


@pytest.mark.slow
def test_two_closed_days_in_a_row_void_only_the_one_with_forecasts(
    c: h.Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    """D4 and Monday both close (with the holiday and weekend between)."""
    after(c, 3)
    capsys.readouterr()
    _close(c, D4, D28)
    for d in (D4, D28):
        steps(c, d, (20, "ingest"), (23, "govern"), (63, "govern"))
    official_day(c, D29)
    assert [v["session"] for v in c.of("void")] == [str(D4)]
    assert c.of("missed") == []  # neither closed day is one
    assert str(D28) not in {b["target_session"] for b in c.of("batch")}
    assert h.alerts(capsys) == ["void"]


@pytest.mark.slow
def test_a_closure_during_a_global_halt_is_voided_once_it_is_lifted(
    c: h.Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    after(c, 3)
    _close(c, D4)
    c.flags.set("global", True)
    capsys.readouterr()
    steps(c, D28, (20, "ingest"), (23, "govern"), (63, "govern"))
    assert c.of("void") == []
    assert "void" not in h.alerts(capsys)
    c.flags.set("global", False)
    official_day(c, D29)
    assert [v["session"] for v in c.of("void")] == [str(D4)]
    assert h.alerts(capsys) == ["void"]
    assert [m["data_session"] for m in c.of("missed")] == [str(D28)]
    assert str(D4) not in {r["session"] for r in c.of("resolution")}


@pytest.mark.slow
def test_a_session_whose_data_never_arrived_is_not_voided(c: h.Cloud) -> None:
    """It had a session by every calendar: forecasts for it wait, they are not thrown out."""
    after(c, 3)
    c.alpaca.bar_days = lambda d: d.weekday() < 5 and d != D4
    for d in (D4, D28):
        for minutes, cmd in ((20, "ingest"), (23, "govern"), (63, "govern")):
            c.at(d, minutes)
            c.run(cmd)
    assert c.of("void") == []
    assert str(D4) in {m["data_session"] for m in c.of("missed")}


# ------------------------------------------------------------------ the lock, to the second
@pytest.mark.parametrize("day", [D2, D4], ids=["regular close", "early close"])
@pytest.mark.slow
def test_both_jobs_stop_exactly_at_the_lock(
    c: h.Cloud, capsys: pytest.CaptureFixture[str], day: date
) -> None:
    after(c, 1 if day == D2 else 3)
    steps(c, day, (20, "ingest"), (23, "govern"))
    c.at(day, 60 + 1 / 60)
    assert c.run("forecast") == 0
    assert c.queue == []  # one second late: nothing is even sent
    c.at(day, 60)
    assert c.run("forecast") == 0
    assert len(c.queue) == 2  # exactly at the lock: sent
    sent = save(c)

    capsys.readouterr()
    assert c.run("govern") == 0  # and exactly at the lock: taken
    assert sum(b["data_session"] == str(day) for b in c.of("batch")) == 2
    assert (c.of("missed"), h.alerts(capsys)) == ([], [])

    restore(c, sent)
    c.at(day, 60 + 1 / 60)
    assert c.run("govern") == 1
    assert c.queue == []  # refused, not kept
    assert sum(b["data_session"] == str(day) for b in c.of("batch")) == 0
    assert [(m["data_session"], m["reason"]) for m in c.of("missed")] == [(str(day), "late")]
    assert h.alerts(capsys) == ["forecast_rejected", "missed"]


@pytest.mark.slow
def test_the_clock_change_moves_the_lock(
    c: h.Cloud, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Daylight saving starts 2027-03-14: Friday closes 21:00 UTC, Monday 20:00 UTC."""
    thu, before, after_ = date(2027, 3, 11), date(2027, 3, 12), date(2027, 3, 15)
    days = (date(2027, 3, 10), thu, before, after_)
    policy = load_forward_policy().model_copy(update={"forward_start": days[0]})
    monkeypatch.setattr(job, "load_forward_policy", lambda: policy)  # keeps the download small
    monkeypatch.setattr(forecast_govern, "load_forward_policy", lambda: policy)
    known = recorded_settings(job.CONFIG).sha256  # the moved start is this test's own
    monkeypatch.setattr(job, "new_settings_hash", lambda: known)
    c.alpaca.sessions = dict.fromkeys((*days, date(2027, 3, 16)), ("09:30", "16:00"))

    def at(day: date, minutes: float, cmd: str) -> None:
        c.clock.set(et(day, 16, 0) + timedelta(minutes=minutes))
        assert c.run(cmd) == 0, (day, minutes, cmd)

    assert c.run("init") == 0
    for d in days[:3]:
        for minutes, cmd in ((20, "ingest"), (23, "govern"), (26, "forecast"), (33, "govern")):
            at(d, minutes, cmd)
    for minutes, cmd in ((20, "ingest"), (23, "govern"), (26, "forecast")):
        at(after_, minutes, cmd)
    assert len(c.queue) == 2
    capsys.readouterr()
    c.clock.set(datetime(2027, 3, 15, 21, 0, 1, tzinfo=UTC))  # in time by winter's clock
    assert c.run("govern") == 1
    assert [(m["data_session"], m["reason"]) for m in c.of("missed")] == [(str(after_), "late")]
    cutoffs = {b["data_session"]: b["data_cutoff"] for b in c.of("batch")}
    assert cutoffs[str(before)] == "2027-03-12T21:00:00Z"
    assert str(after_) not in cutoffs
    assert h.alerts(capsys) == ["forecast_rejected", "missed"]


# ------------------------------------------------------------------ cannot be read: fail closed
def test_a_kill_switch_that_becomes_unreadable_mid_drain_refuses_the_rest(
    c: h.Cloud, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
    assert len(c.queue) == 2
    real = c.ledger.create

    def create(name: str, data: bytes) -> bool:
        ok = real(name, data)
        if name.startswith("forecasts/"):
            c.flags.fail_reads = True
        return ok

    monkeypatch.setattr(c.ledger, "create", create)
    capsys.readouterr()
    c.at(D2, 33)
    assert c.run("govern") == 1
    assert len(c.of("batch")) == 1
    assert c.queue == []
    assert h.alerts(capsys) == ["halted", "forecast_rejected"]


def test_an_unreadable_kill_switch_means_nothing_is_done_or_sent(
    c: h.Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
    c.flags.fail_reads = True
    queued = list(c.queue)
    capsys.readouterr()
    c.at(D2, 27)
    assert c.run("forecast") == 0
    assert c.queue == queued  # nothing more was sent
    c.at(D2, 33)
    assert c.run("govern") == 1
    assert (c.queue, c.of("batch")) == ([], [])
    assert h.alerts(capsys) == ["halted", "forecast_rejected"]
    steps(c, D2, (63, "govern"), (69, "digest"))
    assert c.posts == []


def test_a_corrupt_stored_object_stops_the_job_and_alerts(
    c: h.Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"))
    good = save(c)
    m = read_manifest(c.forward, D2)
    assert m is not None
    manifest, ready = f"snapshots/{D2}.json", f"state/{D2}/ready.json"
    data_file = f"snapshots/{D2}/{m.attempt}/{sorted(m.files)[0]}"
    unknown = b'{"session":"2026-12-22","versions":["%s"],"excluded":{}}' % (b"0" * 64)
    cases = [
        (manifest, b"{not json", ("ingest", "govern", "forecast")),
        (manifest, good.forward[f"snapshots/{D1}.json"], ("govern", "forecast")),  # other day
        (data_file, b"tampered", ("govern", "forecast")),
        (ready, b"{}", ("forecast",)),
        (ready, unknown, ("forecast",)),
    ]
    for name, data, commands in cases:
        for cmd in commands:
            restore(c, good)
            assert name in c.forward.data
            c.forward.data[name] = data
            keys = set(c.forward.data)
            capsys.readouterr()
            c.at(D2, 26)
            assert c.run(cmd) == 1, (name, cmd)
            own = (name, cmd) == (data_file, "govern")  # named, and kept as the day's reason
            assert h.alerts(capsys) == ["bad_snapshot" if own else "job_failed"], (name, cmd)
            new = {f"state/{D2}/stopped.json", f"state/{D2}/alerted-bad_snapshot.json"}
            assert set(c.forward.data) == keys | (new if own else set())
            assert (c.ledger.data, c.queue) == (good.ledger, [])


def test_a_corrupt_stored_calendar_decides_nothing(
    c: h.Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    after(c, 1)
    c.forward.data[f"snapshots/calendar-{D2}.json"] = b'{"sessions": []}'
    ledger = dict(c.ledger.data)
    capsys.readouterr()
    c.at(D2, 63)
    assert c.run("govern") == 1
    assert h.alerts(capsys) == ["job_failed"]
    assert c.ledger.data == ledger  # not even "missed": the day is unknown, not lost


@pytest.mark.parametrize(
    ("name", "value"),
    [("KESTREL_MODE", None), ("KESTREL_MODE", ""), ("KESTREL_MODE", "live"),
     ("KESTREL_MODE", "sk-FAKE-pasted-secret-000"),
     ("KESTREL_BROKER_BASE_URL", "https://api.alpaca.markets")],
)  # fmt: skip
def test_no_job_starts_outside_paper_mode(
    c: h.Cloud,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str | None,
) -> None:
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    starts: list[Callable[[], int]] = [
        *(lambda cmd=cmd: job.main([cmd]) for cmd in ("ingest", "forecast", "digest")),
        *(lambda cmd=cmd: governance_job.main([f"forecast-{cmd}"]) for cmd in ("govern", "init")),
    ]
    for start in starts:
        with pytest.raises(ModeAssertionError) as exc:
            start()
        said = str(exc.value) + "".join(capsys.readouterr())
        assert "sk-FAKE" not in said
        assert "https://api.alpaca" not in said  # the refused live URL is not echoed
    assert (c.asserted, c.forward.data, c.ledger.data, c.queue, c.posts) == ([], {}, {}, [], [])


TOKEN = "FAKEwebhookTOKEN0000000000"
WEBHOOK = f"https://hooks.slack.com/services/T000/B000/{TOKEN}"


def _sink(answer: Callable[[httpx2.Request], httpx2.Response]) -> Callable[[Any], Any]:
    return lambda _cfg: SlackWebhookSink(SecretStr(WEBHOOK), transport=httpx2.MockTransport(answer))


def _refuses(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError(f"cannot reach {request.url}", request=request)


def _echoes(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(500, text=f"bad hook {request.url}")


def _bad_secret(_cfg: Any) -> Any:
    bad = f"http://example.invalid/{TOKEN}".encode()
    return load_webhook_url("kestrel-agent-518402", accessor=lambda _r: bad)


def _unreadable_secret(_cfg: Any) -> Any:
    def access(_resource: str) -> bytes:
        raise RuntimeError(f"denied while holding {TOKEN}")

    return load_webhook_url("kestrel-agent-518402", accessor=access)


def test_a_failing_digest_never_prints_the_webhook(
    c: h.Cloud,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    after(c, 1)
    caplog.set_level("DEBUG")
    for slack in (_sink(_refuses), _sink(_echoes), _bad_secret, _unreadable_secret):
        c.forward.data.pop(f"digest_sent/{D1}.json", None)
        monkeypatch.setattr(job, "_slack", slack)
        capsys.readouterr()
        c.at(D1, 69)
        assert c.run("digest") == 1
        out = "".join(capsys.readouterr())
        assert '"kestrel_alert": "job_failed"' in out
        assert TOKEN not in out + caplog.text


@pytest.mark.parametrize("status", [None, 403], ids=["network error", "refused"])
def test_a_failing_ingest_never_prints_the_alpaca_secret(
    c: h.Cloud,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    status: int | None,
) -> None:
    def answer(request: httpx2.Request) -> httpx2.Response:
        if status is None:
            raise httpx2.ConnectError(f"headers {dict(request.headers)}", request=request)
        return httpx2.Response(status, json={"message": "no"})

    c.alpaca.respond = answer
    caplog.set_level("DEBUG")
    c.at(D2, 20)
    assert c.run("ingest") == 1
    out = "".join(capsys.readouterr())
    assert '"kestrel_alert": "job_failed"' in out
    assert FAKE_SECRET not in out + caplog.text


# ------------------------------------------------------------------ nothing after the close
@pytest.mark.slow
def test_later_sessions_in_the_snapshot_do_not_change_a_forecast(
    c: h.Cloud, tmp_path: Path
) -> None:
    """D2's snapshot is swapped for one that also holds D3: the same bytes are published,
    and governance, rebuilding from that tree, accepts them."""
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
    start = save(c)
    clean, c.queue = list(c.queue), []
    steps(c, D3, (20, "ingest"))
    later = read_manifest(c.forward, D3)
    assert later is not None
    fetch_snapshot(c.forward, later, tmp_path / "d3")
    # the first session only supplies a previous close
    assert ForwardInputs(tmp_path / "d3").history("QQQ", D3).days == (D2, D3)

    restore(c, start)
    del c.forward.data[f"snapshots/{D2}.json"]
    c.queue = []
    cal = CalendarSnapshot(
        later.calendar_start,
        later.calendar_end,
        tuple(SessionSpec(s.day, s.open, s.close) for s in later.sessions),
    )
    c.at(D2, 26)
    publish_snapshot(c.forward, tmp_path / "d3", D2, cal, c.clock.now())
    assert c.run("forecast") == 0
    assert c.queue == clean
    c.at(D2, 33)
    assert c.run("govern") == 0
    assert len(c.of("batch")) == 2


@pytest.mark.slow
def test_bars_after_the_close_do_not_change_a_forecast(c: h.Cloud) -> None:
    """The control (prices moved from 15:00) shows a price that was used would be noticed."""
    after(c, 1)
    start, real = save(c), c.alpaca._bars

    def publish(hour: int | None) -> list[bytes]:
        def moved(lo: datetime, hi: datetime) -> list[dict[str, Any]]:
            rows = real(lo, hi)
            for r in rows:
                t = datetime.fromisoformat(r["t"].replace("Z", "+00:00"))
                if hour is not None and t >= et(t.date(), hour, 0):
                    for k in ("o", "h", "l", "c", "vw"):
                        r[k] *= 1 + 0.05 * (t.minute % 2)
            return rows

        restore(c, start)
        c.alpaca._bars = moved  # type: ignore[method-assign,assignment]
        steps(c, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
        return list(c.queue)

    clean = publish(None)
    assert len(clean) == 2
    assert publish(16) == clean
    assert publish(15) != clean
