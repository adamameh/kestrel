"""Trial registry: append-only, every run recorded, counts per family and global."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from tests.backtester.helpers import HYP
from tests.validation.helpers import World, grid_specs, register, registry
from tests.validation.synth import FAMILY, window_spec

from kestrel_validation import trials
from kestrel_validation.dsr import deflated_sharpe
from kestrel_validation.trials import (
    InMemoryLedgerStore,
    JsonlLedgerStore,
    LedgerIntegrityError,
    RegistryRefusedError,
    TrialRegistry,
)

OTHER_HYP = {
    "counterparty": "A different fixture counterparty for a second family.",
    "why_persists": "Fixture only; exists to exercise a second registered family.",
}


def test_registry_api_is_append_and_read_only() -> None:
    public = {n for n in dir(TrialRegistry) if not n.startswith("_")}
    assert public == {
        "register_family", "record_trial", "record_holdout_read", "audit_refusal",
        "entries", "head_hash", "verify", "family", "trials", "trial_count", "key_count",
        "trial_sharpes", "holdout_reads", "audit_log",
        # Phase 4C: robustness records + weekly cap reads (still append + read only)
        "record_robustness", "robustness_runs", "cap_refusal", "weekly_usage",
        "robustness_done",
    }  # fmt: skip
    for store in (InMemoryLedgerStore, JsonlLedgerStore):
        assert {n for n in dir(store) if not n.startswith("_")} == {"entries", "append"}


def test_families_are_registered_once_and_logged() -> None:
    reg, audit = registry()
    register(reg)
    with pytest.raises(RegistryRefusedError, match="already registered"):
        register(reg)
    fam = reg.family(FAMILY)
    assert fam is not None
    assert fam.hypothesis.counterparty == HYP["counterparty"]
    outcomes = [(e.action, e.outcome[:8]) for e in audit.entries()]
    assert outcomes == [("trial_registry.family", "recorded"),
                        ("trial_registry.family", "refused:")]  # fmt: skip


def test_trial_needs_a_registered_family_with_the_same_hypothesis() -> None:
    reg, audit = registry()
    w = World(0, 10, drift=0.0)
    with pytest.raises(RegistryRefusedError, match="not registered"):
        w.trial(window_spec(10, 40))
    register(reg)
    other = window_spec(10, 40, hypothesis=OTHER_HYP)
    with pytest.raises(RegistryRefusedError, match="hypothesis differs"):
        w.trial(other)
    assert reg.trial_count() == 0
    assert [e.outcome.split(":")[0] for e in audit.entries()] == ["refused", "recorded", "refused"]


def test_every_run_is_recorded_with_its_stamp_and_metrics() -> None:
    reg, _ = registry()
    register(reg)
    w = World(1, 20, drift=0.0001)
    s = window_spec(15, 45)
    out = w.trial(s, stress=2)
    t = reg.trials()[0]
    assert (t.family_id, t.strategy_id, t.stress, t.status) == (FAMILY, s.strategy_id, 2, "ok")
    assert t.spec_hash == s.spec_hash() == out.result.stamp.spec_hash
    assert t.data_hash == out.result.stamp.data_hash
    assert t.config_hash == out.result.stamp.config_hash
    assert t.git_sha == "test-sha"
    assert len(t.cost_hash) == 64
    assert t.spec == json.loads(s.canonical_json())  # every parameter
    assert t.run["first_session"] == w.days[0].isoformat()
    assert t.metrics is not None
    assert t.metrics.n_sessions == 20
    assert t.metrics.n_trades == len(out.result.trades)
    assert len(out.returns) == 20


def test_failed_runs_are_recorded_then_raised() -> None:
    from tests.backtester.helpers import zero_costs  # noqa: PLC0415

    reg, _ = registry()
    register(reg)
    w = World(1, 5, drift=0.0)
    with pytest.raises(Exception, match="QQQ"):
        w.trial(window_spec(10, 40), costs=zero_costs(["SPY"]))  # no QQQ cost row
    (t,) = reg.trials()
    assert t.status == "error"
    assert t.metrics is None
    assert t.error
    assert reg.trial_count() == 1  # failures count toward the deflation


def test_cost_stress_reruns_share_one_trial_but_new_params_or_windows_do_not() -> None:
    reg, _ = registry()
    register(reg)
    w = World(2, 15, drift=0.0)
    for k in (1, 2, 3):
        w.trial(window_spec(10, 40), stress=k)
    assert len(reg.trials()) == 3
    assert reg.trial_count() == 1
    w.trial(window_spec(10, 30))
    assert reg.trial_count() == 2
    World(2, 14, drift=0.0).trial(window_spec(10, 40))  # shorter window
    assert reg.trial_count() == 3
    assert len(reg.trial_sharpes()) == 3


def test_family_and_global_counts() -> None:
    reg, _ = registry()
    register(reg)
    register(reg, "other-family", OTHER_HYP)
    w = World(3, 10, drift=0.0)
    for s in grid_specs()[:4]:
        w.trial(s)
    for s in grid_specs("other-family")[:2]:
        w.trial(s.model_copy(update={"hypothesis": s.hypothesis.model_validate(OTHER_HYP)}))
    assert reg.trial_count(FAMILY) == 4
    assert reg.trial_count("other-family") == 2
    assert reg.trial_count() == 6


def test_splitting_one_idea_into_many_families_does_not_lower_the_global_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner: the same 8 variants as one family, or as 8 families of one each.
    The global count (and the conservative DSR that 4D uses) must not drop."""
    w = World(4, 40, drift=0.0001)
    specs = grid_specs()[:8]

    one, _ = registry()
    register(one)
    rets = [w.trial(s).returns for s in specs]

    monkeypatch.setattr(trials, "GOVERNANCE_DIR", tmp_path / "second-world")
    split, _ = registry()
    for i, s in enumerate(specs):
        fam = f"split-family-{i}"
        register(split, fam)
        w.trial(s.model_copy(update={"family_id": fam}))

    assert one.trial_count() == 8  # `one` keeps its own store and audit
    assert split.trial_count() == 8
    assert all(split.trial_count(f"split-family-{i}") == 1 for i in range(8))

    best = max(range(8), key=lambda i: one.trial_sharpes(FAMILY)[i])
    a = deflated_sharpe(
        rets[best],
        family_trials=one.trial_count(FAMILY),
        family_sharpes=one.trial_sharpes(FAMILY),
        global_trials=one.trial_count(),
        global_sharpes=one.trial_sharpes(),
    )
    fam = f"split-family-{best}"
    b = deflated_sharpe(rets[best], family_trials=split.trial_count(fam),
                        family_sharpes=split.trial_sharpes(fam),
                        global_trials=split.trial_count(),
                        global_sharpes=split.trial_sharpes())  # fmt: skip
    assert b.family.dsr >= a.family.dsr  # the split family looks better on its own...
    assert b.conservative_dsr == pytest.approx(a.conservative_dsr)  # ...but 4D sees no gain


