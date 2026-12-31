/**
 * Component tests for AdminPage.vue — the /admin page body.
 *
 * Admins pick a user with the UserPicker typeahead (GET /v1/admin/users,
 * never a full list). Selecting one fetches that subject's usage (GET
 * /v1/usage?subject=...) and renders it via UsagePage.vue's existing
 * rendering — this test only pins the picker-to-fetch wiring, not the usage
 * rendering itself (see UsagePage.test.ts for that) or the picker's own
 * behaviour (see UserPicker.test.ts).
 */
import { flushPromises, mount } from '@vue/test-utils';
import type { VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  AnnotationMismatch,
  AnnotationMismatchesReport,
  CredmonStatus,
  LintServiceStatus,
  MaintenanceStatus,
  ComponentConflict,
  ToolMappingDrift,
  ToolMappingDriftReport,
  AdminUser,
  UsageResponse,
} from '../../lib/api';

// The usage view draws a chart; jsdom has no canvas.
vi.mock('chart.js', () => ({
  Chart: class {
    static register = vi.fn();
  },
  BarController: {},
  BarElement: {},
  CategoryScale: {},
  LinearScale: {},
  Tooltip: {},
}));
vi.mock('basecoat-css/chart', () => ({}));

vi.mock('../../lib/api', () => ({
  fetchUsage: vi.fn(),
  fetchUsageSummary: vi.fn(),
  fetchCatalog: vi.fn(async () => ({ servers: [] })),
  fetchPermissions: vi.fn(),
  searchAdminUsers: vi.fn(),
  fetchMaintenanceStatus: vi.fn(),
  fetchAdminMaintenanceStatus: vi.fn(),
  setMaintenanceStatus: vi.fn(),
  fetchAnnotationMismatches: vi.fn(),
  fetchToolMappingDrift: vi.fn(),
  fetchCredmonStatus: vi.fn(),
  listUserTokens: vi.fn(),
  runCredmonSync: vi.fn(),
  SessionExpiredError: class SessionExpiredError extends Error {},
  AccessDeniedError: class AccessDeniedError extends Error {},
  APIError: class APIError extends Error {
    constructor(
      public readonly status: number,
      public readonly statusText: string,
      public readonly body: string,
    ) {
      super(`${status} ${statusText}: ${body}`);
      this.name = 'APIError';
    }
  },
}));

import {
  AccessDeniedError,
  fetchAdminMaintenanceStatus,
  fetchAnnotationMismatches,
  fetchCredmonStatus,
  fetchMaintenanceStatus,
  fetchPermissions,
  fetchToolMappingDrift,
  fetchUsage,
  listUserTokens,
  fetchUsageSummary,
  runCredmonSync,
  searchAdminUsers,
  SessionExpiredError,
  setMaintenanceStatus,
} from '../../lib/api';
import AdminPage from '../AdminPage.vue';

const DISABLED: MaintenanceStatus = {
  enabled: false,
  reason: null,
  enabled_by: null,
  enabled_at: null,
  enabled_by_unixname: null,
  enabled_by_email: '',
  enabled_by_display_name: '',
};

const ENABLED: MaintenanceStatus = {
  enabled: true,
  reason: 'Scheduled Postgres upgrade',
  enabled_by: 'sub-admin',
  enabled_at: 1756450000,
  enabled_by_unixname: 'gstark',
  enabled_by_email: 'gstark@example.org',
  enabled_by_display_name: '',
};

const CREDMON_DISABLED: CredmonStatus = {
  enabled: false,
  kinds: [],
  service_prefix: '',
  interval_seconds: null,
  last_run: null,
};

const MATCHES: AdminUser[] = ['sub-1', 'sub-2'].map((subject, i) => ({
  subject,
  username: `user${i + 1}`,
  email: `user${i + 1}@example.org`,
  display_name: `User Number${i + 1}`,
  last_seen: '2026-01-01T00:00:00Z',
  pat_count: 0,
}));

/** Type into the usage picker, wait out its debounce, and pick the *index*th match. */
async function pickUser(wrapper: VueWrapper, index: number): Promise<void> {
  await wrapper.get('input[role="combobox"]').setValue('user');
  await vi.advanceTimersByTimeAsync(250);
  await flushPromises();
  await wrapper.findAll('[role="option"]')[index].trigger('click');
  await flushPromises();
}

const USAGE: UsageResponse = {
  subject: 'sub-1',
  window_days: 30,
  totals: {
    calls: 7,
    errors: 0,
    duration_ms: 12.3,
    result_bytes: 4096,
    result_tokens_est: 900,
  },
  by_service: [],
  by_day: [],
  by_content_type: [],
};

const OBSERVED_AT = 1_700_000_000;
const RETENTION_SECONDS = 86_400;

/** Every configured service observed at OBSERVED_AT, unless *observed* is false (none observed). */
function lintServices(observed = true): LintServiceStatus[] {
  return ['ami', 'rucio'].map((service) => ({
    service,
    last_observed: observed ? OBSERVED_AT : null,
  }));
}

