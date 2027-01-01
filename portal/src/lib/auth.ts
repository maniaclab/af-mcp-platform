/**
 * auth.ts — thin wrapper around oidc-client-ts's `UserManager` for the portal SPA.
 *
 * OIDC configuration (Keycloak issuer, portal client id, scope) is NOT baked
 * into the build. It's fetched at runtime from `/config.json`, a static file
 * the Helm chart renders from `portal.oidc.*` values into a ConfigMap and
 * mounts over the build's placeholder copy (see
 * `charts/af-mcp-platform/templates/configmap-portal-config.yaml` and the
 * checked-in `portal/public/config.json` dev stub). That keeps one built
 * portal image deployable against any realm/client/institution via values,
 * the same way the broker takes `KEYCLOAK_ISSUER` from an env var rather than
 * a build constant. If `oidc.issuer` or `oidc.clientId` come back empty — the
 * dev-without-ConfigMap case — every exported function below degrades to a
 * no-op/null instead of throwing, so `pixi run -e portal dev` still works
 * against a bypass-mode broker with no Keycloak in the loop at all.
 *
 * Token storage: sessionStorage, not localStorage — see #42 for the settled
 * decision. Tradeoff: a token stolen via XSS is scoped to the tab's lifetime
 * rather than surviving indefinitely across tabs/restarts, at the cost of
 * losing the session on tab close (a fresh, likely-silent SSO redirect fixes
 * that immediately). The portal's XSS surface is bounded — it renders only
 * build-time constants and Vue-escaped typed broker responses, under the CSP
 * in nginx.conf.template — which is why this tradeoff was judged acceptable
 * over the alternatives (localStorage widens the same-origin blast radius to
 * every tab indefinitely; an httpOnly cookie would require a backend session
 * layer we deliberately don't have).
 */
import { UserManager, WebStorageStateStore, type User } from 'oidc-client-ts';

import { DEFAULT_BRANDING, type BrandingConfig } from './branding';
import { supportContact, type SupportConfig, type SupportContact } from './supportContact';

interface RuntimeConfig {
  oidc: {
    issuer: string;
    clientId: string;
    scope: string;
    /** Optional static params forwarded to Keycloak's authorize endpoint on login() — e.g. `{ kc_idp_hint: "oidc" }` to skip Keycloak's own login page. Absent/empty by default. */
    extraAuthorizeParams?: Record<string, string>;
  };
  /** Optional -- absent in older ConfigMaps and the dev stub; getBranding() fills in DEFAULT_BRANDING for any missing/empty field. */
  branding?: Partial<BrandingConfig>;
  brokerOrigin: string;
  /** Optional -- which optional broker features this deployment runs, rendered by the chart from the same values the broker reads. Absent means off. */
  features?: { feedback?: boolean };
  /** Optional -- the facility's support contact (chart values `support.*`). Absent means unset. */
  support?: SupportConfig;
}

/** Custom OIDC state round-tripped through Keycloak so callback.astro knows where to send the user back. */
interface AuthState {
  returnUrl: string;
}

function redirectUri(): string {
  return `${window.location.origin}/callback`;
}

let configPromise: Promise<RuntimeConfig> | null = null;

function loadConfig(): Promise<RuntimeConfig> {
  if (!configPromise) {
    configPromise = fetch('/config.json').then((res) => {
      if (!res.ok) throw new Error(`GET /config.json failed: ${res.status}`);
      return res.json() as Promise<RuntimeConfig>;
    });
  }
  return configPromise;
}

let managerPromise: Promise<UserManager | null> | null = null;

/**
 * Lazily builds the `UserManager` from the runtime config. Returns null (and
 * warns once) if OIDC isn't configured or `/config.json` couldn't be loaded —
 * callers treat that the same as "no session, nothing to do" rather than as
 * an error.
 */
function getUserManager(): Promise<UserManager | null> {
  if (!managerPromise) {
    managerPromise = loadConfig()
      .then((cfg) => {
        if (!cfg.oidc.issuer || !cfg.oidc.clientId) {
          console.warn(
            '[auth] OIDC not configured (empty portal.oidc.issuer/clientId) — running in unauthenticated / dev-bypass mode.',
          );
          return null;
        }
        // sessionStorage backs both the User (userStore) and the in-flight
        // signin request state (stateStore — the PKCE code_verifier plus our
        // own AuthState). oidc-client-ts otherwise defaults stateStore to
        // localStorage, which would contradict the sessionStorage-only
        // decision above.
        const store = new WebStorageStateStore({ store: window.sessionStorage });
        return new UserManager({
          authority: cfg.oidc.issuer,
          client_id: cfg.oidc.clientId,
          scope: cfg.oidc.scope,
          redirect_uri: redirectUri(),
          post_logout_redirect_uri: `${window.location.origin}/`,
          response_type: 'code',
          userStore: store,
          stateStore: store,
          // Silent renew goes through the refresh_token grant (a plain
          // fetch() to the token endpoint) rather than a hidden iframe —
          // Keycloak's Standard flow issues a refresh token alongside the
          // access token, and oidc-client-ts's signinSilent() prefers it
          // automatically whenever one is present. That keeps the CSP down
          // to connect-src; no frame-src is needed. We call signinSilent()
          // explicitly (see renewAccessToken()) instead of enabling
          // automaticSilentRenew's background timer.
          automaticSilentRenew: false,
        });
      })
      .catch((err: unknown) => {
        console.warn('[auth] could not load /config.json — treating as unauthenticated.', err);
        return null;
      });
  }
  return managerPromise;
}

