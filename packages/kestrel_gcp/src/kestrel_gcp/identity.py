"""GCP clients acting as a named service account (Phase 4E).

Local governance and promotion runs impersonate their service account from the
owner's ADC (the owner holds roles/iam.serviceAccountTokenCreator on exactly
those accounts). In Cloud Run the job already runs as the account: pass
``impersonate=None``. No keys are ever created or read.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Final

import google.auth
from google.auth import impersonated_credentials
from google.auth.transport.requests import Request
from google.cloud import pubsub_v1, storage  # type: ignore[attr-defined]  # no py.typed

__all__ = [
    "IdentityError",
    "active_email",
    "assert_identity",
    "credentials_for",
    "publisher_client",
    "storage_client",
    "subscriber_client",
]

# userinfo.email lets tokeninfo name the identity a token really acts as.
SCOPES: Final = (
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
)
TOKENINFO: Final = "https://oauth2.googleapis.com/tokeninfo"


class IdentityError(RuntimeError):
    """The credentials do not act as the identity the role requires."""


LIFETIME_S: Final = 3600


def credentials_for(impersonate: str | None) -> google.auth.credentials.Credentials:
    source, _ = google.auth.default(scopes=list(SCOPES))
    if impersonate is None:
        return source
    return impersonated_credentials.Credentials(  # type: ignore[no-untyped-call]
        source_credentials=source,
        target_principal=impersonate,
        target_scopes=list(SCOPES),
        lifetime=LIFETIME_S,
    )


def active_email(creds: Any, request: Callable[..., Any] | None = None) -> str:
    """The email the token of ``creds`` acts as, from Google's tokeninfo (the token
    goes in the POST body, never a URL or a log). Raises IdentityError if unknown."""
    req = request or Request()
    if not creds.valid:
        creds.refresh(req)
    resp = req(url=TOKENINFO, method="POST", body=f"access_token={creds.token}".encode(),
               headers={"Content-Type": "application/x-www-form-urlencoded"})  # fmt: skip
    if resp.status != 200:
        raise IdentityError(f"tokeninfo returned HTTP {resp.status}")
    email = json.loads(resp.data).get("email")
    if not isinstance(email, str) or not email:
        raise IdentityError("tokeninfo did not name an identity")
    return email


def assert_identity(creds: Any, expected: str, request: Callable[..., Any] | None = None) -> None:
    got = active_email(creds, request)
    if got != expected:
        raise IdentityError(f"running as {got}, but this role must run as {expected}")


def storage_client(project: str, impersonate: str | None) -> storage.Client:
    return storage.Client(project=project, credentials=credentials_for(impersonate))


def publisher_client(impersonate: str | None) -> pubsub_v1.PublisherClient:
    return pubsub_v1.PublisherClient(credentials=credentials_for(impersonate))


def subscriber_client(impersonate: str | None) -> pubsub_v1.SubscriberClient:
    return pubsub_v1.SubscriberClient(credentials=credentials_for(impersonate))
