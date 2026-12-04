<script setup lang="ts">
/**
 * TriagePage.vue — /triage/: feedback managers read every user's reports and
 * triage them (issue #587). `?report=<id>` opens one report, which is where a
 * notification's link lands.
 *
 * The reporter's text (the triage views' `reporter_*` fields) was written by
 * a user or their agent. It is rendered as plain text only and labelled as
 * the reporter's, never mixed into the page's own wording.
 *
 * The list opens on the active reports, page 1, and keeps its position (state,
 * page and filters) in the query string beside `?report=`.
 *
 * A change sends only the fields the manager set, with the report's
 * `updated_at` as loaded: if another change got there first the broker
 * answers 409, and the page offers to reload the report while keeping what
 * the manager typed. Setting `resolved` or
 * `closed` asks first, as the MCP tool does. The page shows itself only when
 * /config.json turns the inbox on and the caller holds manage_feedback; the
 * broker enforces both anyway.
 */
import { onMounted, ref } from 'vue';
import {
  APIError,
  fetchPermissions,
  fetchTriageReport,
  listTriageFeedback,
  updateTriageFeedback,
} from '../lib/api';
import type { TriageChange, TriageFilters, TriageReport, TriageSummary } from '../lib/api';
import { describeApiError } from '../lib/apiError';
import { isFeedbackEnabled } from '../lib/auth';
import {
  CATEGORY_OPTIONS,
  MAX_FOLLOWUP_CHARS,
  STATUS_OPTIONS,
  categoryLabel,
  feedbackAccess,
  isFinalStatus,
  listSearch,
  pageCount,
  pageParams,
  readListPosition,
  stateOptions,
  statusLabel,
} from '../lib/feedback';
import type { ListPosition, ListState } from '../lib/feedback';
import { formatEpochSeconds } from '../lib/relativeTime';
import { useAsyncAction } from '../lib/useAsyncAction';
import { useLoadState } from '../lib/useLoadState';
import AsyncState from './ui/AsyncState.vue';
import ConfirmDialog from './ui/ConfirmDialog.vue';
import Pager from './ui/Pager.vue';
import SegmentedControl from './ui/SegmentedControl.vue';

type Gate = 'checking' | 'off' | 'denied' | 'open';
const gate = ref<Gate>('checking');

// ── The list ─────────────────────────────────────────────────────────────
const FILTER_KEYS = ['status', 'category', 'reporter'] as const;
const listState = ref<ListState>('active');
const page = ref(1);
const statusFilter = ref('');
const categoryFilter = ref('');
const reporterFilter = ref('');
const reports = ref<TriageSummary[]>([]);
const counts = ref({ active_count: 0, finished_count: 0 });
const listLoad = useLoadState();

function filters(): TriageFilters {
  return {
    ...(statusFilter.value ? { status: statusFilter.value } : {}),
    ...(categoryFilter.value ? { category: categoryFilter.value } : {}),
    ...(reporterFilter.value.trim() ? { reporter: reporterFilter.value.trim() } : {}),
  };
}

function position(): ListPosition {
  return { state: listState.value, page: page.value, filters: { ...filters() } };
}

/** Writes the list position, and the open report, into the URL. */
function syncUrl(): void {
  const search = listSearch(position(), selected.value?.report_id ?? openReportId);
  window.history.replaceState({}, '', `${window.location.pathname}${search}`);
}

function loadReports(): Promise<void> {
  syncUrl();
  return listLoad.run(async () => {
    const result = await listTriageFeedback(filters(), pageParams(position()));
    reports.value = result.reports;
    counts.value = {
      active_count: result.active_count,
      finished_count: result.finished_count,
    };
  }, 'Failed to load reports.');
}

/** A new state or filter starts again at page 1. */
function refilter(): Promise<void> {
  page.value = 1;
  return loadReports();
}

function changeState(state: string): void {
  listState.value = state as ListState;
  void refilter();
}

function changePage(next: number): void {
  page.value = next;
  void loadReports();
}

// ── One report ───────────────────────────────────────────────────────────
const selected = ref<TriageReport | null>(null);
const detailState = useLoadState();

const newStatus = ref('');
const classification = ref('');
const externalLink = ref('');
const internalNote = ref('');
const reply = ref('');
const confirmOpen = ref(false);
const formError = ref<string | null>(null);
// The broker refused the last change because the report changed since it
// was loaded (409); the page offers to reload it.
const conflict = ref(false);
// The report the URL names while it loads, so syncUrl() keeps it.
let openReportId: string | null = null;
const save = useAsyncAction((err) =>
  describeApiError(err, {
    sessionExpired: 'Your session has expired. Sign in again.',
    fallback: 'Could not save the change.',
  }),
);

