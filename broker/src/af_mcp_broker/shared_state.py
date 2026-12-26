"""Cross-replica shared state behind an operator-supplied store URL.

Some broker state is only correct when every replica sees the same value --
a brute-force limiter whose budget is multiplied by the replica count is not
a limiter. ``SharedState`` is the narrow primitive set that state needs, with
two backends:

* ``InMemorySharedState`` -- process-local, the default. Correct for exactly
  one replica; chart and startup guards (see ``Settings``) refuse more than
  one replica on it unless the operator opts in explicitly.
* ``RedisSharedState`` -- any server speaking the redis protocol (Redis is
  the recommended store; Valkey, Dragonfly and KeyDB also work),
  reached through a ``redis://`` or ``rediss://`` URL the operator supplies.

Besides counters it offers publish/subscribe, for state that must reach every
replica at once rather than be polled (see ``mcp/cache_invalidation.py``).

See docs/architecture.md ("Replica consistency") for which broker state lives
here and how each item behaves when the store is down.
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

import redis.asyncio as aioredis
import structlog
from redis.exceptions import RedisError

from af_mcp_broker.errors import BrokerError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# Seconds a store call may block before it counts as the store being down.
# Short on purpose: every caller sits on a request path.
_SOCKET_TIMEOUT_SECONDS = 2.0

# Seconds a subscription may stay silent before the subscriber asks the store
# whether it is still there. A store host that dies drops packets without
# closing the connection, so a read that waits forever would never notice.
# After this long with nothing received the subscriber sends a PING; if nothing
# arrives within this long again the connection is declared dead, so a dead
# store is noticed at most twice this long after the last thing it sent.
_SUBSCRIBER_LIVENESS_SECONDS = 30.0

# Namespaces this broker's keys on a store an operator may share with others.
# Settings.shared_state_key_prefix overrides it per release.
_DEFAULT_KEY_PREFIX = "af-mcp:"

# Atomic fixed-window increment. The window starts at the first increment (the
# key's TTL *is* the window), matching the in-memory backend. KEYS[1] = counter
# key, ARGV[1] = window in milliseconds. Returns {count, ttl_ms}. The
# ``ttl < 0`` branch repairs a counter that somehow lost its expiry, which
# would otherwise be a permanent lockout.
_INCR_WINDOW_LUA = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end
return {count, ttl}
"""


class SharedStateUnavailableError(BrokerError):
    """The shared store could not be reached or did not answer in time.

    Each caller decides its own failure policy (fail open, or fall back to
    per-replica behaviour) -- the store does not.
    """


@dataclass(frozen=True)
class WindowCount:
    """A fixed-window counter's value and the time left in its window."""

    count: int
    ttl_seconds: float


async def _drain(queue: asyncio.Queue[str]) -> AsyncIterator[str]:
    while True:
        yield await queue.get()


class SharedState(ABC):
    """Primitives for state that must agree across broker replicas."""

    @abstractmethod
    async def incr_window(self, key: str, window_seconds: int) -> WindowCount:
        """Atomically add one to *key*'s counter and return its new value.

        The window opens at the first increment and lasts *window_seconds*;
        once it closes the counter is gone and the next increment starts a
        new window at 1. Later increments do not extend the window.
        """

    @abstractmethod
    async def get_window(self, key: str) -> WindowCount | None:
        """Return *key*'s counter without changing it, or None if no window is open."""

    @abstractmethod
    async def get(self, key: str) -> str | None:
        """Return the value last ``set`` under *key*, or None if absent or expired."""

    @abstractmethod
    async def set(self, key: str, value: str, ttl_seconds: float) -> None:
        """Store *value* under *key* for *ttl_seconds*, replacing any earlier value and restarting its TTL.

        A key holds either a value or a counter, never both: callers use
        distinct key prefixes for the two.
        """

    @abstractmethod
    async def delete(self, key: str) -> None:
        """Drop *key*'s counter or value. Deleting an absent key is not an error."""

    @abstractmethod
    async def publish(self, channel: str, message: str) -> None:
        """Send *message* to every current subscriber of *channel*, on every replica.

        Delivery is at-most-once and reaches only subscribers connected at
        the moment of the call: there is no history and no replay, so a
        subscriber that was disconnected misses the message.
        """

    @abstractmethod
    def subscribe(
        self, channel: str
    ) -> AbstractAsyncContextManager[AsyncIterator[str]]:
        """Subscribe to *channel* for the duration of an ``async with`` block.

        Entering the block returns once the subscription is active, so a
        message published afterwards is not missed. The yielded iterator
        produces each message's text. If the store goes away the iterator
        raises ``SharedStateUnavailableError``; the subscriber decides whether
        and when to resubscribe, and must assume it missed messages meanwhile.
        """

    async def close(self) -> None:  # noqa: B027 -- optional hook, not abstract
        """Release any connection held by the backend."""


