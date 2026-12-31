from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
import structlog
from broker_state_helpers import make_broker_state
from conftest import AUDIENCE, RaisingTokenRegistryBackend, make_claims

from af_mcp_broker import identity as identity_module
from af_mcp_broker.api.auth import keycloak_dependency
from af_mcp_broker.authorization import get_principal_permissions
from af_mcp_broker.identity import (
    InvalidTokenError,
    NotAPlatformMemberError,
    PrincipalDirectoryUnavailableError,
    TokenAudienceError,
    TokenExpiredError,
    get_principal,
    require_current_member,
)
from af_mcp_broker.pat import mint_pat
from af_mcp_broker.pat_auth import LastUsedTracker, resolve_pat_principal
from af_mcp_broker.token_registry import (
    InMemoryTokenRegistryBackend,
    TokenRecord,
)

# The JWKS cache is primed in every test below, so this client never sends a request.
_NO_NETWORK = httpx2.AsyncClient()


async def test_get_principal_selects_signing_key_when_listed_second(
    settings, sig_key, enc_key, prime_jwks, static_principal_cache
):
    """Regression for JWKS key selection (bug 1).

    The JWKS lists the encryption key FIRST and the signing key SECOND. Decoding
    keys in list order and treating the first signature mismatch as fatal
    would fail auth. Selecting by the token's ``kid`` must succeed.
    """
    cache, _directory = static_principal_cache
    prime_jwks([enc_key.jwk, sig_key.jwk])
    token = sig_key.sign(make_claims())

    principal = await get_principal(token, settings, cache, _NO_NETWORK)

    assert principal.subject == "user-123"


async def test_expired_token_raises_401(
    settings, sig_key, prime_jwks, static_principal_cache
):
    cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    now = int(time.time())
    token = sig_key.sign(make_claims(iat=now - 600, exp=now - 300))

    with pytest.raises(TokenExpiredError) as exc:
        await get_principal(token, settings, cache, _NO_NETWORK)
    assert exc.value.detail == "Invalid or expired token"


async def test_wrong_audience_raises_401(
    settings, sig_key, prime_jwks, static_principal_cache
):
    cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims(aud="some-other-service"))

    with pytest.raises(TokenAudienceError) as exc:
        await get_principal(token, settings, cache, _NO_NETWORK)
    assert exc.value.detail["error"] == "insufficient_scope"


async def test_wrong_audience_raises_token_audience_error_with_request_id(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """A structurally valid token missing the expected audience is not the
    same failure as an expired/malformed one -- it's permanent until an
    admin grants the audience via group membership (docs/auth.md's
    "cascading failure" section), so it gets its own exception type and a
    request_id the caller can quote, mirroring permission_required in
    service_status.py::service_status (see
    docs/plans/2026-08-24-audience-mismatch-error-ui-design.md)."""
    cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims(aud="some-other-service"))

    with pytest.raises(TokenAudienceError) as exc:
        await get_principal(token, settings, cache, _NO_NETWORK)

    assert exc.value.detail["error"] == "insufficient_scope"
    request_id = exc.value.detail["request_id"]
    assert request_id
    assert request_id in exc.value.detail["message"]


async def test_wrong_audience_logs_actual_and_expected_audience(
    settings, sig_key, prime_jwks, static_principal_cache, monkeypatch
):
    """The jwt.audience_mismatch log line must carry the token's actual `aud`
    and the broker's expected one directly -- an operator (or Claude)
    grepping pod logs for this event should see immediately which audience
    the token had without needing to decode it separately, and without
    needing to first find the matching request_id (hit in production
    2026-09-01: diagnosing a real audience mismatch took several rounds of
    log searching before this context was available).

    Patches identity.logger.warning directly rather than using
    structlog.testing.capture_logs() -- the app's structlog config sets
    cache_logger_on_first_use=True (logging.py), so a bound logger resolved
    by an earlier test's real app boot (any test using app_client_factory)
    is already cached by the time this test runs and capture_logs()'s
    processor swap doesn't reach it. monkeypatch.setattr on the module's
    own logger object sidesteps that entirely -- same pattern as
    test_app.py/test_health.py/test_mcp_list_time_credentials.py.
    """
    cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims(aud="some-other-service"))

    events: list[tuple[str, dict[str, Any]]] = []
    original_warning = identity_module.logger.warning

    def _capture(event: str, **kwargs: Any) -> Any:
        events.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(identity_module.logger, "warning", _capture)

    with pytest.raises(TokenAudienceError):
        await get_principal(token, settings, cache, _NO_NETWORK)

    mismatch_entries = [
        kwargs for event, kwargs in events if event == "jwt.audience_mismatch"
    ]
    assert len(mismatch_entries) == 1
    assert mismatch_entries[0]["actual_audience"] == "some-other-service"
    assert mismatch_entries[0]["expected_audience"] == AUDIENCE
    # The sub is read without verifying the signature, so it is logged as a
    # claim, never under the trusted ``subject`` field.
    assert "subject" not in mismatch_entries[0]
    assert mismatch_entries[0]["claimed_subject"]


