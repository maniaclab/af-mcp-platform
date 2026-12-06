/**
 * Component tests for FeedbackPage.vue — /feedback/: report a problem, review
 * a draft an agent saved, and follow one's own reports (issue #587).
 *
 * The API layer and the /config.json switch are mocked.
 */
import { flushPromises, mount } from '@vue/test-utils';
import type { VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  FeedbackDraft,
  FeedbackDraftSummary,
  FeedbackReport,
  FeedbackSummary,
  PermissionGrant,
} from '../../lib/api';

vi.mock('../../lib/api', () => ({
  fetchPermissions: vi.fn(),
  fetchCatalog: vi.fn(),
  listFeedback: vi.fn(),
  fetchFeedbackReport: vi.fn(),
  fetchFeedbackDraft: vi.fn(),
  listFeedbackDrafts: vi.fn(),
  discardFeedbackDraft: vi.fn(),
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
  discardFeedbackDraft,
  fetchCatalog,
  fetchFeedbackDraft,
  fetchFeedbackReport,
  fetchPermissions,
  listFeedback,
  listFeedbackDrafts,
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
  via: 'human',
  followups: [
    { author_role: 'manager', body: 'We are looking into it.', created_at: 1, via: 'agent' },
  ],
};

const DRAFT: FeedbackDraft = {
  draft_id: 'd1',
  category: 'schema_problem',
  summary: 'Outdated schema',
  details: 'The tool schema lists a removed field.',
  service: 'servicex_service',
  audit_ids: ['6f1c1b4e-8f63-4c2a-9a39-2b1f5b0c1d2e'],
  client_name: 'claude-code',
};

const DRAFT_SUMMARY: FeedbackDraftSummary = {
  draft_id: 'd1',
  summary: 'Outdated schema',
  category: 'schema_problem',
  service: 'servicex_service',
  created_at: 1_764_800_000,
  expires_at: 1_765_404_800,
};

function setUrl(search: string): void {
  window.history.replaceState({}, '', `/feedback/${search}`);
}

/** Browser history traversal; jsdom fires popstate on a later task. */
async function traverse(step: () => void): Promise<void> {
  const moved = new Promise((resolve) =>
    window.addEventListener('popstate', resolve, { once: true }),
  );
  step();
  await moved;
  await flushPromises();
}
const goBack = () => traverse(() => window.history.back());
const goForward = () => traverse(() => window.history.forward());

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
  vi.mocked(listFeedbackDrafts).mockResolvedValue([]);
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

  it('lists the caller’s active reports first, with a way to a new report and no form', async () => {
    const wrapper = await mountPage();

    expect(listFeedback).toHaveBeenCalledWith({ state: 'active', limit: 25, offset: 0 });
    expect(wrapper.get('[data-af-feedback-list]').text()).toContain('servicex_get_structure fails');
    expect(wrapper.get('[data-af-feedback-list]').text()).toContain('Acknowledged');
    // The summary wraps so the table fits its box instead of pushing Updated off the edge.
    expect(wrapper.get('[data-af-feedback-list] tbody td').classes()).toContain('af-wrap');
    expect(wrapper.get('[data-af-state]').text()).toContain('Finished (4)');
    expect(wrapper.get('[data-af-new-report]').text()).toBe('New report');
    expect(wrapper.find('[data-af-feedback-form]').exists()).toBe(false);
    expect(wrapper.find('[data-af-feedback-detail]').exists()).toBe(false);
  });

  it('switches to finished reports and pages on, keeping the position in the URL', async () => {
    vi.mocked(listFeedback).mockResolvedValue({
      reports: [],
      has_more: true,
      active_count: 0,
      finished_count: 30,
    });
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
    expect(window.location.search).toBe('?state=finished&page=2');
  });

  it('opens the form on its own view, and Back returns to the list', async () => {
    const wrapper = await mountPage();

    await wrapper.get('[data-af-new-report]').trigger('click');
    await flushPromises();

    expect(window.location.search).toBe('?new=1');
    expect(wrapper.find('[data-af-feedback-form]').exists()).toBe(true);
    expect(wrapper.find('[data-af-feedback-list]').exists()).toBe(false);
    expect(wrapper.get('[data-af-feedback-form]').text()).toContain('Markdown supported');

    await goBack();

    expect(window.location.search).toBe('');
    expect(wrapper.find('[data-af-feedback-form]').exists()).toBe(false);
    expect(wrapper.find('[data-af-feedback-list]').exists()).toBe(true);
  });

  it('sends nothing until the user confirms, then sends the form and shows the report', async () => {
    setUrl('?new=1');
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
    expect(window.location.search).toBe(`?report=${REPORT_ID}`);
    expect(wrapper.find('[data-af-feedback-form]').exists()).toBe(false);
    expect(wrapper.get('[data-af-feedback-detail]').text()).toContain(
      'Sent. The feedback managers will review it.',
    );
  });

  it('shows the broker’s reason when a report is refused', async () => {
    setUrl('?new=1');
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
    expect(window.location.search).toBe('?new=1');
  });

  it('opens a draft an agent saved in the form, prefilled, and sends it with its id', async () => {
    setUrl('?draft=d1');
    vi.mocked(fetchFeedbackDraft).mockResolvedValue(DRAFT);
    vi.mocked(submitFeedback).mockResolvedValue(REPORT);
    const wrapper = await mountPage();

    expect(fetchFeedbackDraft).toHaveBeenCalledWith('d1');
    expect(listFeedback).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain('claude-code prepared this report');
    expect((wrapper.get('#fb-summary').element as HTMLInputElement).value).toBe('Outdated schema');

    await wrapper.get('[data-af-feedback-form]').trigger('submit');
    await wrapper.get('dialog').findAll('button').at(-1)!.trigger('click');
    await flushPromises();

    expect(submitFeedback).toHaveBeenCalledWith(
      expect.objectContaining({ draft_id: 'd1', category: 'schema_problem' }),
    );
    expect(window.location.search).toBe(`?report=${REPORT_ID}`);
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

  it('shows only the report the URL names: its details, then the conversation', async () => {
    setUrl(`?report=${REPORT_ID}`);

    const wrapper = await mountPage();

    const detail = wrapper.get('[data-af-feedback-detail]');
    expect(fetchFeedbackReport).toHaveBeenCalledWith(REPORT_ID);
    expect(listFeedback).not.toHaveBeenCalled();
    expect(wrapper.find('[data-af-feedback-form]').exists()).toBe(false);
    expect(wrapper.find('[data-af-feedback-list]').exists()).toBe(false);
    expect(detail.get('h2').text()).toBe('servicex_get_structure fails');
    expect(detail.find('a[href="https://issues.example.org/123"]').exists()).toBe(true);
    const messages = detail.findAll('[data-af-message]');
    expect(messages.map((m) => m.get('b').text())).toEqual(['You', 'Feedback team']);
    expect(messages[0].text()).toContain('It returns a 500 after 30 s.');
    expect(messages[1].text()).toContain('We are looking into it.');
    expect(messages.map((m) => m.get('[data-af-via]').attributes('data-af-via'))).toEqual([
      'human',
      'agent',
    ]);
  });

  it('adds a follow-up to the open report', async () => {
    setUrl(`?report=${REPORT_ID}`);
    vi.mocked(addFeedbackFollowup).mockResolvedValue({
      ...REPORT,
      followups: [
        ...REPORT.followups,
        { author_role: 'reporter', body: 'Still failing.', created_at: 2, via: 'human' },
      ],
    });
    const wrapper = await mountPage();

    const detail = wrapper.get('[data-af-feedback-detail]');
    expect(detail.get('[data-af-followup-form]').text()).toContain('Markdown supported');
    await detail.get('#fb-followup').setValue('Still failing.');
    await detail.get('[data-af-followup-form]').trigger('submit');
    await flushPromises();

    expect(addFeedbackFollowup).toHaveBeenCalledWith(REPORT_ID, 'Still failing.');
    expect(wrapper.findAll('[data-af-message]').at(-1)!.text()).toContain('Still failing.');
  });

  it('opens a report from the list, and back and forward move between them', async () => {
    const wrapper = await mountPage();

    await wrapper.get('[data-af-feedback-list] a').trigger('click');
    await flushPromises();

    expect(window.location.search).toBe(`?report=${REPORT_ID}`);
    expect(wrapper.find('[data-af-feedback-list]').exists()).toBe(false);
    expect(wrapper.find('[data-af-feedback-detail]').exists()).toBe(true);

    await goBack();
    expect(window.location.search).toBe('');
    expect(wrapper.find('[data-af-feedback-list]').exists()).toBe(true);
    expect(wrapper.find('[data-af-feedback-detail]').exists()).toBe(false);

    await goForward();
    expect(window.location.search).toBe(`?report=${REPORT_ID}`);
    expect(wrapper.find('[data-af-feedback-detail]').exists()).toBe(true);
  });

  it('returns to the list position it came from', async () => {
    setUrl(`?state=finished&report=${REPORT_ID}`);
    const wrapper = await mountPage();

    await wrapper.get('[data-af-back]').trigger('click');
    await flushPromises();

    expect(window.location.search).toBe('?state=finished');
    expect(listFeedback).toHaveBeenCalledWith({ state: 'finished', limit: 25, offset: 0 });
  });

  it('lists the caller’s drafts above the reports, each linking to its review', async () => {
    vi.mocked(listFeedbackDrafts).mockResolvedValue([DRAFT_SUMMARY]);
    vi.mocked(fetchFeedbackDraft).mockResolvedValue(DRAFT);

    const wrapper = await mountPage();

    const drafts = wrapper.get('[data-af-draft-list]');
    expect(drafts.text()).toContain('Outdated schema');
    expect(drafts.text()).toContain('Wrong or outdated schema');
    expect(drafts.get('a').attributes('href')).toBe('/feedback/?draft=d1');
    expect(drafts.get('[data-af-draft-expires]').text()).not.toBe('');
    const html = wrapper.html();
    expect(html.indexOf('data-af-draft-list')).toBeLessThan(html.indexOf('data-af-feedback-list'));

    await drafts.get('a').trigger('click');
    await flushPromises();

    expect(window.location.search).toBe('?draft=d1');
    expect(fetchFeedbackDraft).toHaveBeenCalledWith('d1');
  });

  it('shows no drafts section when the caller has none', async () => {
    const wrapper = await mountPage();

    expect(listFeedbackDrafts).toHaveBeenCalled();
    expect(wrapper.find('[data-af-draft-list]').exists()).toBe(false);
    expect(wrapper.find('[data-af-feedback-list]').exists()).toBe(true);
  });

  it('offers Discard only on a draft, not on a new report', async () => {
    setUrl('?new=1');
    const wrapper = await mountPage();

    expect(wrapper.find('[data-af-discard-draft]').exists()).toBe(false);
  });

  it('discards a draft only once confirmed, then returns to the list and says so', async () => {
    setUrl('?draft=d1');
    vi.mocked(fetchFeedbackDraft).mockResolvedValue(DRAFT);
    vi.mocked(discardFeedbackDraft).mockResolvedValue(undefined);
    const wrapper = await mountPage();

    await wrapper.get('[data-af-discard-draft]').trigger('click');
    expect(discardFeedbackDraft).not.toHaveBeenCalled();
    const dialog = wrapper.get('[data-af-discard-dialog]');
    expect(dialog.text()).toContain('Outdated schema');

    await dialog.findAll('button').at(-1)!.trigger('click');
    await flushPromises();

    expect(discardFeedbackDraft).toHaveBeenCalledWith('d1');
    expect(submitFeedback).not.toHaveBeenCalled();
    expect(window.location.search).toBe('');
    expect(wrapper.find('[data-af-feedback-form]').exists()).toBe(false);
    expect(wrapper.get('[data-af-discarded]').text()).toContain('Draft discarded');
    expect(listFeedbackDrafts).toHaveBeenCalled();
  });

  it('keeps the draft open and shows the reason when a discard fails', async () => {
    setUrl('?draft=d1');
    vi.mocked(fetchFeedbackDraft).mockResolvedValue(DRAFT);
    vi.mocked(discardFeedbackDraft).mockRejectedValue(
      new APIError(404, 'Not Found', JSON.stringify({ detail: 'Feedback draft not found.' })),
    );
    const wrapper = await mountPage();

    await wrapper.get('[data-af-discard-draft]').trigger('click');
    await wrapper.get('[data-af-discard-dialog]').findAll('button').at(-1)!.trigger('click');
    await flushPromises();

    expect(wrapper.text()).toContain('Feedback draft not found.');
    expect(window.location.search).toBe('?draft=d1');
  });
});
