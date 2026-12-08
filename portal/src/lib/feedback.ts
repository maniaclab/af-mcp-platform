/**
 * feedback.ts — the feedback inbox's display rules (issue #587), shared by
 * FeedbackPage.vue, TriagePage.vue and the nav in Base.astro.
 *
 * The values mirror broker/src/af_mcp_broker/feedback/models.py; the broker
 * validates every submission itself, so these only drive the form and the
 * labels. Whether a page shows at all is the deployment's switch
 * (/config.json `features.feedback`) and the caller's permissions
 * (GET /v1/permissions), never a broker probe.
 */
import type { CatalogResponse, PermissionGrant, TriageHistoryEntry } from './api';

export const CATEGORY_OPTIONS = [
  { value: 'broken_tool', label: 'Broken tool' },
  { value: 'wrong_result', label: 'Wrong result' },
  { value: 'schema_problem', label: 'Wrong or outdated schema' },
  { value: 'platform_problem', label: 'Platform problem' },
  { value: 'documentation', label: 'Documentation' },
] as const;

export const STATUS_OPTIONS = [
  { value: 'submitted', label: 'Submitted' },
  { value: 'acknowledged', label: 'Acknowledged' },
  { value: 'in_progress', label: 'In progress' },
  { value: 'forwarded', label: 'Forwarded' },
  { value: 'resolved', label: 'Resolved' },
  { value: 'closed', label: 'Closed' },
] as const;

// Setting one of these finishes the report; the triage page asks first.
const FINAL_STATUSES: ReadonlySet<string> = new Set(['resolved', 'closed']);

export const MAX_SUMMARY_CHARS = 200;
export const MAX_DETAILS_CHARS = 10_000;
export const MAX_FOLLOWUP_CHARS = 5_000;

export const REPORT_FEEDBACK_PERMISSION = 'report_feedback';
export const MANAGE_FEEDBACK_PERMISSION = 'manage_feedback';

/** Which inbox pages the caller sees: none while the inbox is off, else one per permission held. */
export function feedbackAccess(
  enabled: boolean,
  grants: readonly PermissionGrant[],
): { report: boolean; triage: boolean } {
  const held = new Set(grants.map((g) => g.permission));
  return {
    report: enabled && held.has(REPORT_FEEDBACK_PERMISSION),
    triage: enabled && held.has(MANAGE_FEEDBACK_PERMISSION),
  };
}

function labelFrom(options: readonly { value: string; label: string }[], value: string): string {
  return options.find((o) => o.value === value)?.label ?? value;
}

export function categoryLabel(category: string): string {
  return labelFrom(CATEGORY_OPTIONS, category);
}

export function statusLabel(status: string): string {
  return labelFrom(STATUS_OPTIONS, status);
}

export function isFinalStatus(status: string): boolean {
  return FINAL_STATUSES.has(status);
}

