/**
 * feedback.ts — the feedback inbox's display rules (issue #587), shared by
 * FeedbackPage.vue, TriagePage.vue and the nav in Base.astro.
 *
 * The values mirror broker/src/af_mcp_broker/feedback/models.py; the broker
 * validates every submission itself, so these only drive the form and the
 * labels. Whether a page shows at all is the deployment's switch
 * (/config.json `features.feedback`) and the caller's permissions
 * (GET /v1/permissions), never a broker probe.
 */
import type { PermissionGrant } from './api';

export const CATEGORY_OPTIONS = [
  { value: 'broken_tool', label: 'Broken tool' },
  { value: 'wrong_result', label: 'Wrong result' },
  { value: 'schema_problem', label: 'Wrong or outdated schema' },
  { value: 'platform_problem', label: 'Platform problem' },
  { value: 'documentation', label: 'Documentation' },
] as const;

export const STATUS_OPTIONS = [
  { value: 'submitted', label: 'Submitted' },
  { value: 'acknowledged', label: 'Acknowledged' },
  { value: 'in_progress', label: 'In progress' },
  { value: 'forwarded', label: 'Forwarded' },
  { value: 'resolved', label: 'Resolved' },
  { value: 'closed', label: 'Closed' },
] as const;

// Setting one of these finishes the report; the triage page asks first.
const FINAL_STATUSES: ReadonlySet<string> = new Set(['resolved', 'closed']);

export const MAX_SUMMARY_CHARS = 200;
export const MAX_DETAILS_CHARS = 10_000;
export const MAX_FOLLOWUP_CHARS = 5_000;

export const REPORT_FEEDBACK_PERMISSION = 'report_feedback';
export const MANAGE_FEEDBACK_PERMISSION = 'manage_feedback';

/** Which inbox pages the caller sees: none while the inbox is off, else one per permission held. */
export function feedbackAccess(
  enabled: boolean,
  grants: readonly PermissionGrant[],
): { report: boolean; triage: boolean } {
  const held = new Set(grants.map((g) => g.permission));
  return {
    report: enabled && held.has(REPORT_FEEDBACK_PERMISSION),
    triage: enabled && held.has(MANAGE_FEEDBACK_PERMISSION),
  };
}

function labelFrom(options: readonly { value: string; label: string }[], value: string): string {
  return options.find((o) => o.value === value)?.label ?? value;
}

export function categoryLabel(category: string): string {
  return labelFrom(CATEGORY_OPTIONS, category);
}

export function statusLabel(status: string): string {
  return labelFrom(STATUS_OPTIONS, status);
}

export function isFinalStatus(status: string): boolean {
  return FINAL_STATUSES.has(status);
}

/**
 * Unhide the sidebar entries tagged `data-af-feedback-nav="report"` or
 * `"triage"` that *access* allows. Base.astro renders them hidden, as it does
 * the Admin entry: this is a static build with no per-request auth state.
 */
export function revealFeedbackNav(
  root: ParentNode,
  access: { report: boolean; triage: boolean },
): void {
  root.querySelectorAll<HTMLElement>('[data-af-feedback-nav]').forEach((el) => {
    const which = el.dataset.afFeedbackNav;
    if ((which === 'report' && access.report) || (which === 'triage' && access.triage)) {
      el.hidden = false;
    }
  });
}
