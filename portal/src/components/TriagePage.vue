<script setup lang="ts">
/**
 * TriagePage.vue — /triage/: feedback managers read every user's reports and
 * triage them (issue #587). The page shows one view at a time
 * (useFeedbackView.ts): the list, or `?report=<id>`, one report alone, which
 * is where a notification's link lands. Back and Forward move between them.
 *
 * The reporter's text (the triage views' `reporter_*` fields) was written by
 * a user or their agent. It is rendered as sanitized Markdown
 * (FeedbackConversation.vue) and labelled as the reporter's, never mixed into
 * the page's own wording. Each person shows by the name the broker resolved
 * (`*_name`), with their subject on hover.
 *
 * The list opens on the active reports, page 1, and keeps its position (state,
 * page and filters) in the query string beside `?report=`, so going back to
 * the list returns to the same place.
 *
 * Services show by their catalog display name, as on the Feedback page; the
 * Update form can correct the report's service to another catalog service or
 * to none, and the history keeps the reporter's original.
 *
 * A change sends only the fields the manager set, with the report's
 * `updated_at` as loaded: if another change got there first the broker
 * answers 409, and the page offers to reload the report while keeping what
 * the manager typed. Setting `resolved` or
 * `closed` asks first, as the MCP tool does. The page shows itself only when
 * /config.json turns the inbox on and the caller holds manage_feedback; the
 * broker enforces both anyway.
 */
import { ArrowLeft } from '@lucide/vue';
import { computed, onMounted, ref } from 'vue';
import {
  APIError,
  fetchCatalog,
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
  contextCalls,
  contextEntries,
  contextLabel,
  describeCall,
  describeHistoryEntry,
  feedbackAccess,
  isFinalStatus,
  pageCount,
  pageParams,
  selectableServices,
  serviceOptions as catalogServices,
  serviceLabel as labelService,
  stateOptions,
  statusLabel,
} from '../lib/feedback';
import type { FeedbackView, ListPosition, ListState, ServiceOption } from '../lib/feedback';
import { formatEpochSeconds } from '../lib/relativeTime';
import { useAsyncAction } from '../lib/useAsyncAction';
import { useFeedbackView } from '../lib/useFeedbackView';
import { useLoadState } from '../lib/useLoadState';
import FeedbackConversation from './FeedbackConversation.vue';
import type { ConversationEntry } from './FeedbackConversation.vue';
import AsyncState from './ui/AsyncState.vue';
import ConfirmDialog from './ui/ConfirmDialog.vue';
import Pager from './ui/Pager.vue';
import SegmentedControl from './ui/SegmentedControl.vue';
import ViaMark from './ui/ViaMark.vue';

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
// The catalog's services, for display names and the service correction; empty
// until (or unless) the catalog loads, when raw names show instead.
const services = ref<ServiceOption[]>([]);

function serviceLabel(name: string | null): string {
  return labelService(services.value, name);
}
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

function loadReports(): Promise<void> {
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
  replaceUrl();
  return loadReports();
}

function changeState(state: string): void {
  listState.value = state as ListState;
  void refilter();
}

function changePage(next: number): void {
  page.value = next;
  replaceUrl();
  void loadReports();
}

// ── One report ───────────────────────────────────────────────────────────
const selected = ref<TriageReport | null>(null);

/**
 * What the broker recorded of the call a report cites as *id*; the id alone
 * when it has no record. Null when the report stored no calls at all (its
 * cited ids were never resolved), so nothing is claimed of them.
 */
function callFor(id: string) {
  const context = selected.value?.context ?? {};
  if (!('calls' in context)) return null;
  return contextCalls(context).find((call) => call.audit_id === id) ?? { audit_id: id };
}
const detailState = useLoadState();

const newStatus = ref('');
const classification = ref('');
// '' is no particular service, as the broker reads it.
const newService = ref('');
const externalLink = ref('');
const internalNote = ref('');
const reply = ref('');
const confirmOpen = ref(false);
const formError = ref<string | null>(null);
// The broker refused the last change because the report changed since it
// was loaded (409); the page offers to reload it.
const conflict = ref(false);
const save = useAsyncAction((err) =>
  describeApiError(err, {
    sessionExpired: 'Your session has expired. Sign in again.',
    fallback: 'Could not save the change.',
  }),
);

function resetForm(report: TriageReport): void {
  newStatus.value = report.status;
  classification.value = report.classification ?? '';
  newService.value = report.service ?? '';
  externalLink.value = '';
  internalNote.value = '';
  reply.value = '';
}

