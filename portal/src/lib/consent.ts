/**
 * consent.ts — the starting state of the /authorize consent form
 * (AuthorizePage.vue), and the navigation back to the MCP client.
 *
 * A first approval starts with every permission the user holds checked and
 * the broker's default expiry; a repeat starts from the stored approval. The
 * user still sees and submits the form either way: nothing here submits it.
 */
import type { OAuthConsentRequest } from './api';

/** Expiry lengths, in days, the selector offers when the maximum allows them. */
const STANDARD_EXPIRY_DAYS = [7, 30, 90, 365];

/** The permissions checked when the form opens. */
export function initialSelection(request: OAuthConsentRequest): Set<string> {
  const held = request.available_permissions.map((g) => g.permission);
  const previous = request.previous_approval;
  if (!previous) return new Set(held);
  // A permission the user no longer holds cannot be granted again; the
  // broker would refuse the whole approval over it.
  return new Set(held.filter((p) => previous.permissions.includes(p)));
}

/** The expiry, in days, selected when the form opens. */
export function initialExpiry(request: OAuthConsentRequest): number {
  const previous = request.previous_approval;
  if (!previous) return request.default_expires_in_days;
  return Math.min(previous.expires_in_days, request.max_expires_in_days);
}

/**
 * The expiry lengths the selector offers, ascending: the standard lengths up
 * to *maxDays*, plus *maxDays*, *defaultDays* and *selectedDays*, each kept
 * only when it lies between one day and *maxDays*.
 */
export function expiryChoices(
  defaultDays: number,
  maxDays: number,
  selectedDays?: number,
): number[] {
  const candidates = [...STANDARD_EXPIRY_DAYS, maxDays, defaultDays];
  if (selectedDays !== undefined) candidates.push(selectedDays);
  return [...new Set(candidates)].filter((d) => d >= 1 && d <= maxDays).sort((a, b) => a - b);
}

/**
 * Leaves the portal for *url*, the redirect the broker returned after it
 * checked it against the client's registered redirect URIs. A full
 * navigation, since the MCP client is listening on another origin.
 */
export function leaveForClient(url: string): void {
  window.location.assign(url);
}
