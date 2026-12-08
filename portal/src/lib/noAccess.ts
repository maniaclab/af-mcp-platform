/**
 * noAccess.ts — what the layout does for a signed-in user the broker refuses
 * as `not_a_platform_member` (issue #676): show one no-access screen in place
 * of the page, and keep the sign-out control reachable. The identity shown
 * comes from the OIDC ID token, not GET /v1/identities, which answers that
 * user 403 like every other route.
 */
import type { User } from 'oidc-client-ts';
import { createApp, h } from 'vue';
import NoAccessScreen from '../components/NoAccessScreen.vue';
import { clearIdentitiesCache, revokeAllCredentials } from './api';
import { isOidcConfigured, logout } from './auth';

/** The account the session belongs to, from the ID token's claims; null when it has neither. */
export function signedInLabel(user: User): string | null {
  const { email, preferred_username } = user.profile;
  return email || preferred_username || null;
}

/** Fill every `[data-af-identity]` slot in *root* with *label* and reveal its holder. */
export function setSignedInLabel(root: ParentNode, label: string): void {
  root.querySelectorAll<HTMLElement>('[data-af-identity]').forEach((el) => {
    el.textContent = label;
    const holder = el.closest<HTMLElement>('[data-af-user-holder]');
    if (holder) holder.hidden = false;
    else el.hidden = false;
  });
}

/**
 * Ends the local session and Keycloak's. *revoke* purges the user's minted
 * credentials first, best-effort: a failed revoke must not block sign-out.
 */
async function signOut(revoke: boolean): Promise<void> {
  if (revoke) {
    try {
      await revokeAllCredentials();
    } catch {
      // Best-effort purge.
    }
  }
  clearIdentitiesCache();
  await logout();
}

/**
 * Reveal and wire the `[data-af-signout]` button in *root* whenever OIDC is
 * configured. Independent of any broker call, so it works for a user whose
 * every request fails. Dev-bypass mode has no Keycloak session to end, so
 * the button stays hidden there.
 */
export async function revealSignOut(root: ParentNode): Promise<void> {
  if (!(await isOidcConfigured())) return;
  const button = root.querySelector<HTMLButtonElement>('[data-af-signout]');
  if (!button) return;
  button.hidden = false;
  const holder = button.closest<HTMLElement>('[data-af-user-holder]');
  if (holder) holder.hidden = false;
  button.addEventListener('click', () => void signOut(true));
}

/**
 * Hide the page's `[data-af-app-content]` in *root* and render the no-access
 * screen into `[data-af-no-access]`. Sign-out skips the credential purge,
 * which the broker would refuse with 403 again.
 */
export function showNoAccess(root: ParentNode, message: string, identity: string | null): void {
  const content = root.querySelector<HTMLElement>('[data-af-app-content]');
  const target = root.querySelector<HTMLElement>('[data-af-no-access]');
  if (!content || !target) return;
  content.hidden = true;
  target.hidden = false;
  createApp({
    render: () => h(NoAccessScreen, { message, identity, onSignOut: () => void signOut(false) }),
  }).mount(target);
}
