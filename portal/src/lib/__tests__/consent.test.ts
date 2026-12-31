import { describe, expect, it } from 'vitest';
import type { OAuthConsentRequest } from '../api';
import { expiryChoices, initialExpiry, initialSelection } from '../consent';

function request(overrides: Partial<OAuthConsentRequest> = {}): OAuthConsentRequest {
  return {
    client_id: 'https://client.example.org/oauth/metadata.json',
    client_id_host: 'client.example.org',
    client_name: 'Example client',
    redirect_uri: 'http://127.0.0.1:5000/callback',
    redirect_host: '127.0.0.1',
    redirect_is_loopback: true,
    redirect_host_matches_client: false,
    available_permissions: [
      { permission: 'rucio:read', targets: [], action_types: ['read'] },
      { permission: 'rucio:write', targets: [], action_types: ['state_change'] },
    ],
    previous_approval: null,
    default_expires_in_days: 90,
    max_expires_in_days: 90,
    default_token_name: 'Example client',
    expires_at: '2026-12-31T21:10:00Z',
    ...overrides,
  };
}

describe('initialSelection', () => {
  it('checks every permission the user holds on a first approval', () => {
    expect([...initialSelection(request())].sort()).toEqual(['rucio:read', 'rucio:write']);
  });

  it('pre-fills a repeat from the stored approval, leaving out permissions no longer held', () => {
    const selection = initialSelection(
      request({
        previous_approval: {
          permissions: ['rucio:read', 'ami:read'],
          expires_in_days: 30,
          approved_at: '2026-12-01T00:00:00Z',
        },
      }),
    );
    expect([...selection]).toEqual(['rucio:read']);
  });
});

describe('initialExpiry', () => {
  it('starts at the default on a first approval', () => {
    expect(initialExpiry(request({ default_expires_in_days: 60 }))).toBe(60);
  });

  it('starts at the stored expiry on a repeat, capped at the maximum', () => {
    const previous = { permissions: [], approved_at: '2026-12-01T00:00:00Z' };
    expect(
      initialExpiry(request({ previous_approval: { ...previous, expires_in_days: 30 } })),
    ).toBe(30);
    expect(
      initialExpiry(request({ previous_approval: { ...previous, expires_in_days: 365 } })),
    ).toBe(90);
  });
});

describe('expiryChoices', () => {
  it('offers the standard lengths up to the maximum, which is always offered', () => {
    expect(expiryChoices(90, 90)).toEqual([7, 30, 90]);
    expect(expiryChoices(90, 365)).toEqual([7, 30, 90, 365]);
    expect(expiryChoices(14, 14)).toEqual([7, 14]);
  });

  it('includes the default and the selected value when they are not standard lengths', () => {
    expect(expiryChoices(45, 90, 20)).toEqual([7, 20, 30, 45, 90]);
  });

  it('never offers more than the maximum or less than one day', () => {
    expect(expiryChoices(3, 3)).toEqual([3]);
    expect(expiryChoices(90, 90, 400)).toEqual([7, 30, 90]);
    expect(expiryChoices(90, 90, 0)).toEqual([7, 30, 90]);
  });
});
