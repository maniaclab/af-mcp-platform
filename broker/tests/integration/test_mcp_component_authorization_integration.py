"""``resources/read`` and ``prompts/get`` through a served aggregator (issue #600).

A real toy backend serving one resource, one resource template and one prompt
sits behind ``build_aggregator`` in three registrations: gated on a scalar
permission, on a dict form without ``__default__``, and open. Real signed
JWTs, a real fastmcp client; only the principal directory is a test double.
What a caller is listed is what they can read, and every read writes one audit
record.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

import pytest
from broker_state_helpers import aggregator_inputs
from conftest import (
    AUDIENCE,
    ISSUER,
    make_claims,
    run_aggregator_async,
    run_inprocess_server,
)
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from mcp_aggregator_support import _FakeProvider

from af_mcp_broker import metering as pipeline
from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.config import Settings
from af_mcp_broker.credentials import CredentialRegistry
from af_mcp_broker.lint_observations import LintObservationStore
from af_mcp_broker.mcp.aggregator import build_aggregator
from af_mcp_broker.mcp.middleware import authorization_mw
from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec
from af_mcp_broker.shared_state import InMemorySharedState

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastmcp.utilities.tests import ASGIServer

    from af_mcp_broker.audit import AuditRecord

_ENTITLED = "user-123"
_UNENTITLED = "user-456"


def _docs_backend() -> FastMCP:
    mcp = FastMCP(name="docs-backend")

    @mcp.resource("docs://guide")
    def guide() -> str:
        return "the guide"

    @mcp.resource("docs://page/{slug}")
    def page(slug: str) -> str:
        return f"page {slug}"

    @mcp.prompt
    def summarize(topic: str) -> str:
        return f"Summarize {topic}."

    @mcp.resource("docs://seen-authorization")
    def seen_authorization() -> str:
        """Return the Authorization header this backend received."""
        return get_http_headers(include={"authorization"}).get("authorization", "")

    return mcp


@pytest.fixture
async def docs_backend_url() -> AsyncIterator[str]:
    async with run_inprocess_server(_docs_backend(), path="/mcp") as url:
        yield url


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> list[AuditRecord]:
    """Capture every audit record the authorization middleware writes."""
    captured: list[AuditRecord] = []

    async def _capture(record: AuditRecord) -> None:
        captured.append(record)

    monkeypatch.setattr(authorization_mw, "write_audit", _capture)
    # Success and error records reach the log through the metering backend
    # (aggregator_inputs' inline one), which writes via pipeline.write_audit.
    monkeypatch.setattr(pipeline, "write_audit", _capture)
    return captured


@pytest.fixture
def cred_provider() -> _FakeProvider:
    """The credential provider of the bearer-authenticated ``cred`` registration; linked unless a test says otherwise."""
    return _FakeProvider()


@pytest.fixture
async def server(
    docs_backend_url: str, static_principal_cache, cred_provider: _FakeProvider
) -> AsyncIterator[ASGIServer]:
    principal_cache, directory = static_principal_cache
    directory.groups_by_subject[_ENTITLED] = ["atlas"]
    directory.groups_by_subject[_UNENTITLED] = []
    settings = Settings(oidc_issuer=ISSUER, oidc_audience=AUDIENCE)
    policy = EntitlementPolicy(
        group_permissions={"atlas": ["read_data"], "__authenticated__": []}
    )
    registry = ServiceRegistry()
    for name, required_permission, auth_type in (
        ("toy", "read_data", "none"),
        # Maps one tool; its resources and prompt fall under no key and
        # there is no __default__, so nobody reads them.
        ("mixed", {"echo": "read_data"}, "none"),
        ("open", "__none__", "none"),
        # The caller's own credential is minted for each read.
        ("cred", "read_data", "bearer"),
    ):
        registry.register(
            ServiceSpec(
                name=name,
                prefix=name,
                url=docs_backend_url,
                transport="http",
                required_permission=required_permission,
                auth_type=auth_type,
            )
        )
    credential_registry = CredentialRegistry()
    credential_registry.register("cred", cred_provider)
    mcp = build_aggregator(
        registry, settings, policy, credential_registry, **aggregator_inputs()
    )
    async with run_aggregator_async(
        mcp, settings=settings, principal_cache=principal_cache
    ) as served:
        yield served


def _client(server: ASGIServer, sig_key, subject: str):
    token = sig_key.sign(make_claims(sub=subject))
    return server.client(headers={"Authorization": f"Bearer {token}"})


async def _listing(server: ASGIServer, sig_key, subject: str) -> dict[str, set[str]]:
    async with _client(server, sig_key, subject) as client:
        return {
            "resources": {str(r.uri) for r in await client.list_resources()},
            "templates": {
                t.uri_template for t in await client.list_resource_templates()
            },
            "prompts": {p.name for p in await client.list_prompts()},
        }


async def test_listing_shows_only_services_whose_default_permission_is_held(
    server, sig_key, prime_jwks, audits
) -> None:
    prime_jwks([sig_key.jwk])

    entitled = await _listing(server, sig_key, _ENTITLED)
    unentitled = await _listing(server, sig_key, _UNENTITLED)

    assert entitled == {
        "resources": {
            f"docs://{service}/{name}"
            for service in ("toy", "open", "cred")
            for name in ("guide", "seen-authorization")
        },
        "templates": {
            f"docs://{service}/page/{{slug}}" for service in ("toy", "open", "cred")
        },
        "prompts": {"toy_summarize", "open_summarize", "cred_summarize"},
    }
    assert unentitled == {
        "resources": {"docs://open/guide", "docs://open/seen-authorization"},
        "templates": {"docs://open/page/{slug}"},
        "prompts": {"open_summarize"},
    }
    # Listing is not a read: nothing is audited.
    assert audits == []


async def test_entitled_reads_succeed_and_are_audited_without_the_uri(
    server, sig_key, prime_jwks, audits
) -> None:
    prime_jwks([sig_key.jwk])

    async with _client(server, sig_key, _ENTITLED) as client:
        guide = await client.read_resource("docs://toy/guide")
        page = await client.read_resource("docs://toy/page/secret-slug-42")
        prompt = await client.get_prompt("toy_summarize", {"topic": "secret-topic"})

    assert guide[0].text == "the guide"
    assert page[0].text == "page secret-slug-42"
    assert "secret-topic" in prompt.messages[0].content.text
    assert [(a.action, a.outcome, a.mcp_service) for a in audits] == [
        ("resources/read", "success", "toy"),
        ("resources/read", "success", "toy"),
        ("prompts/get", "success", "toy"),
    ]
    assert {a.permission for a in audits} == {"read_data"}
    assert audits[2].args_summary == "topic=..."
    for record in audits:
        assert record.subject == _ENTITLED
        flat = repr(dataclasses.asdict(record))
        assert "secret-slug-42" not in flat
        assert "secret-topic" not in flat


@pytest.mark.parametrize(
    "uri", ["docs://toy/guide", "docs://toy/page/anything"], ids=["static", "template"]
)
async def test_unentitled_read_is_denied_and_audited(
    server, sig_key, prime_jwks, audits, uri
) -> None:
    prime_jwks([sig_key.jwk])

    async with _client(server, sig_key, _UNENTITLED) as client:
        with pytest.raises(Exception, match="Authorization denied") as excinfo:
            await client.read_resource(uri)

    assert "requires permission 'read_data'" in str(excinfo.value)
    assert "Granted by membership in: atlas" in str(excinfo.value)
    (record,) = audits
    assert (record.action, record.outcome, record.mcp_service) == (
        "resources/read",
        "denied",
        "toy",
    )
    assert record.audit_id in str(excinfo.value)


async def test_unentitled_prompt_get_is_denied_and_audited(
    server, sig_key, prime_jwks, audits
) -> None:
    prime_jwks([sig_key.jwk])

    async with _client(server, sig_key, _UNENTITLED) as client:
        with pytest.raises(Exception, match="Authorization denied"):
            await client.get_prompt("toy_summarize", {"topic": "x"})

    assert [(a.action, a.outcome) for a in audits] == [("prompts/get", "denied")]


async def test_dict_form_without_default_denies_every_component(
    server, sig_key, prime_jwks, audits
) -> None:
    """The entitled caller holds the one mapped tool's permission, which does not reach the service's resources or prompts."""
    prime_jwks([sig_key.jwk])

    async with _client(server, sig_key, _ENTITLED) as client:
        with pytest.raises(Exception, match="has no permission mapping"):
            await client.read_resource("docs://mixed/guide")
        with pytest.raises(Exception, match="has no permission mapping"):
            await client.get_prompt("mixed_summarize", {"topic": "x"})

    assert [(a.mcp_service, a.outcome) for a in audits] == [
        ("mixed", "denied"),
        ("mixed", "denied"),
    ]


async def test_every_listed_component_is_readable(
    server, sig_key, prime_jwks, audits
) -> None:
    prime_jwks([sig_key.jwk])

    for subject in (_ENTITLED, _UNENTITLED):
        listing = await _listing(server, sig_key, subject)
        async with _client(server, sig_key, subject) as client:
            for uri in listing["resources"]:
                await client.read_resource(uri)
            for name in listing["prompts"]:
                await client.get_prompt(name, {"topic": "x"})

    assert audits
    assert {a.outcome for a in audits} == {"success"}


async def test_bearer_read_carries_the_callers_own_minted_credential(
    server, sig_key, prime_jwks, audits, cred_provider
) -> None:
    prime_jwks([sig_key.jwk])

    async with _client(server, sig_key, _ENTITLED) as client:
        seen = await client.read_resource("docs://cred/seen-authorization")

    assert seen[0].text == "Bearer minted-token"
    # Minted for the authorized read itself (a listing mints too).
    assert cred_provider.issue_calls
    assert [(a.mcp_service, a.outcome) for a in audits] == [("cred", "success")]


async def test_bearer_read_by_an_unlinked_caller_is_not_found(
    server, sig_key, prime_jwks, audits, cred_provider
) -> None:
    """An unlinked caller's listing of the service is skipped, so the URI resolves to nothing: fastmcp's not-found error, and no credential is minted."""
    prime_jwks([sig_key.jwk])
    cred_provider.linked = False

    async with _client(server, sig_key, _ENTITLED) as client:
        with pytest.raises(Exception, match="Resource not found"):
            await client.read_resource("docs://cred/seen-authorization")

    assert cred_provider.issue_calls == []
    assert audits == []


# ---------------------------------------------------------------------------
# Two apply_namespace: false services in front of the same backend serve the
# same URIs and prompt names. A read of one is refused, and the conflict is
# recorded where GET /v1/admin/tool-mapping-drift reads it.
# ---------------------------------------------------------------------------


@pytest.fixture
async def ambiguous_server(
    docs_backend_url: str, static_principal_cache
) -> AsyncIterator[tuple[ASGIServer, LintObservationStore]]:
    principal_cache, directory = static_principal_cache
    directory.groups_by_subject[_ENTITLED] = ["atlas"]
    settings = Settings(oidc_issuer=ISSUER, oidc_audience=AUDIENCE)
    policy = EntitlementPolicy(
        group_permissions={"atlas": ["read_data"], "__authenticated__": []}
    )
    registry = ServiceRegistry()
    for name in ("left", "right"):
        registry.register(
            ServiceSpec(
                name=name,
                prefix=name,
                url=docs_backend_url,
                transport="http",
                required_permission="read_data",
                auth_type="none",
                apply_namespace=False,
            )
        )
    lint_store = LintObservationStore(InMemorySharedState())
    mcp = build_aggregator(
        registry,
        settings,
        policy,
        CredentialRegistry(),
        **aggregator_inputs(lint_observations=lint_store),
    )
    async with run_aggregator_async(
        mcp, settings=settings, principal_cache=principal_cache
    ) as served:
        yield served, lint_store


async def test_a_component_two_services_serve_is_refused_and_recorded_for_admins(
    ambiguous_server, sig_key, prime_jwks, audits
) -> None:
    prime_jwks([sig_key.jwk])
    server, lint_store = ambiguous_server

    async with _client(server, sig_key, _ENTITLED) as client:
        with pytest.raises(Exception, match="more than one service"):
            await client.read_resource("docs://page/secret-slug-42")
        with pytest.raises(Exception, match="more than one service"):
            await client.get_prompt("summarize", {"topic": "secret-topic"})

    conflicts = await lint_store.component_conflicts()
    assert [(c.method, c.component, c.services) for c in conflicts] == [
        ("prompts/get", "summarize", ("left", "right")),
        ("resources/read", "docs://page/{slug}", ("left", "right")),
    ]
    assert "secret" not in repr(conflicts)
    assert [r.outcome for r in audits] == ["denied", "denied"]
