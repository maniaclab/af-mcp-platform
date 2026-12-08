from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, get_args

import yaml

if TYPE_CHECKING:
    from af_mcp_broker.config import Settings
    from af_mcp_broker.principal import Principal


# Sentinel a per-tool required_permission resolution can produce
# (service_registry.py's ServiceRegistry.required_permission_for) when a
# service's required_permission is a dict, the tool being called isn't one of
# its explicit keys, and no "__default__" was declared: opt-in-only per-tool
# gating means an unlisted tool is disabled, never silently open. Distinct
# from both a real permission name and "__none__" (open to any authenticated
# user) -- check_entitlement/get_action_type below deny it unconditionally,
# the mirror image of how they already special-case "__none__".
DISABLED_PERMISSION = "__disabled__"


ActionType = Literal["read", "state_change"]
ACTION_TYPES: frozenset[str] = frozenset(get_args(ActionType))

# A bracket expression must be closed: fnmatch silently treats an unclosed
# "[" as a literal character, which turns a typo into a rule matching nothing.
_BALANCED_BRACKETS = re.compile(r"[^\[\]]*(?:\[[^\[\]]+\][^\[\]]*)*")

_RATE_LIMIT_RULE_KEYS = frozenset({"action_type", "tool", "limit", "window_seconds"})


@dataclass(frozen=True)
class RateLimitRule:
    """One ``rate_limits`` entry: at most *limit* matching calls per principal per *window_seconds*.

    A rule matches a call when every selector it sets matches: *action_type*
    equals the call's resolved action type, and *tool* (an fnmatch glob over
    the wire tool name, like ``target_action_types``) matches its name.
    """

    limit: int
    window_seconds: int
    action_type: str | None = None
    tool: str | None = None

    def matches(self, tool_name: str, action_type: str) -> bool:
        if self.action_type is not None and self.action_type != action_type:
            return False
        return self.tool is None or fnmatch.fnmatch(tool_name, self.tool)


@dataclass(frozen=True)
class Permission:
    name: str
    action_type: ActionType
    description: str


# Platform administration: the maintenance bypass, and shorthand for every
# platform permission below. Granted in policy.yaml like every other permission.
ADMIN_PERMISSION = "admin"

# The finer-grained platform permissions, each gating a group of /v1/admin/*
# routes (api/auth.py's ADMIN_ROUTE_PERMISSIONS is the route table).
PLATFORM_USAGE_READ = "platform:usage:read"
PLATFORM_DIAGNOSTICS_READ = "platform:diagnostics:read"
PLATFORM_USERS_READ = "platform:users:read"
PLATFORM_TOKENS_REVOKE = "platform:tokens:revoke"
PLATFORM_MAINTENANCE_WRITE = "platform:maintenance:write"
PLATFORM_PERMISSIONS: frozenset[str] = frozenset(
    {
        PLATFORM_USAGE_READ,
        PLATFORM_DIAGNOSTICS_READ,
        PLATFORM_USERS_READ,
        PLATFORM_TOKENS_REVOKE,
        PLATFORM_MAINTENANCE_WRITE,
    }
)

