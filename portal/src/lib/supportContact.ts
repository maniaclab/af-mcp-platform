/**
 * supportContact.ts — who a "Contact …" message names, from `/config.json`'s
 * `support` block (chart values `support.name`/`support.url`, issue #556).
 *
 * Worded like the broker's `Settings.support_contact`
 * (broker/src/af_mcp_broker/config.py), which names the same contact in its
 * error messages: the name, else the URL, else SUPPORT_CONTACT_FALLBACK.
 * The portal shows the URL as the link target rather than in parentheses.
 */

/** The `support` block of `/config.json`. Empty strings mean unset. */
export interface SupportConfig {
  name?: string;
  url?: string;
}

/** What SupportContact.vue renders: *text*, linked to *href* when there is one. */
export interface SupportContact {
  text: string;
  href?: string;
}

/** Who a message names when the deployment sets no contact; the broker's wording. */
export const SUPPORT_CONTACT_FALLBACK = "your facility's administrators";

// The chart schema's and the broker's rule for support.url. Checked again
// here so a hand-edited config.json never puts a `javascript:` URL in a link.
const SUPPORT_URL = /^(https:\/\/|mailto:)\S+$/;

/** Resolves *config* into the text and optional link target a message names. */
export function supportContact(config: SupportConfig | undefined): SupportContact {
  const name = config?.name ?? '';
  const url = config?.url && SUPPORT_URL.test(config.url) ? config.url : '';
  const text = name || url || SUPPORT_CONTACT_FALLBACK;
  return url ? { text, href: url } : { text };
}
