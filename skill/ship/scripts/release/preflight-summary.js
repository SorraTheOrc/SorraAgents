#!/usr/bin/env node

/**
 * preflight-summary.js — Read-only pre-release readiness summary for the ship
 * skill's initial release step.
 *
 * Runs *before* any gate, Code Freeze marker or git mutation and combines:
 *   1. the version bump review packet (`./bump-preflight.js`), and
 *   2. release readiness counts:
 *        - how many `stage: in_review` work items have a current passing
 *          audit, how many still need an audit (missing / stale / transient)
 *          and how many carry a genuine failing verdict, via
 *          `planAuditRefresh()` (`../refresh-audits.js`); and
 *        - how many top-level candidates have not yet been producer reviewed
 *          (`needsProducerReview` true/unknown), via
 *          `getTopLevelCandidateItems()` + `checkProducerReviewStatus()`
 *          (`../check-audit-gate.js`).
 *
 * It performs **no judgement and no mutation** — like the bump preflight, it
 * gathers and renders only. Every external boundary is injectable so tests
 * never read the live worklog or real git state. An empty/unreadable source
 * appends a warning and never throws; the CLI always exits 0.
 *
 * Usage:
 *   node preflight-summary.js [--json]
 *
 * Options:
 *   --json   Print the structured result as JSON instead of the summary text
 *   -h, --help
 *
 * Exit codes:
 *   0  Always — the preflight is evidence gathering, never a release gate.
 */

