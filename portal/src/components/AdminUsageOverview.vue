<script setup lang="ts">
/**
 * AdminUsageOverview.vue -- the platform-wide counts at the top of the admin
 * page's "Usage across users" panel (GET /v1/admin/usage/summary).
 *
 * Aggregate counts only: distinct users and calls per trailing window, and per
 * service for one selected window. No user is named or listed here; the
 * per-user view stays behind the UserPicker below.
 */
import { computed, onMounted, ref } from 'vue';
import { fetchCatalog, fetchUsageSummary } from '../lib/api';
import type { UsageSummaryResponse, UsageWindowSummary } from '../lib/api';
import { useLoadState } from '../lib/useLoadState';
import { formatCount } from '../lib/usageFormat';
import AsyncState from './ui/AsyncState.vue';
import SegmentedControl from './ui/SegmentedControl.vue';

// The headline windows; the broker also reports the retention window, which
// the "All records" row already covers.
const WINDOW_DAYS = [7, 30, 90];
const ALL = 'all';

type SortKey = 'service' | 'users' | 'calls';

const summary = ref<UsageSummaryResponse | null>(null);
const { loading, error, sessionExpired, accessDenied, run } = useLoadState();

// Display names, keyed by service id. A failed fetch leaves the map empty and
// the table shows ids, since names are a convenience, not the data.
const displayNames = ref<Map<string, string>>(new Map());

onMounted(() => {
  void run(async () => {
    summary.value = await fetchUsageSummary();
  }, 'Failed to load the usage overview.');
  fetchCatalog()
    .then((catalog) => {
      displayNames.value = new Map(catalog.servers.map((s) => [s.name, s.display_name]));
    })
    .catch(() => {});
});

const headlineWindows = computed<UsageWindowSummary[]>(() =>
  (summary.value?.windows ?? []).filter((w) => WINDOW_DAYS.includes(w.days)),
);

const hasUsage = computed(() => summary.value?.all_records != null);

const windowOptions = computed(() => [
  ...headlineWindows.value.map((w) => ({ value: String(w.days), label: `${w.days} days` })),
  { value: ALL, label: 'All records' },
]);

const selected = ref<string>('30');

const selectedWindow = computed<UsageWindowSummary | null>(() => {
  if (selected.value === ALL) return summary.value?.all_records ?? null;
  return headlineWindows.value.find((w) => String(w.days) === selected.value) ?? null;
});

const sortKey = ref<SortKey>('calls');
const ascending = ref(false);

function sortBy(key: SortKey): void {
  if (sortKey.value === key) {
    ascending.value = !ascending.value;
    return;
  }
  sortKey.value = key;
  // Names read A to Z first; counts read largest first.
  ascending.value = key === 'service';
}

function ariaSort(key: SortKey): 'ascending' | 'descending' | undefined {
  if (sortKey.value !== key) return undefined;
  return ascending.value ? 'ascending' : 'descending';
}

const serviceRows = computed(() => {
  const w = selectedWindow.value;
  if (!w) return [];
  const rows = Object.entries(w.calls_by_service).map(([service, calls]) => ({
    service,
    calls,
    users: w.users_by_service[service] ?? 0,
  }));
  const direction = ascending.value ? 1 : -1;
  const key = sortKey.value;
  return rows.sort((a, b) => {
    const order = key === 'service' ? a.service.localeCompare(b.service) : a[key] - b[key];
    // Service name breaks ties, so equal counts keep a stable order.
    return direction * order || a.service.localeCompare(b.service);
  });
});

/** The catalog's name for a service, or null when it is unknown or just repeats the id. */
function displayName(id: string): string | null {
  const name = displayNames.value.get(id);
  return name && name !== id ? name : null;
}
</script>

<template>
  <div class="ao">
    <AsyncState
      :loading="loading"
      :error="error"
      error-title="Usage overview unavailable"
      :session-expired="sessionExpired"
      :access-denied="accessDenied"
      :empty="summary !== null && !hasUsage"
      loading-label="Loading usage overview…"
    >
      <template #empty>
        <header>
          <h3>No usage recorded yet</h3>
          <p>Once users call tools through this platform, the platform-wide counts show up here.</p>
        </header>
      </template>

      <template v-if="summary">
        <h3 id="ao-windows">Platform-wide activity</h3>
        <p class="af-help">
          Distinct users and tool calls across all users. Counts only: no individual is listed.
        </p>
        <div class="table-container af-box">
          <table class="table" aria-labelledby="ao-windows">
            <thead>
              <tr>
                <th scope="col">Window</th>
                <th scope="col" class="af-num">Active users</th>
                <th scope="col" class="af-num">Calls</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="w in headlineWindows" :key="w.days" data-testid="window-row">
                <td>Last {{ w.days }} days</td>
                <td class="af-num">{{ formatCount(w.active_subjects) }}</td>
                <td class="af-num">{{ formatCount(w.total_calls) }}</td>
              </tr>
              <tr v-if="summary.all_records" data-testid="window-row">
                <td>
                  All records
                  <span class="af-sub ao__since">since {{ summary.first_day }}</span>
                </td>
                <td class="af-num">{{ formatCount(summary.all_records.active_subjects) }}</td>
                <td class="af-num">{{ formatCount(summary.all_records.total_calls) }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <h3 id="ao-services">Services</h3>
        <p class="af-help">
          A user of several services counts once in each, so the users below can add up to more than
          the active users above.
        </p>
        <SegmentedControl v-model="selected" :options="windowOptions" ariaLabel="Services window" />
        <div class="table-container af-box">
          <table class="table" aria-labelledby="ao-services">
            <thead>
              <tr>
                <th scope="col" :aria-sort="ariaSort('service')">
                  <button
                    type="button"
                    class="btn"
                    data-variant="ghost"
                    data-size="sm"
                    data-sort="service"
                    @click="sortBy('service')"
                  >
                    Service
                  </button>
                </th>
                <th scope="col" class="af-num" :aria-sort="ariaSort('users')">
                  <button
                    type="button"
                    class="btn"
                    data-variant="ghost"
                    data-size="sm"
                    data-sort="users"
                    @click="sortBy('users')"
                  >
                    Users
                  </button>
                </th>
                <th scope="col" class="af-num" :aria-sort="ariaSort('calls')">
                  <button
                    type="button"
                    class="btn"
                    data-variant="ghost"
                    data-size="sm"
                    data-sort="calls"
                    @click="sortBy('calls')"
                  >
                    Calls
                  </button>
                </th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="row in serviceRows"
                :key="row.service"
                data-testid="service-row"
                :data-service="row.service"
              >
                <td v-if="displayName(row.service)">
                  <span>{{ displayName(row.service) }}</span>
                  <code class="af-sub ao__id">{{ row.service }}</code>
                </td>
                <td v-else>{{ row.service }}</td>
                <td class="af-num">{{ formatCount(row.users) }}</td>
                <td class="af-num">{{ formatCount(row.calls) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </AsyncState>
  </div>
</template>

<style scoped>
.ao__since,
.ao__id {
  margin-left: var(--space-8);
  font-size: var(--text-13);
}

.ao__id {
  font-family: var(--font-mono);
}
</style>