PERMISSIONS: dict[str, Permission] = {
    "read_data": Permission("read_data", "read", "Read datasets from data stores"),
    "read_metadata": Permission("read_metadata", "read", "Read metadata catalogs"),
    "read_monitoring": Permission(
        "read_monitoring", "read", "Read monitoring dashboards and metrics"
    ),
    "read_gitlab": Permission(
        "read_gitlab", "read", "Browse GitLab repos, issues, MRs, and pipelines"
    ),
    "read_files": Permission(
        "read_files", "read", "Browse and read files in a POSIX home directory"
    ),
    "submit_jobs": Permission("submit_jobs", "state_change", "Submit compute jobs"),
    "manage_jobs": Permission(
        "manage_jobs", "state_change", "Cancel or modify compute jobs"
    ),
    "launch_compute": Permission(
        "launch_compute", "state_change", "Launch interactive compute sessions"
    ),
    "manage_jupyter": Permission(
        "manage_jupyter", "state_change", "Start, stop, and configure Jupyter servers"
    ),
    "manage_gitlab": Permission(
        "manage_gitlab", "state_change", "Create MRs, open issues, retry CI"
    ),
    "manage_data": Permission(
        "manage_data", "state_change", "Write or delete data (gated)"
    ),
    ADMIN_PERMISSION: Permission(
        ADMIN_PERMISSION, "state_change", "Platform administration"
    ),
    PLATFORM_USAGE_READ: Permission(
        PLATFORM_USAGE_READ,
        "read",
        "Read platform-wide usage and any user's usage",
    ),
    PLATFORM_DIAGNOSTICS_READ: Permission(
        PLATFORM_DIAGNOSTICS_READ,
        "read",
        "Read annotation mismatches, tool-mapping drift and credmon status",
    ),
    PLATFORM_USERS_READ: Permission(
        PLATFORM_USERS_READ,
        "read",
        "Search users and list their tokens",
    ),
    PLATFORM_TOKENS_REVOKE: Permission(
        PLATFORM_TOKENS_REVOKE,
        "state_change",
        "Revoke other users' personal access tokens",
    ),
    PLATFORM_MAINTENANCE_WRITE: Permission(
        PLATFORM_MAINTENANCE_WRITE,
        "state_change",
        "Toggle maintenance mode",
    ),
    # The gateway's feedback tools (issue #587): report_feedback for a
    # caller's own reports, manage_feedback to read and triage everyone's.
    # The tools declare their own action types (ServiceSpec.tool_action_types),
    # so these only apply to a tool that declares none.
    "report_feedback": Permission(
        "report_feedback", "state_change", "Report problems and follow them up"
    ),
    "manage_feedback": Permission(
        "manage_feedback", "state_change", "Read and triage every user's feedback"
    ),
}


@dataclass
class EntitlementPolicy:
    # group_name -> list[permission_name]
    group_permissions: dict[str, list[str]] = field(default_factory=dict)
    # target_name -> {tool_glob_pattern -> "read"|"state_change"}
    target_action_types: dict[str, dict[str, ActionType]] = field(default_factory=dict)
    # Site-defined permission name -> "read"|"state_change", for permissions
    # a services.yaml required_permission uses that PERMISSIONS doesn't
    # know. Without an entry, get_action_type could only guess "read".
    custom_permissions: dict[str, ActionType] = field(default_factory=dict)
    # Per-principal call budgets; empty means no rate limiting at all.
    rate_limits: list[RateLimitRule] = field(default_factory=list)


def _positive_int(value: object, where: str, key: str) -> int:
    # bool is an int subclass, so `true` would otherwise pass as 1.
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        msg = f"{where}: {key} must be a positive integer, got {value!r}"
        raise ValueError(msg)
    return value


def _parse_rate_limit_rule(raw: object, where: str) -> RateLimitRule:
    if not isinstance(raw, dict):
        msg = f"{where} must be a mapping, got {raw!r}"
        raise ValueError(msg)  # noqa: TRY004 -- config validation reports ValueError
    unknown = sorted(set(raw) - _RATE_LIMIT_RULE_KEYS)
    if unknown:
        msg = f"{where} has unknown key(s) {unknown}; allowed: {sorted(_RATE_LIMIT_RULE_KEYS)}"
        raise ValueError(msg)
    action_type = raw.get("action_type")
    tool = raw.get("tool")
    if action_type is None and tool is None:
        msg = f"{where} needs an action_type and/or a tool glob to match on"
        raise ValueError(msg)
    if action_type is not None and action_type not in ACTION_TYPES:
        msg = (
            f"{where}: action_type '{action_type}' must be one of "
            f"{sorted(ACTION_TYPES)}"
        )
        raise ValueError(msg)
    if tool is not None and (
        not isinstance(tool, str) or not tool or not _BALANCED_BRACKETS.fullmatch(tool)
    ):
        msg = f"{where}: tool must be a non-empty glob with balanced brackets, got {tool!r}"
        raise ValueError(msg)
    return RateLimitRule(
        limit=_positive_int(raw.get("limit"), where, "limit"),
        window_seconds=_positive_int(
            raw.get("window_seconds"), where, "window_seconds"
        ),
        action_type=action_type,
        tool=tool,
    )


def _parse_rate_limits(raw: object) -> list[RateLimitRule]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        msg = f"rate_limits must be a list of rules, got {raw!r}"
        raise ValueError(msg)  # noqa: TRY004 -- config validation reports ValueError
    return [
        _parse_rate_limit_rule(rule, f"rate_limits[{index}]")
        for index, rule in enumerate(raw)
    ]


