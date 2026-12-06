/**
 * Tests for supportContact.ts — who a "Contact …" message names (issue #556),
 * resolved from `/config.json`'s `support` block, worded like the broker's
 * Settings.support_contact.
 */
import { describe, expect, it } from 'vitest';

import { SUPPORT_CONTACT_FALLBACK, supportContact } from '../supportContact';

describe('supportContact', () => {
  it("names the facility's administrators when nothing is configured, like the broker", () => {
    expect(SUPPORT_CONTACT_FALLBACK).toBe("your facility's administrators");
    expect(supportContact(undefined)).toEqual({ text: SUPPORT_CONTACT_FALLBACK });
    expect(supportContact({ name: '', url: '' })).toEqual({ text: SUPPORT_CONTACT_FALLBACK });
  });

  it.each([
    [
      'name and https url',
      { name: 'AF support', url: 'https://support.example.org/help' },
      { text: 'AF support', href: 'https://support.example.org/help' },
    ],
    [
      'name and mailto address',
      { name: 'AF support', url: 'mailto:support@example.org' },
      { text: 'AF support', href: 'mailto:support@example.org' },
    ],
    [
      'url only: the url is the name',
      { name: '', url: 'https://support.example.org/help' },
      { text: 'https://support.example.org/help', href: 'https://support.example.org/help' },
    ],
    ['name only: no link', { name: 'AF support', url: '' }, { text: 'AF support' }],
  ])('%s', (_label, config, expected) => {
    expect(supportContact(config)).toEqual(expected);
  });

  it.each(['javascript:alert(1)', 'http://support.example.org', 'mailto:', 'support.example.org'])(
    'never links %s',
    (url) => {
      expect(supportContact({ name: 'AF support', url })).toEqual({ text: 'AF support' });
      expect(supportContact({ name: '', url })).toEqual({ text: SUPPORT_CONTACT_FALLBACK });
    },
  );
});
