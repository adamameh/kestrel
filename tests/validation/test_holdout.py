"""Sealed holdout: unreadable by research, backtester and trials; promotion reads it
once per candidate. Enforced in code (cloud IAM wall is a pre-Phase 5 follow-up)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.backtester.helpers import et
from tests.validation.helpers import World, register, registry
from tests.validation.synth import window_spec

from kestrel_core.approvals import ApprovalQueue, ApprovalStatus, Principal, PrincipalKind
from kestrel_core.clock import FakeClock
from kestrel_core.market_calendar import SessionSpec
from kestrel_core.registry import Registry
from kestrel_core.strategy_spec import StrategySpec
from kestrel_ingest.bars import rows_to_table
from kestrel_ingest.lake import write_actions, write_partition, write_sessions
from kestrel_lake import holdout as holdout_mod
from kestrel_lake.holdout import (
    HoldoutGrant,
    HoldoutSealedError,
    load_policy,
    readable_until,
)
from kestrel_lake.ingest_access import query_ingest, read_sessions_ingest
from kestrel_lake.query import _connect
from kestrel_lake.reader import calendar_source, load_actions, load_bars, read_sessions
from kestrel_validation.promotion import HOLDOUT_EXTRA_READ, open_holdout
from kestrel_validation.trials import RegistryRefusedError, candidate_hash

BOUNDARY = date(2025, 6, 18)  # owner: 18 months, frozen 2026-12-21; never slides
BEFORE = [date(2025, 6, 16), date(2025, 6, 17)]
SEALED = [date(2025, 6, 18), date(2025, 6, 19)]
OWNER = Principal(id="owner", kind=PrincipalKind.HUMAN)


def test_policy_is_pinned_frozen_and_18_months() -> None:
    p = load_policy()
    assert p.holdout_start == BOUNDARY
    assert p.holdout_end == date(2026, 12, 18)  # forward lane starts after it (5A.2)
    assert p.months == 18
    assert p.frozen_on == date(2026, 12, 21)
    assert p.lake_last_session_when_frozen == date(2026, 12, 18)
    last = p.lake_last_session_when_frozen
    months = (last.year - p.holdout_start.year) * 12 + last.month - p.holdout_start.month
    assert months == 18
    assert readable_until() == BOUNDARY


def make_lake(root: Path) -> None:
    days = BEFORE + SEALED
    write_sessions(root, [SessionSpec(d, time(9, 30), time(16, 0)) for d in days])
    rows: list[dict[str, Any]] = []
    for d in days:
        for i in range(5):
            px = 100.0 + i
            rows.append({"ts": et(d, 9, 30) + timedelta(minutes=i), "open": px, "high": px,
                         "low": px, "close": px, "volume": 1000, "trade_count": 50,
                         "vwap": px})  # fmt: skip
    write_partition(root, "QQQ", 2025, rows_to_table(rows))
    write_actions(root, [
        {"id": f"d{i}", "symbol": "QQQ", "type": "cash_dividend", "ex_date": d,
         "process_date": d, "old_rate": None, "new_rate": None, "cash_rate": 0.5,
         "special": False}
        for i, d in enumerate([BEFORE[1], SEALED[1]])
    ])  # fmt: skip


def test_research_readers_cannot_see_the_holdout(tmp_path: Path) -> None:
    make_lake(tmp_path)
    assert len(load_bars(tmp_path, "QQQ", BEFORE[0], BEFORE[1])) == 10
    for end in [*SEALED, date(2030, 1, 1)]:
        with pytest.raises(HoldoutSealedError, match="sealed holdout"):
            load_bars(tmp_path, "QQQ", BEFORE[0], end)
    assert [s.day for s in read_sessions(tmp_path)] == BEFORE
    snap = calendar_source(tmp_path).fetch(BEFORE[0], date(2030, 1, 1))
    assert snap.covered_end == BEFORE[-1]
    assert [x.day for x in snap.sessions] == BEFORE
    assert [a.ex_date for a in load_actions(tmp_path, ["QQQ"])] == [BEFORE[1]]
    for view, col in (("bars_1m", "CAST(ts AS DATE)"), ("bars_1m_split_adj", "CAST(ts AS DATE)"),
                      ("sessions", "day"), ("corporate_actions", "ex_date"),
                      ("dividend_events", "ex_date")):  # fmt: skip
        con = _connect(tmp_path, readable_until())  # what the sealed loaders use
        row = con.execute(f"SELECT max({col}) FROM {view}").fetchone()  # noqa: S608
        assert row is not None
        got = row[0]
        assert got < BOUNDARY, view


def test_ingest_sees_the_whole_lake(tmp_path: Path) -> None:
    make_lake(tmp_path)
    assert [s.day for s in read_sessions_ingest(tmp_path)] == BEFORE + SEALED
    n = query_ingest(tmp_path, "SELECT count(*) AS n FROM bars_1m").to_pylist()[0]["n"]
    assert n == 20


def test_missing_policy_seals_everything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_lake(tmp_path)
    monkeypatch.setattr(holdout_mod, "POLICY_PATH", tmp_path / "missing.json")
    assert readable_until() == date.min
    with pytest.raises(HoldoutSealedError):
        load_bars(tmp_path, "QQQ", BEFORE[0], BEFORE[0])
    assert read_sessions(tmp_path) == []


def test_grants_cannot_be_forged_or_reused_after_revoke(tmp_path: Path) -> None:
    make_lake(tmp_path)
    with pytest.raises(HoldoutSealedError, match="only by promotion"):
        HoldoutGrant("candidate", object())
    with pytest.raises(HoldoutSealedError, match="invalid"):
        load_bars(tmp_path, "QQQ", BEFORE[0], SEALED[1], grant="x")  # type: ignore[arg-type]


def _tried(spec: StrategySpec) -> StrategySpec:
    """Promotion needs an ok trial of the exact spec first."""
    World(0, 5, drift=0.0).trial(spec)
    return spec


def test_promotion_reads_the_holdout_once_per_candidate(tmp_path: Path) -> None:
    make_lake(tmp_path)
    reg, audit = registry()
    register(reg)
    spec = _tried(window_spec(10, 40))
    with open_holdout(actor="promotion-job", spec=spec, lake_root=tmp_path) as h:
        assert len(h.load_bars("QQQ", BEFORE[0], SEALED[1])) == 20
        assert [a.ex_date for a in h.load_actions(["QQQ"])] == [BEFORE[1], SEALED[1]]
        snap = h.calendar_source().fetch(BEFORE[0], date(2030, 1, 1))
        assert [x.day for x in snap.sessions] == BEFORE + SEALED
        reader = h
    with pytest.raises(HoldoutSealedError, match="revoked"):
        reader.load_bars("QQQ", BEFORE[0], SEALED[1])  # grant ends with the block
    assert reg.holdout_reads(candidate_hash(spec)) == 1
    with (
        pytest.raises(RegistryRefusedError, match="already read"),
        open_holdout(actor="promotion-job", spec=spec, lake_root=tmp_path),
    ):
        pass  # pragma: no cover
    assert audit.entries()[-1].outcome.startswith("refused")
    renamed = spec.model_copy(update={"strategy_id": "drift-renamed"})
    World(0, 5, drift=0.0).trial(renamed)
    with (  # renaming a spec does not make a new candidate (review finding)
        pytest.raises(RegistryRefusedError, match="already read"),
        open_holdout(actor="promotion-job", spec=renamed, lake_root=tmp_path),
    ):
        pass  # pragma: no cover
    register(reg, "second-family")  # another family gets its own read
    other = _tried(window_spec(10, 30, family_id="second-family"))
    with open_holdout(actor="promotion-job", spec=other, lake_root=tmp_path):
        pass


def test_promotion_refuses_a_candidate_without_an_ok_trial(tmp_path: Path) -> None:
    make_lake(tmp_path)
    reg, _ = registry()
    register(reg)
    with (
        pytest.raises(RegistryRefusedError, match="no recorded ok trial"),
        open_holdout(actor="promotion-job", spec=window_spec(10, 40), lake_root=tmp_path),
    ):
        pass  # pragma: no cover
    assert reg.holdout_reads(candidate_hash(window_spec(10, 40))) == 0


def test_grants_built_without_issue_grant_or_reactivated_are_refused(tmp_path: Path) -> None:
    make_lake(tmp_path)
    forged = HoldoutGrant.__new__(HoldoutGrant)
    forged.candidate = "x"
    forged._active = True
    with pytest.raises(HoldoutSealedError, match="invalid"):
        load_bars(tmp_path, "QQQ", BEFORE[0], SEALED[1], grant=forged)
    reg, _ = registry()
    register(reg)
    spec = _tried(window_spec(10, 40))
    with open_holdout(actor="promotion-job", spec=spec, lake_root=tmp_path) as h:
        grant = h._grant
    grant._active = True
    with pytest.raises(HoldoutSealedError, match="invalid"):
        load_bars(tmp_path, "QQQ", BEFORE[0], SEALED[1], grant=grant)


def test_a_crashed_holdout_read_still_uses_up_the_candidate(tmp_path: Path) -> None:
    make_lake(tmp_path)
    reg, _ = registry()
    register(reg)
    spec = _tried(window_spec(10, 40))
    with (
        pytest.raises(RuntimeError, match="boom"),
        open_holdout(actor="promotion-job", spec=spec, lake_root=tmp_path),
    ):
        raise RuntimeError("boom")
    with (
        pytest.raises(RegistryRefusedError),
        open_holdout(actor="promotion-job", spec=spec, lake_root=tmp_path),
    ):
        pass  # pragma: no cover


def test_trials_refuse_holdout_bars_even_when_loaded_another_way() -> None:
    """Defense in depth: bars dated in the holdout are refused by run_trial itself."""
    reg, audit = registry()
    register(reg)
    w = World(0, 5, drift=0.0, start=date(2025, 6, 12))  # runs into 2025-06-18
    with pytest.raises(HoldoutSealedError, match="sealed holdout"):
        w.trial(window_spec(10, 40))
    assert reg.trial_count() == 0
    assert audit.entries()[-1].outcome == "refused: bars in the sealed holdout"
    World(0, 4, drift=0.0, start=date(2025, 6, 12)).trial(window_spec(10, 40))  # ends 06-17


def test_research_has_no_raw_sql_entry_point() -> None:
    """Review finding: a raw DuckDB connection reads any file, views or not. The
    lake exposes no public connect/query; the typed loaders use fixed SQL."""
    import kestrel_lake.query as q  # noqa: PLC0415

    assert q.__all__ == []
    assert not hasattr(q, "connect")
    assert not hasattr(q, "query")


def _queue() -> ApprovalQueue:
    from tests.core.conftest import registry_config  # noqa: PLC0415

    agents = Registry.from_mapping(registry_config())
    reg, _ = registry()
    return ApprovalQueue(agents, reg.audit_log, FakeClock(datetime(2026, 12, 21, tzinfo=UTC)),
                         approvers=["owner"])  # fmt: skip


def test_one_holdout_read_per_family_further_reads_need_owner_approval(tmp_path: Path) -> None:
    """Owner: 1 read per family; more need owner approval, logged; every read is a trial."""
    make_lake(tmp_path)
    reg, audit = registry()
    register(reg)
    first, second = _tried(window_spec(10, 40)), _tried(window_spec(5, 30))
    assert reg.trial_count() == 2
    with open_holdout(actor="research-lead", spec=first, lake_root=tmp_path):
        pass
    assert reg.trial_count() == 3  # the read itself counts as a trial
    assert reg.trial_count(first.family_id) == 3

    with (
        pytest.raises(RegistryRefusedError, match="needs owner approval"),
        open_holdout(actor="research-lead", spec=second, lake_root=tmp_path),
    ):
        pass  # pragma: no cover
    assert audit.entries()[-1].outcome.startswith("refused: family")

    q = _queue()
    payload = {"family_id": second.family_id, "candidate_hash": candidate_hash(second)}
    wrong = q.submit(requested_by="research-lead", action=HOLDOUT_EXTRA_READ,
                     payload={**payload, "candidate_hash": candidate_hash(first)},
                     reason="fixture: approval for another candidate")  # fmt: skip
    q.decide(wrong.id, approver=OWNER, approve=True)
    pending = q.submit(requested_by="research-lead", action=HOLDOUT_EXTRA_READ,
                       payload=payload, reason="fixture: second candidate")  # fmt: skip
    for bad in (wrong.id, pending.id):  # other candidate; not yet approved
        with (
            pytest.raises(RegistryRefusedError, match="approval does not cover"),
            open_holdout(actor="research-lead", spec=second, lake_root=tmp_path,
                         approvals=q, approval_id=bad),
        ):  # fmt: skip
            pass  # pragma: no cover
    q.decide(pending.id, approver=OWNER, approve=True)
    with open_holdout(actor="research-lead", spec=second, lake_root=tmp_path,
                      approvals=q, approval_id=pending.id) as h:  # fmt: skip
        assert len(h.load_bars("QQQ", BEFORE[0], SEALED[1])) == 20
    reads = [e.body for e in reg.entries() if e.kind == "holdout_read"]
    assert [(r["approval_id"], r["approved_by"]) for r in reads] == [
        (None, None),
        (pending.id, "owner"),
    ]
    assert reg.trial_count() == 4
    assert any(e.action == "approval.consume" and e.outcome == "consumed"
               for e in audit.entries())  # fmt: skip

    assert q.get(pending.id).status is ApprovalStatus.CONSUMED  # single use
    third = _tried(window_spec(15, 30))
    with (
        pytest.raises(RegistryRefusedError, match="approval does not cover"),
        open_holdout(actor="research-lead", spec=third, lake_root=tmp_path,
                     approvals=q, approval_id=pending.id),
    ):  # fmt: skip
        pass  # pragma: no cover
