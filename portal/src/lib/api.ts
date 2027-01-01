/**
 * api.ts — typed broker API client.
 *
 * Auth model: the portal is its own OAuth public client (see ../lib/auth) and
 * sends its own `aud=mcp-gateway` Bearer on every request — the broker
 * validates it directly, the same way it validates any other caller's token.
 * There's no cookie in this path — `/v1` and `/mcp` carry no gate of their
 * own on either host (see #42).
 *
 * On a 401, we attempt one silent renew (refresh_token grant) and retry the
 * request once before giving up. If that still 401s, or there was no session
 * to renew in the first place, callers get a SessionExpiredError and should
 * surface a "reload to re-authenticate" prompt rather than treating it as a
 * hard error — reloading re-runs Base.astro's OIDC check.
 *
 * Local dev exception: when OIDC isn't configured at all (see ../lib/auth),
 * requests go out with no Authorization header rather than failing fast —
 * that's the `pixi run -e portal dev` + `pixi run -e bypass broker` combo,
 * where BROKER_DEV_INSECURE_PRINCIPAL supplies the principal server-side and
 * the broker doesn't check for a Bearer at all.
 *
 * The one deliberate exception to all of the above: fetchMaintenanceStatus()
 * calls a bare fetch() with no Authorization header at all, because GET
 * /v1/admin/maintenance itself requires no authentication (it has to stay
 * reachable for a visitor maintenance mode is currently blocking on every
 * other route). Don't copy that shape for a new endpoint without checking —
 * it's a special case earned by the broker's own no-auth contract on that
 * one route, not a template for "public-ish" endpoints in general.
 */
import { getAccessToken, isOidcConfigured, renewAccessToken } from './auth';
import {
  relinkAction,
  rejectedIdentityNoun,
  summarizeServices,
  unlinkedAction,
} from './serviceStatus';
import type { StatusCta } from './serviceStatus';
import { soonestExpiringToken, tokenStatus } from './tokenDisplay';

// PUBLIC_BROKER_URL MUST include the `/v1` suffix when overridden
// (e.g. https://mcp.example.org/v1). It replaces the base wholesale, so a
// value without `/v1` would silently drop the API prefix. Default is the
// same-origin `/v1` path.
const API_BASE = (import.meta.env.PUBLIC_BROKER_URL ?? '/v1') as string;

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

export class APIError extends Error {
  constructor(
    public readonly status: number,
    public readonly statusText: string,
    public readonly body: string,
  ) {
    super(`${status} ${statusText}: ${body}`);
    this.name = 'APIError';
  }
}

/** Thrown when there's no valid (or renewable) OIDC session to authenticate a request with. */
export class SessionExpiredError extends Error {
  constructor() {
    super('Session expired');
    this.name = 'SessionExpiredError';
  }
}

/**
 * Thrown when a 401 means "your account isn't authorized for this
 * platform" (the broker's identity.py::TokenAudienceError, carrying a
 * `detail.error === "insufficient_scope"` body) rather than a stale
 * session. Distinct from SessionExpiredError because reload/re-auth can't
 * fix it — it's permanent until an administrator grants the missing token
 * audience (see docs/auth.md's "cascading failure" section). `requestId`
 * is the id to quote when contacting them, the same convention
 * `serviceStatus.ts` already uses for `permission_required`.
 */
export class AccessDeniedError extends Error {
  constructor(
    message: string,
    public readonly requestId: string | null,
  ) {
    super(message);
    this.name = 'AccessDeniedError';
  }
}

/**
 * Every SessionExpiredError, from whichever call site below, invalidates the
 * identities cache — a session expiring means the next fetchIdentities()
 * must go back to the broker rather than serve stale cached data through a
 * dead session.
 */
function throwSessionExpired(): never {
  clearIdentitiesCache();
  throw new SessionExpiredError();
}

/**
 * Called with a final, still-401 *res* that authFetch is about to give up
 * on — distinguishes AccessDeniedError from a plain stale session by
 * reading the body once. Any shape other than the broker's structured
 * `insufficient_scope` detail (including an unparseable/empty body, the
 * common case for an actually expired token) falls through to the existing
 * SessionExpiredError handling — no behavior change for genuine expiry.
 */
async function throwForUnauthorized(res: Response): Promise<never> {
  const body: { detail?: unknown } | null = await res.json().catch(() => null);
  const detail = body?.detail;
  if (
    detail &&
    typeof detail === 'object' &&
    (detail as { error?: unknown }).error === 'insufficient_scope'
  ) {
    const { message, request_id } = detail as { message: string; request_id?: string };
    throw new AccessDeniedError(message, request_id ?? null);
  }
  throwSessionExpired();
}

/**
 * Called with a 403 *res*: throws AccessDeniedError when the broker says the
 * signed-in user is not a member of the platform (identity.py's
 * `not_a_platform_member` detail, naming the groups to ask to join), which
 * every route would answer the same way. Any other 403 (an admin-only route,
 * say) is left for the caller's own status handling, so the body is read
 * from a clone.
 */
async function throwIfNotPlatformMember(res: Response): Promise<void> {
  const body: { detail?: unknown } | null = await res
    .clone()
    .json()
    .catch(() => null);
  const detail = body?.detail;
  if (
    detail &&
    typeof detail === 'object' &&
    (detail as { error?: unknown }).error === 'not_a_platform_member'
  ) {
    throw new AccessDeniedError((detail as { message: string }).message, null);
  }
}

/**
 * Bearer-authenticated fetch against an absolute *url* — the silent-renew-
 * on-401 logic shared by `apiFetch` (broker `/v1` paths, relative to
 * `API_BASE`) and `fetchOAuth21AuthorizeUrl` (an absolute `link_url` handed
 * back by GET /v1/identities, which it checks is on `API_BASE`'s origin
 * first). Callers still own status-code handling (`!res.ok`, `204`,
 * `.json()`) — this only owns getting a validly-Bearer'd `Response`.
 */
async function authFetch(url: string, init?: RequestInit): Promise<Response> {
  const token = await getAccessToken();
  if (!token && (await isOidcConfigured())) {
    // OIDC is configured but there's no session (or renewal already failed
    // inside getAccessToken) — skip the round trip, it would just 401.
    throwSessionExpired();
  }

  const doFetch = (bearer: string | null) =>
    fetch(url, {
      ...init,
      headers: {
        'Content-Type': 'application/json',
        ...(init?.headers ?? {}),
        ...(bearer ? { Authorization: `Bearer ${bearer}` } : {}),
      },
    });

  let res = await doFetch(token);
  if (res.status === 401 && (await isOidcConfigured())) {
    // The broker rejected a token that looked unexpired locally (clock skew,
    // server-side revocation) — try one silent renew before giving up.
    const renewed = await renewAccessToken();
    if (renewed) {
      res = await doFetch(renewed);
    }
    if (res.status === 401) {
      await throwForUnauthorized(res);
    }
  }
  if (res.status === 403) {
    await throwIfNotPlatformMember(res);
  }
  return res;
}

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await authFetch(`${API_BASE}${path}`, init);
  if (!res.ok) {
    const body = await res.text().catch(() => '');
    throw new APIError(res.status, res.statusText, body);
  }
  // 204 No Content — return undefined cast to T
  if (res.status === 204) return undefined as unknown as T;
  return res.json() as Promise<T>;
}

// ---------------------------------------------------------------------------
// Identities — GET /v1/identities
// ---------------------------------------------------------------------------

/** "keycloak-brokered" — Keycloak's stored-broker-token pattern; "oauth21-direct"
 * — the broker acting as a direct OAuth 2.1 client. The portal never needs
 * to branch display logic on this — it's carried through mainly so
 * IdentityLink.vue knows which linking mechanism `link_url` belongs to.
 * "x509" is the synthetic grid-certificate entry the broker appends when any
 * backend authenticates with a VOMS proxy (see api/identities.py); it links
 * via `link_mechanism: "passphrase"` below, never a `link_url`. "krb5-token"
 * is the synthetic Kerberos-ticket entry the broker appends when any backend
 * authenticates with a krb5 ticket; it links via `link_mechanism:
 * "credential"` below, never a `link_url`. "servicex-token" is the synthetic
 * ServiceX-access-token entry the broker appends when any backend
 * authenticates via ServiceXProvider; it links via `link_mechanism:
 * "servicex-token"` below (ServiceXIdentityCard.vue), never a `link_url`. */