import { existsSync, realpathSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { runBumpPreflight } from './bump-preflight.js';
import { planAuditRefresh } from '../refresh-audits.js';
import {
  checkProducerReviewStatus,
  getTopLevelCandidateItems,
} from '../check-audit-gate.js';

// ── Constants ──────────────────────────────────────────────────────────────

/** Audit-refresh kinds that mean "a re-audit is needed" (in display order). */
export const AUDIT_NEED_KINDS = Object.freeze(['missing', 'stale', 'transient']);

// ── Readiness summaries ────────────────────────────────────────────────────

function errorMessage(err) {
  return err && err.message ? err.message : String(err);
}

/**
 * Summarise the audit-refresh plan into counts and item lists.
 *
 * Tolerant of a partial plan: missing arrays become empty arrays.
 *
 * @param {object} [plan] - Result of `planAuditRefresh()`.
 * @returns {{
 *   total: number, fresh: number, needAudit: number, failing: number,
 *   errors: number, auditNotReady: number,
 *   toRefresh: Array<object>, freshItems: Array<object>,
 *   failingItems: Array<object>, errorItems: Array<object>,
 *   byKind: Record<string, Array<object>>,
 * }}
 */
export function summariseAuditPlan(plan = {}) {
  const toRefresh = Array.isArray(plan && plan.toRefresh) ? plan.toRefresh : [];
  const freshItems = Array.isArray(plan && plan.fresh) ? plan.fresh : [];
  const failingItems = Array.isArray(plan && plan.failing) ? plan.failing : [];
  const errorItems = Array.isArray(plan && plan.errors) ? plan.errors : [];

  const byKind = {};
  for (const kind of AUDIT_NEED_KINDS) {
    byKind[kind] = toRefresh.filter((item) => item && item.kind === kind);
  }
  // Preserve any unknown kind so the caller never silently drops an item.
  const unknownKind = toRefresh.filter((item) => !item || !AUDIT_NEED_KINDS.includes(item.kind));
  if (unknownKind.length > 0) byKind.unknown = unknownKind;

  return {
    total: toRefresh.length + freshItems.length + failingItems.length + errorItems.length,
    fresh: freshItems.length,
    needAudit: toRefresh.length,
    failing: failingItems.length,
    errors: errorItems.length,
    auditNotReady: toRefresh.length + failingItems.length + errorItems.length,
    toRefresh,
    freshItems,
    failingItems,
    errorItems,
    byKind,
  };
}

/**
 * Summarise producer-review status for top-level candidate items.
 *
 * "Not yet producer reviewed" follows the producer-review gate semantics:
 * `needsProducerReview` is `true`, `null` or `undefined` (fail-safe: unknown
 * counts as unreviewed). Children are ignored — their review is covered by
 * their parent.
 *
 * @param {Array<object>} [items] - Candidate items (any mix of levels).
 * @returns {{
 *   total: number, notReviewed: number, reviewed: number,
 *   blockingItems: Array<{id: string, title: string,
 *     needsProducerReview: boolean|null, reason: string}>,
 * }}
 */
export function summariseProducerReview(items = []) {
  const topLevel = (Array.isArray(items) ? items : [])
    .filter((item) => item && typeof item === 'object')
    .filter((item) => item.parentId === null || item.parentId === undefined);

  const check = checkProducerReviewStatus(topLevel);
  const blockingItems = (check.blockingItems || []).map((item) => ({
    id: item.workItemId,
    title: item.title,
    needsProducerReview: item.needsProducerReview !== undefined
      ? item.needsProducerReview
      : null,
    reason: item.reason,
  }));

  return {
    total: topLevel.length,
    notReviewed: blockingItems.length,
    reviewed: topLevel.length - blockingItems.length,
    blockingItems,
  };
}

/**
 * Gather the readiness half of the preflight through injectable boundaries.
 *
 * Never throws: a failing boundary records a warning and returns `null` for
 * that half so the caller can still render the version bump packet.
 *
 * @param {object} [options]
 * @param {() => object} [options.planAuditRefreshFn=planAuditRefresh]
 * @param {() => Array<object>} [options.getTopLevelCandidatesFn=getTopLevelCandidateItems]
 * @returns {{audit: object|null, producerReview: object|null, warnings: string[]}}
 */
export function gatherReadiness({
  planAuditRefreshFn = planAuditRefresh,
  getTopLevelCandidatesFn = getTopLevelCandidateItems,
} = {}) {
  const warnings = [];
  let audit = null;
  let producerReview = null;

  try {
    const plan = planAuditRefreshFn();
    audit = summariseAuditPlan(plan);
  } catch (err) {
    warnings.push(`Could not evaluate the audit backlog (${errorMessage(err)}).`);
  }

  try {
    const topLevel = getTopLevelCandidatesFn();
    if (!Array.isArray(topLevel)) {
      throw new Error('the producer-review query did not return a list');
    }
    producerReview = summariseProducerReview(topLevel);
  } catch (err) {
    warnings.push(`Could not evaluate producer-review status (${errorMessage(err)}).`);
  }

  return { audit, producerReview, warnings };
}

// ── Packet rendering ───────────────────────────────────────────────────────

/**
 * Render the combined pre-release summary text.
 *
 * @param {{bump?: object, audit?: object|null, producerReview?: object|null,
 *   warning?: string|null}} result
 * @returns {string} Markdown summary.
 */
export function renderPreflightSummary(result = {}) {
  const {
    bump = {},
    audit = null,
    producerReview = null,
    warning = null,
  } = result || {};

  const lines = [
    '# Pre-release preflight summary',
    '',
    'Read-only summary for the ship skill\'s initial release step — no gate ran and nothing was mutated.',
    '',
    '## Version bump',
    '',
  ];

  const bumpPacket = typeof bump.packet === 'string' ? bump.packet : '';
  const bumpBody = bumpPacket.replace(/^# Version bump review packet\s*/, '').trim();
  if (bumpBody) {
    lines.push(bumpBody, '');
  } else {
    lines.push('(version bump packet unavailable)', '');
  }

  lines.push('## Release readiness', '', '| Measure | Count |', '| --- | --- |');
  const candidateCount = Array.isArray(bump.candidates) ? bump.candidates.length : 'unknown';
  lines.push(`| Release candidates (\`stage: in_review\`) | ${candidateCount} |`);

  if (audit) {
    lines.push(
      `| Audit-ready (fresh passing audit) | ${audit.fresh} |`,
      `| Need an audit (missing/stale/transient) | ${audit.needAudit} |`,
      `| Genuine failing audit verdicts | ${audit.failing} |`,
      `| Audit query errors | ${audit.errors} |`,
    );
  } else {
    lines.push('| Audit readiness | unavailable |');
  }

  if (producerReview) {
    lines.push(
      `| Top-level candidates | ${producerReview.total} |`,
      `| Not yet producer reviewed (flag true/unknown) | ${producerReview.notReviewed} |`,
      `| Producer reviewed | ${producerReview.reviewed} |`,
    );
  } else {
    lines.push('| Producer-review status | unavailable |');
  }

  if (audit) {
    lines.push('', `### Audits needed (${audit.needAudit})`, '');
    if (audit.needAudit === 0) {
      lines.push('None — every release candidate has a current passing audit.');
    } else {
      for (const kind of Object.keys(audit.byKind)) {
        const items = audit.byKind[kind] || [];
        if (items.length === 0) continue;
        const named = items.map((item) => `${item.title} (${item.id})`).join(', ');
        lines.push(`- ${kind} (${items.length}): ${named}`);
      }
    }

    if (audit.failing > 0) {
      lines.push('', `### Genuine failing audit verdicts (${audit.failing})`, '');
      for (const item of audit.failingItems) {
        const reason = item.reason ? ` — ${item.reason}` : '';
        lines.push(`- ${item.title} (${item.id})${reason}`);
      }
    }

    if (audit.errors > 0) {
      lines.push('', `### Audit query errors (${audit.errors})`, '');
      for (const item of audit.errorItems) {
        const reason = item.reason ? ` — ${item.reason}` : '';
        lines.push(`- ${item.title} (${item.id})${reason}`);
      }
    }
  }

  if (producerReview) {
    lines.push('', `### Not yet producer reviewed (${producerReview.notReviewed})`, '');
    if (producerReview.notReviewed === 0) {
      lines.push('None — every top-level candidate has been producer reviewed.');
    } else {
      for (const item of producerReview.blockingItems) {
        lines.push(`- ${item.title} (${item.id}) — ${item.reason}`);
      }
    }
  }

  lines.push('', '## Recommended next step', '');
  if (!audit || !producerReview) {
    lines.push(
      'Some readiness checks could not be read — see Warning below; re-run the preflight before relying on this summary.',
    );
  } else {
    const blockers = audit.needAudit + audit.failing + audit.errors + producerReview.notReviewed;
    if (blockers > 0) {
      lines.push(
        `Remediation is required before starting the full release: ${audit.needAudit} item(s) need an audit, `
          + `${audit.failing} have a genuine failing verdict, ${audit.errors} audit query error(s); `
          + `${producerReview.notReviewed} top-level item(s) have not yet been producer reviewed.`,
      );
    } else {
      lines.push(
        'No pre-release remediation is outstanding — settle the version bump and start the release.',
      );
    }
  }

  if (warning) {
    lines.push('', '## Warning', '', warning);
  }

  return `${lines.join('\n').trimEnd()}\n`;
}

// ── Preflight entry point ──────────────────────────────────────────────────

/**
 * Run the full read-only pre-release preflight summary.
 *
 * Options not listed below are forwarded to `runBumpPreflight` (candidate and
 * detail boundaries, repoRoot, excerptLength) so tests inject every boundary.
 *
 * @param {object} [options]
 * @param {(opts?: object) => object} [options.bumpPreflightFn=runBumpPreflight]
 * @param {() => object} [options.planAuditRefreshFn=planAuditRefresh]
 * @param {() => Array<object>} [options.getTopLevelCandidatesFn=getTopLevelCandidateItems]
 * @param {(message: string) => void} [options.logWarning=console.warn]
 * @returns {{bump: object, audit: object|null, producerReview: object|null,
 *   warning: string|null, packet: string}}
 */
export function runPreflightSummary({
  bumpPreflightFn = runBumpPreflight,
  planAuditRefreshFn = planAuditRefresh,
  getTopLevelCandidatesFn = getTopLevelCandidateItems,
  logWarning = console.warn,
  ...bumpOptions
} = {}) {
  const bumpWarnings = [];
  const bump = bumpPreflightFn({
    ...bumpOptions,
    logWarning: (message) => bumpWarnings.push(message),
  });

  const warnings = [...bumpWarnings];
  if (bump && bump.warning && !warnings.includes(bump.warning)) {
    warnings.push(bump.warning);
  }

  const {
    audit,
    producerReview,
    warnings: readinessWarnings,
  } = gatherReadiness({ planAuditRefreshFn, getTopLevelCandidatesFn });
  warnings.push(...readinessWarnings);

  const warning = warnings.length > 0 ? warnings.join(' ') : null;
  if (warning && typeof logWarning === 'function') logWarning(warning);

  const result = { bump, audit, producerReview, warning };
  return { ...result, packet: renderPreflightSummary(result) };
}

// ── CLI Entry Point ────────────────────────────────────────────────────────

function printUsage() {
  console.error(`
Usage: node preflight-summary.js [options]

Read-only pre-release preflight summary for the ship release workflow. Combines
the version bump review packet with release readiness: audits needed, genuine
failing verdicts, and top-level candidates not yet producer reviewed. Performs
no git/tag/PR/worklog mutation and never blocks.

Options:
  --json        Print the structured result as JSON instead of the summary
  -h, --help    Show this help message

Exit codes:
  0  Always — evidence gathering never blocks a release.

Examples:
  node preflight-summary.js
  node preflight-summary.js --json
`);
}

function main() {
  const args = process.argv.slice(2);
  let asJson = false;

  for (const arg of args) {
    switch (arg) {
      case '--json':
        asJson = true;
        break;
      case '-h':
      case '--help':
        printUsage();
        process.exit(0);
        break;
      default:
        console.error(`Unknown option: ${arg}`);
        printUsage();
        process.exit(0);
    }
  }

  const result = runPreflightSummary();
  if (asJson) {
    console.log(JSON.stringify(result, null, 2));
  } else {
    console.log(result.packet);
  }
}

const modulePath = fileURLToPath(import.meta.url);
const isMainModule = process.argv[1]
  && existsSync(process.argv[1])
  && realpathSync(modulePath) === realpathSync(resolve(process.argv[1]));

if (isMainModule) {
  main();
}
