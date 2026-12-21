"""Operator key check: is each Alpaca key pair in the right Secret Manager slot?

Run it yourself (it reads secrets with your Application Default Credentials):

    KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=<project> uv run python scripts/check_alpaca_keys.py

For each pair (alpaca-paper-*, alpaca-data-*) it loads the keys into memory and
makes ONE request, GET /v2/account on the PAPER host, then prints only the
account number's last 4 characters and its status. Keys are never printed or
logged. The client's allowlist holds that single (host, path); no other
endpoint, order or otherwise, can be reached.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from typing import Any, Final

from kestrel_core.config import PAPER_BROKER_HOST, SecretRef, load_settings
from kestrel_ingest.alpaca_http import AlpacaHTTPError, ReadOnlyAlpacaClient
from kestrel_ingest.credentials import SecretAccessor, SecretLoadError, load_pair

ACCOUNT_URL: Final = f"https://{PAPER_BROKER_HOST}/v2/account"
ACCOUNT_ONLY: Final = frozenset({(PAPER_BROKER_HOST, "/v2/account")})
PAIR_NAMES: Final = re.compile(r"^alpaca-(paper|data)-(key-id|secret-key)$")
PAIRS: Final = (
    (
        "alpaca-paper",
        SecretRef(name="alpaca-paper-key-id"),
        SecretRef(name="alpaca-paper-secret-key"),
    ),
    ("alpaca-data", SecretRef(name="alpaca-data-key-id"), SecretRef(name="alpaca-data-secret-key")),
)


def _last4(value: Any) -> str:
    if not isinstance(value, str) or len(value) < 4 or not value[-4:].isalnum():
        return "????"
    return value[-4:]


def check_pairs(
    project_id: str,
    *,
    accessor: SecretAccessor | None = None,
    client_factory: Callable[..., ReadOnlyAlpacaClient] = ReadOnlyAlpacaClient,
    out: Callable[[str], object] = lambda s: sys.stdout.write(s + "\n"),
) -> int:
    failures = 0
    for label, kid, sk in PAIRS:
        try:
            creds = load_pair(project_id, kid, sk, accessor=accessor, allowed=PAIR_NAMES)
            with client_factory(creds, allowed=ACCOUNT_ONLY, max_requests=1) as client:
                acct = client.get_json(ACCOUNT_URL)
        except (SecretLoadError, AlpacaHTTPError) as exc:
            out(f"{label}: FAILED ({exc})")
            failures += 1
            continue
        if not isinstance(acct, dict):
            out(f"{label}: FAILED (unexpected response shape)")
            failures += 1
            continue
        status = acct.get("status")
        ok = isinstance(status, str) and re.fullmatch(r"[A-Za-z_]{1,40}", status)
        status_text = status if ok else "?"
        out(f"{label}: paper account ...{_last4(acct.get('account_number'))} status={status_text}")
    return 1 if failures else 0


def main() -> int:
    settings = load_settings()  # mode assertion: paper only
    if not settings.gcp_project_id:
        sys.stdout.write("set KESTREL_GCP_PROJECT_ID\n")
        return 2
    return check_pairs(settings.gcp_project_id)


if __name__ == "__main__":
    raise SystemExit(main())
