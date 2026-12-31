/**
 * Tests for the OIDC wrapper. Each test imports a fresh copy of ../auth
 * (via vi.resetModules() + dynamic import) because the module caches its
 * runtime-config fetch and UserManager in module-level singletons — reusing
 * one import across tests would leak state between them.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { DEFAULT_BRANDING } from '../branding';
import { SUPPORT_CONTACT_FALLBACK } from '../supportContact';

const realFetch = globalThis.fetch;

beforeEach(() => {
  vi.resetModules();
});

afterEach(() => {
  globalThis.fetch = realFetch;
  vi.doUnmock('oidc-client-ts');
});

function mockConfig(config: unknown) {
  globalThis.fetch = vi.fn().mockResolvedValue(
    new Response(JSON.stringify(config), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }),
  );
}

describe('auth — OIDC not configured (dev-bypass mode)', () => {
  beforeEach(() => {
    mockConfig({
      oidc: { issuer: '', clientId: '', scope: 'openid profile email' },
      brokerOrigin: '',
    });
  });

  it('getUser() resolves null without constructing a UserManager', async () => {
    const { getUser } = await import('../auth');
    await expect(getUser()).resolves.toBeNull();
  });

  it('isOidcConfigured() resolves false', async () => {
    const { isOidcConfigured } = await import('../auth');
    await expect(isOidcConfigured()).resolves.toBe(false);
  });

  it('getAccessToken() resolves null', async () => {
    const { getAccessToken } = await import('../auth');
    await expect(getAccessToken()).resolves.toBeNull();
  });

  it('login() and logout() warn and resolve without throwing', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { login, logout } = await import('../auth');
    await expect(login()).resolves.toBeUndefined();
    await expect(logout()).resolves.toBeUndefined();
    expect(warnSpy).toHaveBeenCalled();
  });

  it('startIdpLink() warns and resolves without throwing', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { startIdpLink } = await import('../auth');
    await expect(startIdpLink({ providerAlias: 'atlas-oidc' })).resolves.toBeUndefined();
    expect(warnSpy).toHaveBeenCalled();
  });

  it('handleCallback() rejects rather than crashing', async () => {
    const { handleCallback } = await import('../auth');
    await expect(handleCallback()).rejects.toThrow(/not configured/i);
  });

  it('getBrokerOrigin() falls back to window.location.origin when brokerOrigin is empty', async () => {
    const { getBrokerOrigin } = await import('../auth');
    await expect(getBrokerOrigin()).resolves.toBe(window.location.origin);
  });

  it('getBranding() falls back to DEFAULT_BRANDING when config.json has no branding field', async () => {
    const { getBranding } = await import('../auth');
    await expect(getBranding()).resolves.toEqual(DEFAULT_BRANDING);
  });
});

describe('auth — isFeedbackEnabled()', () => {
  it('is true when /config.json turns the feedback inbox on', async () => {
    mockConfig({
      oidc: { issuer: '', clientId: '', scope: 'openid' },
      brokerOrigin: '',
      features: { feedback: true },
    });
    const { isFeedbackEnabled } = await import('../auth');
    await expect(isFeedbackEnabled()).resolves.toBe(true);
  });

  it('is false when /config.json has no features field', async () => {
    mockConfig({ oidc: { issuer: '', clientId: '', scope: 'openid' }, brokerOrigin: '' });
    const { isFeedbackEnabled } = await import('../auth');
    await expect(isFeedbackEnabled()).resolves.toBe(false);
  });

  it('is false when /config.json is unreachable', async () => {
    globalThis.fetch = vi.fn().mockRejectedValue(new Error('network down'));
    const { isFeedbackEnabled } = await import('../auth');
    await expect(isFeedbackEnabled()).resolves.toBe(false);
  });
});

describe('auth — getSupportContact()', () => {
  it('resolves the support block of /config.json', async () => {
    mockConfig({
      oidc: { issuer: '', clientId: '', scope: 'openid' },
      brokerOrigin: '',
      support: { name: 'AF support', url: 'mailto:support@example.org' },
    });
    const { getSupportContact } = await import('../auth');
    await expect(getSupportContact()).resolves.toEqual({
      text: 'AF support',
      href: 'mailto:support@example.org',
    });
  });

  it('falls back to the neutral wording when /config.json has no support field', async () => {
    mockConfig({ oidc: { issuer: '', clientId: '', scope: 'openid' }, brokerOrigin: '' });
    const { getSupportContact } = await import('../auth');
    await expect(getSupportContact()).resolves.toEqual({ text: SUPPORT_CONTACT_FALLBACK });
  });

  it('falls back to the neutral wording when /config.json is unreachable', async () => {
    globalThis.fetch = vi.fn().mockRejectedValue(new Error('network down'));
    const { getSupportContact } = await import('../auth');
    await expect(getSupportContact()).resolves.toEqual({ text: SUPPORT_CONTACT_FALLBACK });
  });
});

describe('auth — /config.json unreachable', () => {
  it('degrades to unconfigured instead of throwing', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(new Response('', { status: 500 }));
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { getUser, isOidcConfigured } = await import('../auth');
    await expect(isOidcConfigured()).resolves.toBe(false);
    await expect(getUser()).resolves.toBeNull();
  });

  it('getBrokerOrigin() falls back to window.location.origin instead of throwing', async () => {
    globalThis.fetch = vi.fn().mockRejectedValue(new Error('network down'));
    const { getBrokerOrigin } = await import('../auth');
    await expect(getBrokerOrigin()).resolves.toBe(window.location.origin);
  });

  it('getBranding() falls back to DEFAULT_BRANDING instead of throwing', async () => {
    globalThis.fetch = vi.fn().mockRejectedValue(new Error('network down'));
    const { getBranding } = await import('../auth');
    await expect(getBranding()).resolves.toEqual(DEFAULT_BRANDING);
  });
});

describe('auth — OIDC configured', () => {
  const signinRedirect = vi.fn().mockResolvedValue(undefined);
  const signinSilent = vi.fn();
  const getUserMock = vi.fn();
  const signoutRedirect = vi.fn().mockResolvedValue(undefined);

  beforeEach(() => {
    signinRedirect.mockClear();
    signinSilent.mockClear();
    getUserMock.mockClear();
    signoutRedirect.mockClear();
    mockConfig({
      oidc: {
        issuer: 'https://kc.example.com/realms/test',
        clientId: 'test-client',
        scope: 'openid mcp-gateway',
      },
      brokerOrigin: 'https://mcp.example.com',
      branding: {
        shortName: 'Example AF Ops',
        fullName: '',
        facilityName: 'Example Analysis Facility',
        facilityUrl: 'https://af.example.org/',
        accentColor: '#800000',
        accentColorDark: '',
      },
    });
    // Plain `function` (not arrow) implementations — auth.ts calls both of
    // these with `new`, and mockImplementation with an arrow function isn't
    // a valid constructor.
    vi.doMock('oidc-client-ts', () => ({
      UserManager: vi.fn().mockImplementation(function (settings: unknown) {
        return {
          settings,
          signinRedirect,
          signinSilent,
          getUser: getUserMock,
          signoutRedirect,
        };
      }),
      WebStorageStateStore: vi.fn().mockImplementation(function (opts: unknown) {
        return opts;
      }),
    }));
  });

  it('isOidcConfigured() resolves true', async () => {
    const { isOidcConfigured } = await import('../auth');
    await expect(isOidcConfigured()).resolves.toBe(true);
  });

  it('login() calls signinRedirect with the current path as state', async () => {
    const { login } = await import('../auth');
    await login();
    expect(signinRedirect).toHaveBeenCalledWith(
      expect.objectContaining({
        state: expect.objectContaining({ returnUrl: expect.any(String) }),
      }),
    );
  });

  it('login() omits extraQueryParams when oidc.extraAuthorizeParams is not configured', async () => {
    const { login } = await import('../auth');
    await login();
    expect(signinRedirect).toHaveBeenCalledWith(
      expect.not.objectContaining({ extraQueryParams: expect.anything() }),
    );
  });

  it('login() forwards oidc.extraAuthorizeParams as extraQueryParams when configured', async () => {
    mockConfig({
      oidc: {
        issuer: 'https://kc.example.com/realms/test',
        clientId: 'test-client',
        scope: 'openid mcp-gateway',
        extraAuthorizeParams: { kc_idp_hint: 'oidc' },
      },
      brokerOrigin: 'https://mcp.example.com',
    });
    const { login } = await import('../auth');
    await login();
    expect(signinRedirect).toHaveBeenCalledWith(
      expect.objectContaining({ extraQueryParams: { kc_idp_hint: 'oidc' } }),
    );
  });

  it('startIdpLink() calls signinRedirect with the LINK_IDP query params and returnUrl', async () => {
    const { startIdpLink } = await import('../auth');
    await startIdpLink({ providerAlias: 'atlas-oidc', returnUrl: '/identities/' });
    expect(signinRedirect).toHaveBeenCalledWith({
      state: { returnUrl: '/identities/' },
      extraQueryParams: {
        kc_action: 'LINK_IDP',
        provider_id: 'atlas-oidc',
        max_age: '600',
      },
    });
  });

  it('startIdpLink() defaults returnUrl to the current path when omitted', async () => {
    const { startIdpLink } = await import('../auth');
    await startIdpLink({ providerAlias: 'atlas-oidc' });
    expect(signinRedirect).toHaveBeenCalledWith(
      expect.objectContaining({
        state: expect.objectContaining({ returnUrl: expect.any(String) }),
        extraQueryParams: expect.objectContaining({ provider_id: 'atlas-oidc' }),
      }),
    );
  });

  it('getAccessToken() returns the cached token when not expired', async () => {
    getUserMock.mockResolvedValue({ expired: false, access_token: 'live-token' });
    const { getAccessToken } = await import('../auth');
    await expect(getAccessToken()).resolves.toBe('live-token');
    expect(signinSilent).not.toHaveBeenCalled();
  });

  it('getAccessToken() renews via signinSilent() when expired', async () => {
    getUserMock.mockResolvedValue({ expired: true, access_token: 'stale-token' });
    signinSilent.mockResolvedValue({ access_token: 'fresh-token' });
    const { getAccessToken } = await import('../auth');
    await expect(getAccessToken()).resolves.toBe('fresh-token');
    expect(signinSilent).toHaveBeenCalledTimes(1);
  });

  it('renewAccessToken() returns null when signinSilent() throws', async () => {
    signinSilent.mockRejectedValue(new Error('no refresh token'));
    const { renewAccessToken } = await import('../auth');
    await expect(renewAccessToken()).resolves.toBeNull();
  });

  it('logout() calls signoutRedirect() on the UserManager', async () => {
    const { logout } = await import('../auth');
    await logout();
    expect(signoutRedirect).toHaveBeenCalledTimes(1);
  });

  it("getBrokerOrigin() returns /config.json's brokerOrigin", async () => {
    const { getBrokerOrigin } = await import('../auth');
    await expect(getBrokerOrigin()).resolves.toBe('https://mcp.example.com');
  });

  it('getBranding() returns configured fields and DEFAULT_BRANDING for one left empty', async () => {
    const { getBranding } = await import('../auth');
    await expect(getBranding()).resolves.toEqual({
      shortName: 'Example AF Ops',
      fullName: DEFAULT_BRANDING.fullName,
      facilityName: 'Example Analysis Facility',
      facilityUrl: 'https://af.example.org/',
      accentColor: '#800000',
    });
  });
});

describe('auth — safeReturnPath()', () => {
  it.each([
    ['/overview/', '/overview/'],
    ['/authorize/?ticket=abc.def', '/authorize/?ticket=abc.def'],
    ['/tokens/#connected-apps', '/tokens/#connected-apps'],
  ])('keeps the same-origin relative path %s', async (raw, expected) => {
    const { safeReturnPath } = await import('../auth');
    expect(safeReturnPath(raw)).toBe(expected);
  });

  it.each([
    ['an absolute URL', 'https://evil.example.org/'],
    ['a protocol-relative URL', '//evil.example.org/'],
    ['a backslash after the slash', '/\\evil.example.org/'],
    ['a backslash pair', '\\\\evil.example.org/'],
    ['a tab that browsers strip', '/\t/evil.example.org/'],
    ['a newline that browsers strip', '/\n/evil.example.org/'],
    ['a javascript: URL', 'javascript:alert(1)'],
    ['a relative path without a leading slash', 'overview/'],
    ['an empty string', ''],
    ['a non-string', 42],
    ['undefined', undefined],
  ])('falls back to /overview/ for %s', async (_label, raw) => {
    const { safeReturnPath } = await import('../auth');
    expect(safeReturnPath(raw)).toBe('/overview/');
  });
});

describe('auth — handleCallback() return path', () => {
  const signinRedirectCallback = vi.fn();

  beforeEach(() => {
    signinRedirectCallback.mockReset();
    mockConfig({
      oidc: {
        issuer: 'https://kc.example.com/realms/test',
        clientId: 'test-client',
        scope: 'openid mcp-gateway',
      },
      brokerOrigin: 'https://mcp.example.com',
    });
    vi.doMock('oidc-client-ts', () => ({
      UserManager: vi.fn().mockImplementation(function () {
        return { signinRedirectCallback };
      }),
      WebStorageStateStore: vi.fn().mockImplementation(function (opts: unknown) {
        return opts;
      }),
    }));
  });

  it('returns the stored same-origin path, query included', async () => {
    signinRedirectCallback.mockResolvedValue({ state: { returnUrl: '/authorize/?ticket=t1' } });
    const { handleCallback } = await import('../auth');
    await expect(handleCallback()).resolves.toBe('/authorize/?ticket=t1');
  });

  it('refuses a stored path that leaves the portal origin', async () => {
    signinRedirectCallback.mockResolvedValue({ state: { returnUrl: '//evil.example.org/' } });
    const { handleCallback } = await import('../auth');
    await expect(handleCallback()).resolves.toBe('/overview/');
  });
});