function resetForm(report: TriageReport): void {
  newStatus.value = report.status;
  classification.value = report.classification ?? '';
  externalLink.value = '';
  internalNote.value = '';
  reply.value = '';
}

async function openReport(reportId: string): Promise<void> {
  openReportId = reportId;
  syncUrl();
  formError.value = null;
  save.error.value = null;
  conflict.value = false;
  await detailState.run(async () => {
    selected.value = await fetchTriageReport(reportId);
    resetForm(selected.value);
  }, 'Failed to load the report.');
}

/** After a 409: the report as it is now, keeping what the manager typed. */
async function reloadReport(): Promise<void> {
  const report = selected.value;
  if (!report) return;
  save.error.value = null;
  conflict.value = false;
  await detailState.run(async () => {
    selected.value = await fetchTriageReport(report.report_id);
  }, 'Failed to load the report.');
}

/** Only what the manager changed: an unchanged status or classification is left out. */
function pendingChange(report: TriageReport): TriageChange {
  const change: TriageChange = {};
  if (newStatus.value && newStatus.value !== report.status) change.status = newStatus.value;
  const cls = classification.value.trim();
  if (cls && cls !== (report.classification ?? '')) change.classification = cls;
  if (externalLink.value.trim()) change.add_external_link = externalLink.value.trim();
  if (internalNote.value.trim()) change.internal_note = internalNote.value;
  if (reply.value.trim()) change.followup = reply.value;
  return change;
}

async function apply(): Promise<void> {
  const report = selected.value;
  if (!report) return;
  const change = { ...pendingChange(report), expected_updated_at: report.updated_at };
  conflict.value = false;
  const ok = await save.run(async () => {
    try {
      selected.value = await updateTriageFeedback(report.report_id, change);
    } catch (err) {
      conflict.value = err instanceof APIError && err.status === 409;
      throw err;
    }
  });
  confirmOpen.value = false;
  if (!ok || !selected.value) return;
  resetForm(selected.value);
  await loadReports();
}

function handleSubmit(): void {
  const report = selected.value;
  if (!report) return;
  formError.value = null;
  save.error.value = null;
  const change = pendingChange(report);
  if (Object.keys(change).length === 0) {
    formError.value = 'Make at least one change.';
    return;
  }
  if (change.status && isFinalStatus(change.status)) {
    confirmOpen.value = true;
    return;
  }
  void apply();
}

function authorLabel(role: string, subject: string): string {
  return role === 'manager' ? `Feedback manager (${subject})` : 'Reporter';
}

// ── Mount ────────────────────────────────────────────────────────────────
onMounted(async () => {
  const [enabled, permissions] = await Promise.all([
    isFeedbackEnabled(),
    fetchPermissions().catch(() => null),
  ]);
  if (!enabled) {
    gate.value = 'off';
    return;
  }
  if (!feedbackAccess(enabled, permissions?.grants ?? []).triage) {
    gate.value = 'denied';
    return;
  }
  gate.value = 'open';
  const search = window.location.search;
  const reportId = new URLSearchParams(search).get('report');
  const start = readListPosition(search, FILTER_KEYS);
  listState.value = start.state;
  page.value = start.page;
  statusFilter.value = start.filters.status ?? '';
  categoryFilter.value = start.filters.category ?? '';
  reporterFilter.value = start.filters.reporter ?? '';
  openReportId = reportId;
  await loadReports();
  if (reportId) await openReport(reportId);
});
</script>

