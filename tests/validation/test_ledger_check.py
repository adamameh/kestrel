"""The owner's read-only ledger check, on the fake cloud."""

from __future__ import annotations

import json
import re

import pytest
from scripts import forecast_govern, ledger_check
from tests.validation import test_forecast_cloud as h
from tests.validation.forecast_cloud_history import steps

from kestrel_gcp.audit_gcs import GcsAuditLog, GcsObjectStore
from kestrel_validation.chain_store import MemoryObjects

c = h.c  # the fixture
DAY = ["--day", "2026-12-24"]


class ReadOnly:
    """What the script gets: any attempt to write fails the test."""

    def __init__(self, inner: MemoryObjects) -> None:
        self.read = inner.read

    def create(self, name: str, data: bytes) -> bool:  # noqa: ARG002
        raise AssertionError(f"wrote {name}")

    def put(self, name: str, data: bytes) -> None:  # noqa: ARG002
        raise AssertionError(f"wrote {name}")


@pytest.fixture
def audit(c: h.Cloud, monkeypatch: pytest.MonkeyPatch) -> MemoryObjects:
    aud = MemoryObjects()
    monkeypatch.setattr(c, "audit", GcsAuditLog(aud, c.clock, prefix="governance/"))
    monkeypatch.setattr(ledger_check, "CLOCK", c.clock)
    c.at(h.D3, 190)
    assert c.run("init") == 0
    monkeypatch.setattr(GcsObjectStore, "connect", classmethod(
        lambda _cls, _p, b: ReadOnly(c.ledger if "ledger" in b else aud)))  # fmt: skip
    return aud


def _day4(c: h.Cloud) -> None:
    steps(c, h.D4, (20, "ingest"), (23, "govern"), (26, "forecast"))


def test_a_good_day(c: h.Cloud, audit: MemoryObjects, capsys: pytest.CaptureFixture[str]) -> None:
    _day4(c)
    steps(c, h.D4, (33, "govern"), (63, "govern"))
    capsys.readouterr()
    before = (dict(c.ledger.data), dict(audit.data), dict(c.forward.data))
    assert ledger_check.main(DAY) == 0
    out = capsys.readouterr().out
    assert "LEDGER CHAIN OK: 12 entries, checkpoint at 12" in out
    assert re.findall(r"ACCEPTED (\w+): .* for 2026-12-28, .* audit log: yes", out) == [
        "base_rate", "coin_flip"]  # fmt: skip
    assert "rejected, all days: 0" in out
    assert (c.ledger.data, audit.data, c.forward.data) == before
    values = [x for b in c.of("batch") for v in b["values"].values() for x in v.values()]
    assert values
    assert not [x for x in values if f"{x:.4f}"[:6] in out]
    assert ledger_check.main([]) == 0  # the same day by the clock
    assert capsys.readouterr().out == out


def test_a_rejection_is_shown_with_its_reason_but_not_its_value(
    c: h.Cloud, audit: MemoryObjects, capsys: pytest.CaptureFixture[str]
) -> None:
    _day4(c)
    m = json.loads(c.queue[0])
    m["body"]["values"]["QQQ"]["up"] = 0.77
    c.queue[0] = json.dumps(m).encode()
    for minutes in (33, 63):
        c.at(h.D4, minutes)
        c.run("govern")
    capsys.readouterr()
    assert ledger_check.main(DAY) == 0
    out = capsys.readouterr().out
    assert re.search(r"REJECTED at .*QQQ: values are not the registered model's forecast", out)
    assert out.count("ACCEPTED") == 1
    assert "MISSED session 2026-12-24: 1 forecasters" in out
    assert "0.77" not in out
    assert audit.data


@pytest.mark.parametrize("chain", ["ledger", "audit"])
def test_a_changed_entry_is_reported_as_broken(
    c: h.Cloud, audit: MemoryObjects, capsys: pytest.CaptureFixture[str], chain: str
) -> None:
    objects = c.ledger if chain == "ledger" else audit
    key = sorted(k for k in objects.data if k.startswith(("forecasts/", "governance/")))[2]
    d = json.loads(objects.data[key])
    d["actor"] = "someone"
    objects.data[key] = json.dumps(d).encode()
    capsys.readouterr()
    assert ledger_check.main(DAY) == 1
    out = capsys.readouterr().out
    assert ("LEDGER CHAIN BROKEN" in out) == (chain == "ledger")
    assert ("AUDIT CHAIN NOT VERIFIED" in out) == (chain == "audit")
    assert "someone" not in out


def test_it_reads_the_checkpoints_governance_writes() -> None:
    assert ledger_check.HEADS == forecast_govern.HEADS
