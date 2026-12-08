/**
 * Component tests for NoAccessScreen.vue — the page-level screen a signed-in
 * user sees when the broker answers `not_a_platform_member` (issue #676).
 */
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../lib/auth', () => ({
  getSupportContact: vi.fn(),
}));

import { getSupportContact } from '../../lib/auth';
import NoAccessScreen from '../NoAccessScreen.vue';

const MESSAGE =
  "You don't have access to this platform. It requires membership in one of: /connect/example. Ask to join one of these groups.";

async function render(identity: string | null = 'alice@example.org') {
  const wrapper = mount(NoAccessScreen, { props: { message: MESSAGE, identity } });
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  vi.mocked(getSupportContact).mockReset();
  vi.mocked(getSupportContact).mockResolvedValue({
    text: 'AF support',
    href: 'https://support.example.org/help',
  });
});

describe('NoAccessScreen', () => {
  it('shows the broker message that names the required groups', async () => {
    const wrapper = await render();

    expect(wrapper.text()).toContain('/connect/example');
    expect(wrapper.text()).toContain('Ask to join one of these groups.');
  });

  it('names the support contact as a link', async () => {
    const wrapper = await render();

    const link = wrapper.find('a');
    expect(link.text()).toBe('AF support');
    expect(link.attributes('href')).toBe('https://support.example.org/help');
  });

  it('shows which account is signed in', async () => {
    const wrapper = await render();

    expect(wrapper.text()).toContain('alice@example.org');
  });

  it('omits the account line when the token carries no identity claim', async () => {
    const wrapper = await render(null);

    expect(wrapper.text()).not.toContain('Signed in as');
  });

  it('emits signOut from the Sign out button', async () => {
    const wrapper = await render();

    await wrapper.find('button').trigger('click');

    expect(wrapper.emitted('signOut')).toHaveLength(1);
  });
});