def _validate_target_action_types(overrides: dict[str, dict[str, str]]) -> None:
    for target, globs in overrides.items():
        for glob, action_type in globs.items():
            if action_type not in ACTION_TYPES:
                msg = (
                    f"target_action_types '{target}' glob '{glob}' has "
                    f"action_type '{action_type}'; must be one of "
                    f"{sorted(ACTION_TYPES)}"
                )
                raise ValueError(msg)


def load_policy(path: str) -> EntitlementPolicy:
    with Path(path).open() as fh:
        raw = yaml.safe_load(fh) or {}
    policy = EntitlementPolicy()
    policy.group_permissions = raw.get("group_permissions", {})
    # Validated as raw YAML before it becomes the typed field, whose type
    # already promises every value is an ActionType.
    target_action_types = raw.get("target_action_types", {})
    _validate_target_action_types(target_action_types)
    policy.target_action_types = target_action_types
    policy.custom_permissions = raw.get("custom_permissions", {})
    policy.rate_limits = _parse_rate_limits(raw.get("rate_limits"))
    for name, action_type in policy.custom_permissions.items():
        if name in PERMISSIONS:
            msg = f"custom_permissions '{name}' shadows a built-in permission"
            raise ValueError(msg)
        if action_type not in ACTION_TYPES:
            msg = (
                f"custom_permissions '{name}' has action_type "
                f"'{action_type}'; must be one of {sorted(ACTION_TYPES)}"
            )
            raise ValueError(msg)
    return policy


def get_principal_permissions(
    principal: Principal,
    policy: EntitlementPolicy,
) -> set[str]:
    """Return the permissions *principal* currently holds.

    Derived from ``principal.groups`` exactly as before permission PATs
    existed (issue #144 step 4). The one addition is the final
    ``permission_grant`` intersection below: ``None`` for a JWT or an
    identity PAT (the overwhelming majority), in which case this returns
    exactly what it always has. For a **permission PAT**,
    ``principal.permission_grant`` is an explicit RESTRICTION, not a
    substitute for the group-derived set above -- intersecting means a
    grant can never hand out more than the group-derived set already
    allows, however it got into the grant (see ``Principal
    .permission_grant`` and ``token_registry.TokenRecord.permission_grant``
    for why that must hold even if a record is somehow constructed with an
    over-broad grant), and it means losing a group shrinks a permission
    PAT's effective set on the very next call, exactly like it already does
    for every other credential -- there is no separate code path for a
    permission PAT to go stale in.
    """
    caps: set[str] = set()
    # Any authenticated user gets __authenticated__ caps
    for cap in policy.group_permissions.get("__authenticated__", []):
        caps.add(cap)
    for group in principal.groups:
        for cap in policy.group_permissions.get(group, []):
            caps.add(cap)
    caps = _expand_admin(caps)
    if principal.permission_grant is not None:
        caps &= _expand_admin(set(principal.permission_grant))
    return caps


def _expand_admin(caps: set[str]) -> set[str]:
    """Return *caps* with every platform permission added when it holds ``admin``.

    Applied to the grant as well as to the group-derived set, so a PAT
    granted ``admin`` carries the platform permissions while one granted only
    ``platform:usage:read`` keeps just that.
    """
    if ADMIN_PERMISSION in caps:
        return caps | PLATFORM_PERMISSIONS
    return caps


def groups_granting_any(policy: EntitlementPolicy, permissions: set[str]) -> list[str]:
    """Return the sorted groups whose ``group_permissions`` entry grants at least one of *permissions*.

    Answers "which group memberships would unlock this?" for a caller who
    lacks a permission. ``__authenticated__`` is excluded: it is a policy
    pseudo-group every caller already belongs to, not a membership anyone can
    request.
    """
    return sorted(
        group
        for group, granted in policy.group_permissions.items()
        if group != "__authenticated__" and permissions.intersection(granted)
    )


def is_admin(principal: Principal, policy: EntitlementPolicy) -> bool:
    """Return True when *principal*'s effective permissions include ``admin``.

    The one admin predicate: the ``/v1/admin/*`` routes, the maintenance
    bypass on ``/v1`` and ``/mcp``, and ``/v1/usage?subject=`` all ask it.
    It is the plain permission check, so a PAT whose ``permission_grant``
    leaves ``admin`` out is not an admin. ``admin`` is shorthand for every
    platform permission (``get_principal_permissions`` adds them), and for
    nothing else.
    """
    return ADMIN_PERMISSION in get_principal_permissions(principal, policy)