function mismatchReport(
  mismatches: AnnotationMismatch[],
  services: LintServiceStatus[] = lintServices(),
): AnnotationMismatchesReport {
  return { retention_seconds: RETENTION_SECONDS, services, mismatches };
}

function driftReport(
  drift: ToolMappingDrift[],
  services: LintServiceStatus[] = lintServices(),
  component_conflicts: ComponentConflict[] = [],
): ToolMappingDriftReport {
  return {
    retention_seconds: RETENTION_SECONDS,
    services,
    drift,
    component_conflicts,
    excluded_tools: [],
  };
}

beforeEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
  (window as unknown as { basecoat: unknown }).basecoat = { chart: vi.fn() };
  window.matchMedia = vi.fn().mockReturnValue({ matches: false }) as typeof window.matchMedia;
  // Every test mounts the full AdminPage, which always fetches annotation
  // mismatches on mount regardless of which section a given test is
  // exercising -- default to the empty-and-harmless case so tests focused
  // on the usage/maintenance sections don't have to know about this one.
  vi.mocked(fetchAnnotationMismatches).mockResolvedValue(mismatchReport([]));
  vi.mocked(fetchToolMappingDrift).mockResolvedValue(driftReport([]));
  vi.mocked(fetchCredmonStatus).mockResolvedValue(CREDMON_DISABLED);
  // The admin group holds every platform permission unless a test narrows the grants.
  grantPermissions(ADMIN_GRANTS);
  // The usage panel's platform-wide overview loads on mount too.
  vi.mocked(fetchUsageSummary).mockResolvedValue({
    first_day: null,
    windows: [],
    all_records: null,
  });
});

const ADMIN_GRANTS = [
  'admin',
  'platform:usage:read',
  'platform:diagnostics:read',
  'platform:users:read',
  'platform:tokens:revoke',
  'platform:maintenance:write',
  'platform:credmon:write',
];

function grantPermissions(permissions: string[]): void {
  vi.mocked(fetchPermissions).mockResolvedValue({
    subject: 'sub-admin',
    groups: [],
    grants: permissions.map((permission) => ({
      permission,
      targets: [],
      action_types: ['state_change'],
    })),
  });
}

/** Click Enable, then the dialog's confirm button (enabling affects every user). */
async function enableAndConfirm(wrapper: VueWrapper): Promise<void> {
  await wrapper.get('[data-af-maintenance-enable]').trigger('click');
  await wrapper.get('dialog .btn.af-danger').trigger('click');
  await flushPromises();
}

function reloadButton(wrapper: VueWrapper) {
  return wrapper.findAll('button').find((b) => b.text() === 'Reload') ?? wrapper.find('.none');
}

describe('AdminPage', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.mocked(searchAdminUsers).mockResolvedValue({
      users: MATCHES,
      more: false,
      partial: false,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('offers a user search and loads no user list', async () => {
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.find('input[role="combobox"]').exists()).toBe(true);
    expect(wrapper.find('select').exists()).toBe(false);
    expect(searchAdminUsers).not.toHaveBeenCalled();
  });

  it("fetches and renders the selected user's usage via UsagePage", async () => {
    vi.mocked(fetchUsage).mockResolvedValue(USAGE);
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(fetchUsage).not.toHaveBeenCalled();

    await pickUser(wrapper, 0);

    expect(fetchUsage).toHaveBeenCalledWith(30, 'sub-1');
    expect(wrapper.text()).toContain('900');
  });

  it('renders the second selection when its usage resolves after a later selection was already made', async () => {
    // Regression test for the :key-based remount contract in AdminUsageSection.vue's
    // template: switching users destroys the old UsagePage instance
    // rather than reusing it, so a late-resolving fetch from the FIRST
    // selection must not clobber the SECOND selection's rendered totals.
    let resolveFirst!: (value: UsageResponse) => void;
    let resolveSecond!: (value: UsageResponse) => void;
    const firstPromise = new Promise<UsageResponse>((resolve) => {
      resolveFirst = resolve;
    });
    const secondPromise = new Promise<UsageResponse>((resolve) => {
      resolveSecond = resolve;
    });
    vi.mocked(fetchUsage).mockImplementation((_days, subject) => {
      if (subject === 'sub-1') return firstPromise;
      if (subject === 'sub-2') return secondPromise;
      throw new Error(`unexpected subject: ${String(subject)}`);
    });

    const wrapper = mount(AdminPage);
    await flushPromises();

    await pickUser(wrapper, 0);
    await pickUser(wrapper, 1);

    // Resolve out of order: the orphaned first selection's fetch settles
    // after the second selection's fetch has already been kicked off.
    resolveSecond({
      ...USAGE,
      subject: 'sub-2',
      totals: { ...USAGE.totals, result_tokens_est: 9999 },
    });
    await flushPromises();
    resolveFirst({
      ...USAGE,
      subject: 'sub-1',
      totals: { ...USAGE.totals, result_tokens_est: 1111 },
    });
    await flushPromises();

    expect(fetchUsage).toHaveBeenCalledWith(30, 'sub-1');
    expect(fetchUsage).toHaveBeenCalledWith(30, 'sub-2');
    expect(wrapper.text()).toContain('9,999');
    expect(wrapper.text()).not.toContain('1,111');
  });

  it('offers the per-row revoke buttons only to a holder of platform:tokens:revoke', async () => {
    vi.mocked(listUserTokens).mockResolvedValue([
      {
        lookup_id: 'LOOKUP0001',
        name: 'laptop',
        note: null,
        created_at: '2026-01-01T00:00:00Z',
        expires_at: null,
        revoked_at: null,
        last_used_at: null,
        permission_grant: null,
        client_id: null,
      },
    ]);
    grantPermissions(['platform:users:read']);
    const reader = mount(AdminPage);
    await flushPromises();
    await pickUser(reader, 0);
    expect(reader.findAll('tbody tr')).toHaveLength(1);
    expect(reader.find('button[aria-label="Revoke laptop"]').exists()).toBe(false);
    expect(reader.find('[data-af-revoke-all]').exists()).toBe(false);

    grantPermissions(['platform:users:read', 'platform:tokens:revoke']);
    const revoker = mount(AdminPage);
    await flushPromises();
    await pickUser(revoker, 0);
    expect(revoker.find('button[aria-label="Revoke laptop"]').exists()).toBe(true);
    expect(revoker.find('[data-af-revoke-all]').exists()).toBe(true);
  });
});

