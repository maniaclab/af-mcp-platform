<script setup lang="ts">
/**
 * AuthorizePage.vue — the consent screen an MCP client's OAuth login lands
 * on (/authorize/?ticket=…). The broker's GET /v1/oauth/authorize checks the
 * client and sends the user here with an encrypted, single-use ticket; this
 * page shows who is asking and for what, and posts the user's decision to
 * POST /v1/oauth/consent. The broker answers with the client's redirect URL
 * (a code, or access_denied), already checked against the client's
 * registered redirect URIs, and the page navigates there.
 *
 * The user is bound to the request only by the portal session's JWT on that
 * POST, never by the ticket. Base.astro signs the user in first when there
 * is no session and returns here with the same query, and shows the
 * no-access screen to a user who is not a platform member.
 *
 * The token the app receives is named and annotated here: the name starts as
 * the broker's default (GET /v1/oauth/consent's `default_token_name`), so the
 * page repeats no naming rule, and an empty name or note keeps the broker's
 * defaults. A name already in use comes back as the broker's 409 detail.
 *
 * Nothing on this page submits by itself: the form has no submit button, so
 * pressing Enter in a field does nothing, and only a click on Approve or
 * Deny sends a decision.
 */
import { computed, onMounted, ref } from 'vue';
import { APIError, fetchOAuthConsent, submitOAuthConsent } from '../lib/api';
import type { OAuthConsentDecision, OAuthConsentRequest } from '../lib/api';
import { apiErrorDetail, describeApiError } from '../lib/apiError';
import { expiryChoices, initialExpiry, initialSelection, leaveForClient } from '../lib/consent';
import { formatIsoDateTime } from '../lib/relativeTime';
import { NOTE_MAX_LENGTH } from '../lib/tokenDisplay';
import { useAsyncAction } from '../lib/useAsyncAction';
import { useLoadState } from '../lib/useLoadState';
import AsyncState from './ui/AsyncState.vue';
import Disclosure from './ui/Disclosure.vue';
import PermissionPicker from './PermissionPicker.vue';

const ticket = ref<string | null>(null);
const request = ref<OAuthConsentRequest | null>(null);
const selected = ref<Set<string>>(new Set());
const expiryDays = ref(0);
const tokenName = ref('');
const tokenNote = ref('');

// A request the page cannot show: no ticket in the URL, or one the broker
// refuses (expired, already used, or a client no longer allowed).
const refusal = ref<{ title: string; detail: string } | null>(null);

const { loading, error, sessionExpired, accessDenied, run } = useLoadState();

onMounted(() => {
  // Read here, not at setup(): Astro renders this component on the server
  // too, where there is no window.
  ticket.value = new URLSearchParams(window.location.search).get('ticket');
  if (!ticket.value) {
    loading.value = false;
    refusal.value = {
      title: 'No request to show',
      detail:
        'This page opens when an app asks to connect to your account. Start again from your app.',
    };
    return;
  }
  return run(async () => {
    try {
      const loaded = await fetchOAuthConsent(ticket.value!);
      selected.value = initialSelection(loaded);
      expiryDays.value = initialExpiry(loaded);
      tokenName.value = loaded.default_token_name ?? '';
      request.value = loaded;
    } catch (err) {
      if (err instanceof APIError && err.status === 400) {
        refusal.value = {
          title: 'This request expired; start again from your app.',
          detail: apiErrorDetail(err) ?? '',
        };
        return;
      }
      throw err;
    }
  }, 'Could not load the request.');
});

const heading = computed(() =>
  request.value?.client_name
    ? `Authorize ${request.value.client_name}`
    : 'Authorize an unnamed app',
);

// The broker decides both facts; the page only reports them.
const redirectIsUnexpected = computed(
  () =>
    request.value !== null &&
    !request.value.redirect_is_loopback &&
    !request.value.redirect_host_matches_client,
);

const expiryOptions = computed(() =>
  request.value
    ? expiryChoices(
        request.value.default_expires_in_days,
        request.value.max_expires_in_days,
        expiryDays.value,
      )
    : [],
);

function expiryLabel(days: number): string {
  const length = days === 1 ? '1 day' : `${days} days`;
  return days === request.value?.default_expires_in_days ? `${length} (default)` : length;
}

// ── Decision ─────────────────────────────────────────────────────────────
// `leaving` stays true once the broker has answered, so the buttons stay
// disabled while the browser loads the app's page.
const leaving = ref(false);
const {
  busy: sending,
  error: sendError,
  run: runSend,
} = useAsyncAction((err) =>
  describeApiError(err, {
    sessionExpired: 'Your session has expired. Reload this page and decide again.',
    fallback: 'Could not send your decision. Try again.',
  }),
);

async function decide(decision: 'approve' | 'deny') {
  if (!ticket.value) return;
  const name = tokenName.value.trim();
  const note = tokenNote.value.trim();
  const body: OAuthConsentDecision =
    decision === 'approve'
      ? {
          ticket: ticket.value,
          decision,
          permissions: [...selected.value],
          expires_in_days: expiryDays.value,
          ...(name ? { name } : {}),
          ...(note ? { note } : {}),
        }
      : { ticket: ticket.value, decision };
  await runSend(async () => {
    const redirectUrl = await submitOAuthConsent(body);
    leaving.value = true;
    leaveForClient(redirectUrl);
  });
}

