/**
 * adminAccess.ts — which parts of the Admin page the caller may see (#608, #546).
 *
 * Admin access is a set of platform permissions, each gating some of the
 * /v1/admin/* routes. The broker's `admin` permission implies none of them
 * (it is the maintenance bypass), so holding it shows the portal nothing. All
 * of them are granted in policy.yaml and listed by GET /v1/permissions like
 * every other capability, so a PAT narrowed without a permission lacks it.
 * The broker checks the permission again on every /v1/admin/* request, so
 * this only decides what the portal shows.
 */
import type { PermissionGrant } from './api';

export const PLATFORM_USAGE_READ = 'platform:usage:read';
export const PLATFORM_DIAGNOSTICS_READ = 'platform:diagnostics:read';
export const PLATFORM_USERS_READ = 'platform:users:read';
export const PLATFORM_TOKENS_REVOKE = 'platform:tokens:revoke';
export const PLATFORM_MAINTENANCE_WRITE = 'platform:maintenance:write';
export const PLATFORM_CREDMON_WRITE = 'platform:credmon:write';

export const PLATFORM_PERMISSIONS: readonly string[] = [
  PLATFORM_USAGE_READ,
  PLATFORM_DIAGNOSTICS_READ,
  PLATFORM_USERS_READ,
  PLATFORM_TOKENS_REVOKE,
  PLATFORM_MAINTENANCE_WRITE,
  PLATFORM_CREDMON_WRITE,
];

export function hasPermission(grants: readonly PermissionGrant[], permission: string): boolean {
  return grants.some((g) => g.permission === permission);
}

/** Whether the caller holds any platform permission, so the Admin page has something to show. */
export function hasAdminAccess(grants: readonly PermissionGrant[]): boolean {
  return PLATFORM_PERMISSIONS.some((p) => hasPermission(grants, p));
}

/**
 * Unhide the sidebar entries tagged `data-af-admin-nav` when *grants* include
 * a platform permission. Base.astro renders them hidden: this is a static build with no
 * per-request auth state.
 */
export function revealAdminNav(root: ParentNode, grants: readonly PermissionGrant[]): void {
  if (!hasAdminAccess(grants)) return;
  root.querySelectorAll<HTMLElement>('[data-af-admin-nav]').forEach((el) => {
    el.hidden = false;
  });
}
