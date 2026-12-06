/**
 * Component tests for FeedbackConversation.vue — a report's details,
 * follow-ups, replies and internal notes as one conversation (issue #587).
 *
 * The Markdown renderer is the real one (marked + DOMPurify): report text is
 * written by users or their agents, so these tests show that it cannot become
 * active content on either feedback page.
 */
import { flushPromises, mount } from '@vue/test-utils';
import { beforeAll, describe, expect, it } from 'vitest';
import { loadMarkdownRenderer } from '../../lib/markdownRenderer';
import FeedbackConversation from '../FeedbackConversation.vue';
import type { ConversationEntry } from '../FeedbackConversation.vue';

const NOW_S = Math.floor(Date.now() / 1000);

function entry(overrides: Partial<ConversationEntry> = {}): ConversationEntry {
  return {
    key: 'e1',
    author: 'Ada Lovelace',
    createdAt: NOW_S - 3 * 3600,
    body: 'It returns a **500**.',
    ...overrides,
  };
}

async function render(entries: ConversationEntry[]) {
  const wrapper = mount(FeedbackConversation, { props: { entries, label: 'Conversation' } });
  await flushPromises();
  return wrapper;
}

// Load the real renderer first: until it arrives MarkdownText shows plain
// text, which would make the sanitizing tests pass without rendering.
beforeAll(async () => {
  await loadMarkdownRenderer();
});

describe('FeedbackConversation', () => {
  it('shows each entry as its own message, with the author in bold and the time', async () => {
    const wrapper = await render([
      entry(),
      entry({ key: 'e2', author: 'Feedback team', body: 'We are on it.', createdAt: NOW_S - 60 }),
    ]);

    const messages = wrapper.findAll('[data-af-message]');
    expect(messages).toHaveLength(2);
    expect(messages[0].get('b').text()).toBe('Ada Lovelace');
    expect(messages[0].get('time').text()).toBe('3 hours ago');
    expect(messages[0].get('time').attributes('title')).toMatch(/\d{4}/);
    expect(messages[1].get('b').text()).toBe('Feedback team');
  });

  it('renders the text as Markdown', async () => {
    const wrapper = await render([entry({ body: 'Run `rucio ls`:\n\n- one\n- two' })]);

    const body = wrapper.get('[data-af-message] .af-markdown');
    expect(body.get('code').text()).toBe('rucio ls');
    expect(body.findAll('li')).toHaveLength(2);
  });

  it('marks an internal note, and only an internal note, in words', async () => {
    const wrapper = await render([
      entry({ key: 'reply', role: 'Feedback manager' }),
      entry({ key: 'note', role: 'Feedback manager', internal: true }),
    ]);

    const [reply, note] = wrapper.findAll('[data-af-message]');
    expect(reply.attributes('data-af-internal')).toBeUndefined();
    expect(reply.text()).not.toContain('Internal note');
    expect(note.attributes('data-af-internal')).toBeDefined();
    expect(note.text()).toContain('Internal note');
    expect(note.text()).toContain('Not shown to the reporter');
  });

  it('shows the author’s subject on hover when it has one', async () => {
    const wrapper = await render([entry({ authorTitle: 'sub-ada' })]);

    expect(wrapper.get('b').attributes('title')).toBe('sub-ada');
  });

  it('marks how each entry was written with an icon left of the name, and nothing when unknown', async () => {
    const wrapper = await render([
      entry({ key: 'a', via: 'agent' }),
      entry({ key: 'h', via: 'human' }),
      entry({ key: 'u', via: null }),
    ]);

    const [agent, human, unknown] = wrapper.findAll('[data-af-message]');
    for (const [message, via] of [
      [agent, 'agent'],
      [human, 'human'],
    ] as const) {
      const head = message.get('.fb-msg__head');
      const mark = head.get('[data-af-via]');
      expect(mark.attributes('data-af-via')).toBe(via);
      // Left of the name: the mark comes before the bold author.
      expect(head.html().indexOf('data-af-via')).toBeLessThan(head.html().indexOf('<b'));
      expect(mark.get('svg').attributes('aria-hidden')).toBe('true');
      // The tooltip text is also the screen-reader text.
      expect(head.get('[role="tooltip"]').text()).toBe(via);
      expect(head.get('[popover]').text()).toBe(via);
    }
    expect(agent.get('[data-af-via] svg').classes()).toContain('lucide-bot');
    expect(human.get('[data-af-via] svg').classes()).toContain('lucide-user');
    expect(unknown.find('[data-af-via]').exists()).toBe(false);
    expect(unknown.find('[role="tooltip"]').exists()).toBe(false);
  });

  it.each([
    ['raw HTML', '<img src=x onerror="window.pwned = 1"><script>window.pwned = 1</script>'],
    ['a javascript: link', '[click me](javascript:window.pwned=1)'],
    ['a Markdown image', '![pixel](https://evil.example/pixel.png)'],
    ['an HTML link with a handler', '<a href="https://example.org" onclick="window.pwned=1">x</a>'],
  ])('never turns %s from a reporter into active content', async (_name, body) => {
    const wrapper = await render([entry({ body })]);

    const rendered = wrapper.get('[data-af-message] .af-markdown');
    expect(rendered.find('script, img, iframe, svg, object').exists()).toBe(false);
    for (const el of rendered.findAll('*')) {
      const href = el.attributes('href');
      if (href !== undefined) expect(href).toMatch(/^(https?:|mailto:)/);
      for (const attr of Object.keys(el.attributes())) {
        expect(attr.startsWith('on')).toBe(false);
        expect(attr).not.toBe('src');
      }
    }
    expect((window as unknown as { pwned?: number }).pwned).toBeUndefined();
  });

  it('shows raw HTML as the text it is', async () => {
    const wrapper = await render([entry({ body: 'use <b>this</b>' })]);

    const rendered = wrapper.get('[data-af-message] .af-markdown');
    expect(rendered.find('b').exists()).toBe(false);
    expect(rendered.text()).toContain('<b>this</b>');
  });
});
