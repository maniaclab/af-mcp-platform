<script setup lang="ts">
/**
 * PermissionPicker.vue — the permission checkboxes of a permission PAT,
 * shared by MintTokenDialog.vue and the /authorize consent page
 * (AuthorizePage.vue). Presentational: the parent supplies the grants the
 * caller holds right now and owns the selection through `v-model`.
 */
import { computed } from 'vue';
import type { PermissionGrant } from '../lib/api';
import { permissionLabel } from '../lib/permissionLabel';

const props = withDefaults(
  defineProps<{
    grants: PermissionGrant[];
    /** Prefix of each checkbox id; the id is `<idPrefix>-<permission>`. */
    idPrefix: string;
    disabled?: boolean;
  }>(),
  { disabled: false },
);

const selected = defineModel<Set<string>>({ required: true });

// The picker lists read permissions apart from state-changing ones, each group
// sorted by name, and leaves out a group with nothing in it. A grant belongs
// to the state-changing group when the broker reports any state-changing
// action type for it, so the grouping rests on broker data alone.
const PERMISSION_GROUPS: { kind: 'read' | 'write'; label: string }[] = [
  { kind: 'read', label: 'Read' },
  { kind: 'write', label: 'State-changing' },
];

const permissionGroups = computed(() =>
  PERMISSION_GROUPS.map(({ kind, label }) => ({
    kind,
    label,
    permissions: props.grants
      .filter((g) => (g.action_types.includes('state_change') ? 'write' : 'read') === kind)
      .map((g) => g.permission)
      .sort(),
  })).filter((group) => group.permissions.length > 0),
);

function toggle(permission: string, checked: boolean) {
  const next = new Set(selected.value);
  if (checked) {
    next.add(permission);
  } else {
    next.delete(permission);
  }
  selected.value = next;
}
</script>

<template>
  <div class="pp__permgrid">
    <fieldset v-for="group in permissionGroups" :key="group.kind" class="pp__perms">
      <legend>{{ group.label }}</legend>
      <div
        v-for="cap in group.permissions"
        :key="cap"
        class="field pp__perm"
        data-orientation="horizontal"
      >
        <input
          :id="`${idPrefix}-${cap}`"
          type="checkbox"
          class="input"
          :checked="selected.has(cap)"
          :disabled="disabled"
          @change="toggle(cap, ($event.target as HTMLInputElement).checked)"
        />
        <label :for="`${idPrefix}-${cap}`" :title="cap">{{ permissionLabel(cap) }}</label>
      </div>
    </fieldset>
  </div>
</template>

<style scoped>
/* Read and state-changing permissions are two labelled groups, each a grid
   that fills the dialog width, so a typical permission count fits a laptop
   window without scrolling inside the dialog. */
.pp__permgrid {
  display: flex;
  flex-direction: column;
  gap: var(--space-12);
}

.pp__perms {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(8.5rem, 1fr));
  gap: var(--space-8);
  margin: 0;
  padding: 0;
  border: 0;
}

/* A flex item's default min-width (auto) stops a label from shrinking below
   its longest word, so an unbroken identifier would spill into the next grid
   column; let it shrink, and break inside a word only as a last resort. */
.pp__perm,
.pp__perm label {
  min-width: 0;
}

.pp__perm label {
  overflow-wrap: anywhere;
}

.pp__perms legend {
  margin-bottom: var(--space-8);
  font-size: var(--text-13);
  color: var(--color-af-text-secondary);
}
</style>
