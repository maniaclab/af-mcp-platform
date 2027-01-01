"""Who has left the platform, and whose grace window has run out.

A subject has left when the directory reports it deleted or disabled, or when
it is no longer a platform member (``Settings.access_groups``, the predicate
``identity.require_platform_member`` enforces on every request). Its stored
credentials are removed only once it has been gone continuously for the
grace window. The sweep keeps, per subject, the time it was first seen gone;
a subject seen present again loses that record, so a return inside the window
restarts it.

A directory that cannot answer for a subject (unreachable, an error status, a
malformed answer) is never read as a departure: that subject is kept, and its
record is left as it was. A Keycloak outage must not remove anyone.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import structlog
from pydantic import SecretStr

from af_mcp_broker.authorization import is_platform_member
from af_mcp_broker.principal import Principal
from af_mcp_broker.principal_directory import PrincipalNotActiveError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from af_mcp_broker.config import Settings
    from af_mcp_broker.principal_directory import PrincipalDirectory

logger = structlog.get_logger(__name__)

#: What the directory said about a subject: still here, gone, or no answer.
Presence = Literal["present", "gone", "unknown"]


@dataclass(frozen=True)
class Observation:
    """One directory answer about a subject, and the machine-readable reason for it.

    ``reason`` is ``member`` for a present subject; ``not_found``,
    ``disabled`` or ``not_in_access_groups`` for a gone one; and
    ``directory_error`` when the directory gave no usable answer.
    """

    presence: Presence
    reason: str


@dataclass(frozen=True)
class Decision:
    """What one sweep run concludes from its observations.

    ``gone_since`` is the record to keep: each subject still gone (or not
    answered for) with the time it was first seen gone. ``due`` lists the
    subjects gone for at least the grace window, sorted; the caller removes
    their credentials and then drops them from ``gone_since``.
    """

    gone_since: dict[str, float]
    due: list[str]


async def observe(
    directory: PrincipalDirectory, subject: str, settings: Settings
) -> Observation:
    """Ask *directory* about *subject* and classify the answer; any failure other than a definitive refusal is ``unknown``."""
    try:
        attributes = await directory.resolve(subject)
    except PrincipalNotActiveError as exc:
        return Observation("gone", exc.reason)
    except Exception as exc:  # noqa: BLE001 -- any failure but a definitive refusal is "no answer", never a departure
        # Never remove on uncertainty: an outage, an error status or an
        # unparseable answer says nothing about whether the user left.
        logger.warning(
            "offboarding.directory_unavailable",
            subject=subject,
            error=str(exc),
            exc_type=type(exc).__name__,
        )
        return Observation("unknown", "directory_error")
    principal = Principal(
        subject=subject,
        email=attributes.email,
        uid=attributes.uid,
        gid=attributes.gid,
        unixname=attributes.unixname,
        groups=list(attributes.groups),
        # No bearer: this principal exists only for the membership check.
        raw_token=SecretStr(""),
    )
    if is_platform_member(principal, settings):
        return Observation("present", "member")
    return Observation("gone", "not_in_access_groups")


def decide(
    previous: Mapping[str, float],
    observations: Mapping[str, Observation],
    *,
    now: float,
    grace_seconds: float,
) -> Decision:
    """Fold this run's *observations* into the *previous* gone-since record.

    *observations* covers every subject that still has something stored; a
    subject in *previous* but not observed holds nothing any more and drops
    out of the record.
    """
    gone_since: dict[str, float] = {}
    due: list[str] = []
    for subject, observation in observations.items():
        since = previous.get(subject)
        if observation.presence == "present":
            continue
        if observation.presence == "unknown":
            if since is not None:
                gone_since[subject] = since
            continue
        since = now if since is None else since
        gone_since[subject] = since
        if now - since >= grace_seconds:
            due.append(subject)
    return Decision(gone_since=gone_since, due=sorted(due))
