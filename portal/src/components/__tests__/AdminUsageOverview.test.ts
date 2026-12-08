/**
 * Component tests for AdminUsageOverview.vue — the platform-wide counts at the
 * top of the admin page's usage panel: distinct users and calls per trailing
 * window, and a sortable per-service table for a selected window. Counts only;
 * the API layer is mocked.
 */
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { UsageSummaryResponse, UsageWindowSummary } from '../../lib/api';

vi.mock('../../lib/api', () => ({
  fetchUsageSummary: vi.fn(),
  fetchCatalog: vi.fn(async () => ({ servers: [] })),
  SessionExpiredError: class SessionExpiredError extends Error {},
  AccessDeniedError: class AccessDeniedError extends Error {},
}));

import { fetchUsageSummary } from '../../lib/api';
import AdminUsageOverview from '../AdminUsageOverview.vue';

function windowOf(
  days: number,
  active: number,
  calls_by_service: Record<string, number>,
  users_by_service: Record<string, number>,
): UsageWindowSummary {
  return {
    days,
    active_subjects: active,
    total_calls: Object.values(calls_by_service).reduce((a, b) => a + b, 0),
    calls_by_service,
    users_by_service,
  };
}

const SUMMARY: UsageSummaryResponse = {
  first_day: '2026-01-05',
  windows: [
    windowOf(7, 3, { rucio: 1200, condor: 30 }, { rucio: 3, condor: 1 }),
    windowOf(30, 10, { rucio: 5000, condor: 400, ami: 20 }, { rucio: 9, condor: 4, ami: 7 }),
    windowOf(90, 20, { rucio: 9000, condor: 900, ami: 90 }, { rucio: 18, condor: 9, ami: 12 }),
    // The retention window is not one of the headline windows.
    windowOf(365, 25, { rucio: 9500 }, { rucio: 25 }),
  ],
  all_records: windowOf(
    340,
    25,
    { rucio: 12_000, condor: 1000, ami: 100 },
    { rucio: 25, condor: 11, ami: 14 },
  ),
};

/** Service ids in the per-service table, top to bottom. */
function serviceOrder(wrapper: ReturnType<typeof mount>): string[] {
  return wrapper.findAll('[data-testid="service-row"]').map((r) => r.attributes('data-service')!);
}

/** Pick a window in the per-service table's selector by its label. */
async function chooseWindow(wrapper: ReturnType<typeof mount>, label: string): Promise<void> {
  const buttons = wrapper.findAll('[aria-label="Services window"] button');
  await buttons.find((b) => b.text() === label)!.trigger('click');
}

async function mountOverview() {
  const wrapper = mount(AdminUsageOverview);
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(fetchUsageSummary).mockResolvedValue(SUMMARY);
});

describe('AdminUsageOverview', () => {
  it('shows distinct users and calls per window, and all records with their start date', async () => {
    const wrapper = await mountOverview();

    const rows = wrapper.findAll('[data-testid="window-row"]').map((r) => r.text());
    expect(rows).toHaveLength(4);
    expect(rows[0]).toContain('Last 7 days');
    expect(rows[0]).toContain('3');
    expect(rows[0]).toContain('1,230');
    expect(rows[3]).toContain('All records');
    expect(rows[3]).toContain('since 2026-01-05');
    expect(rows[3]).toContain('25');
    expect(rows[3]).toContain('13,100');
  });

  it('does not list the retention window among the headline windows', async () => {
    const wrapper = await mountOverview();

    expect(wrapper.text()).not.toContain('Last 365 days');
  });

  it('lists services of the selected window, most calls first', async () => {
    const wrapper = await mountOverview();

    // 30 days is the default selection.
    expect(serviceOrder(wrapper)).toEqual(['rucio', 'condor', 'ami']);
    expect(wrapper.get('[data-service="ami"]').text()).toContain('7');

    await chooseWindow(wrapper, '7 days');
    expect(serviceOrder(wrapper)).toEqual(['rucio', 'condor']);
  });

  it('sorts by distinct users, then reverses on a second click', async () => {
    const wrapper = await mountOverview();
    await chooseWindow(wrapper, '30 days');

    await wrapper.get('button[data-sort="users"]').trigger('click');
    expect(serviceOrder(wrapper)).toEqual(['rucio', 'ami', 'condor']);

    await wrapper.get('button[data-sort="users"]').trigger('click');
    expect(serviceOrder(wrapper)).toEqual(['condor', 'ami', 'rucio']);
    expect(wrapper.get('th[aria-sort]').attributes('aria-sort')).toBe('ascending');
  });

  it('sorts by service name', async () => {
    const wrapper = await mountOverview();
    await chooseWindow(wrapper, '30 days');

    await wrapper.get('button[data-sort="service"]').trigger('click');

    expect(serviceOrder(wrapper)).toEqual(['ami', 'condor', 'rucio']);
  });

  it('can show the per-service table for all records', async () => {
    const wrapper = await mountOverview();

    await chooseWindow(wrapper, 'All records');

    expect(wrapper.get('[data-service="condor"]').text()).toContain('11');
  });

  it('says so when there is no usage yet', async () => {
    vi.mocked(fetchUsageSummary).mockResolvedValue({
      first_day: null,
      windows: [windowOf(7, 0, {}, {}), windowOf(30, 0, {}, {}), windowOf(90, 0, {}, {})],
      all_records: null,
    });

    const wrapper = await mountOverview();

    expect(wrapper.text()).toContain('No usage recorded yet');
    expect(wrapper.find('[data-testid="service-row"]').exists()).toBe(false);
  });

  it('shows the failure when the summary cannot be loaded', async () => {
    vi.mocked(fetchUsageSummary).mockRejectedValue(new Error('boom'));

    const wrapper = await mountOverview();

    expect(wrapper.text()).toContain('boom');
  });
});