export type ProviderType =
  'keycloak-brokered' | 'oauth21-direct' | 'krb5-token' | 'x509' | 'servicex-token';

/** How a linking flow starts: "redirect" — a browser navigation (the
 * keycloak-brokered client-side flow or an oauth21-direct `link_url`);
 * "passphrase" — an in-portal form that POSTs the user's Globus passphrase
 * to /v1/x509/proxy (X509IdentityCard.vue); "credential" — an in-portal form
 * that POSTs the user's username/password to /v1/krb5/ticket; "servicex-token"
 * — an in-portal form that POSTs a single ServiceX personal refresh token to
 * /v1/servicex/link, plus an optional external_login_url link-out
 * (ServiceXIdentityCard.vue) — kept distinct from "passphrase" since neither
 * X509IdentityCard's Globus/VOMS-specific copy nor its proxy-expiry/
 * custody-mode concept applies here, and this mechanism carries a field
 * (external_login_url) x509 doesn't have; "none" — no linking step exists
 * (broker-authoritative AF-native entries). */
export type LinkMechanism = 'redirect' | 'passphrase' | 'credential' | 'servicex-token' | 'none';

export interface IdentityProvider {
  /** Portal-facing stable identifier (e.g. "atlas-iam", or an OAuth 2.1 provider's alias). */
  id: string;
  type: ProviderType;
  display_name: string;
  /** Human-readable description of what linking this provider enables. */
  enables: string;
  linked: boolean;
  /** True when a credential is stored but a backend rejected it, so `linked` is
   * false although the user did link: they need to re-link. Only an
   * "oauth21-direct" entry can set it; absent reads as false. */
  rejected?: boolean;
  /** True when a credential is stored but ran out with nothing to renew it, so
   * `linked` is false although the user did link: they need to re-link. Absent
   * reads as false. */
  expired?: boolean;
  /** URL to navigate the browser to in order to link this provider, or null if linking isn't possible right now. */
  link_url: string | null;
  link_mechanism: LinkMechanism;
  /** Expiry (ISO-8601) of the caller's x509/VOMS proxy — only ever set on an
   * "x509" entry, and null there too when no valid proxy is stored. */
  proxy_expires_at?: string | null;
  /** Custody mode of an x509 entry's link: "auto-renew" — the passphrase is
   * stored in the AF vault and proxies re-mint hands-free; "until-expiry" —
   * only the proxy is stored (the user declined passphrase custody), so the
   * link lasts exactly as long as proxy_expires_at. Null when not linked and on
   * every non-x509 entry. */
  x509_link_mode?: 'auto-renew' | 'until-expiry' | null;
  /** True only for a "krb5-token" entry with a durably linked keytab —
   * tickets remint hands-free indefinitely. Distinct from `linked`, which
   * krb5-token also reports for nothing more than a live cached or
   * still-renewable ticket with no keytab (a link that lasts only until the
   * ticket's own renew_until). False on every other entry. */
  krb5_has_keytab?: boolean;
  /** True when Keycloak's stored-broker-token endpoint last answered 403 —
   * the caller's own access token lacks the `read-token` client role,
   * distinct from an ordinary not-yet-linked `linked: false`. Only ever
   * set on a "keycloak-brokered" entry. */
  link_permission_denied?: boolean;
  /** Only ever set on a "servicex-token" entry: the URL
   * ServiceXIdentityCard.vue's "Get your ServiceX token" button links out
   * to (operator-configured, e.g. "https://servicex.example.org/api-token").
   * Null/absent hides the button. */
  external_login_url?: string | null;
}

export interface IdentitiesResponse {
  subject: string;
  email: string;
  unixname: string | null;
  uid: number | null;
  gid: number | null;
  groups: string[];
  providers: IdentityProvider[];
}

// Identity data (providers[].linked) changes only when the user completes a
// linking flow, so every portal page load hitting the broker for it is
// wasted work — Base.astro's inline script calls fetchIdentities() on every
// page to populate the nav's username display. sessionStorage-cache it with
// a short TTL: long enough to cover a typical rapid-nav session, short
// enough not to go stale if something changes the identity out from under a
// lingering tab. Explicit invalidation (see clearIdentitiesCache()) handles
// the cases that actually change this data: a session expiring, a
// keycloak-brokered LINK_IDP callback completing (callback.astro), and an
// oauth21-direct linking flow's callback landing back on the Identities page
// with a `?linked=<id>` query param (see IdentitiesPage.vue).
const IDENTITIES_CACHE_KEY = 'af-portal.identities';
const IDENTITIES_CACHE_TTL_MS = 5 * 60 * 1000;

interface CachedIdentities {
  data: IdentitiesResponse;
  expiresAt: number;
}

function readIdentitiesCache(): IdentitiesResponse | null {
  const raw = window.sessionStorage.getItem(IDENTITIES_CACHE_KEY);
  if (!raw) return null;
  let cached: CachedIdentities;
  try {
    cached = JSON.parse(raw) as CachedIdentities;
  } catch {
    // Corrupt entry (shouldn't happen since we're the only writer) — treat
    // as a miss rather than throwing.
    return null;
  }
  if (cached.expiresAt <= Date.now()) return null;
  return cached.data;
}

function writeIdentitiesCache(data: IdentitiesResponse): void {
  const cached: CachedIdentities = { data, expiresAt: Date.now() + IDENTITIES_CACHE_TTL_MS };
  window.sessionStorage.setItem(IDENTITIES_CACHE_KEY, JSON.stringify(cached));
}

/**
 * Invalidates the identities cache. Called on SessionExpiredError (see
 * throwSessionExpired()) and by callback.astro once a LINK_IDP callback
 * completes, so the next fetchIdentities() reflects the newly-linked
 * provider instead of serving the pre-link snapshot for up to the full TTL.
 */
export function clearIdentitiesCache(): void {
  window.sessionStorage.removeItem(IDENTITIES_CACHE_KEY);
}

export async function fetchIdentities(): Promise<IdentitiesResponse> {
  const cached = readIdentitiesCache();
  if (cached) return Promise.resolve(cached);

  const data = await apiFetch<IdentitiesResponse>('/identities');
  writeIdentitiesCache(data);
  return data;
}

// NOTE on linking mechanisms: a "keycloak-brokered" provider always carries
// `link_url: null` (issue #66 PR4) — IdentityLink.vue calls
// startIdpLink({ providerAlias: entry.id, ... }) directly using the
// provider's own `id`, which the broker guarantees equals its configured
// alias, so there's no URL to build or parse for these. Keycloak's
// `kc_action=LINK_IDP` callback lands on /callback, which only completes via
// oidc-client-ts's own locally-stored PKCE/state — a bare top-level
// navigation can't complete that handshake, which is why this provider type
// always goes through the client-side flow rather than a `link_url`
// navigation. An "oauth21-direct" provider carries a full `link_url` (the
// broker's own /v1/oauth/authorize/{alias}) — but a plain top-level
// navigation to it can't carry the SPA's Bearer either (browsers don't
// attach JS-held Authorization headers to top-level navigations), so
// IdentityLink.vue calls fetchOAuth21AuthorizeUrl() first and navigates to
// the `authorize_url` it returns instead of navigating to `link_url`
// directly. DELETE /v1/identities/link/{provider} returns 204 for an
// "oauth21-direct" alias (see unlinkIdentity() below) but still 501 for a
// "keycloak-brokered" one — Keycloak admin API unlink is out of scope
// (issue #86) — so IdentityLink.vue only surfaces the unlink action for
// "oauth21-direct" providers.

/**
 * Fetches the backend authorization server's authorize URL for an
 * "oauth21-direct" provider's `link_url`, using the SPA's own Bearer.
 *
 * `link_url` points at the broker's own `/v1/oauth/authorize/{alias}`
 * (content-negotiated — see api/oauth21.py::authorize): requesting it with
 * `Accept: application/json` gets back `{ authorize_url }` plus a
 * `Set-Cookie` for the linking flow's nonce, instead of the 302 a bare
 * browser navigation would receive. The caller is responsible for the actual
 * `window.location.href = authorize_url` navigation — this only performs
 * the Bearer'd fetch a top-level navigation couldn't.
 */