/**
 * Whether OIDC is configured at all (non-empty `oidc.issuer`/`clientId` in
 * `/config.json`). api.ts uses this to tell "no session in a configured
 * environment" (SessionExpiredError) apart from "no OIDC in the loop" (local
 * dev against a BROKER_DEV_INSECURE_PRINCIPAL bypass broker, which ignores
 * auth entirely and doesn't need a Bearer at all).
 */
export async function isOidcConfigured(): Promise<boolean> {
  return (await getUserManager()) !== null;
}

/**
 * Returns the broker's absolute origin (scheme + host, no trailing slash) —
 * `/config.json`'s `brokerOrigin`, falling back to the portal's own origin
 * when it's empty (mirrors the same-origin default api.ts's `API_BASE` uses)
 * or if `/config.json` couldn't be loaded at all. Used by TokensPage.vue to
 * build copy-paste CLI snippets that work outside the SPA, where a
 * relative `/v1` path wouldn't resolve to anything.
 */
export async function getBrokerOrigin(): Promise<string> {
  try {
    const cfg = await loadConfig();
    return cfg.brokerOrigin || window.location.origin;
  } catch {
    return window.location.origin;
  }
}

/**
 * Returns this deployment's branding (`/config.json`'s `branding`), with
 * DEFAULT_BRANDING filling in any field left empty/unset -- same
 * fallback convention as getBrokerOrigin. Never throws: a missing or
 * unreachable config.json resolves to DEFAULT_BRANDING outright, same as
 * every other config-derived helper here.
 */
export async function getBranding(): Promise<BrandingConfig> {
  try {
    const cfg = await loadConfig();
    return {
      shortName: cfg.branding?.shortName || DEFAULT_BRANDING.shortName,
      fullName: cfg.branding?.fullName || DEFAULT_BRANDING.fullName,
      facilityName: cfg.branding?.facilityName || DEFAULT_BRANDING.facilityName,
      facilityUrl: cfg.branding?.facilityUrl || DEFAULT_BRANDING.facilityUrl,
      accentColor: cfg.branding?.accentColor || DEFAULT_BRANDING.accentColor,
      accentColorDark: cfg.branding?.accentColorDark || DEFAULT_BRANDING.accentColorDark,
    };
  } catch {
    return DEFAULT_BRANDING;
  }
}

/**
 * Whether this deployment runs the feedback inbox (`/config.json`'s
 * `features.feedback`, rendered by the chart from `broker.feedback.enabled`).
 * Deployment configuration, not a property of the user: what the user may do
 * in the inbox comes from their permissions (GET /v1/permissions). Never
 * throws: a missing field or an unreachable config.json means off.
 */
export async function isFeedbackEnabled(): Promise<boolean> {
  try {
    const cfg = await loadConfig();
    return cfg.features?.feedback === true;
  } catch {
    return false;
  }
}

/**
 * Returns who a "Contact …" message names (`/config.json`'s `support`,
 * resolved by supportContact.ts). Never throws: a missing field or an
 * unreachable config.json resolves to the neutral fallback.
 */
export async function getSupportContact(): Promise<SupportContact> {
  try {
    const cfg = await loadConfig();
    return supportContact(cfg.support);
  } catch {
    return supportContact(undefined);
  }
}

/** Returns the current authenticated user, or null if there is none (or it's expired). */
export async function getUser(): Promise<User | null> {
  const manager = await getUserManager();
  if (!manager) return null;
  const user = await manager.getUser();
  return user && !user.expired ? user : null;
}

/**
 * Starts the Authorization Code + PKCE redirect to Keycloak. Stashes the
 * current path in the OIDC request's `state`, which round-trips through
 * Keycloak untouched and comes back on the `User` returned from
 * signinRedirectCallback() — that's how callback.astro knows where to send
 * the user after the exchange completes.
 *
 * Forwards `oidc.extraAuthorizeParams` from `/config.json` (if any) as
 * `extraQueryParams` — e.g. `kc_idp_hint` to skip Keycloak's own login page
 * in favor of a specific upstream IdP.
 */
export async function login(): Promise<void> {
  const manager = await getUserManager();
  if (!manager) {
    console.warn('[auth] login() called but OIDC is not configured — ignoring.');
    return;
  }
  const state: AuthState = { returnUrl: window.location.pathname + window.location.search };
  const extraAuthorizeParams = (await loadConfig()).oidc.extraAuthorizeParams;
  await manager.signinRedirect(
    extraAuthorizeParams && Object.keys(extraAuthorizeParams).length > 0
      ? { state, extraQueryParams: extraAuthorizeParams }
      : { state },
  );
}