describe('AdminPage maintenance mode', () => {
  it('shows the current maintenance status when disabled', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.get('[data-af-maintenance-status]').text()).toBe('Off');
  });

  it('shows reason/enabled_by when enabled', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(ENABLED);
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.get('[data-af-maintenance-status]').text()).toContain('On');
    expect(wrapper.text()).toContain('Scheduled Postgres upgrade');
    expect(wrapper.text()).toContain('gstark');
  });

  it('reads the status with the Bearer-attaching helper, never the anonymous one', async () => {
    // The broker returns who enabled maintenance mode only to an admin's
    // bearer; the anonymous fetch the banner uses gets those fields null.
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(ENABLED);
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(fetchAdminMaintenanceStatus).toHaveBeenCalledOnce();
    expect(fetchMaintenanceStatus).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain('gstark');
  });

  it('names who enabled it by display name when the broker has one', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue({
      ...ENABLED,
      enabled_by_display_name: 'Ada Admin',
    });
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.text()).toContain('Ada Admin');
  });

  it('falls back to the bare enabled_by subject when the principal cache could not resolve it', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue({
      ...ENABLED,
      enabled_by_unixname: null,
      enabled_by_email: '',
      enabled_by_display_name: '',
    });
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.text()).toContain('sub-admin');
  });

  it('enabling calls setMaintenanceStatus with the reason input and updates the displayed status', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
    vi.mocked(setMaintenanceStatus).mockResolvedValue(ENABLED);
    const wrapper = mount(AdminPage);
    await flushPromises();

    await wrapper.find('[data-af-maintenance-reason]').setValue('Scheduled Postgres upgrade');
    await enableAndConfirm(wrapper);

    expect(setMaintenanceStatus).toHaveBeenCalledWith(true, 'Scheduled Postgres upgrade');
    expect(wrapper.get('[data-af-maintenance-status]').text()).toContain('On');
    expect(wrapper.text()).toContain('gstark');
  });

  it('disabling calls setMaintenanceStatus(false) and updates the displayed status', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(ENABLED);
    vi.mocked(setMaintenanceStatus).mockResolvedValue(DISABLED);
    const wrapper = mount(AdminPage);
    await flushPromises();

    await wrapper.find('[data-af-maintenance-disable]').trigger('click');
    await flushPromises();

    expect(setMaintenanceStatus).toHaveBeenCalledWith(false);
    expect(wrapper.get('[data-af-maintenance-status]').text()).toBe('Off');
  });

  it('surfaces a 403 from the POST as an access-denied-style message', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
    const { APIError } = await import('../../lib/api');
    vi.mocked(setMaintenanceStatus).mockRejectedValue(new APIError(403, 'Forbidden', '{}'));
    const wrapper = mount(AdminPage);
    await flushPromises();

    await enableAndConfirm(wrapper);

    expect(wrapper.find('[role="alert"]').exists()).toBe(true);
    expect(wrapper.text().toLowerCase()).toContain('access');
  });

  it('surfaces a 409 from the POST as a retry-prompting message', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
    const { APIError } = await import('../../lib/api');
    vi.mocked(setMaintenanceStatus).mockRejectedValue(new APIError(409, 'Conflict', '{}'));
    const wrapper = mount(AdminPage);
    await flushPromises();

    await enableAndConfirm(wrapper);

    expect(wrapper.find('[role="alert"]').exists()).toBe(true);
    expect(wrapper.text().toLowerCase()).toContain('retry');
  });

  it('shows a generic error when fetchMaintenanceStatus fails', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockRejectedValue(new Error('network down'));
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.text()).toContain('network down');
  });

  it("prefers the broker's actual detail text over the canned 403/409 messages", async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
    const { APIError } = await import('../../lib/api');
    vi.mocked(setMaintenanceStatus).mockRejectedValue(
      new APIError(409, 'Conflict', JSON.stringify({ detail: 'a very specific broker detail' })),
    );
    const wrapper = mount(AdminPage);
    await flushPromises();

    await enableAndConfirm(wrapper);

    expect(wrapper.text()).toContain('a very specific broker detail');
  });

  it('shows the same dedicated Reload UI as the Usage section when the toggle POST session expires', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
    const { SessionExpiredError } = await import('../../lib/api');
    vi.mocked(setMaintenanceStatus).mockRejectedValue(new SessionExpiredError());
    const wrapper = mount(AdminPage);
    await flushPromises();

    await enableAndConfirm(wrapper);

    expect(wrapper.text()).toContain('Session expired');
    expect(reloadButton(wrapper).exists()).toBe(true);
  });
});

