<script setup lang="ts">
/**
 * ViaMark.vue — a small icon left of a name on the feedback pages saying how
 * the entry was written (issue #638): a robot for `agent` (through MCP), a
 * person for `human` (in the portal). Nothing for an entry stored before the
 * broker recorded it.
 *
 * The icon is decoration; the tooltip's always-present screen-reader text
 * ("agent" or "human") states it, so it is read once, before the name.
 */
import { Bot, User } from '@lucide/vue';
import type { Via } from '../../lib/api';
import PopoverTooltip from '../PopoverTooltip.vue';

defineProps<{
  via: Via | null | undefined;
  /** Id of the tooltip's screen-reader text; unique on the page. */
  id: string;
}>();
</script>

<template>
  <PopoverTooltip v-if="via" :tooltip-id="id" side="top">
    <span class="via-mark" :data-af-via="via">
      <Bot v-if="via === 'agent'" class="via-mark__icon" aria-hidden="true" />
      <User v-else class="via-mark__icon" aria-hidden="true" />
    </span>
    <template #tooltip>{{ via }}</template>
  </PopoverTooltip>
</template>

<style scoped>
.via-mark {
  display: inline-flex;
  align-items: center;
  color: var(--color-af-text-secondary);
}

/* The size of the name beside it, not the fixed af-icon size. */
.via-mark__icon {
  width: 1em;
  height: 1em;
  flex: none;
}
</style>