def is_platform_member(principal: Principal, settings: Settings) -> bool:
    """Return True when *principal* may use the platform at all.

    Mirrors golang-htcondor's ``groupSet`` semantics: a principal is a member
    when it holds ANY group in ``settings.access_groups``, compared
    case-insensitively and exactly. The principal directory yields only the
    groups a user is a direct member of, so a subgroup member is not matched
    by its parent's name; list the subgroup itself. An empty list admits every
    authenticated principal.
    """
    if not settings.access_groups:
        return True
    held = {group.casefold() for group in principal.groups}
    return any(group.casefold() in held for group in settings.access_groups)


def resolve_action_type(
    target: str,
    tool_name: str,
    permission: str | None,
    policy: EntitlementPolicy,
    *,
    declared: ActionType | None = None,
) -> tuple[ActionType, str]:
    """Resolve the action type for a specific tool on a target, and say how.

    ``permission`` is the target's required permission as declared by the
    service registry (``ServiceSpec.required_permission``) -- the fallback
    below a tool-glob override. The service registry is the sole source for
    what permission a target requires (the policy file carries no
    per-target permission table -- see issue #60).

    ``declared`` is the tool's own action type from its service
    (``ServiceSpec.tool_action_types``, set in code for the gateway's tools):
    below a policy override, above the permission's type.

    Returns ``(action_type, via)`` where ``via`` is ``"target_action_types"``
    (a tool-glob override), ``"service"`` (the service declared it),
    ``"permission"`` (the built-in or custom permission's action type), or
    ``"default"`` (nothing applied; ``"read"``).
    """
    overrides = policy.target_action_types.get(target, {})
    for pattern, action_type in overrides.items():
        if fnmatch.fnmatch(tool_name, pattern):
            return action_type, "target_action_types"
    if declared is not None:
        return declared, "service"
    # Default: look up from the permission
    if permission in PERMISSIONS:
        return PERMISSIONS[permission].action_type, "permission"
    if permission in policy.custom_permissions:
        return policy.custom_permissions[permission], "permission"
    return "read", "default"


def get_action_type(
    target: str,
    tool_name: str,
    permission: str | None,
    policy: EntitlementPolicy,
    *,
    declared: ActionType | None = None,
) -> ActionType:
    """Return the action type half of resolve_action_type, for callers that don't need to know how it was resolved."""
    return resolve_action_type(
        target, tool_name, permission, policy, declared=declared
    )[0]


def annotation_disagrees_with_policy(
    *, read_only_hint: bool | None, action_type: str
) -> bool:
    """Whether a tool's declared ``read_only_hint`` disagrees with the policy-resolved ``action_type`` (issue #238 B.8's "forward + lint" decision: warn on disagreement, never trust the backend's own self-declared annotation for an authorization decision -- policy.yaml stays authoritative for that; see get_action_type above).

    ``None`` (the tool declared no annotation at all) is never a
    disagreement -- there is nothing to check against. Otherwise
    ``read_only_hint=True`` should mean ``action_type == "read"`` and
    ``read_only_hint=False`` should mean ``action_type == "state_change"``.
    """
    if read_only_hint is None:
        return False
    is_read = action_type == "read"
    return read_only_hint != is_read


def check_entitlement(
    principal: Principal,
    permission: str | None,
    target: str,
    policy: EntitlementPolicy,
) -> tuple[bool, str]:
    """Return (allow, reason).

    ``permission`` is the target's required permission, resolved per-tool by
    ``ServiceRegistry.required_permission_for`` from ``ServiceSpec.
    required_permission`` (services.yaml is the sole source of truth for what
    a target requires; policy.yaml does not duplicate it):
      - a permission name (e.g. "read_data") -> principal must hold it.
      - "__none__" -> open to any authenticated user (deliberate opt-in).
      - None (omitted) -> no permission gate; the credential layer is the
        gate instead (enforced at startup -- see app.py's lifespan), so any
        authenticated principal is allowed through here.
      - DISABLED_PERMISSION -> a dict-form required_permission declared this
        tool isn't reachable (not one of its explicit keys, no "__default__"
        to fall back to) -- denied unconditionally, for every principal.
    """
    if permission is None or permission == "__none__":
        return True, ""
    if permission == DISABLED_PERMISSION:
        return False, f"target '{target}' has no permission mapping for this tool"

    principal_caps = get_principal_permissions(principal, policy)
    if permission not in principal_caps:
        return False, f"target '{target}' requires permission '{permission}'"

    return True, ""