async def test_no_matching_kid_raises_401(
    settings, sig_key, enc_key, prime_jwks, static_principal_cache
):
    """A token whose kid is absent from the JWKS is rejected, not accepted."""
    cache, _directory = static_principal_cache
    prime_jwks([enc_key.jwk])  # signing key not published
    token = sig_key.sign(make_claims())

    with pytest.raises(InvalidTokenError):
        await get_principal(token, settings, cache, _NO_NETWORK)


# ---------------------------------------------------------------------------
# Groups unification (issue #144 step 3) -- every credential type resolves
# groups from the PrincipalDirectory via the principal cache; the token no
# longer carries authorization data of its own, only identity.
# ---------------------------------------------------------------------------


async def test_jwt_principal_has_no_token_id(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """Issue #247: a session JWT is not a distinct long-lived credential, so
    the Principal it resolves to carries no token_id -- only a PAT's public
    lookup_id ever populates that field (see test_pat_auth.py)."""
    cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims())

    principal = await get_principal(token, settings, cache, _NO_NETWORK)

    assert principal.token_id is None


async def test_get_principal_binds_subject_to_structlog_context(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """Issue #281: every log line for the rest of this request -- on /v1 via
    keycloak_dependency and on /mcp via AsgiAuthMiddleware, both of which
    call get_principal directly -- must be able to name the caller."""
    cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims())
    structlog.contextvars.clear_contextvars()

    principal = await get_principal(token, settings, cache, _NO_NETWORK)

    assert structlog.contextvars.get_contextvars()["subject"] == principal.subject


async def test_keycloak_dependency_dev_bypass_binds_subject_to_structlog_context(
    settings,
) -> None:
    """Issue #281: keycloak_dependency's dev-bypass branch never calls
    get_principal, so it needs its own bind_subject call to cover /v1's
    local-dev auth bypass the same way as the real JWT path above."""
    dev_principal = identity_module.build_dev_principal(
        json.dumps({"uid": 1000, "gid": 1000, "unixname": "devuser"})
    )
    fake_request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                broker=make_broker_state(dev_bypass_principal=dev_principal)
            )
        ),
        url=SimpleNamespace(path="/v1/identities"),
    )
    structlog.contextvars.clear_contextvars()

    principal = await keycloak_dependency(fake_request, None, settings)

    assert principal is dev_principal
    assert structlog.contextvars.get_contextvars()["subject"] == "dev-insecure:devuser"