export async function fetchOAuth21AuthorizeUrl(linkUrl: string): Promise<string> {
  // link_url is server-supplied and absolute, so check its origin before the
  // Bearer goes with it: only the broker the portal already calls
  // (`API_BASE`, resolved against the page) may receive the token.
  const brokerOrigin = new URL(API_BASE, window.location.href).origin;
  if (new URL(linkUrl, window.location.href).origin !== brokerOrigin) {
    throw new Error(
      `Link URL is not on the broker's origin (${brokerOrigin}); refusing to send it.`,
    );
  }
  const res = await authFetch(linkUrl, { headers: { Accept: 'application/json' } });
  if (!res.ok) {
    const body = await res.text().catch(() => '');
    throw new APIError(res.status, res.statusText, body);
  }
  const data = (await res.json()) as { authorize_url: string };
  return data.authorize_url;
}

/**
 * Revokes a stored "oauth21-direct" identity token — DELETE
 * /v1/identities/link/{provider} (see api/identities.py::unlink_identity).
 * Returns 204 on success; still 501 for a "keycloak-brokered" provider,
 * which IdentityLink.vue never calls this for (see the linking-mechanisms
 * note above).
 */
export async function unlinkIdentity(provider: string): Promise<void> {
  return apiFetch<void>(`/identities/link/${encodeURIComponent(provider)}`, {
    method: 'DELETE',
  });
}

// ---------------------------------------------------------------------------
// Catalog — GET /v1/catalog (one entry per MCP server)
// ---------------------------------------------------------------------------

export type ActionType = 'read' | 'state_change';

export type AuthType = 'bearer' | 'x509' | 'none';

/** One tool as the caller would see it through /mcp: the (namespace-applied)
 * name, its description, and the same read/state_change resolution real
 * enforcement uses. Never the full input schema -- the payload stays light.
 * Returned by GET /v1/catalog/{service}/tools (fetchServerTools below). */
export interface CatalogTool {
  name: string;
  description: string;
  action_type: ActionType;
  /** The exact permission this tool requires -- can vary per tool within
   * one service (services.yaml's dict-form required_permission), which is
   * why it isn't just CatalogServer.permission for every tool. "__none__"
   * means no specific permission is required (open to any authenticated
   * caller, or credential-gated only). */
  permission: string;
}

/** Per-caller availability (issue #123) -- see broker/src/af_mcp_broker/
 * api/permissions.py's _service_status. Every registered service is
 * listed, even one the caller can't currently use; status/status_detail say
 * why instead of a silent omission. */
export type ServiceStatus =
  'available' | 'link_required' | 'permission_required' | 'unavailable' | 'misconfigured';

/** Why a "link_required" service needs a link: "not_linked" -- the caller
 * never linked the identity; "rejected" -- it is linked, but the backend
 * rejected the stored credential; "expired" -- it is linked, but the
 * credential ran out with nothing to renew it; "session_required" -- the caller's
 * personal access token cannot check the link (never sent to the portal,
 * whose /v1 calls carry a Keycloak JWT). Null for every other status. */
export type LinkState = 'not_linked' | 'rejected' | 'expired' | 'session_required';

export interface CatalogServer {
  name: string;
  display_name: string;
  description: string;
  /** "__none__" for open access; a real permission name when every tool of
   * this service requires the same one; null when a dict-form
   * required_permission requires *different* permissions per tool -- there
   * is no single representative value, see each tool's own `permission` in
   * GET /v1/catalog/{service}/tools instead. */
  permission: string | null;
  auth_type: AuthType;
  action_type: ActionType;
  /** The identity_providers alias (or synthetic "x509" alias) that services
   * this server's credential, or null when auth_type is "none". */
  credential_provider: string | null;
  status: ServiceStatus;
  /** Short, human, internals-free sentence -- never a URL or upstream error. */
  status_detail: string;
  /** Set only for admin-actionable statuses (permission_required,
   * misconfigured) -- quote it in a ticket so an admin can grep the audit
   * log. Null otherwise. */
  request_id: string | null;
  /** Why a link is required -- set only when `status` is "link_required".
   * The broker always sends it; there is deliberately no fallback for one
   * that omits it. */
  link_state: LinkState | null;
  /** True only for the broker's own af-mcp entry (issue #240) -- the
   * gateway's identity, catalog, and usage methods. It has no per-user
   * credential, no identity to link, and no backend that could be
   * unreachable, so ServiceCard drops those affordances for it. */
  builtin: boolean;
  /** A link to where the service is described; set for every status, null
   * when the registry entry declares none. */
  docs_url: string | null;
  /** Keycloak groups whose membership grants the missing permission; set only
   * when `status` is "permission_required", empty otherwise. */
  granting_groups: string[];
}

export interface CatalogResponse {
  servers: CatalogServer[];
}

export async function fetchCatalog(): Promise<CatalogResponse> {
  return apiFetch<CatalogResponse>('/catalog');
}

// ---------------------------------------------------------------------------
// Per-service tool listing — GET /v1/catalog/{service}/tools. Fetched on
// expand by ServiceCard.vue's Tools accordion, one backend at a time -- the
// catalog itself stays a single cheap request and the broker only fans out
// to the backend the user actually opened.
// ---------------------------------------------------------------------------

/** Mirrors broker/src/af_mcp_broker/api/catalog_tools.py's ToolListingStatus:
 * "ok" plus the aggregator's own tools/list failure classification. A
 * backend never vanishes for credential reasons -- `status`/`status_detail`
 * say why `tools` is empty instead (same issue #123 philosophy as the
 * catalog's per-server status). */
export type ToolListingStatus =
  | 'ok'
  | 'not_linked'
  | 'expired'
  | 'unauthorized'
  | 'unavailable'
  | 'timeout'
  | 'permission_required';

/** A tool the gateway deliberately turns off for a service (services.yaml
 * exclude_tools), by its wire name, with the operator's reason: plain text
 * saying why and what to use instead. */
export interface ExcludedTool {
  name: string;
  reason: string;
}

export interface ServerToolsResponse {
  name: string;
  display_name: string;
  description: string;
  status: ToolListingStatus;
  /** Short, human, internals-free sentence -- same contract as the
   * catalog's status_detail. */
  status_detail: string;
  /** Empty whenever status is not "ok". */
  tools: CatalogTool[];
  /** Config, so set whatever `status` says; empty when the caller holds none
   * of the service's permissions. Never callable, never in `tools`. */
  excluded_tools: ExcludedTool[];
}

export async function fetchServerTools(name: string): Promise<ServerToolsResponse> {
  return apiFetch<ServerToolsResponse>(`/catalog/${encodeURIComponent(name)}/tools`);
}

// ---------------------------------------------------------------------------
// Permissions — GET /v1/permissions. Lists the caller's CURRENT permission
// grants (broker/src/af_mcp_broker/api/permissions.py's get_permissions()).
// TokensPage.vue's mint dialog uses this to offer a permission PAT's optional
// scope as checkboxes over exactly what the caller holds right now (issue
// #144 step 4) -- never a static, potentially-stale list.
// ---------------------------------------------------------------------------

export interface PermissionGrant {
  permission: string;
  targets: string[];
  action_types: ActionType[];
}

export interface PermissionsResponse {
  subject: string;
  /** The caller's raw Keycloak group membership -- see EntitlementsResponse for what each grants. */
  groups: string[];
  grants: PermissionGrant[];
}

export async function fetchPermissions(): Promise<PermissionsResponse> {
  return apiFetch<PermissionsResponse>('/permissions');
}

/**
 * GET /v1/entitlements — the static group -> permission reference table
 * (broker/src/af_mcp_broker/api/permissions.py's get_entitlements()), the
 * same for every caller. Pairs with PermissionsResponse.groups on the
 * Entitlements page: "here's what each group grants" next to "here's what
 * you're actually in".
 */
export interface EntitlementsResponse {
  group_permissions: Record<string, string[]>;
  /**
   * Every permission the policy knows, in the broker's display order: its kind
   * and a description (null for a site-defined permission, which carries none).
   */
  permissions: { name: string; action_type: ActionType; description: string | null }[];
}

export async function fetchEntitlements(): Promise<EntitlementsResponse> {
  return apiFetch<EntitlementsResponse>('/entitlements');
}

/**
 * GET /v1/rate-limits — the configured tool rate limits and the caller's own
 * usage of each (broker/src/af_mcp_broker/api/rate_limits.py). Unlike
 * /v1/entitlements this is per caller: it reads a live counter.
 */
