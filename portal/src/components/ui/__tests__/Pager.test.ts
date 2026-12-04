/**
 * Pager.vue — previous/next paging with the page count, for a list whose
 * total the broker reports.
 */
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import Pager from '../Pager.vue';

function buttons(wrapper: ReturnType<typeof mount>) {
  const [previous, next] = wrapper.findAll('button');
  return { previous, next };
}

describe('Pager', () => {
  it('names the page and its count, and disables what cannot be reached', () => {
    const wrapper = mount(Pager, { props: { page: 1, pageCount: 1, label: 'Reports pages' } });
    const { previous, next } = buttons(wrapper);
    expect(wrapper.find('nav').attributes('aria-label')).toBe('Reports pages');
    expect(wrapper.text()).toContain('Page 1 of 1');
    expect(previous.attributes('disabled')).toBeDefined();
    expect(next.attributes('disabled')).toBeDefined();
  });

  it('moves one page back or forward', async () => {
    const wrapper = mount(Pager, { props: { page: 2, pageCount: 3, label: 'Reports pages' } });
    const { previous, next } = buttons(wrapper);
    expect(wrapper.text()).toContain('Page 2 of 3');
    await previous.trigger('click');
    await next.trigger('click');
    expect(wrapper.emitted('update:page')).toEqual([[1], [3]]);
  });

  it('stops at the last page', () => {
    const wrapper = mount(Pager, { props: { page: 3, pageCount: 3, label: 'x' } });
    expect(buttons(wrapper).next.attributes('disabled')).toBeDefined();
  });

  it('renders nothing on a single page when asked to', () => {
    const wrapper = mount(Pager, {
      props: { page: 1, pageCount: 1, label: 'x', hideSingle: true },
    });
    expect(wrapper.find('nav').exists()).toBe(false);
  });
});
