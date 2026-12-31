/**
 * Component contract tests for ConnectedApps.vue — the Tokens page's list of
 * MCP clients the user approved on the consent screen, each with a Revoke app
 * action that deletes the approval and revokes the client's tokens. The
 * broker is mocked: the fixtures follow the GET/DELETE
 * /v1/oauth/authorizations contract in
 * docs/plans/2026-12-31-oauth-consent-design.md.
 */
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/api')>()),
  listClientAuthorizations: vi.fn(),
  revokeClientAuthorization: vi.fn(),
}));

import { listClientAuthorizations, revokeClientAuthorization } from '../../lib/api';
import type { ClientAuthorization } from '../../lib/api';
import ConnectedApps from '../ConnectedApps.vue';

const CLIENT_ID = 'https://client.example.org/oauth/metadata.json';

function app(overrides: Partial<ClientAuthorization> = {}): ClientAuthorization {
  return {
    client_id: CLIENT_ID,
    client_id_host: 'client.example.org',
    client_name: 'Example client',
    permissions: ['rucio:read', 'ami:read'],
    expires_in_days: 30,
    approved_at: '2026-11-02T10:00:00Z',
    live_token_count: 2,
    ...overrides,
  };
}

async function mountApps(apps: ClientAuthorization[]) {
  vi.mocked(listClientAuthorizations).mockResolvedValue(apps);
  const wrapper = mount(ConnectedApps, { attachTo: document.body });
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  vi.mocked(listClientAuthorizations).mockReset();
  vi.mocked(revokeClientAuthorization).mockReset();
});

afterEach(() => {
  document.body.innerHTML = '';
});

describe('ConnectedApps', () => {
  it('lists each app with its name, host, permissions, approval date and live tokens', async () => {
    const wrapper = await mountApps([app()]);

    const row = wrapper.get('tbody tr');
    expect(row.text()).toContain('Example client');
    expect(row.text()).toContain('client.example.org');
    expect(row.get('td[data-label="Permissions"]').text()).toBe('Ami: read, Rucio: read');
    expect(row.get('td[data-label="Approved"]').text()).toMatch(/2026/);
    expect(row.get('td[data-label="Live tokens"]').text()).toBe('2');
  });

  it('names an app that declares no name as unnamed', async () => {
    const wrapper = await mountApps([app({ client_name: null })]);

    expect(wrapper.get('tbody tr').text()).toContain('Unnamed app');
  });

  it('explains the section when no app is connected', async () => {
    const wrapper = await mountApps([]);

    expect(wrapper.find('table').exists()).toBe(false);
    expect(wrapper.text()).toContain('No connected apps');
  });

  it('revokes an app after confirmation, drops its row and tells the page', async () => {
    vi.mocked(revokeClientAuthorization).mockResolvedValue(2);
    const wrapper = await mountApps([app()]);

    await wrapper.get('button[aria-label="Revoke app Example client"]').trigger('click');
    expect(revokeClientAuthorization).not.toHaveBeenCalled();
    const confirm = wrapper.findAll('dialog button').find((b) => b.text() === 'Revoke app');
    await confirm!.trigger('click');
    await flushPromises();

    expect(revokeClientAuthorization).toHaveBeenCalledWith(CLIENT_ID);
    expect(wrapper.find('tbody tr').exists()).toBe(false);
    expect(wrapper.emitted('revoked')).toHaveLength(1);
  });

  it('keeps the row and shows a lasting error when the revoke fails', async () => {
    vi.mocked(revokeClientAuthorization).mockRejectedValue(new Error('broker unavailable'));
    const wrapper = await mountApps([app()]);

    await wrapper.get('button[aria-label="Revoke app Example client"]').trigger('click');
    const confirm = wrapper.findAll('dialog button').find((b) => b.text() === 'Revoke app');
    await confirm!.trigger('click');
    await flushPromises();

    expect(wrapper.find('tbody tr').exists()).toBe(true);
    expect(wrapper.get('[role="alert"]').text()).toContain('broker unavailable');
    expect(wrapper.emitted('revoked')).toBeUndefined();
  });
});
