/**
 * Component contract tests for PermissionPicker.vue, the permission checkbox
 * list shared by MintTokenDialog.vue and the /authorize consent page.
 */
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import type { PermissionGrant } from '../../lib/api';
import PermissionPicker from '../PermissionPicker.vue';

const GRANTS: PermissionGrant[] = [
  { permission: 'rucio:write', targets: [], action_types: ['read', 'state_change'] },
  { permission: 'rucio:read', targets: [], action_types: ['read'] },
  { permission: 'ami:read', targets: [], action_types: ['read'] },
];

function mountPicker(selected: string[], extra: Record<string, unknown> = {}) {
  return mount(PermissionPicker, {
    props: { grants: GRANTS, modelValue: new Set(selected), idPrefix: 'pp-perm', ...extra },
  });
}

describe('PermissionPicker', () => {
  it('lists read permissions apart from state-changing ones, each sorted by name', () => {
    const wrapper = mountPicker([]);
    const groups = wrapper.findAll('fieldset');
    expect(groups.map((g) => g.get('legend').text())).toEqual(['Read', 'State-changing']);
    expect(groups[0].findAll('input').map((i) => i.attributes('id'))).toEqual([
      'pp-perm-ami:read',
      'pp-perm-rucio:read',
    ]);
    expect(groups[1].findAll('input').map((i) => i.attributes('id'))).toEqual([
      'pp-perm-rucio:write',
    ]);
  });

  it('leaves out a group with nothing in it', () => {
    const wrapper = mountPicker([], { grants: [GRANTS[1]] });
    expect(wrapper.findAll('legend').map((l) => l.text())).toEqual(['Read']);
  });

  it('checks the selected permissions and labels each by name', () => {
    const wrapper = mountPicker(['rucio:read']);
    expect((wrapper.get('#pp-perm-rucio\\:read').element as HTMLInputElement).checked).toBe(true);
    expect((wrapper.get('#pp-perm-ami\\:read').element as HTMLInputElement).checked).toBe(false);
    expect(wrapper.get('label[for="pp-perm-rucio:write"]').text()).toBe('Rucio: write');
  });

  it('emits a new selection when a box is ticked or cleared', async () => {
    const wrapper = mountPicker(['rucio:read'], {
      'onUpdate:modelValue': (value: Set<string>) =>
        wrapper.setProps({ modelValue: value } as never),
    });
    await wrapper.get('#pp-perm-ami\\:read').setValue(true);
    await wrapper.get('#pp-perm-rucio\\:read').setValue(false);
    const emitted = wrapper.emitted('update:modelValue') as Set<string>[][];
    expect([...emitted[0][0]].sort()).toEqual(['ami:read', 'rucio:read']);
    expect([...emitted[1][0]]).toEqual(['ami:read']);
  });

  it('disables every box when disabled', () => {
    const wrapper = mountPicker([], { disabled: true });
    expect(wrapper.findAll('input').every((i) => i.attributes('disabled') !== undefined)).toBe(
      true,
    );
  });
});
