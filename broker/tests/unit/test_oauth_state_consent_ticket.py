"""Tests for the MCP OAuth consent ticket (``oauth_state.py``).

The ticket carries a validated MCP authorization request from
``/v1/oauth/authorize`` to the portal's consent page and back to
``POST /v1/oauth/consent``. It is encrypted under the broker's state key,
expires after ten minutes, and names no user: the user is bound only when
they approve, by their own JWT.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from cryptography.fernet import Fernet

from af_mcp_broker.oauth_state import (
    CONSENT_TICKET_TTL_SECONDS,
    ConsentTicket,
    StateTokenError,
    build_consent_ticket,
    decrypt_consent_ticket,
)

EXPECTED_ISS = "https://mcp.example.org"
NOW = 1_800_000_000


def _build(cipher: Fernet, **overrides: Any) -> str:
    kwargs: dict[str, Any] = {
        "iss": EXPECTED_ISS,
        "client_id": "https://client.example/.well-known/cimd",
        "client_name": "Test MCP Client",
        "redirect_uri": "http://localhost:12345/callback",
        "mcp_state": "client-state-xyz",
        "code_challenge": "client-challenge-abc",
        "now": NOW,
    }
    kwargs.update(overrides)
    return build_consent_ticket(cipher, **kwargs)


def test_consent_ticket_round_trip() -> None:
    cipher = Fernet(Fernet.generate_key())

    ticket = decrypt_consent_ticket(
        cipher, _build(cipher), expected_iss=EXPECTED_ISS, now=NOW + 1
    )

    assert isinstance(ticket, ConsentTicket)
    assert ticket.client_id == "https://client.example/.well-known/cimd"
    assert ticket.client_name == "Test MCP Client"
    assert ticket.redirect_uri == "http://localhost:12345/callback"
    assert ticket.mcp_state == "client-state-xyz"
    assert ticket.code_challenge == "client-challenge-abc"
    assert ticket.iat == NOW
    assert ticket.exp == NOW + CONSENT_TICKET_TTL_SECONDS
    assert ticket.ticket_id


def test_consent_ticket_lives_ten_minutes() -> None:
    assert CONSENT_TICKET_TTL_SECONDS == 600


def test_absent_client_name_round_trips_as_none() -> None:
    cipher = Fernet(Fernet.generate_key())

    ticket = decrypt_consent_ticket(
        cipher, _build(cipher, client_name=None), expected_iss=EXPECTED_ISS, now=NOW
    )

    assert ticket.client_name is None


def test_every_ticket_has_its_own_id() -> None:
    cipher = Fernet(Fernet.generate_key())

    ids = {
        decrypt_consent_ticket(
            cipher, _build(cipher), expected_iss=EXPECTED_ISS, now=NOW
        ).ticket_id
        for _ in range(20)
    }

    assert len(ids) == 20


def test_ticket_names_no_user() -> None:
    cipher = Fernet(Fernet.generate_key())
    token = _build(cipher)

    payload = json.loads(cipher.decrypt(token.encode()))

    assert not {"sub", "subject", "principal_id"} & payload.keys()


def test_ticket_is_opaque() -> None:
    cipher = Fernet(Fernet.generate_key())

    token = _build(cipher)

    assert "client.example" not in token
    assert "client-challenge-abc" not in token


def test_expired_ticket_is_rejected() -> None:
    cipher = Fernet(Fernet.generate_key())

    with pytest.raises(StateTokenError):
        decrypt_consent_ticket(
            cipher,
            _build(cipher),
            expected_iss=EXPECTED_ISS,
            now=NOW + CONSENT_TICKET_TTL_SECONDS,
        )


def test_ticket_from_another_key_is_rejected() -> None:
    other = Fernet(Fernet.generate_key())

    with pytest.raises(StateTokenError):
        decrypt_consent_ticket(
            Fernet(Fernet.generate_key()),
            _build(other),
            expected_iss=EXPECTED_ISS,
            now=NOW,
        )


def test_ticket_for_another_deployment_is_rejected() -> None:
    cipher = Fernet(Fernet.generate_key())

    with pytest.raises(StateTokenError, match="iss/aud"):
        decrypt_consent_ticket(
            cipher,
            _build(cipher, iss="https://other.example.org"),
            expected_iss=EXPECTED_ISS,
            now=NOW,
        )


def test_ticket_missing_a_field_is_rejected() -> None:
    cipher = Fernet(Fernet.generate_key())
    payload = {
        "iss": EXPECTED_ISS,
        "aud": EXPECTED_ISS,
        "client_id": "https://client.example/.well-known/cimd",
        "iat": NOW,
        "exp": NOW + 600,
    }
    token = cipher.encrypt_at_time(json.dumps(payload).encode(), NOW).decode()

    with pytest.raises(StateTokenError, match="missing fields"):
        decrypt_consent_ticket(cipher, token, expected_iss=EXPECTED_ISS, now=NOW)
