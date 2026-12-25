"""The official jobs (scripts/forecast_cloud.py; governance_job.py forecast-*) against one
fake bucket, queue, ledger, kill-switch store and Alpaca, with the owner's real frozen
forecasters. No network."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts import forecast_cloud as job
from scripts import forecast_govern, governance_job
from tests.ingest.fakes import FakeAlpaca

from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.kill_switch import InMemoryKillSwitchStore, KillSwitches
from kestrel_gcp.identity import IdentityError
from kestrel_gcp.submissions_pubsub import drain
from kestrel_lake import forward
from kestrel_validation import forecast_cloud as passes
from kestrel_validation import forecast_daily, stores
from kestrel_validation.chain_store import AppendOnlyAnchor, MemoryObjects
from kestrel_validation.forecast_ledger import ForecastEntry, forecast_store
from kestrel_validation.submissions import Outcome

D1, D2, D3, D4 = (date(2026, 12, d) for d in (21, 22, 23, 24))
SESSIONS = {
    **dict.fromkeys((D1, D2, D3), ("09:30", "16:00")),
    D4: ("09:30", "13:00"),  # early close, then a holiday and a weekend
    **{date(2026, 12, d): ("09:30", "16:00") for d in (28, 29, 30, 31)},
    **{date(2027, 1, d): ("09:30", "16:00") for d in range(4, 9)},
}
GOV = "kst-governance@kestrel-agent-518402.iam.gserviceaccount.com"

OWNED_BY_GOVERNANCE = {"govern", "init", "verify", "repair"}


class _Queue:
    def __init__(self, messages: list[bytes]) -> None:
        self.messages, self.out = messages, dict[str, bytes]()

    def pull(self, *, request: dict[str, Any], timeout: float) -> Any:  # noqa: ARG002
        new = [m for m in self.messages if m not in self.out.values()]
        got = {f"a{len(self.out) + i}": m for i, m in enumerate(new[: request["max_messages"]])}
        self.out |= got
        return SimpleNamespace(received_messages=[
            SimpleNamespace(ack_id=k, message=SimpleNamespace(data=m)) for k, m in got.items()
        ])  # fmt: skip

    def acknowledge(self, *, request: dict[str, Any]) -> None:
        for k in request["ack_ids"]:
            self.messages.remove(self.out[k])

    def modify_ack_deadline(self, *, request: dict[str, Any]) -> None:
        assert request["ack_deadline_seconds"] == 0


class Cloud:
    """Everything the four jobs share, plus what each was asked to do."""

    def __init__(self, root: Path) -> None:
        self.clock = FakeClock(datetime(2026, 12, 21, 12, tzinfo=UTC))
        self.alpaca = FakeAlpaca(sessions=dict(SESSIONS))
        self.forward, self.ledger = MemoryObjects(), MemoryObjects()
        self.audit = InMemoryAuditLog(self.clock)
        self.flags = InMemoryKillSwitchStore({"global": False, "forecasting": False})
        self.queue: list[bytes] = []
        self.posts: list[str] = []
        self.slack_down = False
        self.root = root
        self.running_as: str | None = None  # None: whoever the job wants to be
        self.asserted: list[str] = []

    def drain(self, decide: Callable[[bytes], tuple[Outcome, str]]) -> str | None:
        """The real drain on a queue that forgets a message only when it is acknowledged."""
        return drain(_Queue(self.queue), "s", decide).stopped

    def publish(self, raw: bytes) -> tuple[Outcome, str]:
        self.queue.append(raw)
        return Outcome.RECORDED, "id"

    def send(self, payload: Mapping[str, Any]) -> None:
        if self.slack_down:
            raise RuntimeError("slack returned HTTP 500")
        self.posts.append(str(payload["text"]))

    def runs_as(self, email: str) -> None:
        self.asserted.append(email)
        if self.running_as not in (None, email):
            raise IdentityError(f"running as {self.running_as}, but must run as {email}")

    def at(self, day: date, minutes: float) -> None:
        close = 21 if SESSIONS.get(day, ("", "16:00"))[1] == "16:00" else 18  # UTC, winter
        self.clock.set(datetime(day.year, day.month, day.day, close, tzinfo=UTC)
                       + timedelta(minutes=minutes))  # fmt: skip

    def run(self, *argv: str) -> int:
        shutil.rmtree(self.root, ignore_errors=True)  # every execution starts empty
        if argv[0] in OWNED_BY_GOVERNANCE:
            return governance_job.main([f"forecast-{argv[0]}", *argv[1:]])
        return job.main(list(argv))

    def credentials(self, target: str | None) -> object:
        assert target is None, "a Cloud Run job must never impersonate"
        return object()

    def day(self, day: date) -> None:
        """One normal afternoon, in scheduler order."""
        for minutes, cmd in ((10, "ingest"), (20, "ingest"), (23, "govern"), (26, "forecast"),
                             (33, "govern"), (36, "forecast"), (63, "govern"), (69, "digest"),
                             (73, "govern"), (79, "digest")):  # fmt: skip
            self.at(day, minutes)
            assert self.run(cmd) == 0, (day, minutes, cmd)

    def entries(self) -> list[ForecastEntry]:
        out = forecast_store(self.ledger).entries()
        head = AppendOnlyAnchor(self.ledger, forecast_govern.HEADS).position()
        assert head == ((out[-1].seq, out[-1].hash) if out else None)
        return out

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [e.body for e in self.entries() if e.kind == kind]


@pytest.fixture
def c(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Cloud:
    root = tmp_path / "forward"
    c = Cloud(root)
    cfg = tmp_path / "stores-real.json"
    cfg.write_text((job.CONFIG / "governance" / "stores.json").read_text())
    monkeypatch.setattr(stores, "STORES_PATH", cfg)
    monkeypatch.setenv("KESTREL_MODE", "paper")
    monkeypatch.setattr(job, "CLOCK", c.clock)
    monkeypatch.setattr(job, "FORWARD_ROOT", root)
    monkeypatch.setattr(forward, "FORWARD_ROOT", root)
    monkeypatch.setattr(job, "_assert_runs_as", c.runs_as)
    monkeypatch.setattr(job, "forward_objects", lambda _c: c.forward)
    monkeypatch.setattr(job, "switches", lambda _c: KillSwitches(c.flags, c.audit))
    monkeypatch.setattr(job, "_client", lambda _p: c.alpaca.client())
    monkeypatch.setattr(forecast_govern, "_drain", lambda _c, decide: c.drain(decide))
    monkeypatch.setattr(job, "_publish", lambda _c: c.publish)
    monkeypatch.setattr(job, "_slack", lambda _c: c)
    monkeypatch.setattr(governance_job, "credentials_for", c.credentials)
    monkeypatch.setattr(governance_job, "assert_identity", lambda _creds, sa: c.runs_as(sa))
    monkeypatch.setattr(governance_job, "_forecast_stores", lambda _c: (c.ledger, c.audit))
    return c


def alerts(capsys: pytest.CaptureFixture[str]) -> list[str]:
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    return [x["kestrel_alert"] for x in lines if "kestrel_alert" in x]


def test_the_first_official_days(c: Cloud, capsys: pytest.CaptureFixture[str]) -> None:
    assert c.run("init") == 0
    assert "4 ladder runs, 6 forecasters, 14 trials" in capsys.readouterr().out
    assert c.run("init") == 2  # never twice
    assert c.run("verify") == 0

    c.day(D1)  # only a previous close: nobody owes a forecast yet
    assert (c.of("batch"), c.of("missed")) == ([], [])
    c.day(D2)
    assert {b["forecaster_id"] for b in c.of("batch")} == {"coin_flip", "base_rate"}
    c.day(D3)
    c.day(D4)  # early close: same offsets after 13:00
    assert [b["data_session"] for b in c.of("batch")] == [
        str(d) for d in (D2, D2, D3, D3, D4, D4)]  # fmt: skip
    assert [r["session"] for r in c.of("resolution")] == [str(D3)]  # final one session later
    assert c.of("missed") == []
    assert len(c.posts) == 4  # one digest per session, although each ran twice
    assert "REHEARSAL" not in c.posts[-1]
    assert "FORECASTS, NOT TRADES" in c.posts[-1]
    assert alerts(capsys) == []

    before = len(c.entries())
    for d in (25, 26, 27):  # holiday, weekend
        c.day(date(2026, 12, d))
    assert len(c.entries()) == before
    assert alerts(capsys) == []


@pytest.mark.slow
def test_an_unreadable_queue_alerts_and_the_missed_day_is_still_recorded(
    c: Cloud, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    c.run("init")
    c.day(D1)
    for minutes, cmd in ((20, "ingest"), (23, "govern"), (26, "forecast")):
        c.at(D2, minutes)
        c.run(cmd)
    capsys.readouterr()

    def down(_cfg: Any, _decide: Any) -> str | None:
        raise PermissionError("403 pubsub.subscriptions.consume denied")

    monkeypatch.setattr(forecast_govern, "_drain", down)
    c.at(D2, 33)
    assert c.run("govern") == 1
    assert alerts(capsys) == ["drain_stopped"]
    c.at(D2, 63)
    assert c.run("govern") == 1
    assert alerts(capsys) == ["drain_stopped", "missed"]
    assert [m["data_session"] for m in c.of("missed")] == [str(D2)]
    c.at(D2, 73)
    c.run("govern")
    assert alerts(capsys) == ["drain_stopped"]  # the missed day is reported once
    assert f"state/{D2}/closed.json" not in c.forward.data  # not a finished day


def test_every_job_checks_its_own_account_first(
    c: Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = job.load_config()
    want = {"ingest": cfg.ingest_sa, "forecast": cfg.forecaster_sa, "digest": cfg.alerts_sa,
            "govern": GOV, "init": GOV, "verify": GOV}  # fmt: skip
    assert len({*want.values()}) == 4
    c.at(D2, 25)
    for cmd, sa in want.items():
        c.running_as = "someone-else@p.iam.gserviceaccount.com"
        assert c.run(cmd) == (2 if sa == GOV else 1)
        assert c.asserted[-1] == sa
    c.running_as = None
    assert alerts(capsys) == ["job_failed"] * 6
    assert (c.forward.data, c.ledger.data, c.queue, c.posts) == ({}, {}, [], [])


@pytest.mark.parametrize("scope", ["forecasting", "global"])
def test_a_halt_stops_forecasts_records_the_day_and_alerts(
    c: Cloud, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    c.run("init")
    c.day(D1)
    c.day(D2)
    c.at(D3, 20)
    c.run("ingest")
    c.at(D3, 23)
    c.run("govern")
    c.at(D3, 26)
    c.run("forecast")
    assert len(c.queue) == 2  # already queued when the owner halts
    capsys.readouterr()
    c.flags.set(scope, True)
    c.at(D3, 33)
    c.run("govern")
    c.at(D3, 36)
    assert c.run("forecast") == 0  # not an error of its own: governance alerts, once
    assert c.queue == []  # refused, not kept for later
    c.at(D3, 63)
    c.run("govern")
    assert alerts(capsys) == ["halted", "forecast_rejected", "missed"]
    (m,) = c.of("missed")
    assert (m["data_session"], m["reason"], len(m["versions"])) == (str(D3), "halted", 2)
    assert {b["data_session"] for b in c.of("batch")} == {str(D2)}

    c.flags.set(scope, False)  # resuming never releases or backfills the day
    c.at(D3, 73)
    c.run("govern")
    assert {b["data_session"] for b in c.of("batch")} == {str(D2)}
    assert len(c.of("missed")) == 1


@pytest.mark.slow
def test_forecasting_halt_keeps_scoring_but_global_does_not(c: Cloud) -> None:
    c.run("init")
    for d in (D1, D2, D3):
        c.day(d)
    c.flags.set("global", True)
    c.at(D4, 20)
    c.run("ingest")
    assert f"snapshots/{D4}.json" not in c.forward.data
    c.at(D4, 63)
    c.run("govern")
    assert c.of("resolution") == []
    assert [m["reason"] for m in c.of("missed")] == ["no_data"]
    assert f"scoreboard/{D4}.json" not in c.forward.data

    c.flags.set("global", False)
    c.flags.set("forecasting", True)
    c.at(D4, 80)
    c.run("ingest")
    c.at(D4, 83)
    c.run("govern")
    assert [r["session"] for r in c.of("resolution")] == [str(D3)]
    assert f"scoreboard/{D4}.json" in c.forward.data


@pytest.mark.parametrize("flags", [{}, {"global": False}, {"forecasting": False}])
def test_a_missing_switch_is_a_halt(c: Cloud, flags: dict[str, bool]) -> None:
    c.run("init")
    c.day(D1)
    c.flags = InMemoryKillSwitchStore(flags)
    for minutes, cmd in ((20, "ingest"), (23, "govern"), (26, "forecast"), (33, "govern")):
        c.at(D2, minutes)
        c.run(cmd)
    assert (c.queue, c.of("batch")) == ([], [])


@pytest.mark.slow
def test_no_data_is_retried_until_the_lock_then_missed(
    c: Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    c.run("init")
    c.day(D1)
    c.alpaca.bar_days = lambda d: d.weekday() < 5 and d != D2  # Alpaca has nothing yet
    capsys.readouterr()
    c.at(D2, 20)
    assert c.run("ingest") == 1
    assert alerts(capsys) == ["bad_data"]
    for minutes, cmd in ((23, "govern"), (26, "forecast")):
        c.at(D2, minutes)
        assert c.run(cmd) == 0  # nothing sealed, nothing done
    c.alpaca.bar_days = lambda d: d.weekday() < 5
    c.at(D2, 30)
    assert c.run("ingest") == 0  # recovered inside the window
    c.at(D2, 33)
    c.run("govern")
    c.at(D2, 36)
    c.run("forecast")
    c.at(D2, 43)
    c.run("govern")
    assert len(c.of("batch")) == 2

    c.alpaca.bar_days = lambda d: d.weekday() < 5 and d != D3
    c.at(D3, 40)
    assert c.run("ingest") == 1  # the calendar arrives, the bars do not
    c.alpaca.bar_days = lambda d: d.weekday() < 5
    c.at(D3, 63)
    c.run("govern")
    assert [m["reason"] for m in c.of("missed")] == ["no_data"]
    c.at(D3, 70)  # the snapshot still arrives, for scoring only
    c.run("ingest")
    c.at(D3, 73)
    c.run("govern")
    c.at(D3, 76)
    c.run("forecast")
    assert c.queue == []
    assert len(c.of("batch")) == 2


@pytest.mark.slow
def test_a_dead_forecaster_is_recorded_as_late(c: Cloud) -> None:
    c.run("init")
    c.day(D1)
    for minutes, cmd in ((20, "ingest"), (23, "govern"), (63, "govern")):
        c.at(D2, minutes)
        c.run(cmd)
    assert [m["reason"] for m in c.of("missed")] == ["late"]


@pytest.mark.slow
def test_the_forecaster_waits_for_governance_and_does_not_repeat_itself(c: Cloud) -> None:
    c.run("init")
    c.day(D1)
    c.at(D2, 20)
    c.run("ingest")
    c.at(D2, 26)
    assert c.run("forecast") == 0
    assert c.queue == []  # governance has not settled yet
    c.at(D2, 33)
    c.run("govern")
    c.at(D2, 36)
    assert c.run("forecast", "--no-publish") == 0
    assert c.queue == []
    c.run("forecast")
    assert len(c.queue) == 2
    c.at(D2, 43)
    c.run("govern")
    c.at(D2, 46)
    c.run("forecast")
    assert c.queue == []


@pytest.mark.slow
def test_forged_forecasts_from_the_topic_are_refused(c: Cloud) -> None:
    c.run("init")
    c.day(D1)
    for minutes, cmd in ((20, "ingest"), (23, "govern"), (26, "forecast")):
        c.at(D2, minutes)
        c.run(cmd)
    msg = json.loads(c.queue[0])
    for v in msg["body"]["values"].values():
        v["up"] = 0.9
    c.queue = [json.dumps(msg).encode(), b"not json"]
    c.at(D2, 33)
    assert c.run("govern") == 1
    assert c.of("batch") == []
    refused = [e.outcome for e in c.audit.entries() if e.outcome.startswith("refused")]
    assert len(refused) == 2


def test_an_uninitialised_ledger_and_a_missing_calendar_alert(
    c: Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    c.at(D1, 25)
    assert c.run("govern") == 1
    assert c.run("govern") == 0
    assert alerts(capsys) == ["no_calendar"]  # once a day, not every ten minutes
    c.run("ingest")
    assert c.run("govern") == 1
    assert alerts(capsys) == ["not_initialised"]
    assert c.ledger.data == {}


@pytest.mark.slow
def test_a_crash_closes_the_ledger_until_the_owner_repairs_it(
    c: Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    c.run("init")
    c.day(D1)
    n = len(c.entries())
    del c.ledger.data[
        f"{forecast_govern.HEADS}{n:012d}.json"
    ]  # as if the job died before the checkpoint
    h = forecast_store(c.ledger).entries()[-1].hash
    c.at(D2, 20)
    c.run("ingest")
    c.at(D2, 23)
    capsys.readouterr()
    assert c.run("govern") == 1
    assert alerts(capsys) == ["chain_broken"]
    assert c.run("verify") == 1
    assert "checkpoint_missing" in capsys.readouterr().out
    assert c.run("repair", "--seq", str(n), "--hash", "0" * 64) == 2
    assert c.run("repair", "--seq", str(n), "--hash", h) == 0
    assert c.run("govern") == 0
    assert c.run("verify") == 0


def test_the_digest_is_posted_at_most_once_and_the_dry_run_is_labelled(
    c: Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    c.run("init")
    assert c.run("digest", "--dry-run-post") == 2
    assert c.posts == []  # nothing to show yet
    for minutes, cmd in ((20, "ingest"), (63, "govern")):
        c.at(D1, minutes)
        c.run(cmd)
    assert c.run("digest", "--dry-run-post") == 0
    assert c.posts[0].startswith("*[DRY RUN]")
    assert not [k for k in c.forward.data if k.startswith("digest_sent/")]
    c.slack_down = True
    capsys.readouterr()
    assert c.run("digest") == 1
    assert alerts(capsys) == ["job_failed"]
    c.slack_down = False
    assert c.run("digest") == 0
    assert len(c.posts) == 1  # marked before sending: never twice


def test_the_governance_job_opens_only_the_ledger_and_never_impersonates(
    c: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stores.json keeps impersonate=true for local owner runs; forecast-* ignores it."""
    monkeypatch.undo()
    monkeypatch.setenv("KESTREL_MODE", "paper")
    assert stores.load_store_config().impersonate is True
    seen: list[Any] = []

    class Spy:
        def objects(self, cfg: Any, bucket: str, role: str) -> Any:
            seen.append((cfg.impersonate, bucket, role))
            return c.ledger

        def audit_log(self, cfg: Any) -> Any:
            seen.append((cfg.impersonate, "audit"))
            return c.audit

    def installed(_cloud: Any) -> None:
        raise AssertionError("forecast-* must not install the trial/gate/holdout wiring")

    monkeypatch.setattr(governance_job, "credentials_for", c.credentials)
    monkeypatch.setattr(governance_job, "assert_identity", lambda _creds, sa: c.runs_as(sa))
    monkeypatch.setattr(governance_job, "GcpGovernanceCloud", Spy)
    monkeypatch.setattr(stores, "install_cloud", installed)
    governance_job.main(["forecast-verify"])
    ledger = stores.load_store_config().bucket("ledger")
    assert seen == [(False, ledger, "governance"), (False, "audit")]
    assert c.asserted == [GOV]