const formDisabled = computed(() => sending.value || leaving.value);
</script>

<template>
  <div class="af-page ap">
    <AsyncState
      :loading="loading"
      :error="refusal ? refusal.detail : error"
      :error-title="refusal ? refusal.title : 'Could not load the request'"
      :session-expired="sessionExpired"
      :access-denied="accessDenied"
      loading-label="Loading the request…"
    >
      <template v-if="request">
        <div class="af-page-head">
          <div>
            <div class="ap__title">
              <h1>{{ heading }}</h1>
              <span v-if="request.client_name" class="ap__selfname">(self-declared name)</span>
            </div>
            <p>
              An app asks to use the MCP gateway as you. Check who it is and what it may do before
              you decide.
            </p>
          </div>
        </div>

        <section class="af-sect" aria-labelledby="ap-app-heading">
          <h2 id="ap-app-heading">The app</h2>
          <dl class="af-kv">
            <dt>Identity</dt>
            <dd>
              <strong class="ap__host" data-testid="client-host">{{
                request.client_id_host
              }}</strong>
              <Disclosure label="Show the full app ID">
                <code class="ap__url">{{ request.client_id }}</code>
              </Disclosure>
            </dd>
            <dt>Returns to</dt>
            <dd>After you approve, you return to {{ request.redirect_host }}.</dd>
            <dt>History</dt>
            <dd v-if="request.previous_approval">
              Previously approved on {{ formatIsoDateTime(request.previous_approval.approved_at) }}.
              The form below starts from that approval.
            </dd>
            <dd v-else>You have not authorized this app before.</dd>
          </dl>
          <div
            v-if="redirectIsUnexpected"
            class="alert af-note warn"
            role="alert"
            data-testid="redirect-warning"
          >
            <span class="af-mark warn" aria-hidden="true"></span>
            <span>
              This app sends you to {{ request.redirect_host }}, which is not the app's own host ({{
                request.client_id_host
              }}) and not this computer. Approve only if you trust {{ request.redirect_host }}.
            </span>
          </div>
        </section>

        <section class="af-sect" aria-labelledby="ap-access-heading">
          <h2 id="ap-access-heading">What the app may do</h2>
          <form class="ap__form" novalidate @submit.prevent>
            <p class="af-help">
              The app receives a token that can do only what you check here. State-changing
              permissions let it change data and submit work as you; read permissions only let it
              look.
            </p>

            <PermissionPicker
              v-model="selected"
              :grants="request.available_permissions"
              id-prefix="ac-perm"
              :disabled="formDisabled"
            />

            <div class="field ap__expiry">
              <label for="ac-expiry">Token expires after</label>
              <select
                id="ac-expiry"
                v-model.number="expiryDays"
                class="select"
                :disabled="formDisabled"
              >
                <option v-for="days in expiryOptions" :key="days" :value="days">
                  {{ expiryLabel(days) }}
                </option>
              </select>
            </div>

            <div class="field">
              <label for="ac-name">Token name</label>
              <input
                id="ac-name"
                v-model="tokenName"
                type="text"
                class="input"
                maxlength="200"
                aria-describedby="ac-name-hint"
                :disabled="formDisabled"
              />
              <p id="ac-name-hint" class="af-help">
                The Tokens page lists the token under this name, so you can tell this sign-in from
                others. Leave it empty for a generated name.
              </p>
            </div>

            <div class="field">
              <label for="ac-note">Note (optional)</label>
              <textarea
                id="ac-note"
                v-model="tokenNote"
                class="textarea ap__textarea"
                :maxlength="NOTE_MAX_LENGTH"
                rows="2"
                placeholder="e.g. the project or computer this session runs on"
                :disabled="formDisabled"
              ></textarea>
            </div>

            <div v-if="sendError" class="alert af-note bad" role="alert">
              <span class="af-mark bad" aria-hidden="true"></span>
              <span>{{ sendError }}</span>
            </div>

            <p v-if="leaving" class="af-help" role="status">
              Returning to {{ request.redirect_host }}…
            </p>

            <div class="ap__actions">
              <button
                type="button"
                class="btn"
                data-variant="outline"
                :disabled="formDisabled"
                @click="decide('deny')"
              >
                Deny
              </button>
              <button
                type="button"
                class="btn"
                :disabled="formDisabled || selected.size === 0"
                :aria-busy="sending"
                @click="decide('approve')"
              >
                Approve
              </button>
            </div>
          </form>
        </section>
      </template>
    </AsyncState>
  </div>
</template>

<style scoped>
/* The app chose its own name, so the heading says so right beside it; the
   host under "Identity" is what the user should check. */
.ap__title {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--space-4) var(--space-8);
}

.ap__selfname {
  font-size: var(--text-13);
  color: var(--color-af-text-secondary);
}

.ap__host {
  font-family: var(--font-mono);
  font-size: var(--text-16);
  overflow-wrap: anywhere;
}

.ap__url {
  font-family: var(--font-mono);
  font-size: var(--text-12);
  overflow-wrap: anywhere;
}

.ap__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-16);
}

.ap__expiry {
  max-width: 16rem;
}

.ap__textarea {
  resize: vertical;
}

.ap__actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-8);
}
</style>
