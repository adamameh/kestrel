"""Where governance state lives (Phase 4E; rule 12).

``config/governance/stores.json`` (owner-approved, governance-owned) names the
backend. There is no default: a missing or invalid file refuses every registry
and gate-store build (fail closed).

* ``gcs``: the trial registry and gate ledger are create-only object chains in
  the governance ledger bucket, written AS the governance service account (local
  runs impersonate it; the owner holds TokenCreator on it). Head checkpoints are
  create-only objects under heads/ in the same bucket (F03; ``head_bucket`` holds only
  the older ones), every append is mirrored to the audit
  log, and the holdout is read AS the promotion service account. IAM, not this
  code, keeps research identities out: they hold no grant on these buckets.
* ``local``: the Phase 4B/4D JSONL files under data/. For tests and offline
  development only; nothing a research process writes locally is ever read by the
  gate job, which runs with the ``gcs`` config.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

if TYPE_CHECKING:
    from kestrel_core.audit import AuditLog
    from kestrel_validation.chain_store import Objects

__all__ = [
    "STORES_PATH",
    "GovernanceCloud",
    "StoreConfig",
    "StoreConfigError",
    "cloud",
    "gcs_audit",
    "gcs_objects",
    "install_cloud",
    "load_store_config",
    "memo",
]

_REPO: Final = Path(__file__).resolve().parents[4]
STORES_PATH: Path = _REPO / "config" / "governance" / "stores.json"

_BUCKET = r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$"
_SA = r"^[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z0-9-]+\.iam\.gserviceaccount\.com$"

Role = Literal["governance", "promotion"]


class StoreConfigError(RuntimeError):
    pass


class StoreConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    backend: Literal["local", "gcs"]
    project: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
    ledger_bucket: str | None = Field(default=None, pattern=_BUCKET)
    audit_bucket: str | None = Field(default=None, pattern=_BUCKET)
    head_bucket: str | None = Field(default=None, pattern=_BUCKET)
    holdout_bucket: str | None = Field(default=None, pattern=_BUCKET)
    governance_sa: str | None = Field(default=None, pattern=_SA)
    promotion_sa: str | None = Field(default=None, pattern=_SA)
    submissions_topic: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{2,62}$")
    submissions_subscription: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{2,62}$")
    impersonate: bool = False
    approved_by: str = Field(min_length=1)
    approved_on: date

    @model_validator(mode="after")
    def _complete(self) -> StoreConfig:
        if self.backend == "gcs":
            fields = {"project": self.project, "ledger_bucket": self.ledger_bucket,
                      "audit_bucket": self.audit_bucket, "head_bucket": self.head_bucket,
                      "holdout_bucket": self.holdout_bucket,
                      "governance_sa": self.governance_sa,
                      "promotion_sa": self.promotion_sa,
                      "submissions_topic": self.submissions_topic,
                      "submissions_subscription": self.submissions_subscription}  # fmt: skip
            missing = [k for k, v in fields.items() if v is None]
            if missing:
                raise ValueError(f"gcs backend needs {missing}")
            buckets = [self.ledger_bucket, self.audit_bucket, self.head_bucket,
                       self.holdout_bucket]  # fmt: skip
            if len(set(buckets)) != len(buckets):
                raise ValueError("ledger, audit, head and holdout buckets must all differ")
            if self.governance_sa == self.promotion_sa:
                raise ValueError("governance and promotion identities must differ")
        return self

    def bucket(self, which: Literal["ledger", "audit", "head", "holdout"]) -> str:
        name = {"ledger": self.ledger_bucket, "audit": self.audit_bucket,
                "head": self.head_bucket, "holdout": self.holdout_bucket}[which]  # fmt: skip
        if name is None:
            raise StoreConfigError(f"no {which} bucket configured")
        return name

    def identity(self, role: Role) -> str:
        sa = self.governance_sa if role == "governance" else self.promotion_sa
        if sa is None:
            raise StoreConfigError(f"no {role} identity configured")
        return sa


def load_store_config(path: Path | None = None) -> StoreConfig:
    path = path or STORES_PATH
    try:
        return StoreConfig.model_validate_json(path.read_text())
    except (OSError, ValidationError, ValueError) as exc:
        raise StoreConfigError(f"governance store config unusable at {path}: {exc}") from exc


class GovernanceCloud(Protocol):
    """Cloud access for the governance job. kestrel_validation stays cloud-free
    (guard): the governance job's entry point installs the real one
    (kestrel_gcp.governance.GcpGovernanceCloud); tests install a fake."""

    def objects(self, cfg: StoreConfig, bucket: str, role: Role) -> Objects: ...

    def audit_log(self, cfg: StoreConfig) -> AuditLog: ...

    def download_tree(self, cfg: StoreConfig, bucket: str, role: Role, dest: Path) -> int:
        """Copy every object of ``bucket`` under ``dest`` AS ``role``; returns the
        number of files. Used only for the holdout, as the promotion identity."""
        ...


_CLOUD: GovernanceCloud | None = None


def install_cloud(cloud: GovernanceCloud | None) -> None:
    """Called once by the governance job entry point (or a test). Installing a
    fake in a research process gains nothing: the gate job is a separate process
    and IAM decides who can write the governance bucket."""
    global _CLOUD  # noqa: PLW0603 - process-wide wiring, set once at startup
    _CLOUD = cloud
    _MEMO.clear()


def cloud() -> GovernanceCloud:
    if _CLOUD is None:
        raise StoreConfigError(
            "gcs backend: no governance cloud installed (run through the governance job)"
        )
    return _CLOUD


_MEMO: dict[tuple[object, ...], object] = {}


def memo[T](key: tuple[object, ...], make: Callable[[], T]) -> T:
    """One instance per process, config and installed cloud (so verified ledger
    entries and the audit head stay cached). Cleared by ``install_cloud``."""
    if key not in _MEMO:
        _MEMO[key] = make()
    return _MEMO[key]  # type: ignore[return-value]


def gcs_objects(cfg: StoreConfig, bucket: str, role: Role) -> Objects:
    return memo(("objects", cfg, bucket, role), lambda: cloud().objects(cfg, bucket, role))


def gcs_audit(cfg: StoreConfig) -> AuditLog:
    return memo(("audit", cfg), lambda: cloud().audit_log(cfg))