describe('AdminPage annotation mismatches', () => {
  const MISMATCH: AnnotationMismatch = {
    service: 'rucio',
    tool: 'rucio_list_dids',
    declared_read_only_hint: false,
    resolved_action_type: 'read',
    resolved_via: 'default',
    permission: 'read_data',
  };

  beforeEach(() => {
    // These tests don't exercise the maintenance section -- keep it a
    // harmless off state so its own assertions can't bleed in.
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
  });

  it('shows the empty-state placeholder when there are no mismatches', async () => {
    vi.mocked(fetchAnnotationMismatches).mockResolvedValue(mismatchReport([]));
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.text()).toContain('No mismatches');
  });

  it('renders a row per mismatch with the declared/resolved/permission columns', async () => {
    vi.mocked(fetchAnnotationMismatches).mockResolvedValue(mismatchReport([MISMATCH]));
    const wrapper = mount(AdminPage);
    await flushPromises();

    const text = wrapper.text();
    expect(text).toContain('rucio');
    expect(text).toContain('rucio_list_dids');
    expect(text).toContain('readOnlyHint=false');
    expect(text).toContain('Read data');
    expect(wrapper.find('td[title="read_data"]').exists()).toBe(true);
  });

  it.each([
    ['target_action_types', 'target_action_types glob override'],
    ['permission', 'permission Read data'],
    ['default', 'default fallback'],
  ])('describes how %s was resolved', async (via, label) => {
    vi.mocked(fetchAnnotationMismatches).mockResolvedValue(
      mismatchReport([{ ...MISMATCH, resolved_via: via }]),
    );
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.text()).toContain(label);
  });

  it('labels the columns by what they hold and explains the table', async () => {
    vi.mocked(fetchAnnotationMismatches).mockResolvedValue(mismatchReport([MISMATCH]));
    const wrapper = mount(AdminPage);
    await flushPromises();

    const text = wrapper.text();
    expect(text).toContain('Backend readOnlyHint');
    expect(text).toContain('Broker action_type');
    expect(text).toContain('Visibility only');
  });

  it('renders an error state when fetchAnnotationMismatches fails', async () => {
    vi.mocked(fetchAnnotationMismatches).mockRejectedValue(new Error('boom'));
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.text()).toContain('Could not load annotation mismatches');
  });

  it('surfaces a 403 as an access-not-yet-granted message', async () => {
    vi.mocked(fetchAnnotationMismatches).mockRejectedValue(
      new AccessDeniedError('admin group required', 'corr-1'),
    );
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.text()).toContain('Access not yet granted');
    expect(wrapper.text()).toContain('admin group required');
  });

  it('shows the dedicated Reload UI on a session-expired fetch', async () => {
    vi.mocked(fetchAnnotationMismatches).mockRejectedValue(new SessionExpiredError());
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.text()).toContain('Session expired');
    expect(reloadButton(wrapper).exists()).toBe(true);
  });
});

