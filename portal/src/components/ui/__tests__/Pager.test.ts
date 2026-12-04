/**
 * Pager.vue — previous/next paging for a list whose total is unknown: the
 * broker says only whether another page follows.
 */
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import Pager from '../Pager.vue';

function buttons(wrapper: ReturnType<typeof mount>) {
  const [previous, next] = wrapper.findAll('button');
  return { previous, next };
}

describe('Pager', () => {
  it('names the page and disables what cannot be reached', () => {
    const wrapper = mount(Pager, { props: { page: 1, hasMore: false, label: 'Reports pages' } });
    const { previous, next } = buttons(wrapper);
    expect(wrapper.find('nav').attributes('aria-label')).toBe('Reports pages');
    expect(wrapper.text()).toContain('Page 1');
    expect(previous.attributes('disabled')).toBeDefined();
    expect(next.attributes('disabled')).toBeDefined();
  });

  it('moves one page back or forward', async () => {
    const wrapper = mount(Pager, { props: { page: 2, hasMore: true, label: 'Reports pages' } });
    const { previous, next } = buttons(wrapper);
    await previous.trigger('click');
    await next.trigger('click');
    expect(wrapper.emitted('update:page')).toEqual([[1], [3]]);
  });

  it('renders nothing on a single page', () => {
    const wrapper = mount(Pager, {
      props: { page: 1, hasMore: false, label: 'x', hideSingle: true },
    });
    expect(wrapper.find('nav').exists()).toBe(false);
  });
});