async def test_jwt_with_no_groups_claim_resolves_via_directory(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """A JWT that carries no `groups` claim at all must still resolve real
    permissions -- the directory, not the claim, is the only source."""
    cache, directory = static_principal_cache
    directory.groups_by_subject["user-123"] = ["atlas"]
    prime_jwks([sig_key.jwk])
    claims = make_claims()
    del claims["groups"]
    token = sig_key.sign(claims)

    principal = await get_principal(token, settings, cache, _NO_NETWORK)

    assert principal.groups == ["atlas"]


async def test_jwt_groups_claim_is_ignored_directory_is_authoritative(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """The crux of issue #144 step 3: even though this JWT DOES carry a
    `groups` claim, it must be ignored entirely in favor of the directory's
    current answer. This is what makes removing someone from a Keycloak group
    a real kill switch regardless of which credential type they present --
    were the JWT's own claim honored, it would keep working right up until
    it expired."""
    cache, directory = static_principal_cache
    directory.groups_by_subject["user-123"] = ["af-admins"]
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims(groups=["atlas", "totally-different-group"]))

    principal = await get_principal(token, settings, cache, _NO_NETWORK)

    assert principal.groups == ["af-admins"]
    assert principal.groups != ["atlas", "totally-different-group"]


async def test_cold_cache_directory_outage_raises_actionable_error(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """Availability regression (issue #144 step 3): a JWT alone is
    self-contained, so a Keycloak outage would never block authentication.
    Groups always come from the directory, so a principal this cache has
    never resolved before, hit while the directory is unreachable, has no
    last-known value to fall back on and cannot authenticate at all. The
    resulting error must tell the caller this is a platform outage, not a
    problem with their credentials -- distinct from the vague 401 every
    other validation failure raises."""
    cache, directory = static_principal_cache
    directory.unavailable_subjects.add("user-123")
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims())

    with pytest.raises(PrincipalDirectoryUnavailableError) as exc:
        await get_principal(token, settings, cache, _NO_NETWORK)

    detail = str(exc.value.detail).lower()
    assert "unavailable" in detail or "outage" in detail
    assert "invalid" not in detail  # must not read like a bad-credential 401


async def test_get_principal_rejects_jwt_of_user_disabled_after_cache_warmed(
    settings, sig_key, prime_jwks, static_principal_cache, monkeypatch
):
    """Issue #336: a still-valid access token for a user disabled in the
    directory is refused with the vague 401 (never the 503 an outage gets)
    once the principal cache refreshes."""
    cache, directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims())
    await get_principal(token, settings, cache, _NO_NETWORK)  # warms the cache

    directory.disabled_subjects.add("user-123")
    real_monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + 2000.0)
    with pytest.raises(InvalidTokenError) as exc:
        await get_principal(token, settings, cache, _NO_NETWORK)

    assert not isinstance(exc.value, PrincipalDirectoryUnavailableError)
    assert exc.value.detail == "Invalid or expired token"


async def test_resolve_pat_principal_rejects_pat_of_user_disabled_after_cache_warmed(
    settings, static_principal_cache, monkeypatch
):
    """Issue #336: the PAT's own record stays valid, yet a disabled owner
    gets the same vague 401 as any other invalid PAT within one refresh."""
    cache, directory = static_principal_cache
    backend = InMemoryTokenRegistryBackend()
    plaintext, lookup_id, secret_hash = mint_pat()
    await backend.add(
        TokenRecord(
            lookup_id=lookup_id,
            principal_id="user-123",
            secret_hash=secret_hash,
            name="t",
            created_at=time.time(),
            expires_at=time.time() + 3600,
            revoked_at=None,
            last_used_at=None,
        )
    )
    tracker = LastUsedTracker()
    await resolve_pat_principal(plaintext, settings, backend, cache, tracker)

    directory.disabled_subjects.add("user-123")
    real_monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + 2000.0)
    with pytest.raises(InvalidTokenError) as exc:
        await resolve_pat_principal(plaintext, settings, backend, cache, tracker)

    assert exc.value.detail == "Invalid bearer token"


async def test_get_principal_without_a_configured_directory_raises_actionable_error(
    settings, sig_key, prime_jwks
):
    """No PrincipalCache configured at all (principal_cache=None) is a
    startup misconfiguration app.py's lifespan is meant to prevent -- but if
    it's ever reached anyway (e.g. a test, or a future embedding that skips
    the fail-fast check), it must fail the same actionable way an outage
    does, not crash with an AttributeError on a None cache."""
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims())

    with pytest.raises(PrincipalDirectoryUnavailableError) as exc:
        await get_principal(token, settings, None, _NO_NETWORK)

    assert "unavailable" in str(exc.value.detail)


async def test_jwt_and_pat_for_same_principal_get_identical_permissions(
    settings, sig_key, prime_jwks, static_principal_cache, policy
):
    """The whole point of unifying groups resolution through the directory
    (issue #144 step 3): a JWT and an identity PAT for the *same* principal
    must resolve to the exact same permission set, since both derive
    their groups from the same PrincipalCache/PrincipalDirectory rather than
    a JWT and a PAT being able to disagree about what one user can do."""
    principal_cache, directory = static_principal_cache
    directory.groups_by_subject["user-123"] = ["atlas"]

    prime_jwks([sig_key.jwk])
    jwt_token = sig_key.sign(make_claims())
    jwt_principal = await get_principal(
        jwt_token, settings, principal_cache, _NO_NETWORK
    )

    pat_backend = InMemoryTokenRegistryBackend()
    plaintext, lookup_id, secret_hash = mint_pat()
    await pat_backend.add(
        TokenRecord(
            lookup_id=lookup_id,
            principal_id="user-123",
            secret_hash=secret_hash,
            name="test-token",
            created_at=time.time(),
            expires_at=time.time() + 3600,
            revoked_at=None,
            last_used_at=None,
        )
    )
    pat_principal = await resolve_pat_principal(
        plaintext, settings, pat_backend, principal_cache, LastUsedTracker()
    )

    assert jwt_principal.groups == pat_principal.groups == ["atlas"]
    assert get_principal_permissions(
        jwt_principal, policy
    ) == get_principal_permissions(pat_principal, policy)
    assert get_principal_permissions(
        jwt_principal, policy
    )  # non-empty: a real assertion


