<script setup lang="ts">
/**
 * AdminDriftSection.vue -- the admin page's "Tool mapping drift" panel
 * (issue #330), which also lists the resources and prompts more than one
 * service serves (issue #600) and every tool a service's exclude_tools turns
 * off, with its reason (issue #575). Emits `count` with the number of drifting
 * services and `conflicts` with the number of those components once loaded,
 * for the page's banner.
 */
import { onMounted, ref } from 'vue';
import { fetchToolMappingDrift } from '../lib/api';
import type {
  ComponentConflict,
  LintServiceStatus,
  ToolExclusion,
  ToolMappingDrift,
} from '../lib/api';
import { useLoadState } from '../lib/useLoadState';
import AsyncState from './ui/AsyncState.vue';
import LintObservations from './ui/LintObservations.vue';
import ToolNameList from './ui/ToolNameList.vue';

const emit = defineEmits<{
  count: [n: number];
  conflicts: [n: number];
}>();

const driftState = useLoadState();

const drifts = ref<ToolMappingDrift[]>([]);
const driftServices = ref<LintServiceStatus[]>([]);
const driftRetention = ref(0);
const conflicts = ref<ComponentConflict[]>([]);
const exclusions = ref<ToolExclusion[]>([]);

onMounted(() => {
  void driftState.run(async () => {
    const report = await fetchToolMappingDrift();
    drifts.value = report.drift;
    driftServices.value = report.services;
    driftRetention.value = report.retention_seconds;
    conflicts.value = report.component_conflicts;
    exclusions.value = report.excluded_tools;
    emit('count', report.drift.length);
    emit('conflicts', report.component_conflicts.length);
  }, 'Failed to load tool mapping drift.');
});
</script>

<template>
  <section id="ap-drift" class="af-sect ap__sect" aria-labelledby="ap-drift-title">
    <h2 id="ap-drift-title">Tool mapping drift</h2>
    <p class="af-help">
      Visibility only. <strong>Unmapped</strong> tools are advertised by the backend but have no
      <code>required_permission</code> entry and no <code>__default__</code>, so they are disabled:
      add them to the service's <code>required_permission</code>. <strong>Stale</strong> entries are
      mapped keys the backend no longer advertises (usually a backend rename): rename or remove
      them. <strong>Unroutable</strong> tools are advertised without the service's
      <code>prefix</code> (an <code>apply_namespace: false</code> backend that renamed its tools),
      so no caller sees them: update the service's <code>prefix</code> and
      <code>required_permission</code> keys to the backend's names.
    </p>
    <AsyncState
      inline
      :loading="driftState.loading.value"
      :error="driftState.error.value"
      error-title="Could not load tool mapping drift"
      :session-expired="driftState.sessionExpired.value"
      :access-denied="driftState.accessDenied.value"
      loading-label="Loading tool mapping drift…"
    >
      <LintObservations
        :services="driftServices"
        :retention-seconds="driftRetention"
        :findings="drifts.length"
        all-clear="No tool mapping drift."
        noun="tool mapping drift"
      />
      <div v-if="drifts.length > 0" class="table-container af-box">
        <table class="af-compact table">
          <thead>
            <tr>
              <th scope="col">Service</th>
              <th scope="col" class="af-num">Routable / advertised</th>
              <th scope="col">Unroutable (prefix mismatch)</th>
              <th scope="col">Unmapped (advertised, disabled)</th>
              <th scope="col">Stale (mapped, not advertised)</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="d in drifts" :key="d.service">
              <td>{{ d.service }}</td>
              <td class="af-num">{{ d.routable }} / {{ d.advertised }}</td>
              <td data-af-drift-unroutable>
                <p v-if="d.unroutable.length > 0" class="ap__expected">
                  Expected <code>{{ d.prefix }}_*</code>
                </p>
                <ToolNameList :names="d.unroutable" />
              </td>
              <td data-af-drift-unmapped>
                <ToolNameList :names="d.unmapped" />
              </td>
              <td data-af-drift-stale>
                <ToolNameList :names="d.stale" />
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <template v-if="conflicts.length > 0">
        <h3 class="ap__sub">Resources and prompts served by more than one service</h3>
        <p class="af-help">
          The broker refuses to read these, because it cannot tell which service's permission
          applies. Give one of the services a different resource URI or prompt name, or remove one
          of them. A component leaves this list when no read of it has been refused for the
          retention period.
        </p>
        <div class="table-container af-box">
          <table class="af-compact table">
            <thead>
              <tr>
                <th scope="col">Resource or prompt</th>
                <th scope="col">Request</th>
                <th scope="col">Services</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="c in conflicts"
                :key="`${c.method} ${c.component}`"
                data-af-component-conflict
              >
                <td>
                  <code>{{ c.component }}</code>
                </td>
                <td>
                  <code>{{ c.method }}</code>
                </td>
                <td>
                  <ToolNameList :names="c.services" />
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
      <template v-if="exclusions.length > 0">
        <h3 class="ap__sub">Excluded tools</h3>
        <p class="af-help">
          Turned off on purpose by the service's <code>exclude_tools</code>. Callers entitled to the
          service see the reason when they list services, search tools or call one of these.
        </p>
        <div class="table-container af-box">
          <table class="af-compact table">
            <thead>
              <tr>
                <th scope="col">Service</th>
                <th scope="col">Tool</th>
                <th scope="col">Reason</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="e in exclusions" :key="`${e.service} ${e.tool}`" data-af-excluded-tool>
                <td>{{ e.service }}</td>
                <td>
                  <code>{{ e.tool }}</code>
                </td>
                <td>{{ e.reason }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </AsyncState>
  </section>
</template>

<style scoped>
.ap__sect code {
  font-family: var(--font-mono);
  font-size: var(--text-13);
}

.ap__sub {
  margin: var(--space-16) 0 var(--space-8);
  font-size: var(--text-14);
}

/* The prefix a service's unroutable tools were expected to carry. */
.ap__expected {
  margin: var(--space-8) 0 0;
  color: var(--color-af-text-secondary);
}
</style>
