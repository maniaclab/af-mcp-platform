<script setup lang="ts">
/**
 * OverviewSummary.vue — the Overview page's banner or hint slot, the connect
 * steps, status list and usage stats, in one island.
 *
 * The list has one row per area a new user needs to understand (services,
 * identities, tokens, usage): a plain-language explanation, a status word
 * with its mark, and a link to the page that manages it. The summary and usage
 * fetches are independent, so a slow or failing /v1/usage never blocks the
 * other rows. Usage numbers are ESTIMATES (tokenized tool-result text, not
 * provider-reported spend) and are labelled as such — see the broker's
 * GET /v1/usage caveats.
 */
import { ArrowRight, ChartColumn, KeyRound, Server, UserRound } from '@lucide/vue';
import type { Component } from 'vue';
import { computed, onMounted, ref } from 'vue';
import { fetchDashboardSummary, fetchUsage } from '../lib/api';
import type { DashboardSummary, UsageResponse } from '../lib/api';
import { overviewMessage } from '../lib/overviewBanner';
import { proxyExpiryState } from '../lib/x509Identity';
import { expiresIn, expiresSoon } from '../lib/tokenDisplay';
import { formatCount } from '../lib/usageFormat';
import { contentTypeRows } from '../lib/usageContent';
import TokenEstimateTip from './TokenEstimateTip.vue';
import ConnectClient from './ConnectClient.vue';
import PageMessage from './ui/PageMessage.vue';
import StatusMark from './ui/StatusMark.vue';

type Tone = InstanceType<typeof StatusMark>['$props']['tone'];

interface Row {
  key: string;
  icon: Component;
  name: string;
  description: string;
  tone: Tone;
  state: string;
  href: string;
  linkLabel: string;
}

const summary = ref<DashboardSummary | null>(null);
const usage = ref<UsageResponse | null>(null);
const summaryLoading = ref(true);
const usageLoading = ref(true);

// Each row degrades on its own to "Status unavailable": a failed fetch is not
// a critical path, and zeros would read as a real answer.
onMounted(() => {
  fetchDashboardSummary()
    .then((s) => (summary.value = s))
    .catch(() => {})
    .finally(() => (summaryLoading.value = false));
  fetchUsage()
    .then((u) => (usage.value = u))
    .catch(() => {})
    .finally(() => (usageLoading.value = false));
});

const message = computed(() => (summary.value ? overviewMessage(summary.value) : null));

function pending(loading: boolean): { tone: Tone; state: string } {
  return loading
    ? { tone: 'busy', state: 'Loading…' }
    : { tone: 'off', state: 'Status unavailable' };
}

function gridCertificate(s: DashboardSummary): 'not linked' | 'expired' | 'expiring' | 'active' {
  const { cached, remaining_seconds: remaining } = s.proxyStatus;
  if (!cached) return 'not linked';
  const state = remaining != null ? proxyExpiryState(remaining, s.proxyAutoRenews) : 'ok';
  return state === 'ok' ? 'active' : state;
}

const servicesStatus = computed(() => {
  const s = summary.value;
  if (!s) return pending(summaryLoading.value);
  if (s.serverCount === 0) return { tone: 'off', state: 'No services' } as const;
  // A misconfigured service is a problem, an unavailable one, a rejected
  // credential or an expired link a warning; a
  // service that needs a linked account (or access) is not a fault. The row
  // names only the most important fact besides the available count so it
  // stays on one line; the Services page has the full breakdown.
  const parts = [`${s.reachableCount} of ${s.serverCount} available`];
  if (s.misconfiguredCount > 0) parts.push(`${s.misconfiguredCount} misconfigured`);
  else if (s.unavailableCount > 0) parts.push(`${s.unavailableCount} unavailable`);
  else if (s.rejectedCount > 0)
    parts.push(
      `${s.rejectedCount} ${s.rejectedCount === 1 ? 'credential' : 'credentials'} rejected`,
    );
  else if (s.expiredCount > 0)
    parts.push(`${s.expiredCount} ${s.expiredCount === 1 ? 'link' : 'links'} expired`);
  else if (s.needsLinkCount > 0) parts.push(`${s.needsLinkCount} not linked`);
  const tone: Tone =
    s.misconfiguredCount > 0
      ? 'bad'
      : s.unavailableCount > 0 || s.rejectedCount > 0 || s.expiredCount > 0
        ? 'warn'
        : 'ok';
  return { tone, state: parts.join(' · ') };
});

const identitiesStatus = computed(() => {
  const s = summary.value;
  if (!s) return pending(summaryLoading.value);
  const cert = gridCertificate(s);
  // A certificate that is not linked is absent by choice, not a problem; an
  // expired one is, and one about to lapse that cannot renew is a warning.
  // A credential a backend rejected needs the user to re-link it: a warning.
  const tone: Tone =
    cert === 'expired'
      ? 'bad'
      : cert === 'expiring' || s.rejectedIdentityCount > 0
        ? 'warn'
        : s.linkedCount > 0
          ? 'ok'
          : 'off';
  const rejected = s.rejectedIdentityCount > 0 ? ` · ${s.rejectedIdentityCount} rejected` : '';
  return { tone, state: `${s.linkedCount} linked${rejected} · grid certificate ${cert}` };
});

