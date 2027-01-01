"""Tests for the self-contained MCP OAuth bootstrap authorization codes (issues #140, #374).

A code is a Fernet token carrying the whole authorization record, so any
replica holding the same ``BROKER_STATE_KEY`` can redeem it; single use is
enforced by a marker in the shared-state store. "Two replicas" below are two
store instances that share only the key and the store URL.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest
from cryptography.fernet import Fernet
from mcp_auth_codes_support import (  # noqa: F401
    ISSUER,
    _Clock,
    _record,
    _store,
    _tickets,
    key_fixture,
)

from af_mcp_broker.oauth_state import StateTokenError
from af_mcp_broker.shared_state import (
    InMemorySharedState,
    RedisSharedState,
    SharedStateUnavailableError,
)

if TYPE_CHECKING:
    from af_mcp_broker.mcp_auth_codes import ConsentTicketStore

# --- round trip and single use (in-memory, single replica) ---------------


async def test_issue_then_consume_round_trip(key: bytes) -> None:
    store = _store(key, InMemorySharedState())
    record = _record()

    assert await store.consume(store.put(record)) == record


async def test_the_approved_grant_and_expiry_round_trip(key: bytes) -> None:
    store = _store(key, InMemorySharedState())
    record = _record(permissions=frozenset({"read_data"}), expires_in_days=7)

    redeemed = await store.consume(store.put(record))

    assert redeemed is not None
    assert redeemed.permissions == frozenset({"read_data"})
    assert redeemed.expires_in_days == 7


async def test_none_client_name_round_trips(key: bytes) -> None:
    store = _store(key, InMemorySharedState())
    record = _record(client_name=None)

    assert await store.consume(store.put(record)) == record


async def test_the_chosen_token_name_and_note_round_trip(key: bytes) -> None:
    store = _store(key, InMemorySharedState())
    record = _record(token_name="laptop session", token_note="analysis in ~/work")

    redeemed = await store.consume(store.put(record))

    assert redeemed is not None
    assert redeemed.token_name == "laptop session"
    assert redeemed.token_note == "analysis in ~/work"


async def test_an_omitted_token_name_and_note_round_trip_as_none(key: bytes) -> None:
    store = _store(key, InMemorySharedState())
    record = _record(token_name=None, token_note=None)

    assert await store.consume(store.put(record)) == record


async def test_consume_is_single_use(key: bytes) -> None:
    store = _store(key, InMemorySharedState())
    code = store.put(_record())

    assert await store.consume(code) is not None
    assert await store.consume(code) is None


async def test_codes_are_unique(key: bytes) -> None:
    store = _store(key, InMemorySharedState())

    assert len({store.put(_record()) for _ in range(50)}) == 50


# --- expiry ----------------------------------------------------------------


async def test_code_redeems_just_before_expiry(key: bytes) -> None:
    clock = _Clock()
    store = _store(key, InMemorySharedState(), clock)
    code = store.put(_record())

    clock.now += 119
    assert await store.consume(code) == _record()


async def test_code_expires_after_120_seconds(key: bytes) -> None:
    clock = _Clock()
    store = _store(key, InMemorySharedState(), clock)
    code = store.put(_record())

    clock.now += 120
    assert await store.consume(code) is None


async def test_single_use_marker_ttl_is_the_codes_remaining_lifetime(
    key: bytes,
) -> None:
    clock = _Clock()
    state = InMemorySharedState()
    store = _store(key, state, clock)
    code = store.put(_record())
    clock.now += 30

    await store.consume(code)

    windows = state._windows
    (marker_key,) = windows
    assert marker_key.startswith("mcp_auth_code:")
    # incr_window runs on the monotonic clock, so only the width is checkable:
    # 90 s of the code's life were left.
    remaining = windows[marker_key][1] - time.monotonic()
    assert 85 < remaining <= 90


# --- opacity, tamper, wrong key --------------------------------------------


def test_code_does_not_reveal_the_record(key: bytes) -> None:
    code = _store(key, InMemorySharedState()).put(
        _record(principal_id="sub-secret-xyz", code_challenge="pkce-challenge-xyz")
    )

    assert "sub-secret-xyz" not in code
    assert "pkce-challenge-xyz" not in code
    assert "client.example" not in code


@pytest.mark.parametrize("garbage", ["", "never-issued", "gAAAAAB" + "A" * 200, "éè"])
async def test_garbage_code_is_rejected(key: bytes, garbage: str) -> None:
    store = _store(key, InMemorySharedState())

    assert await store.consume(garbage) is None


async def test_tampered_code_is_rejected_without_touching_the_store(
    key: bytes,
) -> None:
    state = InMemorySharedState()
    store = _store(key, state)
    code = store.put(_record())
    middle = len(code) // 2
    flipped = "A" if code[middle] != "A" else "B"
    tampered = code[:middle] + flipped + code[middle + 1 :]

    assert await store.consume(tampered) is None
    assert state._windows == {}
    # The untouched original is still redeemable.
    assert await store.consume(code) is not None


async def test_code_from_another_key_is_rejected(key: bytes) -> None:
    other = _store(Fernet.generate_key(), InMemorySharedState())

    assert (
        await _store(key, InMemorySharedState()).consume(other.put(_record())) is None
    )


async def test_code_minted_for_another_issuer_is_rejected(key: bytes) -> None:
    state = InMemorySharedState()
    foreign = _store(key, state, issuer="https://other.example.test")

    assert await _store(key, state).consume(foreign.put(_record())) is None


async def test_consent_ticket_is_not_redeemable_as_a_code(key: bytes) -> None:
    ticket = _tickets(key, InMemorySharedState()).issue(
        client_id="c",
        client_name=None,
        redirect_uri="http://localhost/cb",
        mcp_state="s",
        code_challenge="ch",
    )

    assert await _store(key, InMemorySharedState()).consume(ticket) is None


# --- store outage: fail closed ---------------------------------------------


async def test_store_outage_refuses_redemption(
    key: bytes, unreachable_shared_state_url: str
) -> None:
    down = RedisSharedState(unreachable_shared_state_url)
    try:
        code = _store(key, down).put(_record())
        with pytest.raises(SharedStateUnavailableError):
            await _store(key, down).consume(code)
    finally:
        await down.close()


# --- consent tickets: single use ------------------------------------------


def _issue(tickets: ConsentTicketStore) -> str:
    return tickets.issue(
        client_id="https://client.example/.well-known/cimd",
        client_name="Test Client",
        redirect_uri="http://localhost:12345/callback",
        mcp_state="s",
        code_challenge="ch",
    )


async def test_ticket_opens_until_it_is_consumed(key: bytes) -> None:
    tickets = _tickets(key, InMemorySharedState())
    ticket = tickets.open(_issue(tickets))

    assert await tickets.is_used(ticket) is False
    assert await tickets.consume(ticket) is True
    assert await tickets.is_used(ticket) is True


async def test_ticket_is_single_use(key: bytes) -> None:
    tickets = _tickets(key, InMemorySharedState())
    ticket = tickets.open(_issue(tickets))

    assert await tickets.consume(ticket) is True
    assert await tickets.consume(ticket) is False


async def test_ticket_expires_after_ten_minutes(key: bytes) -> None:
    clock = _Clock()
    tickets = _tickets(key, InMemorySharedState(), clock)
    token = _issue(tickets)

    clock.now += 599
    assert tickets.open(token).client_name == "Test Client"
    clock.now += 1
    with pytest.raises(StateTokenError):
        tickets.open(token)


async def test_ticket_marker_lives_as_long_as_the_ticket(key: bytes) -> None:
    clock = _Clock()
    state = InMemorySharedState()
    tickets = _tickets(key, state, clock)
    ticket = tickets.open(_issue(tickets))
    clock.now += 100

    await tickets.consume(ticket)

    (marker_key,) = state._windows
    assert marker_key == f"mcp_consent_ticket:{ticket.ticket_id}"
    remaining = state._windows[marker_key][1] - time.monotonic()
    assert 495 < remaining <= 500


async def test_ticket_consumption_fails_closed_when_the_store_is_down(
    key: bytes, unreachable_shared_state_url: str
) -> None:
    down = RedisSharedState(unreachable_shared_state_url)
    try:
        tickets = _tickets(key, down)
        ticket = tickets.open(_issue(tickets))
        with pytest.raises(SharedStateUnavailableError):
            await tickets.consume(ticket)
        with pytest.raises(SharedStateUnavailableError):
            await tickets.is_used(ticket)
    finally:
        await down.close()


# --- consent tickets: per-host authorize limit -----------------------------


async def test_authorize_requests_past_the_per_host_limit_wait(key: bytes) -> None:
    tickets = _tickets(key, InMemorySharedState())

    admitted = [await tickets.admit("client.example") for _ in range(60)]
    refused = await tickets.admit("client.example")

    assert admitted == [None] * 60
    assert refused is not None
    assert 0 < refused <= 60
    assert await tickets.admit("other.example") is None


async def test_the_per_host_limit_counts_per_replica_when_the_store_is_down(
    key: bytes, unreachable_shared_state_url: str
) -> None:
    down = RedisSharedState(unreachable_shared_state_url)
    try:
        assert await _tickets(key, down).admit("client.example") is None
    finally:
        await down.close()
