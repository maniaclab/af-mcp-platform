/**
 * Component tests for OverviewSummary.vue — the Overview page's banner,
 * status list and usage stats.
 *
 * The usage figures come from GET /v1/usage's window totals (calls,
 * estimated tokens).
 * The token stat is an ESTIMATE (tokenized tool-result text, not
 * provider-reported usage), so the component must label it as such, and it must degrade gracefully both when
 * the window is empty and when a fetch fails outright.
 */
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { DashboardSummary, UsageResponse } from '../../lib/api';

vi.mock('../../lib/api', () => ({
  fetchUsage: vi.fn(),
  fetchDashboardSummary: vi.fn(),
}));

vi.mock('../../lib/auth', () => ({
  getBrokerOrigin: () => Promise.resolve('https://mcp.example.org'),
}));

import { fetchDashboardSummary, fetchUsage } from '../../lib/api';
import OverviewSummary from '../OverviewSummary.vue';

const SUMMARY: DashboardSummary = {
  linkedCount: 3,
  serverCount: 8,
  activeTokenCount: 2,
  reachableCount: 8,
  needsLinkCount: 0,
  needsLinkService: null,
  needsLinkAction: null,
  unavailableCount: 0,
  misconfiguredCount: 0,
  rejectedCount: 0,
  rejectedService: null,
  rejectedIdentity: null,
  rejectedAction: null,
  rejectedIdentityCount: 0,
  expiredCount: 0,
  expiredService: null,
  expiredAction: null,
  proxyAutoRenews: false,
  soonestExpiringToken: null,
  proxyStatus: { cached: true, voms_attributes: [], remaining_seconds: 48 * 3600 },
};

const USAGE: UsageResponse = {
  subject: 'user-123',
  window_days: 30,
  totals: {
    calls: 42,
    errors: 3,
    duration_ms: 1234.5,
    result_bytes: 98765,
    result_tokens_est: 15000,
  },
  by_service: [
    {
      service: 'rucio',
      calls: 42,
      errors: 3,
      result_bytes: 98765,
      result_tokens_est: 15000,
    },
  ],
  by_day: [{ date: '2026-08-25', calls: 42, result_tokens_est: 15000 }],
  by_content_type: [
    { content_type: 'text', blocks: 38, bytes: 90000, tokens_est: 13000 },
    { content_type: 'image', blocks: 2, bytes: 6000, tokens_est: 1000 },
  ],
};

const EMPTY: UsageResponse = {
  subject: 'user-123',
  window_days: 30,
  totals: {
    calls: 0,
    errors: 0,
    duration_ms: 0,
    result_bytes: 0,
    result_tokens_est: 0,
  },
  by_service: [],
  by_day: [],
  by_content_type: [],
};

beforeEach(() => {
  vi.restoreAllMocks();
  vi.mocked(fetchDashboardSummary).mockResolvedValue(SUMMARY);
  vi.mocked(fetchUsage).mockResolvedValue(USAGE);
});

async function mountSummary() {
  const wrapper = mount(OverviewSummary);
  await flushPromises();
  return wrapper;
}

describe('OverviewSummary usage', () => {
  it('shows window calls and estimated tokens, with no price or dollar figure', async () => {
    const wrapper = await mountSummary();

    const text = wrapper.text();
    expect(text).toContain('42');
    expect(text).toContain('15,000');
    expect(text).not.toContain('$');
    expect(text.toLowerCase()).not.toContain('cost');
    expect(text.toLowerCase()).not.toContain('priced');
    // Everything shown is an estimate and must say so.
    expect(text.toLowerCase()).toContain('estimated');
  });

  it('splits the estimated tokens by content type, with the unattributed remainder', async () => {
    const wrapper = await mountSummary();

    const stat = wrapper.findAll('.af-stat').find((s) => s.text().includes('Tokens (estimated)'));
    expect(stat?.text()).toContain('Text 13,000');
    expect(stat?.text()).toContain('Images 1,000');
    expect(stat?.text()).toContain('Unattributed 1,000');
  });

  it('explains the token estimate with an info tip', async () => {
    const wrapper = await mountSummary();

    const tip = wrapper.find('button[aria-label="How token counts are estimated"]');
    const describedBy = tip.attributes('aria-describedby') as string;
    expect(wrapper.find(`#${describedBy}`).text()).toContain('o200k_base');
  });

  it('renders a friendly no-usage state when the window is empty', async () => {
    vi.mocked(fetchUsage).mockResolvedValue(EMPTY);
    const wrapper = await mountSummary();

    expect(wrapper.text()).toContain('No tool calls');
    // Zeroed stats would be noise under an explicit empty state.
    expect(wrapper.text()).not.toContain('Tokens (estimated)');
  });

  it('degrades to a status-unavailable row when the usage fetch fails', async () => {
    vi.mocked(fetchUsage).mockRejectedValue(new Error('boom'));
    const wrapper = await mountSummary();

    // The row still renders its explanation and link, just without live
    // numbers, and the other rows are unaffected.
    const usageRow = wrapper.findAll('.ov__row').find((r) => r.text().includes('Usage'));
    expect(usageRow?.text()).toContain('Status unavailable');
    expect(usageRow?.find('a').attributes('href')).toBe('/usage/');
    expect(wrapper.text()).not.toContain('Loading…');
    expect(wrapper.text()).toContain('8 of 8 available');
  });
});