/** A key or field name as words: `client_version` reads "Client version". */
function asWords(name: string): string {
  const words = name.replaceAll('_', ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

// The keys the broker attaches to a report's context at submission.
const CONTEXT_LABELS: Readonly<Record<string, string>> = {
  broker_version: 'Broker version',
  client_name: 'Client',
};

/** The label for a context key; a key the portal does not know reads as words. */
export function contextLabel(key: string): string {
  return CONTEXT_LABELS[key] ?? asWords(key);
}

/** One audit_id a report cites, with what the broker recorded of the call when it could resolve it. */
export interface CallContext {
  audit_id: string;
  tool?: string;
  service?: string;
  outcome?: string;
  duration_ms?: number;
  status_code?: number;
  upstream_status?: number;
  backend_version?: string;
  request_id?: string;
}

/** The context entries that read as a label and a value: everything but the cited calls. */
export function contextEntries(context: Record<string, unknown>): [string, unknown][] {
  return Object.entries(context).filter(([key]) => key !== 'calls');
}

/** The calls the broker resolved at submission, one per cited audit id. */
export function contextCalls(context: Record<string, unknown>): CallContext[] {
  return Array.isArray(context.calls) ? (context.calls as CallContext[]) : [];
}

/** What the broker recorded of a call, or that it has no record of it. */
export function describeCall(call: CallContext): string {
  if (call.tool === undefined) return 'No usage record';
  const outcome = [call.outcome];
  if (call.duration_ms !== undefined) outcome.push(`${call.duration_ms} ms`);
  if (call.status_code !== undefined) outcome.push(`status ${call.status_code}`);
  if (call.upstream_status !== undefined) outcome.push(`upstream status ${call.upstream_status}`);
  if (call.backend_version !== undefined) outcome.push(`backend ${call.backend_version}`);
  if (call.request_id !== undefined) outcome.push(`request ${call.request_id}`);
  return `${call.tool} on ${call.service}: ${outcome.join(', ')}`;
}

// ── Services ───────────────────────────────────────────────────────────────
// A report names a service by its registry name; both pages show the
// catalog's display name instead, and the raw name when the catalog does not
// list it (it failed to load, or the service was removed since).

export interface ServiceOption {
  name: string;
  label: string;
}

/** The catalog's services, each with its display name. */
export function serviceOptions(catalog: CatalogResponse): ServiceOption[] {
  return catalog.servers.map((s) => ({ name: s.name, label: s.display_name }));
}

/** How *name* reads: its catalog display name, the name itself, or "None" for no service. */
export function serviceLabel(services: readonly ServiceOption[], name: string | null): string {
  if (!name) return 'None';
  return services.find((s) => s.name === name)?.label ?? name;
}

/** *services* plus *current* when the catalog does not list it, so a select never drops the value it holds. */
export function selectableServices(
  services: readonly ServiceOption[],
  current: string,
): ServiceOption[] {
  const options = [...services];
  if (current && !options.some((o) => o.name === current)) {
    options.push({ name: current, label: current });
  }
  return options;
}

// ── History ────────────────────────────────────────────────────────────────

/**
 * One history entry as a sentence. A follow-up's or internal note's
 * `new_value` is its id, which means nothing to a reader, so those say only
 * what was added; an added link is returned apart from its text so the page
 * can render it as a link.
 */
export function describeHistoryEntry(
  entry: Pick<TriageHistoryEntry, 'field' | 'old_value' | 'new_value'>,
  labelService: (name: string | null) => string,
): { text: string; link: string | null } {
  const { field, old_value: from, new_value: to } = entry;
  if (field === 'followup') return { text: 'Follow-up added', link: null };
  if (field === 'internal_note') return { text: 'Internal note added', link: null };
  if (field === 'external_link') return { text: 'Link added:', link: to };
  let label: (value: string | null) => string = (value) => value ?? 'None';
  if (field === 'status') label = (value) => (value ? statusLabel(value) : 'None');
  if (field === 'service') label = labelService;
  const name = asWords(field);
  const text =
    from === null
      ? `${name} set to ${label(to)}`
      : `${name} changed from ${label(from)} to ${label(to)}`;
  return { text, link: null };
}

/**
 * Unhide the sidebar entries tagged `data-af-feedback-nav="report"` or
 * `"triage"` that *access* allows. Base.astro renders them hidden, as it does
 * the Admin entry: this is a static build with no per-request auth state.
 */
export function revealFeedbackNav(
  root: ParentNode,
  access: { report: boolean; triage: boolean },
): void {
  root.querySelectorAll<HTMLElement>('[data-af-feedback-nav]').forEach((el) => {
    const which = el.dataset.afFeedbackNav;
    if ((which === 'report' && access.report) || (which === 'triage' && access.triage)) {
      el.hidden = false;
    }
  });
}

// ── List positions ─────────────────────────────────────────────────────────
// A list opens on its active reports, page 1, as an issue tracker opens on
// its open issues. Active is any status before resolved or closed; finished
// is those two. The
// position lives in the query string so a filtered page survives a reload
// and can be linked to.

export const PAGE_SIZE = 25;

export type ListState = 'active' | 'finished' | 'all';
const LIST_STATES: ReadonlySet<string> = new Set(['active', 'finished', 'all']);

export interface ListPosition {
  state: ListState;
  page: number;
  /** The page's own filters (category, reporter, ...); an empty value is no filter. */
  filters: Record<string, string>;
}

/** The position in *search*; an unknown state or page reads as the default. */
export function readListPosition(search: string, filterKeys: readonly string[]): ListPosition {
  const params = new URLSearchParams(search);
  const state = params.get('state') ?? '';
  const page = Number(params.get('page'));
  const filters: Record<string, string> = {};
  for (const key of filterKeys) {
    const value = params.get(key);
    if (value) filters[key] = value;
  }
  return {
    state: LIST_STATES.has(state) ? (state as ListState) : 'active',
    page: Number.isInteger(page) && page > 1 ? page : 1,
    filters,
  };
}

// ── Views ──────────────────────────────────────────────────────────────────
// Each page shows one view at a time, as an issue tracker does: the list, one
// report (`?report=<id>`) or, on the Feedback page, the form (`?new=1`, or
// `?draft=<id>` to prefill it from a draft an agent saved). The list position
// stays in the query string beside the view, so going back to the list
// returns to the same state, page and filters.

export type FeedbackView =
  { kind: 'list' } | { kind: 'new'; draftId: string | null } | { kind: 'report'; reportId: string };

/** The view *search* names; a report wins over the form, and anything else is the list. */
export function readView(search: string): FeedbackView {
  const params = new URLSearchParams(search);
  const reportId = params.get('report');
  if (reportId) return { kind: 'report', reportId };
  const draftId = params.get('draft');
  if (draftId) return { kind: 'new', draftId };
  if (params.has('new')) return { kind: 'new', draftId: null };
  return { kind: 'list' };
}

/** The query string for *position* and *view*, without the defaults; '' when nothing is set. */
export function listSearch(position: ListPosition, view: FeedbackView): string {
  const params = new URLSearchParams();
  if (position.state !== 'active') params.set('state', position.state);
  if (position.page > 1) params.set('page', String(position.page));
  for (const [key, value] of Object.entries(position.filters)) {
    if (value) params.set(key, value);
  }
  if (view.kind === 'report') params.set('report', view.reportId);
  if (view.kind === 'new') {
    if (view.draftId) params.set('draft', view.draftId);
    else params.set('new', '1');
  }
  const query = params.toString();
  return query ? `?${query}` : '';
}

export interface PageParams {
  state?: 'active' | 'finished';
  limit: number;
  offset: number;
}

/** The broker's paging for *position*: `all` sends no state. */
export function pageParams(position: ListPosition): PageParams {
  return {
    ...(position.state === 'all' ? {} : { state: position.state }),
    limit: PAGE_SIZE,
    offset: (position.page - 1) * PAGE_SIZE,
  };
}

export interface StateCounts {
  active_count: number;
  finished_count: number;
}

function stateTotal(state: ListState, counts: StateCounts): number {
  if (state === 'active') return counts.active_count;
  if (state === 'finished') return counts.finished_count;
  return counts.active_count + counts.finished_count;
}

/** The state choices, each labelled with how many reports it holds. */
export function stateOptions(counts: StateCounts): { value: ListState; label: string }[] {
  return [
    { value: 'active', label: `Active (${counts.active_count})` },
    { value: 'finished', label: `Finished (${counts.finished_count})` },
    { value: 'all', label: `All (${stateTotal('all', counts)})` },
  ];
}

/** How many pages *state* fills at PAGE_SIZE; at least one, so an empty list still has page 1. */
export function pageCount(state: ListState, counts: StateCounts): number {
  return Math.max(1, Math.ceil(stateTotal(state, counts) / PAGE_SIZE));
}
