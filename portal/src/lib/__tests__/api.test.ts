/**
 * Smoke tests for the typed broker API client.
 *
 * These are deliberately narrow — enough that `npm test` (and therefore
 * `pixi run -e portal test`) fails loudly if someone renames an exported
 * class or breaks the fetch contract. Expand these when we touch api.ts.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  APIError,
  AccessDeniedError,
  SessionExpiredError,
  clearIdentitiesCache,
  fetchCredmonStatus,
  fetchEntitlements,
  fetchPermissions,
  fetchDashboardSummary,
  fetchIdentities,
  fetchAdminMaintenanceStatus,
  fetchMaintenanceStatus,
  fetchOAuthConsent,
  fetchOAuth21AuthorizeUrl,
  fetchProxyStatus,
  fetchRateLimits,
  fetchServerTools,
  fetchX509Preflight,
  linkKrb5Keytab,
  listClientAuthorizations,
  listTokens,
  requestKrb5Ticket,
  requestProxy,
  mintToken,
  revokeAllCredentials,
  revokeClientAuthorization,
  revokeToken,
  runCredmonSync,
  setMaintenanceStatus,
  submitOAuthConsent,
  unlinkIdentity,
} from '../api';
import * as auth from '../auth';

// Stash + restore the real fetch. The tests below install a per-test mock.
const realFetch = globalThis.fetch;

// api.ts gets its Bearer from auth.ts, not from a cookie — mock the module so
// these tests control the token/renewal/config-detection outcomes directly
// instead of exercising the real oidc-client-ts + /config.json machinery.
vi.mock('../auth', () => ({
  getAccessToken: vi.fn(),
  renewAccessToken: vi.fn(),
  isOidcConfigured: vi.fn(),
}));

beforeEach(() => {
  vi.restoreAllMocks();
  // The fetchIdentities() cache is sessionStorage-backed — jsdom's
  // sessionStorage persists across tests in the same file, so clear it
  // explicitly rather than relying on per-test isolation.
  window.sessionStorage.clear();
  // Default: a configured environment with a valid token, matching most
  // tests below; individual tests override as needed.
  vi.mocked(auth.getAccessToken).mockResolvedValue('test-token');
  vi.mocked(auth.isOidcConfigured).mockResolvedValue(true);
  vi.mocked(auth.renewAccessToken).mockResolvedValue(null);
});

afterEach(() => {
  globalThis.fetch = realFetch;
});

// A fresh Response per call — a single shared instance would blow up on a
// second .json() read (the body stream is one-shot), which the identities
// cache tests below rely on triggering (TTL expiry, cache-clear) more than
// once against the same mock.
function mockJson(status: number, body: unknown) {
  return vi.fn().mockImplementation(() =>
    Promise.resolve(
      new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      }),
    ),
  );
}

describe('api client', () => {
  it('exports the error classes distinctly', () => {
    expect(new APIError(500, 'boom', 'x')).toBeInstanceOf(Error);
    expect(new SessionExpiredError()).toBeInstanceOf(Error);
    expect(new AccessDeniedError('denied', 'abc123')).toBeInstanceOf(Error);
    // Different classes so callers can discriminate with instanceof.
    expect(new SessionExpiredError()).not.toBeInstanceOf(APIError);
    expect(new AccessDeniedError('denied', 'abc123')).not.toBeInstanceOf(SessionExpiredError);
  });

  it('sends the access token as a Bearer header', async () => {
    globalThis.fetch = mockJson(200, {
      subject: 's',
      email: 'e',
      unixname: 'u',
      uid: 1,
      gid: 2,
      groups: [],
      providers: [],
    });
    await fetchIdentities();
    expect(globalThis.fetch).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({
        headers: expect.objectContaining({ Authorization: 'Bearer test-token' }),
      }),
    );
  });

  it('throws SessionExpiredError without hitting the network when there is no token', async () => {
    vi.mocked(auth.getAccessToken).mockResolvedValue(null);
    globalThis.fetch = vi.fn();
    await expect(fetchIdentities()).rejects.toBeInstanceOf(SessionExpiredError);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('proceeds without a token when OIDC is not configured (dev-bypass mode)', async () => {
    vi.mocked(auth.getAccessToken).mockResolvedValue(null);
    vi.mocked(auth.isOidcConfigured).mockResolvedValue(false);
    globalThis.fetch = mockJson(200, {
      subject: 's',
      email: 'e',
      unixname: 'u',
      uid: 1,
      gid: 2,
      groups: [],
      providers: [],
    });
    await expect(fetchIdentities()).resolves.toMatchObject({ email: 'e' });
    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(init.headers).not.toHaveProperty('Authorization');
  });

  it('retries once via silent renew on a 401, then succeeds', async () => {
    vi.mocked(auth.renewAccessToken).mockResolvedValue('renewed-token');
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response('', { status: 401 }))
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            subject: 's',
            email: 'e',
            unixname: 'u',
            uid: 1,
            gid: 2,
            groups: [],
            providers: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      );
    globalThis.fetch = fetchMock;
    await expect(fetchIdentities()).resolves.toMatchObject({ email: 'e' });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][1]).toMatchObject({
      headers: expect.objectContaining({ Authorization: 'Bearer renewed-token' }),
    });
  });

  it('throws SessionExpiredError when renewal fails and the retry still 401s', async () => {
    vi.mocked(auth.renewAccessToken).mockResolvedValue(null);
    globalThis.fetch = vi.fn().mockResolvedValue(new Response('', { status: 401 }));
    await expect(fetchIdentities()).rejects.toBeInstanceOf(SessionExpiredError);
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
  });

  it('throws AccessDeniedError (not SessionExpiredError) when the 401 carries an insufficient_scope detail', async () => {
    // The broker sends this shape (identity.py's TokenAudienceError) when a
    // token is validly signed but missing the expected audience — a
    // permanent, admin-only fix, not a stale session, so it must not be
    // presented as one.
    vi.mocked(auth.renewAccessToken).mockResolvedValue(null);
    globalThis.fetch = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: {
            error: 'insufficient_scope',
            message: 'Your account is not authorized yet. Quote this ID: abc123',
            request_id: 'abc123',
          },
        }),
        { status: 401, headers: { 'Content-Type': 'application/json' } },
      ),
    );
    const rejection = await fetchIdentities().catch((e) => e);
    expect(rejection).toBeInstanceOf(AccessDeniedError);
    expect(rejection).not.toBeInstanceOf(SessionExpiredError);
    expect(rejection.message).toBe('Your account is not authorized yet. Quote this ID: abc123');
    expect(rejection.requestId).toBe('abc123');
  });

  it('throws AccessDeniedError when a 403 says the user is not a platform member', async () => {
    // identity.py's NotAPlatformMemberError: the token is valid but the user
    // holds none of the broker's access groups, so every page would 403.
    globalThis.fetch = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: {
            error: 'not_a_platform_member',
            message: "You don't have access to this platform. Ask to join /example/af.",
          },
        }),
        { status: 403, headers: { 'Content-Type': 'application/json' } },
      ),
    );
    const rejection = await fetchIdentities().catch((e) => e);
    expect(rejection).toBeInstanceOf(AccessDeniedError);
    expect(rejection.message).toBe(
      "You don't have access to this platform. Ask to join /example/af.",
    );
  });

  it('leaves every other 403 as an APIError', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: 'This action requires the admin permission. Granted by membership in: af-admins.',
        }),
        {
          status: 403,
          headers: { 'Content-Type': 'application/json' },
        },
      ),
    );
    const rejection = await fetchIdentities().catch((e) => e);
    expect(rejection).toBeInstanceOf(APIError);
    expect(rejection.status).toBe(403);
  });

  it('returns the parsed body on 200', async () => {
    globalThis.fetch = mockJson(200, {
      subject: 's',
      email: 'e',
      unixname: 'u',
      uid: 1,
      gid: 2,
      groups: [],
      providers: [
        {
          id: 'atlas-iam',
          type: 'keycloak-brokered',
          display_name: 'ATLAS IAM',
          enables: 'VOMS proxy generation',
          linked: true,
          link_url: null,
          link_mechanism: 'redirect',
          proxy_expires_at: null,
        },
        {
          id: 'x509',
          type: 'x509',
          display_name: 'Grid certificate (x509)',
          enables: 'VOMS proxy minting for x509-authenticated backends',
          linked: true,
          link_url: null,
          link_mechanism: 'passphrase',
          proxy_expires_at: '2026-08-18T21:30:00+00:00',
        },
      ],
    });
    const result = await fetchIdentities();
    expect(result.email).toBe('e');
    expect(result.providers).toHaveLength(2);
    expect(result.providers[0]).toMatchObject({ id: 'atlas-iam', linked: true });
    expect(result.providers[1]).toMatchObject({
      id: 'x509',
      link_mechanism: 'passphrase',
      proxy_expires_at: '2026-08-18T21:30:00+00:00',
    });
  });

  it('raises APIError with the response body on non-2xx', async () => {
    globalThis.fetch = vi
      .fn()
      .mockResolvedValue(new Response('nope', { status: 500, statusText: 'Server Error' }));
    await expect(fetchIdentities()).rejects.toMatchObject({
      name: 'APIError',
      status: 500,
      body: 'nope',
    });
  });
});

describe('fetchIdentities() sessionStorage cache', () => {
  const identity = {
    subject: 's',
    email: 'e',
    unixname: 'u',
    uid: 1,
    gid: 2,
    groups: [],
    providers: [],
  };

  it('fetches from the broker and caches the response on first call', async () => {
    globalThis.fetch = mockJson(200, identity);
    await expect(fetchIdentities()).resolves.toMatchObject({ email: 'e' });
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    expect(window.sessionStorage.getItem('af-portal.identities')).not.toBeNull();
  });

  it('returns the cached response within the TTL without hitting the broker', async () => {
    globalThis.fetch = mockJson(200, identity);
    await fetchIdentities();
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);

    await expect(fetchIdentities()).resolves.toMatchObject({ email: 'e' });
    // Still just the one call from the first fetchIdentities() above.
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
  });

  it('re-fetches from the broker once the cache entry has expired', async () => {
    vi.useFakeTimers();
    try {
      globalThis.fetch = mockJson(200, identity);
      await fetchIdentities();
      expect(globalThis.fetch).toHaveBeenCalledTimes(1);

      vi.advanceTimersByTime(5 * 60 * 1000 + 1);

      await fetchIdentities();
      expect(globalThis.fetch).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('clears the cache when SessionExpiredError is thrown from any api call', async () => {
    globalThis.fetch = mockJson(200, identity);
    await fetchIdentities();
    expect(window.sessionStorage.getItem('af-portal.identities')).not.toBeNull();

    // Force a SessionExpiredError (no token, OIDC configured) from a
    // *different* endpoint than the one whose cache we're checking — this is
    // the "any api call" case, since fetchIdentities() itself would just
    // serve the still-fresh cache without ever reaching apiFetch().
    vi.mocked(auth.getAccessToken).mockResolvedValue(null);
    globalThis.fetch = vi.fn();
    await expect(fetchProxyStatus()).rejects.toBeInstanceOf(SessionExpiredError);
    expect(window.sessionStorage.getItem('af-portal.identities')).toBeNull();
  });

  it('clearIdentitiesCache() removes a populated cache entry', async () => {
    globalThis.fetch = mockJson(200, identity);
    await fetchIdentities();
    expect(window.sessionStorage.getItem('af-portal.identities')).not.toBeNull();

    clearIdentitiesCache();
    expect(window.sessionStorage.getItem('af-portal.identities')).toBeNull();

    await fetchIdentities();
    expect(globalThis.fetch).toHaveBeenCalledTimes(2);
  });
});

describe('fetchOAuth21AuthorizeUrl()', () => {
  // API_BASE is the same-origin '/v1' in tests, so the broker's origin is
  // the page's own.
  const LINK_URL = `${window.location.origin}/v1/oauth/authorize/rucio-mcp-atlas?return=%2Fidentities%2F`;

  it('refuses a link_url on another origin without sending the Bearer', async () => {
    globalThis.fetch = vi.fn();
    await expect(
      fetchOAuth21AuthorizeUrl(
        'https://attacker.example.org/v1/oauth/authorize/rucio-mcp-atlas?return=%2Fidentities%2F',
      ),
    ).rejects.toThrow(/not on the broker's origin/);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('accepts a link_url relative to the broker origin', async () => {
    globalThis.fetch = mockJson(200, { authorize_url: 'https://backend-as.example/authorize' });
    await expect(fetchOAuth21AuthorizeUrl('/v1/oauth/authorize/rucio-mcp-atlas')).resolves.toBe(
      'https://backend-as.example/authorize',
    );
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
  });

  it('sends the Bearer and Accept: application/json against the absolute link_url', async () => {
    globalThis.fetch = mockJson(200, {
      authorize_url: 'https://backend-as.example/authorize?client_id=x',
    });
    await fetchOAuth21AuthorizeUrl(LINK_URL);
    expect(globalThis.fetch).toHaveBeenCalledWith(
      LINK_URL,
      expect.objectContaining({
        headers: expect.objectContaining({
          Authorization: 'Bearer test-token',
          Accept: 'application/json',
        }),
      }),
    );
  });

  it('returns the authorize_url from the parsed JSON body', async () => {
    globalThis.fetch = mockJson(200, {
      authorize_url: 'https://backend-as.example/authorize?client_id=x',
    });
    await expect(fetchOAuth21AuthorizeUrl(LINK_URL)).resolves.toBe(
      'https://backend-as.example/authorize?client_id=x',
    );
  });

  it('raises APIError with the response body on non-2xx', async () => {
    globalThis.fetch = vi
      .fn()
      .mockResolvedValue(new Response('nope', { status: 503, statusText: 'Service Unavailable' }));
    await expect(fetchOAuth21AuthorizeUrl(LINK_URL)).rejects.toMatchObject({
      name: 'APIError',
      status: 503,
      body: 'nope',
    });
  });

  it('throws SessionExpiredError without hitting the network when there is no token', async () => {
    vi.mocked(auth.getAccessToken).mockResolvedValue(null);
    globalThis.fetch = vi.fn();
    await expect(fetchOAuth21AuthorizeUrl(LINK_URL)).rejects.toBeInstanceOf(SessionExpiredError);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });
});

describe('unlinkIdentity()', () => {
  it('sends a DELETE against /identities/link/{provider} with the Bearer', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    await unlinkIdentity('rucio-mcp-atlas');
    expect(globalThis.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/identities/link/rucio-mcp-atlas'),
      expect.objectContaining({
        method: 'DELETE',
        headers: expect.objectContaining({ Authorization: 'Bearer test-token' }),
      }),
    );
  });

  it('encodes the provider id in the URL path', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    await unlinkIdentity('a/b');
    expect(globalThis.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/identities/link/a%2Fb'),
      expect.anything(),
    );
  });

  it('resolves to undefined on a 204 response', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    await expect(unlinkIdentity('rucio-mcp-atlas')).resolves.toBeUndefined();
  });

  it('raises APIError with the response body on non-2xx (e.g. 501 for keycloak-brokered)', async () => {
    globalThis.fetch = vi
      .fn()
      .mockResolvedValue(
        new Response('not implemented', { status: 501, statusText: 'Not Implemented' }),
      );
    await expect(unlinkIdentity('atlas-iam')).rejects.toMatchObject({
      name: 'APIError',
      status: 501,
      body: 'not implemented',
    });
  });

  it('throws SessionExpiredError without hitting the network when there is no token', async () => {
    vi.mocked(auth.getAccessToken).mockResolvedValue(null);
    globalThis.fetch = vi.fn();
    await expect(unlinkIdentity('rucio-mcp-atlas')).rejects.toBeInstanceOf(SessionExpiredError);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });
});

describe('revokeAllCredentials()', () => {
  it('sends DELETE /v1/credential with the Bearer', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    await revokeAllCredentials();
    expect(globalThis.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/credential'),
      expect.objectContaining({
        method: 'DELETE',
        headers: expect.objectContaining({ Authorization: 'Bearer test-token' }),
      }),
    );
  });

  it('raises APIError with the response body on non-2xx', async () => {
    globalThis.fetch = vi
      .fn()
      .mockResolvedValue(new Response('nope', { status: 500, statusText: 'Server Error' }));
    await expect(revokeAllCredentials()).rejects.toMatchObject({
      name: 'APIError',
      status: 500,
      body: 'nope',
    });
  });
});

describe('fetchDashboardSummary()', () => {
  it('counts only linked providers, regardless of provider type', async () => {
    globalThis.fetch = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/identities')) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              subject: 's',
              email: 'e',
              unixname: 'u',
              uid: 1,
              gid: 2,
              groups: [],
              providers: [
                {
                  id: 'atlas-iam',
                  type: 'keycloak-brokered',
                  display_name: 'ATLAS IAM',
                  enables: '',
                  linked: true,
                  link_url: null,
                },
                {
                  id: 'rucio-mcp-atlas',
                  type: 'oauth21-direct',
                  display_name: 'Rucio (ATLAS)',
                  enables: '',
                  linked: false,
                  link_url: '/v1/oauth/authorize/rucio-mcp-atlas',
                },
                {
                  id: 'cern',
                  type: 'keycloak-brokered',
                  display_name: 'CERN SSO',
                  enables: '',
                  linked: true,
                  link_url: null,
                },
              ],
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        );
      }
      if (url.includes('/catalog')) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              servers: [
                {
                  name: 'rucio',
                  display_name: 'Rucio',
                  description: 'ATLAS distributed data management',
                  permission: 'read_data',
                  auth_type: 'bearer',
                  action_type: 'read',
                  credential_provider: 'atlas-iam',
                  tools: [],
                },
                {
                  name: 'docs',
                  display_name: 'Docs',
                  description: 'Facility documentation',
                  permission: '__none__',
                  auth_type: 'none',
                  action_type: 'read',
                  credential_provider: null,
                  tools: [],
                },
              ],
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        );
      }
      if (url.includes('/tokens')) {
        return Promise.resolve(
          new Response(
            JSON.stringify([
              {
                lookup_id: 'a',
                name: 'active-1',
                note: null,
                created_at: '2024-01-01T00:00:00Z',
                expires_at: null,
                revoked_at: null,
                last_used_at: null,
                permission_grant: null,
              },
              {
                lookup_id: 'b',
                name: 'active-2',
                note: null,
                created_at: '2024-01-01T00:00:00Z',
                expires_at: null,
                revoked_at: null,
                last_used_at: null,
                permission_grant: null,
              },
              {
                lookup_id: 'c',
                name: 'revoked-1',
                note: null,
                created_at: '2024-01-01T00:00:00Z',
                expires_at: null,
                revoked_at: '2024-02-01T00:00:00Z',
                last_used_at: null,
                permission_grant: null,
              },
            ]),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify({ cached: false, voms_attributes: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
    });

    const summary = await fetchDashboardSummary();
    expect(summary.linkedCount).toBe(2);
    expect(summary.serverCount).toBe(2);
    expect(summary.activeTokenCount).toBe(2);
  });
});

describe('fetchDashboardSummary() service and token details', () => {
  it('carries service reachability counts and the soonest-expiring active token', async () => {
    const soon = new Date(Date.now() + 3 * 24 * 3600 * 1000).toISOString();
    const later = new Date(Date.now() + 60 * 24 * 3600 * 1000).toISOString();
    const token = (name: string, expires_at: string | null, revoked_at: string | null = null) => ({
      lookup_id: name,
      name,
      note: null,
      created_at: '2024-01-01T00:00:00Z',
      expires_at,
      revoked_at,
      last_used_at: null,
      permission_grant: null,
    });
    const server = (name: string, status: string) => ({
      name,
      display_name: `Display ${name}`,
      status,
      credential_provider: status === 'link_required' ? 'krb5' : 'atlas-oidc',
    });
    const body = (url: string): unknown => {
      if (url.includes('/identities')) {
        return {
          providers: [{ id: 'krb5', display_name: 'CERN Kerberos', link_mechanism: 'passphrase' }],
        };
      }
      if (url.includes('/catalog')) {
        return {
          servers: [
            server('a', 'available'),
            server('b', 'available'),
            server('c', 'link_required'),
            server('d', 'misconfigured'),
          ],
        };
      }
      if (url.includes('/tokens')) {
        return [
          token('later', later),
          token('soon', soon),
          token('gone', soon, '2024-02-01T00:00:00Z'),
        ];
      }
      return { cached: false, voms_attributes: [] };
    };
    globalThis.fetch = vi.fn((input: RequestInfo | URL) =>
      Promise.resolve(
        new Response(JSON.stringify(body(String(input))), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    );

    const summary = await fetchDashboardSummary();

    expect(summary.serverCount).toBe(4);
    expect(summary.reachableCount).toBe(2);
    expect(summary.needsLinkCount).toBe(1);
    expect(summary.needsLinkService).toBe('Display c');
    expect(summary.needsLinkAction).toEqual({
      label: expect.any(String),
      href: '/identities/#identity-card-krb5',
    });
    expect(summary.misconfiguredCount).toBe(1);
    expect(summary.unavailableCount).toBe(0);
    expect(summary.soonestExpiringToken).toEqual({ name: 'soon', expires_at: soon });
  });
});

describe('fetchDashboardSummary() rejected identities', () => {
  const run = async (providers: unknown[]) => {
    const body = (url: string): unknown => {
      if (url.includes('/identities')) return { providers };
      if (url.includes('/catalog')) return { servers: [] };
      if (url.includes('/tokens')) return [];
      return { cached: false, voms_attributes: [] };
    };
    globalThis.fetch = vi.fn((input: RequestInfo | URL) =>
      Promise.resolve(
        new Response(JSON.stringify(body(String(input))), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    );
    return fetchDashboardSummary();
  };

  it('counts identities the broker marks rejected, not linked ones', async () => {
    const summary = await run([
      { id: 'a', display_name: 'A', link_mechanism: 'redirect', linked: false, rejected: true },
      { id: 'b', display_name: 'B', link_mechanism: 'redirect', linked: true },
      { id: 'c', display_name: 'C', link_mechanism: 'redirect', linked: false },
    ]);
    expect(summary.rejectedIdentityCount).toBe(1);
    expect(summary.linkedCount).toBe(1);
  });

  it('counts none when the broker omits the field', async () => {
    const summary = await run([
      { id: 'a', display_name: 'A', link_mechanism: 'redirect', linked: false },
    ]);
    expect(summary.rejectedIdentityCount).toBe(0);
  });
});

describe('fetchDashboardSummary() rejected credentials', () => {
  const run = async (servers: unknown[]) => {
    const body = (url: string): unknown => {
      if (url.includes('/identities')) {
        return {
          providers: [
            { id: 'krb5', display_name: 'Kerberos ticket', link_mechanism: 'credential' },
            { id: 'atlas-oidc', display_name: 'ATLAS IAM', link_mechanism: 'redirect' },
          ],
        };
      }
      if (url.includes('/catalog')) return { servers };
      if (url.includes('/tokens')) return [];
      return { cached: false, voms_attributes: [] };
    };
    globalThis.fetch = vi.fn((input: RequestInfo | URL) =>
      Promise.resolve(
        new Response(JSON.stringify(body(String(input))), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    );
    return fetchDashboardSummary();
  };
  const server = (name: string, link_state: string | null | undefined, provider = 'krb5') => ({
    name,
    display_name: `Display ${name}`,
    status: 'link_required',
    link_state,
    credential_provider: provider,
  });

  it('counts a rejected service apart from not linked, naming its service, identity and action', async () => {
    const summary = await run([server('a', 'rejected'), server('b', 'not_linked', 'atlas-oidc')]);
    expect(summary.rejectedCount).toBe(1);
    expect(summary.rejectedService).toBe('Display a');
    expect(summary.rejectedIdentity).toBe('Kerberos ticket');
    expect(summary.rejectedAction).toEqual({
      label: 'Refresh ticket',
      href: '/identities/#identity-card-krb5',
    });
    expect(summary.needsLinkCount).toBe(1);
    expect(summary.needsLinkService).toBe('Display b');
  });

  it('counts an expired service apart from not linked, naming its service, identity and action', async () => {
    const summary = await run([server('a', 'expired'), server('b', 'not_linked', 'atlas-oidc')]);
    expect(summary.expiredCount).toBe(1);
    expect(summary.expiredService).toBe('Display a');
    expect(summary.expiredAction).toEqual({
      label: 'Refresh ticket',
      href: '/identities/#identity-card-krb5',
    });
    expect(summary.rejectedCount).toBe(0);
    expect(summary.needsLinkCount).toBe(1);
    expect(summary.needsLinkService).toBe('Display b');
  });

  it.each([null, undefined])(
    'treats link_state %s as not linked, never rejected',
    async (state) => {
      const summary = await run([server('a', state)]);
      expect(summary.rejectedCount).toBe(0);
      expect(summary.rejectedService).toBeNull();
      expect(summary.rejectedIdentity).toBeNull();
      expect(summary.rejectedAction).toBeNull();
      expect(summary.needsLinkCount).toBe(1);
    },
  );

  it('offers no action when several rejected services need different identities', async () => {
    const summary = await run([server('a', 'rejected'), server('b', 'rejected', 'atlas-oidc')]);
    expect(summary.rejectedCount).toBe(2);
    expect(summary.rejectedService).toBeNull();
    expect(summary.rejectedAction).toBeNull();
  });
});

describe('fetchDashboardSummary() proxy renewal', () => {
  const identities = (providers: unknown[]) =>
    vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      let body: unknown = { cached: false, voms_attributes: [] };
      if (url.includes('/identities')) body = { providers };
      else if (url.includes('/catalog')) body = { servers: [] };
      else if (url.includes('/tokens')) body = [];
      return Promise.resolve(
        new Response(JSON.stringify(body), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
    });
  const x509 = (mode: string | null) => ({
    id: 'x509',
    link_mechanism: 'passphrase',
    linked: true,
    x509_link_mode: mode,
  });

  it('reports that the proxy renews itself when the x509 link is auto-renew', async () => {
    globalThis.fetch = identities([x509('auto-renew')]);
    expect((await fetchDashboardSummary()).proxyAutoRenews).toBe(true);
  });

  it('reports that it does not for an until-expiry link, an unlinked entry or no x509 provider', async () => {
    globalThis.fetch = identities([x509('until-expiry')]);
    expect((await fetchDashboardSummary()).proxyAutoRenews).toBe(false);
    window.sessionStorage.clear();
    globalThis.fetch = identities([x509(null)]);
    expect((await fetchDashboardSummary()).proxyAutoRenews).toBe(false);
    window.sessionStorage.clear();
    globalThis.fetch = identities([]);
    expect((await fetchDashboardSummary()).proxyAutoRenews).toBe(false);
  });
});

describe('permissions client (issue #144 step 4: permission PATs)', () => {
  it('fetchPermissions returns the parsed grants and the callers raw groups', async () => {
    globalThis.fetch = mockJson(200, {
      subject: 'sub-abc',
      groups: ['atlas', 'af-admins'],
      grants: [
        { permission: 'read_data', targets: ['rucio'], action_types: ['read'] },
        { permission: 'submit_jobs', targets: ['panda'], action_types: ['state_change'] },
      ],
    });

    const result = await fetchPermissions();

    expect(result.subject).toBe('sub-abc');
    expect(result.groups).toEqual(['atlas', 'af-admins']);
    expect(result.grants.map((g) => g.permission)).toEqual(['read_data', 'submit_jobs']);
  });

  it('fetchEntitlements returns the static group -> permission table', async () => {
    globalThis.fetch = mockJson(200, {
      group_permissions: {
        atlas: ['read_data', 'submit_jobs'],
        'af-admins': ['admin'],
      },
    });

    const result = await fetchEntitlements();

    expect(result.group_permissions.atlas).toEqual(['read_data', 'submit_jobs']);
    expect(result.group_permissions['af-admins']).toEqual(['admin']);
  });

  it('fetchRateLimits returns the rules with the caller usage of each', async () => {
    const fetchMock = mockJson(200, {
      usage_available: true,
      unlisted_services: ['jhub'],
      rate_limits: [
        {
          action_type: 'state_change',
          tool: null,
          limit: 60,
          window_seconds: 300,
          used: 12,
          resets_in_seconds: 180,
          tools: ['condor_submit_job'],
          tool_count: 1,
        },
      ],
    });
    globalThis.fetch = fetchMock;

    const result = await fetchRateLimits();

    expect(String(fetchMock.mock.calls[0][0])).toContain('/v1/rate-limits');
    expect(result.usage_available).toBe(true);
    expect(result.rate_limits[0].used).toBe(12);
    expect(result.rate_limits[0].tools).toEqual(['condor_submit_job']);
    expect(result.unlisted_services).toEqual(['jhub']);
  });
});

describe('tokens client (issue #144 step 2a: broker-issued identity PAT)', () => {
  it('mintToken posts name and returns the one-shot token', async () => {
    const fetchMock = mockJson(200, {
      token: 'mcp_pat_abc123_fake-secret',
      lookup_id: 'abc123',
      created_at: '2026-07-21T00:00:00+00:00',
      expires_at: '2026-10-19T00:00:00+00:00',
      name: 'claude-desktop',
      note: null,
    });
    globalThis.fetch = fetchMock;

    const result = await mintToken('claude-desktop');

    expect(result.token).toBe('mcp_pat_abc123_fake-secret');
    expect(result.lookup_id).toBe('abc123');
    const [, init] = fetchMock.mock.calls[0];
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({ name: 'claude-desktop' });
  });

  it('mintToken omits name when not provided', async () => {
    const fetchMock = mockJson(200, {
      token: 't',
      lookup_id: 'lookup-2',
      created_at: '2026-07-21T00:00:00+00:00',
      expires_at: '2026-10-19T00:00:00+00:00',
      name: 'mcp-20260721-lookup2a',
      note: null,
    });
    globalThis.fetch = fetchMock;

    await mintToken();

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({});
  });

  it('mintToken passes expiresInDays through as expires_in_days', async () => {
    const fetchMock = mockJson(200, {
      token: 't',
      lookup_id: 'lookup-3',
      created_at: '2026-07-21T00:00:00+00:00',
      expires_at: '2026-07-28T00:00:00+00:00',
      name: 'x',
      note: null,
    });
    globalThis.fetch = fetchMock;

    await mintToken('x', undefined, 7);

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({ name: 'x', expires_in_days: 7 });
  });

  it('mintToken passes neverExpires through as never_expires', async () => {
    const fetchMock = mockJson(200, {
      token: 't',
      lookup_id: 'lookup-4',
      created_at: '2026-07-21T00:00:00+00:00',
      expires_at: null,
      name: 'x',
      note: null,
    });
    globalThis.fetch = fetchMock;

    await mintToken('x', undefined, undefined, true);

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({ name: 'x', never_expires: true });
  });

  it('listTokens returns the parsed array and never a token value', async () => {
    globalThis.fetch = mockJson(200, [
      {
        lookup_id: 'lookup-1',
        name: 'claude-desktop',
        note: null,
        created_at: '2026-07-21T00:00:00+00:00',
        expires_at: '2026-10-19T00:00:00+00:00',
        revoked_at: null,
        last_used_at: null,
        permission_grant: null,
      },
    ]);

    const rows = await listTokens();
    expect(rows).toHaveLength(1);
    expect(rows[0].revoked_at).toBeNull();
    expect(rows[0].last_used_at).toBeNull();
    expect(rows[0].permission_grant).toBeNull();
    expect(rows[0]).not.toHaveProperty('token');
  });

  it("listTokens surfaces a permission PAT row's scoped permission_grant", async () => {
    globalThis.fetch = mockJson(200, [
      {
        lookup_id: 'lookup-scoped',
        name: 'ci-bot',
        note: null,
        created_at: '2026-07-21T00:00:00+00:00',
        expires_at: '2026-10-19T00:00:00+00:00',
        revoked_at: null,
        last_used_at: null,
        permission_grant: ['read_data', 'submit_jobs'],
      },
    ]);

    const rows = await listTokens();
    expect(rows[0].permission_grant).toEqual(['read_data', 'submit_jobs']);
  });

  it('mintToken passes permissions through and returns the resulting permission_grant', async () => {
    const fetchMock = mockJson(200, {
      token: 't',
      lookup_id: 'lookup-5',
      created_at: '2026-07-21T00:00:00+00:00',
      expires_at: '2026-10-19T00:00:00+00:00',
      name: 'ci-bot',
      note: null,
      permission_grant: ['read_data'],
    });
    globalThis.fetch = fetchMock;

    const result = await mintToken('ci-bot', undefined, undefined, undefined, ['read_data']);

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({
      name: 'ci-bot',
      permissions: ['read_data'],
    });
    expect(result.permission_grant).toEqual(['read_data']);
  });

  it('mintToken omits permissions when not provided', async () => {
    const fetchMock = mockJson(200, {
      token: 't',
      lookup_id: 'lookup-6',
      created_at: '2026-07-21T00:00:00+00:00',
      expires_at: '2026-10-19T00:00:00+00:00',
      name: 'x',
      note: null,
      permission_grant: null,
    });
    globalThis.fetch = fetchMock;

    await mintToken('x');

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({ name: 'x' });
  });

  it('revokeToken DELETEs the lookup_id-scoped path', async () => {
    const fetchMock = mockJson(200, { lookup_id: 'lookup-1', revoked: true });
    globalThis.fetch = fetchMock;

    await revokeToken('lookup-1');

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/tokens/lookup-1');
    expect(init.method).toBe('DELETE');
  });

  it('revokeToken URL-encodes the lookup_id', async () => {
    const fetchMock = mockJson(200, { lookup_id: 'weird/id', revoked: true });
    globalThis.fetch = fetchMock;

    await revokeToken('weird/id');

    const [url] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/tokens/weird%2Fid');
  });

  it('mintToken maps a 401 to SessionExpiredError', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(new Response('', { status: 401 }));
    await expect(mintToken()).rejects.toBeInstanceOf(SessionExpiredError);
  });
});

describe('requestProxy() custody consent', () => {
  it('sends remember: true by default (hands-free renewal preserved)', async () => {
    globalThis.fetch = mockJson(201, {
      dn: '/CN=x',
      voms_attributes: [],
      expires_at: '2026-08-27T00:00:00+00:00',
      remaining_seconds: 100,
    });
    await requestProxy('hunter2');
    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toMatchObject({
      passphrase: 'hunter2',
      remember: true,
    });
  });

  it('sends remember: false when the user unchecks the consent box', async () => {
    globalThis.fetch = mockJson(201, {
      dn: '/CN=x',
      voms_attributes: [],
      expires_at: '2026-08-27T00:00:00+00:00',
      remaining_seconds: 100,
    });
    await requestProxy('hunter2', false);
    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toMatchObject({ remember: false });
  });

  it('does not send a voms field (the broker takes the VO from its configuration)', async () => {
    globalThis.fetch = mockJson(201, {
      dn: '/CN=x',
      voms_attributes: [],
      expires_at: '2026-08-27T00:00:00+00:00',
      remaining_seconds: 100,
    });
    await requestProxy('hunter2');
    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).not.toHaveProperty('voms');
  });

  it('does not send a valid field (the broker takes the lifetime from its configuration)', async () => {
    globalThis.fetch = mockJson(201, {
      dn: '/CN=x',
      voms_attributes: [],
      expires_at: '2026-08-27T00:00:00+00:00',
      remaining_seconds: 100,
    });
    await requestProxy('hunter2');
    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).not.toHaveProperty('valid');
  });
});

describe('requestKrb5Ticket', () => {
  it('POSTs username/password and returns ticket metadata', async () => {
    globalThis.fetch = mockJson(201, {
      target: 'condor',
      principal: 'auser@ATLAS.EXAMPLE.ORG',
      realm: 'ATLAS.EXAMPLE.ORG',
      expires_at: '2026-09-04T00:00:00+00:00',
      remaining_seconds: 86400,
      renew_until: '2026-09-10T00:00:00+00:00',
    });

    const result = await requestKrb5Ticket('auser', 'hunter2');

    const [url, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(String(url)).toContain('/krb5/ticket');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      username: 'auser',
      password: 'hunter2',
    });
    expect(result).toEqual({
      target: 'condor',
      principal: 'auser@ATLAS.EXAMPLE.ORG',
      realm: 'ATLAS.EXAMPLE.ORG',
      expires_at: '2026-09-04T00:00:00+00:00',
      remaining_seconds: 86400,
      renew_until: '2026-09-10T00:00:00+00:00',
    });
  });

  it('includes target/lifetime/renewable_lifetime in the body when supplied', async () => {
    globalThis.fetch = mockJson(201, {
      target: 'condor',
      principal: 'auser@ATLAS.EXAMPLE.ORG',
      realm: 'ATLAS.EXAMPLE.ORG',
      expires_at: '2026-09-04T00:00:00+00:00',
      remaining_seconds: 86400,
      renew_until: null,
    });

    await requestKrb5Ticket('auser', 'hunter2', 'condor', '24h', '7d');

    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      username: 'auser',
      password: 'hunter2',
      target: 'condor',
      lifetime: '24h',
      renewable_lifetime: '7d',
    });
  });

  it.each([400, 403, 422, 429, 502])(
    'raises APIError with the response body on a %i response',
    async (status) => {
      globalThis.fetch = vi
        .fn()
        .mockResolvedValue(new Response('nope', { status, statusText: 'Error' }));
      await expect(requestKrb5Ticket('auser', 'wrong')).rejects.toMatchObject({
        name: 'APIError',
        status,
        body: 'nope',
      });
    },
  );
});

describe('linkKrb5Keytab', () => {
  it('POSTs username/keytab_b64 and returns ticket metadata', async () => {
    globalThis.fetch = mockJson(201, {
      target: 'condor',
      principal: 'auser@ATLAS.EXAMPLE.ORG',
      realm: 'ATLAS.EXAMPLE.ORG',
      expires_at: '2026-09-04T00:00:00+00:00',
      remaining_seconds: 86400,
      renew_until: '2026-09-10T00:00:00+00:00',
    });

    const result = await linkKrb5Keytab('auser', 'a2V5dGFi');

    const [url, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(String(url)).toContain('/krb5/keytab');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      username: 'auser',
      keytab_b64: 'a2V5dGFi',
    });
    expect(result).toEqual({
      target: 'condor',
      principal: 'auser@ATLAS.EXAMPLE.ORG',
      realm: 'ATLAS.EXAMPLE.ORG',
      expires_at: '2026-09-04T00:00:00+00:00',
      remaining_seconds: 86400,
      renew_until: '2026-09-10T00:00:00+00:00',
    });
  });

  it('includes target/lifetime/renewable_lifetime in the body when supplied', async () => {
    globalThis.fetch = mockJson(201, {
      target: 'condor',
      principal: 'auser@ATLAS.EXAMPLE.ORG',
      realm: 'ATLAS.EXAMPLE.ORG',
      expires_at: '2026-09-04T00:00:00+00:00',
      remaining_seconds: 86400,
      renew_until: null,
    });

    await linkKrb5Keytab('auser', 'a2V5dGFi', 'condor', '24h', '7d');

    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      username: 'auser',
      keytab_b64: 'a2V5dGFi',
      target: 'condor',
      lifetime: '24h',
      renewable_lifetime: '7d',
    });
  });

  it.each([400, 403, 422, 429, 502])(
    'raises APIError with the response body on a %i response',
    async (status) => {
      globalThis.fetch = vi
        .fn()
        .mockResolvedValue(new Response('nope', { status, statusText: 'Error' }));
      await expect(linkKrb5Keytab('auser', 'a2V5dGFi')).rejects.toMatchObject({
        name: 'APIError',
        status,
        body: 'nope',
      });
    },
  );
});

describe('fetchX509Preflight()', () => {
  it('GETs /x509/preflight and returns the checklist verbatim', async () => {
    const body = {
      unixname: 'auser',
      root: '/home/auser/.globus',
      ok: false,
      checks: [
        {
          name: 'userkey',
          path: '/home/auser/.globus/userkey.pem',
          exists: true,
          mode: '0644',
          readable_by_service: true,
          ok: false,
          detail: 'run: chmod 400 ~/.globus/userkey.pem',
        },
      ],
    };
    globalThis.fetch = mockJson(200, body);
    await expect(fetchX509Preflight()).resolves.toEqual(body);
    const [url] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/x509/preflight');
  });
});

describe('fetchServerTools()', () => {
  it('GETs the per-backend tools path and returns the listing verbatim', async () => {
    const body = {
      name: 'rucio',
      display_name: 'Rucio',
      description: 'ATLAS data management',
      status: 'ok',
      status_detail: 'Methods listed.',
      tools: [{ name: 'rucio_list_dids', description: 'List DIDs.', action_type: 'read' }],
    };
    globalThis.fetch = mockJson(200, body);
    await expect(fetchServerTools('rucio')).resolves.toEqual(body);
    const [url] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/catalog/rucio/tools');
  });

  it('URL-encodes the backend name', async () => {
    globalThis.fetch = mockJson(200, {
      name: 'a/b',
      display_name: 'A/B',
      description: '',
      status: 'unavailable',
      status_detail: 'Temporarily unavailable. Try again shortly.',
      tools: [],
    });
    await fetchServerTools('a/b');
    const [url] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/catalog/a%2Fb/tools');
  });
});

describe('fetchMaintenanceStatus()', () => {
  it('GETs /admin/maintenance and returns the status verbatim', async () => {
    const body = { enabled: true, reason: 'upgrade', enabled_by: 'sub-1', enabled_at: 123.4 };
    globalThis.fetch = mockJson(200, body);
    await expect(fetchMaintenanceStatus()).resolves.toEqual(body);
    const [url] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/admin/maintenance');
  });

  it('sends no Authorization header even when a Bearer is available', async () => {
    globalThis.fetch = mockJson(200, {
      enabled: false,
      reason: null,
      enabled_by: null,
      enabled_at: null,
    });
    await fetchMaintenanceStatus();
    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect((init?.headers as Record<string, string> | undefined)?.Authorization).toBeUndefined();
  });

  it('succeeds with no session at all, unlike every authFetch-backed call', async () => {
    // The whole point of this route: a visitor with no valid (or renewable)
    // OIDC session must still be able to see the maintenance banner —
    // authFetch would throw SessionExpiredError before ever calling fetch()
    // in this exact scenario (see authFetch's early-exit branch).
    vi.mocked(auth.getAccessToken).mockResolvedValue(null);
    vi.mocked(auth.isOidcConfigured).mockResolvedValue(true);
    globalThis.fetch = mockJson(200, {
      enabled: false,
      reason: null,
      enabled_by: null,
      enabled_at: null,
    });
    await expect(fetchMaintenanceStatus()).resolves.toEqual({
      enabled: false,
      reason: null,
      enabled_by: null,
      enabled_at: null,
    });
  });

  it('raises APIError with the response body on non-2xx', async () => {
    globalThis.fetch = vi
      .fn()
      .mockResolvedValue(new Response('nope', { status: 500, statusText: 'Server Error' }));
    await expect(fetchMaintenanceStatus()).rejects.toMatchObject({
      name: 'APIError',
      status: 500,
    });
  });

  it('propagates a raw network failure (DNS/connection error) rather than swallowing it', async () => {
    // The exact scenario the banner exists for -- a real fetch() rejection,
    // not merely a non-2xx response. Same pattern as auth.test.ts's
    // getBrokerOrigin() network-failure test.
    globalThis.fetch = vi.fn().mockRejectedValue(new Error('network down'));
    await expect(fetchMaintenanceStatus()).rejects.toThrow('network down');
  });
});

describe('fetchAdminMaintenanceStatus()', () => {
  it('GETs /admin/maintenance with a Bearer and returns who enabled it', async () => {
    // Only an admin's bearer gets the enabled_by* fields back non-null.
    const body = {
      enabled: true,
      reason: 'upgrade',
      enabled_by: 'sub-1',
      enabled_at: 123.4,
      enabled_by_unixname: 'gstark',
      enabled_by_email: 'gstark@example.org',
      enabled_by_display_name: 'Ada Admin',
    };
    globalThis.fetch = mockJson(200, body);
    await expect(fetchAdminMaintenanceStatus()).resolves.toEqual(body);
    const [url, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/admin/maintenance');
    expect(init.method ?? 'GET').toBe('GET');
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer test-token');
  });
});

describe('setMaintenanceStatus()', () => {
  it('POSTs enabled/reason to /admin/maintenance with a Bearer and returns the status', async () => {
    const body = { enabled: true, reason: 'upgrade', enabled_by: 'sub-1', enabled_at: 123.4 };
    globalThis.fetch = mockJson(200, body);
    await expect(setMaintenanceStatus(true, 'upgrade')).resolves.toEqual(body);
    const [url, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/admin/maintenance');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({ enabled: true, reason: 'upgrade' });
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer test-token');
  });

  it('omits reason from the body when not supplied', async () => {
    globalThis.fetch = mockJson(200, {
      enabled: false,
      reason: null,
      enabled_by: null,
      enabled_at: null,
    });
    await setMaintenanceStatus(false);
    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ enabled: false });
  });

  it('raises APIError on a 403 (non-admin caller)', async () => {
    globalThis.fetch = vi
      .fn()
      .mockResolvedValue(
        new Response('{"detail":"forbidden"}', { status: 403, statusText: 'Forbidden' }),
      );
    await expect(setMaintenanceStatus(true)).rejects.toMatchObject({
      name: 'APIError',
      status: 403,
    });
  });

  it('raises APIError on a 409 (concurrent admin write)', async () => {
    globalThis.fetch = vi
      .fn()
      .mockResolvedValue(
        new Response('{"detail":"conflict"}', { status: 409, statusText: 'Conflict' }),
      );
    await expect(setMaintenanceStatus(true)).rejects.toMatchObject({
      name: 'APIError',
      status: 409,
    });
  });
});

describe('fetchCredmonStatus()', () => {
  it('GETs /admin/credmon with a Bearer and returns the status verbatim', async () => {
    const body = {
      enabled: true,
      kinds: ['krb5'],
      service_prefix: 'af_',
      interval_seconds: 14400.0,
      last_run: null,
    };
    globalThis.fetch = mockJson(200, body);
    await expect(fetchCredmonStatus()).resolves.toEqual(body);
    const [url, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/admin/credmon');
    expect(init?.method ?? 'GET').toBe('GET');
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer test-token');
  });

  it('raises APIError on a 403 (non-admin caller)', async () => {
    globalThis.fetch = vi
      .fn()
      .mockResolvedValue(
        new Response('{"detail":"forbidden"}', { status: 403, statusText: 'Forbidden' }),
      );
    await expect(fetchCredmonStatus()).rejects.toMatchObject({ name: 'APIError', status: 403 });
  });
});

describe('runCredmonSync()', () => {
  it('POSTs /admin/credmon/sync with a Bearer and returns the cycle result', async () => {
    const body = {
      outcome: 'success',
      trigger: 'manual',
      holder: 'broker-pod-abc:1',
      started_at: 1759420000.0,
      finished_at: 1759420003.2,
      last_success_at: 1759420003.2,
      stored: { krb5: 12 },
      not_linked: { krb5: 3 },
      skipped_no_posix: {},
      not_entitled: {},
      failed: {},
      removed: {},
      errors: [],
      errors_truncated: 0,
    };
    globalThis.fetch = mockJson(200, body);
    await expect(runCredmonSync()).resolves.toEqual(body);
    const [url, init] = vi.mocked(globalThis.fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/admin/credmon/sync');
    expect(init.method).toBe('POST');
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer test-token');
  });

  it.each([
    [404, 'Not Found'],
    [409, 'Conflict'],
  ])('raises APIError carrying the body on a %i', async (status, statusText) => {
    const detail =
      '{"detail":"A credmon sync cycle is already running (the scheduled job or another replica) -- retry shortly."}';
    globalThis.fetch = vi.fn().mockResolvedValue(new Response(detail, { status, statusText }));
    await expect(runCredmonSync()).rejects.toMatchObject({
      name: 'APIError',
      status,
      body: detail,
    });
  });
});

describe('MCP OAuth consent client', () => {
  const CLIENT_ID = 'https://client.example.org/oauth/metadata.json';

  it('fetchOAuthConsent GETs /oauth/consent with the ticket URL-encoded', async () => {
    const fetchMock = mockJson(200, { client_id: CLIENT_ID });
    globalThis.fetch = fetchMock;

    await expect(fetchOAuthConsent('a+b/c=')).resolves.toEqual({ client_id: CLIENT_ID });

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toBe('/v1/oauth/consent?ticket=a%2Bb%2Fc%3D');
    expect(init?.method).toBeUndefined();
  });

  it('fetchOAuthConsent surfaces a 400 as an APIError carrying the detail', async () => {
    globalThis.fetch = mockJson(400, { detail: 'The consent request has expired.' });
    const err = await fetchOAuthConsent('t').catch((e: unknown) => e);
    expect(err).toBeInstanceOf(APIError);
    expect((err as APIError).status).toBe(400);
    expect((err as APIError).body).toContain('expired');
  });

  it('submitOAuthConsent POSTs an approval and resolves to the redirect_url', async () => {
    const fetchMock = mockJson(200, { redirect_url: 'http://127.0.0.1:5000/cb?code=c&state=s' });
    globalThis.fetch = fetchMock;

    await expect(
      submitOAuthConsent({
        ticket: 't',
        decision: 'approve',
        permissions: ['rucio:read'],
        expires_in_days: 30,
      }),
    ).resolves.toBe('http://127.0.0.1:5000/cb?code=c&state=s');

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toBe('/v1/oauth/consent');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      ticket: 't',
      decision: 'approve',
      permissions: ['rucio:read'],
      expires_in_days: 30,
    });
  });

  it('submitOAuthConsent sends only the ticket and the decision for a denial', async () => {
    const fetchMock = mockJson(200, {
      redirect_url: 'http://127.0.0.1:5000/cb?error=access_denied',
    });
    globalThis.fetch = fetchMock;

    await submitOAuthConsent({ ticket: 't', decision: 'deny' });

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({ ticket: 't', decision: 'deny' });
  });

  it('listClientAuthorizations unwraps the authorizations list', async () => {
    const row = {
      client_id: CLIENT_ID,
      client_id_host: 'client.example.org',
      client_name: 'Example client',
      permissions: ['rucio:read'],
      expires_in_days: 30,
      approved_at: '2026-12-01T00:00:00Z',
      live_token_count: 1,
    };
    const fetchMock = mockJson(200, { authorizations: [row] });
    globalThis.fetch = fetchMock;

    await expect(listClientAuthorizations()).resolves.toEqual([row]);
    expect(String(fetchMock.mock.calls[0][0])).toBe('/v1/oauth/authorizations');
  });

  it('revokeClientAuthorization DELETEs the URL-encoded client_id and returns the count', async () => {
    const fetchMock = mockJson(200, { client_id: CLIENT_ID, revoked_token_count: 2 });
    globalThis.fetch = fetchMock;

    await expect(revokeClientAuthorization(CLIENT_ID)).resolves.toBe(2);

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toBe(
      '/v1/oauth/authorizations/https%3A%2F%2Fclient.example.org%2Foauth%2Fmetadata.json',
    );
    expect(init.method).toBe('DELETE');
  });
});