describe('AdminPage tool mapping drift', () => {
  const DRIFT: ToolMappingDrift = {
    service: 'condor_service',
    prefix: 'condor',
    advertised: 2,
    routable: 2,
    unmapped: ['condor_submit_job'],
    stale: ['condor_old_tool'],
    unroutable: [],
  };
  // An apply_namespace: false backend that renamed every tool away from the
  // configured prefix: nothing routes, every mapped key is stale.
  const RENAMED: ToolMappingDrift = {
    service: 'atlas_search_service',
    prefix: 'atlas_opensearch',
    advertised: 2,
    routable: 0,
    unmapped: [],
    stale: ['atlas_opensearch_query', 'atlas_opensearch_search'],
    unroutable: ['aos_query', 'aos_search'],
  };

  beforeEach(() => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
  });

  it('shows the empty-state placeholder when nothing has drifted', async () => {
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.text()).toContain('No tool mapping drift');
  });

  it('renders unmapped and stale tools per service', async () => {
    vi.mocked(fetchToolMappingDrift).mockResolvedValue(driftReport([DRIFT]));
    const wrapper = mount(AdminPage);
    await flushPromises();

    const text = wrapper.text();
    expect(text).toContain('condor_service');
    expect(text).toContain('condor_submit_job');
    expect(text).toContain('condor_old_tool');
  });

  it('renders unroutable tools with the expected prefix and routable count', async () => {
    vi.mocked(fetchToolMappingDrift).mockResolvedValue(driftReport([RENAMED]));
    const wrapper = mount(AdminPage);
    await flushPromises();

    const text = wrapper.text();
    expect(text).toContain('Unroutable (prefix mismatch)');
    expect(text).toContain('atlas_search_service');
    expect(text).toContain('Expected atlas_opensearch_*');
    expect(wrapper.findAll('[data-af-drift-unroutable] li').map((li) => li.text())).toEqual([
      'aos_query',
      'aos_search',
    ]);
    expect(text).toContain('0 / 2');
  });

  it('lists every tool name of a drift column as its own item, never joined', async () => {
    vi.mocked(fetchToolMappingDrift).mockResolvedValue(
      driftReport([
        {
          ...DRIFT,
          unmapped: ['condor_create_output_download_url', 'condor_doc_guide'],
          stale: ['condor_condor_doc_search'],
        },
      ]),
    );
    const wrapper = mount(AdminPage);
    await flushPromises();

    const items = (selector: string) => wrapper.findAll(`${selector} li`).map((li) => li.text());
    expect(items('[data-af-drift-unmapped]')).toEqual([
      'condor_create_output_download_url',
      'condor_doc_guide',
    ]);
    expect(items('[data-af-drift-stale]')).toEqual(['condor_condor_doc_search']);
  });

  it('collapses a long drift list behind a count', async () => {
    const many = Array.from({ length: 10 }, (_, i) => `condor_tool_${i}`);
    vi.mocked(fetchToolMappingDrift).mockResolvedValue(driftReport([{ ...DRIFT, unmapped: many }]));
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.findAll('[data-af-drift-unmapped] li')).toHaveLength(3);
    expect(wrapper.get('[data-af-drift-unmapped] button').text()).toBe('7 more');
  });

  it('lists each component more than one service serves, with its services', async () => {
    const CONFLICT: ComponentConflict = {
      method: 'resources/read',
      component: 'docs://page/{slug}',
      services: ['left', 'right'],
      observed_at: 1756450000,
    };
    vi.mocked(fetchToolMappingDrift).mockResolvedValue(driftReport([], lintServices(), [CONFLICT]));
    const wrapper = mount(AdminPage);
    await flushPromises();

    const row = wrapper.get('[data-af-component-conflict]');
    expect(row.text()).toContain('docs://page/{slug}');
    expect(row.text()).toContain('resources/read');
    expect(row.findAll('li').map((li) => li.text())).toEqual(['left', 'right']);
  });

  it('shows no conflict table when no component is served twice', async () => {
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.find('[data-af-component-conflict]').exists()).toBe(false);
  });

  it('renders an error state when fetchToolMappingDrift fails', async () => {
    vi.mocked(fetchToolMappingDrift).mockRejectedValue(new Error('boom'));
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.text()).toContain('Could not load tool mapping drift');
  });
});

describe('AdminPage maintenance confirmation', () => {
  beforeEach(() => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
  });

  it('asks before enabling and does not call the API until confirmed', async () => {
    vi.mocked(setMaintenanceStatus).mockResolvedValue(ENABLED);
    const wrapper = mount(AdminPage);
    await flushPromises();

    await wrapper.get('[data-af-maintenance-reason]').setValue('Postgres upgrade');
    await wrapper.get('[data-af-maintenance-enable]').trigger('click');

    expect(setMaintenanceStatus).not.toHaveBeenCalled();
    const dialog = wrapper.get('dialog');
    expect(dialog.text()).toContain('Enable maintenance mode?');
    expect(dialog.text()).toContain('"Postgres upgrade"');

    await dialog.get('.btn.af-danger').trigger('click');
    await flushPromises();
    expect(setMaintenanceStatus).toHaveBeenCalledWith(true, 'Postgres upgrade');
  });

  it('cancelling the dialog leaves maintenance off', async () => {
    const wrapper = mount(AdminPage);
    await flushPromises();

    await wrapper.get('[data-af-maintenance-enable]').trigger('click');
    await wrapper.get('dialog .btn[data-variant="ghost"]').trigger('click');

    expect(setMaintenanceStatus).not.toHaveBeenCalled();
  });

  it('disables without asking', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(ENABLED);
    vi.mocked(setMaintenanceStatus).mockResolvedValue(DISABLED);
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.find('[data-af-maintenance-enable]').exists()).toBe(false);
    await wrapper.get('[data-af-maintenance-disable]').trigger('click');
    await flushPromises();
    expect(setMaintenanceStatus).toHaveBeenCalledWith(false);
  });
});