@pytest.mark.slow
def test_the_documented_ways_to_start_the_governance_job_both_work() -> None:
    root = Path(job.__file__).resolve().parents[1]
    for how in (["scripts/governance_job.py"], ["-m", "scripts.governance_job"]):
        p = subprocess.run([sys.executable, *how, "--help"], cwd=root, check=False,  # noqa: S603
                           capture_output=True, text=True)  # fmt: skip
        assert p.returncode == 0, p.stderr
        assert "forecast-govern" in p.stdout
        assert "evaluate" in p.stdout


@pytest.mark.parametrize("n", range(1, 10))
def test_an_interrupted_init_can_be_finished_and_nothing_starts_before(
    c: Cloud, capsys: pytest.CaptureFixture[str], n: int
) -> None:
    """10 entries: 4 ladder runs, 6 forecasters. The job dies right after entry n."""
    real = c.ledger.create

    def dying(name: str, data: bytes) -> bool:
        if name == f"forecasts/{n + 1:012d}.json":
            raise ConnectionError("killed")
        return real(name, data)

    c.ledger.create = dying  # type: ignore[method-assign]
    assert c.run("init") == 1
    c.ledger.create = real  # type: ignore[method-assign]
    assert len(c.entries()) == n
    c.at(D1, 20)
    c.run("ingest")
    capsys.readouterr()
    c.at(D1, 23)
    assert c.run("govern") == 1
    assert alerts(capsys) == ["not_initialised"]
    assert f"state/{D1}/ready.json" not in c.forward.data
    assert c.run("init") == 0
    assert "6 forecasters, 14 trials" in capsys.readouterr().out
    assert [e.kind for e in c.entries()] == ["ladder"] * 4 + ["version"] * 6
    assert c.run("init") == 2


