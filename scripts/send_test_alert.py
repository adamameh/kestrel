"""Send ONE fixture BUY alert, clearly labelled TEST, to the owner's Slack channel.
YOU run this with your own ADC; it reads the webhook from Secret Manager:

    KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=kestrel-agent-518402 \\
      uv run python -m scripts.send_test_alert --yes

The webhook URL is never printed, logged or written anywhere; output is the HTTP
outcome only. No broker, no orders, no audit write (owner test, not a runtime action).
Without --yes it prints the message it would send and exits.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from typing import Any

from scripts.alerts_dry_run import fixture_alerts

from kestrel_alerts.formatting import slack_payload
from kestrel_alerts.slack import (
    AlertSink,
    DeliveryError,
    SecretAccessor,
    SlackWebhookSink,
    WebhookConfigError,
    load_webhook_url,
)
from kestrel_core.config import ModeAssertionError, load_settings

TEST_BANNER = "*[TEST] Kestrel alert test: fixture data, NOT a signal, no order placed*"


def build_test_payload() -> dict[str, Any]:
    payload = slack_payload(fixture_alerts()["buy"])
    return {"text": f"{TEST_BANNER}\n{payload['text']}\n_[TEST] end_"}


def run(
    argv: Sequence[str] | None = None,
    *,
    accessor: SecretAccessor | None = None,
    sink: AlertSink | None = None,
) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--yes", action="store_true", help="actually send to Slack")
    args = ap.parse_args(argv)

    payload = build_test_payload()
    if not args.yes:
        print("Would send (no --yes, nothing sent):\n")  # noqa: T201
        print(payload["text"])  # noqa: T201
        return 0
    try:
        settings = load_settings()
    except ModeAssertionError as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)  # noqa: T201
        return 2
    if settings.gcp_project_id is None:
        print("KESTREL_GCP_PROJECT_ID is required", file=sys.stderr)  # noqa: T201
        return 2
    owned: SlackWebhookSink | None = None
    try:
        if sink is None:
            owned = SlackWebhookSink(load_webhook_url(settings.gcp_project_id, accessor=accessor))
            sink = owned
        sink.send(payload)
    except (WebhookConfigError, DeliveryError) as exc:
        print(f"test alert NOT sent: {exc}", file=sys.stderr)  # noqa: T201
        return 1
    finally:
        if owned is not None:
            owned.close()
    print("test alert sent (HTTP 200). Check your Slack channel.")  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
