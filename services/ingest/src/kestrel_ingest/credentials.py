"""Load Alpaca key pairs from Secret Manager into memory (hard rule 2).

Values go straight into ``SecretStr`` and are never printed, logged, or put in
exception messages. By default only ``alpaca-data-*`` names load: ingest never
touches the trading pair, which belongs to the executor. The operator key-check
script (scripts/check_alpaca_keys.py) passes its own name pattern explicitly.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Final

from pydantic import SecretStr

from kestrel_core.config import SecretRef
from kestrel_core.redaction import register_secret
from kestrel_ingest.alpaca_http import AlpacaCredentials

__all__ = [
    "DATA_KEY_ID",
    "DATA_NAME_RE",
    "DATA_SECRET_KEY",
    "SecretAccessor",
    "SecretLoadError",
    "load_data_credentials",
    "load_pair",
]

DATA_KEY_ID: Final = SecretRef(name="alpaca-data-key-id")
DATA_SECRET_KEY: Final = SecretRef(name="alpaca-data-secret-key")

DATA_NAME_RE: Final = re.compile(r"^alpaca-data-[a-z0-9-]+$")

# Takes a full resource path, returns the payload bytes.
SecretAccessor = Callable[[str], bytes]


class SecretLoadError(RuntimeError):
    """A secret could not be read or was empty. The message names the secret only."""


def _secret_manager_accessor() -> SecretAccessor:
    # Imported lazily so tests and offline tools never need Google credentials.
    from google.cloud import secretmanager  # noqa: PLC0415

    client = secretmanager.SecretManagerServiceClient()

    def access(resource: str) -> bytes:
        return bytes(client.access_secret_version(name=resource).payload.data)

    return access


def _load_one(
    project_id: str, ref: SecretRef, accessor: SecretAccessor, allowed: re.Pattern[str]
) -> SecretStr:
    if not allowed.match(ref.name):
        raise SecretLoadError(f"refusing to load secret {ref.name!r}: name not allowed here")
    try:
        raw = accessor(ref.resource_path(project_id))
    except Exception as exc:  # noqa: BLE001 - any client failure: report the name only
        # Never chain: keep any client internals out of tracebacks and logs.
        raise SecretLoadError(
            f"could not read secret {ref.name!r} ({type(exc).__name__})"
        ) from None
    try:
        value = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise SecretLoadError(f"secret {ref.name!r} is not UTF-8") from None
    register_secret(value)
    if not value:
        raise SecretLoadError(f"secret {ref.name!r} is empty")
    if not value.isascii() or not value.isprintable():
        # Headers must be ASCII; a later encode error would echo a character.
        raise SecretLoadError(f"secret {ref.name!r} has non-ASCII or control characters")
    return SecretStr(value)


def load_pair(
    project_id: str,
    key_id: SecretRef,
    secret_key: SecretRef,
    *,
    accessor: SecretAccessor | None = None,
    allowed: re.Pattern[str] = DATA_NAME_RE,
) -> AlpacaCredentials:
    for ref in (key_id, secret_key):
        if not allowed.match(ref.name):
            raise SecretLoadError(f"refusing to load secret {ref.name!r}: name not allowed here")
    acc = accessor if accessor is not None else _secret_manager_accessor()
    return AlpacaCredentials(
        key_id=_load_one(project_id, key_id, acc, allowed),
        secret_key=_load_one(project_id, secret_key, acc, allowed),
    )


def load_data_credentials(
    project_id: str, *, accessor: SecretAccessor | None = None
) -> AlpacaCredentials:
    """The market-data pair. Ingest must never load anything else."""
    return load_pair(project_id, DATA_KEY_ID, DATA_SECRET_KEY, accessor=accessor)
