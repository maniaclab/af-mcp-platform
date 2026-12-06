<script setup lang="ts">
/**
 * FeedbackPage.vue — /feedback/: report a problem with the platform, and
 * follow one's own reports (issue #587).
 *
 * The page shows one view at a time, as an issue tracker does
 * (useFeedbackView.ts):
 *   - the list of the caller's reports, with a "New report" button, and
 *     above it the drafts agents saved for the caller (GET
 *     /v1/feedback/drafts), shown only when there are any;
 *   - `?new=1`: the form, alone;
 *   - `?draft=<id>`: the form, prefilled from a report an agent saved because
 *     its client could not ask the user to confirm (af_report_feedback's
 *     review_url; GET /v1/feedback/drafts/<id>). Sending it passes the draft
 *     id, so the report records the agent's client and a second send returns
 *     the first report. Discard deletes the draft unsent, after its own
 *     confirmation, and returns to the list;
 *   - `?report=<id>`: one report, alone: its details and the conversation,
 *     with a follow-up form (a notification's or a reply's link).
 *
 * The list opens on the active reports, page 1, and keeps its state and page
 * in the query string beside those parameters, so going back to the list
 * returns to the same place. Back and Forward move between the views.
 *
 * Nothing is sent without the confirmation dialog, which shows everything the
 * report stores. The page shows itself only when /config.json turns the inbox
 * on and the caller holds report_feedback; the broker enforces both anyway.
 * Report text is rendered as sanitized Markdown (FeedbackConversation.vue).
 */
import { ArrowLeft } from '@lucide/vue';
import { computed, onMounted, ref } from 'vue';
import {
  addFeedbackFollowup,
  discardFeedbackDraft,
  fetchCatalog,
  fetchFeedbackDraft,
  fetchFeedbackReport,
  fetchPermissions,
  listFeedback,
  listFeedbackDrafts,
  submitFeedback,
} from '../lib/api';
import type {
  FeedbackDraft,
  FeedbackDraftSummary,
  FeedbackReport,
  FeedbackSummary,
} from '../lib/api';
import { describeApiError } from '../lib/apiError';
import { isFeedbackEnabled } from '../lib/auth';
import {
  CATEGORY_OPTIONS,
  MAX_DETAILS_CHARS,
  MAX_FOLLOWUP_CHARS,
  MAX_SUMMARY_CHARS,
  categoryLabel,
  feedbackAccess,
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
  return listLoad.run(async () => {
    const result = await listFeedback(pageParams(position()));
    reports.value = result.reports;
    counts.value = {
      active_count: result.active_count,
      finished_count: result.finished_count,
    };
  }, 'Failed to load your reports.');
}

// ── The caller's drafts ──────────────────────────────────────────────────
// Shown above the reports only when there are any, so a user who never had
// an agent save a draft sees no empty section.
const drafts = ref<FeedbackDraftSummary[]>([]);
const draftsError = ref<string | null>(null);
// Set by a discard; the list says so until the user opens another view.
const discarded = ref(false);

async function loadDrafts(): Promise<void> {
  draftsError.value = null;
  try {
    drafts.value = await listFeedbackDrafts();
  } catch (err) {
    drafts.value = [];
    draftsError.value = describe(err, 'Could not load your drafts.');
  }
}

function changeState(state: string): void {
  listState.value = state as ListState;
  page.value = 1;
  replaceUrl();
  void loadReports();
}

function changePage(next: number): void {
  page.value = next;
  replaceUrl();
  void loadReports();
}

// ── The form ─────────────────────────────────────────────────────────────
const category = ref<string>(CATEGORY_OPTIONS[0].value);
const service = ref<string>('');
const summary = ref('');
const details = ref('');
const auditIdsText = ref('');
const services = ref<ServiceOption[]>([]);

const draft = ref<FeedbackDraft | null>(null);
const draftError = ref<string | null>(null);

const confirmOpen = ref(false);
const discardOpen = ref(false);
const discard = useAsyncAction((err) => describe(err, 'Could not discard the draft. Try again.'));
// The report just sent from the form; its view says so.
const sentReportId = ref<string | null>(null);
const send = useAsyncAction((err) => describe(err, 'Could not send the report. Try again.'));

const auditIds = computed(() =>
  auditIdsText.value
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean),
);

// A draft may name a service the catalog did not list (the catalog failed
// to load); keep it selectable rather than silently dropping it.
const serviceOptions = computed(() => selectableServices(services.value, service.value));

