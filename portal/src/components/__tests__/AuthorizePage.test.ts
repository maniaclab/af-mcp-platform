/**
 * Component contract tests for AuthorizePage.vue, the /authorize consent
 * screen an MCP client's OAuth login lands on. The broker is mocked: the
 * fixtures follow the GET/POST /v1/oauth/consent contract in
 * docs/plans/2026-12-31-oauth-consent-design.md.
 */
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/api')>()),
  fetchOAuthConsent: vi.fn(),
  submitOAuthConsent: vi.fn(),
}));

vi.mock('../../lib/consent', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/consent')>()),
  leaveForClient: vi.fn(),
}));

import { APIError, AccessDeniedError, fetchOAuthConsent, submitOAuthConsent } from '../../lib/api';
import type { OAuthConsentRequest } from '../../lib/api';
import { leaveForClient } from '../../lib/consent';
import { NOTE_MAX_LENGTH } from '../../lib/tokenDisplay';
import AuthorizePage from '../AuthorizePage.vue';

const CLIENT_ID = 'https://client.example.org/oauth/metadata.json';

function consent(overrides: Partial<OAuthConsentRequest> = {}): OAuthConsentRequest {
  return {
    client_id: CLIENT_ID,
    client_id_host: 'client.example.org',
    client_name: 'Example client',
    redirect_uri: 'http://127.0.0.1:53412/callback',
    redirect_host: '127.0.0.1',
    redirect_is_loopback: true,
    redirect_host_matches_client: false,
    available_permissions: [
      { permission: 'rucio:read', targets: [], action_types: ['read'] },
      { permission: 'ami:read', targets: [], action_types: ['read'] },
      { permission: 'rucio:write', targets: [], action_types: ['read', 'state_change'] },
    ],
    previous_approval: null,
    default_expires_in_days: 90,
    max_expires_in_days: 90,
    default_token_name: 'Example client',
    expires_at: '2026-12-31T21:10:00Z',
    ...overrides,
  };
}

const REPEAT = {
  permissions: ['rucio:read'],
  expires_in_days: 30,
  approved_at: '2026-11-02T10:00:00Z',
};

async function mountPage(request: OAuthConsentRequest | Error = consent(), search = '?ticket=T1') {
  window.history.replaceState({}, '', `/authorize/${search}`);
  if (request instanceof Error) vi.mocked(fetchOAuthConsent).mockRejectedValue(request);
  else vi.mocked(fetchOAuthConsent).mockResolvedValue(request);
  const wrapper = mount(AuthorizePage, { attachTo: document.body });
  await flushPromises();
  return wrapper;
}

function checkbox(wrapper: Awaited<ReturnType<typeof mountPage>>, permission: string) {
  return wrapper.get(`#ac-perm-${permission.replace(':', '\\:')}`).element as HTMLInputElement;
}

function button(wrapper: Awaited<ReturnType<typeof mountPage>>, label: string) {
  const found = wrapper.findAll('button').find((b) => b.text() === label);
  if (!found) throw new Error(`no button labelled ${label}`);
  return found;
}

beforeEach(() => {
  vi.mocked(fetchOAuthConsent).mockReset();
  vi.mocked(submitOAuthConsent).mockReset();
  vi.mocked(leaveForClient).mockReset();
});

afterEach(() => {
  document.body.innerHTML = '';
});

