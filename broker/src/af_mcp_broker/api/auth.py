"""FastAPI authentication dependencies for the ``/v1`` edge."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

import structlog
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from af_mcp_broker.authorization import (
    ADMIN_PERMISSION,
    PLATFORM_DIAGNOSTICS_READ,
    PLATFORM_MAINTENANCE_WRITE,
    PLATFORM_PERMISSIONS,
    PLATFORM_TOKENS_REVOKE,
    PLATFORM_USAGE_READ,
    PLATFORM_USERS_READ,
    EntitlementPolicy,
    get_principal_permissions,
    groups_granting_any,
)
from af_mcp_broker.broker_state import get_broker_state, get_state_settings
from af_mcp_broker.config import (
    Settings,  # noqa: TC001 -- FastAPI resolves the dependency annotations at runtime
)
from af_mcp_broker.identity import (
    IdentityError,
    NotAuthenticatedError,
    PermissionRequiredError,
    get_principal,
)
from af_mcp_broker.logging import bind_subject
from af_mcp_broker.principal import Principal

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = structlog.get_logger(__name__)

# ``auto_error=False`` so we can decide the auth outcome ourselves — HTTPBearer
# would otherwise raise before the dev-bypass short-circuit gets a chance.
_bearer_scheme = HTTPBearer(auto_error=False)


async def keycloak_dependency(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)
    ],
    settings: Annotated[Settings, Depends(get_state_settings)],
) -> Principal:
    """FastAPI dependency that resolves to the authenticated Principal.

    Inject this into route handlers that require authentication:

        @router.get("/example")
        async def example(
            principal: Annotated[Principal, Depends(keycloak_dependency)],
        ):
            ...

    When the local-dev auth bypass is active (see ``BROKER_DEV_INSECURE_PRINCIPAL``
    and the lifespan startup check), this returns the pre-parsed dev principal
    without inspecting the request. That path is unconditional: a real bearer
    token, if present, is ignored.
    """
    state = get_broker_state(request)
    dev_principal = state.dev_bypass_principal
    if dev_principal is not None:
        bind_subject(dev_principal.subject)
        # Emit an audit-visible line on every bypassed request so the trail
        # captures every call that skipped real authentication.
        logger.info(
            "dev_bypass.used",
            path=request.url.path,
            unixname=dev_principal.unixname,
            uid=dev_principal.uid,
        )
        return dev_principal

    if credentials is None:
        raise NotAuthenticatedError("Not authenticated")
    # None only when the deployment has no PrincipalDirectory: app.py's
    # lifespan refuses to start without either one or the dev bypass (issue
    # #144 step 3), and the bypass check above already returned.
    # get_principal surfaces a None cache as PrincipalDirectoryUnavailableError.
    principal_cache = state.principal_cache
    return await get_principal(
        credentials.credentials,
        settings,
        principal_cache,
        state.http_client,
        caller_path=request.url.path,
    )


def require_permission(
    permission: str,
) -> Callable[..., Awaitable[Principal]]:
    """Return a FastAPI dependency that 403s unless the caller currently holds *permission*.

    The permission comes from the caller's groups in ``policy.yaml``, as on
    ``/mcp``; the 403 names the groups that grant it, so the user knows
    which membership to ask for. A feature whose service layer checks the
    permission itself still uses this, so the route refuses before reading
    the request body::

        @router.get("/example")
        async def example(
            principal: Annotated[
                Principal, Depends(require_permission("manage_feedback"))
            ],
        ):
            ...
    """

    async def _require_permission(
        request: Request,
        principal: Annotated[Principal, Depends(keycloak_dependency)],
    ) -> Principal:
        policy = get_broker_state(request).entitlement_policy
        if permission in get_principal_permissions(principal, policy):
            return principal
        raise PermissionRequiredError(permission_required_detail(permission, policy))

    return _require_permission


def permission_required_detail(permission: str, policy: EntitlementPolicy) -> str:
    """Return the 403 detail for a caller without *permission*: what is missing, and the groups that grant it."""
    detail = f"This action requires the {permission} permission."
    # admin is shorthand for every platform permission, so its groups grant it too.
    granting = {permission}
    if permission in PLATFORM_PERMISSIONS:
        granting.add(ADMIN_PERMISSION)
    groups = groups_granting_any(policy, granting)
    if groups:
        detail = f"{detail} Granted by membership in: {', '.join(groups)}."
    return detail


# The permission each /v1/admin/* route requires, keyed by (method, path
# below the /v1 prefix, as the route declares it). The
# one table: ``require_admin_route`` reads it on every request, and a test
# asserts every admin route is listed. Running a credmon sync cycle fits no
# platform permission (it changes state, and ``platform:diagnostics:read``
# only reads), so it stays with ``admin``.
ADMIN_ROUTE_PERMISSIONS: dict[tuple[str, str], str] = {
    ("GET", "/admin/maintenance"): PLATFORM_MAINTENANCE_WRITE,
    ("POST", "/admin/maintenance"): PLATFORM_MAINTENANCE_WRITE,
    ("GET", "/admin/annotation-mismatches"): PLATFORM_DIAGNOSTICS_READ,
    ("GET", "/admin/tool-mapping-drift"): PLATFORM_DIAGNOSTICS_READ,
    ("GET", "/admin/credmon"): PLATFORM_DIAGNOSTICS_READ,
    ("POST", "/admin/credmon/sync"): ADMIN_PERMISSION,
    ("GET", "/admin/tokens"): PLATFORM_USERS_READ,
    ("DELETE", "/admin/tokens/{lookup_id}"): PLATFORM_TOKENS_REVOKE,
    ("DELETE", "/admin/tokens"): PLATFORM_TOKENS_REVOKE,
    ("GET", "/admin/usage/summary"): PLATFORM_USAGE_READ,
    ("GET", "/admin/users"): PLATFORM_USERS_READ,
}


def _route_permission(request: Request) -> str:
    """Return the permission ``ADMIN_ROUTE_PERMISSIONS`` lists for the route serving *request*."""
    return ADMIN_ROUTE_PERMISSIONS[request.method, request.scope["route"].path_format]


async def require_admin_route(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> Principal:
    """FastAPI dependency for every /v1/admin/* route: 403 unless the caller holds the permission the route's table entry names.

    Identity resolution and the permission check in one dependency, used in
    place of keycloak_dependency; ``admin`` holds every platform permission.
    """
    permission = _route_permission(request)
    policy = get_broker_state(request).entitlement_policy
    if permission in get_principal_permissions(principal, policy):
        return principal
    raise PermissionRequiredError(permission_required_detail(permission, policy))


async def optional_admin_route(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)
    ],
    settings: Annotated[Settings, Depends(get_state_settings)],
) -> Principal | None:
    """FastAPI dependency: the caller's Principal if they hold the route's table permission, else None.

    For a route that stays public but shows more to those who hold it. It validates the
    bearer exactly as ``keycloak_dependency`` does, but a missing, invalid or
    non-admin credential (any ``IdentityError``, including an unreachable
    JWKS or directory) yields None instead of a 401/403/503, so the route
    answers every caller.
    """
    try:
        principal = await keycloak_dependency(request, credentials, settings)
    except IdentityError:
        return None
    policy = get_broker_state(request).entitlement_policy
    held = get_principal_permissions(principal, policy)
    return principal if _route_permission(request) in held else None
