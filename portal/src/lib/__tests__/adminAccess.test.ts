/**
 * Admin access in the portal (#608): the broker's `admin` permission, read
 * from GET /v1/permissions like every other capability.
 */
import { describe, expect, it } from 'vitest';
import type { PermissionGrant } from '../api';
import { isAdmin, revealAdminNav } from '../adminAccess';

function grant(permission: string): PermissionGrant {
  return { permission, targets: [], action_types: ['state_change'] };
}

describe('isAdmin()', () => {
  it('is true only when the grants include admin', () => {
    expect(isAdmin([grant('read_data'), grant('admin')])).toBe(true);
    expect(isAdmin([grant('read_data'), grant('manage_feedback')])).toBe(false);
    expect(isAdmin([])).toBe(false);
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

  it('keeps the Admin entry hidden for anyone else', () => {
    const root = nav();
    revealAdminNav(root, [grant('read_data')]);
    expect(root.querySelector<HTMLElement>('[data-af-admin-nav]')!.hidden).toBe(true);
  });
});
