"""Unit tests for the startup checks in ``wiring/checks.py`` not covered by a feature's own test module."""

from __future__ import annotations

import pytest

from af_mcp_broker.config import (
    IdentityProviderConfig,
    KeycloakBrokeredProviderConfig,
    OAuth21DirectProviderConfig,
)
from af_mcp_broker.wiring.checks import validate_unique_provider_targets


def _entry(alias: str, targets: list[str]) -> IdentityProviderConfig:
    return KeycloakBrokeredProviderConfig(alias=alias, targets=targets)


class TestValidateUniqueProviderTargets:
    @pytest.mark.parametrize(
        "entries",
        [
            [],
            [_entry("a", ["svc1", "svc2"])],
            [_entry("a", ["svc1"]), _entry("b", ["svc2"]), _entry("c", [])],
        ],
    )
    def test_disjoint_targets_pass(self, entries: list[IdentityProviderConfig]) -> None:
        assert validate_unique_provider_targets(entries) is None

    def test_shared_target_names_target_and_both_aliases(self) -> None:
        entries = [_entry("github", ["git"]), _entry("gitlab", ["git", "other"])]

        with pytest.raises(RuntimeError) as excinfo:
            validate_unique_provider_targets(entries)

        message = str(excinfo.value)
        assert "'git'" in message
        assert "['github', 'gitlab']" in message
        assert "other" not in message

    def test_every_duplicated_target_is_named_in_sorted_order(self) -> None:
        entries = [
            _entry("c", ["zeta", "alpha"]),
            _entry("a", ["zeta"]),
            OAuth21DirectProviderConfig(
                alias="b",
                targets=["alpha", "unique"],
                authorization_endpoint="http://idp.invalid/authorize",
                issuer="http://idp.invalid",
                token_endpoint="http://idp.invalid/token",
            ),
        ]

        with pytest.raises(RuntimeError) as excinfo:
            validate_unique_provider_targets(entries)

        message = str(excinfo.value)
        assert "unique" not in message
        assert message.index("'alpha'") < message.index("'zeta'")
        assert "['b', 'c']" in message
        assert "['a', 'c']" in message

    def test_same_alias_listing_a_target_twice_is_not_a_duplicate(self) -> None:
        assert validate_unique_provider_targets([_entry("a", ["svc", "svc"])]) is None
