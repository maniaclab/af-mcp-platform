<script setup lang="ts">
/**
 * NoAccessScreen.vue — the page-level screen for a signed-in user the broker
 * refuses as `not_a_platform_member` (issue #676). Every route answers that
 * user the same way, so the layout shows this once in place of the page. It
 * carries the broker's message (which names the groups to ask to join), the
 * support contact, the account the session belongs to (so a person with
 * several linked accounts sees which one is locked out), and the Sign out
 * button: signing out and back in is what the user needs once their groups
 * are fixed.
 */
import SupportContact from './ui/SupportContact.vue';

defineProps<{
  message: string;
  /** The account's email or username from the ID token; null when it has neither. */
  identity: string | null;
}>();

defineEmits<{ signOut: [] }>();
</script>

<template>
  <section class="alert af-banner warn" role="alert" aria-labelledby="no-access-title">
    <span class="af-mark warn" aria-hidden="true"></span>
    <div>
      <b id="no-access-title">No access to this platform</b>
      {{ message }}
      <template v-if="identity">
        Signed in as <strong>{{ identity }}</strong
        >.
      </template>
      Contact <SupportContact /> if you think this is a mistake.
    </div>
    <button
      type="button"
      class="btn"
      data-variant="outline"
      data-size="sm"
      @click="$emit('signOut')"
    >
      Sign out
    </button>
  </section>
</template>
