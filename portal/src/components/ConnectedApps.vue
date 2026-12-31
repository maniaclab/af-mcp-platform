<script setup lang="ts">
/**
 * ConnectedApps.vue — the Tokens page's "Connected apps" section: the MCP
 * clients the user approved on the /authorize consent screen
 * (GET /v1/oauth/authorizations). Revoke app deletes the stored approval and
 * revokes every live token the client holds (DELETE
 * /v1/oauth/authorizations/{client_id}); the next connection from that
 * client shows the consent screen as a first approval again.
 *
 * Loads its own list. Emits `revoked` after a revoke so the page can reload
 * its token list, whose rows for that client have just been revoked.
 */
import { onMounted, ref } from 'vue';
import { listClientAuthorizations, revokeClientAuthorization } from '../lib/api';
import type { ClientAuthorization } from '../lib/api';
import { describeApiError } from '../lib/apiError';
import { formatIsoDateTime } from '../lib/relativeTime';
import { permissionGrantIdentifiers, permissionGrantLabel } from '../lib/tokenDisplay';
import { useAsyncAction } from '../lib/useAsyncAction';
import { useLoadState } from '../lib/useLoadState';
import AsyncState from './ui/AsyncState.vue';
import ConfirmDialog from './ui/ConfirmDialog.vue';

const emit = defineEmits<{ revoked: [] }>();

const apps = ref<ClientAuthorization[]>([]);
const { loading, error, sessionExpired, accessDenied, run } = useLoadState();

onMounted(() =>
  run(async () => {
    apps.value = await listClientAuthorizations();
  }, 'Could not load connected apps.'),
);

function appName(row: ClientAuthorization): string {
  return row.client_name || 'Unnamed app';
}

// ── Revoke ───────────────────────────────────────────────────────────────
const confirmOpen = ref(false);
const pending = ref<ClientAuthorization | null>(null);
const {
  busy: revoking,
  error: revokeError,
  run: runRevoke,
} = useAsyncAction((err) =>
  describeApiError(err, {
    sessionExpired: 'Your session has expired. Reload the page to revoke the app.',
    fallback: 'Could not revoke the app.',
  }),
);

function openConfirm(row: ClientAuthorization) {
  pending.value = row;
  confirmOpen.value = true;
}

async function handleRevoke() {
  const row = pending.value;
  if (!row) return;
  const ok = await runRevoke(async () => {
    await revokeClientAuthorization(row.client_id);
  });
  confirmOpen.value = false;
  if (!ok) return;
  apps.value = apps.value.filter((a) => a.client_id !== row.client_id);
  emit('revoked');
}
</script>

<template>
  <section class="af-sect" aria-labelledby="ca-heading">
    <h2 id="ca-heading">Connected apps</h2>

    <div v-if="revokeError" class="alert af-note bad" role="alert">
      <span class="af-mark bad" aria-hidden="true"></span>
      <span>{{ revokeError }}</span>
    </div>

    <AsyncState
      :loading="loading"
      :error="error"
      error-title="Could not load connected apps"
      :session-expired="sessionExpired"
      :access-denied="accessDenied"
      :empty="apps.length === 0"
      loading-label="Loading connected apps…"
      inline
    >
      <template #empty>
        <header>
          <h3>No connected apps</h3>
          <p>
            An MCP client appears here after you approve it on the consent screen that opens when
            you connect it to the gateway.
          </p>
        </header>
      </template>

      <div class="table-container af-box" role="region" aria-label="Connected apps" tabindex="0">
        <table class="table" aria-label="Apps you have approved">
          <thead>
            <tr>
              <th scope="col">App</th>
              <th scope="col">Permissions</th>
              <th scope="col">Approved</th>
              <th scope="col" class="af-num">Live tokens</th>
              <th scope="col" class="af-act"><span class="sr-only">Actions</span></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in apps" :key="row.client_id">
              <td class="ca__app">
                <div>{{ appName(row) }}</div>
                <div class="af-sub ca__host" :title="row.client_id">{{ row.client_id_host }}</div>
              </td>
              <td
                data-label="Permissions"
                class="af-sub ca__perms"
                :title="permissionGrantIdentifiers(row.permissions)"
              >
                {{ permissionGrantLabel(row.permissions) }}
              </td>
              <td data-label="Approved" class="af-sub">
                {{ formatIsoDateTime(row.approved_at) }}
              </td>
              <td data-label="Live tokens" class="af-num">{{ row.live_token_count }}</td>
              <td class="af-act">
                <button
                  type="button"
                  class="btn af-danger"
                  data-variant="outline"
                  data-size="sm"
                  :aria-label="`Revoke app ${appName(row)}`"
                  :disabled="revoking && pending?.client_id === row.client_id"
                  @click="openConfirm(row)"
                >
                  Revoke app
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </AsyncState>

    <ConfirmDialog
      v-model:open="confirmOpen"
      :title="pending ? `Revoke ${appName(pending)}?` : ''"
      confirm-label="Revoke app"
      busy-label="Revoking…"
      danger
      :busy="revoking"
      @confirm="handleRevoke"
    >
      <p>
        This removes your approval of {{ pending?.client_id_host }} and revokes its
        {{ pending?.live_token_count === 1 ? 'token' : 'tokens' }}. The app stops working until you
        connect it again and approve it on the consent screen.
      </p>
    </ConfirmDialog>
  </section>
</template>

<style scoped>
.ca__app {
  max-width: 14rem;
  overflow-wrap: anywhere;
}

.ca__host {
  font-family: var(--font-mono);
  font-size: var(--text-12);
}

/* A permission list wraps between names within a width range, as the token
   list's Scope column does. */
.ca__perms {
  white-space: normal;
  min-width: 9rem;
  max-width: 16rem;
}
</style>
