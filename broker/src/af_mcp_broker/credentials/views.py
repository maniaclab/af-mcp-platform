"""The response models the redeem flows (``credentials/redeem.py``) build and the ``/v1`` credential routes serve, and the helpers both use to fill them."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from af_mcp_broker.errors import require

if TYPE_CHECKING:
    from af_mcp_broker.credentials.base import IssuedCredential


def krb5_expires_at(cred: IssuedCredential) -> float:
    """Return the end time of a krb5 *cred*, which always has one."""
    return require(cred.expires_at, "a krb5 ticket always has an end time")


def iso(epoch: float) -> str:
    """Return *epoch* (seconds) as an ISO-8601 UTC timestamp."""
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


class KrbTicketRedeemResponse(BaseModel):
    """The one response that carries ccache material out of the broker.

    Served only by ``POST /credentials/krb5/redeem`` to callers presenting a
    valid AF Broker Identity Token whose ``aud`` is a configured krb5
    target -- the krb5 analogue of ``ProxyRedeemResponse`` (issue #112's
    "backend calls back" wire format, mirrored here for
    ``af_credentials.krb5``). It carries whatever
    ``KrbTokenProvider.peek_ticket`` finds already cached or Vault-stored, or,
    when that finds nothing, what the route's credential-free
    ``renew_or_remint()`` fallback produces; the route never prompts for a
    password.
    """

    model_config = ConfigDict(frozen=True)

    ccache_b64: str
    principal: str
    realm: str
    expires_at: str  # ISO-8601
    remaining_seconds: int
    renew_until: str | None = None  # ISO-8601, null if not renewable


class ProxyRedeemResponse(BaseModel):
    """The one response that carries proxy PEM material out of the broker.

    Served only by ``POST /credentials/x509/redeem`` to callers presenting a
    valid AF Broker Identity Token whose ``aud`` is a configured x509 target
    — the deliberate, audited exception to the portal-facing rule that the
    PEM never leaves the broker (issue #112's "backend calls back" wire
    format; consumed by ``af_credentials.proxy.ProxyClient``).
    """

    model_config = ConfigDict(frozen=True)

    pem: str
    dn: str
    voms_attributes: list[str]
    expires_at: str  # ISO-8601
    remaining_seconds: int
    # VOMS nickname attribute (issue #191) — the subject's CERN/Rucio
    # account, which AF unixnames do not match; consumed by
    # af_credentials.proxy.ProxyClient so backends (e.g. rucio-mcp) have a
    # source of truth other than account=None. None when the VOMS attribute
    # extraction found no nickname.
    nickname: str | None = None


class ServiceXRedeemResponse(BaseModel):
    """The one response that carries a ServiceX access token out of the broker.

    Served only by ``POST /credentials/servicex/redeem`` to callers
    presenting a valid AF Broker Identity Token whose ``aud`` is a
    configured servicex target — the ServiceX analogue of
    ``ProxyRedeemResponse``/``KrbTicketRedeemResponse`` (issue #112's
    "backend calls back" wire format, mirrored here for a future
    ``af_credentials`` ServiceX client — see af-mcp-platform#295).
    """

    model_config = ConfigDict(frozen=True)

    access_token: str
    expires_at: str  # ISO-8601
    remaining_seconds: int
