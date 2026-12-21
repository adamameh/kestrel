"""Shared exception types for kestrel_core."""

from __future__ import annotations

__all__ = [
    "ApprovalError",
    "AuditIntegrityError",
    "AuditUnavailable",
    "BudgetExceeded",
    "CalendarDataError",
    "Halted",
    "KestrelError",
    "PermissionDenied",
    "RegistryError",
    "SizingError",
]


class KestrelError(Exception):
    """Base class for all kestrel_core errors."""


class CalendarDataError(KestrelError):
    """Calendar data is missing, inconsistent, or does not cover the query. Fail safe."""


class SizingError(KestrelError):
    """Sizing inputs are invalid (bad stop, non-positive value, float money)."""


class Halted(KestrelError):  # noqa: N818 - names a state
    """A kill switch is set (or its state is unknown) and the action adds risk."""


class PermissionDenied(KestrelError):  # noqa: N818 - names a state
    """An agent tried to use a tool that is not on its allowlist."""


class BudgetExceeded(KestrelError):  # noqa: N818 - names a state
    """A reservation would push an agent past its daily cap."""


class RegistryError(KestrelError):
    """Agent/team configuration is invalid, or an id is unknown."""


class ApprovalError(KestrelError):
    """An approval-queue transition is not allowed."""


class AuditIntegrityError(KestrelError):
    """The audit hash chain does not verify."""


class AuditUnavailable(KestrelError):  # noqa: N818 - names a state
    """The audit sink could not record an entry. The failure was written to the fallback."""