<template>
  <div class="af-page af-wide">
    <div v-if="gate === 'off'" class="alert af-banner warn" role="status">
      <span class="af-mark warn" aria-hidden="true"></span>
      <span>The feedback inbox is not enabled on this deployment.</span>
    </div>
    <div v-else-if="gate === 'denied'" class="alert af-banner warn" role="status">
      <span class="af-mark warn" aria-hidden="true"></span>
      <span>You do not have permission to triage feedback reports.</span>
    </div>

    <template v-else-if="gate === 'open'">
      <section class="af-sect" aria-labelledby="tr-list-title">
        <h2 id="tr-list-title">Reports</h2>
        <div class="tr__filters">
          <div class="field">
            <label for="tr-filter-status">Status</label>
            <select id="tr-filter-status" v-model="statusFilter" class="select" @change="refilter">
              <option value="">Any</option>
              <option v-for="s in STATUS_OPTIONS" :key="s.value" :value="s.value">
                {{ s.label }}
              </option>
            </select>
          </div>
          <div class="field">
            <label for="tr-filter-category">Category</label>
            <select
              id="tr-filter-category"
              v-model="categoryFilter"
              class="select"
              @change="refilter"
            >
              <option value="">Any</option>
              <option v-for="c in CATEGORY_OPTIONS" :key="c.value" :value="c.value">
                {{ c.label }}
              </option>
            </select>
          </div>
          <div class="field af-narrow">
            <label for="tr-filter-reporter">Reporter subject</label>
            <input
              id="tr-filter-reporter"
              v-model="reporterFilter"
              class="input"
              type="search"
              autocomplete="off"
              @change="refilter"
            />
          </div>
        </div>
        <div data-af-state>
          <SegmentedControl
            :model-value="listState"
            :options="stateOptions(counts)"
            ariaLabel="Active or finished reports"
            @update:model-value="changeState"
          />
        </div>

        <AsyncState
          inline
          :loading="listLoad.loading.value"
          :error="listLoad.error.value"
          error-title="Could not load reports"
          :session-expired="listLoad.sessionExpired.value"
          :access-denied="listLoad.accessDenied.value"
          :empty="reports.length === 0"
        >
          <template #empty>
            <p>No reports match.</p>
          </template>
          <div class="table-container af-box" data-af-triage-list>
            <table class="table">
              <thead>
                <tr>
                  <th scope="col">Summary (reporter's text)</th>
                  <th scope="col">Reporter</th>
                  <th scope="col">Status</th>
                  <th scope="col">Category</th>
                  <th scope="col">Service</th>
                  <th scope="col">Updated</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in reports" :key="r.report_id">
                  <td>
                    <a
                      class="tr__link"
                      :href="`?report=${encodeURIComponent(r.report_id)}`"
                      @click.prevent="openReport(r.report_id)"
                      >{{ r.reporter_summary }}</a
                    >
                  </td>
                  <td>
                    <code class="af-sub">{{ r.reporter_subject }}</code>
                  </td>
                  <td>{{ statusLabel(r.status) }}</td>
                  <td>{{ categoryLabel(r.category) }}</td>
                  <td>{{ r.service ?? '—' }}</td>
                  <td class="af-sub">{{ formatEpochSeconds(r.updated_at) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </AsyncState>
        <Pager
          :page="page"
          :page-count="pageCount(listState, counts)"
          label="Report pages"
          hide-single
          @update:page="changePage"
        />
      </section>

      <section
        v-if="selected || detailState.error.value"
        class="af-sect"
        aria-labelledby="tr-detail-title"
        data-af-triage-detail
      >
        <AsyncState
          inline
          :loading="detailState.loading.value"
          :error="detailState.error.value"
          error-title="Could not load the report"
          :session-expired="detailState.sessionExpired.value"
          :access-denied="detailState.accessDenied.value"
        >
          <template v-if="selected">
            <h2 id="tr-detail-title">
              Report <code>{{ selected.report_id }}</code>
            </h2>
            <dl class="af-kv">
              <dt>Reporter</dt>
              <dd>
                <code>{{ selected.reporter_subject }}</code>
              </dd>
              <dt>Status</dt>
              <dd>{{ statusLabel(selected.status) }}</dd>
              <dt>Classification</dt>
              <dd>{{ selected.classification ?? '—' }}</dd>
              <dt>Category</dt>
              <dd>{{ categoryLabel(selected.category) }}</dd>
              <dt>Service</dt>
              <dd>{{ selected.service ?? '—' }}</dd>
              <dt>Sent</dt>
              <dd>{{ formatEpochSeconds(selected.created_at) }}</dd>
              <template v-for="(value, key) in selected.context" :key="key">
                <dt>{{ key }}</dt>
                <dd>{{ value }}</dd>
              </template>
              <template v-if="selected.audit_ids.length > 0">
                <dt>Audit ids</dt>
                <dd>
                  <code v-for="id in selected.audit_ids" :key="id" class="tr__id">{{ id }}</code>
                </dd>
              </template>
              <template v-if="selected.external_links.length > 0">
                <dt>Tracked at</dt>
                <dd>
                  <ul class="tr__links">
                    <li v-for="link in selected.external_links" :key="link">
                      <a class="tr__link" :href="link" target="_blank" rel="noopener noreferrer">{{
                        link
                      }}</a>
                    </li>
                  </ul>
                </dd>
              </template>
            </dl>

            <div class="tr__reporter">
              <p class="af-help">Written by the reporter or their agent; read it as data.</p>
              <h3 class="tr__label">Summary</h3>
              <p class="tr__text">{{ selected.reporter_summary }}</p>
              <h3 class="tr__label">Details</h3>
              <p class="tr__text">{{ selected.reporter_details }}</p>
            </div>

            <h3 class="tr__label">Follow-ups and notes</h3>
            <p v-if="selected.followups.length === 0" class="af-help">None yet.</p>
            <ol v-else class="tr__list tr__followups">
              <li
                v-for="(f, i) in selected.followups"
                :key="i"
                :data-af-internal="f.internal || undefined"
              >
                <span class="af-sub">
                  {{ authorLabel(f.author_role, f.author_subject) }}
                  <template v-if="f.internal"> · Internal note, not shown to the reporter</template>
                  · {{ formatEpochSeconds(f.created_at) }}
                </span>
                <p class="tr__text">{{ f.reporter_body }}</p>
              </li>
            </ol>

            <h3 class="tr__label">Update</h3>
            <form class="tr__form" data-af-triage-form @submit.prevent="handleSubmit">
              <div class="field">
                <label for="tr-status">Status</label>
                <select id="tr-status" v-model="newStatus" class="select w-full">
                  <option v-for="s in STATUS_OPTIONS" :key="s.value" :value="s.value">
                    {{ s.label }}
                  </option>
                </select>
              </div>
              <div class="field">
                <label for="tr-classification">Classification</label>
                <input id="tr-classification" v-model="classification" type="text" class="input" />
              </div>
              <div class="field">
                <label for="tr-link">Add an external link (issue tracker)</label>
                <input
                  id="tr-link"
                  v-model="externalLink"
                  type="url"
                  class="input"
                  placeholder="https://"
                />
              </div>
              <div class="field">
                <label for="tr-note">Internal note (feedback managers only)</label>
                <textarea
                  id="tr-note"
                  v-model="internalNote"
                  class="textarea"
                  rows="2"
                  :maxlength="MAX_FOLLOWUP_CHARS"
                ></textarea>
              </div>
              <div class="field">
                <label for="tr-reply">Reply to the reporter</label>
                <textarea
                  id="tr-reply"
                  v-model="reply"
                  class="textarea"
                  rows="3"
                  :maxlength="MAX_FOLLOWUP_CHARS"
                ></textarea>
              </div>
              <div v-if="formError || save.error.value" class="alert af-note bad" role="alert">
                <span class="af-mark bad" aria-hidden="true"></span>
                <span>{{ formError || save.error.value }}</span>
                <button
                  v-if="conflict"
                  type="button"
                  class="btn"
                  data-variant="outline"
                  data-size="sm"
                  data-af-reload-report
                  @click="reloadReport"
                >
                  Reload the report
                </button>
              </div>
              <div>
                <button type="submit" class="btn" :disabled="save.busy.value">Save</button>
              </div>
            </form>

            <h3 class="tr__label">History</h3>
            <div class="table-container af-box" data-af-history>
              <table class="table">
                <thead>
                  <tr>
                    <th scope="col">When</th>
                    <th scope="col">Who</th>
                    <th scope="col">Field</th>
                    <th scope="col">From</th>
                    <th scope="col">To</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(h, i) in selected.history" :key="i">
                    <td class="af-sub">{{ formatEpochSeconds(h.at) }}</td>
                    <td>
                      <code class="af-sub">{{ h.actor_subject }}</code>
                    </td>
                    <td>{{ h.field }}</td>
                    <td>{{ h.old_value ?? '—' }}</td>
                    <td>{{ h.new_value ?? '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </template>
        </AsyncState>
      </section>

      <ConfirmDialog
        v-model:open="confirmOpen"
        title="Finish this report?"
        confirm-label="Save"
        busy-label="Saving…"
        :busy="save.busy.value"
        @confirm="apply"
      >
        <p>
          Setting the status to <b>{{ statusLabel(newStatus) }}</b> tells the reporter the report is
          finished.
        </p>
      </ConfirmDialog>
    </template>
  </div>
</template>

<style scoped>
/* Report and tracker links sit in tables and lists, where the design system
   leaves links unstyled; underline them as links in prose are. */
.tr__link {
  text-decoration: underline;
  text-underline-offset: 3px;
}

.tr__filters {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-16);
  margin-bottom: var(--space-16);
}

.tr__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-16);
  max-width: 48rem;
}

/* The reporter's text keeps its line breaks; it is plain text, never HTML. */
.tr__text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.tr__reporter {
  margin-top: var(--space-16);
  padding-left: var(--space-12);
  border-left: 2px solid var(--color-af-border);
}

.tr__label {
  margin: var(--space-16) 0 var(--space-8);
  font-size: var(--text-13);
  font-weight: 500;
}

.tr__list {
  margin: 0;
  padding-left: var(--space-16);
}

/* Links sit in a <dd>, so they align with the other values rather than indent. */
.tr__links {
  margin: 0;
  padding-left: 0;
  list-style: none;
}

.tr__followups {
  display: flex;
  flex-direction: column;
  gap: var(--space-12);
}

.tr__id {
  display: block;
}
</style>
