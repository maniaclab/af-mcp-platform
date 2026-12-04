"""Integration tests for ``scripts/mint-broker-token.py``, the dev-only way to mint an AF Broker Identity Token locally."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from broker_issued_support import ISSUER_URL, verify_against_jwks

from af_mcp_broker.credentials.broker_issued import BrokerTokenIssuer

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "mint-broker-token.py"
_BASE_CLAIMS = {"iss", "sub", "aud", "exp", "iat", "jti"}


def _run(
    *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def _env(**overrides: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"BROKER_SIGNING_KEY_FILE", "BROKER_TOKEN_ISSUER"}
    }
    env.update(overrides)
    return env


def test_minted_token_verifies_against_the_keys_jwks(
    broker_signing_key_file: Path, broker_signing_key_pem: bytes
) -> None:
    result = _run(
        "--audience",
        "shelf",
        "--subject",
        "sub-abc",
        env=_env(
            BROKER_SIGNING_KEY_FILE=str(broker_signing_key_file),
            BROKER_TOKEN_ISSUER=ISSUER_URL,
        ),
    )

    assert result.returncode == 0, result.stderr
    jwks = BrokerTokenIssuer(broker_signing_key_pem, ISSUER_URL).jwks()
    claims = verify_against_jwks(result.stdout.strip(), jwks, audience="shelf")
    assert claims["sub"] == "sub-abc"
    assert set(claims) == _BASE_CLAIMS


def test_posix_claims_are_added_when_given(broker_signing_key_file: Path) -> None:
    result = _run(
        "--audience",
        "fs",
        "--subject",
        "sub-abc",
        "--uid",
        "1000",
        "--gid",
        "1000",
        "--unixname",
        "auser",
        env=_env(
            BROKER_SIGNING_KEY_FILE=str(broker_signing_key_file),
            BROKER_TOKEN_ISSUER=ISSUER_URL,
        ),
    )

    assert result.returncode == 0, result.stderr
    issuer = BrokerTokenIssuer(broker_signing_key_file.read_bytes(), ISSUER_URL)
    claims = verify_against_jwks(result.stdout.strip(), issuer.jwks(), audience="fs")
    assert (claims["uid"], claims["gid"], claims["unixname"]) == (1000, 1000, "auser")


def test_missing_key_file_setting_fails_with_a_message() -> None:
    result = _run(
        "--audience",
        "shelf",
        "--subject",
        "sub-abc",
        env=_env(BROKER_TOKEN_ISSUER=ISSUER_URL),
    )

    assert result.returncode != 0
    assert "BROKER_SIGNING_KEY_FILE" in result.stderr
    assert result.stdout == ""