# ---------------------------------------------------------------------------
# POSIX unification (issue #144 step 3b) -- every credential type resolves
# POSIX identity (uid/gid/unixname) from the PrincipalDirectory via the
# principal cache, completing what step 3 did for groups; the token no
# longer carries identity data of its own beyond `sub`/`email`.
# ---------------------------------------------------------------------------


async def test_jwt_with_no_posix_claim_resolves_via_directory(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """A JWT that carries no `posix` claim at all must still resolve real
    POSIX identity -- the directory, not the claim, is the only source."""
    cache, directory = static_principal_cache
    directory.posix_by_subject["user-123"] = {
        "uid": 60001,
        "gid": 6000,
        "unixname": "dirauser",
    }
    prime_jwks([sig_key.jwk])
    claims = make_claims()
    del claims["posix"]
    token = sig_key.sign(claims)

    principal = await get_principal(token, settings, cache, _NO_NETWORK)

    assert principal.uid == 60001
    assert principal.gid == 6000
    assert principal.unixname == "dirauser"


async def test_jwt_posix_claim_is_ignored_directory_is_authoritative(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """The crux of issue #144 step 3b: even though this JWT DOES carry a
    `posix` claim, it must be ignored entirely in favor of the directory's
    current answer -- mirroring
    test_jwt_groups_claim_is_ignored_directory_is_authoritative above. This
    is what makes the four POSIX mappers safe to delete: a still-valid JWT's
    own claim cannot keep serving a uid/gid/unixname the directory has
    since moved on from."""
    cache, directory = static_principal_cache
    directory.posix_by_subject["user-123"] = {
        "uid": 70002,
        "gid": 7000,
        "unixname": "realauser",
    }
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(
        make_claims(posix={"uid": 50123, "gid": 5000, "unixname": "auser"})
    )

    principal = await get_principal(token, settings, cache, _NO_NETWORK)

    assert principal.uid == 70002
    assert principal.gid == 7000
    assert principal.unixname == "realauser"
    assert principal.uid != 50123


async def test_principal_with_no_posix_anywhere_still_authenticates(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """Issue #149's optional-POSIX guarantee must survive the move to the
    directory: a principal the directory has no POSIX attributes for at all
    still authenticates successfully, with uid/gid/unixname left None rather
    than 401ing -- the point-of-use check in credentials/x509.py is the only
    place that requirement is enforced (see test_x509.py)."""
    cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    claims = make_claims()
    del claims["posix"]
    token = sig_key.sign(claims)

    principal = await get_principal(token, settings, cache, _NO_NETWORK)

    assert principal.uid is None
    assert principal.gid is None
    assert principal.unixname is None
    assert principal.subject == "user-123"


async def test_jwt_and_pat_for_same_principal_get_identical_posix(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """The POSIX counterpart to test_jwt_and_pat_for_same_principal_get_identical_permissions:
    a JWT and an identity PAT for the *same* principal must resolve to the
    exact same uid/gid/unixname, since both derive POSIX identity from
    the same PrincipalCache/PrincipalDirectory rather than a JWT's own claim
    and a PAT being able to disagree about who one user is on the
    filesystem."""
    principal_cache, directory = static_principal_cache
    directory.posix_by_subject["user-123"] = {
        "uid": 60001,
        "gid": 6000,
        "unixname": "dirauser",
    }

    prime_jwks([sig_key.jwk])
    jwt_token = sig_key.sign(make_claims())
    jwt_principal = await get_principal(
        jwt_token, settings, principal_cache, _NO_NETWORK
    )

    pat_backend = InMemoryTokenRegistryBackend()
    plaintext, lookup_id, secret_hash = mint_pat()
    await pat_backend.add(
        TokenRecord(
            lookup_id=lookup_id,
            principal_id="user-123",
            secret_hash=secret_hash,
            name="test-token",
            created_at=time.time(),
            expires_at=time.time() + 3600,
            revoked_at=None,
            last_used_at=None,
        )
    )
    pat_principal = await resolve_pat_principal(
        plaintext, settings, pat_backend, principal_cache, LastUsedTracker()
    )

    assert jwt_principal.uid == pat_principal.uid == 60001
    assert jwt_principal.gid == pat_principal.gid == 6000
    assert jwt_principal.unixname == pat_principal.unixname == "dirauser"


async def test_jwt_and_pat_principals_carry_the_directory_display_name(
    settings, sig_key, prime_jwks, static_principal_cache
):
    """The display name comes from the same cached directory answer as the
    groups, so a JWT and a PAT for one subject show the same name."""
    principal_cache, directory = static_principal_cache
    directory.display_names_by_subject["user-123"] = "Ada Lovelace"

    prime_jwks([sig_key.jwk])
    jwt_principal = await get_principal(
        sig_key.sign(make_claims()), settings, principal_cache, _NO_NETWORK
    )

    pat_backend = InMemoryTokenRegistryBackend()
    plaintext, lookup_id, secret_hash = mint_pat()
    await pat_backend.add(
        TokenRecord(
            lookup_id=lookup_id,
            principal_id="user-123",
            secret_hash=secret_hash,
            name="test-token",
            created_at=time.time(),
            expires_at=time.time() + 3600,
            revoked_at=None,
            last_used_at=None,
        )
    )
    pat_principal = await resolve_pat_principal(
        plaintext, settings, pat_backend, principal_cache, LastUsedTracker()
    )

    assert jwt_principal.display_name == pat_principal.display_name == "Ada Lovelace"
    assert jwt_principal.subject == pat_principal.subject == "user-123"


# ---------------------------------------------------------------------------
# JWT validation reads no token registry: only PATs are revocable (via the
# record's revoked_at), so a Keycloak JWT is checked on signature and claims
# alone. Both /v1 (keycloak_dependency) and /mcp go through get_principal.
# ---------------------------------------------------------------------------


async def test_valid_jwt_accepted_with_a_token_registry_that_raises_on_every_call(
    settings, sig_key, prime_jwks, static_principal_cache
):
    principal_cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims(jti="any-jti"))
    fake_request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                broker=make_broker_state(
                    principal_cache=principal_cache,
                    token_registry=RaisingTokenRegistryBackend(),
                )
            )
        ),
        url=SimpleNamespace(path="/v1/identities"),
    )

    principal = await keycloak_dependency(
        fake_request, SimpleNamespace(credentials=token), settings
    )

    assert principal.subject == "user-123"


