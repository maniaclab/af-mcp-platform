/**
 * useFeedbackView.ts — which view a feedback page shows (its list, one report
 * or the new-report form) and the browser history behind it, shared by
 * FeedbackPage.vue and TriagePage.vue (issue #587).
 *
 * Opening a view pushes a history entry, so Back and Forward move between
 * views; a new list state, page or filter replaces the current entry. Back
 * and Forward re-read the query string (feedback.ts readView() and
 * readListPosition()) and hand the page the view to show.
 */
import { onBeforeUnmount, ref } from 'vue';
import { listSearch, readListPosition, readView } from './feedback';
import type { FeedbackView, ListPosition } from './feedback';

export interface FeedbackViewOptions {
  /** The page's own list filters, read from the query string. */
  filterKeys: readonly string[];
  /** The list position the page shows now. */
  position: () => ListPosition;
  /** Sets the page's list position from the query string. */
  restore: (position: ListPosition) => void;
  /** Shows *view*: loads the list, the report or the draft it needs. */
  enter: (view: FeedbackView) => Promise<void>;
}

export function useFeedbackView(options: FeedbackViewOptions) {
  const view = ref<FeedbackView>({ kind: 'list' });

  function search(next: FeedbackView): string {
    return listSearch(options.position(), next);
  }

  /** The link to *next*, keeping the list position, for an `<a href>` that also works in a new tab. */
  function href(next: FeedbackView): string {
    return `${window.location.pathname}${search(next)}`;
  }

  function write(mode: 'push' | 'replace'): void {
    const url = href(view.value);
    if (mode === 'push') window.history.pushState({}, '', url);
    else window.history.replaceState({}, '', url);
  }

  /** Shows *next*; *mode* `replace` leaves no entry to come back to (a sent form). */
  async function navigate(next: FeedbackView, mode: 'push' | 'replace' = 'push'): Promise<void> {
    view.value = next;
    write(mode);
    await options.enter(next);
  }

  /** Records a new list position in place of the current history entry. */
  function replaceUrl(): void {
    write('replace');
  }

  async function applyLocation(): Promise<void> {
    const current = window.location.search;
    options.restore(readListPosition(current, options.filterKeys));
    view.value = readView(current);
    await options.enter(view.value);
  }

  function onPopState(): void {
    void applyLocation();
  }

  /** Shows the view the URL names and follows Back and Forward from then on. */
  async function start(): Promise<void> {
    window.addEventListener('popstate', onPopState);
    await applyLocation();
  }

  onBeforeUnmount(() => window.removeEventListener('popstate', onPopState));

  return { view, href, navigate, replaceUrl, start };
}