function serviceLabel(name: string | null): string {
  return labelService(services.value, name);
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

/** Prefills the form from *draftId* once; reopening the same draft keeps what the user changed. */
async function loadDraft(draftId: string): Promise<void> {
  if (draft.value?.draft_id === draftId) return;
  draftError.value = null;
  try {
    draft.value = await fetchFeedbackDraft(draftId);
    fillFromDraft(draft.value);
  } catch (err) {
    draft.value = null;
    draftError.value = describe(err, 'Could not load the draft.');
  }
}

function askToConfirm(): void {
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
  const reportId = (report as FeedbackReport).report_id;
  sentReportId.value = reportId;
  clearForm();
  // Replace, not push: Back from the sent report must not reopen the form
  // (or a draft that no longer exists).
  await navigate({ kind: 'report', reportId }, 'replace');
}

function askToDiscard(): void {
  discard.error.value = null;
  discardOpen.value = true;
}

async function handleDiscard(): Promise<void> {
  const current = draft.value;
  if (!current) return;
  const ok = await discard.run(() => discardFeedbackDraft(current.draft_id));
  discardOpen.value = false;
  if (!ok) return;
  clearForm();
  // Replace, not push: Back from the list must not reopen a draft that no
  // longer exists.
  await navigate(LIST, 'replace');
  discarded.value = true;
}

// ── One report ───────────────────────────────────────────────────────────
const selected = ref<FeedbackReport | null>(null);
const detailState = useLoadState();
const followup = ref('');
const addFollowup = useAsyncAction((err) => describe(err, 'Could not add the follow-up.'));

async function openReport(reportId: string): Promise<void> {
  if (selected.value?.report_id !== reportId) selected.value = null;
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

/** The report's details first, as the conversation's opening message, then every follow-up. */
const conversation = computed<ConversationEntry[]>(() => {
  const report = selected.value;
  if (!report) return [];
  return [
    {
      key: 'report',
      author: 'You',
      via: report.via,
      createdAt: report.created_at,
      body: report.details,
    },
    ...report.followups.map((f, i) => ({
      key: `followup-${i}`,
      author: authorLabel(f.author_role),
      via: f.via,
      createdAt: f.created_at,
      body: f.body,
    })),
  ];
});

// ── Views ────────────────────────────────────────────────────────────────
async function enter(next: FeedbackView): Promise<void> {
  discarded.value = false;
  if (next.kind === 'list') await Promise.all([loadReports(), loadDrafts()]);
  else if (next.kind === 'report') await openReport(next.reportId);
  else if (next.draftId) await loadDraft(next.draftId);
  else draftError.value = null;
}

const { view, href, navigate, replaceUrl, start } = useFeedbackView({
  filterKeys: [],
  position,
  restore: (p) => {
    listState.value = p.state;
    page.value = p.page;
  },
  enter,
});

const NEW_REPORT: FeedbackView = { kind: 'new', draftId: null };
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
  if (!feedbackAccess(enabled, permissions?.grants ?? []).report) {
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
      <!-- ── The list ─────────────────────────────────────────────────── -->
      <template v-if="view.kind === 'list'">
        <div v-if="discarded" class="alert af-note ok" role="status" data-af-discarded>
          <span class="af-mark ok" aria-hidden="true"></span>
          <span>Draft discarded. Nothing was sent.</span>
        </div>
        <div v-if="draftsError" class="alert af-note bad" role="alert">
          <span class="af-mark bad" aria-hidden="true"></span>
          <span>{{ draftsError }}</span>
        </div>
        <section v-if="drafts.length > 0" class="af-sect" aria-labelledby="fb-drafts-title">
          <h2 id="fb-drafts-title" class="fb__heading">Drafts to review</h2>
          <p class="af-help">
            Reports your agent prepared for you. Nothing has been sent; open one to review and send
            it, or to discard it.
          </p>
          <div class="table-container af-box" data-af-draft-list>
            <table class="table">
              <thead>
                <tr>
                  <th scope="col">Summary</th>
                  <th scope="col">Category</th>
                  <th scope="col">Expires</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="d in drafts" :key="d.draft_id">
                  <td class="af-wrap">
                    <a
                      class="fb__link"
                      :href="href({ kind: 'new', draftId: d.draft_id })"
                      @click.prevent="navigate({ kind: 'new', draftId: d.draft_id })"
                      >{{ d.summary }}</a
                    >
                  </td>
                  <td>{{ categoryLabel(d.category) }}</td>
                  <td class="af-sub" data-af-draft-expires>
                    {{ formatEpochSeconds(d.expires_at) }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
        <section class="af-sect" aria-labelledby="fb-mine-title">
          <div class="fb__head">
            <h2 id="fb-mine-title">My reports</h2>
            <a
              class="btn"
              :href="href(NEW_REPORT)"
              data-af-new-report
              @click.prevent="navigate(NEW_REPORT)"
              >New report</a
            >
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
            error-title="Could not load your reports"
            :session-expired="listLoad.sessionExpired.value"
            :access-denied="listLoad.accessDenied.value"
            :empty="reports.length === 0"
          >
            <template #empty>
              <p v-if="listState === 'all'">
                You have not sent any reports. Use New report when a tool or service misbehaves.
              </p>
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
                    <td class="af-wrap">
                      <a
                        class="fb__link"
                        :href="href({ kind: 'report', reportId: r.report_id })"
                        @click.prevent="navigate({ kind: 'report', reportId: r.report_id })"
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
      </template>

      <!-- ── The form ─────────────────────────────────────────────────── -->
      <template v-else-if="view.kind === 'new'">
        <a
          class="btn fb__back"
          data-variant="ghost"
          data-size="sm"
          :href="href(LIST)"
          data-af-back
          @click.prevent="navigate(LIST)"
        >
          <ArrowLeft class="af-icon" :size="16" aria-hidden="true" />
          My reports
        </a>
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
              {{ draft.client_name || 'Your agent' }} prepared this report for you. Review it,
              change anything that is wrong, and send it. Nothing has been sent yet.
            </span>
          </div>
          <div v-if="draftError" class="alert af-note bad" role="alert">
            <span class="af-mark bad" aria-hidden="true"></span>
            <span>{{ draftError }}</span>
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
                rows="8"
                required
                aria-describedby="fb-details-hint"
                :maxlength="MAX_DETAILS_CHARS"
                placeholder="What you called, what you expected, what happened, and what you already tried. No secrets, tokens or personal data."
              ></textarea>
              <p id="fb-details-hint" class="af-help">Markdown supported.</p>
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
            <div v-if="discard.error.value" class="alert af-note bad" role="alert">
              <span class="af-mark bad" aria-hidden="true"></span>
              <span>{{ discard.error.value }}</span>
            </div>
            <div class="fb__actions">
              <button type="submit" class="btn" :disabled="send.busy.value">Review and send</button>
              <button
                v-if="draft"
                type="button"
                class="btn af-danger"
                data-variant="outline"
                data-af-discard-draft
                :disabled="discard.busy.value"
                @click="askToDiscard"
              >
                Discard
              </button>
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

        <ConfirmDialog
          v-model:open="discardOpen"
          title="Discard this draft?"
          confirm-label="Discard draft"
          busy-label="Discarding…"
          danger
          :busy="discard.busy.value"
          data-af-discard-dialog
          @confirm="handleDiscard"
        >
          <p>“{{ draft?.summary }}” is deleted without being sent. This cannot be undone.</p>
        </ConfirmDialog>
      </template>

      <!-- ── One report ───────────────────────────────────────────────── -->
      <template v-else>
        <a
          class="btn fb__back"
          data-variant="ghost"
          data-size="sm"
          :href="href(LIST)"
          data-af-back
          @click.prevent="navigate(LIST)"
        >
          <ArrowLeft class="af-icon" :size="16" aria-hidden="true" />
          My reports
        </a>
        <section class="af-sect" aria-labelledby="fb-detail-title" data-af-feedback-detail>
          <AsyncState
            inline
            :loading="detailState.loading.value"
            :error="detailState.error.value"
            error-title="Could not load the report"
            :session-expired="detailState.sessionExpired.value"
            :access-denied="detailState.accessDenied.value"
          >
            <template v-if="selected">
              <div
                v-if="selected.report_id === sentReportId"
                class="alert af-note ok"
                role="status"
              >
                <span class="af-mark ok" aria-hidden="true"></span>
                <span>Sent. The feedback managers will review it.</span>
              </div>
              <h2 id="fb-detail-title" class="fb__title">{{ selected.summary }}</h2>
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
                        <a
                          class="fb__link"
                          :href="link"
                          target="_blank"
                          rel="noopener noreferrer"
                          >{{ link }}</a
                        >
                      </li>
                    </ul>
                  </dd>
                </template>
              </dl>

              <h3 class="fb__label">Conversation</h3>
              <FeedbackConversation :entries="conversation" label="Conversation" />

              <form
                class="fb__form fb__reply"
                data-af-followup-form
                @submit.prevent="handleFollowup"
              >
                <div class="field">
                  <label for="fb-followup">Add a follow-up</label>
                  <textarea
                    id="fb-followup"
                    v-model="followup"
                    class="textarea fb__textarea"
                    rows="4"
                    required
                    aria-describedby="fb-followup-hint"
                    :maxlength="MAX_FOLLOWUP_CHARS"
                  ></textarea>
                  <p id="fb-followup-hint" class="af-help">Markdown supported.</p>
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

/* A section title with the view's one primary action at its end. */
.fb__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-12);
}

.fb__head h2,
.fb__heading {
  font: 600 var(--text-16) / 1.4 var(--font-sans);
}

/* Send first, Discard beside it. */
.fb__actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-8);
}

/* The way back to the list sits above the view; the negative inline margin
   undoes the ghost button's padding so its arrow lines up with the content. */
.fb__back {
  align-self: flex-start;
  margin-inline-start: calc(-1 * var(--space-12));
  margin-bottom: calc(var(--space-16) - var(--af-page-gap));
}

.fb__title {
  overflow-wrap: anywhere;
}

.fb__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-16);
  max-width: 48rem;
}

/* Room for a few lines of Markdown before the text area grows. */
.fb__textarea {
  min-height: calc(var(--space-32) * 4);
  resize: vertical;
}

/* The follow-up form closes the conversation, set apart from its last message. */
.fb__reply {
  margin-top: var(--space-16);
}

/* The confirmation shows the details as typed, line breaks kept. */
.fb__text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.fb__label {
  margin: var(--space-16) 0 var(--space-8);
  font-size: var(--text-13);
  font-weight: 500;
}

/* Links sit in a <dd>, so they align with the other values rather than indent. */
.fb__links {
  margin: 0;
  padding-left: 0;
  list-style: none;
}
</style>