@pytest.mark.slow
def test_a_message_with_an_impossible_date_is_refused_and_the_rest_go_on(
    c: Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    c.run("init")
    c.day(D1)
    for minutes, cmd in ((20, "ingest"), (23, "govern"), (26, "forecast")):
        c.at(D2, minutes)
        c.run(cmd)
    capsys.readouterr()
    for day in ("2020-01-02", "2031-01-02"):
        bad = json.loads(c.queue[-1])
        bad["body"]["data_session"] = day
        c.queue.insert(0, json.dumps(bad).encode())
    c.at(D2, 33)
    assert c.run("govern") == 1
    assert c.queue == []
    assert len(c.of("batch")) == 2
    assert alerts(capsys) == ["forecast_rejected"]


@pytest.mark.slow
def test_a_scoring_error_costs_neither_the_forecasts_nor_the_missed_record(
    c: Cloud, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    c.run("init")
    c.day(D1)
    real = forecast_daily.settle

    def broken(*_a: Any, **_k: Any) -> None:
        raise ZeroDivisionError("a checkpoint test")

    monkeypatch.setattr(passes, "settle", broken)
    for minutes, cmd in ((20, "ingest"), (23, "govern"), (26, "forecast")):
        c.at(D2, minutes)
        c.run(cmd)
    c.queue.pop()  # one of the two is lost
    for minutes in (33, 63):
        c.at(D2, minutes)
        assert c.run("govern") == 1
    assert (len(c.of("batch")), len(c.of("missed"))) == (1, 1)
    assert alerts(capsys) == ["settle_failed"] * 3 + ["missed"]
    assert f"state/{D2}/closed.json" not in c.forward.data
    monkeypatch.setattr(passes, "settle", real)
    c.at(D2, 73)
    assert c.run("govern") == 0
    assert f"state/{D2}/closed.json" in c.forward.data


@pytest.mark.slow
def test_a_missed_day_recorded_by_a_run_that_died_is_still_reported(
    c: Cloud, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    c.run("init")
    c.day(D1)
    real = job.alert

    def dies(kind: str, message: str) -> None:
        raise SystemExit(f"killed before {kind}: {message}")

    c.at(D2, 20)
    c.run("ingest")
    monkeypatch.setattr(job, "alert", dies)
    c.at(D2, 63)
    with pytest.raises(SystemExit, match="missed"):
        c.run("govern")
    monkeypatch.setattr(job, "alert", real)
    assert len(c.of("missed")) == 1
    capsys.readouterr()
    c.at(D2, 73)
    c.run("govern")
    assert alerts(capsys) == ["missed"]


@pytest.mark.slow
def test_a_halt_longer_than_two_weeks_is_still_recorded_every_day(c: Cloud) -> None:
    c.run("init")
    c.day(D1)
    c.day(D2)
    c.flags.set("global", True)
    days = [d for d in sorted(SESSIONS) if d > D2]
    assert (days[-1] - D2).days > 14
    for d in days:
        for minutes, cmd in ((20, "ingest"), (23, "govern"), (63, "govern")):
            c.at(d, minutes)
            c.run(cmd)
    assert [(m["data_session"], m["reason"]) for m in c.of("missed")] == [
        (str(d), "halted") for d in days]  # fmt: skip


@pytest.mark.slow
def test_data_sealed_fifty_minutes_after_the_close_still_makes_the_lock(c: Cloud) -> None:
    c.run("init")
    c.day(D1)
    for minutes, cmd in ((50, "ingest"), (53, "govern"), (56, "forecast"), (58, "govern")):
        c.at(D2, minutes)
        assert c.run(cmd) == 0
    assert len(c.of("batch")) == 2


def test_a_global_halt_stops_the_digest(c: Cloud) -> None:
    c.run("init")
    for minutes, cmd in ((20, "ingest"), (63, "govern")):
        c.at(D1, minutes)
        c.run(cmd)
    c.flags.set("global", True)
    assert c.run("digest") == 0
    assert c.posts == []
    assert not [k for k in c.forward.data if k.startswith("digest_sent/")]
    c.flags.set("global", False)
    c.run("digest")
    assert len(c.posts) == 1


def _bars_except(*gone: date) -> Callable[[date], bool]:
    return lambda d: d.weekday() < 5 and d not in gone


@pytest.mark.slow
def test_an_unexpected_closure_voids_the_day_for_everyone_and_is_not_a_missed_day(
    c: Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    c.run("init")
    for d in (D1, D2, D3):
        c.day(d)  # on D3 two forecasts are made for D4
    capsys.readouterr()
    del c.alpaca.sessions[D4]  # announced overnight
    c.alpaca.bar_days = _bars_except(D4)
    c.day(D4)
    assert (c.of("void"), c.of("missed")) == ([], [])
    d5, d6 = date(2026, 12, 28), date(2026, 12, 29)
    c.day(d5)
    assert c.of("void") == [{"session": str(D4), "calendar_fetched_on": str(d5)}]
    assert alerts(capsys) == ["void"]
    assert len([b for b in c.of("batch") if b["target_session"] == str(D4)]) == 2  # kept
    noted = [e for e in c.audit.entries() if e.action == "forecast_ledger.void"]
    assert [(e.outcome, e.inputs["session"]) for e in noted] == [("recorded", str(D4))]
    assert f"never scored: 1 ({D4})" in c.posts[-1]
    assert "never scored: 0" in c.posts[-2]
    c.day(d6)
    assert c.of("missed") == []
    assert len(c.of("void")) == 1
    assert str(D4) not in {r["session"] for r in c.of("resolution")}
    assert {r["session"] for r in c.of("resolution")} == {str(D3)}  # d5 had no forecast target
    assert alerts(capsys) == []


@pytest.mark.slow
def test_a_day_without_its_own_calendar_waits_and_is_reported_the_same_day(
    c: Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ingest never ran: a dead job or an unexpected closure look alike until a newer
    calendar arrives. The day is then recorded as missed, never filled in."""
    c.run("init")
    c.day(D1)
    c.day(D2)
    capsys.readouterr()
    for minutes in (63, 73):
        c.at(D3, minutes)
        c.run("govern")
    assert alerts(capsys) == ["calendar_late"]
    assert c.of("missed") == []
    c.day(D4)
    assert [(m["data_session"], m["reason"]) for m in c.of("missed")] == [(str(D3), "no_data")]
    assert alerts(capsys) == ["missed"]
    assert {b["data_session"] for b in c.of("batch")} == {str(D2), str(D4)}


def test_a_global_halt_still_stores_the_calendar_but_pulls_no_market_data(c: Cloud) -> None:
    c.run("init")
    c.day(D1)
    n = len(c.alpaca.requests)
    c.flags.set("global", True)
    c.at(D2, 20)
    assert c.run("ingest") == 0
    assert len(c.alpaca.requests) == n + 1
    assert "calendar" in str(c.alpaca.requests[-1])
    assert f"snapshots/calendar-{D2}.json" in c.forward.data
    assert f"snapshots/{D2}.json" not in c.forward.data


@pytest.mark.slow
def test_a_void_cannot_be_asked_for_through_the_queue(c: Cloud) -> None:
    c.run("init")
    c.day(D1)
    body = {"session": str(D3), "calendar_fetched_on": str(D3)}
    c.queue.append(json.dumps({"kind": "void", "actor": "x", "body": body}).encode())
    c.at(D2, 20)
    c.run("ingest")
    c.at(D2, 23)
    c.run("govern")
    assert (c.queue, c.of("void")) == ([], [])
