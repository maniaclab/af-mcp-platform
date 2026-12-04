<script setup lang="ts">
/**
 * Pager.vue — previous/next paging for a list the broker pages with
 * limit/offset. The broker reports only whether another page follows, not a
 * total, so there are no page numbers to jump to. With `hideSingle`, a list
 * that fits on its first page shows no pager at all.
 */
const props = defineProps<{
  page: number;
  hasMore: boolean;
  label: string;
  hideSingle?: boolean;
}>();

const emit = defineEmits<{ 'update:page': [page: number] }>();
</script>

<template>
  <nav
    v-if="!(props.hideSingle && props.page === 1 && !props.hasMore)"
    class="af-pager"
    :aria-label="props.label"
  >
    <button
      type="button"
      class="btn"
      data-variant="outline"
      data-size="sm"
      :disabled="props.page <= 1"
      @click="emit('update:page', props.page - 1)"
    >
      Previous
    </button>
    <span class="af-sub">Page {{ props.page }}</span>
    <button
      type="button"
      class="btn"
      data-variant="outline"
      data-size="sm"
      :disabled="!props.hasMore"
      @click="emit('update:page', props.page + 1)"
    >
      Next
    </button>
  </nav>
</template>

<style scoped>
.af-pager {
  display: flex;
  align-items: center;
  gap: var(--space-12);
  margin-top: var(--space-12);
}
</style>