const tokensStatus = computed(() => {
  const s = summary.value;
  if (!s) return pending(summaryLoading.value);
  const next = s.soonestExpiringToken;
  if (next && expiresSoon({ revoked_at: null, expires_at: next.expires_at })) {
    return {
      tone: 'warn',
      state: `${s.activeTokenCount} active · soonest expires ${expiresIn(next.expires_at)}`,
    } as const;
  }
  return {
    tone: s.activeTokenCount > 0 ? 'ok' : 'off',
    state: `${s.activeTokenCount} active`,
  } as const;
});

const usageStatus = computed(() => {
  const u = usage.value;
  if (!u) return pending(usageLoading.value);
  if (u.totals.calls === 0) {
    return { tone: 'off', state: `No tool calls in the last ${u.window_days} days` } as const;
  }
  return {
    tone: 'ok',
    state: `${formatCount(u.totals.calls)} calls in ${u.window_days} days`,
  } as const;
});

/** "Text 13,000 · Images 1,000" over the types that carry tokens; null when none do. */
const tokenBreakdown = computed<string | null>(() => {
  if (!usage.value) return null;
  const parts = contentTypeRows(usage.value.totals, usage.value.by_content_type)
    .filter((r) => r.tokens > 0)
    .map((r) => `${r.label} ${formatCount(r.tokens)}`);
  return parts.length > 0 ? parts.join(' · ') : null;
});

const rows = computed<Row[]>(() => [
  {
    key: 'services',
    icon: Server,
    name: 'Services',
    description: 'Backends your AI assistant can reach',
    ...servicesStatus.value,
    href: '/catalog/',
    linkLabel: 'View services',
  },
  {
    key: 'identities',
    icon: UserRound,
    name: 'Identities',
    description: 'Accounts and credentials the platform uses for you',
    ...identitiesStatus.value,
    href: '/identities/',
    linkLabel: 'Manage identities',
  },
  {
    key: 'tokens',
    icon: KeyRound,
    name: 'Tokens',
    description: "Personal access tokens for clients that can't open a browser",
    ...tokensStatus.value,
    href: '/tokens/',
    linkLabel: 'Manage tokens',
  },
  {
    key: 'usage',
    icon: ChartColumn,
    name: 'Usage',
    description: 'Estimated size of your assistant’s tool results',
    ...usageStatus.value,
    href: '/usage/',
    linkLabel: 'View usage details',
  },
]);

const showStats = computed(() => usage.value !== null && usage.value.totals.calls > 0);
</script>

<template>
  <PageMessage v-if="message" :message="message" />

  <!-- Rendered here, between the banner and the status list, so one island
       owns the page order. It does not depend on either fetch. -->
  <ConnectClient />

  <section class="af-sect" aria-labelledby="ov-access-heading">
    <h2 id="ov-access-heading">Your access</h2>
    <ul class="af-box ov__rows">
      <li v-for="row in rows" :key="row.key" class="ov__row">
        <div class="ov__area">
          <component :is="row.icon" class="af-icon" :size="16" aria-hidden="true" />
          <div>
            <h3 class="ov__name">{{ row.name }}</h3>
            <p class="ov__desc">{{ row.description }}</p>
          </div>
        </div>
        <StatusMark :tone="row.tone" :label="row.state" class="ov__state" />
        <a class="btn" data-variant="ghost" data-size="sm" :href="row.href">
          {{ row.linkLabel }}
          <ArrowRight class="af-icon" :size="16" aria-hidden="true" />
        </a>
      </li>
    </ul>
  </section>

  <section v-if="showStats && usage" class="af-sect" aria-labelledby="ov-usage-heading">
    <h2 id="ov-usage-heading">Usage in the last {{ usage.window_days }} days</h2>
    <div class="af-stats">
      <div class="af-stat">
        <span>Tool calls</span>
        <b>{{ formatCount(usage.totals.calls) }}</b>
        <small>{{ formatCount(usage.totals.errors) }} errors</small>
      </div>
      <div class="af-stat">
        <span>Tokens (estimated) <TokenEstimateTip id="ov-token-tip" /></span>
        <b>{{ formatCount(usage.totals.result_tokens_est) }}</b>
        <small>{{ tokenBreakdown ?? 'In tool results' }}</small>
      </div>
    </div>
  </section>
</template>

<style scoped>
.ov__rows {
  list-style: none;
  margin: 0;
  padding: 0;
}

.ov__row {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(0, 2fr) 12rem;
  align-items: center;
  gap: var(--space-8) var(--space-16);
  padding: var(--space-12) var(--space-16);
  border-bottom: 1px solid var(--color-af-border);
}

.ov__row:last-child {
  border-bottom: 0;
}

.ov__area {
  display: flex;
  align-items: flex-start;
  gap: var(--space-12);
}

.ov__area > .af-icon {
  margin-top: var(--space-2);
}

.ov__name {
  font: 500 var(--text-14) / 1.45 var(--font-sans);
  margin: 0;
}

.ov__desc {
  margin: 0;
  font-size: var(--text-13);
  color: var(--color-af-text-secondary);
}

/* The status word may be long ("3 linked · grid certificate active"), so it
 * wraps instead of forcing the row wider than the viewport. */
.ov__state {
  white-space: normal;
}

.ov__row > a {
  justify-self: end;
}

@media (max-width: 720px) {
  .ov__row {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
