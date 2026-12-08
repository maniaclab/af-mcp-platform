/**
 * Admin access in the portal (#608, #546): the broker's `admin` permission
 * and its platform permissions, read from GET /v1/permissions like every
 * other capability.
 */
import { describe, expect, it } from 'vitest';
import type { PermissionGrant } from '../api';
import { hasAdminAccess, hasPermission, revealAdminNav } from '../adminAccess';

function grant(permission: string): PermissionGrant {
  return { permission, targets: [], action_types: ['state_change'] };
}

describe('hasPermission()', () => {
  it('is true only for a permission the grants list', () => {
    expect(hasPermission([grant('platform:usage:read')], 'platform:usage:read')).toBe(true);
    expect(hasPermission([grant('platform:usage:read')], 'platform:users:read')).toBe(false);
    expect(hasPermission([], 'admin')).toBe(false);
  });
});

describe('hasAdminAccess()', () => {
  it('is true for admin or any single platform permission', () => {
    expect(hasAdminAccess([grant('read_data'), grant('admin')])).toBe(true);
    expect(hasAdminAccess([grant('platform:diagnostics:read')])).toBe(true);
  });

  it('is false without either', () => {
    expect(hasAdminAccess([grant('read_data'), grant('manage_feedback')])).toBe(false);
    expect(hasAdminAccess([])).toBe(false);
  });
});

describe('revealAdminNav()', () => {
  function nav(): HTMLElement {
    const root = document.createElement('nav');
    root.innerHTML = '<li data-af-admin-nav hidden>Admin</li><li hidden>Other</li>';
    return root;
  }

  it('unhides the Admin entry for an admin and leaves everything else alone', () => {
    const root = nav();
    revealAdminNav(root, [grant('admin')]);
    const [admin, other] = root.querySelectorAll('li');
    expect(admin.hidden).toBe(false);
    expect(other.hidden).toBe(true);
  });

  it('unhides the Admin entry for a holder of one platform permission', () => {
    const root = nav();
    revealAdminNav(root, [grant('platform:usage:read')]);
    expect(root.querySelector<HTMLElement>('[data-af-admin-nav]')!.hidden).toBe(false);
  });

  it('keeps the Admin entry hidden for anyone else', () => {
    const root = nav();
    revealAdminNav(root, [grant('read_data')]);
    expect(root.querySelector<HTMLElement>('[data-af-admin-nav]')!.hidden).toBe(true);
  });
});