describe('OverviewSummary status list', () => {
  it('has one row per area, each with a status word and a link to its page', async () => {
    const wrapper = await mountSummary();

    const rows = wrapper.findAll('.ov__row');
    expect(rows.map((r) => r.find('a').attributes('href'))).toEqual([
      '/catalog/',
      '/identities/',
      '/tokens/',
      '/usage/',
    ]);
    for (const row of rows) {
      expect(row.find('.af-mark').attributes('aria-hidden')).toBe('true');
      expect(row.find('svg').attributes('aria-hidden')).toBe('true');
    }
    expect(rows[0]!.text()).toContain('8 of 8 available');
    expect(rows[0]!.find('.af-mark').classes()).toContain('ok');
    expect(rows[1]!.text()).toContain('3 linked');
    expect(rows[1]!.text()).toContain('grid certificate active');
    expect(rows[2]!.text()).toContain('2 active');
    expect(rows[3]!.text()).toContain('42 calls in 30 days');
  });

  it('shows the grid certificate as not linked when no proxy is cached', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      proxyStatus: { cached: false, voms_attributes: [] },
    });
    const wrapper = await mountSummary();

    const identities = wrapper.findAll('.ov__row')[1]!;
    expect(identities.text()).toContain('grid certificate not linked');
    expect(identities.find('.af-mark').classes()).toContain('ok');
  });

  it('marks an expired grid proxy as a problem in the identities row', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      proxyStatus: { cached: true, voms_attributes: [], remaining_seconds: 0 },
    });
    const wrapper = await mountSummary();

    const identities = wrapper.findAll('.ov__row')[1]!;
    expect(identities.text()).toContain('grid certificate expired');
    expect(identities.find('.af-mark').classes()).toContain('bad');
  });

  it('warns in the identities row when a proxy that cannot renew has under an hour left', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      proxyStatus: { cached: true, voms_attributes: [], remaining_seconds: 1800 },
    });
    const wrapper = await mountSummary();

    const identities = wrapper.findAll('.ov__row')[1]!;
    expect(identities.text()).toContain('grid certificate expiring');
    expect(identities.find('.af-mark').classes()).toContain('warn');
  });

  it('warns in the identities row when a linked credential was rejected', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({ ...SUMMARY, rejectedIdentityCount: 1 });
    const wrapper = await mountSummary();

    const identities = wrapper.findAll('.ov__row')[1]!;
    expect(identities.text()).toContain('1 rejected');
    expect(identities.find('.af-mark').classes()).toContain('warn');
  });

  it('keeps an auto-renewing proxy under an hour from expiry as active', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      proxyAutoRenews: true,
      proxyStatus: { cached: true, voms_attributes: [], remaining_seconds: 1800 },
    });
    const wrapper = await mountSummary();

    const identities = wrapper.findAll('.ov__row')[1]!;
    expect(identities.text()).toContain('grid certificate active');
    expect(identities.find('.af-mark').classes()).toContain('ok');
  });

  it('shows a loading state until the fetches settle', () => {
    vi.mocked(fetchDashboardSummary).mockReturnValue(new Promise(() => {}));
    vi.mocked(fetchUsage).mockReturnValue(new Promise(() => {}));
    const wrapper = mount(OverviewSummary);

    expect(wrapper.findAll('.ov__row')).toHaveLength(4);
    expect(wrapper.text()).toContain('Loading…');
  });

  it('shows status unavailable rather than zeros when the summary fetch fails', async () => {
    vi.mocked(fetchDashboardSummary).mockRejectedValue(new Error('boom'));
    const wrapper = await mountSummary();

    const text = wrapper.findAll('.ov__row')[0]!.text();
    expect(text).toContain('Status unavailable');
    expect(text).not.toContain('0 of 0');
  });
});