describe('AuthorizePage — first approval', () => {
  it('loads the consent request for the ticket in the page URL', async () => {
    await mountPage(consent(), '?ticket=abc%2Bdef');
    expect(fetchOAuthConsent).toHaveBeenCalledWith('abc+def');
  });

  it('names the client as self-declared and shows its host as its identity', async () => {
    const wrapper = await mountPage();
    expect(wrapper.get('h1').text()).toBe('Authorize Example client');
    expect(wrapper.text()).toContain('(self-declared name)');
    expect(wrapper.get('[data-testid="client-host"]').text()).toBe('client.example.org');
    expect(wrapper.text()).not.toContain(CLIENT_ID);

    await wrapper.get('.disclosure__toggle').trigger('click');
    expect(wrapper.text()).toContain(CLIENT_ID);
  });

  it('says where the user returns and does not warn for a loopback redirect', async () => {
    const wrapper = await mountPage();
    expect(wrapper.text()).toContain('After you approve, you return to 127.0.0.1.');
    expect(wrapper.find('[data-testid="redirect-warning"]').exists()).toBe(false);
  });

  it('does not warn when the redirect host is the client host', async () => {
    const wrapper = await mountPage(
      consent({
        redirect_host: 'client.example.org',
        redirect_is_loopback: false,
        redirect_host_matches_client: true,
      }),
    );
    expect(wrapper.find('[data-testid="redirect-warning"]').exists()).toBe(false);
  });

  it('warns when the redirect host is neither the client host nor a loopback address', async () => {
    const wrapper = await mountPage(
      consent({
        redirect_uri: 'https://other.example.net/cb',
        redirect_host: 'other.example.net',
        redirect_is_loopback: false,
        redirect_host_matches_client: false,
      }),
    );
    const warning = wrapper.get('[data-testid="redirect-warning"]');
    expect(warning.text()).toContain('other.example.net');
    expect(warning.text()).toContain('client.example.org');
  });

  it('says the app is new and checks every permission, state-changing ones marked', async () => {
    const wrapper = await mountPage();
    expect(wrapper.text()).toContain('You have not authorized this app before.');
    for (const p of ['rucio:read', 'ami:read', 'rucio:write']) {
      expect(checkbox(wrapper, p).checked).toBe(true);
    }
    const stateChanging = wrapper
      .findAll('fieldset')
      .find((f) => f.text().includes('Rucio: write'));
    expect(stateChanging?.get('legend').text()).toBe('State-changing');
  });

  it('offers expiry lengths up to the maximum, the default selected, and never "never"', async () => {
    const wrapper = await mountPage();
    const select = wrapper.get('#ac-expiry').element as HTMLSelectElement;
    expect([...select.options].map((o) => o.value)).toEqual(['7', '30', '90']);
    expect(select.value).toBe('90');
    expect(wrapper.get('#ac-expiry').text()).not.toMatch(/never/i);
  });

  it('submits nothing on its own', async () => {
    await mountPage();
    expect(submitOAuthConsent).not.toHaveBeenCalled();
    expect(leaveForClient).not.toHaveBeenCalled();
  });

  it('disables Approve when no permission is checked', async () => {
    const wrapper = await mountPage();
    for (const p of ['rucio:read', 'ami:read', 'rucio:write']) {
      await wrapper.get(`#ac-perm-${p.replace(':', '\\:')}`).setValue(false);
    }
    expect(button(wrapper, 'Approve').attributes('disabled')).toBeDefined();
  });
});

describe('AuthorizePage — token name and note', () => {
  it('pre-fills the token name with the broker default and leaves the note empty', async () => {
    const wrapper = await mountPage();
    const name = wrapper.get('#ac-name').element as HTMLInputElement;
    expect(name.value).toBe('Example client');
    expect(name.maxLength).toBe(200);
    expect(wrapper.get('label[for="ac-name"]').text()).toBe('Token name');
    const note = wrapper.get('#ac-note').element as HTMLTextAreaElement;
    expect(note.value).toBe('');
    expect(note.maxLength).toBe(NOTE_MAX_LENGTH);
    expect(wrapper.get('label[for="ac-note"]').text()).toBe('Note (optional)');
  });

  it('leaves the name empty when the broker has no default to offer', async () => {
    const wrapper = await mountPage(consent({ default_token_name: null }));
    expect((wrapper.get('#ac-name').element as HTMLInputElement).value).toBe('');
    expect(wrapper.text()).toContain('Leave it empty for a generated name.');
  });

  it('posts the name and note the user typed, trimmed', async () => {
    vi.mocked(submitOAuthConsent).mockResolvedValue('http://127.0.0.1:53412/callback?code=C');
    const wrapper = await mountPage();
    await wrapper.get('#ac-name').setValue('  laptop session ');
    await wrapper.get('#ac-note').setValue(' analysis in ~/work/zee ');

    await button(wrapper, 'Approve').trigger('click');
    await flushPromises();

    expect(vi.mocked(submitOAuthConsent).mock.calls[0][0]).toMatchObject({
      decision: 'approve',
      name: 'laptop session',
      note: 'analysis in ~/work/zee',
    });
  });

  it('omits a blank name and note so the broker keeps its defaults', async () => {
    vi.mocked(submitOAuthConsent).mockResolvedValue('http://127.0.0.1:53412/callback?code=C');
    const wrapper = await mountPage();
    await wrapper.get('#ac-name').setValue('   ');

    await button(wrapper, 'Approve').trigger('click');
    await flushPromises();

    const sent = vi.mocked(submitOAuthConsent).mock.calls[0][0];
    expect(sent).not.toHaveProperty('name');
    expect(sent).not.toHaveProperty('note');
  });

  it('keeps the form and names the conflict when the name is taken', async () => {
    vi.mocked(submitOAuthConsent).mockRejectedValue(
      new APIError(
        409,
        'Conflict',
        JSON.stringify({ detail: "Token name 'Example client' is already in use." }),
      ),
    );
    const wrapper = await mountPage();

    await button(wrapper, 'Approve').trigger('click');
    await flushPromises();

    expect(leaveForClient).not.toHaveBeenCalled();
    expect(wrapper.get('[role="alert"]').text()).toContain(
      "Token name 'Example client' is already in use.",
    );
    expect((wrapper.get('#ac-name').element as HTMLInputElement).disabled).toBe(false);
  });
});

