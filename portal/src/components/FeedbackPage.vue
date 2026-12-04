<script setup lang="ts">
/**
 * FeedbackPage.vue — /feedback/: report a problem with the platform, and
 * follow one's own reports (issue #587).
 *
 * Three entry points share this page:
 *   - a plain visit: an empty form and the caller's reports;
 *   - `?draft=<id>`: a report an agent saved because its client could not
 *     ask the user to confirm (af_report_feedback's review_url). The form is
 *     prefilled from GET /v1/feedback/drafts/<id>; sending it passes the
 *     draft id, so the report records the agent's client and a second send
 *     returns the first report;
 *   - `?report=<id>`: one report opened, with its replies and a follow-up
 *     form (a notification's or a reply's link).
 *
 * The list opens on the active reports, page 1, and keeps its state and page
 * in the query string beside those parameters.
 *
 * Nothing is sent without the confirmation dialog, which shows everything the
 * report stores. The page shows itself only when /config.json turns the inbox
 * on and the caller holds report_feedback; the broker enforces both anyway.
 * Report text is rendered as plain text only.
 */
import { computed, onMounted, ref } from 'vue';
import {
  addFeedbackFollowup,
  fetchCatalog,
  fetchFeedbackDraft,
  fetchFeedbackReport,
  fetchPermissions,
  listFeedback,
  submitFeedback,
} from '../lib/api';
import type { FeedbackDraft, FeedbackReport, FeedbackSummary } from '../lib/api';
import { describeApiError } from '../lib/apiError';
import { isFeedbackEnabled } from '../lib/auth';
import {
  CATEGORY_OPTIONS,
  MAX_DETAILS_CHARS,
  MAX_FOLLOWUP_CHARS,
  MAX_SUMMARY_CHARS,
  categoryLabel,
  feedbackAccess,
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

function describe(err: unknown, fallback: string): string {
  return describeApiError(err, {
    sessionExpired: 'Your session has expired. Sign in again.',
    fallback,
  });
}

// ── Access ───────────────────────────────────────────────────────────────
type Gate = 'checking' | 'off' | 'denied' | 'open';
const gate = ref<Gate>('checking');

// ── The caller's reports ─────────────────────────────────────────────────
const listState = ref<ListState>('active');
const page = ref(1);
const reports = ref<FeedbackSummary[]>([]);
const counts = ref({ active_count: 0, finished_count: 0 });
const listLoad = useLoadState();

function position(): ListPosition {
  return { state: listState.value, page: page.value, filters: {} };
}

function loadReports(): Promise<void> {
  syncUrl();
  return listLoad.run(async () => {
    const result = await listFeedback(pageParams(position()));
    reports.value = result.reports;
    counts.value = {
      active_count: result.active_count,
      finished_count: result.finished_count,
    };
  }, 'Failed to load your reports.');
}

function changeState(state: string): void {
  listState.value = state as ListState;
  page.value = 1;
  void loadReports();
}

function changePage(next: number): void {
  page.value = next;
  void loadReports();
}

// ── The form ─────────────────────────────────────────────────────────────
const category = ref<string>(CATEGORY_OPTIONS[0].value);
const service = ref<string>('');
const summary = ref('');
const details = ref('');
const auditIdsText = ref('');
const services = ref<{ name: string; label: string }[]>([]);

const draft = ref<FeedbackDraft | null>(null);
const draftError = ref<string | null>(null);

const confirmOpen = ref(false);
const sent = ref<string | null>(null);
const send = useAsyncAction((err) => describe(err, 'Could not send the report. Try again.'));

const auditIds = computed(() =>
  auditIdsText.value
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean),
);

const serviceOptions = computed(() => {
  const options = [...services.value];
  // A draft may name a service the catalog did not list (the catalog failed
  // to load); keep it selectable rather than silently dropping it.
  if (service.value && !options.some((o) => o.name === service.value)) {
    options.push({ name: service.value, label: service.value });
  }
  return options;
});

function serviceLabel(name: string | null): string {
  if (!name) return 'None';
  return services.value.find((s) => s.name === name)?.label ?? name;
}