class InMemorySharedState(SharedState):
    """Process-local backend: one replica's view, lost on restart."""

    def __init__(self) -> None:
        # key -> (count, window end on the monotonic clock)
        self._windows: dict[str, tuple[int, float]] = {}
        # key -> (value, expiry on the monotonic clock)
        self._values: dict[str, tuple[str, float]] = {}
        # channel -> one queue per active subscriber
        self._subscribers: dict[str, set[asyncio.Queue[str]]] = {}

    async def incr_window(self, key: str, window_seconds: int) -> WindowCount:
        now = time.monotonic()
        current = self._windows.get(key)
        if current is None or current[1] <= now:
            current = (0, now + window_seconds)
        count = current[0] + 1
        self._windows[key] = (count, current[1])
        return WindowCount(count=count, ttl_seconds=current[1] - now)

    async def get_window(self, key: str) -> WindowCount | None:
        now = time.monotonic()
        current = self._windows.get(key)
        if current is None:
            return None
        if current[1] <= now:
            del self._windows[key]
            return None
        return WindowCount(count=current[0], ttl_seconds=current[1] - now)

    async def get(self, key: str) -> str | None:
        current = self._values.get(key)
        if current is None:
            return None
        if current[1] <= time.monotonic():
            del self._values[key]
            return None
        return current[0]

    async def set(self, key: str, value: str, ttl_seconds: float) -> None:
        self._values[key] = (value, time.monotonic() + ttl_seconds)

    async def delete(self, key: str) -> None:
        self._windows.pop(key, None)
        self._values.pop(key, None)

    async def publish(self, channel: str, message: str) -> None:
        for queue in self._subscribers.get(channel, ()):
            queue.put_nowait(message)

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncIterator[AsyncIterator[str]]:
        queue: asyncio.Queue[str] = asyncio.Queue()
        self._subscribers.setdefault(channel, set()).add(queue)
        try:
            yield _drain(queue)
        finally:
            self._subscribers[channel].discard(queue)


async def _redis_messages(
    pubsub: aioredis.client.PubSub, liveness_seconds: float
) -> AsyncIterator[str]:
    # Every read is bounded and a silent interval is answered with a PING,
    # because neither redis-py nor the kernel notices a peer that stopped
    # answering: an unbounded read never runs redis-py's health check, and a
    # PING written to a dead host is accepted by the local socket. Anything
    # the server sends (a message, a subscribe confirmation, the PING's reply)
    # proves the connection is alive.
    awaiting_reply = False
    while True:
        try:
            raw = await pubsub.get_message(timeout=liveness_seconds)
            if raw is None and not awaiting_reply:
                await pubsub.ping()
        except (RedisError, OSError) as exc:
            raise SharedStateUnavailableError(str(exc)) from exc
        if raw is None:
            if awaiting_reply:
                raise SharedStateUnavailableError(
                    f"no reply from the store within {liveness_seconds} s"
                )
            awaiting_reply = True
            continue
        awaiting_reply = False
        if raw["type"] == "message":
            yield raw["data"].decode()


class RedisSharedState(SharedState):
    """Backend for any server speaking the redis protocol (``redis://``, ``rediss://``)."""

    def __init__(
        self,
        url: str,
        *,
        key_prefix: str = _DEFAULT_KEY_PREFIX,
        subscriber_liveness_seconds: float = _SUBSCRIBER_LIVENESS_SECONDS,
    ) -> None:
        self._subscriber_liveness_seconds = subscriber_liveness_seconds
        self._client: aioredis.Redis = aioredis.from_url(
            url,
            socket_timeout=_SOCKET_TIMEOUT_SECONDS,
            socket_connect_timeout=_SOCKET_TIMEOUT_SECONDS,
        )
        self._prefix = key_prefix
        self._incr_window = self._client.register_script(_INCR_WINDOW_LUA)

    async def incr_window(self, key: str, window_seconds: int) -> WindowCount:
        try:
            count, ttl_ms = await self._incr_window(
                keys=[self._prefix + key], args=[window_seconds * 1000]
            )
        except (RedisError, OSError) as exc:
            raise SharedStateUnavailableError(str(exc)) from exc
        return WindowCount(count=int(count), ttl_seconds=int(ttl_ms) / 1000)

    async def get_window(self, key: str) -> WindowCount | None:
        try:
            raw = await self._client.get(self._prefix + key)
            if raw is None:
                return None
            ttl_ms = await self._client.pttl(self._prefix + key)
        except (RedisError, OSError) as exc:
            raise SharedStateUnavailableError(str(exc)) from exc
        if ttl_ms < 0:
            # The window closed between the two reads.
            return None
        return WindowCount(count=int(raw), ttl_seconds=ttl_ms / 1000)

    async def get(self, key: str) -> str | None:
        try:
            raw = await self._client.get(self._prefix + key)
        except (RedisError, OSError) as exc:
            raise SharedStateUnavailableError(str(exc)) from exc
        if raw is None:
            return None
        return raw.decode() if isinstance(raw, bytes) else raw

    async def set(self, key: str, value: str, ttl_seconds: float) -> None:
        try:
            await self._client.set(
                self._prefix + key, value, px=max(1, round(ttl_seconds * 1000))
            )
        except (RedisError, OSError) as exc:
            raise SharedStateUnavailableError(str(exc)) from exc

    async def delete(self, key: str) -> None:
        try:
            await self._client.delete(self._prefix + key)
        except (RedisError, OSError) as exc:
            raise SharedStateUnavailableError(str(exc)) from exc

    async def publish(self, channel: str, message: str) -> None:
        try:
            await self._client.publish(self._prefix + channel, message)
        except (RedisError, OSError) as exc:
            raise SharedStateUnavailableError(str(exc)) from exc

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncIterator[AsyncIterator[str]]:
        pubsub = self._client.pubsub()
        try:
            await pubsub.subscribe(self._prefix + channel)
        except (RedisError, OSError) as exc:
            await pubsub.aclose()
            raise SharedStateUnavailableError(str(exc)) from exc
        try:
            yield _redis_messages(pubsub, self._subscriber_liveness_seconds)
        finally:
            await pubsub.aclose()

    async def close(self) -> None:
        await self._client.aclose()


