#!/usr/bin/env python3
"""Mint an AF Broker Identity Token with a local signing key, for development only.

The broker mints these tokens only for its own calls to backends; no route
hands one to a caller. To test a backend locally against a broker running
with the same key, sign one here and send it as ``Authorization: Bearer``.
Reads the same settings the broker does: ``BROKER_SIGNING_KEY_FILE`` (an RSA
private key in PEM) and ``BROKER_TOKEN_ISSUER`` (the ``iss`` claim). Prints
the token on stdout.

Usage:
    pixi run -e dev python scripts/mint-broker-token.py \\
        --audience <service audience> --subject <keycloak sub> \\
        [--uid N --gid N --unixname NAME] [--ttl-seconds N]
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from af_mcp_broker.credentials.broker_issued import BrokerTokenIssuer


def _required_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        sys.exit(f"{name} is not set; see docs/local-development.md")
    return value


def main() -> None:
    """Parse the arguments, sign the token and print it."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--audience", required=True, help="the backend's audience")
    parser.add_argument("--subject", required=True, help="the user's Keycloak sub")
    parser.add_argument("--uid", type=int, help="POSIX uid claim")
    parser.add_argument("--gid", type=int, help="POSIX gid claim")
    parser.add_argument("--unixname", help="POSIX user name claim")
    parser.add_argument(
        "--ttl-seconds", type=int, default=600, help="token lifetime (default 600)"
    )
    args = parser.parse_args()

    key_file = Path(_required_env("BROKER_SIGNING_KEY_FILE"))
    issuer = BrokerTokenIssuer(
        key_file.read_bytes(),
        _required_env("BROKER_TOKEN_ISSUER"),
        ttl_seconds=args.ttl_seconds,
    )
    token, _expires_at = issuer.mint(
        args.subject,
        args.audience,
        uid=args.uid,
        gid=args.gid,
        unixname=args.unixname,
    )
    print(token)


if __name__ == "__main__":
    main()