export interface RateLimitStatus {
  /** The call's resolved action type this rule covers, or null for any. */
  action_type: ActionType | null;
  /** fnmatch glob over the wire tool name (as in policy.yaml), or null for any. */
  tool: string | null;
  limit: number;
  window_seconds: number;
  /** Calls counted in the caller's open window (refused calls included, so
   * it can exceed `limit`); null when the broker could not read usage. */
  used: number | null;
  /** Whole seconds until the window closes; null with no open window or unknown usage. */
  resets_in_seconds: number | null;
  /** The caller's tools this rule covers, sorted, matched by the broker's own matcher; capped by the broker. */
  tools: string[];
  /** How many tools the rule covers in all; exceeds `tools.length` when the broker capped the list. */
  tool_count: number;
}

export interface RateLimitsResponse {
  rate_limits: RateLimitStatus[];
  /** False when the broker's store was unreachable: rules are listed, usage is unknown. */
  usage_available: boolean;
  /** Services whose tools are missing from every rule's `tools`: unavailable to the caller or not listable. */
  unlisted_services: string[];
}

export async function fetchRateLimits(): Promise<RateLimitsResponse> {
  return apiFetch<RateLimitsResponse>('/rate-limits');
}

// ---------------------------------------------------------------------------
// X.509 proxy — GET/POST/DELETE /v1/x509/proxy
// ---------------------------------------------------------------------------

/** GET /v1/x509/proxy/status */
export interface ProxyStatus {
  cached: boolean;
  dn?: string | null;
  voms_attributes: string[];
  expires_at?: string | null;
  remaining_seconds?: number | null;
  nickname?: string | null;
}

/** POST /v1/x509/proxy response (PEM is never returned). */
export interface ProxyMetadata {
  dn: string;
  voms_attributes: string[];
  expires_at: string;
  remaining_seconds: number;
}

export async function fetchProxyStatus(): Promise<ProxyStatus> {
  return apiFetch<ProxyStatus>('/x509/proxy/status');
}

/**
 * Request a new x509 proxy.
 *
 * The VO and proxy lifetime come from the broker's configured x509 identity
 * provider, not the request. `remember` is the custody consent: true (the
 * default) stores the passphrase encrypted in the AF vault for hands-free
 * renewal; false means the proxy works for its validity window and the user
 * re-links after it expires.
 *
 * IMPORTANT: The caller MUST clear the passphrase from Vue state immediately
 * after this call returns — regardless of success or failure.
 */
export async function requestProxy(
  passphrase: string,
  remember: boolean = true,
): Promise<ProxyMetadata> {
  return apiFetch<ProxyMetadata>('/x509/proxy', {
    method: 'POST',
    body: JSON.stringify({ passphrase, remember }),
  });
}

export async function revokeProxy(): Promise<void> {
  return apiFetch<void>('/x509/proxy', { method: 'DELETE' });
}

/** Delete only the stored Globus passphrase; a still-valid proxy stays until it expires. */
export async function forgetPassphrase(): Promise<void> {
  return apiFetch<void>('/x509/passphrase', { method: 'DELETE' });
}

// ---------------------------------------------------------------------------
// X.509 preflight — GET /v1/x509/preflight (the Grid Certificates checklist)
// ---------------------------------------------------------------------------

/** One row of the checklist — voms-token-service's contract, proxied through
 * the broker verbatim. `mode`/`readable_by_service` are absent on checks they
 * don't apply to (the .globus directory row); `detail` carries the actionable
 * fix (e.g. the chmod 400 command) when `ok` is false. `required_modes` lists
 * the exact octal modes the file must have (only the private key has one);
 * absent means any mode works. */
export interface X509PreflightCheck {
  name: string;
  path: string;
  exists: boolean;
  mode?: string | null;
  readable_by_service?: boolean | null;
  ok: boolean;
  detail?: string | null;
  required_modes?: string[] | null;
}

export interface X509Preflight {
  unixname: string;
  root: string;
  ok: boolean;
  checks: X509PreflightCheck[];
}

/**
 * Fetches the caller's grid-certificate readiness checklist. Errors the
 * caller should expect: 502 — voms-token-service is unreachable.
 * See x509Identity.ts's x509PreflightErrorMessage for the display mapping.
 */
export async function fetchX509Preflight(): Promise<X509Preflight> {
  return apiFetch<X509Preflight>('/x509/preflight');
}

// ---------------------------------------------------------------------------
// Kerberos ticket — POST /v1/krb5/ticket
// ---------------------------------------------------------------------------

/** POST /v1/krb5/ticket response (the ticket itself is never returned). */
export interface KrbTicketMetadata {
  target: string;
  principal: string;
  realm: string;
  expires_at: string;
  remaining_seconds: number;
  renew_until: string | null;
  // How the ticket was actually obtained (KrbTokenProvider's fallback tier:
  // "cache" | "vault" | "renew" | "keytab_remint" | "password_mint" |
  // "keytab_link") -- null only for a ticket whose record carries no
  // source.
  source: string | null;
}

/**
 * Request a new Kerberos ticket for the caller's CERN principal.
 *
 * `username`/`password` are optional -- calling with neither attempts a
 * hands-free mint first: the broker's `issue()` may already produce a
 * ticket via a linked keytab or a still-renewable ticket with no
 * credential at all (see `docs/auth.md`'s `KrbTokenProvider` section).
 * That attempt rejects with `APIError(409)` when nothing usable exists
 * without one -- the caller should fall back to collecting a password and
 * retrying with both fields set.
 *
 * `target` selects which krb5-token-service backend mints the ticket (see
 * `services.yaml`); omitted, the broker's configured default is used.
 * `lifetime` and `renewable_lifetime` are opaque strings forwarded to
 * krb5-token-service as-is -- the broker does not parse or validate their
 * format (see `krb5_service.py`'s mint request body).
 *
 * IMPORTANT: The caller MUST clear the password from Vue state immediately
 * after this call returns — regardless of success or failure.
 */
export async function requestKrb5Ticket(
  username?: string,
  password?: string,
  target?: string,
  lifetime?: string,
  renewableLifetime?: string,
): Promise<KrbTicketMetadata> {
  return apiFetch<KrbTicketMetadata>('/krb5/ticket', {
    method: 'POST',
    body: JSON.stringify({
      username,
      password,
      target,
      lifetime,
      renewable_lifetime: renewableLifetime,
    }),
  });
}

/**
 * Validate and store a user-provided Kerberos keytab.
 *
 * The broker mints a ticket with the keytab to prove it works (the same
 * `kinit -kt` check krb5-token-service's tier-4 remint already relies on)
 * before persisting it — a keytab that doesn't authenticate for `username`
 * is rejected with nothing stored.
 */
export async function linkKrb5Keytab(
  username: string,
  keytabB64: string,
  target?: string,
  lifetime?: string,
  renewableLifetime?: string,
): Promise<KrbTicketMetadata> {
  return apiFetch<KrbTicketMetadata>('/krb5/keytab', {
    method: 'POST',
    body: JSON.stringify({
      username,
      keytab_b64: keytabB64,
      target,
      lifetime,
      renewable_lifetime: renewableLifetime,
    }),
  });
}

// ---------------------------------------------------------------------------
// ServiceX personal refresh token — POST /v1/servicex/link
// ---------------------------------------------------------------------------

/** POST /v1/servicex/link response (the access token itself is never
 * returned -- it is stored server-side and redeemed per-call). */
export interface ServiceXTokenMetadata {
  target: string;
  expires_at: string;
  remaining_seconds: number;
}

/**
 * Store the caller's ServiceX personal refresh token.
 *
 * The broker verifies it with one redeem against servicex-token-service
 * before persisting anything (see api/credentials.py::link_servicex) — a
 * bad token surfaces as `APIError(400)` and nothing is stored.
 *
 * `target` selects which servicex-token entry to link for; omitted, the
 * broker's configured default is used.
 *
 * IMPORTANT: The caller MUST clear the refresh token from Vue state
 * immediately after this call returns — regardless of success or failure.
 */
export async function linkServiceXToken(
  refreshToken: string,
  target?: string,
): Promise<ServiceXTokenMetadata> {
  return apiFetch<ServiceXTokenMetadata>('/servicex/link', {
    method: 'POST',
    body: JSON.stringify({ refresh_token: refreshToken, target }),
  });
}

