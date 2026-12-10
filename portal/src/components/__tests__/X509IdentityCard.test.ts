/**
 * Component tests for X509IdentityCard.vue's fetch-on-expand accordions.
 *
 * Regression for the deployed "VOMS proxy details flips on every click" bug:
 * the accordion starts a fetch on expand, but a response landing AFTER the
 * accordion has collapsed (or after a newer expand) would be applied
 * anyway — so with slow responses (and a backend whose
 * /v1/x509/proxy/status answer varies per request across replicas) the chip
 * was rewritten exactly at collapse time, one fetch behind the clicks,
 * ping-ponging active/no-proxy on every toggle. A response may only be
 * applied while the expand that initiated it is still the current, open
 * one; anything else is discarded.
 */
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ProxyStatus, X509Preflight } from '../../lib/api';

vi.mock('../../lib/api', () => ({
  fetchProxyStatus: vi.fn(),
  fetchX509Preflight: vi.fn(),
  requestProxy: vi.fn(),
  revokeProxy: vi.fn(),
  forgetPassphrase: vi.fn(),
}));

import { fetchProxyStatus, fetchX509Preflight, forgetPassphrase, revokeProxy } from '../../lib/api';
import X509IdentityCard from '../X509IdentityCard.vue';

/** A promise whose resolution the test controls — stands in for a slow HTTP response. */
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

const ACTIVE: ProxyStatus = {
  cached: true,
  dn: '/DC=ch/DC=cern/CN=Test User',
  voms_attributes: ['/atlas'],
  expires_at: '2026-08-27T00:00:00+00:00',
  remaining_seconds: 3600,
};

const NO_PROXY: ProxyStatus = { cached: false, voms_attributes: [] };

const PREFLIGHT_OK: X509Preflight = {
  unixname: 'auser',
  root: '/home/auser/.globus',
  ok: true,
  checks: [],
};

function mountCard(over: Record<string, unknown> = {}): VueWrapper {
  return mount(X509IdentityCard, {
    props: {
      linked: true,
      display_name: 'Grid certificate (x509)',
      enables: 'VOMS proxy minting for x509-authenticated backends',
      x509_link_mode: 'auto-renew',
      proxy_expires_at: '2026-08-27T00:00:00+00:00',
      ...over,
    },
  });
}

/** The two accordion toggle rows, in template order. */
function toggles(wrapper: VueWrapper) {
  const buttons = wrapper.findAll('button.disclosure__toggle');
  expect(buttons).toHaveLength(2);
  return { preflightToggle: buttons[0], proxyToggle: buttons[1] };
}

/** The proxy accordion's status chip text ("Active" / "No proxy"), or null when no chip is rendered. */
function proxyChip(wrapper: VueWrapper): string | null {
  const chip = toggles(wrapper).proxyToggle.find('.xc__chip');
  return chip.exists() ? chip.text() : null;
}

beforeEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe('VOMS proxy details accordion', () => {
  it('applies a response that lands while its expand is still open', async () => {
    const d1 = deferred<ProxyStatus>();
    vi.mocked(fetchProxyStatus).mockReturnValueOnce(d1.promise);
    const wrapper = mountCard();

    await toggles(wrapper).proxyToggle.trigger('click'); // expand
    d1.resolve(ACTIVE);
    await flushPromises();

    expect(proxyChip(wrapper)).toBe('Active');
    expect(wrapper.text()).toContain('Subject DN');
  });

  it('shows the resolved CERN account when the broker reports a nickname', async () => {
    const d1 = deferred<ProxyStatus>();
    vi.mocked(fetchProxyStatus).mockReturnValueOnce(d1.promise);
    const wrapper = mountCard();

    await toggles(wrapper).proxyToggle.trigger('click'); // expand
    d1.resolve({ ...ACTIVE, nickname: 'jdoe' });
    await flushPromises();

    expect(wrapper.text()).toContain('CERN account');
    expect(wrapper.text()).toContain('jdoe');
  });

  it('omits the CERN account row when no nickname is reported', async () => {
    const d1 = deferred<ProxyStatus>();
    vi.mocked(fetchProxyStatus).mockReturnValueOnce(d1.promise);
    const wrapper = mountCard();

    await toggles(wrapper).proxyToggle.trigger('click'); // expand
    d1.resolve(ACTIVE); // no nickname field
    await flushPromises();

    expect(wrapper.text()).not.toContain('CERN account');
  });

  it('never renders a VOMS attributes row (unparsed placeholder, not user-facing)', async () => {
    const d1 = deferred<ProxyStatus>();
    vi.mocked(fetchProxyStatus).mockReturnValueOnce(d1.promise);
    const wrapper = mountCard();

    await toggles(wrapper).proxyToggle.trigger('click'); // expand
    d1.resolve(ACTIVE);
    await flushPromises();

    expect(wrapper.text()).not.toContain('VOMS attributes');
  });

  it('discards a response that lands after the accordion collapsed', async () => {
    const d1 = deferred<ProxyStatus>();
    vi.mocked(fetchProxyStatus).mockReturnValueOnce(d1.promise);
    const wrapper = mountCard();
    const { proxyToggle } = toggles(wrapper);

    await proxyToggle.trigger('click'); // expand — fetch in flight
    await proxyToggle.trigger('click'); // collapse before it lands
    d1.resolve(NO_PROXY);
    await flushPromises();

    // The stale result must not rewrite the chip after collapse.
    expect(proxyChip(wrapper)).toBeNull();
  });

  it('discards a superseded response when the accordion is re-expanded', async () => {
    const d1 = deferred<ProxyStatus>();
    const d2 = deferred<ProxyStatus>();
    vi.mocked(fetchProxyStatus).mockReturnValueOnce(d1.promise).mockReturnValueOnce(d2.promise);
    const wrapper = mountCard();
    const { proxyToggle } = toggles(wrapper);

    await proxyToggle.trigger('click'); // expand — fetch #1 in flight
    await proxyToggle.trigger('click'); // collapse
    await proxyToggle.trigger('click'); // re-expand — fetch #2 in flight
    d2.resolve(ACTIVE);
    await flushPromises();
    d1.resolve(NO_PROXY); // the abandoned fetch lands LAST
    await flushPromises();

    // Fetch #2 belongs to the current open period and must win.
    expect(proxyChip(wrapper)).toBe('Active');
  });

  it('never flips the chip at a collapse click (the deployed alternation repro)', async () => {
    // The deployed pattern: each expand's response landed only after the
    // following collapse click, and the backend alternated no-proxy/active
    // per request — so the chip was rewritten at every collapse, one fetch
    // behind the clicks.
    const d1 = deferred<ProxyStatus>();
    const d2 = deferred<ProxyStatus>();
    vi.mocked(fetchProxyStatus).mockReturnValueOnce(d1.promise).mockReturnValueOnce(d2.promise);
    const wrapper = mountCard();
    const { proxyToggle } = toggles(wrapper);

    await proxyToggle.trigger('click'); // click 1: expand — fetch #1 (no proxy) in flight
    await proxyToggle.trigger('click'); // click 2: collapse
    d1.resolve(NO_PROXY); // lands after the collapse — must be discarded
    await flushPromises();
    expect(proxyChip(wrapper)).toBeNull();

    await proxyToggle.trigger('click'); // click 3: expand — fetch #2 (active)
    d2.resolve(ACTIVE); // lands while open — applied
    await flushPromises();
    expect(proxyChip(wrapper)).toBe('Active');

    await proxyToggle.trigger('click'); // click 4: collapse
    await flushPromises();
    expect(proxyChip(wrapper)).toBe('Active'); // no rewrite at collapse
  });
});

describe('Grid Certificates accordion', () => {
  it('discards a preflight response that lands after the accordion collapsed', async () => {
    const d1 = deferred<X509Preflight>();
    vi.mocked(fetchX509Preflight).mockReturnValueOnce(d1.promise);
    const wrapper = mountCard();
    const { preflightToggle } = toggles(wrapper);

    await preflightToggle.trigger('click'); // expand — fetch in flight
    await preflightToggle.trigger('click'); // collapse before it lands
    d1.resolve(PREFLIGHT_OK);
    await flushPromises();

    expect(preflightToggle.find('.xc__chip').exists()).toBe(false);
  });
});

describe('Grid Certificates checklist content', () => {
  const PREFLIGHT_BAD_KEY: X509Preflight = {
    unixname: 'auser',
    root: '/home/auser/.globus',
    ok: false,
    checks: [
      {
        name: 'usercert',
        path: '/home/auser/.globus/usercert.pem',
        exists: true,
        mode: '0644',
        readable_by_service: true,
        ok: true,
      },
      {
        name: 'userkey',
        path: '/home/auser/.globus/userkey.pem',
        exists: true,
        mode: '0644',
        readable_by_service: true,
        ok: false,
        detail:
          'userkey.pem is 0644 but must be 0400 or 0600 (readable only by you). Fix: chmod 400 ~/.globus/userkey.pem',
        required_modes: ['0400', '0600'],
      },
    ],
  };

  async function expandWith(body: X509Preflight): Promise<VueWrapper> {
    vi.mocked(fetchX509Preflight).mockResolvedValueOnce(body);
    const wrapper = mountCard();
    await toggles(wrapper).preflightToggle.trigger('click');
    await flushPromises();
    return wrapper;
  }

  /** The table row whose first cell matches *label*. */
  function row(wrapper: VueWrapper, label: string) {
    const found = wrapper.findAll('tbody tr').find((r) => r.find('td').text() === label);
    expect(found).toBeDefined();
    return found!;
  }

  function rowCells(wrapper: VueWrapper, label: string): string[] {
    return row(wrapper, label)
      .findAll('td')
      .map((td) => td.text());
  }

  it('shows the required mode next to the found mode on every file row', async () => {
    const wrapper = await expandWith(PREFLIGHT_BAD_KEY);
    const headers = wrapper.findAll('thead th').map((th) => th.text());
    expect(headers).toContain('Required mode');

    const required = headers.indexOf('Required mode');
    expect(rowCells(wrapper, 'Private key (userkey.pem)')[required]).toBe('0400 or 0600');
    expect(rowCells(wrapper, 'Certificate (usercert.pem)')[required]).toBe('Any');
  });

  it('marks a found mode outside the required set as bad, and an allowed one plainly', async () => {
    const wrapper = await expandWith(PREFLIGHT_BAD_KEY);
    const modeIdx = wrapper
      .findAll('thead th')
      .map((th) => th.text())
      .indexOf('Mode');
    const keyRow = row(wrapper, 'Private key (userkey.pem)');
    const certRow = row(wrapper, 'Certificate (usercert.pem)');
    expect(keyRow.findAll('td')[modeIdx].find('.af-mark.bad').exists()).toBe(true);
    expect(certRow.findAll('td')[modeIdx].find('.af-mark').exists()).toBe(false);
  });

  it('labels a fully passing checklist "Ready"', async () => {
    const wrapper = await expandWith({ ...PREFLIGHT_OK, checks: [] });
    expect(toggles(wrapper).preflightToggle.find('.xc__chip').text()).toBe('Ready');
  });
});