# --- platform membership (Settings.access_groups) ---------------------------


async def test_jwt_of_a_non_member_is_refused_naming_the_group(
    settings, sig_key, prime_jwks, static_principal_cache
):
    cache, directory = static_principal_cache
    directory.groups_by_subject["user-123"] = ["/example/other"]
    prime_jwks([sig_key.jwk])
    gated = settings.model_copy(update={"access_groups": ["/example/af"]})

    with pytest.raises(NotAPlatformMemberError) as exc:
        await get_principal(sig_key.sign(make_claims()), gated, cache, _NO_NETWORK)

    assert exc.value.detail == {
        "error": "not_a_platform_member",
        "message": (
            "You don't have access to this platform. It requires membership "
            "in one of: /example/af. Ask to join one of these groups."
        ),
    }


async def test_jwt_of_a_member_with_no_other_permission_is_admitted(
    settings, sig_key, prime_jwks, static_principal_cache
):
    cache, directory = static_principal_cache
    directory.groups_by_subject["user-123"] = ["/EXAMPLE/af"]
    prime_jwks([sig_key.jwk])
    gated = settings.model_copy(update={"access_groups": ["/example/af"]})

    principal = await get_principal(
        sig_key.sign(make_claims()), gated, cache, _NO_NETWORK
    )

    assert principal.subject == "user-123"


async def test_non_member_denial_is_an_info_event_with_subject_and_reason(
    settings, sig_key, prime_jwks, static_principal_cache, monkeypatch
):
    """Patches ``identity.logger.info`` rather than using ``capture_logs`` for the reason the audience-mismatch test above gives."""
    cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    gated = settings.model_copy(update={"access_groups": ["/example/af"]})
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        identity_module.logger,
        "info",
        lambda event, **kwargs: events.append((event, kwargs)),
    )

    with pytest.raises(NotAPlatformMemberError):
        await get_principal(sig_key.sign(make_claims()), gated, cache, _NO_NETWORK)

    assert (
        "identity.not_a_member",
        {"subject": "user-123", "reason": "not_in_access_groups"},
    ) in events


