/**
 * Component tests for SupportContact.vue — the configured support contact a
 * "Contact …" message names, rendered as a link when it has an https:// URL
 * or a mailto: address (issue #556).
 */
import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../../lib/auth', () => ({
  getSupportContact: vi.fn(),
}));

import { getSupportContact } from '../../../lib/auth';
import SupportContact from '../SupportContact.vue';

async function render() {
  const wrapper = mount(SupportContact);
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  vi.mocked(getSupportContact).mockReset();
});

describe('SupportContact', () => {
  it('links the name to an https:// URL', async () => {
    vi.mocked(getSupportContact).mockResolvedValue({
      text: 'AF support',
      href: 'https://support.example.org/help',
    });
    const wrapper = await render();

    const link = wrapper.find('a');
    expect(link.text()).toBe('AF support');
    expect(link.attributes('href')).toBe('https://support.example.org/help');
    expect(link.attributes('target')).toBe('_blank');
    expect(link.attributes('rel')).toBe('noopener noreferrer');
  });

  it('links a mailto: address without opening a new tab', async () => {
    vi.mocked(getSupportContact).mockResolvedValue({
      text: 'AF support',
      href: 'mailto:support@example.org',
    });
    const wrapper = await render();

    const link = wrapper.find('a');
    expect(link.attributes('href')).toBe('mailto:support@example.org');
    expect(link.attributes('target')).toBeUndefined();
  });

  it('renders plain text when there is no link', async () => {
    vi.mocked(getSupportContact).mockResolvedValue({ text: "your facility's administrators" });
    const wrapper = await render();

    expect(wrapper.find('a').exists()).toBe(false);
    expect(wrapper.text()).toBe("your facility's administrators");
  });

  it('shows the neutral wording until the config loads', () => {
    vi.mocked(getSupportContact).mockReturnValue(new Promise(() => {}));
    const wrapper = mount(SupportContact);

    expect(wrapper.find('a').exists()).toBe(false);
    expect(wrapper.text()).toBe("your facility's administrators");
  });
});