// ---------------------------------------------------------------------------
// Tokens — POST/GET/DELETE /v1/tokens. Mints a broker-issued identity PAT
// (issue #144 step 2a) -- see docs/auth.md's "Personal access tokens"
// section. Unlike the RFC 8693 token-exchange design (issue #24/#115),
// rows carry `lookup_id` (not `jti`) and `created_at` (not `issued_at`),
// `expires_at` is nullable (a never-expiring PAT), and `last_used_at` is
// populated.
// ---------------------------------------------------------------------------

/** POST /v1/tokens response. `token` is present ONLY here — the broker never
 * returns a previously-minted token's value again. `name` is unique per
 * principal among live (non-revoked, unexpired-or-never-expiring) tokens,
 * case-insensitively -- a collision is a 409 (see mintToken's caller). `note`
 * is optional, free-text, purely self-descriptive, and absent (`null`)
 * unless supplied. `expires_at` is `null` for a never-expiring PAT
 * (`neverExpires: true` in the mint request). `permission_grant` is `null`
 * for an ordinary identity PAT (this token's authority is always the
 * caller's CURRENT permissions), or the sorted list of permission names a
 * permission PAT is scoped to at most (issue #144 step 4) -- see
 * tokenDisplay.ts's permissionGrantLabel(). */
export interface MintedToken {
  token: string;
  lookup_id: string;
  created_at: string;
  expires_at: string | null;
  name: string;
  note: string | null;
  permission_grant: string[] | null;
}

/** GET /v1/tokens row — no `token` field, by design. `revoked_at` is null
 * until DELETE /v1/tokens/{lookup_id} is called -- revoked rows stay listed
 * (rather than disappearing) so the portal can show a
 * revoked/active/expired status; see tokenDisplay.ts's tokenStatus().
 * `last_used_at` is null until the PAT has authenticated at least one
 * request on /mcp (throttled server-side -- see token_registry.py -- so it
 * updates at most once every few minutes, not on every call). See
 * MintedToken.permission_grant for the meaning of that field here too.
 * `client_id` is the MCP client's client ID metadata document URL for a
 * PAT minted through the MCP OAuth consent flow, null for one created on
 * the Tokens page. */
export interface TokenSummary {
  lookup_id: string;
  name: string;
  note: string | null;
  created_at: string;
  expires_at: string | null;
  revoked_at: string | null;
  last_used_at: string | null;
  permission_grant: string[] | null;
  client_id: string | null;
}

export async function mintToken(
  name?: string,
  note?: string,
  expiresInDays?: number,
  neverExpires?: boolean,
  permissions?: string[],
): Promise<MintedToken> {
  return apiFetch<MintedToken>('/tokens', {
    method: 'POST',
    body: JSON.stringify({
      ...(name ? { name } : {}),
      ...(note ? { note } : {}),
      ...(expiresInDays !== undefined ? { expires_in_days: expiresInDays } : {}),
      ...(neverExpires ? { never_expires: true } : {}),
      ...(permissions !== undefined ? { permissions } : {}),
    }),
  });
}

export async function listTokens(): Promise<TokenSummary[]> {
  return apiFetch<TokenSummary[]>('/tokens');
}

export async function revokeToken(lookupId: string): Promise<void> {
  await apiFetch<{ lookup_id: string; revoked: boolean }>(
    `/tokens/${encodeURIComponent(lookupId)}`,
    { method: 'DELETE' },
  );
}

/** Delete the row of a revoked or expired token; the broker refuses an active one (409). */
export async function deleteTokenRecord(lookupId: string): Promise<void> {
  await apiFetch<{ lookup_id: string; deleted: boolean }>(
    `/tokens/${encodeURIComponent(lookupId)}/record`,
    { method: 'DELETE' },
  );
}

/** Delete every revoked and expired token row the caller owns; resolves to how many were deleted. */
export async function clearInactiveTokens(): Promise<number> {
  const { deleted } = await apiFetch<{ deleted: number }>('/tokens?inactive=true', {
    method: 'DELETE',
  });
  return deleted;
}

// ---------------------------------------------------------------------------
// MCP OAuth consent — GET/POST /v1/oauth/consent, GET/DELETE
// /v1/oauth/authorizations. An MCP client's OAuth login sends the user to
// the portal's /authorize page with a broker-issued `ticket`; the page shows
// what the client asks for and posts the user's decision. An approval is
// stored per (user, client_id), listed on the Tokens page as a connected app,
// and pre-fills the next consent screen for the same client.
// ---------------------------------------------------------------------------

/** A stored approval: what the user granted the client last time. */
export interface PreviousApproval {
  permissions: string[];
  expires_in_days: number;
  approved_at: string;
}

/** GET /v1/oauth/consent response: the request a ticket stands for. */
export interface OAuthConsentRequest {
  /** The client ID metadata document URL. */
  client_id: string;
  /** The host of `client_id`: the client's identity, shown prominently. */
  client_id_host: string;
  /** The name the client declares for itself; null when it declares none. */
  client_name: string | null;
  redirect_uri: string;
  redirect_host: string;
  redirect_is_loopback: boolean;
  redirect_host_matches_client: boolean;
  /** The caller's current permissions, same shape as GET /v1/permissions' grants. */
  available_permissions: PermissionGrant[];
  previous_approval: PreviousApproval | null;
  default_expires_in_days: number;
  max_expires_in_days: number;
  /**
   * The token name to pre-fill: the client's own name when none of the
   * caller's live tokens holds it; null when the broker generates the name.
   */
  default_token_name: string | null;
  /** When the ticket expires. */
  expires_at: string;
}

/**
 * POST /v1/oauth/consent body; `permissions`, `expires_in_days` and the
 * token's optional `name` and `note` only for an approval. An omitted name or
 * note keeps the broker's defaults.
 */
export type OAuthConsentDecision =
  | {
      ticket: string;
      decision: 'approve';
      permissions: string[];
      expires_in_days: number;
      name?: string;
      note?: string;
    }
  | { ticket: string; decision: 'deny' };

/** GET /v1/oauth/authorizations row: one connected app. */
export interface ClientAuthorization {
  client_id: string;
  client_id_host: string;
  client_name: string | null;
  permissions: string[];
  expires_in_days: number;
  approved_at: string;
  /** How many of the caller's unrevoked, unexpired PATs this client holds. */
  live_token_count: number;
}

export async function fetchOAuthConsent(ticket: string): Promise<OAuthConsentRequest> {
  return apiFetch<OAuthConsentRequest>(`/oauth/consent?${new URLSearchParams({ ticket })}`);
}

/** Posts the user's decision; resolves to the client URL the broker says to return to. */
export async function submitOAuthConsent(decision: OAuthConsentDecision): Promise<string> {
  const { redirect_url } = await apiFetch<{ redirect_url: string }>('/oauth/consent', {
    method: 'POST',
    body: JSON.stringify(decision),
  });
  return redirect_url;
}

export async function listClientAuthorizations(): Promise<ClientAuthorization[]> {
  const { authorizations } = await apiFetch<{ authorizations: ClientAuthorization[] }>(
    '/oauth/authorizations',
  );
  return authorizations;
}

/** Deletes the approval and revokes the client's PATs; resolves to how many were revoked. */
export async function revokeClientAuthorization(clientId: string): Promise<number> {
  const { revoked_token_count } = await apiFetch<{
    client_id: string;
    revoked_token_count: number;
  }>(`/oauth/authorizations/${encodeURIComponent(clientId)}`, { method: 'DELETE' });
  return revoked_token_count;
}

// ---------------------------------------------------------------------------
// Dashboard summary (parallel fetch helper for the landing page)
// ---------------------------------------------------------------------------

export interface DashboardSummary {
  linkedCount: number;
  serverCount: number;
  proxyStatus: ProxyStatus;
  /** Whether the x509 link renews the proxy hands-free (x509_link_mode "auto-renew"). */
  proxyAutoRenews: boolean;
  activeTokenCount: number;
  /** Services that are available, per the same statuses the Services page shows. */
  reachableCount: number;
  /** Services that only need the user to link an account. */
  needsLinkCount: number;
  /** The display name of the one service that needs a link; null unless exactly one does. */
  needsLinkService: string | null;
  /** The action that links every unlinked service, when they all need the same account. */
  needsLinkAction: StatusCta | null;
  /** Services whose linked credential the backend rejected. */
  rejectedCount: number;
  /** The display name of the one service that rejected its credential; null unless exactly one did. */
  rejectedService: string | null;
  /** What to call the one identity the rejected services share ("Kerberos ticket"); null when they differ or the identity is unknown. */
  rejectedIdentity: string | null;
  /** The action that re-links every rejected credential, when they all belong to the same identity. */
  rejectedAction: StatusCta | null;
  /** Identities holding a stored credential the broker marked rejected. */
  rejectedIdentityCount: number;
  /** Services whose link ran out with nothing to renew it. */
  expiredCount: number;
  /** The display name of the one service whose link expired; null unless exactly one did. */
  expiredService: string | null;
  /** The action that re-links every expired link, when they all belong to the same identity. */
  expiredAction: StatusCta | null;
  /** Services that are temporarily unreachable. */
  unavailableCount: number;
  /** Services an operator must fix. */
  misconfiguredCount: number;
  /** The active token that expires first; null when none expires. */
  soonestExpiringToken: { name: string; expires_at: string } | null;
}