describe('OverviewSummary services and tokens rows', () => {
  it('keeps the ok mark when some services are only not linked', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      reachableCount: 6,
      needsLinkCount: 2,
    });
    const wrapper = await mountSummary();

    const row = wrapper.findAll('.ov__row')[0]!;
    expect(row.text()).toContain('6 of 8 available · 2 not linked');
    expect(row.find('.af-mark').classes()).toContain('ok');
  });

  it('leads with the available count and the most important other fact only', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      reachableCount: 1,
      misconfiguredCount: 1,
      unavailableCount: 1,
      needsLinkCount: 4,
    });
    const wrapper = await mountSummary();

    const row = wrapper.findAll('.ov__row')[0]!;
    expect(row.find('.ov__state').text()).toBe('1 of 8 available · 1 misconfigured');
  });

  it('marks an unavailable service as a warning and names it before not linked', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      reachableCount: 6,
      needsLinkCount: 1,
      unavailableCount: 1,
    });
    const wrapper = await mountSummary();

    const row = wrapper.findAll('.ov__row')[0]!;
    expect(row.find('.af-mark').classes()).toContain('warn');
    expect(row.find('.ov__state').text()).toBe('6 of 8 available · 1 unavailable');
  });

  it('counts a rejected credential with the warning mark, ahead of not linked', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      reachableCount: 6,
      rejectedCount: 1,
      needsLinkCount: 1,
    });
    const wrapper = await mountSummary();

    const row = wrapper.findAll('.ov__row')[0]!;
    expect(row.find('.ov__state').text()).toBe('6 of 8 available · 1 credential rejected');
    expect(row.find('.af-mark').classes()).toContain('warn');
  });

  it.each([
    [1, '1 link expired'],
    [2, '2 links expired'],
  ])('counts %i expired with the warning mark, ahead of not linked', async (expiredCount, text) => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      reachableCount: 5,
      expiredCount,
      needsLinkCount: 1,
    });
    const wrapper = await mountSummary();

    const row = wrapper.findAll('.ov__row')[0]!;
    expect(row.find('.ov__state').text()).toBe(`5 of 8 available · ${text}`);
    expect(row.find('.af-mark').classes()).toContain('warn');
  });

  it('pluralizes rejected credentials, and lets unavailable outrank them', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      reachableCount: 5,
      rejectedCount: 2,
    });
    const plural = await mountSummary();
    expect(plural.findAll('.ov__row')[0]!.find('.ov__state').text()).toBe(
      '5 of 8 available · 2 credentials rejected',
    );
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      reachableCount: 4,
      rejectedCount: 2,
      unavailableCount: 1,
    });
    const down = await mountSummary();
    expect(down.findAll('.ov__row')[0]!.find('.ov__state').text()).toBe(
      '4 of 8 available · 1 unavailable',
    );
  });

  it('marks a misconfigured service as a problem and keeps it apart from unavailable', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      reachableCount: 5,
      misconfiguredCount: 1,
      unavailableCount: 2,
    });
    const wrapper = await mountSummary();

    const row = wrapper.findAll('.ov__row')[0]!;
    expect(row.find('.af-mark').classes()).toContain('bad');
    expect(row.find('.ov__state').text()).toBe('5 of 8 available · 1 misconfigured');
  });

  it('shows the identities row as off, not a warning, when nothing is linked', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      linkedCount: 0,
      proxyStatus: { cached: false, voms_attributes: [] },
    });
    const wrapper = await mountSummary();
    const mark = wrapper.findAll('.ov__row')[1]!.find('.af-mark');
    expect(mark.classes()).toContain('off');
  });

  it('says when a token expires soon, as a warning', async () => {
    const soon = new Date(Date.now() + 3 * 24 * 3600 * 1000).toISOString();
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      soonestExpiringToken: { name: 'ci', expires_at: soon },
    });
    const wrapper = await mountSummary();

    const row = wrapper.findAll('.ov__row')[2]!;
    expect(row.text()).toContain('2 active · soonest expires in 3 days');
    expect(row.find('.af-mark').classes()).toContain('warn');
  });
});

