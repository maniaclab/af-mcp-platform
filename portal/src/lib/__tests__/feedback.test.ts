/**
 * The feedback inbox's display rules (issue #587): who sees which page, and
 * how categories and statuses read.
 */
import { describe, expect, it } from 'vitest';
import type { PermissionGrant } from '../api';
import {
  CATEGORY_OPTIONS,
  PAGE_SIZE,
  STATUS_OPTIONS,
  categoryLabel,
  contextCalls,
  contextEntries,
  contextLabel,
  describeCall,
  describeHistoryEntry,
  feedbackAccess,
  isFinalStatus,
  listSearch,
  pageCount,
  pageParams,
  readListPosition,
  readView,
  revealFeedbackNav,
  selectableServices,
  serviceLabel,
  serviceOptions,
  stateOptions,
  statusLabel,
} from '../feedback';
import type { FeedbackView, ListPosition } from '../feedback';

const DEFAULT_POSITION: ListPosition = { state: 'active', page: 1, filters: {} };

function grant(permission: string): PermissionGrant {
  return { permission, targets: [], action_types: ['state_change'] };
}

describe('feedbackAccess()', () => {
  it('shows each page only to holders of its permission', () => {
    expect(feedbackAccess(true, [grant('report_feedback')])).toEqual({
      report: true,
      triage: false,
    });
    expect(feedbackAccess(true, [grant('report_feedback'), grant('manage_feedback')])).toEqual({
      report: true,
      triage: true,
    });
  });

  it('shows nothing while the inbox is off, whatever the permissions', () => {
    expect(feedbackAccess(false, [grant('report_feedback'), grant('manage_feedback')])).toEqual({
      report: false,
      triage: false,
    });
  });
});

describe('labels', () => {
  it('lists the broker’s categories and statuses in the broker’s order', () => {
    expect(CATEGORY_OPTIONS.map((c) => c.value)).toEqual([
      'broken_tool',
      'wrong_result',
      'schema_problem',
      'platform_problem',
      'documentation',
    ]);
    expect(STATUS_OPTIONS.map((s) => s.value)).toEqual([
      'submitted',
      'acknowledged',
      'in_progress',
      'forwarded',
      'resolved',
      'closed',
    ]);
  });

  it('labels known values and passes unknown ones through', () => {
    expect(categoryLabel('wrong_result')).toBe('Wrong result');
    expect(statusLabel('in_progress')).toBe('In progress');
    expect(statusLabel('archived')).toBe('archived');
  });

  it('treats resolved and closed as final', () => {
    expect(isFinalStatus('resolved')).toBe(true);
    expect(isFinalStatus('closed')).toBe(true);
    expect(isFinalStatus('forwarded')).toBe(false);
  });
});

describe('revealFeedbackNav()', () => {
  it('unhides only the nav entries the caller may use', () => {
    document.body.innerHTML = `
      <li hidden data-af-feedback-nav="report">Feedback</li>
      <li hidden data-af-feedback-nav="triage">Triage</li>`;

    revealFeedbackNav(document, { report: true, triage: false });

    const [report, triage] = document.querySelectorAll<HTMLElement>('[data-af-feedback-nav]');
    expect(report.hidden).toBe(false);
    expect(triage.hidden).toBe(true);
  });
});