describe('AuthorizePage — repeat approval', () => {
  it('says when the app was approved and pre-fills the stored approval', async () => {
    const wrapper = await mountPage(consent({ previous_approval: REPEAT }));
    expect(wrapper.text()).toContain('Previously approved on');
    expect(wrapper.text()).not.toContain('You have not authorized this app before.');
    expect(checkbox(wrapper, 'rucio:read').checked).toBe(true);
    expect(checkbox(wrapper, 'ami:read').checked).toBe(false);
    expect(checkbox(wrapper, 'rucio:write').checked).toBe(false);
    expect((wrapper.get('#ac-expiry').element as HTMLSelectElement).value).toBe('30');
  });
});

describe('AuthorizePage — decisions', () => {
  it('posts an approval with the checked permissions and expiry, then returns to the app', async () => {
    vi.mocked(submitOAuthConsent).mockResolvedValue(
      'http://127.0.0.1:53412/callback?code=C&state=S',
    );
    const wrapper = await mountPage();
    await wrapper.get('#ac-perm-rucio\\:write').setValue(false);
    await wrapper.get('#ac-expiry').setValue('30');

    await button(wrapper, 'Approve').trigger('click');
    await flushPromises();

    expect(submitOAuthConsent).toHaveBeenCalledTimes(1);
    const sent = vi.mocked(submitOAuthConsent).mock.calls[0][0];
    expect(sent).toMatchObject({ ticket: 'T1', decision: 'approve', expires_in_days: 30 });
    expect(sent.decision === 'approve' && [...sent.permissions].sort()).toEqual([
      'ami:read',
      'rucio:read',
    ]);
    expect(leaveForClient).toHaveBeenCalledWith('http://127.0.0.1:53412/callback?code=C&state=S');
    expect(wrapper.text()).toContain('Returning to 127.0.0.1');
  });

  it('posts a denial and returns to the app', async () => {
    vi.mocked(submitOAuthConsent).mockResolvedValue(
      'http://127.0.0.1:53412/callback?error=access_denied&state=S',
    );
    const wrapper = await mountPage();

    await button(wrapper, 'Deny').trigger('click');
    await flushPromises();

    expect(submitOAuthConsent).toHaveBeenCalledWith({ ticket: 'T1', decision: 'deny' });
    expect(leaveForClient).toHaveBeenCalledWith(
      'http://127.0.0.1:53412/callback?error=access_denied&state=S',
    );
  });

  it('keeps the form and shows the broker detail when the decision is refused', async () => {
    vi.mocked(submitOAuthConsent).mockRejectedValue(
      new APIError(
        400,
        'Bad Request',
        JSON.stringify({ detail: 'permission not held: rucio:write' }),
      ),
    );
    const wrapper = await mountPage();

    await button(wrapper, 'Approve').trigger('click');
    await flushPromises();

    expect(leaveForClient).not.toHaveBeenCalled();
    expect(wrapper.get('[role="alert"]').text()).toContain('permission not held: rucio:write');
    expect(button(wrapper, 'Approve').attributes('disabled')).toBeUndefined();
  });
});

describe('AuthorizePage — requests that cannot be shown', () => {
  it('asks the user to start again from the app when the ticket is refused', async () => {
    const wrapper = await mountPage(
      new APIError(
        400,
        'Bad Request',
        JSON.stringify({ detail: 'The consent ticket has expired.' }),
      ),
    );
    const alert = wrapper.get('[role="alert"]');
    expect(alert.text()).toContain('This request expired; start again from your app.');
    expect(alert.text()).toContain('The consent ticket has expired.');
    expect(wrapper.find('form').exists()).toBe(false);
  });

  it('asks the user to start again from the app when the page has no ticket', async () => {
    const wrapper = await mountPage(consent(), '');
    expect(fetchOAuthConsent).not.toHaveBeenCalled();
    expect(wrapper.get('[role="alert"]').text()).toMatch(/start again from your app/i);
    expect(wrapper.find('form').exists()).toBe(false);
  });

  it('shows no form to a user the broker refuses as a non-member', async () => {
    const wrapper = await mountPage(new AccessDeniedError('Ask to join a group.', null));
    expect(wrapper.find('form').exists()).toBe(false);
  });

  it('names an app that declares no name by its host alone', async () => {
    const wrapper = await mountPage(consent({ client_name: null }));
    expect(wrapper.get('h1').text()).toBe('Authorize an unnamed app');
    expect(wrapper.text()).not.toContain('(self-declared name)');
  });
});