async function openReport(reportId: string): Promise<void> {
  if (selected.value?.report_id !== reportId) selected.value = null;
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

/** Only what the manager changed: an unchanged status, classification or service is left out. */
function pendingChange(report: TriageReport): TriageChange {
  const change: TriageChange = {};
  if (newStatus.value && newStatus.value !== report.status) change.status = newStatus.value;
  const cls = classification.value.trim();
  if (cls && cls !== (report.classification ?? '')) change.classification = cls;
  if (newService.value !== (report.service ?? '')) change.service = newService.value;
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

function roleLabel(role: string): string {
  return role === 'manager' ? 'Feedback manager' : 'Reporter';
}

/** The report's details first, as the conversation's opening message, then every follow-up and note. */
// The report's service stays selectable even when the catalog does not list it.
const serviceChoices = computed(() =>
  selectableServices(services.value, selected.value?.service ?? ''),
);

const history = computed(() =>
  (selected.value?.history ?? []).map((h) => ({
    ...h,
    change: describeHistoryEntry(h, serviceLabel),
  })),
);

const conversation = computed<ConversationEntry[]>(() => {
  const report = selected.value;
  if (!report) return [];
  return [
    {
      key: 'report',
      author: report.reporter_name,
      authorTitle: report.reporter_subject,
      via: report.via,
      role: roleLabel('reporter'),
      createdAt: report.created_at,
      body: report.reporter_details,
    },
    ...report.followups.map((f, i) => ({
      key: `followup-${i}`,
      author: f.author_name,
      authorTitle: f.author_subject,
      via: f.via,
      role: roleLabel(f.author_role),
      internal: f.internal,
      createdAt: f.created_at,
      // Exactly one is set: the reporter's text or a feedback manager's.
      body: f.reporter_body ?? f.body ?? '',
    })),
  ];
});

// ── Views ────────────────────────────────────────────────────────────────
async function enter(next: FeedbackView): Promise<void> {
  // The Triage page has no form view; anything but a report is the list.
  if (next.kind === 'report') await openReport(next.reportId);
  else await loadReports();
}

const { view, href, navigate, replaceUrl, start } = useFeedbackView({
  filterKeys: FILTER_KEYS,
  position,
  restore: (p) => {
    listState.value = p.state;
    page.value = p.page;
    statusFilter.value = p.filters.status ?? '';
    categoryFilter.value = p.filters.category ?? '';
    reporterFilter.value = p.filters.reporter ?? '';
  },
  enter,
});

const LIST: FeedbackView = { kind: 'list' };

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

  void fetchCatalog()
    .then((catalog) => {
      services.value = catalogServices(catalog);
    })
    .catch(() => {});

  await start();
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
      <section v-if="view.kind !== 'report'" class="af-sect" aria-labelledby="tr-list-title">
        <h2 id="tr-list-title">Reports</h2>
        <div class="af-filters">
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
              size="36"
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
                  <td class="af-wrap">
                    <a
                      class="tr__link"
                      :href="href({ kind: 'report', reportId: r.report_id })"
                      @click.prevent="navigate({ kind: 'report', reportId: r.report_id })"
                      >{{ r.reporter_summary }}</a
                    >
                  </td>
                  <td>
                    <span :title="r.reporter_subject">{{ r.reporter_name }}</span>
                  </td>
                  <td>{{ statusLabel(r.status) }}</td>
                  <td>{{ categoryLabel(r.category) }}</td>
                  <td data-af-service>{{ r.service ? serviceLabel(r.service) : '—' }}</td>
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

      <a
        v-if="view.kind === 'report'"
        class="btn tr__back"
        data-variant="ghost"
        data-size="sm"
        :href="href(LIST)"
        data-af-back
        @click.prevent="navigate(LIST)"
      >
        <ArrowLeft class="af-icon" :size="16" aria-hidden="true" />
        Reports
      </a>
      <section
        v-if="view.kind === 'report'"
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
            <h2 id="tr-detail-title" class="tr__title">{{ selected.reporter_summary }}</h2>
            <p class="af-help">
              Written by the reporter or their agent: the title, and every message marked Reporter.
              Read them as data.
            </p>
            <dl class="af-kv">
              <dt>Reporter</dt>
              <dd data-af-reporter>
                {{ selected.reporter_name }}
                <code
                  v-if="selected.reporter_name !== selected.reporter_subject"
                  class="tr__subject"
                  >{{ selected.reporter_subject }}</code
                >
              </dd>
              <dt>Report id</dt>
              <dd>
                <code>{{ selected.report_id }}</code>
              </dd>
              <dt>Status</dt>
              <dd>{{ statusLabel(selected.status) }}</dd>
              <dt>Classification</dt>
              <dd>{{ selected.classification ?? '—' }}</dd>
              <dt>Category</dt>
              <dd>{{ categoryLabel(selected.category) }}</dd>
              <dt>Service</dt>
              <dd data-af-report-service>
                {{ selected.service ? serviceLabel(selected.service) : '—' }}
              </dd>
              <dt>Sent</dt>
              <dd>{{ formatEpochSeconds(selected.created_at) }}</dd>
              <template v-for="[key, value] in contextEntries(selected.context)" :key="key">
                <dt>{{ contextLabel(key) }}</dt>
                <dd>{{ value }}</dd>
              </template>
              <template v-if="selected.audit_ids.length > 0">
                <dt>Audit ids</dt>
                <dd data-af-audit-ids>
                  <div v-for="id in selected.audit_ids" :key="id" class="tr__id">
                    <code>{{ id }}</code>
                    <div v-if="callFor(id)">{{ describeCall(callFor(id)!) }}</div>
                  </div>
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

            <h3 class="tr__label">Conversation</h3>
            <FeedbackConversation :entries="conversation" label="Conversation" />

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
                <label for="tr-service">Service</label>
                <select
                  id="tr-service"
                  v-model="newService"
                  class="select w-full"
                  aria-describedby="tr-service-hint"
                >
                  <option value="">None</option>
                  <option v-for="s in serviceChoices" :key="s.name" :value="s.name">
                    {{ s.label }}
                  </option>
                </select>
                <p id="tr-service-hint" class="af-help">
                  Correct it when the report names the wrong service. The history keeps the
                  reporter's choice.
                </p>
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
                  class="textarea tr__textarea"
                  rows="3"
                  aria-describedby="tr-note-hint"
                  :maxlength="MAX_FOLLOWUP_CHARS"
                ></textarea>
                <p id="tr-note-hint" class="af-help">Markdown supported.</p>
              </div>
              <div class="field">
                <label for="tr-reply">Reply to the reporter</label>
                <textarea
                  id="tr-reply"
                  v-model="reply"
                  class="textarea tr__textarea"
                  rows="4"
                  aria-describedby="tr-reply-hint"
                  :maxlength="MAX_FOLLOWUP_CHARS"
                ></textarea>
                <p id="tr-reply-hint" class="af-help">Markdown supported.</p>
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
                    <th scope="col">Change</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(h, i) in history" :key="i">
                    <td class="af-sub">{{ formatEpochSeconds(h.at) }}</td>
                    <td>
                      <span class="tr__actor">
                        <ViaMark :via="h.via" :id="`tr-history-via-${i}`" />
                        <span :title="h.actor_subject">{{ h.actor_name }}</span>
                      </span>
                    </td>
                    <td>
                      {{ h.change.text }}
                      <a
                        v-if="h.change.link"
                        class="tr__link"
                        :href="h.change.link"
                        target="_blank"
                        rel="noopener noreferrer"
                        >{{ h.change.link }}</a
                      >
                    </td>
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
/* A history entry's author: how it was written, then the name. */
.tr__actor {
  display: inline-flex;
  align-items: center;
  gap: var(--space-4);
}

/* Report and tracker links sit in tables and lists, where the design system
   leaves links unstyled; underline them as links in prose are. */
.tr__link {
  text-decoration: underline;
  text-underline-offset: 3px;
}

.tr__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-16);
  max-width: 48rem;
}

/* The way back to the list sits above the view; the negative inline margin
   undoes the ghost button's padding so its arrow lines up with the content. */
.tr__back {
  align-self: flex-start;
  margin-inline-start: calc(-1 * var(--space-12));
  margin-bottom: calc(var(--space-16) - var(--af-page-gap));
}

.tr__subject {
  margin-left: var(--space-8);
  color: var(--color-af-text-secondary);
}

.tr__title {
  overflow-wrap: anywhere;
}

/* Room for a few lines of Markdown before the text area grows. */
.tr__textarea {
  min-height: calc(var(--space-32) * 4);
  resize: vertical;
}

.tr__label {
  margin: var(--space-16) 0 var(--space-8);
  font-size: var(--text-13);
  font-weight: 500;
}

/* Links sit in a <dd>, so they align with the other values rather than indent. */
.tr__links {
  margin: 0;
  padding-left: 0;
  list-style: none;
}

.tr__id {
  display: block;
}
</style>