describe('AdminPage banner', () => {
  const MISMATCH: AnnotationMismatch = {
    service: 'rucio',
    tool: 'rucio_list_dids',
    declared_read_only_hint: false,
    resolved_action_type: 'read',
    resolved_via: 'default',
    permission: 'read_data',
  };

  beforeEach(() => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
  });

  it('is absent when nothing is wrong', async () => {
    const wrapper = mount(AdminPage);
    await flushPromises();
    expect(wrapper.find('[data-af-admin-banner]').exists()).toBe(false);
  });

  // The shell's maintenance bar (Base.astro) already tells every visitor, so
  // the page keeps the details in its Maintenance mode section instead of a
  // second banner.
  it('has no banner when only maintenance is on; the section carries the details', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(ENABLED);
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.find('[data-af-admin-banner]').exists()).toBe(false);
    const section = wrapper.get('#ap-maintenance');
    expect(section.text()).toContain('Scheduled Postgres upgrade');
    expect(section.text()).toContain('Everyone without the admin permission is refused');
  });

  it('is a warning with the count when mismatches or drift are found', async () => {
    vi.mocked(fetchAnnotationMismatches).mockResolvedValue(mismatchReport([MISMATCH]));
    const wrapper = mount(AdminPage);
    await flushPromises();

    const banner = wrapper.get('[data-af-admin-banner]');
    expect(banner.classes()).toContain('warn');
    expect(banner.attributes('role')).toBe('alert');
    expect(banner.text()).toContain('1 tool configuration issue found');
    expect(banner.text()).toContain('1 annotation mismatch');
  });

  it('counts components served by more than one service', async () => {
    vi.mocked(fetchToolMappingDrift).mockResolvedValue(
      driftReport([], lintServices(), [
        {
          method: 'prompts/get',
          component: 'summarize',
          services: ['left', 'right'],
          observed_at: 1756450000,
        },
      ]),
    );
    const wrapper = mount(AdminPage);
    await flushPromises();

    const banner = wrapper.get('[data-af-admin-banner]');
    expect(banner.text()).toContain('1 tool configuration issue found');
    expect(banner.text()).toContain('1 resource or prompt served by more than one service');
  });

  it('shows only the warning when maintenance is on and issues exist', async () => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(ENABLED);
    vi.mocked(fetchAnnotationMismatches).mockResolvedValue(mismatchReport([MISMATCH]));
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.findAll('[data-af-admin-banner]')).toHaveLength(1);
    expect(wrapper.get('[data-af-admin-banner]').classes()).toContain('warn');
    expect(wrapper.get('[data-af-maintenance-status]').text()).toContain('On');
  });
});

