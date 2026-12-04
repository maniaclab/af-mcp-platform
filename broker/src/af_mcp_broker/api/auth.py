"""FastAPI authentication dependencies for the ``/v1`` edge."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

import structlog
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from af_mcp_broker.authorization import (
    get_principal_permissions,
    groups_granting_any,
    is_admin,
)
from af_mcp_broker.broker_state import get_broker_state, get_state_settings
from af_mcp_broker.config import (
    Settings,  # noqa: TC001 -- FastAPI resolves the dependency annotations at runtime
)
from af_mcp_broker.identity import (
    AdminRequiredError,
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


async def require_admin(
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    settings: Annotated[Settings, Depends(get_state_settings)],
) -> Principal:
    """FastAPI dependency: 403s unless *principal* is in ``settings.admin_group``.

    Depends on ``keycloak_dependency`` so every admin route gets identity
    resolution AND admin-group enforcement from one dependency -- inject this
    in place of ``keycloak_dependency`` on any admin-only route:

        @router.post("/admin/example")
        async def example(
            principal: Annotated[Principal, Depends(require_admin)],
        ):
            ...
    """
    if not is_admin(principal, settings):
        raise AdminRequiredError("This action requires membership in the admin group.")
    return principal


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
        detail = f"This action requires the {permission} permission."
        groups = groups_granting_any(policy, {permission})
        if groups:
            detail = f"{detail} Granted by membership in: {', '.join(groups)}."
        raise PermissionRequiredError(detail)

    return _require_permission


async def optional_admin(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)
    ],
    settings: Annotated[Settings, Depends(get_state_settings)],
) -> Principal | None:
    """FastAPI dependency: the caller's Principal if they are an admin, else None.

    For a route that stays public but shows admins more. It validates the
    bearer exactly as ``keycloak_dependency`` does, but a missing, invalid or
    non-admin credential (any ``IdentityError``, including an unreachable
    JWKS or directory) yields None instead of a 401/403/503, so the route
    answers every caller.
    """
    try:
        principal = await keycloak_dependency(request, credentials, settings)
    except IdentityError:
        return None
    return principal if is_admin(principal, settings) else None
