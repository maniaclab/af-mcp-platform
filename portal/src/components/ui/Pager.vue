<script setup lang="ts">
/**
 * Pager.vue — previous/next paging for a list the broker pages with
 * limit/offset, with "Page n of m" between the buttons. The caller works out
 * *pageCount* from the broker's totals. With `hideSingle`, a list that fits
 * on one page shows no pager at all.
 */
const props = defineProps<{
  page: number;
  pageCount: number;
  label: string;
  hideSingle?: boolean;
}>();

const emit = defineEmits<{ 'update:page': [page: number] }>();
</script>

<template>
  <nav
    v-if="!(props.hideSingle && props.pageCount <= 1)"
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
    <span class="af-sub">Page {{ props.page }} of {{ props.pageCount }}</span>
    <button
      type="button"
      class="btn"
      data-variant="outline"
      data-size="sm"
      :disabled="props.page >= props.pageCount"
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
