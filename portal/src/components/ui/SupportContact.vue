<script setup lang="ts">
/**
 * SupportContact.vue — the support contact a "Contact …" message names, as
 * an inline phrase: "Contact <SupportContact /> to …". Every such message in
 * the portal uses it, so the wording is the same everywhere (issue #556).
 * Linked when the deployment configures an https:// URL or a mailto:
 * address; an https:// link opens in a new tab like the portal's other
 * external links. Shows the neutral fallback until `/config.json` loads.
 */
import { onMounted, ref } from 'vue';
import { getSupportContact } from '../../lib/auth';
import { supportContact, type SupportContact } from '../../lib/supportContact';

const contact = ref<SupportContact>(supportContact(undefined));

onMounted(async () => {
  contact.value = await getSupportContact();
});
</script>

<template>
  <a
    v-if="contact.href?.startsWith('https://')"
    :href="contact.href"
    target="_blank"
    rel="noopener noreferrer"
    >{{ contact.text }}</a
  ><a v-else-if="contact.href" :href="contact.href">{{ contact.text }}</a
  ><template v-else>{{ contact.text }}</template>
</template>