describe('AdminPage credmon', () => {
  const RUN = {
    outcome: 'partial',
    trigger: 'timer',
    holder: 'broker-0',
    started_at: 1756450000,
    finished_at: Math.floor(Date.now() / 1000) - 60,
    last_success_at: Math.floor(Date.now() / 1000) - 60,
    stored: { krb5: 3 },
    not_linked: {},
    skipped_no_posix: {},
    not_entitled: { krb5: 2 },
    failed: { krb5: 1 },
    removed: { krb5: 4 },
    errors: ['example-user: refused'],
    errors_truncated: 2,
  };
  const ENABLED_CREDMON: CredmonStatus = {
    enabled: true,
    kinds: ['krb5'],
    service_prefix: 'condor_credd_',
    interval_seconds: 300,
    last_run: RUN as CredmonStatus['last_run'],
  };

  beforeEach(() => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
  });

  it('says it is not enabled when the broker has credmon off', async () => {
    const wrapper = mount(AdminPage);
    await flushPromises();
    expect(wrapper.text()).toContain('Not enabled on this broker');
  });

  it('shows the health as a status mark with its word, and the per-kind counts', async () => {
    vi.mocked(fetchCredmonStatus).mockResolvedValue(ENABLED_CREDMON);
    const wrapper = mount(AdminPage);
    await flushPromises();

    const health = wrapper.get('[data-af-credmon-health]');
    expect(health.find('.af-mark.warn').exists()).toBe(true);
    expect(health.text()).toBe('Needs attention');
    expect(wrapper.text()).toContain('condor_credd_krb5');
  });

  it('shows the not-entitled and removed counts as their own columns', async () => {
    vi.mocked(fetchCredmonStatus).mockResolvedValue(ENABLED_CREDMON);
    const wrapper = mount(AdminPage);
    await flushPromises();

    const section = wrapper.get('[aria-labelledby="ap-credmon-title"]');
    const headers = section.findAll('thead th').map((th) => th.text());
    const cells = section
      .findAll('tbody tr')[0]!
      .findAll('td')
      .map((td) => td.text());
    const column = (name: string) => cells[headers.indexOf(name)];
    expect(column('Skipped: not entitled')).toBe('2');
    expect(column('Removed from credd')).toBe('4');
  });

  it('lists the last run errors, with the truncated count, in a disclosure', async () => {
    vi.mocked(fetchCredmonStatus).mockResolvedValue(ENABLED_CREDMON);
    const wrapper = mount(AdminPage);
    await flushPromises();

    const toggle = wrapper
      .findAll('button')
      .find((b) => b.text().startsWith('Errors from the last run'));
    expect(toggle?.text()).toContain('(3)');
    expect(wrapper.text()).toContain('example-user: refused');
    expect(wrapper.text()).toContain('+2 more not shown.');
  });

  it('runs a sync, reloads the status and disables the button meanwhile', async () => {
    vi.mocked(fetchCredmonStatus).mockResolvedValue(ENABLED_CREDMON);
    let finish!: (run: NonNullable<CredmonStatus['last_run']>) => void;
    vi.mocked(runCredmonSync).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const wrapper = mount(AdminPage);
    await flushPromises();

    await wrapper.get('[data-af-credmon-sync]').trigger('click');
    expect(wrapper.get('[data-af-credmon-sync]').attributes('disabled')).toBeDefined();
    expect(wrapper.get('[data-af-credmon-sync]').text()).toBe('Syncing…');

    finish(RUN as NonNullable<CredmonStatus['last_run']>);
    await flushPromises();
    expect(fetchCredmonStatus).toHaveBeenCalledTimes(2);
    expect(wrapper.get('[data-af-credmon-sync]').text()).toBe('Run sync now');
  });

  it('surfaces a failed sync in an alert', async () => {
    vi.mocked(fetchCredmonStatus).mockResolvedValue(ENABLED_CREDMON);
    vi.mocked(runCredmonSync).mockRejectedValue(new Error('credd unreachable'));
    const wrapper = mount(AdminPage);
    await flushPromises();

    await wrapper.get('[data-af-credmon-sync]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[role="alert"]').text()).toContain('credd unreachable');
  });

  it('offers no sync button when the broker has credmon off', async () => {
    const wrapper = mount(AdminPage);
    await flushPromises();
    expect(wrapper.find('[data-af-credmon-sync]').exists()).toBe(false);
  });

  describe('when the status cannot be loaded (issue #658)', () => {
    async function statusFails(): Promise<void> {
      const { APIError } = await import('../../lib/api');
      vi.mocked(fetchCredmonStatus).mockRejectedValueOnce(
        new APIError(500, 'Internal Server Error', '{"detail":"Internal server error"}'),
      );
    }

    it('shows the load error and still offers the sync button', async () => {
      await statusFails();
      const wrapper = mount(AdminPage);
      await flushPromises();

      const section = wrapper.get('[aria-labelledby="ap-credmon-title"]');
      expect(section.get('[role="alert"]').text()).toContain('Could not load credmon status');
      expect(section.get('[data-af-credmon-sync]').text()).toBe('Run sync now');
    });

    it('runs the sync and reloads the status, which replaces the error', async () => {
      await statusFails();
      vi.mocked(fetchCredmonStatus).mockResolvedValueOnce(ENABLED_CREDMON);
      vi.mocked(runCredmonSync).mockResolvedValue(RUN as NonNullable<CredmonStatus['last_run']>);
      const wrapper = mount(AdminPage);
      await flushPromises();

      await wrapper.get('[data-af-credmon-sync]').trigger('click');
      await flushPromises();

      const section = wrapper.get('[aria-labelledby="ap-credmon-title"]');
      expect(runCredmonSync).toHaveBeenCalledTimes(1);
      expect(fetchCredmonStatus).toHaveBeenCalledTimes(2);
      expect(section.find('[role="alert"]').exists()).toBe(false);
      expect(section.get('[data-af-credmon-health]').text()).toBe('Needs attention');
    });

    it('shows a 409 (a cycle already running) as a message and does not reload', async () => {
      await statusFails();
      const { APIError } = await import('../../lib/api');
      vi.mocked(runCredmonSync).mockRejectedValue(
        new APIError(
          409,
          'Conflict',
          JSON.stringify({
            detail:
              'A credmon sync cycle is already running (the scheduled job or another replica) -- retry shortly.',
          }),
        ),
      );
      const wrapper = mount(AdminPage);
      await flushPromises();

      await wrapper.get('[data-af-credmon-sync]').trigger('click');
      await flushPromises();

      const section = wrapper.get('[aria-labelledby="ap-credmon-title"]');
      const alerts = section.findAll('[role="alert"]').map((a) => a.text());
      expect(alerts.some((t) => t.includes('Could not run sync'))).toBe(true);
      expect(
        alerts.some((t) => t.includes('already running (the scheduled job or another replica)')),
      ).toBe(true);
      expect(alerts.some((t) => t.includes('Could not load credmon status'))).toBe(true);
      expect(fetchCredmonStatus).toHaveBeenCalledTimes(1);
    });

    it('says credmon is not enabled when the sync answers 404', async () => {
      await statusFails();
      const { APIError } = await import('../../lib/api');
      vi.mocked(runCredmonSync).mockRejectedValue(new APIError(404, 'Not Found', '{}'));
      const wrapper = mount(AdminPage);
      await flushPromises();

      await wrapper.get('[data-af-credmon-sync]').trigger('click');
      await flushPromises();

      expect(wrapper.get('[aria-labelledby="ap-credmon-title"]').text()).toContain(
        'The HTCondor credmon integration is not enabled on this broker.',
      );
    });
  });

  it('offers Run sync now only to a holder of platform:credmon:write', async () => {
    vi.mocked(fetchCredmonStatus).mockResolvedValue(ENABLED_CREDMON);
    grantPermissions(['platform:diagnostics:read']);
    const reader = mount(AdminPage);
    await flushPromises();
    expect(reader.find('#ap-credmon-title').exists()).toBe(true);
    expect(reader.find('[data-af-credmon-sync]').exists()).toBe(false);

    grantPermissions(['platform:diagnostics:read', 'platform:credmon:write']);
    const writer = mount(AdminPage);
    await flushPromises();
    expect(writer.find('[data-af-credmon-sync]').exists()).toBe(true);
  });

  it('shows no section to a holder of admin alone', async () => {
    grantPermissions(['admin']);
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.findAll('section')).toHaveLength(0);
  });
});