/** Options for {@link startIdpLink}. */
export interface IdpLinkOptions {
  /** Keycloak IdP alias — the LINK_IDP request's `provider_id` param, e.g. "atlas-oidc". */
  providerAlias: string;
  /** Portal path to return to once the callback completes; defaults to the current path. */
  returnUrl?: string;
}

/**
 * Starts (or re-runs) Keycloak's account-linking flow for a single IdP via
 * `kc_action=LINK_IDP`, redirecting the top-level window to Keycloak. Used
 * both for the initial "Link account" action and the "Reconnect" action
 * (see IdentityLink.vue) — Keycloak (re)writes the federated_identity's
 * stored token on callback either way, so re-running this is exactly how a
 * stale/broken stored token gets refreshed in place.
 *
 * Shares signinRedirect() and PKCE with login() (same UserManager, same
 * AuthState shape), so callback.astro's handling is identical regardless of
 * which flow sent the user to Keycloak.
 */
export async function startIdpLink(opts: IdpLinkOptions): Promise<void> {
  const manager = await getUserManager();
  if (!manager) {
    console.warn('[auth] startIdpLink() called but OIDC is not configured — ignoring.');
    return;
  }
  const state: AuthState = {
    returnUrl: opts.returnUrl ?? window.location.pathname + window.location.search,
  };
  await manager.signinRedirect({
    state,
    extraQueryParams: {
      kc_action: 'LINK_IDP',
      provider_id: opts.providerAlias,
      // LINK_IDP needs a fresh auth_time. `prompt=login` triggers an
      // atlas-auth /authorize loop (atlas-auth re-enters its own /authorize
      // with prompt=login attached instead of returning to Keycloak).
      // `max_age` is a soft freshness bound: if the Keycloak session's
      // auth_time is within this many seconds, Keycloak accepts without
      // forcing a re-auth prompt. 600s covers any normal linking session
      // without provoking the loop.
      max_age: '600',
    },
  });
}

/** Clears the local session and redirects to Keycloak's end-session endpoint. */
export async function logout(): Promise<void> {
  const manager = await getUserManager();
  if (!manager) {
    console.warn('[auth] logout() called but OIDC is not configured — ignoring.');
    return;
  }
  await manager.signoutRedirect();
}

/**
 * Forces a silent-renew attempt via the refresh_token grant, regardless of
 * whether the locally cached token looks expired yet. Used both by
 * getAccessToken() (for the ordinary expired-token case) and by api.ts on an
 * unexpected 401 (e.g. the broker rejected a token that looked unexpired
 * locally — clock skew, revocation). Returns the refreshed access token, or
 * null if renewal failed (no refresh token, revoked, network error, or OIDC
 * not configured).
 */
export async function renewAccessToken(): Promise<string | null> {
  const manager = await getUserManager();
  if (!manager) return null;
  try {
    const user = await manager.signinSilent();
    return user?.access_token ?? null;
  } catch {
    return null;
  }
}

/**
 * Returns the current access token, transparently renewing it if expired.
 * Returns null if there's no session to renew (never logged in, renewal
 * failed, or OIDC not configured).
 */
export async function getAccessToken(): Promise<string | null> {
  const manager = await getUserManager();
  if (!manager) return null;
  const user = await manager.getUser();
  if (!user) return null;
  if (!user.expired) return user.access_token;
  return renewAccessToken();
}

/** Where the callback lands when there is no usable return path. */
const DEFAULT_RETURN_PATH = '/overview/';

/**
 * Returns *raw* as a path on the portal's own origin, or DEFAULT_RETURN_PATH
 * when it is anything else. The return path round-trips through Keycloak in
 * the OIDC `state`, so callback.astro must not follow it blindly: only a
 * path that starts with a single `/` is kept. A backslash or a control
 * character is refused outright, since browsers read `/\host` as `//host`
 * and strip tabs and newlines before parsing (`/\t/host`); the final origin
 * check catches any other form that would leave the portal.
 */
export function safeReturnPath(raw: unknown): string {
  if (typeof raw !== 'string' || !raw.startsWith('/') || raw.startsWith('//')) {
    return DEFAULT_RETURN_PATH;
  }
  // The control-character range is the point of this check (see above).
  // eslint-disable-next-line no-control-regex
  if (raw.includes('\\') || /[\u0000-\u001f\u007f]/.test(raw)) return DEFAULT_RETURN_PATH;
  const url = new URL(raw, window.location.origin);
  if (url.origin !== window.location.origin) return DEFAULT_RETURN_PATH;
  return url.pathname + url.search + url.hash;
}

/**
 * Completes the Authorization Code exchange after Keycloak redirects back to
 * /callback. Returns the return path stashed by login(), checked by
 * safeReturnPath(), defaulting to '/overview/' (the authenticated dashboard,
 * not the public '/' landing page, which never triggers a login) for a
 * callback reached some other way (e.g. a stale bookmark).
 */
export async function handleCallback(): Promise<string> {
  const manager = await getUserManager();
  if (!manager) {
    throw new Error('OIDC is not configured');
  }
  const user = await manager.signinRedirectCallback();
  const state = user.state as AuthState | undefined;
  return safeReturnPath(state?.returnUrl);
}