function fillFromDraft(d: FeedbackDraft): void {
  category.value = d.category;
  service.value = d.service ?? '';
  summary.value = d.summary;
  details.value = d.details;
  auditIdsText.value = d.audit_ids.join('\n');
}

function clearForm(): void {
  category.value = CATEGORY_OPTIONS[0].value;
  service.value = '';
  summary.value = '';
  details.value = '';
  auditIdsText.value = '';
  draft.value = null;
}

function askToConfirm(): void {
  sent.value = null;
  send.error.value = null;
  confirmOpen.value = true;
}

async function handleSend(): Promise<void> {
  let report: FeedbackReport | null = null;
  const ok = await send.run(async () => {
    report = await submitFeedback({
      category: category.value,
      summary: summary.value,
      details: details.value,
      service: service.value || null,
      audit_ids: auditIds.value,
      ...(draft.value ? { draft_id: draft.value.draft_id } : {}),
    });
  });
  confirmOpen.value = false;
  if (!ok || report === null) return;
  sent.value = 'Sent. The feedback managers will review it.';
  clearForm();
  await loadReports();
  await openReport((report as FeedbackReport).report_id);
}

// ── One report ───────────────────────────────────────────────────────────
const selected = ref<FeedbackReport | null>(null);
const detailState = useLoadState();
const followup = ref('');
const addFollowup = useAsyncAction((err) => describe(err, 'Could not add the follow-up.'));

// The report the URL names, kept by syncUrl() from the moment it is opened.
let openReportId: string | null = null;

/** Writes the list position, the open report and a loaded draft into the URL. */
function syncUrl(): void {
  const params = new URLSearchParams(listSearch(position(), openReportId));
  if (draft.value) params.set('draft', draft.value.draft_id);
  const query = params.toString();
  window.history.replaceState({}, '', `${window.location.pathname}${query ? `?${query}` : ''}`);
}

async function openReport(reportId: string): Promise<void> {
  openReportId = reportId;
  syncUrl();
  followup.value = '';
  addFollowup.error.value = null;
  await detailState.run(async () => {
    selected.value = await fetchFeedbackReport(reportId);
  }, 'Failed to load the report.');
}

async function handleFollowup(): Promise<void> {
  const report = selected.value;
  if (!report) return;
  const ok = await addFollowup.run(async () => {
    selected.value = await addFeedbackFollowup(report.report_id, followup.value);
  });
  if (ok) followup.value = '';
}

function authorLabel(role: string): string {
  return role === 'manager' ? 'Feedback team' : 'You';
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
  if (!feedbackAccess(enabled, permissions?.grants ?? []).report) {
    gate.value = 'denied';
    return;
  }
  gate.value = 'open';

  void fetchCatalog()
    .then((catalog) => {
      services.value = catalog.servers.map((s) => ({ name: s.name, label: s.display_name }));
    })
    .catch(() => {});

  const params = new URLSearchParams(window.location.search);
  const draftId = params.get('draft');
  const reportId = params.get('report');
  const start = readListPosition(window.location.search, []);
  listState.value = start.state;
  page.value = start.page;
  await loadReports();
  if (draftId) {
    try {
      draft.value = await fetchFeedbackDraft(draftId);
      fillFromDraft(draft.value);
    } catch (err) {
      draftError.value = describe(err, 'Could not load the draft.');
    }
  } else if (reportId) {
    await openReport(reportId);
  }
});
</script>