describe('OverviewSummary banner', () => {
  it('renders nothing when nothing is wrong', async () => {
    const wrapper = await mountSummary();
    expect(wrapper.find('.af-banner').exists()).toBe(false);
  });

  it('renders the single most urgent problem with its fix', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      proxyStatus: { cached: true, voms_attributes: [], remaining_seconds: 0 },
    });
    const wrapper = await mountSummary();

    const banners = wrapper.findAll('.af-banner');
    expect(banners).toHaveLength(1);
    expect(banners[0]!.classes()).toContain('bad');
    expect(banners[0]!.attributes('role')).toBe('alert');
    expect(banners[0]!.text()).toContain('Your grid proxy has expired');
    const action = banners[0]!.find('a.btn');
    expect(action.text()).toBe('Renew proxy');
    expect(action.attributes('href')).toBe('/identities/');
  });

  it('raises a warning banner, not a hint, when a service rejected a linked credential', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      reachableCount: 7,
      rejectedCount: 1,
      rejectedService: 'ATLAS OpenSearch',
      rejectedIdentity: 'Kerberos ticket',
      rejectedAction: { label: 'Refresh ticket', href: '/identities/#identity-card-krb5' },
    });
    const wrapper = await mountSummary();

    const banner = wrapper.get('.af-banner');
    expect(banner.classes()).toContain('warn');
    expect(banner.attributes('role')).toBe('alert');
    expect(banner.text()).toContain('ATLAS OpenSearch rejected your Kerberos ticket');
    const action = banner.get('a.btn');
    expect(action.text()).toBe('Refresh ticket');
    expect(action.attributes('href')).toBe('/identities/#identity-card-krb5');
    expect(wrapper.find('.af-note').exists()).toBe(false);
  });

  it('hints, as a quiet note, when no account is linked', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({ ...SUMMARY, linkedCount: 0 });
    const wrapper = await mountSummary();

    expect(wrapper.find('.af-banner').exists()).toBe(false);
    const hint = wrapper.get('.af-note.info');
    expect(hint.attributes('role')).toBe('status');
    expect(hint.text()).toContain('No accounts are linked yet');
    expect(hint.get('a.btn').attributes('href')).toBe('/identities/');
  });

  it('hints that services are not linked when some accounts are', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({ ...SUMMARY, needsLinkCount: 1 });
    const wrapper = await mountSummary();

    const hint = wrapper.get('.af-note.info');
    expect(hint.text()).toContain('1 service is not linked');
    expect(hint.text()).toContain('Link an account on the Identities page to use it.');
  });

  it('names the one unlinked service and offers the same action as the Services page', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      needsLinkCount: 1,
      needsLinkService: 'ATLAS OpenSearch',
      needsLinkAction: { label: 'Get Kerberos ticket', href: '/identities/#identity-card-krb5' },
    });
    const wrapper = await mountSummary();

    const hint = wrapper.get('.af-note.info');
    expect(hint.text()).toContain('ATLAS OpenSearch is not linked');
    const action = hint.get('a.btn');
    expect(action.text()).toBe('Get Kerberos ticket');
    expect(action.attributes('href')).toBe('/identities/#identity-card-krb5');
  });

  it('shows a failing service instead of the hint', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      needsLinkCount: 1,
      unavailableCount: 1,
    });
    const wrapper = await mountSummary();

    expect(wrapper.find('.af-note').exists()).toBe(false);
    expect(wrapper.get('.af-banner').attributes('role')).toBe('alert');
  });
});

describe('OverviewSummary connect section', () => {
  it('renders Connect between the banner and Your access, then Usage', async () => {
    vi.mocked(fetchDashboardSummary).mockResolvedValue({
      ...SUMMARY,
      proxyStatus: { cached: true, voms_attributes: [], remaining_seconds: 0 },
    });
    const wrapper = await mountSummary();

    const order = wrapper
      .findAll('[role="alert"], section h2')
      .map((el) => (el.element.tagName === 'H2' ? el.text() : 'banner'));
    expect(order).toEqual([
      'banner',
      'Connect to this endpoint',
      'Your access',
      'Usage in the last 30 days',
    ]);
  });

  it('still renders Connect while the summary fetch is loading', async () => {
    vi.mocked(fetchDashboardSummary).mockReturnValue(new Promise(() => {}));
    const wrapper = mount(OverviewSummary);

    expect(wrapper.find('#ov-connect-heading').exists()).toBe(true);
    expect(wrapper.findAll('ol > li')).toHaveLength(3);
  });

  it('still renders Connect when the summary and usage fetches fail', async () => {
    vi.mocked(fetchDashboardSummary).mockRejectedValue(new Error('boom'));
    vi.mocked(fetchUsage).mockRejectedValue(new Error('boom'));
    const wrapper = await mountSummary();

    expect(wrapper.find('#ov-connect-heading').exists()).toBe(true);
    expect(wrapper.findAll('ol > li')).toHaveLength(3);
  });
});