// ---------------------------------------------------------------------------
// Credentials — DELETE /v1/credential
// ---------------------------------------------------------------------------

/**
 * Purges every cached credential the broker holds for the caller
 * (CredentialCache.revoke_all) — called on sign-out (see Base.astro) so a
 * later sign-in doesn't inherit this session's minted tokens/proxies.
 */
export async function revokeAllCredentials(): Promise<void> {
  return apiFetch<void>('/credential', { method: 'DELETE' });
}

export async function fetchDashboardSummary(): Promise<DashboardSummary> {
  const [identityData, catalog, proxyStatus, tokens] = await Promise.allSettled([
    fetchIdentities(),
    fetchCatalog(),
    fetchProxyStatus(),
    listTokens(),
  ]);

  const linkedCount =
    identityData.status === 'fulfilled'
      ? identityData.value.providers.filter((p) => p.linked).length
      : 0;

  const proxyAutoRenews =
    identityData.status === 'fulfilled' &&
    identityData.value.providers.some(
      (p) => p.link_mechanism === 'passphrase' && p.x509_link_mode === 'auto-renew',
    );

  const providers = identityData.status === 'fulfilled' ? identityData.value.providers : [];
  const services = summarizeServices(catalog.status === 'fulfilled' ? catalog.value.servers : []);

  const proxy: ProxyStatus =
    proxyStatus.status === 'fulfilled' ? proxyStatus.value : { cached: false, voms_attributes: [] };

  const activeTokenCount =
    tokens.status === 'fulfilled'
      ? tokens.value.filter((t) => tokenStatus(t) === 'active').length
      : 0;

  return {
    linkedCount,
    serverCount: services.total,
    proxyStatus: proxy,
    proxyAutoRenews,
    activeTokenCount,
    reachableCount: services.reachable,
    needsLinkCount: services.needsLink,
    needsLinkService: services.needsLinkNames.length === 1 ? services.needsLinkNames[0] : null,
    needsLinkAction: unlinkedAction(services.needsLinkProviders, providers),
    rejectedCount: services.rejected,
    rejectedService: services.rejectedNames.length === 1 ? services.rejectedNames[0] : null,
    rejectedIdentity: rejectedIdentityNoun(services.rejectedProviders, providers),
    rejectedAction: relinkAction(services.rejectedProviders, providers),
    rejectedIdentityCount: providers.filter((p) => p.rejected).length,
    expiredCount: services.expired,
    expiredService: services.expiredNames.length === 1 ? services.expiredNames[0] : null,
    expiredAction: relinkAction(services.expiredProviders, providers),
    unavailableCount: services.unavailable,
    misconfiguredCount: services.misconfigured,
    soonestExpiringToken: tokens.status === 'fulfilled' ? soonestExpiringToken(tokens.value) : null,
  };
}

// ---------------------------------------------------------------------------
// Usage — GET /v1/usage
// ---------------------------------------------------------------------------

export interface UsageTotals {
  calls: number;
  errors: number;
  duration_ms: number;
  result_bytes: number;
  // An ESTIMATE of the tool-result content (text and images) injected into
  // the LLM client's context — not provider-reported usage, and not the
  // user's full token volume. Label it as an estimate wherever it renders.
  result_tokens_est: number;
}

export interface UsageByService {
  service: string;
  calls: number;
  errors: number;
  result_bytes: number;
  result_tokens_est: number;
}

export interface UsageByDay {
  /** ISO-8601 UTC calendar day. */
  date: string;
  calls: number;
  result_tokens_est: number;
}

/**
 * One MCP content type's share of the window (`text`, `image`, `structured`,
 * `audio`, ...: an open set). Calls recorded without a breakdown are in
 * `totals` but in no entry, so entries can sum to less than the totals.
 */
export interface UsageByContentType {
  content_type: string;
  blocks: number;
  bytes: number;
  tokens_est: number;
}

export interface UsageResponse {
  subject: string;
  window_days: number;
  totals: UsageTotals;
  by_service: UsageByService[];
  by_day: UsageByDay[];
  by_content_type: UsageByContentType[];
}

/**
 * The caller's own tool-call usage over a trailing window (default 30
 * days). Passing *subject* asks for another subject's usage instead — the
 * broker rejects this with a 403 unless the caller holds the `admin`
 * permission (see api/usage.py::get_usage).
 */
export async function fetchUsage(days = 30, subject?: string): Promise<UsageResponse> {
  const query = subject ? `days=${days}&subject=${encodeURIComponent(subject)}` : `days=${days}`;
  return apiFetch<UsageResponse>(`/usage?${query}`);
}

// ---------------------------------------------------------------------------
// Admin usage overview — GET /v1/admin/usage/summary
// ---------------------------------------------------------------------------

/** Platform-wide counts over one trailing window; no per-user data. */
export interface UsageWindowSummary {
  /** Trailing UTC calendar days, today inclusive. */
  days: number;
  /** Distinct users with at least one call in the window. */
  active_subjects: number;
  total_calls: number;
  calls_by_service: Record<string, number>;
  /** Distinct users per service; a user of several services counts in each. */
  users_by_service: Record<string, number>;
}

export interface UsageSummaryResponse {
  /** The earliest UTC day with a recorded call (YYYY-MM-DD); null while there is none. */
  first_day: string | null;
  windows: UsageWindowSummary[];
  /** The window from `first_day` through today; null while there is no usage. */
  all_records: UsageWindowSummary | null;
}

/** Admin-only: aggregate platform usage (api/admin_usage.py). The broker 403s a non-admin caller. */
export async function fetchUsageSummary(): Promise<UsageSummaryResponse> {
  return apiFetch<UsageSummaryResponse>('/admin/usage/summary');
}

// ---------------------------------------------------------------------------
// Admin user search — GET /v1/admin/users
// ---------------------------------------------------------------------------

export interface AdminUser {
  subject: string;
  /** The POSIX unix name when the user has one, else the directory username; empty for a user the directory no longer knows. */
  username: string;
  email: string;
  display_name: string;
  last_seen: string;
  /** Tokens that are neither revoked nor expired. */
  pat_count: number;
}

export interface AdminUserSearchResponse {
  users: AdminUser[];
  /** More users matched than were returned: the search should be refined. */
  more: boolean;
  /** Some seen users could not be checked against their profile, so a match may be missing. */
  partial: boolean;
}

/**
 * Admin-only: search the users the platform has seen by name, username, email
 * or subject (api/admin_users.py). Matching is server-side and the response
 * is at most *limit* rows, so the portal never holds a user list. The broker
 * 403s this for a non-admin caller.
 */
export async function searchAdminUsers(
  search: string,
  limit = 20,
): Promise<AdminUserSearchResponse> {
  const query = new URLSearchParams({ search, limit: String(limit) });
  return apiFetch<AdminUserSearchResponse>(`/admin/users?${query}`);
}

// ---------------------------------------------------------------------------
// Admin token revocation — /v1/admin/tokens
// ---------------------------------------------------------------------------

/** Admin-only: another user's tokens, in the same shape as listTokens(). */
export async function listUserTokens(subject: string): Promise<TokenSummary[]> {
  return apiFetch<TokenSummary[]>(`/admin/tokens?${new URLSearchParams({ subject })}`);
}

/** Admin-only: revoke one token of any user; the broker resolves its owner from the id. */
export async function revokeUserToken(lookupId: string): Promise<void> {
  await apiFetch<{ lookup_id: string; revoked: boolean }>(
    `/admin/tokens/${encodeURIComponent(lookupId)}`,
    { method: 'DELETE' },
  );
}

