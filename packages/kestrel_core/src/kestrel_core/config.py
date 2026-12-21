"""Typed runtime settings and the trading-mode startup assertion.

Rules this module enforces (CLAUDE.md hard rules 1 and 2):

* The mode must be set explicitly: ``KESTREL_MODE=paper``. Unset, empty, or
  any other value refuses to start. PAPER is the only mode that exists before
  Phase 11, so no live code path can be selected by config.
* The broker URL must be the Alpaca *paper* host. This is an allowlist, not a
  blocklist: any other host, scheme, port, credentials, or path is refused.
* Secrets are never held here. Settings carry only Secret Manager *names*
  (``SecretRef``); resolving them to values happens later, in-process, and is
  never logged. A secret name must match the paper naming pattern.
* Validation errors never echo the offending input value, so a secret pasted
  into the wrong env var does not end up in logs.

Call ``load_settings()`` at process start; it raises ``ModeAssertionError`` and
the process must exit.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Final, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = [
    "PAPER_BROKER_BASE_URL",
    "PAPER_BROKER_HOST",
    "ModeAssertionError",
    "SecretRef",
    "Settings",
    "TradingMode",
    "assert_mode_consistent",
    "load_settings",
]

PAPER_BROKER_HOST: Final = "paper-api.alpaca.markets"
PAPER_BROKER_BASE_URL: Final = f"https://{PAPER_BROKER_HOST}"

# Secret Manager secret IDs allow [A-Za-z0-9_-]{1,255}. We are stricter
# (lowercase kebab) which also means real Alpaca key material, which is
# upper/mixed case, can never be mistaken for a valid name.
_SECRET_NAME_RE: Final = re.compile(r"^[a-z][a-z0-9-]{2,99}$")
_PAPER_SECRET_NAME_RE: Final = re.compile(r"^[a-z0-9-]*-paper-[a-z0-9-]+$")


class ModeAssertionError(RuntimeError):
    """Configuration does not match the explicit trading mode. Refuse to run."""


class TradingMode(StrEnum):
    """The only selectable mode until Phase 11 is unlocked by the owner."""

    PAPER = "paper"


class SecretRef(BaseModel):
    """A reference to a Secret Manager secret by NAME. Never a value."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    name: str = Field(pattern=_SECRET_NAME_RE.pattern)
    version: str = Field(default="latest", pattern=r"^(latest|[1-9][0-9]{0,9})$")

    def resource_path(self, project_id: str) -> str:
        return f"projects/{project_id}/secrets/{self.name}/versions/{self.version}"


_DB_RE = r"^[a-z][a-z0-9-]{2,61}[a-z0-9]$"
_BUCKET_RE = r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$"


class Settings(BaseSettings):
    """Process settings, loaded from ``KESTREL_*`` environment variables.

    Nested fields use ``__``, e.g. ``KESTREL_ALPACA_KEY_ID_SECRET__NAME``.
    """

    model_config = SettingsConfigDict(
        env_prefix="KESTREL_",
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    # Required, no default: the process must be told its mode explicitly.
    mode: TradingMode
    gcp_project_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
    gcp_region: str = "us-central1"
    broker_base_url: str = PAPER_BROKER_BASE_URL
    alpaca_key_id_secret: SecretRef = SecretRef(name="alpaca-paper-key-id")
    alpaca_secret_key_secret: SecretRef = SecretRef(name="alpaca-paper-secret-key")
    # Phase 3C safety stores (names only; see infra/safety_stores.tf).
    firestore_control_db: str = Field(default="kestrel-control", pattern=_DB_RE)
    firestore_runtime_db: str = Field(default="kestrel-runtime", pattern=_DB_RE)
    audit_log_bucket: str | None = Field(default=None, pattern=_BUCKET_RE)
    audit_head_bucket: str | None = Field(default=None, pattern=_BUCKET_RE)

    @model_validator(mode="after")
    def _mode_must_be_consistent(self) -> Self:
        assert_mode_consistent(self)
        return self


def _check_paper_broker_url(url: str) -> None:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != PAPER_BROKER_HOST
        or parts.port is not None
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        # Do not echo the URL: it could carry credentials.
        raise ModeAssertionError(
            f"mode=paper requires broker_base_url == {PAPER_BROKER_BASE_URL!r}; refusing to run"
        )


def assert_mode_consistent(settings: Settings) -> None:
    """Refuse to run if anything in ``settings`` disagrees with ``settings.mode``.

    Raises ``ModeAssertionError``. Runs automatically when ``Settings`` is built,
    and is exported so services can re-check at the top of ``main``.
    """
    if settings.mode is not TradingMode.PAPER:  # pragma: no cover - unreachable today
        raise ModeAssertionError("only paper mode exists before Phase 11; refusing to run")

    _check_paper_broker_url(settings.broker_base_url)

    for field_name in ("alpaca_key_id_secret", "alpaca_secret_key_secret"):
        ref: SecretRef = getattr(settings, field_name)
        if not _PAPER_SECRET_NAME_RE.match(ref.name):
            raise ModeAssertionError(
                f"mode=paper requires {field_name}.name to contain '-paper-'; refusing to run"
            )


def load_settings() -> Settings:
    """Build settings from the environment, or raise ``ModeAssertionError``.

    All validation failures are surfaced as ``ModeAssertionError`` with input
    values hidden, so callers have one exception type meaning "do not start".
    """
    try:
        return Settings()
    except ValidationError as exc:
        # hide_input_in_errors=True keeps values out of this message.
        raise ModeAssertionError(f"invalid settings; refusing to run:\n{exc}") from None
