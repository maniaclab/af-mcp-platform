<script lang="ts">
import type { Via } from '../lib/api';

/** One message in a report's conversation: the report itself, a follow-up, a reply or an internal note. */
export interface ConversationEntry {
  key: string;
  /** The readable name shown in bold ("You", "Feedback team", a display name). */
  author: string;
  /** Shown on hover over the name, such as the author's subject on the Triage page. */
  authorTitle?: string;
  /** How it was written: an icon left of the name; none when null or absent. */
  via?: Via | null;
  /** A neutral label beside the name, such as "Reporter". */
  role?: string;
  /** A feedback manager's internal note, never shown to the reporter. */
  internal?: boolean;
  /** Epoch seconds. */
  createdAt: number;
  /** Markdown written by the reporter, their agent or a feedback manager. */
  body: string;
}
</script>

<script setup lang="ts">
/**
 * FeedbackConversation.vue — a report's details and its follow-ups, replies
 * and internal notes, oldest first, each in its own bordered message with the
 * author in bold and the time (issue #587). Shared by FeedbackPage.vue and
 * TriagePage.vue.
 *
 * Bodies are untrusted Markdown and go through MarkdownText, whose renderer
 * escapes raw HTML, drops images and keeps only http(s) and mailto links. An
 * internal note has a filled header and says in words that the reporter does
 * not see it.
 */
import { Lock } from '@lucide/vue';
import { formatEpochSeconds, formatRelative } from '../lib/relativeTime';
import MarkdownText from './ui/MarkdownText.vue';
import ViaMark from './ui/ViaMark.vue';

defineProps<{
  entries: ConversationEntry[];
  /** The list's accessible name. */
  label: string;
}>();

function isoTime(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toISOString();
}
</script>

<template>
  <ol class="fb-thread" :aria-label="label">
    <li
      v-for="e in entries"
      :key="e.key"
      class="fb-msg"
      :class="{ 'fb-msg--internal': e.internal }"
      data-af-message
      :data-af-internal="e.internal || undefined"
    >
      <div class="fb-msg__head">
        <span class="fb-msg__author">
          <ViaMark :via="e.via" :id="`fb-via-${e.key}`" />
          <b :title="e.authorTitle">{{ e.author }}</b>
        </span>
        <span v-if="e.role" class="badge" data-variant="outline">{{ e.role }}</span>
        <span v-if="e.internal" class="badge" data-variant="outline">
          <Lock class="af-icon" :size="12" aria-hidden="true" />
          Internal note
        </span>
        <time
          class="fb-msg__time"
          :datetime="isoTime(e.createdAt)"
          :title="formatEpochSeconds(e.createdAt)"
          >{{ formatRelative(e.createdAt * 1000) }}</time
        >
        <span v-if="e.internal" class="fb-msg__time">Not shown to the reporter</span>
      </div>
      <MarkdownText class="fb-msg__body" :source="e.body" />
    </li>
  </ol>
</template>

<style scoped>
.fb-thread {
  display: flex;
  flex-direction: column;
  gap: var(--space-16);
  margin: 0;
  padding: 0;
  list-style: none;
}

/* A message is a flat, bordered container, as every page container is. */
.fb-msg {
  border: 1px solid var(--color-af-border);
  border-radius: var(--radius-10);
  overflow: hidden;
}

.fb-msg__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-8);
  padding: var(--space-8) var(--space-16);
  border-bottom: 1px solid var(--color-af-border);
  font-size: var(--text-13);
}

.fb-msg__author {
  display: inline-flex;
  align-items: center;
  gap: var(--space-4);
}

.fb-msg__head b {
  font-weight: 600;
  color: var(--color-af-text);
}

.fb-msg__time {
  color: var(--color-af-text-secondary);
}

.fb-msg__body {
  padding: var(--space-12) var(--space-16);
}

/* An internal note differs from a reply the reporter sees by a filled header
   and its words, never by colour alone. */
.fb-msg--internal .fb-msg__head {
  background: var(--color-af-bg-subtle);
}
</style>