describe('list positions', () => {
  it('reads the state, page and named filters from the query string, defaulting to page 1 of the active reports', () => {
    expect(readListPosition('', ['category'])).toEqual({ state: 'active', page: 1, filters: {} });
    expect(
      readListPosition('?state=finished&page=3&category=documentation&other=x', ['category']),
    ).toEqual({ state: 'finished', page: 3, filters: { category: 'documentation' } });
  });

  it('falls back to the defaults for a state or page it does not know', () => {
    expect(readListPosition('?state=everything&page=-2', [])).toEqual({
      state: 'active',
      page: 1,
      filters: {},
    });
    expect(readListPosition('?state=all&page=2.5', []).state).toBe('all');
    expect(readListPosition('?page=2.5', []).page).toBe(1);
  });

  it('writes a position and a view back, leaving out the defaults and empty filters', () => {
    expect(
      listSearch({ state: 'active', page: 1, filters: { reporter: '' } }, { kind: 'list' }),
    ).toBe('');
    expect(
      listSearch(
        { state: 'all', page: 2, filters: { category: 'documentation' } },
        { kind: 'report', reportId: 'r-1' },
      ),
    ).toBe('?state=all&page=2&category=documentation&report=r-1');
    expect(listSearch(DEFAULT_POSITION, { kind: 'new', draftId: null })).toBe('?new=1');
    expect(listSearch(DEFAULT_POSITION, { kind: 'new', draftId: 'd-1' })).toBe('?draft=d-1');
  });

  it('turns a position into the broker’s state, limit and offset', () => {
    expect(pageParams({ state: 'active', page: 1, filters: {} })).toEqual({
      state: 'active',
      limit: PAGE_SIZE,
      offset: 0,
    });
    expect(pageParams({ state: 'all', page: 3, filters: {} })).toEqual({
      limit: PAGE_SIZE,
      offset: 2 * PAGE_SIZE,
    });
  });

  it('counts the pages of the chosen state, at least one', () => {
    const counts = { active_count: 26, finished_count: 0 };
    expect(pageCount('active', counts)).toBe(2);
    expect(pageCount('finished', counts)).toBe(1);
    expect(pageCount('all', { active_count: 25, finished_count: 25 })).toBe(2);
  });

  it('labels the state choices with the broker’s totals', () => {
    expect(stateOptions({ active_count: 12, finished_count: 30 })).toEqual([
      { value: 'active', label: 'Active (12)' },
      { value: 'finished', label: 'Finished (30)' },
      { value: 'all', label: 'All (42)' },
    ]);
  });
});

describe('readView()', () => {
  it('opens the list when the URL names no report and no form', () => {
    expect(readView('')).toEqual({ kind: 'list' });
    expect(readView('?state=finished&page=2')).toEqual({ kind: 'list' });
  });

  it('opens one report, whatever list position sits beside it', () => {
    expect(readView('?state=all&report=r-1')).toEqual({ kind: 'report', reportId: 'r-1' });
  });

  it('opens the form for ?new=1 and for a draft, which it prefills', () => {
    expect(readView('?new=1')).toEqual({ kind: 'new', draftId: null });
    expect(readView('?draft=d-1')).toEqual({ kind: 'new', draftId: 'd-1' });
  });

  it('round-trips every view through listSearch()', () => {
    const views: FeedbackView[] = [
      { kind: 'list' },
      { kind: 'new', draftId: null },
      { kind: 'new', draftId: 'd-1' },
      { kind: 'report', reportId: 'r-1' },
    ];
    for (const view of views) {
      expect(readView(listSearch(DEFAULT_POSITION, view))).toEqual(view);
    }
  });
});

describe('services', () => {
  const SERVICES = serviceOptions({
    servers: [
      { name: 'servicex', display_name: 'ServiceX' },
      { name: 'rucio', display_name: 'Rucio' },
    ],
  } as never);

  it('names each catalog service by its display name', () => {
    expect(SERVICES).toEqual([
      { name: 'servicex', label: 'ServiceX' },
      { name: 'rucio', label: 'Rucio' },
    ]);
    expect(serviceLabel(SERVICES, 'servicex')).toBe('ServiceX');
  });

  it('falls back to the raw name, and reads no service as None', () => {
    expect(serviceLabel(SERVICES, 'servicex_service')).toBe('servicex_service');
    expect(serviceLabel([], 'servicex')).toBe('servicex');
    expect(serviceLabel(SERVICES, null)).toBe('None');
  });

  it('keeps a service the catalog does not list selectable', () => {
    expect(selectableServices(SERVICES, 'servicex')).toEqual(SERVICES);
    expect(selectableServices(SERVICES, 'af-credmon')).toEqual([
      ...SERVICES,
      { name: 'af-credmon', label: 'af-credmon' },
    ]);
    expect(selectableServices(SERVICES, '')).toEqual(SERVICES);
  });
});

