"""Pub/Sub transport for research submissions (Phase 4E).

* ``publish_submission``: research side. Needs only roles/pubsub.publisher on the
  submissions topic; it gets back a message id, never a write handle.
* ``drain``: governance side (roles/pubsub.subscriber on the subscription). Pulls
  synchronously, decides each message with ``kestrel_validation.submissions``,
  acknowledges decided messages. A ``NotYet`` message (a dependency not recorded
  yet, e.g. a trial before its family) is nacked and the drain goes on: Pub/Sub
  redelivers it after the subscription's retry back-off and dead-letters it after
  the maximum delivery attempts (an alert fires on the dead-letter topic). Any
  other exception stops the drain and returns the rest unacked (fail closed).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from kestrel_validation.submissions import NotYet, Outcome, Submission

__all__ = ["DrainReport", "drain", "publish_submission"]

PULL_BATCH: Final = 20
TIMEOUT_S: Final = 30.0


class _Publisher(Protocol):
    def publish(self, topic: str, data: bytes) -> Any: ...


class _Subscriber(Protocol):
    def pull(self, *, request: dict[str, Any], timeout: float) -> Any: ...

    def acknowledge(self, *, request: dict[str, Any]) -> Any: ...

    def modify_ack_deadline(self, *, request: dict[str, Any]) -> Any: ...


def publish_submission(publisher: _Publisher, topic_path: str, sub: Submission) -> str:
    future = publisher.publish(topic_path, sub.model_dump_json().encode())
    return str(future.result(timeout=TIMEOUT_S))


@dataclass
class DrainReport:
    decided: dict[str, int] = field(default_factory=dict)
    deferred: int = 0  # NotYet: nacked for a later redelivery
    stopped: str | None = None  # why the drain stopped early (message left unacked)


def drain(
    subscriber: _Subscriber,
    subscription_path: str,
    decide: Callable[[bytes], tuple[Outcome, str]],
    *,
    max_messages: int = 200,
) -> DrainReport:
    report = DrainReport()
    done = 0
    while done < max_messages:
        resp = subscriber.pull(
            request={"subscription": subscription_path,
                     "max_messages": min(PULL_BATCH, max_messages - done)},
            timeout=TIMEOUT_S,
        )  # fmt: skip
        msgs = list(resp.received_messages)
        if not msgs:
            break
        for i, m in enumerate(msgs):
            done += 1  # every handled delivery spends budget (no hot loop on retries)
            try:
                outcome, _ = decide(bytes(m.message.data))
            except NotYet:
                subscriber.modify_ack_deadline(request={
                    "subscription": subscription_path, "ack_ids": [m.ack_id],
                    "ack_deadline_seconds": 0,
                })  # fmt: skip
                report.deferred += 1
                continue
            except Exception as exc:  # noqa: BLE001 - not a decision: leave it for redelivery
                rest = [x.ack_id for x in msgs[i:]]
                subscriber.modify_ack_deadline(request={
                    "subscription": subscription_path, "ack_ids": rest,
                    "ack_deadline_seconds": 0,
                })  # fmt: skip
                report.stopped = f"{type(exc).__name__}: {exc}"[:300]
                return report
            subscriber.acknowledge(request={"subscription": subscription_path,
                                            "ack_ids": [m.ack_id]})  # fmt: skip
            report.decided[outcome.value] = report.decided.get(outcome.value, 0) + 1
    return report