async def test_removed_member_loses_access_within_one_cache_refresh(
    settings, sig_key, prime_jwks, static_principal_cache, monkeypatch
):
    cache, directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    gated = settings.model_copy(update={"access_groups": ["/example/af"]})
    directory.groups_by_subject["user-123"] = ["/example/af"]
    token = sig_key.sign(make_claims())
    await get_principal(token, gated, cache, _NO_NETWORK)

    directory.groups_by_subject["user-123"] = []
    real_monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + 2000.0)

    with pytest.raises(NotAPlatformMemberError):
        await get_principal(token, gated, cache, _NO_NETWORK)


async def _mint_pat_record(backend: InMemoryTokenRegistryBackend) -> str:
    plaintext, lookup_id, secret_hash = mint_pat()
    await backend.add(
        TokenRecord(
            lookup_id=lookup_id,
            principal_id="user-123",
            secret_hash=secret_hash,
            name="t",
            created_at=time.time(),
            expires_at=time.time() + 3600,
            revoked_at=None,
            last_used_at=None,
        )
    )
    return plaintext


async def test_pat_of_a_non_member_is_refused(settings, static_principal_cache):
    cache, directory = static_principal_cache
    directory.groups_by_subject["user-123"] = ["/example/other"]
    backend = InMemoryTokenRegistryBackend()
    plaintext = await _mint_pat_record(backend)
    gated = settings.model_copy(update={"access_groups": ["/example/af"]})

    with pytest.raises(NotAPlatformMemberError):
        await resolve_pat_principal(plaintext, gated, backend, cache, LastUsedTracker())


async def test_pat_of_a_member_is_admitted(settings, static_principal_cache):
    cache, directory = static_principal_cache
    directory.groups_by_subject["user-123"] = ["/example/af"]
    backend = InMemoryTokenRegistryBackend()
    plaintext = await _mint_pat_record(backend)
    gated = settings.model_copy(update={"access_groups": ["/example/af"]})

    principal = await resolve_pat_principal(
        plaintext, gated, backend, cache, LastUsedTracker()
    )

    assert principal.subject == "user-123"


# --- re-checking a subject that a self-contained token asserts ---------------


async def test_current_member_is_admitted(settings, static_principal_cache):
    cache, directory = static_principal_cache
    directory.groups_by_subject["user-123"] = ["/example/af"]
    gated = settings.model_copy(update={"access_groups": ["/example/af"]})

    await require_current_member("user-123", gated, cache)


async def test_subject_no_longer_a_member_is_refused(settings, static_principal_cache):
    cache, directory = static_principal_cache
    directory.groups_by_subject["user-123"] = ["/example/other"]
    gated = settings.model_copy(update={"access_groups": ["/example/af"]})

    with pytest.raises(NotAPlatformMemberError):
        await require_current_member("user-123", gated, cache)


async def test_subject_disabled_in_the_directory_is_refused_as_invalid(
    settings, static_principal_cache
):
    cache, directory = static_principal_cache
    directory.disabled_subjects.add("user-123")

    with (
        structlog.testing.capture_logs() as logs,
        pytest.raises(InvalidTokenError) as exc,
    ):
        await require_current_member("user-123", settings, cache)

    assert not isinstance(exc.value, PrincipalDirectoryUnavailableError)
    assert exc.value.detail == "Invalid or expired token"
    rejected = [e for e in logs if e["event"] == "identity.subject_rejected"]
    assert rejected == [
        {
            "event": "identity.subject_rejected",
            "log_level": "info",
            "subject": "user-123",
            "reason": "disabled",
        }
    ]


async def test_subject_with_unreachable_directory_is_unavailable(
    settings, static_principal_cache
):
    cache, directory = static_principal_cache
    directory.unavailable_subjects.add("user-123")

    with pytest.raises(PrincipalDirectoryUnavailableError):
        await require_current_member("user-123", settings, cache)


async def test_subject_without_a_configured_directory_is_unavailable(settings):
    with pytest.raises(PrincipalDirectoryUnavailableError):
        await require_current_member("user-123", settings, None)