describe('contextLabel()', () => {
  it('names the keys the broker attaches', () => {
    expect(contextLabel('broker_version')).toBe('Broker version');
    expect(contextLabel('client_name')).toBe('Client');
  });

  it('reads an unknown key as words', () => {
    expect(contextLabel('client_version')).toBe('Client version');
    expect(contextLabel('region')).toBe('Region');
  });
});

describe('describeHistoryEntry()', () => {
  const label = (name: string | null) => (name === 'servicex' ? 'ServiceX' : (name ?? 'None'));
  const entry = (field: string, old_value: string | null, new_value: string | null) => ({
    field,
    old_value,
    new_value,
  });

  it('says what a follow-up or note added, never its id', () => {
    const id = '1d2c3b4a-0000-4000-8000-000000000001';
    expect(describeHistoryEntry(entry('followup', null, id), label)).toEqual({
      text: 'Follow-up added',
      link: null,
    });
    expect(describeHistoryEntry(entry('internal_note', null, id), label)).toEqual({
      text: 'Internal note added',
      link: null,
    });
  });

  it('gives an added link as a link', () => {
    expect(
      describeHistoryEntry(entry('external_link', null, 'https://example.org/i/1'), label),
    ).toEqual({ text: 'Link added:', link: 'https://example.org/i/1' });
  });

  it('labels status and service values, and says when a value was first set', () => {
    expect(describeHistoryEntry(entry('status', 'submitted', 'in_progress'), label).text).toBe(
      'Status changed from Submitted to In progress',
    );
    expect(describeHistoryEntry(entry('service', 'servicex', null), label).text).toBe(
      'Service changed from ServiceX to None',
    );
    expect(describeHistoryEntry(entry('classification', null, 'servicex-client'), label).text).toBe(
      'Classification set to servicex-client',
    );
    expect(describeHistoryEntry(entry('classification', 'a', 'b'), label).text).toBe(
      'Classification changed from a to b',
    );
  });

  it('reads an unknown field as words', () => {
    expect(describeHistoryEntry(entry('priority', 'low', 'high'), label).text).toBe(
      'Priority changed from low to high',
    );
  });
});

describe('the cited calls in a report context', () => {
  const resolved = {
    audit_id: 'a-1',
    tool: 'servicex_get_structure',
    service: 'servicex_service',
    outcome: 'error',
    duration_ms: 1500,
    request_id: 'req-674',
  };

  it('keeps the calls out of the labelled context entries', () => {
    const context = { broker_version: '9.9.9', calls: [resolved] };

    expect(contextEntries(context)).toEqual([['broker_version', '9.9.9']]);
    expect(contextCalls(context)).toEqual([resolved]);
  });

  it('has no calls when the report cited none', () => {
    expect(contextCalls({ broker_version: '9.9.9' })).toEqual([]);
  });

  it('says what the broker recorded of a call', () => {
    expect(describeCall(resolved)).toBe(
      'servicex_get_structure on servicex_service: error, 1500 ms, request req-674',
    );
  });

  it('adds the statuses and the backend version the broker recorded', () => {
    expect(
      describeCall({
        ...resolved,
        status_code: 403,
        upstream_status: 503,
        backend_version: '1.4.2',
      }),
    ).toBe(
      'servicex_get_structure on servicex_service: error, 1500 ms, status 403, upstream status 503, backend 1.4.2, request req-674',
    );
  });

  it('says the broker has no record of an id it could not resolve', () => {
    expect(describeCall({ audit_id: 'a-2' })).toBe('No usage record');
  });
});
