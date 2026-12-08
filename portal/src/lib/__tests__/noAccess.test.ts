/**
 * Tests for noAccess.ts — the layout's handling of a signed-in user the
 * broker refuses as `not_a_platform_member`, and the sign-out control that
 * must stay reachable for that user (issue #676).
 */
import type { User } from 'oidc-client-ts';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../auth', () => ({
  getSupportContact: vi.fn().mockResolvedValue({ text: 'AF support' }),
  isOidcConfigured: vi.fn(),
  logout: vi.fn(),
}));
vi.mock('../api', () => ({
  clearIdentitiesCache: vi.fn(),
  revokeAllCredentials: vi.fn(),
}));

import { clearIdentitiesCache, revokeAllCredentials } from '../api';
import { isOidcConfigured, logout } from '../auth';
import { revealSignOut, setSignedInLabel, showNoAccess, signedInLabel } from '../noAccess';

function userWith(profile: Record<string, unknown>): User {
  return { profile } as unknown as User;
}

function layout(): HTMLElement {
  const root = document.createElement('div');
  root.innerHTML = `
    <div data-af-user-holder hidden>
      <span data-af-identity hidden></span>
      <button data-af-signout hidden>Sign out</button>
    </div>
    <div data-af-app-content>app</div>
    <div data-af-no-access hidden></div>`;
  return root;
}

const tick = () => new Promise((resolve) => setTimeout(resolve));

beforeEach(() => {
  vi.mocked(isOidcConfigured).mockReset().mockResolvedValue(true);
  vi.mocked(logout).mockReset();
  vi.mocked(clearIdentitiesCache).mockReset();
  vi.mocked(revokeAllCredentials).mockReset().mockResolvedValue(undefined);
});

describe('signedInLabel()', () => {
  it('prefers the email claim, then preferred_username', () => {
    expect(signedInLabel(userWith({ email: 'a@example.org', preferred_username: 'a' }))).toBe(
      'a@example.org',
    );
    expect(signedInLabel(userWith({ preferred_username: 'a' }))).toBe('a');
  });

  it('is null when the token carries neither claim', () => {
    expect(signedInLabel(userWith({ sub: 'x' }))).toBeNull();
  });
});

describe('setSignedInLabel()', () => {
  it('fills the identity slot and reveals its holder', () => {
    const root = layout();
    setSignedInLabel(root, 'a@example.org');

    expect(root.querySelector('[data-af-identity]')!.textContent).toBe('a@example.org');
    expect(root.querySelector<HTMLElement>('[data-af-user-holder]')!.hidden).toBe(false);
  });
});

describe('revealSignOut()', () => {
  it('reveals the holder and button when OIDC is configured', async () => {
    const root = layout();
    await revealSignOut(root);

    expect(root.querySelector<HTMLElement>('[data-af-user-holder]')!.hidden).toBe(false);
    expect(root.querySelector<HTMLElement>('[data-af-signout]')!.hidden).toBe(false);
  });

  it('leaves it hidden when OIDC is not configured', async () => {
    vi.mocked(isOidcConfigured).mockResolvedValue(false);
    const root = layout();
    await revealSignOut(root);

    expect(root.querySelector<HTMLElement>('[data-af-signout]')!.hidden).toBe(true);
  });

  it('revokes credentials best-effort, then ends the session', async () => {
    vi.mocked(revokeAllCredentials).mockRejectedValue(new Error('403'));
    const root = layout();
    await revealSignOut(root);

    root.querySelector<HTMLElement>('[data-af-signout]')!.click();
    await tick();

    expect(clearIdentitiesCache).toHaveBeenCalled();
    expect(logout).toHaveBeenCalledOnce();
  });
});

describe('showNoAccess()', () => {
  it('replaces the app content with the screen: message, identity, sign out', async () => {
    const root = layout();
    showNoAccess(root, "You don't have access to this platform.", 'alice@example.org');
    await tick();

    expect(root.querySelector<HTMLElement>('[data-af-app-content]')!.hidden).toBe(true);
    const screen = root.querySelector<HTMLElement>('[data-af-no-access]')!;
    expect(screen.hidden).toBe(false);
    expect(screen.textContent).toContain("You don't have access to this platform.");
    expect(screen.textContent).toContain('alice@example.org');
  });

  it('signs out without calling the broker, which would answer 403 again', async () => {
    const root = layout();
    showNoAccess(root, 'm', null);
    await tick();

    root.querySelector<HTMLElement>('[data-af-no-access] button')!.click();
    await tick();

    expect(revokeAllCredentials).not.toHaveBeenCalled();
    expect(clearIdentitiesCache).toHaveBeenCalled();
    expect(logout).toHaveBeenCalledOnce();
  });
});