<template>
  <div class="af-page">
    <div v-if="gate === 'off'" class="alert af-banner warn" role="status">
      <span class="af-mark warn" aria-hidden="true"></span>
      <span>The feedback inbox is not enabled on this deployment.</span>
    </div>
    <div v-else-if="gate === 'denied'" class="alert af-banner warn" role="status">
      <span class="af-mark warn" aria-hidden="true"></span>
      <span>You do not have permission to send feedback reports.</span>
    </div>

    <template v-else-if="gate === 'open'">
      <section class="af-sect" aria-labelledby="fb-new-title">
        <h2 id="fb-new-title">Report a problem</h2>
        <p class="af-help">
          For a problem with the platform or one of its services that you could not resolve: a
          broken tool, a wrong result, a wrong schema or wrong documentation. Not for access
          requests or questions. Only you and the feedback managers can read a report.
        </p>

        <div v-if="draft" class="alert af-note" role="status" data-af-draft-banner>
          <span class="af-mark" aria-hidden="true"></span>
          <span>
            {{ draft.client_name || 'Your agent' }} prepared this report for you. Review it, change
            anything that is wrong, and send it. Nothing has been sent yet.
          </span>
        </div>
        <div v-if="draftError" class="alert af-note bad" role="alert">
          <span class="af-mark bad" aria-hidden="true"></span>
          <span>{{ draftError }}</span>
        </div>
        <div v-if="sent" class="alert af-note ok" role="status">
          <span class="af-mark ok" aria-hidden="true"></span>
          <span>{{ sent }}</span>
        </div>
        <div v-if="send.error.value" class="alert af-note bad" role="alert">
          <span class="af-mark bad" aria-hidden="true"></span>
          <span>{{ send.error.value }}</span>
        </div>

        <form class="fb__form" data-af-feedback-form @submit.prevent="askToConfirm">
          <div class="field">
            <label for="fb-category">Category</label>
            <select id="fb-category" v-model="category" class="select w-full">
              <option v-for="c in CATEGORY_OPTIONS" :key="c.value" :value="c.value">
                {{ c.label }}
              </option>
            </select>
          </div>
          <div class="field">
            <label for="fb-service">Service (optional)</label>
            <select id="fb-service" v-model="service" class="select w-full">
              <option value="">None</option>
              <option v-for="s in serviceOptions" :key="s.name" :value="s.name">
                {{ s.label }}
              </option>
            </select>
          </div>
          <div class="field">
            <label for="fb-summary">Summary</label>
            <input
              id="fb-summary"
              v-model="summary"
              type="text"
              class="input"
              required
              :maxlength="MAX_SUMMARY_CHARS"
            />
          </div>
          <div class="field">
            <label for="fb-details">Details</label>
            <textarea
              id="fb-details"
              v-model="details"
              class="textarea fb__textarea"
              rows="6"
              required
              :maxlength="MAX_DETAILS_CHARS"
              placeholder="What you called, what you expected, what happened, and what you already tried. No secrets, tokens or personal data."
            ></textarea>
          </div>
          <div class="field">
            <label for="fb-audit-ids">Audit ids (optional)</label>
            <textarea
              id="fb-audit-ids"
              v-model="auditIdsText"
              class="textarea"
              rows="2"
              placeholder="The audit_id at the end of a failed call's error, one per line."
            ></textarea>
          </div>
          <div>
            <button type="submit" class="btn" :disabled="send.busy.value">Review and send</button>
          </div>
        </form>
      </section>

      <ConfirmDialog
        v-model:open="confirmOpen"
        title="Send this feedback report?"
        confirm-label="Send report"
        busy-label="Sending…"
        :busy="send.busy.value"
        @confirm="handleSend"
      >
        <dl class="af-kv">
          <dt>Category</dt>
          <dd>{{ categoryLabel(category) }}</dd>
          <dt>Service</dt>
          <dd>{{ serviceLabel(service || null) }}</dd>
          <dt>Summary</dt>
          <dd>{{ summary }}</dd>
          <dt>Details</dt>
          <dd class="fb__text">{{ details }}</dd>
          <dt>Audit ids</dt>
          <dd>{{ auditIds.join(', ') || 'None' }}</dd>
        </dl>
        <p class="af-help">
          The report also records the platform version<template v-if="draft?.client_name">
            and that {{ draft.client_name }} prepared it</template
          >. Only you and the feedback managers can read it.
        </p>
      </ConfirmDialog>

      <section class="af-sect" aria-labelledby="fb-mine-title">
        <h2 id="fb-mine-title">My reports</h2>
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
          error-title="Could not load your reports"
          :session-expired="listLoad.sessionExpired.value"
          :access-denied="listLoad.accessDenied.value"
          :empty="reports.length === 0"
        >
          <template #empty>
            <p v-if="listState === 'all'">You have not sent any reports.</p>
            <p v-else>You have no {{ listState }} reports.</p>
          </template>
          <div class="table-container af-box" data-af-feedback-list>
            <table class="table">
              <thead>
                <tr>
                  <th scope="col">Summary</th>
                  <th scope="col">Status</th>
                  <th scope="col">Category</th>
                  <th scope="col">Updated</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in reports" :key="r.report_id">
                  <td>
                    <a
                      class="fb__link"
                      :href="`?report=${encodeURIComponent(r.report_id)}`"
                      @click.prevent="openReport(r.report_id)"
                      >{{ r.summary }}</a
                    >
                  </td>
                  <td>{{ statusLabel(r.status) }}</td>
                  <td>{{ categoryLabel(r.category) }}</td>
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
        aria-labelledby="fb-detail-title"
        data-af-feedback-detail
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
            <h2 id="fb-detail-title">{{ selected.summary }}</h2>
            <dl class="af-kv">
              <dt>Status</dt>
              <dd>{{ statusLabel(selected.status) }}</dd>
              <dt>Category</dt>
              <dd>{{ categoryLabel(selected.category) }}</dd>
              <dt>Service</dt>
              <dd>{{ serviceLabel(selected.service) }}</dd>
              <dt>Sent</dt>
              <dd>{{ formatEpochSeconds(selected.created_at) }}</dd>
              <dt>Report id</dt>
              <dd>
                <code>{{ selected.report_id }}</code>
              </dd>
              <template v-if="selected.external_links.length > 0">
                <dt>Tracked at</dt>
                <dd>
                  <ul class="fb__links">
                    <li v-for="link in selected.external_links" :key="link">
                      <a class="fb__link" :href="link" target="_blank" rel="noopener noreferrer">{{
                        link
                      }}</a>
                    </li>
                  </ul>
                </dd>
              </template>
            </dl>
            <h3 class="fb__label">Details</h3>
            <p class="fb__text">{{ selected.details }}</p>

            <h3 class="fb__label">Follow-ups</h3>
            <p v-if="selected.followups.length === 0" class="af-help">No follow-ups yet.</p>
            <ol v-else class="fb__followups">
              <li v-for="(f, i) in selected.followups" :key="i">
                <span class="af-sub">
                  {{ authorLabel(f.author_role) }} · {{ formatEpochSeconds(f.created_at) }}
                </span>
                <p class="fb__text">{{ f.body }}</p>
              </li>
            </ol>

            <form class="fb__form" data-af-followup-form @submit.prevent="handleFollowup">
              <div class="field">
                <label for="fb-followup">Add a follow-up</label>
                <textarea
                  id="fb-followup"
                  v-model="followup"
                  class="textarea"
                  rows="3"
                  required
                  :maxlength="MAX_FOLLOWUP_CHARS"
                ></textarea>
              </div>
              <div v-if="addFollowup.error.value" class="alert af-note bad" role="alert">
                <span class="af-mark bad" aria-hidden="true"></span>
                <span>{{ addFollowup.error.value }}</span>
              </div>
              <div>
                <button type="submit" class="btn" :disabled="addFollowup.busy.value">
                  Add follow-up
                </button>
              </div>
            </form>
          </template>
        </AsyncState>
      </section>
    </template>
  </div>
</template>

<style scoped>
/* Report and tracker links sit in tables and lists, where the design system
   leaves links unstyled; underline them as links in prose are. */
.fb__link {
  text-decoration: underline;
  text-underline-offset: 3px;
}

.fb__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-16);
  max-width: 48rem;
}

.fb__textarea {
  resize: vertical;
}

/* Report text keeps the reporter's line breaks; it is plain text, never HTML. */
.fb__text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.fb__label {
  margin: var(--space-16) 0 var(--space-8);
  font-size: var(--text-13);
  font-weight: 500;
}

.fb__followups {
  margin: 0;
  padding-left: var(--space-16);
}

/* Links sit in a <dd>, so they align with the other values rather than indent. */
.fb__links {
  margin: 0;
  padding-left: 0;
  list-style: none;
}

.fb__followups {
  display: flex;
  flex-direction: column;
  gap: var(--space-12);
  margin-bottom: var(--space-16);
}
</style>
