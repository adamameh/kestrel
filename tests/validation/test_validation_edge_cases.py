"""Phase 4B edge cases: holdout boundary, ledger file corruption and forgery, registry
checks, session P&L attribution, split/PBO/DSR argument edges, the local audit sink
and the operator CLI. Synthetic data only; no network, no wall clock."""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import math
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from tests.backtester.helpers import HYP
from tests.backtester.test_lake_cli import _files
from tests.validation.helpers import World, register, registry
from tests.validation.synth import FAMILY, noise_matrix, planted_matrix, window_spec
from tests.validation.test_holdout import BEFORE, BOUNDARY, SEALED, make_lake

from kestrel_backtester.engine import run_backtest as real_run_backtest
from kestrel_core.clock import FakeClock
from kestrel_core.errors import AuditIntegrityError
from kestrel_core.strategy_spec import StrategySpec
from kestrel_lake import holdout as holdout_mod
from kestrel_lake.holdout import HoldoutSealedError, readable_until
from kestrel_lake.query import _sealed_connect
from kestrel_lake.reader import calendar_source, load_actions, load_bars, read_sessions
from kestrel_validation import harness as harness_mod
from kestrel_validation import splits as splits_mod
from kestrel_validation import trials as trials_mod
from kestrel_validation.cli import EXIT_REFUSED, main
from kestrel_validation.cpcv import cpcv
from kestrel_validation.dsr import deflated_sharpe, expected_max_sharpe, probabilistic_sharpe
from kestrel_validation.harness import session_returns
from kestrel_validation.local_audit import JsonlAuditLog
from kestrel_validation.pbo import pbo
from kestrel_validation.promotion import open_holdout
from kestrel_validation.splits import Fold, cpcv_folds, walk_forward_folds
from kestrel_validation.stats import kurtosis, sharpe, skewness
from kestrel_validation.trials import (
    GENESIS_HASH,
    LedgerEntry,
    LedgerIntegrityError,
    RegistryRefusedError,
    TrialBody,
    TrialMetrics,
    TrialRegistry,
    candidate_hash,
)
from kestrel_validation.walkforward import walk_forward

