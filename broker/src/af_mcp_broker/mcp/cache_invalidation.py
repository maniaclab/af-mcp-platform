"""Cross-replica invalidation of the aggregator's per-subject listing caches and of revoked credentials.

Linking or revoking a credential drops the handling replica's cached
tools/list entries for that (subject, service) -- a stale "no tools" entry or
a tool list from the previous credential would otherwise be served until its TTL
ran out. ``ListCacheInvalidator`` carries that drop to every other replica
over ``SharedState`` publish/subscribe. A revoke also drops the revoked
credential from every other replica's in-process ``CredentialCache``, which
would otherwise keep serving it until it expired. Link and revoke share one
channel, told apart by the message's ``kind``, so a revoke is one message.

Why pub/sub rather than a per-subject generation counter that readers compare
before serving a cached entry: the listing caches sit on the request path of
every ``tools/list`` and every ``tools/call`` that carries arguments, so a
counter read would put a store round trip (up to the 2 s socket timeout while
the store is down) in front of each of them. With pub/sub the hot path stays
local; the store is touched only by a background subscriber and by the rare
link and revoke events.

Delivery is at-most-once, so a replica that was disconnected misses messages.
It therefore drops *every* cached listing and every cached credential when its
subscription is re-established after an outage, which bounds the staleness an
outage can cause to the outage itself. While the store is down the caches fall back to
TTL-only staleness (30 s for a cached failure, ``tools_cache_ttl`` for a
cached success), the same as running without a store.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import TYPE_CHECKING

import structlog

from af_mcp_broker.shared_state import SharedStateUnavailableError

if TYPE_CHECKING:
    import concurrent.futures
    from collections.abc import Callable

    from af_mcp_broker.shared_state import SharedState

LIST_CACHE_INVALIDATION_CHANNEL = "list-cache-invalidation"

# A message's ``kind``: a link drops listings only; a revoke also drops the
# revoked credential, or with no target every credential of the subject.
_LINK = "link"
_REVOKE = "revoke"

# Seconds to wait before resubscribing after the store fails: first retry,
# then doubling up to the cap.
_DEFAULT_RETRY_DELAYS = (1.0, 30.0)

logger = structlog.get_logger(__name__)


def _parse_message(raw: str) -> tuple[str, str, str, str | None]:
    """Return (origin, kind, subject, target) from a published message, or raise ValueError, KeyError or TypeError."""
    message = json.loads(raw)
    origin = message["origin"]
    kind = message["kind"]
    subject = message["subject"]
    target = message["target"]
    if not (
        isinstance(origin, str)
        and isinstance(subject, str)
        and (target is None or isinstance(target, str))
    ):
        raise TypeError("origin, subject and target must be strings")
    if kind not in (_LINK, _REVOKE):
        raise ValueError(f"unknown kind {kind!r}")
    if kind == _LINK and target is None:
        raise TypeError("a link names its target")
    return origin, kind, subject, target


class ListCacheInvalidator:
    """Drops a subject's cached listings, and revoked credentials, locally and on every other replica.

    *invalidate* drops *subject*'s entries for one service (*target*) or, with
    ``target=None``, every service; *invalidate_all* drops every subject's
    entries. *forget_credential* drops one cached credential,
    *forget_subject_credentials* every one of a subject and
    *forget_all_credentials* every one, without broadcasting again. All five
    are applied to this replica's caches only.
    """

    def __init__(
        self,
        shared_state: SharedState,
        *,
        invalidate: Callable[[str, str | None], None],
        invalidate_all: Callable[[], None],
        forget_credential: Callable[[str, str], None],
        forget_subject_credentials: Callable[[str], None],
        forget_all_credentials: Callable[[], None],
        retry_delays: tuple[float, float] = _DEFAULT_RETRY_DELAYS,
    ) -> None:
        self._shared_state = shared_state
        self._invalidate = invalidate
        self._invalidate_all = invalidate_all
        self._forget_credential = forget_credential
        self._forget_subject_credentials = forget_subject_credentials
        self._forget_all_credentials = forget_all_credentials
        self._retry_delays = retry_delays
        # Tells this replica's own messages apart when they come back from the
        # store: it already dropped those entries before publishing.
        self._origin = uuid.uuid4().hex
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscriber: asyncio.Task[None] | None = None
        self._publishes: set[concurrent.futures.Future[None]] = set()

    def start(self) -> None:
        """Begin listening for other replicas' invalidations. Call once, on the running loop."""
        if self._subscriber is None:
            self._loop = asyncio.get_running_loop()
            self._subscriber = asyncio.create_task(
                self._subscribe_forever(), name="list-cache-invalidation-subscriber"
            )

    async def stop(self) -> None:
        """Stop listening and abandon any publish still in flight."""
        for publish in [*self._publishes]:
            publish.cancel()
        if self._subscriber is not None:
            subscriber, self._subscriber = self._subscriber, None
            subscriber.cancel()
            await asyncio.gather(subscriber, return_exceptions=True)

    def invalidate(self, subject: str, target: str) -> None:
        """Drop the entries here now, and tell the other replicas to drop theirs.

        Synchronous so it can serve as the credential cache's link hook. The
        local drop completes before this returns; the broadcast is scheduled
        on the loop ``start`` ran on (the store client belongs to it,
        whichever thread calls this) and its failure is logged, never raised.
        """
        self._invalidate(subject, target)
        self._broadcast(_LINK, subject, target)

    def revoke(self, subject: str, target: str | None) -> None:
        """Drop the listings here now, and tell the other replicas to drop their listings and their cached credential.

        The credential cache's revoke hook: that cache has already dropped
        its own entry when it calls this. ``target=None`` is ``revoke_all``:
        every replica drops all of *subject*'s listings and cached
        credentials, including targets only it has cached. Broadcast as
        ``invalidate`` is.
        """
        self._invalidate(subject, target)
        self._broadcast(_REVOKE, subject, target)

    def _broadcast(self, kind: str, subject: str, target: str | None) -> None:
        if self._loop is None:
            logger.warning(
                "list_cache_invalidation.not_broadcast",
                reason="not started",
                subject=subject,
                target=target,
            )
            return
        publish = asyncio.run_coroutine_threadsafe(
            self._publish(kind, subject, target), self._loop
        )
        self._publishes.add(publish)
        publish.add_done_callback(self._publishes.discard)

    async def _publish(self, kind: str, subject: str, target: str | None) -> None:
        # subject and target only: never a credential.
        message = json.dumps(
            {"origin": self._origin, "kind": kind, "subject": subject, "target": target}
        )
        try:
            await self._shared_state.publish(LIST_CACHE_INVALIDATION_CHANNEL, message)
        except SharedStateUnavailableError as exc:
            logger.warning(
                "list_cache_invalidation.shared_state_unavailable",
                error=str(exc),
                effect=(
                    "other replicas keep serving cached listings for this "
                    "subject until their TTL expires, and a revoked "
                    "credential until it expires"
                ),
                subject=subject,
                target=target,
            )

    async def _subscribe_forever(self) -> None:
        min_delay, max_delay = self._retry_delays
        delay = min_delay
        # True once a subscription has failed: messages published while this
        # replica was not subscribed are lost, so the first subscription after
        # a failure must drop every cached listing.
        missed_messages = False
        while True:
            try:
                async with self._shared_state.subscribe(
                    LIST_CACHE_INVALIDATION_CHANNEL
                ) as messages:
                    delay = min_delay
                    if missed_messages:
                        logger.info("list_cache_invalidation.resubscribed")
                        self._invalidate_all()
                        self._forget_all_credentials()
                        missed_messages = False
                    async for raw in messages:
                        self._apply(raw)
            except SharedStateUnavailableError as exc:
                missed_messages = True
                logger.warning(
                    "list_cache_invalidation.shared_state_unavailable",
                    error=str(exc),
                    effect=(
                        "cached listings on this replica go stale until their "
                        "TTL expires, and a credential revoked elsewhere is "
                        "served until it expires; resubscribing"
                    ),
                    retry_in_seconds=delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, max_delay)

    def _apply(self, raw: str) -> None:
        try:
            origin, kind, subject, target = _parse_message(raw)
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("list_cache_invalidation.bad_message", error=str(exc))
            return
        if origin == self._origin:
            return
        if kind == _REVOKE:
            if target is None:
                self._forget_subject_credentials(subject)
            else:
                self._forget_credential(subject, target)
        self._invalidate(subject, target)
