/**
 * The feedback inbox's API client (issue #587): each function hits the
 * matching /v1 route with the right method, query and body.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  addFeedbackFollowup,
  discardFeedbackDraft,
  fetchFeedbackDraft,
  fetchFeedbackReport,
  fetchTriageReport,
  listFeedback,
  listFeedbackDrafts,
  listTriageFeedback,
  submitFeedback,
  updateTriageFeedback,
} from '../api';
import * as auth from '../auth';

vi.mock('../auth', () => ({
  getAccessToken: vi.fn(),
  renewAccessToken: vi.fn(),
  isOidcConfigured: vi.fn(),
}));

const realFetch = globalThis.fetch;

beforeEach(() => {
  vi.restoreAllMocks();
  vi.mocked(auth.getAccessToken).mockResolvedValue('test-token');
  vi.mocked(auth.isOidcConfigured).mockResolvedValue(true);
  vi.mocked(auth.renewAccessToken).mockResolvedValue(null);
});

afterEach(() => {
  globalThis.fetch = realFetch;
});

function mockJson(status: number, body: unknown) {
  return vi.fn().mockImplementation(() =>
    Promise.resolve(
      new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      }),
    ),
  );
}

function lastCall(): [string, RequestInit] {
  return vi.mocked(globalThis.fetch).mock.calls.at(-1) as [string, RequestInit];
}

const REPORT_ID = '4b7b0e1e-0f2f-4f43-9a51-0c6a2b7d1e11';

describe('feedback client', () => {
  it('submitFeedback() POSTs the report, with the draft id when sending a draft', async () => {
    globalThis.fetch = mockJson(201, { report_id: REPORT_ID });
    await submitFeedback({
      category: 'broken_tool',
      summary: 's',
      details: 'd',
      service: null,
      audit_ids: [],
      draft_id: 'draft-1',
    });
    const [url, init] = lastCall();
    expect(url).toMatch(/\/v1\/feedback$/);
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      category: 'broken_tool',
      summary: 's',
      details: 'd',
      service: null,
      audit_ids: [],
      draft_id: 'draft-1',
    });
  });

  it('listFeedback() GETs one page of the caller’s reports', async () => {
    const page = { reports: [], has_more: false, active_count: 0, finished_count: 0 };
    globalThis.fetch = mockJson(200, page);
    await expect(listFeedback({ state: 'active', limit: 25, offset: 25 })).resolves.toEqual(page);
    expect(lastCall()[0]).toMatch(/\/v1\/feedback\?state=active&limit=25&offset=25$/);
    await listFeedback({ limit: 25, offset: 0 });
    expect(lastCall()[0]).toMatch(/\/v1\/feedback\?limit=25&offset=0$/);
  });

  it('fetchFeedbackReport() and fetchFeedbackDraft() encode the id into the path', async () => {
    globalThis.fetch = mockJson(200, {});
    await fetchFeedbackReport(REPORT_ID);
    expect(lastCall()[0]).toMatch(new RegExp(`/v1/feedback/${REPORT_ID}$`));
    await fetchFeedbackDraft('a/b');
    expect(lastCall()[0]).toMatch(/\/v1\/feedback\/drafts\/a%2Fb$/);
  });

  it('listFeedbackDrafts() GETs the caller’s drafts', async () => {
    const drafts = {
      drafts: [
        {
          draft_id: 'd1',
          summary: 's',
          category: 'broken_tool',
          service: null,
          created_at: 1,
          expires_at: 2,
        },
      ],
    };
    globalThis.fetch = mockJson(200, drafts);
    await expect(listFeedbackDrafts()).resolves.toEqual(drafts.drafts);
    expect(lastCall()[0]).toMatch(/\/v1\/feedback\/drafts$/);
  });

  it('discardFeedbackDraft() DELETEs the draft, its id encoded into the path', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    await expect(discardFeedbackDraft('a/b')).resolves.toBeUndefined();
    const [url, init] = lastCall();
    expect(url).toMatch(/\/v1\/feedback\/drafts\/a%2Fb$/);
    expect(init.method).toBe('DELETE');
  });

  it('addFeedbackFollowup() POSTs the body to the report’s followups', async () => {
    globalThis.fetch = mockJson(200, {});
    await addFeedbackFollowup(REPORT_ID, 'more');
    const [url, init] = lastCall();
    expect(url).toMatch(new RegExp(`/v1/feedback/${REPORT_ID}/followups$`));
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({ body: 'more' });
  });

  it('listTriageFeedback() passes only the filters that are set, and the page', async () => {
    globalThis.fetch = mockJson(200, { notice: 'n', reports: [] });
    await listTriageFeedback({ status: 'submitted', reporter: '' }, { limit: 25, offset: 0 });
    expect(lastCall()[0]).toMatch(/\/v1\/triage\/feedback\?status=submitted&limit=25&offset=0$/);
    await listTriageFeedback({ reporter: 'sub 1' }, { state: 'finished', limit: 25, offset: 50 });
    expect(lastCall()[0]).toMatch(
      /\/v1\/triage\/feedback\?reporter=sub\+1&state=finished&limit=25&offset=50$/,
    );
  });

  it('fetchTriageReport() and updateTriageFeedback() use the triage routes', async () => {
    globalThis.fetch = mockJson(200, {});
    await fetchTriageReport(REPORT_ID);
    expect(lastCall()[0]).toMatch(new RegExp(`/v1/triage/feedback/${REPORT_ID}$`));
    await updateTriageFeedback(REPORT_ID, { status: 'acknowledged', followup: 'thanks' });
    const [url, init] = lastCall();
    expect(url).toMatch(new RegExp(`/v1/triage/feedback/${REPORT_ID}$`));
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(init.body as string)).toEqual({ status: 'acknowledged', followup: 'thanks' });
  });
});