OTHER = "other-family"
T0 = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def gov_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Registry at tmp/reg here, so ledger paths below read naturally."""
    d = tmp_path / "reg"
    monkeypatch.setattr(trials_mod, "GOVERNANCE_DIR", d)
    return d


def _tried(spec: StrategySpec) -> StrategySpec:
    World(0, 5, drift=0.0).trial(spec)  # promotion needs an ok trial of the spec
    return spec


# ----------------------------------------------------------------- builders
def _h(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def _spec(family: str = FAMILY, key: str = "base") -> StrategySpec:
    return window_spec(10, 40, family_id=family, strategy_id=f"s-{key}")


def _spec_dict(family: str = FAMILY, key: str = "base") -> dict[str, Any]:
    out: dict[str, Any] = json.loads(_spec(family, key).canonical_json())
    return out


def _body(
    key: str,
    data: str = "data-a",
    *,
    family: str = FAMILY,
    stress: int = 1,
    sr: float | None = 0.1,
) -> TrialBody:
    """A hand-built ok trial record (no engine run); ``sr=None`` is a flat series."""
    metrics = TrialMetrics(
        n_sessions=10, n_trades=5, sharpe=sr, skew=0.0, kurtosis=3.0, total_return=0.0,
        ending_equity=Decimal(100000), returns_sha256="0" * 64,
    )  # fmt: skip
    return TrialBody(
        family_id=family, strategy_id=f"s-{key}", spec_hash=_spec(family, key).spec_hash(),
        spec=_spec_dict(family, key),
        run={}, stress=stress, git_sha="test-sha", config_hash="c", cost_hash="k",
        data_hash=data, status="ok", metrics=metrics,
    )  # fmt: skip


def _err(key: str, data: str = "data-a", *, stress: int = 1) -> TrialBody:
    return _body(key, data, stress=stress).model_copy(
        update={"status": "error", "error": "Boom: fixture", "metrics": None}
    )


def _two_families() -> tuple[TrialRegistry, Any]:
    reg, audit = registry()
    register(reg)
    register(reg, OTHER)  # same hypothesis text; only the family id differs
    return reg, audit


# ----------------------------------------------------------------- holdout boundary
def test_boundary_day_before_is_readable_and_boundary_day_is_sealed(tmp_path: Path) -> None:
    make_lake(tmp_path)
    assert date(2025, 6, 18) == BOUNDARY
    assert BEFORE[-1] == date(2025, 6, 17)
    assert len(load_bars(tmp_path, "QQQ", BEFORE[-1], BEFORE[-1])) == 5
    with pytest.raises(HoldoutSealedError, match="2025-06-18"):
        load_bars(tmp_path, "QQQ", BEFORE[-1], BOUNDARY)


@pytest.mark.parametrize(
    ("start", "end"),
    [(SEALED[0], SEALED[0]), (SEALED[0], SEALED[1]), (SEALED[1], date(2030, 1, 1))],
)
def test_a_window_starting_in_the_holdout_is_refused(
    tmp_path: Path, start: date, end: date
) -> None:
    make_lake(tmp_path)
    with pytest.raises(HoldoutSealedError, match="sealed holdout"):
        load_bars(tmp_path, "QQQ", start, end)


def test_an_inverted_window_starting_in_the_holdout_returns_nothing(tmp_path: Path) -> None:
    make_lake(tmp_path)
    assert load_bars(tmp_path, "QQQ", SEALED[1], BEFORE[-1]) == []


def test_a_revoked_grant_is_refused_by_every_reader(tmp_path: Path) -> None:
    make_lake(tmp_path)
    reg, _ = registry()
    register(reg)
    with open_holdout(actor="promotion-job", spec=_tried(window_spec(10, 40)),
                      lake_root=tmp_path) as h:  # fmt: skip
        escaped = h
    grant = escaped._grant
    assert not grant.active
    reads: list[Callable[[], object]] = [
        lambda: escaped.load_bars("QQQ", BEFORE[0], BEFORE[0]),  # even a pre-holdout window
        lambda: escaped.load_actions(["QQQ"]),
        escaped.calendar_source,
        lambda: read_sessions(tmp_path, grant=grant),
        lambda: _sealed_connect(tmp_path, grant),
        lambda: load_actions(tmp_path, ["QQQ"], grant=grant),
        lambda: calendar_source(tmp_path, grant=grant),
        lambda: readable_until(grant),
    ]
    for read in reads:
        with pytest.raises(HoldoutSealedError, match="revoked"):
            read()


def test_a_new_candidates_grant_does_not_revive_an_old_one(tmp_path: Path) -> None:
    make_lake(tmp_path)
    reg, _ = registry()
    register(reg)
    register(reg, OTHER)  # one read per family: the second candidate is in another family
    first, second = _tried(window_spec(10, 40)), _tried(window_spec(10, 30, family_id=OTHER))
    with open_holdout(actor="promotion-job", spec=first, lake_root=tmp_path) as a:
        pass
    with open_holdout(actor="promotion-job", spec=second, lake_root=tmp_path) as b:
        assert len(b.load_bars("QQQ", BEFORE[0], SEALED[1])) == 20
        with pytest.raises(HoldoutSealedError, match="revoked"):
            a.load_bars("QQQ", BEFORE[0], SEALED[1])
    assert reg.holdout_reads(candidate_hash(first)) == 1
    assert reg.holdout_reads(candidate_hash(second)) == 1


@pytest.mark.parametrize(
    "policy",
    [
        "{not json",
        json.dumps({"holdout_start": "2025-06-18", "months": 6,  # below the 12-month floor
                    "lake_last_session_when_frozen": "2026-12-18", "frozen_on": "2026-12-21",
                    "approved_by": "test-owner", "note": ""}),
        json.dumps({"holdout_start": "2027-01-04", "months": 18,  # after the frozen lake end
                    "lake_last_session_when_frozen": "2026-12-18", "frozen_on": "2026-12-21",
                    "approved_by": "test-owner", "note": ""}),
        json.dumps({"holdout_start": "2025-06-18", "months": 18, "extra": "field",
                    "lake_last_session_when_frozen": "2026-12-18", "frozen_on": "2026-12-21",
                    "approved_by": "test-owner", "note": ""}),
    ],
)  # fmt: skip
def test_a_broken_policy_seals_every_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    path = tmp_path / "holdout.json"
    path.write_text(policy)
    monkeypatch.setattr(holdout_mod, "POLICY_PATH", path)
    assert readable_until() == date.min


@pytest.mark.parametrize("start", [SEALED[0], date(2026, 3, 2)])
def test_run_trial_refuses_a_window_that_starts_in_the_holdout(start: date) -> None:
    reg, audit = registry()
    register(reg)
    with pytest.raises(HoldoutSealedError, match="sealed holdout"):
        World(0, 3, drift=0.0, start=start).trial(window_spec(10, 40))
    assert reg.trial_count() == 0
    assert [e.kind for e in reg.entries()] == ["family"]
    assert audit.entries()[-1].outcome == "refused: bars in the sealed holdout"


# ----------------------------------------------------------------- ledger JSONL edges
def test_empty_ledger_file_is_a_valid_empty_chain(gov_dir: Path) -> None:
    path = gov_dir / "ledger.jsonl"
    reg, _ = registry()
    assert path.exists()
    assert path.read_text() == ""
    assert reg.entries() == []
    assert reg.head_hash() == GENESIS_HASH
    assert reg.trial_count() == 0
    assert reg.trial_sharpes() == []
    reg.verify(expected_head=GENESIS_HASH)
    with pytest.raises(LedgerIntegrityError, match="head"):
        reg.verify(expected_head="f" * 64)


def _jsonl_with_entries(tmp_path: Path, n_trials: int = 1) -> tuple[Path, TrialRegistry]:
    path = tmp_path / "reg" / "ledger.jsonl"
    reg, _ = registry()
    register(reg)
    for i in range(n_trials):
        reg.record_trial(actor="research-lead", body=_body(f"k{i}"))
    return path, reg


@pytest.mark.parametrize("tail", ['{"seq": 3, "kind": "tri', "\n"])
def test_trailing_partial_or_blank_line_fails_closed(tmp_path: Path, tail: str) -> None:
    path, reg = _jsonl_with_entries(tmp_path)
    good = path.read_text()
    path.write_text(good + tail)
    with pytest.raises((LedgerIntegrityError, ValidationError)):
        reg.entries()
    with pytest.raises((LedgerIntegrityError, ValidationError)):
        reg.record_trial(actor="research-lead", body=_body("k-next"))
    assert path.read_text() == good + tail  # nothing appended onto the damaged file


def test_a_valid_last_line_without_newline_is_refused(tmp_path: Path) -> None:
    path, reg = _jsonl_with_entries(tmp_path)
    path.write_text(path.read_text().rstrip("\n"))
    with pytest.raises(LedgerIntegrityError, match="mid-line"):
        reg.trial_count()


def _forge(line: str, **update: Any) -> str:
    """Edit an entry AND recompute its own hash (an attacker who knows the scheme)."""
    e = LedgerEntry.model_validate_json(line).model_copy(update=update)
    return e.model_copy(update={"hash": e.compute_hash()}).model_dump_json()


def _schema_broken_family(line: str) -> str:
    body = json.loads(line)["body"]
    del body["hypothesis"]
    return _forge(line, body=body)


def test_body_that_no_longer_matches_its_schema_fails_closed(tmp_path: Path) -> None:
    path, reg = _jsonl_with_entries(tmp_path)
    lines = path.read_text().splitlines()
    path.write_text("\n".join([_schema_broken_family(lines[0]), *lines[1:]]) + "\n")
    with pytest.raises((LedgerIntegrityError, ValidationError)):
        reg.verify()
    with pytest.raises((LedgerIntegrityError, ValidationError)):
        reg.trials()
    with pytest.raises((LedgerIntegrityError, ValidationError)):
        reg.record_trial(actor="research-lead", body=_body("k-next"))


def test_schema_broken_body_raises_ledger_integrity_error(tmp_path: Path) -> None:
    path, reg = _jsonl_with_entries(tmp_path)
    lines = path.read_text().splitlines()
    path.write_text("\n".join([_schema_broken_family(lines[0]), *lines[1:]]) + "\n")
    with pytest.raises(LedgerIntegrityError):
        reg.verify()


@pytest.mark.parametrize(
    ("update", "match"),
    [({"seq": 5}, "sequence gap"), ({"prev_hash": "a" * 64}, "broken link at seq 2")],
)
def test_forged_entry_with_recomputed_hash_but_wrong_seq_or_link(
    tmp_path: Path, update: dict[str, Any], match: str
) -> None:
    path, reg = _jsonl_with_entries(tmp_path, n_trials=2)
    lines = path.read_text().splitlines()
    lines[1] = _forge(lines[1], **update)
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(LedgerIntegrityError, match=match):
        reg.verify()


def test_forged_middle_entry_breaks_the_next_link(tmp_path: Path) -> None:
    path, reg = _jsonl_with_entries(tmp_path, n_trials=2)
    lines = path.read_text().splitlines()
    body = json.loads(lines[1])["body"]
    body["metrics"]["sharpe"] = 9.9
    lines[1] = _forge(lines[1], body=body)  # seq and prev_hash left correct
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(LedgerIntegrityError, match="broken link at seq 3"):
        reg.trial_sharpes()


def test_forged_tail_entry_is_caught_by_the_audit_anchor(tmp_path: Path) -> None:
    path, reg = _jsonl_with_entries(tmp_path, n_trials=1)
    head = reg.head_hash()
    lines = path.read_text().splitlines()
    body = json.loads(lines[1])["body"]
    body["metrics"]["sharpe"] = 9.9
    lines[1] = _forge(lines[1], body=body)
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(LedgerIntegrityError, match="head"):
        reg.verify()  # the audit log recorded the real head (review finding)
    with pytest.raises(LedgerIntegrityError, match="head"):
        reg.verify(expected_head=head)


# ----------------------------------------------------------------- registry checks
def test_record_trial_refuses_spec_family_that_differs_from_body_family() -> None:
    reg, audit = _two_families()
    before = reg.entries()
    bad = _body("k1", family=OTHER).model_copy(update={"spec": _spec_dict(FAMILY)})
    with pytest.raises(RegistryRefusedError, match="spec family_id does not match"):
        reg.record_trial(actor="research-lead", body=bad)
    no_family = dict(_spec_dict(FAMILY))
    del no_family["family_id"]
    with pytest.raises(RegistryRefusedError, match="spec family_id does not match"):
        reg.record_trial(actor="research-lead",
                         body=_body("k2").model_copy(update={"spec": no_family}))  # fmt: skip
    assert reg.entries() == before
    assert reg.trial_count() == 0
    assert audit.entries()[-1].outcome.startswith("refused: spec family_id")


def test_record_trial_refuses_unregistered_family_and_other_hypothesis() -> None:
    reg, _ = registry()
    with pytest.raises(RegistryRefusedError, match="not registered"):
        reg.record_trial(actor="research-lead", body=_body("k1"))
    register(reg)
    spec = _spec_dict()
    spec["hypothesis"] = {**spec["hypothesis"], "counterparty": "Someone else entirely, fixture."}
    with pytest.raises(RegistryRefusedError, match="hypothesis differs"):
        reg.record_trial(actor="research-lead", body=_body("k1").model_copy(update={"spec": spec}))
    assert reg.trial_count() == 0


def test_spec_dict_round_trips_to_the_same_spec_hash() -> None:
    s = window_spec(10, 40)
    assert StrategySpec.model_validate(json.loads(s.canonical_json())).spec_hash() == s.spec_hash()


def test_record_trial_refuses_a_spec_hash_that_does_not_match_its_spec() -> None:
    reg, _ = registry()
    register(reg)
    forged = _body("a").model_copy(update={"spec_hash": _h("forged")})
    with pytest.raises(RegistryRefusedError, match="spec_hash does not match"):
        reg.record_trial(actor="research-lead", body=forged)


def test_trial_count_never_decreases_and_global_covers_every_family() -> None:
    reg, _ = _two_families()
    seq: list[TrialBody] = [
        _body("a"), _body("a", stress=2), _body("a", stress=3),  # cost reruns: one trial
        _err("b"), _body("c", family=OTHER), _body("a", "data-b"),  # new data: new trial
        _err("b", stress=2), _body("d", family=OTHER, sr=None), _body("c", family=OTHER),
    ]  # fmt: skip
    counts: list[tuple[int, int, int]] = []
    for b in seq:
        reg.record_trial(actor="research-lead", body=b)
        counts.append((reg.trial_count(), reg.trial_count(FAMILY), reg.trial_count(OTHER)))
    for prev, cur in itertools.pairwise(counts):
        assert all(c >= p for p, c in zip(prev, cur, strict=True)), (prev, cur)
    for g, f, o in counts:
        assert g == f + o
    assert counts[-1] == (5, 3, 2)
    assert len(reg.trials()) == len(seq)


def test_trial_sharpes_take_the_lowest_stress_ok_run_with_a_sharpe() -> None:
    reg, _ = _two_families()
    for b in (
        _body("a", stress=3, sr=0.3), _body("a", stress=1, sr=0.1), _body("a", stress=2, sr=0.2),
        _err("b", stress=1), _body("b", stress=2, sr=0.25), _body("b", stress=3, sr=0.05),
        _body("c", stress=1, sr=None), _body("c", stress=2, sr=0.4),
        _err("e"),  # counts as a trial but has no Sharpe
        _body("f", family=OTHER, stress=2, sr=-0.5),
    ):  # fmt: skip
        reg.record_trial(actor="research-lead", body=b)
    assert sorted(reg.trial_sharpes(FAMILY)) == [0.1, 0.25, 0.4]
    assert reg.trial_count(FAMILY) == 4
    assert sorted(reg.trial_sharpes()) == [-0.5, 0.1, 0.25, 0.4]
    assert reg.trial_sharpes("unknown-family") == []


# ----------------------------------------------------------------- session returns
def _engine_run() -> tuple[TrialRegistry, Any]:
    reg, _ = registry()
    register(reg)
    return reg, World(1, 5, drift=0.0).trial(window_spec(10, 40))


def test_session_returns_refuses_a_trade_exiting_outside_the_session_list() -> None:
    _, out = _engine_run()
    assert out.result.trades
    last = out.sessions[-1]
    assert any(t.exit_ts.date() == last for t in out.result.trades)
    assert session_returns(out.result, out.sessions) == out.returns
    with pytest.raises(ValueError, match="outside the session list"):
        session_returns(out.result, out.sessions[:-1])


def test_session_returns_refuses_pnl_that_does_not_reconcile() -> None:
    _, out = _engine_run()
    off = dataclasses.replace(out.result, ending_equity=out.result.ending_equity + Decimal("0.01"))
    with pytest.raises(ValueError, match="reconcile"):
        session_returns(off, out.sessions)
    flat = dataclasses.replace(out.result, trades=(), ending_equity=out.result.starting_equity)
    assert session_returns(flat, out.sessions) == (0.0,) * len(out.sessions)


def test_a_reconciliation_failure_is_still_recorded_as_an_error_trial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def drifting(*args: Any, **kwargs: Any) -> Any:
        res = real_run_backtest(*args, **kwargs)
        return dataclasses.replace(res, ending_equity=res.ending_equity + Decimal(1))

    monkeypatch.setattr(harness_mod, "run_backtest", drifting)
    reg, _ = registry()
    register(reg)
    # 4E: a recorded failure raises TrialFailed (a decided outcome for the drain),
    # chained to the original error.
    with pytest.raises(harness_mod.TrialFailed, match="reconcile") as info:
        World(1, 5, drift=0.0).trial(window_spec(10, 40))
    assert isinstance(info.value.__cause__, ValueError)
    (t,) = reg.trials()
    assert t.status == "error"
    assert t.metrics is None
    assert t.error is not None
    assert "reconcile" in t.error
    assert reg.trial_count() == 1


# ----------------------------------------------------------------- splits
@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({"train_len": 0, "test_len": 5, "purge": 0, "embargo": 0}, "train_len"),
        ({"train_len": 5, "test_len": 0, "purge": 0, "embargo": 0}, "test_len"),
        ({"train_len": 5, "test_len": 5, "purge": -1, "embargo": 0}, ">= 0"),
        ({"train_len": 5, "test_len": 5, "purge": 0, "embargo": -1}, ">= 0"),
    ],
)
def test_walk_forward_folds_validates_arguments(kw: dict[str, int], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        walk_forward_folds(40, **kw)


def test_walk_forward_folds_tiny_inputs() -> None:
    assert walk_forward_folds(2, train_len=1, test_len=1, purge=0, embargo=0) == [Fold((0,), (1,))]
    (f,) = walk_forward_folds(15, train_len=10, test_len=3, purge=2, embargo=2)  # exact fit
    assert (f.train, f.test) == (tuple(range(10)), (12, 13, 14))
    with pytest.raises(ValueError, match="not enough"):
        walk_forward_folds(14, train_len=10, test_len=3, purge=2, embargo=2)
    with pytest.raises(ValueError, match="not enough"):
        walk_forward_folds(0, train_len=1, test_len=1, purge=0, embargo=0)
    gapped = walk_forward_folds(30, train_len=5, test_len=2, purge=1, embargo=1, step=7)
    assert [x.test for x in gapped] == [(6, 7), (13, 14), (20, 21), (27, 28)]


def test_walk_forward_folds_rejects_a_negative_step(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[int] = []

    def bounded(*args: Any, **kwargs: Any) -> Fold:
        made.append(1)
        if len(made) > 1000:
            raise RuntimeError("runaway fold loop")
        return Fold(*args, **kwargs)

    monkeypatch.setattr(splits_mod, "Fold", bounded)
    with pytest.raises(ValueError, match="step"):
        walk_forward_folds(40, train_len=5, test_len=5, purge=0, embargo=0, step=-1)


@pytest.mark.parametrize(
    "fold",
    [
        Fold(tuple(range(30, 60)), tuple(range(10))),  # train after test
        Fold(tuple(range(-5, 0)), tuple(range(10, 20))),  # negative = last sessions
    ],
)
def test_walk_forward_refuses_training_after_test(fold: Fold) -> None:
    with pytest.raises(ValueError, match="train"):
        walk_forward(noise_matrix(0, m=3, t=60), [fold])


@pytest.mark.parametrize(
    ("n", "groups", "k", "match"),
    [(10, 4, 0, "k_test"), (10, 4, 4, "k_test"), (10, 1, 1, "k_test"), (3, 4, 1, "n_groups")],
)
def test_cpcv_folds_validates_arguments(n: int, groups: int, k: int, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        cpcv_folds(n, n_groups=groups, k_test=k, purge=0, embargo=0)


def test_cpcv_tiny_inputs() -> None:
    assert cpcv_folds(2, n_groups=2, k_test=1, purge=0, embargo=0) == [
        Fold((1,), (0,), (0,)),
        Fold((0,), (1,), (1,)),
    ]
    with pytest.raises(ValueError, match="train and test"):  # purge eats all training data
        cpcv_folds(2, n_groups=2, k_test=1, purge=1, embargo=1)
    res = cpcv(noise_matrix(9, m=2, t=4), n_groups=2, k_test=1, purge=0, embargo=0)
    assert res.n_paths == 1
    assert len(res.path_returns[0]) == 4


# ----------------------------------------------------------------- PBO
def test_pbo_identical_variants_tie_at_the_median_and_count_as_overfit() -> None:
    xs = noise_matrix(4, m=1, t=40)["v00"]
    res = pbo({"a": xs, "b": list(xs), "c": list(xs)}, n_blocks=4)
    assert all(lg == 0.0 for lg in res.logits)
    assert res.pbo == 1.0


def test_pbo_with_two_blocks() -> None:
    res = pbo(planted_matrix(1, m=4, t=41, sr=0.5), n_blocks=2)
    assert len(res.logits) == math.comb(2, 1)
    assert res.dropped_sessions == 1
    assert res.n_blocks == 2
    assert res.pbo in {0.0, 0.5, 1.0}
    with pytest.raises(ValueError, match="fewer than 2"):
        pbo(noise_matrix(1, m=2, t=3), n_blocks=2)
    for bad in (0, -2):
        with pytest.raises(ValueError, match="even"):
            pbo(noise_matrix(1, m=2, t=40), n_blocks=bad)


# ----------------------------------------------------------------- DSR
def test_dsr_with_negative_sharpe_and_one_trial() -> None:
    xs = planted_matrix(6, m=1, t=300, sr=-0.3)["v00"]
    rep = deflated_sharpe(xs, family_trials=1, family_sharpes=[], global_trials=1,
                          global_sharpes=[])  # fmt: skip
    assert rep.sharpe < 0
    assert rep.family.sr_benchmark == 0.0
    assert rep.global_.sr_benchmark == 0.0
    sr, g3, g4 = sharpe(xs), skewness(xs), kurtosis(xs)
    assert sr is not None
    assert g3 is not None
    assert g4 is not None
    assert rep.family.dsr == pytest.approx(probabilistic_sharpe(sr, 0.0, 300, g3, g4))
    assert rep.conservative_dsr < 0.05


def test_dsr_rejects_zero_trials_short_and_flat_series() -> None:
    xs = planted_matrix(6, m=1, t=50, sr=0.1)["v00"]
    with pytest.raises(ValueError, match="n_trials"):
        deflated_sharpe(xs, family_trials=0, family_sharpes=[], global_trials=1,
                        global_sharpes=[])  # fmt: skip
    with pytest.raises(ValueError, match="at least 2"):
        deflated_sharpe([0.01], family_trials=1, family_sharpes=[], global_trials=1,
                        global_sharpes=[])  # fmt: skip
    with pytest.raises(ValueError, match="no variance"):
        deflated_sharpe([0.01] * 10, family_trials=1, family_sharpes=[], global_trials=1,
                        global_sharpes=[])  # fmt: skip
    with pytest.raises(ValueError, match="at least 2"):
        probabilistic_sharpe(0.1, 0.0, 1, 0.0, 3.0)
    with pytest.raises(ValueError, match="variance"):
        expected_max_sharpe(5, -1e-9)


@pytest.mark.parametrize(
    ("sr", "skew", "kurt"),
    [(1.0, 3.0, 1.0), (1.0, 1.0, 1.0), (-1.0, -3.0, 1.0), (2.0, 0.0, 0.0)],
)
def test_psr_refuses_a_non_positive_denominator(sr: float, skew: float, kurt: float) -> None:
    with pytest.raises(ValueError, match="non-positive"):
        probabilistic_sharpe(sr, 0.0, 100, skew, kurt)


@pytest.mark.parametrize("jump", [1.0, -1.0])
def test_dsr_on_extremely_skewed_series_is_a_probability(jump: float) -> None:
    xs = [0.0] * 199 + [jump]
    rep = deflated_sharpe(xs, family_trials=3, family_sharpes=[0.0, 0.1, -0.1],
                          global_trials=50, global_sharpes=[0.0, 0.1, -0.1])  # fmt: skip
    assert abs(rep.skew) > 10
    assert rep.kurtosis > 100
    for d in (rep.family.dsr, rep.global_.dsr):
        assert math.isfinite(d)
        assert 0.0 <= d <= 1.0
    assert rep.conservative_dsr < 0.95  # one lucky day is not an edge


# ----------------------------------------------------------------- local audit sink
def _audit(path: Path) -> JsonlAuditLog:
    return JsonlAuditLog(path, FakeClock(T0))


def test_local_audit_chain_detects_tampering(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = _audit(path)
    for i in range(3):
        log.append(actor="research-lead", action="fixture", inputs={"i": i}, outcome="ok")
    head = log.head_hash()
    log.verify_chain(expected_head=head)
    lines = path.read_text().splitlines()
    edited = json.loads(lines[1])
    edited["outcome"] = "forged"
    for bad, match in (
        ([lines[0], json.dumps(edited), lines[2]], "content hash"),
        ([lines[0], lines[2], lines[1]], "sequence gap"),
        ([lines[0], lines[2]], "sequence gap"),
    ):
        path.write_text("\n".join(bad) + "\n")
        with pytest.raises(AuditIntegrityError, match=match):
            _audit(path).verify_chain()
        with pytest.raises(AuditIntegrityError, match=match):
            _audit(path).append(actor="research-lead", action="fixture", inputs={}, outcome="ok")
        assert path.read_text() == "\n".join(bad) + "\n"
    path.write_text("\n".join(lines[:2]) + "\n")
    _audit(path).verify_chain()
    with pytest.raises(AuditIntegrityError, match="head"):
        _audit(path).verify_chain(expected_head=head)


def test_local_audit_partial_line_fails_closed_and_secrets_are_redacted(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = _audit(path)
    log.append(actor="research-lead", action="fixture",
               inputs={"api_key": "FAKE-KEY-NOT-REAL", "nested": {"password": "FAKE-PW"}},
               outcome="ok")  # fmt: skip
    text = path.read_text()
    assert "FAKE-KEY-NOT-REAL" not in text
    assert "FAKE-PW" not in text
    path.write_text(text + '{"seq": 2, "act')
    with pytest.raises((AuditIntegrityError, ValidationError)):
        log.verify_chain()
    with pytest.raises((AuditIntegrityError, ValidationError)):
        log.append(actor="research-lead", action="fixture", inputs={}, outcome="ok")
    assert path.read_text() == text + '{"seq": 2, "act'


# ----------------------------------------------------------------- CLI
def _cli_register(tmp: Path) -> int:
    del tmp  # the CLI always uses the governance registry (tmp/reg via the fixture)
    return main(["register-family", "--id", "fixture-family",
                 "--counterparty", HYP["counterparty"],
                 "--why-persists", HYP["why_persists"]])  # fmt: skip


def test_cli_duplicate_family_is_refused_logged_and_leaves_the_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli_register(tmp_path) == 0
    ledger = (tmp_path / "reg" / "ledger.jsonl").read_text()
    assert _cli_register(tmp_path) == EXIT_REFUSED
    assert "already registered" in capsys.readouterr().err
    assert (tmp_path / "reg" / "ledger.jsonl").read_text() == ledger
    log = _audit(tmp_path / "reg" / "audit.jsonl")
    log.verify_chain()
    assert [e.outcome.split(":")[0] for e in log.entries()] == ["recorded", "refused"]


def _cli_run_args(tmp: Path, start: date, end: date) -> list[str]:
    args = _files(tmp, approved=True)
    args[args.index("--start") + 1] = start.isoformat()
    args[args.index("--end") + 1] = end.isoformat()
    return args


@pytest.mark.parametrize(
    ("start", "end"),
    [(BEFORE[0], BOUNDARY), (SEALED[0], SEALED[1]), (BEFORE[0], date(2030, 1, 1))],
)
def test_cli_run_refuses_a_window_reaching_the_holdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], start: date, end: date
) -> None:
    make_lake(tmp_path / "lake")
    assert _cli_register(tmp_path) == 0
    assert main(_cli_run_args(tmp_path, start, end)) == EXIT_REFUSED
    assert "sealed holdout" in capsys.readouterr().err
    lines = (tmp_path / "reg" / "ledger.jsonl").read_text().splitlines()
    assert [json.loads(x)["kind"] for x in lines] == ["family"]
    assert not (tmp_path / "out").exists()


def test_cli_run_ending_the_day_before_the_boundary_is_allowed(tmp_path: Path) -> None:
    make_lake(tmp_path / "lake")
    assert _cli_register(tmp_path) == 0
    assert main(_cli_run_args(tmp_path, BEFORE[0], BEFORE[-1])) == 0
    lines = (tmp_path / "reg" / "ledger.jsonl").read_text().splitlines()
    body = json.loads(lines[-1])["body"]
    assert [json.loads(x)["kind"] for x in lines] == ["family", "trial", "trial", "trial"]
    assert body["run"]["last_session"] == BEFORE[-1].isoformat()


def test_cli_holdout_refusal_is_audited(tmp_path: Path) -> None:
    make_lake(tmp_path / "lake")
    assert _cli_register(tmp_path) == 0
    assert main(_cli_run_args(tmp_path, BEFORE[0], BOUNDARY)) == EXIT_REFUSED
    log = _audit(tmp_path / "reg" / "audit.jsonl")
    assert log.entries()[-1].outcome.startswith("refused")
