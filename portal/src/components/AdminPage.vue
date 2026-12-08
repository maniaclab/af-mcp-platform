<script setup lang="ts">
/**
 * AdminPage.vue -- body of the /admin page, reachable only once GET
 * /v1/permissions lists a platform permission (gated client-side
 * in Base.astro's nav script -- this is a static build with no per-request
 * server auth state).
 *
 * A column of independent admin panels (usage across users, user tokens,
 * maintenance mode, annotation mismatches, tool mapping drift, credmon sync), each its
 * own component with its own fetch so one failing endpoint leaves the others
 * usable. Each panel shows only to a caller holding the permission its
 * endpoints need (the broker checks again on every request); the usage panel
 * needs two, since it searches users and then reads the chosen user's usage.
 * The page itself only owns the banner, which needs the lint
 * counts the mismatch and drift panels report.
 */
import { computed, onMounted, ref } from 'vue';
import { fetchPermissions } from '../lib/api';
import {
  PLATFORM_CREDMON_WRITE,
  PLATFORM_DIAGNOSTICS_READ,
  PLATFORM_MAINTENANCE_WRITE,
  PLATFORM_TOKENS_REVOKE,
  PLATFORM_USAGE_READ,
  PLATFORM_USERS_READ,
  hasPermission,
} from '../lib/adminAccess';
import type { PermissionGrant } from '../lib/api';
import AdminCredmonSection from './AdminCredmonSection.vue';
import AdminDriftSection from './AdminDriftSection.vue';
import AdminMaintenanceSection from './AdminMaintenanceSection.vue';
import AdminMismatchesSection from './AdminMismatchesSection.vue';
import AdminUsageSection from './AdminUsageSection.vue';
import AdminUserTokensSection from './AdminUserTokensSection.vue';

// Nothing renders until the grants arrive, and a failed request leaves the page
// empty: the safe side, as in the nav reveal.
const grants = ref<PermissionGrant[]>([]);
onMounted(async () => {
  try {
    grants.value = (await fetchPermissions()).grants;
  } catch {
    grants.value = [];
  }
});
const canSearchUsers = computed(() => hasPermission(grants.value, PLATFORM_USERS_READ));
const canReadUsage = computed(
  () => canSearchUsers.value && hasPermission(grants.value, PLATFORM_USAGE_READ),
);
const canRevokeTokens = computed(() => hasPermission(grants.value, PLATFORM_TOKENS_REVOKE));
const canSyncCredmon = computed(() => hasPermission(grants.value, PLATFORM_CREDMON_WRITE));
const canToggleMaintenance = computed(() =>
  hasPermission(grants.value, PLATFORM_MAINTENANCE_WRITE),
);
const canReadDiagnostics = computed(() => hasPermission(grants.value, PLATFORM_DIAGNOSTICS_READ));

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

// ── Page banner: the single most urgent message ─────────────────────────
// Problem beats warning; maintenance mode is reported by the shell's bar and
// in its own section below.
const mismatchCount = ref(0);
const driftCount = ref(0);
const conflictCount = ref(0);
const issueCount = computed(() => mismatchCount.value + driftCount.value + conflictCount.value);

const driftBannerText = computed(() => {
  const parts: string[] = [];
  if (mismatchCount.value > 0) {
    parts.push(plural(mismatchCount.value, 'annotation mismatch', 'annotation mismatches'));
  }
  if (driftCount.value > 0) {
    parts.push(`${plural(driftCount.value, 'service', 'services')} with tool mapping drift`);
  }
  if (conflictCount.value > 0) {
    parts.push(
      `${plural(conflictCount.value, 'resource or prompt', 'resources or prompts')} served by more than one service`,
    );
  }
  return `${parts.join(' and ')}. Enforcement is unchanged; review them below.`;
});
</script>

<template>
  <div class="af-page af-wide compact ap">
    <!-- Page banner: the single most urgent message. -->
    <div v-if="issueCount > 0" class="alert af-banner warn" role="alert" data-af-admin-banner>
      <span class="af-mark warn" aria-hidden="true"></span>
      <div>
        <b
          >{{
            plural(issueCount, 'tool configuration issue', 'tool configuration issues')
          }}
          found</b
        >
        {{ driftBannerText }}
      </div>
      <a
        class="btn"
        data-variant="outline"
        data-size="sm"
        :href="mismatchCount > 0 ? '#ap-mismatches' : '#ap-drift'"
        >Review issues</a
      >
    </div>

    <AdminUsageSection v-if="canReadUsage" />
    <AdminUserTokensSection v-if="canSearchUsers" :can-revoke="canRevokeTokens" />
    <AdminMaintenanceSection v-if="canToggleMaintenance" />
    <AdminMismatchesSection v-if="canReadDiagnostics" @count="mismatchCount = $event" />
    <AdminDriftSection
      v-if="canReadDiagnostics"
      @count="driftCount = $event"
      @conflicts="conflictCount = $event"
    />
    <AdminCredmonSection v-if="canReadDiagnostics" :can-sync="canSyncCredmon" />
  </div>
</template>