describe('AdminPage lint observation status (issue #332)', () => {
  const MISMATCH: AnnotationMismatch = {
    service: 'rucio',
    tool: 'rucio_list_dids',
    declared_read_only_hint: false,
    resolved_action_type: 'read',
    resolved_via: 'default',
    permission: 'read_data',
  };

  beforeEach(() => {
    vi.mocked(fetchAdminMaintenanceStatus).mockResolvedValue(DISABLED);
  });

  it('says "not yet observed since" rather than "clean" when nothing was observed', async () => {
    vi.mocked(fetchAnnotationMismatches).mockResolvedValue(mismatchReport([], lintServices(false)));
    vi.mocked(fetchToolMappingDrift).mockResolvedValue(driftReport([], lintServices(false)));
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.find('#ap-mismatches').text()).toContain('Not yet observed since');
    expect(wrapper.find('#ap-mismatches').text()).not.toContain('No mismatches.');
    expect(wrapper.find('#ap-drift').text()).toContain('Not yet observed since');
    expect(wrapper.find('#ap-drift').text()).not.toContain('No tool mapping drift.');
  });

  it('reads "No mismatches." only once every service has been observed', async () => {
    vi.mocked(fetchAnnotationMismatches).mockResolvedValue(mismatchReport([]));
    const wrapper = mount(AdminPage);
    await flushPromises();

    const section = wrapper.find('#ap-mismatches').text();
    expect(section).toContain('No mismatches.');
    expect(section).not.toContain('Not yet observed');
  });

  it('qualifies an empty table when only some services were observed', async () => {
    vi.mocked(fetchAnnotationMismatches).mockResolvedValue(
      mismatchReport(
        [],
        [
          { service: 'ami', last_observed: null },
          { service: 'rucio', last_observed: OBSERVED_AT },
        ],
      ),
    );
    const wrapper = mount(AdminPage);
    await flushPromises();

    const section = wrapper.find('#ap-mismatches').text();
    expect(section).toContain('No mismatches among the observed services');
    expect(section).not.toContain('No mismatches.');
  });

  it('lists when each service was last observed, or that it was not', async () => {
    vi.mocked(fetchAnnotationMismatches).mockResolvedValue(
      mismatchReport(
        [MISMATCH],
        [
          { service: 'ami', last_observed: null },
          { service: 'rucio', last_observed: OBSERVED_AT },
        ],
      ),
    );
    const wrapper = mount(AdminPage);
    await flushPromises();

    const rows = wrapper.findAll('#ap-mismatches [data-af-observed] li').map((li) => li.text());
    expect(rows).toHaveLength(2);
    expect(rows[0]).toMatch(/^ami\b.*not yet observed since/i);
    expect(rows[1]).toMatch(/^rucio\b.*observed/i);
    expect(rows[1]).not.toMatch(/not yet observed/i);
    expect(wrapper.find('#ap-mismatches').text()).toContain('rucio_list_dids');
  });

  it('shows the same observation list in the drift section', async () => {
    vi.mocked(fetchToolMappingDrift).mockResolvedValue(driftReport([], lintServices(false)));
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.findAll('#ap-drift [data-af-observed] li')).toHaveLength(2);
  });

  it('shows only the sections the caller holds a permission for', async () => {
    grantPermissions(['platform:diagnostics:read']);
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.find('#ap-mismatches').exists()).toBe(true);
    expect(wrapper.find('#ap-drift').exists()).toBe(true);
    expect(wrapper.find('input[role="combobox"]').exists()).toBe(false);
    expect(wrapper.find('[data-af-maintenance-enable]').exists()).toBe(false);
    expect(fetchMaintenanceStatus).not.toHaveBeenCalled();
    expect(fetchAdminMaintenanceStatus).not.toHaveBeenCalled();
  });

  it('offers the usage view only to a caller who can both search users and read usage', async () => {
    grantPermissions(['platform:users:read']);
    const searchOnly = mount(AdminPage);
    await flushPromises();
    const usageHeading = (w: VueWrapper) => w.find('#ap-usage-title').exists();
    // The token section's picker is there; the usage section is not.
    expect(searchOnly.find('input[role="combobox"]').exists()).toBe(true);
    expect(usageHeading(searchOnly)).toBe(false);

    grantPermissions(['platform:users:read', 'platform:usage:read']);
    const both = mount(AdminPage);
    await flushPromises();
    expect(usageHeading(both)).toBe(true);
  });

  it('shows no section when the permissions request fails', async () => {
    vi.mocked(fetchPermissions).mockRejectedValue(new Error('boom'));
    const wrapper = mount(AdminPage);
    await flushPromises();

    expect(wrapper.findAll('section')).toHaveLength(0);
  });
});
