/**
 * The feedback inbox's display rules (issue #587): who sees which page, and
 * how categories and statuses read.
 */
import { describe, expect, it } from 'vitest';
import type { PermissionGrant } from '../api';
import {
  CATEGORY_OPTIONS,
  STATUS_OPTIONS,
  categoryLabel,
  feedbackAccess,
  isFinalStatus,
  revealFeedbackNav,
  statusLabel,
} from '../feedback';

function grant(permission: string): PermissionGrant {
  return { permission, targets: [], action_types: ['state_change'] };
}

describe('feedbackAccess()', () => {
  it('shows each page only to holders of its permission', () => {
    expect(feedbackAccess(true, [grant('report_feedback')])).toEqual({
      report: true,
      triage: false,
    });
    expect(feedbackAccess(true, [grant('report_feedback'), grant('manage_feedback')])).toEqual({
      report: true,
      triage: true,
    });
  });

  it('shows nothing while the inbox is off, whatever the permissions', () => {
    expect(feedbackAccess(false, [grant('report_feedback'), grant('manage_feedback')])).toEqual({
      report: false,
      triage: false,
    });
  });
});

describe('labels', () => {
  it('lists the broker’s categories and statuses in the broker’s order', () => {
    expect(CATEGORY_OPTIONS.map((c) => c.value)).toEqual([
      'broken_tool',
      'wrong_result',
      'schema_problem',
      'platform_problem',
      'documentation',
    ]);
    expect(STATUS_OPTIONS.map((s) => s.value)).toEqual([
      'submitted',
      'acknowledged',
      'in_progress',
      'forwarded',
      'resolved',
      'closed',
    ]);
  });

  it('labels known values and passes unknown ones through', () => {
    expect(categoryLabel('wrong_result')).toBe('Wrong result');
    expect(statusLabel('in_progress')).toBe('In progress');
    expect(statusLabel('archived')).toBe('archived');
  });

  it('treats resolved and closed as final', () => {
    expect(isFinalStatus('resolved')).toBe(true);
    expect(isFinalStatus('closed')).toBe(true);
    expect(isFinalStatus('forwarded')).toBe(false);
  });
});

describe('revealFeedbackNav()', () => {
  it('unhides only the nav entries the caller may use', () => {
    document.body.innerHTML = `
      <li hidden data-af-feedback-nav="report">Feedback</li>
      <li hidden data-af-feedback-nav="triage">Triage</li>`;

    revealFeedbackNav(document, { report: true, triage: false });

    const [report, triage] = document.querySelectorAll<HTMLElement>('[data-af-feedback-nav]');
    expect(report.hidden).toBe(false);
    expect(triage.hidden).toBe(true);
  });
});
