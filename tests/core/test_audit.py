"""Audit log: append-only interface, immutable entries, tamper-evident chain."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from kestrel_core.audit import GENESIS_HASH, InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.errors import AuditIntegrityError


def fill(log: InMemoryAuditLog, n: int = 3) -> None:
    for i in range(n):
        log.append(actor="research-lead", action="tool.call", inputs={"i": i}, outcome="ok")


def test_append_assigns_seq_and_chains(audit: InMemoryAuditLog) -> None:
    fill(audit)
    es = audit.entries()
    assert [e.seq for e in es] == [1, 2, 3]
    assert es[0].prev_hash == GENESIS_HASH
    assert es[1].prev_hash == es[0].hash
    assert audit.head_hash() == es[2].hash
    audit.verify_chain(expected_head=es[2].hash)


def test_entries_record_required_fields(audit: InMemoryAuditLog, clock: FakeClock) -> None:
    e = audit.append(
        actor="a1",
        action="llm.call",
        inputs={"model": "x"},
        outcome="ok",
        cost_usd=Decimal("0.0123"),
    )
    assert e.timestamp == clock.now()
    assert e.cost_usd == Decimal("0.0123")


@pytest.mark.parametrize(
    "name",
    [
        "update",
        "edit",
        "delete",
        "remove",
        "pop",
        "clear",
        "truncate",
        "replace",
        "__setitem__",
        "__delitem__",
        "insert",
        "extend",
    ],
)
def test_no_mutating_api(audit: InMemoryAuditLog, name: str) -> None:
    assert not hasattr(audit, name)


def test_cannot_add_attributes_to_log(audit: InMemoryAuditLog) -> None:
    with pytest.raises(AttributeError):
        audit.delete = lambda: None  # type: ignore[attr-defined]


def test_entries_are_frozen(audit: InMemoryAuditLog) -> None:
    fill(audit, 1)
    e = audit.entries()[0]
    with pytest.raises(ValidationError):
        e.outcome = "rewritten"  # type: ignore[misc]


def test_entries_returns_immutable_copies(audit: InMemoryAuditLog) -> None:
    fill(audit, 1)
    es = audit.entries()
    assert isinstance(es, tuple)
    es[0].inputs["i"] = 999  # mutate the copy's nested dict
    assert audit.entries()[0].inputs["i"] == 0
    audit.verify_chain()


def test_append_return_value_is_a_copy(audit: InMemoryAuditLog) -> None:
    e = audit.append(actor="a1", action="x", inputs={"k": [1]}, outcome="ok")
    e.inputs["k"] = [2]
    assert audit.entries()[0].inputs["k"] == [1]


def test_caller_dict_mutation_after_append_has_no_effect(audit: InMemoryAuditLog) -> None:
    inputs = {"nested": {"a": 1}}
    audit.append(actor="a1", action="x", inputs=inputs, outcome="ok")  # type: ignore[arg-type]
    inputs["nested"]["a"] = 2
    assert audit.entries()[0].inputs["nested"] == {"a": 1}
    audit.verify_chain()


def test_tampered_content_fails_verify(audit: InMemoryAuditLog) -> None:
    fill(audit)
    # Simulate storage-level tampering, bypassing the public API.
    stored = audit._entries
    stored[1] = stored[1].model_copy(update={"outcome": "denied"})
    with pytest.raises(AuditIntegrityError, match="content hash"):
        audit.verify_chain()


def test_deleted_middle_entry_fails_verify(audit: InMemoryAuditLog) -> None:
    fill(audit)
    del audit._entries[1]
    with pytest.raises(AuditIntegrityError):
        audit.verify_chain()


def test_reordered_entries_fail_verify(audit: InMemoryAuditLog) -> None:
    fill(audit)
    s = audit._entries
    s[0], s[1] = s[1], s[0]
    with pytest.raises(AuditIntegrityError):
        audit.verify_chain()


def test_rehashed_forgery_breaks_link(audit: InMemoryAuditLog) -> None:
    fill(audit)
    s = audit._entries
    forged = s[1].model_copy(update={"outcome": "denied"})
    s[1] = forged.model_copy(update={"hash": forged.compute_hash()})
    with pytest.raises(AuditIntegrityError, match="broken link"):
        audit.verify_chain()


def test_tail_truncation_detected_only_with_external_head(audit: InMemoryAuditLog) -> None:
    fill(audit)
    head = audit.head_hash()
    audit._entries.pop()
    audit.verify_chain()  # internally consistent: this is the known limitation
    with pytest.raises(AuditIntegrityError, match="head"):
        audit.verify_chain(expected_head=head)


def test_secret_looking_inputs_are_redacted(audit: InMemoryAuditLog) -> None:
    e = audit.append(
        actor="a1",
        action="x",
        inputs={
            "api_key": "PKFAKE",
            "nested": {"Authorization": "Bearer z", "ok": 1},
            "items": [{"password": "p"}],
        },
        outcome="ok",
    )
    assert e.inputs["api_key"] == "[REDACTED]"
    assert e.inputs["nested"] == {"Authorization": "[REDACTED]", "ok": 1}
    assert e.inputs["items"] == [{"password": "[REDACTED]"}]
    assert "PKFAKE" not in audit.entries()[0].model_dump_json()


def test_negative_cost_rejected(audit: InMemoryAuditLog) -> None:
    with pytest.raises(ValidationError):
        audit.append(actor="a", action="x", inputs={}, outcome="ok", cost_usd=Decimal(-1))
    assert len(audit) == 0


def test_timestamps_are_utc_and_ordered(audit: InMemoryAuditLog, clock: FakeClock) -> None:
    fill(audit, 1)
    clock.advance(timedelta(seconds=1))
    fill(audit, 1)
    a, b = audit.entries()
    assert a.timestamp < b.timestamp
    assert a.timestamp.utcoffset() == timedelta(0)


def test_since_seq_filters(audit: InMemoryAuditLog) -> None:
    fill(audit, 5)
    assert [e.seq for e in audit.entries(since_seq=3)] == [4, 5]