/** Admin-only: revoke every active token of *subject*; resolves to the lookup ids this call revoked. */
export async function revokeAllUserTokens(subject: string): Promise<string[]> {
  const { revoked } = await apiFetch<{ subject: string; revoked: string[] }>(
    `/admin/tokens?${new URLSearchParams({ subject })}`,
    { method: 'DELETE' },
  );
  return revoked;
}

// ---------------------------------------------------------------------------
// Maintenance mode — GET/POST /v1/admin/maintenance
// ---------------------------------------------------------------------------

export interface MaintenanceStatus {
  enabled: boolean;
  reason: string | null;
  // The enabling admin's subject. The broker returns it, and the three fields
  // resolved from it below, only to an admin's Bearer
  // (fetchAdminMaintenanceStatus); for everyone else all four are null.
  enabled_by: string | null;
  enabled_at: number | null;
  // Resolved from enabled_by via the broker's principal cache -- null/""
  // (never omitted) when enabled_by is null or the subject can't currently
  // be resolved (e.g. a deleted user). Prefer this for display; fall back
  // to the bare enabled_by subject only when both are empty.
  enabled_by_unixname: string | null;
  enabled_by_email: string | null;
  // The broker's display name for enabled_by (DISPLAY_NAME_ATTRIBUTES).
  enabled_by_display_name: string | null;
}

/**
 * GET /v1/admin/maintenance carries NO authentication requirement at all
 * (see broker api/admin.py) — the whole point is that a visitor currently
 * locked out by maintenance mode, including one with no session whatsoever,
 * can still learn why. Deliberately bypasses authFetch/apiFetch: authFetch
 * throws SessionExpiredError up front when there's no session to renew (see
 * its early-exit branch), which is exactly backwards for a banner that must
 * render for a logged-out or expired-session visitor. A plain, header-free
 * fetch is the correct client for a route the broker never checks auth on.
 */
export async function fetchMaintenanceStatus(): Promise<MaintenanceStatus> {
  const res = await fetch(`${API_BASE}/admin/maintenance`);
  if (!res.ok) {
    const body = await res.text().catch(() => '');
    throw new APIError(res.status, res.statusText, body);
  }
  return res.json() as Promise<MaintenanceStatus>;
}

/**
 * GET /v1/admin/maintenance with the caller's Bearer, for the admin page.
 * The broker fills in enabled_by and the enabled_by_* fields only
 * when that Bearer belongs to an admin; fetchMaintenanceStatus's anonymous
 * request always gets them back null.
 */
export async function fetchAdminMaintenanceStatus(): Promise<MaintenanceStatus> {
  return apiFetch<MaintenanceStatus>('/admin/maintenance');
}

/**
 * POST /v1/admin/maintenance — requires admin-group membership
 * (require_admin), so unlike fetchMaintenanceStatus this goes through the
 * normal Bearer-attaching apiFetch every other mutating call in this file
 * uses. 403 if the caller's admin membership isn't (or is no longer) valid;
 * 409 if another admin's concurrent write lost the Vault compare-and-set
 * race (see api/admin.py::set_maintenance_status).
 */
export async function setMaintenanceStatus(
  enabled: boolean,
  reason?: string,
): Promise<MaintenanceStatus> {
  return apiFetch<MaintenanceStatus>('/admin/maintenance', {
    method: 'POST',
    body: JSON.stringify({ enabled, ...(reason ? { reason } : {}) }),
  });
}

// ---------------------------------------------------------------------------
// Annotation/policy lint — GET /v1/admin/annotation-mismatches
// ---------------------------------------------------------------------------

/**
 * One tool whose declared read_only_hint annotation disagrees with
 * policy.yaml's resolved action_type (see broker api/admin.py /
 * mcp/registry.py::AnnotationMismatch). Visibility only — policy.yaml stays
 * authoritative for actual enforcement; this just makes a mismatch checked
 * and visible instead of only a structlog warning + Prometheus counter an
 * operator has to go looking for.
 */
export interface AnnotationMismatch {
  service: string;
  tool: string;
  declared_read_only_hint: boolean;
  resolved_action_type: string;
  /** How resolved_action_type was reached: target_action_types | permission | default. */
  resolved_via: string;
  permission: string;
}

/**
 * When one service's tool listing was last linted. `last_observed` is epoch
 * seconds, or null when no observation is on record (nobody has listed the
 * service within the report's `retention_seconds`), in which case an empty
 * findings list says nothing about that service.
 */
export interface LintServiceStatus {
  service: string;
  last_observed: number | null;
}

export interface AnnotationMismatchesReport {
  retention_seconds: number;
  services: LintServiceStatus[];
  mismatches: AnnotationMismatch[];
}

/**
 * Admin-only (require_admin, 403 otherwise). The lint is observed as callers
 * list tools through /mcp on any replica and recorded in the broker's shared
 * store, not probed live by this endpoint (see
 * EntitlementMiddleware.on_list_tools); `services` says what was observed.
 */
export async function fetchAnnotationMismatches(): Promise<AnnotationMismatchesReport> {
  return apiFetch<AnnotationMismatchesReport>('/admin/annotation-mismatches');
}

// ---------------------------------------------------------------------------
// Tool mapping drift — GET /v1/admin/tool-mapping-drift
// ---------------------------------------------------------------------------

/**
 * One service whose dict-form required_permission and advertised tools have
 * drifted apart (see broker mcp/registry.py::ToolMappingDrift). `unmapped`
 * tools are advertised but implicitly disabled; `stale` entries are mapped
 * keys the backend no longer advertises; `unroutable` tools are advertised
 * without the service's `prefix` (an apply_namespace: false backend that
 * renamed its tools), so no caller can reach them. `advertised`/`routable`
 * count the listing with and without `unroutable`. Wire (namespaced) tool
 * names.
 */
export interface ToolMappingDrift {
  service: string;
  prefix: string;
  advertised: number;
  routable: number;
  unmapped: string[];
  stale: string[];
  unroutable: string[];
}

/**
 * A resource URI, resource template (by its URI template) or prompt name that
 * more than one service served when a caller tried to read it; the broker
 * refuses that read (see broker lint_observations.py::ComponentConflict).
 * `observed_at` is epoch seconds of the last refused read.
 */
export interface ComponentConflict {
  method: string;
  component: string;
  services: string[];
  observed_at: number;
}

/** One tool a service's exclude_tools turns off (wire name), with the
 * reason callers entitled to the service are shown. Read from services.yaml,
 * not observed. */
export interface ToolExclusion {
  service: string;
  tool: string;
  reason: string;
}

export interface ToolMappingDriftReport {
  retention_seconds: number;
  services: LintServiceStatus[];
  drift: ToolMappingDrift[];
  component_conflicts: ComponentConflict[];
  excluded_tools: ToolExclusion[];
}

/** Admin-only (require_admin, 403 otherwise); observed as callers list tools, like fetchAnnotationMismatches. */
export async function fetchToolMappingDrift(): Promise<ToolMappingDriftReport> {
  return apiFetch<ToolMappingDriftReport>('/admin/tool-mapping-drift');
}

// ---------------------------------------------------------------------------
// HTCondor credmon sync — GET /v1/admin/credmon, POST /v1/admin/credmon/sync
// ---------------------------------------------------------------------------

/**
 * One cycle of the broker's credd push loop. Per-kind counts are keyed by
 * credential kind (e.g. "krb5", "x509"); a kind with nothing to report may
 * be absent from a given map rather than present as 0. `errors` is capped
 * broker-side (20 entries) with `errors_truncated` counting the rest.
 */
export interface CredmonRun {
  outcome: 'success' | 'partial' | 'failed';
  trigger: 'timer' | 'manual';
  /** Which broker replica ran the cycle. */
  holder: string;
  /** Unix seconds, like every timestamp below. */
  started_at: number;
  finished_at: number;
  last_success_at: number | null;
  stored: Record<string, number>;
  not_linked: Record<string, number>;
  skipped_no_posix: Record<string, number>;
  /** Users outside ACCESS_GROUPS, or without a permission the kind's service requires. */
  not_entitled: Record<string, number>;
  failed: Record<string, number>;
  /** Credentials removed from credd because their user stopped qualifying. */
  removed: Record<string, number>;
  errors: string[];
  errors_truncated: number;
}