class FallbackSharedState(SharedState):
    """Wraps a store so an outage degrades to a per-replica count instead of an error.

    Every call tries *primary* first; on ``SharedStateUnavailableError`` it
    logs ``<component>.shared_state_unavailable`` and answers from a
    process-local ``InMemorySharedState``. That is the same behaviour as
    running without a store, so an outage never makes a limiter weaker than
    the operator already accepted by being unable to reach the store, and
    never turns an outage into a refusal of every caller. *effect* is the
    log text saying what degrades.
    """

    def __init__(self, primary: SharedState, *, component: str, effect: str) -> None:
        self.primary = primary
        self._fallback = InMemorySharedState()
        self._event = f"{component}.shared_state_unavailable"
        self._effect = effect
        self._log = structlog.get_logger(__name__)

    async def incr_window(self, key: str, window_seconds: int) -> WindowCount:
        try:
            return await self.primary.incr_window(key, window_seconds)
        except SharedStateUnavailableError as exc:
            self._log_unavailable(exc)
            return await self._fallback.incr_window(key, window_seconds)

    async def get_window(self, key: str) -> WindowCount | None:
        try:
            return await self.primary.get_window(key)
        except SharedStateUnavailableError as exc:
            self._log_unavailable(exc)
            return await self._fallback.get_window(key)

    async def get(self, key: str) -> str | None:
        try:
            return await self.primary.get(key)
        except SharedStateUnavailableError as exc:
            self._log_unavailable(exc)
            return await self._fallback.get(key)

    async def set(self, key: str, value: str, ttl_seconds: float) -> None:
        try:
            await self.primary.set(key, value, ttl_seconds)
        except SharedStateUnavailableError as exc:
            self._log_unavailable(exc)
            await self._fallback.set(key, value, ttl_seconds)

    async def delete(self, key: str) -> None:
        # The fallback copy goes first so it is cleared even if the store is down.
        await self._fallback.delete(key)
        try:
            await self.primary.delete(key)
        except SharedStateUnavailableError as exc:
            self._log_unavailable(exc)

    async def publish(self, channel: str, message: str) -> None:
        # No per-replica fallback: a message only one replica could hear is
        # not a degraded broadcast. The subscriber and publisher own their
        # outage handling (see ``ListCacheInvalidator``).
        await self.primary.publish(channel, message)

    def subscribe(
        self, channel: str
    ) -> AbstractAsyncContextManager[AsyncIterator[str]]:
        return self.primary.subscribe(channel)

    async def close(self) -> None:
        await self.primary.close()

    def _log_unavailable(self, exc: SharedStateUnavailableError) -> None:
        self._log.warning(self._event, error=str(exc), effect=self._effect)


def build_shared_state(url: str | None, *, key_prefix: str) -> SharedState:
    """Return the backend for *url*: in-memory when empty, redis for ``redis(s)://``.

    *key_prefix* namespaces the redis keys and pub/sub channels; the in-memory
    backend has no shared namespace and ignores it.
    """
    if not url:
        return InMemorySharedState()
    if url.startswith(("redis://", "rediss://")):
        return RedisSharedState(url, key_prefix=key_prefix)
    raise ValueError(
        "SHARED_STATE_URL must start with redis:// or rediss:// "
        "(any redis-protocol server, e.g. Redis or Valkey, works)"
    )
