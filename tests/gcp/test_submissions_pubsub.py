"""Phase 4E: Pub/Sub transport for submissions (fake clients, no network)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core import exceptions as gexc
from google.auth.exceptions import RefreshError, TransportError

from kestrel_gcp.submissions_pubsub import drain, publish_submission
from kestrel_validation.submissions import NotYet, Outcome, Submission


@dataclass
class FakeSubscriber:
    queue: list[bytes]
    acked: list[str] = field(default_factory=list)
    returned: list[str] = field(default_factory=list)
    _out: set[str] = field(default_factory=set)

    def pull(self, *, request: dict[str, Any], timeout: float) -> Any:  # noqa: ARG002
        n = request["max_messages"]
        msgs = []
        for i, d in enumerate(self.queue):
            aid = f"a{i}"
            if aid in self.acked or aid in self._out:
                continue
            self._out.add(aid)
            msgs.append(SimpleNamespace(ack_id=aid, message=SimpleNamespace(data=d)))
            if len(msgs) == n:
                break
        return SimpleNamespace(received_messages=msgs)

    def acknowledge(self, *, request: dict[str, Any]) -> None:
        self.acked.extend(request["ack_ids"])

    def modify_ack_deadline(self, *, request: dict[str, Any]) -> None:
        assert request["ack_deadline_seconds"] == 0
        self.returned.extend(request["ack_ids"])


def test_decided_messages_are_acked() -> None:
    sub = FakeSubscriber([b"1", b"2", b"3"])
    rep = drain(sub, "projects/p/subscriptions/s",
                lambda raw: (Outcome.REFUSED if raw == b"2" else Outcome.RECORDED, ""))  # fmt: skip
    assert sub.acked == ["a0", "a1", "a2"]
    assert rep.decided == {"recorded": 2, "refused": 1}
    assert rep.stopped is None


def test_undecided_message_stops_the_drain_and_is_returned_unacked() -> None:
    sub = FakeSubscriber([b"ok", b"boom", b"later"])

    def decide(raw: bytes) -> tuple[Outcome, str]:
        if raw == b"boom":
            raise RuntimeError("ledger unavailable")
        return Outcome.RECORDED, ""

    rep = drain(sub, "s", decide)
    assert sub.acked == ["a0"]
    assert sub.returned == ["a1", "a2"]  # redelivered later, never dropped
    assert rep.stopped is not None
    assert "ledger unavailable" in rep.stopped


def test_not_yet_is_nacked_and_the_drain_goes_on() -> None:
    """Out of order (trial before its family): retried later, never acked as a
    refusal, and the messages behind it are still decided."""
    sub = FakeSubscriber([b"trial", b"family", b"other"])
    seen: list[bytes] = []

    def decide(raw: bytes) -> tuple[Outcome, str]:
        seen.append(raw)
        if raw == b"trial" and b"family" not in seen:
            raise NotYet("family not registered yet")
        return Outcome.RECORDED, ""

    rep = drain(sub, "s", decide, max_messages=3)
    assert sub.returned == ["a0"]
    assert sub.acked == ["a1", "a2"]
    assert rep.deferred == 1
    assert rep.stopped is None


def test_a_message_that_is_never_ready_cannot_hot_loop() -> None:
    sub = FakeSubscriber([b"x"])

    def decide(_raw: bytes) -> tuple[Outcome, str]:
        sub._out.clear()  # the fake redelivers at once, like a zero back-off
        raise NotYet("never")

    rep = drain(sub, "s", decide, max_messages=5)
    assert rep.deferred == 5
    assert sub.acked == []


class Scripted(FakeSubscriber):
    """Each pull takes the next step: an exception to raise, or None for a real answer."""

    def __init__(self, queue: list[bytes], steps: list[Exception | None]) -> None:
        super().__init__(queue)
        self.steps = steps
        self.immediate: list[bool] = []

    def pull(self, *, request: dict[str, Any], timeout: float) -> Any:
        self.immediate.append(request.get("return_immediately", False))
        step = self.steps.pop(0)
        if step is not None:
            raise step
        return super().pull(request=request, timeout=timeout)


def _err(kind: str) -> Exception:
    """google.api_core exceptions are untyped; build them in one place."""
    if kind == "RetryError":
        return gexc.RetryError("retries exhausted", cause=None)  # type: ignore[no-untyped-call]
    cls: Any = getattr(gexc, kind)
    return cls("probe")  # type: ignore[no-any-return]


LOUD: list[Exception] = [
    _err("PermissionDenied"), _err("NotFound"), _err("Unauthenticated"),
    _err("ServiceUnavailable"), _err("RetryError"),
    RefreshError("no credentials"), TransportError("no route"),  # type: ignore[no-untyped-call]
    ConnectionError("reset"),
]  # fmt: skip


def _drain(sub: FakeSubscriber) -> Any:
    return drain(sub, "s", lambda _r: (Outcome.RECORDED, ""))


def test_the_servers_empty_answer_is_empty() -> None:
    sub = Scripted([], [None])
    rep = _drain(sub)
    assert (rep.decided, rep.stopped, sub.immediate) == ({}, None, [False])


def test_a_timeout_is_empty_only_once_the_server_confirms_it() -> None:
    sub = Scripted([], [_err("DeadlineExceeded"), None])
    rep = _drain(sub)
    assert (rep.decided, rep.stopped, sub.immediate) == ({}, None, [False, True])


def test_messages_found_by_the_confirming_pull_are_decided() -> None:
    sub = Scripted([b"1", b"2"], [_err("DeadlineExceeded"), None, None])
    assert _drain(sub).decided == {"recorded": 2}
    assert sub.acked == ["a0", "a1"]


def test_two_timeouts_are_an_outage_not_an_empty_queue() -> None:
    sub = Scripted([], [_err("DeadlineExceeded"), _err("DeadlineExceeded")])
    with pytest.raises(gexc.DeadlineExceeded):
        _drain(sub)


@pytest.mark.parametrize("exc", LOUD, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("after_timeout", [False, True])
def test_an_unreadable_queue_is_never_reported_as_empty(
    exc: Exception, *, after_timeout: bool
) -> None:
    sub = Scripted([b"1"], [*([_err("DeadlineExceeded")] if after_timeout else []), exc])
    with pytest.raises(type(exc)):
        _drain(sub)
    assert sub.acked == []


def test_max_messages_bounds_one_drain() -> None:
    sub = FakeSubscriber([b"x"] * 50)
    rep = drain(sub, "s", lambda _r: (Outcome.RECORDED, ""), max_messages=7)
    assert len(sub.acked) == 7
    assert rep.decided == {"recorded": 7}


def test_publish_sends_the_submission_json_only() -> None:
    sent: list[tuple[str, bytes]] = []

    class Pub:
        def publish(self, topic: str, data: bytes) -> Any:
            sent.append((topic, data))
            return SimpleNamespace(result=lambda **_k: "mid-1")

    s = Submission(submission_id="0" * 32, submitted_at=datetime(2026, 12, 21, tzinfo=UTC),
                   actor="research-lead", kind="family", body={"x": 1})  # fmt: skip
    assert publish_submission(Pub(), "projects/p/topics/t", s) == "mid-1"
    assert Submission.model_validate_json(sent[0][1]) == s
