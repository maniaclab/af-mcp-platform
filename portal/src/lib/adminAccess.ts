/**
 * adminAccess.ts — whether the caller may use the Admin page (#608).
 *
 * Admin access is the broker's `admin` permission, granted in policy.yaml and
 * listed by GET /v1/permissions like every other capability; a PAT narrowed
 * without it is not an admin. The broker checks it again on every
 * /v1/admin/* request, so this only decides what the portal shows.
 */
import type { PermissionGrant } from './api';

export const ADMIN_PERMISSION = 'admin';

export function isAdmin(grants: readonly PermissionGrant[]): boolean {
  return grants.some((g) => g.permission === ADMIN_PERMISSION);
}

/**
 * Unhide the sidebar entries tagged `data-af-admin-nav` when *grants* include
 * admin. Base.astro renders them hidden: this is a static build with no
 * per-request auth state.
 */
export function revealAdminNav(root: ParentNode, grants: readonly PermissionGrant[]): void {
  if (!isAdmin(grants)) return;
  root.querySelectorAll<HTMLElement>('[data-af-admin-nav]').forEach((el) => {
    el.hidden = false;
  });
}
