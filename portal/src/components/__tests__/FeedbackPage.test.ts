/**
 * Component tests for FeedbackPage.vue — /feedback/: report a problem, review
 * a draft an agent saved, and follow one's own reports (issue #587).
 *
 * The API layer and the /config.json switch are mocked.
 */
import { flushPromises, mount } from '@vue/test-utils';
import type { VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { FeedbackReport, FeedbackSummary, PermissionGrant } from '../../lib/api';

vi.mock('../../lib/api', () => ({
  fetchPermissions: vi.fn(),
  fetchCatalog: vi.fn(),
  listFeedback: vi.fn(),
  fetchFeedbackReport: vi.fn(),
  fetchFeedbackDraft: vi.fn(),
  submitFeedback: vi.fn(),
  addFeedbackFollowup: vi.fn(),
  APIError: class APIError extends Error {
    constructor(
      public status: number,
      public statusText: string,
      public body: string,
    ) {
      super(`${status} ${statusText}`);
    }
  },
  SessionExpiredError: class SessionExpiredError extends Error {},
  AccessDeniedError: class AccessDeniedError extends Error {},
}));
vi.mock('../../lib/auth', () => ({ isFeedbackEnabled: vi.fn() }));

import {
  APIError,
  addFeedbackFollowup,
  fetchCatalog,
  fetchFeedbackDraft,
  fetchFeedbackReport,
  fetchPermissions,
  listFeedback,
  submitFeedback,
} from '../../lib/api';
import { isFeedbackEnabled } from '../../lib/auth';
import FeedbackPage from '../FeedbackPage.vue';

const REPORT_ID = '4b7b0e1e-0f2f-4f43-9a51-0c6a2b7d1e11';
const REPORTER: PermissionGrant = {
  permission: 'report_feedback',
  targets: [],
  action_types: ['state_change'],
};

const SUMMARY: FeedbackSummary = {
  report_id: REPORT_ID,
  status: 'acknowledged',
  category: 'broken_tool',
  service: 'servicex_service',
  summary: 'servicex_get_structure fails',
  created_at: 1_764_800_000,
  updated_at: 1_764_810_000,
};

const REPORT: FeedbackReport = {
  ...SUMMARY,
  details: 'It returns a 500 after 30 s.',
  audit_ids: [],
  external_links: ['https://issues.example.org/123'],
  followups: [{ author_role: 'manager', body: 'We are looking into it.', created_at: 1 }],
};

function setUrl(search: string): void {
  window.history.replaceState({}, '', `/feedback/${search}`);
}

async function mountPage(): Promise<VueWrapper> {
  const wrapper = mount(FeedbackPage, { attachTo: document.body });
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  vi.mocked(isFeedbackEnabled).mockResolvedValue(true);
  vi.mocked(fetchPermissions).mockResolvedValue({
    subject: 's',
    groups: [],
    grants: [REPORTER],
  });
  vi.mocked(fetchCatalog).mockResolvedValue({
    servers: [{ name: 'servicex_service', display_name: 'ServiceX' }],
  } as never);
  vi.mocked(listFeedback).mockResolvedValue({
    reports: [SUMMARY],
    has_more: false,
    active_count: 1,
    finished_count: 4,
  });
  vi.mocked(fetchFeedbackReport).mockResolvedValue(REPORT);
  setUrl('');
});

afterEach(() => {
  vi.clearAllMocks();
  document.body.innerHTML = '';
});