def test_jsonl_ledger_persists_and_fails_closed_on_tampering(governance_dir: Path) -> None:
    path = governance_dir / "ledger.jsonl"
    reg, _ = registry()
    register(reg)
    w = World(5, 10, drift=0.0)
    w.trial(window_spec(10, 40))
    w.trial(window_spec(10, 30))
    head = reg.head_hash()

    again, _ = registry()  # a new process sees the same ledger
    assert again.trial_count() == 2
    again.verify(expected_head=head)

    lines = path.read_text().splitlines()
    edited = json.loads(lines[1])
    edited["body"]["metrics"]["sharpe"] = 9.9
    for bad in (
        [lines[0], json.dumps(edited), lines[2]],  # edit a result
        [lines[0], lines[2], lines[1]],  # reorder
        [lines[0], lines[2]],  # delete from the middle
    ):
        path.write_text("\n".join(bad) + "\n")
        with pytest.raises(LedgerIntegrityError):
            again.trials()
        with pytest.raises(LedgerIntegrityError):
            w.trial(window_spec(5, 30))  # no append onto a broken chain
    path.write_text("\n".join(lines[:2]) + "\n")  # tail removed (drop a failed trial)
    with pytest.raises(LedgerIntegrityError, match="head"):
        again.verify()  # the audit log anchors the head (review finding)
    with pytest.raises(LedgerIntegrityError, match="anchor"):
        w.trial(window_spec(5, 30))  # and no append onto a truncated ledger


def test_concurrent_appends_keep_one_chain() -> None:
    reg, _ = registry()
    register(reg)
    w = World(6, 8, drift=0.0)
    specs = grid_specs()
    threads = [threading.Thread(target=w.trial, args=(s,)) for s in specs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    reg.verify()
    assert reg.trial_count() == len(specs)
    assert [e.seq for e in reg.entries()] == list(range(1, len(specs) + 2))