export interface CredmonStatus {
  enabled: boolean;
  /** Kinds actually being synced; the credd service name is service_prefix + kind. */
  kinds: string[];
  service_prefix: string;
  /** null when the integration is disabled. */
  interval_seconds: number | null;
  last_run: CredmonRun | null;
}

/** Admin-only (require_admin, 403 otherwise). 200 for an admin even when CREDMON_ENABLED is off (`enabled: false`). */
export async function fetchCredmonStatus(): Promise<CredmonStatus> {
  return apiFetch<CredmonStatus>('/admin/credmon');
}

/**
 * Admin-only: runs one credmon sync cycle now and returns its result. 404
 * when the integration is disabled; 409 when a cycle is already running (the
 * scheduled job or another replica; the broker's `detail` says to retry
 * shortly).
 */
export async function runCredmonSync(): Promise<CredmonRun> {
  return apiFetch<CredmonRun>('/admin/credmon/sync', { method: 'POST' });
}

// ---------------------------------------------------------------------------
// Feedback inbox — /v1/feedback (the caller's own reports) and
// /v1/triage/feedback (every report, for feedback managers). Mirrors
// broker/src/af_mcp_broker/feedback/views.py and api/feedback.py. Every route
// answers 404 while the inbox is off; the portal only reaches them when
// /config.json says it is on (auth.ts isFeedbackEnabled()).
// ---------------------------------------------------------------------------

/**
 * How a report, follow-up or history entry was written, set by the broker
 * from the surface the request arrived on: `agent` through MCP, `human` in
 * the portal.
 */
export type Via = 'agent' | 'human';

export interface FeedbackFollowup {
  author_role: 'reporter' | 'manager';
  body: string;
  /** Epoch seconds. */
  created_at: number;
  via: Via;
}

export interface FeedbackReport {
  report_id: string;
  status: string;
  category: string;
  service: string | null;
  summary: string;
  details: string;
  audit_ids: string[];
  external_links: string[];
  created_at: number;
  updated_at: number;
  via: Via;
  followups: FeedbackFollowup[];
}

export interface FeedbackSummary {
  report_id: string;
  status: string;
  category: string;
  service: string | null;
  summary: string;
  created_at: number;
  updated_at: number;
}

export interface FeedbackSubmission {
  category: string;
  summary: string;
  details: string;
  service: string | null;
  audit_ids: string[];
  /** Set when the user is sending a draft an agent saved for them. */
  draft_id?: string;
}

/** A report an agent prepared for the user, whose client could not ask them to confirm it. */
export interface FeedbackDraft {
  draft_id: string;
  category: string;
  summary: string;
  details: string;
  service: string | null;
  audit_ids: string[];
  client_name: string | null;
}

/** One of the caller's saved drafts as the draft list shows it; times are unix seconds. */
export interface FeedbackDraftSummary {
  draft_id: string;
  summary: string;
  category: string;
  service: string | null;
  created_at: number;
  expires_at: number;
}

/**
 * The triage views carry the reporter's text in `reporter_*` fields: it was
 * written by the reporter or their agent. A feedback manager's own text is
 * `body`. The portal renders both through the sanitizing Markdown renderer
 * (MarkdownText.vue), never as raw HTML. Each `*_name` is the person's
 * display name from the user directory, or the subject when it has none.
 */
export interface TriageFollowup {
  author_subject: string;
  author_name: string;
  via: Via;
  author_role: 'reporter' | 'manager';
  internal: boolean;
  /** Set on the reporter's follow-ups; null on a manager's. */
  reporter_body: string | null;
  /** Set on a manager's reply or internal note; null on the reporter's. */
  body: string | null;
  created_at: number;
}

export interface TriageHistoryEntry {
  actor_subject: string;
  actor_name: string;
  via: Via;
  field: string;
  old_value: string | null;
  new_value: string | null;
  at: number;
}

export interface TriageReport {
  notice: string;
  report_id: string;
  reporter_subject: string;
  reporter_name: string;
  status: string;
  classification: string | null;
  category: string;
  service: string | null;
  reporter_summary: string;
  reporter_details: string;
  audit_ids: string[];
  context: Record<string, unknown>;
  external_links: string[];
  created_at: number;
  updated_at: number;
  via: Via;
  followups: TriageFollowup[];
  history: TriageHistoryEntry[];
}

export interface TriageSummary {
  report_id: string;
  reporter_subject: string;
  reporter_name: string;
  status: string;
  classification: string | null;
  category: string;
  service: string | null;
  reporter_summary: string;
  created_at: number;
  updated_at: number;
}

export interface TriageFilters {
  status?: string;
  category?: string;
  service?: string;
  reporter?: string;
}

/** One triage change; the broker requires at least one field. */
export interface TriageChange {
  status?: string;
  classification?: string;
  add_external_link?: string;
  internal_note?: string;
  followup?: string;
  /** Corrects the report's service: a registered service name, or '' for no particular service. */
  service?: string;
  /** The report's updated_at as loaded; the broker answers 409 if it changed since. */
  expected_updated_at?: number;
}

/** Sends a report owned by the caller; 429 within the submission interval (APIError carries the wait). */
export async function submitFeedback(submission: FeedbackSubmission): Promise<FeedbackReport> {
  return apiFetch<FeedbackReport>('/feedback', {
    method: 'POST',
    body: JSON.stringify(submission),
  });
}

/** One page of a report list, with the active and finished totals for the same filters. */
export interface ReportPage<T> {
  reports: T[];
  has_more: boolean;
  active_count: number;
  finished_count: number;
}

/** The broker's paging: an absent state lists both active and finished reports. */
export interface ReportPageParams {
  state?: 'active' | 'finished';
  limit: number;
  offset: number;
}

/** `?key=value&...` from the entries that are set, in order; '' when none is. */
function feedbackQuery(params: Record<string, string | number | undefined>): string {
  const query = new URLSearchParams(
    Object.entries(params)
      .filter(
        (entry): entry is [string, string | number] => entry[1] !== undefined && entry[1] !== '',
      )
      .map(([key, value]) => [key, String(value)]),
  ).toString();
  return query ? `?${query}` : '';
}

export async function listFeedback(page: ReportPageParams): Promise<ReportPage<FeedbackSummary>> {
  return apiFetch<ReportPage<FeedbackSummary>>(`/feedback${feedbackQuery({ ...page })}`);
}

export async function fetchFeedbackReport(reportId: string): Promise<FeedbackReport> {
  return apiFetch<FeedbackReport>(`/feedback/${encodeURIComponent(reportId)}`);
}

/** 404 when the draft is another user's, expired, unknown, or already sent or discarded. */
export async function fetchFeedbackDraft(draftId: string): Promise<FeedbackDraft> {
  return apiFetch<FeedbackDraft>(`/feedback/drafts/${encodeURIComponent(draftId)}`);
}

/** The caller's unexpired drafts, newest first. */
export async function listFeedbackDrafts(): Promise<FeedbackDraftSummary[]> {
  const { drafts } = await apiFetch<{ drafts: FeedbackDraftSummary[] }>('/feedback/drafts');
  return drafts;
}

/** Deletes one of the caller's drafts unsent; 404 under the same conditions as fetchFeedbackDraft. */
export async function discardFeedbackDraft(draftId: string): Promise<void> {
  return apiFetch<void>(`/feedback/drafts/${encodeURIComponent(draftId)}`, { method: 'DELETE' });
}

export async function addFeedbackFollowup(reportId: string, body: string): Promise<FeedbackReport> {
  return apiFetch<FeedbackReport>(`/feedback/${encodeURIComponent(reportId)}/followups`, {
    method: 'POST',
    body: JSON.stringify({ body }),
  });
}

export async function listTriageFeedback(
  filters: TriageFilters,
  page: ReportPageParams,
): Promise<ReportPage<TriageSummary> & { notice: string }> {
  return apiFetch<ReportPage<TriageSummary> & { notice: string }>(
    `/triage/feedback${feedbackQuery({ ...filters, ...page })}`,
  );
}

export async function fetchTriageReport(reportId: string): Promise<TriageReport> {
  return apiFetch<TriageReport>(`/triage/feedback/${encodeURIComponent(reportId)}`);
}

export async function updateTriageFeedback(
  reportId: string,
  change: TriageChange,
): Promise<TriageReport> {
  return apiFetch<TriageReport>(`/triage/feedback/${encodeURIComponent(reportId)}`, {
    method: 'PATCH',
    body: JSON.stringify(change),
  });
}