describe('FeedbackPage', () => {
  it('says the inbox is off and loads nothing when the deployment runs none', async () => {
    vi.mocked(isFeedbackEnabled).mockResolvedValue(false);

    const wrapper = await mountPage();

    expect(wrapper.text()).toContain('The feedback inbox is not enabled on this deployment.');
    expect(listFeedback).not.toHaveBeenCalled();
  });

  it('says so to a user without report_feedback', async () => {
    vi.mocked(fetchPermissions).mockResolvedValue({ subject: 's', groups: [], grants: [] });

    const wrapper = await mountPage();

    expect(wrapper.text()).toContain('You do not have permission to send feedback reports.');
    expect(listFeedback).not.toHaveBeenCalled();
  });

  it('lists the caller’s active reports first', async () => {
    const wrapper = await mountPage();

    expect(listFeedback).toHaveBeenCalledWith({ state: 'active', limit: 25, offset: 0 });
    expect(wrapper.get('[data-af-feedback-list]').text()).toContain('servicex_get_structure fails');
    expect(wrapper.get('[data-af-feedback-list]').text()).toContain('Acknowledged');
    expect(wrapper.get('[data-af-state]').text()).toContain('Finished (4)');
  });

  it('switches to finished reports and pages on, keeping a draft in the URL', async () => {
    vi.mocked(fetchFeedbackDraft).mockResolvedValue({
      draft_id: 'draft-1',
      category: 'broken_tool',
      summary: 'A draft',
      details: 'Saved by an agent.',
      service: null,
      audit_ids: [],
      client_name: null,
    });
    vi.mocked(listFeedback).mockResolvedValue({
      reports: [],
      has_more: true,
      active_count: 0,
      finished_count: 30,
    });
    setUrl('?draft=draft-1');
    const wrapper = await mountPage();

    expect(wrapper.text()).toContain('You have no active reports.');
    await wrapper
      .get('[data-af-state]')
      .findAll('button')
      .find((b) => b.text() === 'Finished (30)')!
      .trigger('click');
    await flushPromises();
    await wrapper.findAll('nav[aria-label="Report pages"] button').at(-1)!.trigger('click');
    await flushPromises();

    expect(listFeedback).toHaveBeenLastCalledWith({ state: 'finished', limit: 25, offset: 25 });
    expect(window.location.search).toBe('?state=finished&page=2&draft=draft-1');
  });

  it('sends nothing until the user confirms, then sends the form', async () => {
    vi.mocked(submitFeedback).mockResolvedValue({ ...REPORT, status: 'submitted' });
    const wrapper = await mountPage();

    await wrapper.get('#fb-category').setValue('wrong_result');
    await wrapper.get('#fb-summary').setValue('Wrong cross-section');
    await wrapper.get('#fb-details').setValue('AMI returns 0 pb.');
    await wrapper.get('[data-af-feedback-form]').trigger('submit');

    expect(submitFeedback).not.toHaveBeenCalled();
    const dialog = wrapper.get('dialog');
    expect(dialog.text()).toContain('Wrong cross-section');

    await dialog.findAll('button').at(-1)!.trigger('click');
    await flushPromises();

    expect(submitFeedback).toHaveBeenCalledWith({
      category: 'wrong_result',
      summary: 'Wrong cross-section',
      details: 'AMI returns 0 pb.',
      service: null,
      audit_ids: [],
    });
    expect(wrapper.text()).toContain('Sent. The feedback managers will review it.');
  });

  it('shows the broker’s reason when a report is refused', async () => {
    vi.mocked(submitFeedback).mockRejectedValue(
      new APIError(
        429,
        'Too Many Requests',
        JSON.stringify({ detail: 'Only one feedback report can be sent every 10 minutes.' }),
      ),
    );
    const wrapper = await mountPage();
    await wrapper.get('#fb-summary').setValue('s');
    await wrapper.get('#fb-details').setValue('d');
    await wrapper.get('[data-af-feedback-form]').trigger('submit');
    await wrapper.get('dialog').findAll('button').at(-1)!.trigger('click');
    await flushPromises();

    expect(wrapper.text()).toContain('Only one feedback report can be sent every 10 minutes.');
  });

  it('prefills a draft an agent saved and sends it with its id', async () => {
    setUrl('?draft=d1');
    vi.mocked(fetchFeedbackDraft).mockResolvedValue({
      draft_id: 'd1',
      category: 'schema_problem',
      summary: 'Outdated schema',
      details: 'The tool schema lists a removed field.',
      service: 'servicex_service',
      audit_ids: ['6f1c1b4e-8f63-4c2a-9a39-2b1f5b0c1d2e'],
      client_name: 'claude-code',
    });
    vi.mocked(submitFeedback).mockResolvedValue(REPORT);
    const wrapper = await mountPage();

    expect(fetchFeedbackDraft).toHaveBeenCalledWith('d1');
    expect(wrapper.text()).toContain('claude-code prepared this report');
    expect((wrapper.get('#fb-summary').element as HTMLInputElement).value).toBe('Outdated schema');

    await wrapper.get('[data-af-feedback-form]').trigger('submit');
    await wrapper.get('dialog').findAll('button').at(-1)!.trigger('click');
    await flushPromises();

    expect(submitFeedback).toHaveBeenCalledWith(
      expect.objectContaining({ draft_id: 'd1', category: 'schema_problem' }),
    );
    expect(window.location.search).not.toContain('draft=');
  });

  it('explains an expired draft and leaves the form empty', async () => {
    setUrl('?draft=gone');
    vi.mocked(fetchFeedbackDraft).mockRejectedValue(
      new APIError(404, 'Not Found', JSON.stringify({ detail: 'Feedback draft not found.' })),
    );

    const wrapper = await mountPage();

    expect(wrapper.text()).toContain('Feedback draft not found.');
    expect((wrapper.get('#fb-summary').element as HTMLInputElement).value).toBe('');
  });

  it('opens the report the URL names, with its replies, and adds a follow-up', async () => {
    setUrl(`?report=${REPORT_ID}`);
    vi.mocked(addFeedbackFollowup).mockResolvedValue({
      ...REPORT,
      followups: [
        ...REPORT.followups,
        { author_role: 'reporter', body: 'Still failing.', created_at: 2 },
      ],
    });
    const wrapper = await mountPage();

    const detail = wrapper.get('[data-af-feedback-detail]');
    expect(fetchFeedbackReport).toHaveBeenCalledWith(REPORT_ID);
    expect(detail.text()).toContain('It returns a 500 after 30 s.');
    expect(detail.text()).toContain('We are looking into it.');
    expect(detail.find('a[href="https://issues.example.org/123"]').exists()).toBe(true);

    await detail.get('#fb-followup').setValue('Still failing.');
    await detail.get('[data-af-followup-form]').trigger('submit');
    await flushPromises();

    expect(addFeedbackFollowup).toHaveBeenCalledWith(REPORT_ID, 'Still failing.');
    expect(wrapper.get('[data-af-feedback-detail]').text()).toContain('Still failing.');
  });
});
