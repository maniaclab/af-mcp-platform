"""Tests for ``CredentialCache``'s ``on_link`` hook (issue #355).

Symmetric to ``on_revoke`` (see test_credential_cache_revoke_hook.py): when a
subject's credential for a service becomes usable through an explicit link
event, the aggregator's cached listing for that (subject, service) must not
outlive it. ``put()`` is deliberately NOT a link event -- every routine
token refresh goes through it, and firing the hook there would defeat the
per-(subject, service) listing cache (issue #320).
"""

from __future__ import annotations

import time

import pytest

from af_mcp_broker.config import KeycloakBrokeredProviderConfig
from af_mcp_broker.credentials.base import (
    CredentialKind,
    ExecutionModel,
    IssuedCredential,
)
from af_mcp_broker.credentials.cache import CredentialCache

TARGET = "rucio"


def _cred(target: str) -> IssuedCredential:
    return IssuedCredential(
        cred_class="test",
        target=target,
        kind=CredentialKind.BEARER,
        expires_at=time.time() + 3600,
        payload={"access_token": "tok"},
        audit_id="test-audit",
        source="test",
        execution_model=ExecutionModel.DELEGATED,
    )


def test_notify_linked_calls_on_link_hook():
    calls: list[tuple[str, str]] = []
    cache = CredentialCache(
        on_link=lambda subject, target: calls.append((subject, target))
    )

    cache.notify_linked("sub-1", TARGET)

    assert calls == [("sub-1", TARGET)]


async def test_notify_linked_without_hook_leaves_the_cache_untouched():
    cache = CredentialCache()
    cred = _cred(TARGET)
    await cache.put("sub-1", TARGET, cred)

    cache.notify_linked("sub-1", TARGET)

    assert await cache.peek("sub-1", TARGET) is cred


async def test_put_does_not_call_on_link_hook():
    calls: list[tuple[str, str]] = []
    cache = CredentialCache(
        on_link=lambda subject, target: calls.append((subject, target))
    )

    await cache.put("sub-1", TARGET, _cred(TARGET))

    assert calls == []


async def test_revoke_does_not_call_on_link_hook():
    calls: list[tuple[str, str]] = []
    cache = CredentialCache(
        on_link=lambda subject, target: calls.append((subject, target))
    )

    await cache.revoke("sub-1", TARGET)

    assert calls == []


def test_notify_identity_linked_notifies_every_target_of_the_entry():
    calls: list[tuple[str, str]] = []
    cache = CredentialCache(
        on_link=lambda subject, target: calls.append((subject, target))
    )
    configs = {
        "oidc": KeycloakBrokeredProviderConfig(alias="oidc", targets=["rucio", "ami"])
    }

    cache.notify_identity_linked("sub-1", "oidc", configs)

    assert calls == [("sub-1", "rucio"), ("sub-1", "ami")]


@pytest.mark.parametrize("alias", [None, "unknown"])
def test_notify_identity_linked_ignores_a_missing_or_unknown_alias(alias):
    calls: list[tuple[str, str]] = []
    cache = CredentialCache(
        on_link=lambda subject, target: calls.append((subject, target))
    )
    configs = {"oidc": KeycloakBrokeredProviderConfig(alias="oidc", targets=["rucio"])}

    cache.notify_identity_linked("sub-1", alias, configs)

    assert calls == []