describe('proxy revoke confirmation', () => {
  it('lives in the action row, not the accordion', async () => {
    vi.mocked(fetchProxyStatus).mockResolvedValueOnce(ACTIVE);
    const wrapper = mountCard();

    expect(wrapper.find('.ids__actions button.xc__btn--revoke').exists()).toBe(true);

    await toggles(wrapper).proxyToggle.trigger('click');
    await flushPromises();
    expect(wrapper.find('.disclosure__panel button.xc__btn--revoke').exists()).toBe(false);
  });

  it('needs a second click, then revokes, emits revoked and resets the proxy accordion', async () => {
    vi.mocked(revokeProxy).mockResolvedValueOnce(undefined);
    const wrapper = mountCard();

    await wrapper.find('button.xc__btn--revoke').trigger('click');
    expect(revokeProxy).not.toHaveBeenCalled();
    expect(wrapper.find('button.xc__btn--revoke').text()).toBe('Confirm revoke');

    await wrapper.find('button.xc__btn--revoke').trigger('click');
    await flushPromises();

    expect(revokeProxy).toHaveBeenCalledTimes(1);
    expect(forgetPassphrase).not.toHaveBeenCalled();
    expect(wrapper.emitted('revoked')).toEqual([[]]);
  });

  it('is hidden when no proxy is stored', () => {
    const wrapper = mountCard({ proxy_expires_at: null });
    expect(wrapper.find('button.xc__btn--revoke').exists()).toBe(false);
  });

  it('shows a failure in the card', async () => {
    vi.mocked(revokeProxy).mockRejectedValueOnce(new Error('boom'));
    const wrapper = mountCard();

    await wrapper.find('button.xc__btn--revoke').trigger('click');
    await wrapper.find('button.xc__btn--revoke').trigger('click');
    await flushPromises();

    expect(wrapper.find('.xc__error').text()).toContain('boom');
    expect(wrapper.emitted('revoked')).toBeUndefined();
  });
});

describe('forget passphrase confirmation', () => {
  it('needs a second click, then forgets and emits passphrase-forgotten', async () => {
    vi.mocked(forgetPassphrase).mockResolvedValueOnce(undefined);
    const wrapper = mountCard();

    await wrapper.find('button.xc__btn--forget').trigger('click');
    expect(forgetPassphrase).not.toHaveBeenCalled();
    expect(wrapper.find('button.xc__btn--forget').text()).toBe('Confirm forget');

    await wrapper.find('button.xc__btn--forget').trigger('click');
    await flushPromises();

    expect(forgetPassphrase).toHaveBeenCalledTimes(1);
    expect(revokeProxy).not.toHaveBeenCalled();
    expect(wrapper.emitted('passphrase-forgotten')).toEqual([[]]);
  });

  it('is offered only while a passphrase is stored (auto-renew)', () => {
    const untilExpiry = mountCard({ x509_link_mode: 'until-expiry' });
    expect(untilExpiry.find('button.xc__btn--forget').exists()).toBe(false);

    const unlinked = mountCard({ linked: false, x509_link_mode: null, proxy_expires_at: null });
    expect(unlinked.find('button.xc__btn--forget').exists()).toBe(false);
  });

  it('is offered for an auto-renew link whose proxy has lapsed', () => {
    const wrapper = mountCard({ proxy_expires_at: null });
    expect(wrapper.find('button.xc__btn--forget').exists()).toBe(true);
  });

  it('shows a failure in the card and does not emit', async () => {
    vi.mocked(forgetPassphrase).mockRejectedValueOnce(new Error('vault down'));
    const wrapper = mountCard();

    await wrapper.find('button.xc__btn--forget').trigger('click');
    await wrapper.find('button.xc__btn--forget').trigger('click');
    await flushPromises();

    expect(wrapper.find('.xc__error').text()).toContain('vault down');
    expect(wrapper.emitted('passphrase-forgotten')).toBeUndefined();
  });
});
