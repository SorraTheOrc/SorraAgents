/**
 * refresh-audits.js — ship pre-flight audit refresh (SA-0MUOO5VMH005VF69).
 *
 * Refreshes missing/stale/transient audits for `in_review` work items
 * *before* a release, so the release gates find fresh audits and do not spend
 * the release window (and the project-wide Code Freeze) serially re-auditing a
 * backlog. This is a **pre-flight-only** action: `run-release.js --refresh-audits`
 * runs it and exits without merging and without setting the Code Freeze marker.
 *
 * The refresh reuses the same conservative, bounded remediation as the gates
 * (`attemptAuditRemediation` + `RemediationBudget`), so it never runs
 * unbounded and never bypasses the audit runner's own persistence contract.
 *
 * **Backlog-aware planning (SA-0MY1K56MQ0051UIH).** The bounded budget clears a
 * handful of items per run, so a large audit backlog cannot be drained here —
 * the 2026-12-22 release spent ~31 minutes re-auditing 2 of 51 items and left
 * the rest to be drained manually with no explanation. When the backlog exceeds
 * the documented, configurable threshold
 * (`SHIP_AUDIT_REFRESH_BACKLOG_THRESHOLD`, default
 * {@link DEFAULT_BACKLOG_THRESHOLD}), the refresh short-circuits **before**
 * spending any budget and renders a remediation plan instead: counts by kind,
 * the estimated per-item and total effort, and the serial-drain /
 * pre-release-remediation commands.
 *
 * Command boundaries are injectable for hermetic tests.
 *
 * @module refresh-audits
 */

import { execSync } from 'node:child_process';
import {
  getAuditStatus,
  attemptAuditRemediation,
  queryContentFreshness,
  resolveAuditRunner,
} from './check-audit-gate.js';
import { getInReviewItems } from './check-final-validation.js';
import {
  RemediationBudget,
  DEFAULT_REMEDIATION_MAX_ITEMS,
  resolveRemediationTimeoutMs,
  OFFLINE_AUDIT_REFRESH_HINT,
} from './audit-remediation.js';

// ── Backlog threshold ───────────────────────────────────────────────────────

/**
 * Env var overriding the backlog size above which `--refresh-audits` refuses to
 * spend its remediation budget and renders a remediation plan instead.
 */
export const BACKLOG_THRESHOLD_ENV = 'SHIP_AUDIT_REFRESH_BACKLOG_THRESHOLD';

/**
 * Default maximum backlog size a pre-flight refresh will attempt.
 *
 * Defaults to the bounded remediation budget's item cap
 * (`SHIP_AUDIT_REMEDIATION_MAX_ITEMS`, 5): a backlog larger than the budget can
 * attempt can never be cleared by it, so starting work would only burn the
 * budget and report "skipped (budget)" without telling the operator what the
 * real drain requires.
 */
export const DEFAULT_BACKLOG_THRESHOLD = DEFAULT_REMEDIATION_MAX_ITEMS;

/**
 * Resolve the backlog threshold from an env-like object, falling back to
 * {@link DEFAULT_BACKLOG_THRESHOLD} when unset or invalid (a misconfigured
 * value must never break a release).
 *
 * @param {Record<string, string|undefined>} [env] - Environment.
 * @returns {number} Positive item count.
 */
export function resolveBacklogThreshold(env = process.env) {
  const raw = env[BACKLOG_THRESHOLD_ENV];
  if (raw === undefined || raw === null || raw === '') {
    return DEFAULT_BACKLOG_THRESHOLD;
  }
  const parsed = Number.parseInt(raw, 10);
  if (!Number.isFinite(parsed) || parsed <= 0) {
    return DEFAULT_BACKLOG_THRESHOLD;
  }
  return parsed;
}

/**
 * Assess a refresh plan against the backlog threshold.
 *
 * Pure: counts the backlog by kind, estimates the per-item effort from the
 * configured per-item audit timeout, and reports whether the backlog exceeds
 * what the bounded remediation budget can reasonably clear.
 *
 * @param {object} [options]
 * @param {object} [options.plan] - Result of {@link planAuditRefresh}.
 * @param {number} [options.threshold] - Backlog threshold (defaults to env).
 * @param {number} [options.perItemTimeoutMs] - Per-item audit timeout (defaults
 *   to env); its minute value is the per-item effort estimate.
 * @returns {{
 *   threshold: number, backlogSize: number, exceedsThreshold: boolean,
 *   perItemMinutes: number, totalMinutes: number, totalHours: number,
 *   counts: {missing:number, stale:number, transient:number, other:number,
 *     failing:number, errors:number}
 * }}
 */
export function assessRefreshBacklog(options = {}) {
  const {
    plan = {},
    threshold,
    perItemTimeoutMs,
  } = options;

  const toRefresh = Array.isArray(plan.toRefresh) ? plan.toRefresh : [];
  const counts = { missing: 0, stale: 0, transient: 0, other: 0, failing: 0, errors: 0 };
  for (const item of toRefresh) {
    const kind = item && item.kind;
    if (kind === 'missing' || kind === 'stale' || kind === 'transient') {
      counts[kind] += 1;
    } else {
      counts.other += 1;
    }
  }
  counts.failing = Array.isArray(plan.failing) ? plan.failing.length : 0;
  counts.errors = Array.isArray(plan.errors) ? plan.errors.length : 0;

  const limit = Number.isFinite(threshold) && threshold > 0
    ? threshold
    : resolveBacklogThreshold();
  const perItemMinutes = Math.max(
    1,
    Math.round((perItemTimeoutMs ?? resolveRemediationTimeoutMs()) / 60_000),
  );
  const totalMinutes = toRefresh.length * perItemMinutes;

  return {
    threshold: limit,
    backlogSize: toRefresh.length,
    exceedsThreshold: toRefresh.length > limit,
    perItemMinutes,
    totalMinutes,
    totalHours: Math.round((totalMinutes / 60) * 100) / 100,
    counts,
  };
}

/**
 * Render the remediation plan printed when the backlog exceeds the threshold.
 *
 * Reports the backlog by kind, the effort estimate and the serial-drain /
 * pre-release-remediation commands. The surfaced commands carry no ship
 * verification marker: a manual command is an independent audit, so it must
 * still re-arm the producer-review flag when it rejects.
 *
 * @param {ReturnType<typeof assessRefreshBacklog>} assessment
 * @returns {string} Markdown-ish plan text.
 */
export function renderRemediationPlan(assessment) {
  const {
    threshold, backlogSize, perItemMinutes, totalMinutes, totalHours, counts,
  } = assessment;
  const lines = [
    'Pre-flight audit refresh skipped: the audit backlog exceeds what the bounded '
      + 'remediation budget can clear, so no budget was spent.',
    '',
    `Backlog: ${backlogSize} item(s) need a re-audit (threshold: ${threshold}).`,
    `  - missing: ${counts.missing}`,
    `  - stale: ${counts.stale}`,
    `  - transient: ${counts.transient}`,
  ];
  if (counts.other > 0) lines.push(`  - other: ${counts.other}`);
  lines.push(
    `  - genuine failing verdicts (a re-audit will not fix these): ${counts.failing}`,
    `  - query errors: ${counts.errors}`,
    '',
    `Estimated effort: ~${perItemMinutes} min per item (the per-item audit timeout), `
      + `~${totalMinutes} min (~${totalHours} h) for the whole backlog.`,
    '',
    'Remediation plan:',
    '  1. Drain the backlog serially, outside the release, children before parents:',
    '       python3 skill/audit/scripts/audit_runner.py issue <id> --strict',
    '     or in one pass:',
    '       python3 skill/audit/scripts/audit_runner.py batch --strict',
    '     Run a long drain in the background and wait for it once '
      + '(skill/shared/wait_for_job.py) — never in parallel.',
    '  2. Fix the genuine failing verdicts first: they need work, not a re-audit.',
    '  3. Re-run the read-only preflight to size what is left:',
    '       node $(skill_path ship)/scripts/release/preflight-summary.js',
    '  4. Follow the pre-release remediation checklist in skill/ship/SKILL.md '
      + 'before starting the release.',
  );
  return lines.join('\n');
}

/**
 * Plan which `in_review` items need an audit refresh — read-only.
 *
 * Classifies each item as:
 *   - `fresh`     — a passing, non-stale audit (nothing to do);
 *   - `toRefresh` — missing / stale / transient audit (a re-audit may fix it);
 *   - `failing`   — a fresh genuine "not ready to close" verdict (a re-audit
 *                   will not change it; the work itself needs attention).
 *
 * @param {object} [options]
 * @param {() => Array<object>} [options.getItemsFn] - `in_review` item query;
 *   defaults to {@link getInReviewItems}.
 * @param {(id: string) => string} [options.runAuditShow] - Runs
 *   `wl audit-show <id> --json`; defaults to a live query.
 * @returns {{ toRefresh: Array<{id:string,title:string,kind:string}>, fresh: Array<{id:string,title:string}>, failing: Array<{id:string,title:string,reason:string}>, errors: Array<{id:string,title:string,reason:string}> }}
 */
export function planAuditRefresh(options = {}) {
  const {
    getItemsFn = getInReviewItems,
    runAuditShow = (workItemId) => execSync(
      `wl audit-show ${workItemId} --json`,
      { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
    ),
  } = options;

  const items = getItemsFn();
  const toRefresh = [];
  const fresh = [];
  const failing = [];
  const errors = [];

  for (const item of items) {
    let auditData;
    try {
      auditData = JSON.parse(runAuditShow(item.id));
    } catch (err) {
      errors.push({
        id: item.id,
        title: item.title,
        reason: `Failed to query audit: ${err.stderr?.toString()?.trim() || err.message}`,
      });
      continue;
    }

    const status = getAuditStatus(item, auditData);
    const isMissing = status.isBlocking && status.reason === 'No audit found';
    if (isMissing || status.transient || status.stale) {
      const kind = isMissing ? 'missing' : (status.stale ? 'stale' : 'transient');
      toRefresh.push({ id: item.id, title: item.title, kind });
    } else if (status.isBlocking) {
      failing.push({ id: item.id, title: item.title, reason: status.reason });
    } else {
      fresh.push({ id: item.id, title: item.title });
    }
  }

  return { toRefresh, fresh, failing, errors };
}

/**
 * Refresh the audits that need it — bounded by a `RemediationBudget`.
 *
 * In `dryRun` mode the plan is returned without invoking the audit runner.
 * Otherwise each `toRefresh` item is re-audited (while the budget allows) and
 * the outcome is reported per item. Never mutates the worklog directly — the
 * audit runner persists its own results.
 *
 * @param {object} [options]
 * @param {boolean} [options.dryRun=false] - Plan only; no runner invocations.
 * @param {number} [options.backlogThreshold] - Backlog size above which the
 *   refresh short-circuits with a remediation plan instead of spending its
 *   budget (defaults to env, then {@link DEFAULT_BACKLOG_THRESHOLD}).
 * @param {number} [options.perItemTimeoutMs] - Per-item effort estimate input.
 * @param {() => Array<object>} [options.getItemsFn] - Item query.
 * @param {(id: string) => string} [options.runAuditShow] - Audit-show boundary.
 * @param {(runnerPath: string, id: string) => string} [options.runAuditCommand] -
 *   Audit runner boundary; defaults to a live, timeout-bounded invocation.
 * @param {() => string} [options.resolveAuditRunnerFn] - Resolves the runner path.
 * @param {() => import('./audit-remediation.js').RemediationBudget} [options.createRemediationBudgetFn] -
 *   Bounded-remediation budget factory.
 * @param {(workItemId: string) => { fresh: boolean, reason: string, hasFingerprint: boolean, auditedAt: string|null }} [options.queryContentFreshnessFn] -
 *   Read-only content-freshness probe consumed by the shared remediation path
 *   (`attemptAuditRemediation`); defaults to `queryContentFreshness`.
 *   Injectable for hermetic tests.
 * @returns {Promise<{
 *   dryRun: boolean,
 *   plan: object,
 *   backlog: ReturnType<typeof assessRefreshBacklog>,
 *   shortCircuited: boolean,
 *   refreshed: Array<{id:string,title:string,kind:string}>,
 *   stillFailing: Array<{id:string,title:string,kind:string,reason:string}>,
 *   skipped: Array<{id:string,title:string,kind:string}>,
 *   hasRemaining: boolean,
 *   message: string
 * }>}
 */
export async function refreshAudits(options = {}) {
  const {
    dryRun = false,
    backlogThreshold,
    perItemTimeoutMs,
    getItemsFn = getInReviewItems,
    runAuditShow = (workItemId) => execSync(
      `wl audit-show ${workItemId} --json`,
      { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
    ),
    // The ship-triggered marker suppresses the producer-review flag only
    // for a passing re-audit of unchanged work — a 'No' verdict still demotes
    // and flags in the runner, which is the single decision authority
    // (SA-0MWJ8WGQD0073MG1 AC2, SA-0MWJCDX79003103I).
    runAuditCommand = (runnerPath, workItemId, timeoutMs) => execSync(
      `python3 "${runnerPath}" issue ${workItemId} --strict --ship-triggered`,
      // Per-item timeout, clamped to the remaining budget by the caller
      // (WL-0MW32YZP7005LZ5B).
      { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'], timeout: timeoutMs ?? resolveRemediationTimeoutMs() },
    ),
    resolveAuditRunnerFn = resolveAuditRunner,
    createRemediationBudgetFn = () => new RemediationBudget(),
    queryContentFreshnessFn = queryContentFreshness,
  } = options;

  const plan = planAuditRefresh({ getItemsFn, runAuditShow });
  const backlog = assessRefreshBacklog({ plan, threshold: backlogThreshold, perItemTimeoutMs });
  const refreshed = [];
  const stillFailing = [];
  const skipped = [];

  // Backlog-aware short-circuit: a backlog larger than the bounded budget can
  // clear would only be partially drained ("skipped (budget)"), so refuse to
  // spend the budget and hand the operator the real drain plan instead
  // (SA-0MY1K56MQ0051UIH AC1). `--dry-run` is unaffected — it already reports
  // the plan without invoking the runner, and now says whether a real run would
  // short-circuit.
  if (!dryRun && backlog.exceedsThreshold) {
    return {
      dryRun: false,
      plan,
      backlog,
      shortCircuited: true,
      refreshed,
      stillFailing,
      skipped: plan.toRefresh,
      hasRemaining: true,
      message: renderRemediationPlan(backlog),
    };
  }

  if (dryRun) {
    const planned = plan.toRefresh.map((i) => `${i.title} (${i.id}, ${i.kind})`);
    const lines = [
      `Pre-flight audit refresh (dry-run): ${plan.toRefresh.length} item(s) would be refreshed, `
        + `${plan.fresh.length} already fresh, ${plan.failing.length} failing.`,
    ];
    if (planned.length > 0) {
      lines.push('', 'Would refresh:');
      planned.forEach((p) => lines.push(`  - ${p}`));
    }
    if (plan.failing.length > 0) {
      lines.push('', 'Genuine failing verdicts (a re-audit will not fix these):');
      plan.failing.forEach((i) => lines.push(`  - ${i.title} (${i.id})`));
    }
    if (backlog.exceedsThreshold) {
      lines.push(
        '',
        `A real run would short-circuit at ${backlog.backlogSize} item(s) `
          + `(threshold ${backlog.threshold}) and spend no budget:`,
        renderRemediationPlan(backlog),
      );
    }
    return {
      dryRun: true,
      plan,
      backlog,
      shortCircuited: false,
      refreshed,
      stillFailing,
      skipped: plan.toRefresh,
      hasRemaining: plan.toRefresh.length > 0 || plan.failing.length > 0,
      message: lines.join('\n'),
    };
  }

  const budget = createRemediationBudgetFn();
  for (const item of plan.toRefresh) {
    if (!budget.canAttempt()) {
      skipped.push(item);
      continue;
    }
    console.log(`Pre-flight audit refresh: re-auditing ${item.title} (${item.id}, ${item.kind})...`);
    // Per-attempt timeout clamped to the remaining budget
    // (WL-0MW32YZP7005LZ5B).
    const remediation = await attemptAuditRemediation(item, {
      runAuditShow,
      runAuditCommand: (runnerPath, id) => runAuditCommand(
        runnerPath,
        id,
        budget.clampedTimeoutMs(resolveRemediationTimeoutMs()),
      ),
      resolveAuditRunnerFn,
      // Shared post-remediation resolution (SA-0MVTU22MB0057T2L): a
      // passing-but-time-stale audit is resolved by content freshness in the
      // shared path, never duplicated here.
      queryContentFreshnessFn,
    });
    budget.record();
    if (remediation.status === 'passing') {
      refreshed.push(item);
    } else {
      stillFailing.push({ ...item, reason: remediation.reason });
    }
  }

  const hasRemaining = stillFailing.length > 0 || skipped.length > 0 || plan.failing.length > 0;
  const lines = [
    `Pre-flight audit refresh complete: ${refreshed.length} refreshed, `
      + `${stillFailing.length} still failing, ${skipped.length} skipped (budget), `
      + `${plan.failing.length} genuine failing verdict(s), ${plan.errors.length} query error(s).`,
  ];
  if (stillFailing.length > 0 || skipped.length > 0) {
    lines.push('', `Remaining items need attention. ${OFFLINE_AUDIT_REFRESH_HINT}`);
    [...stillFailing, ...skipped].forEach((i) => lines.push(`  - ${i.title} (${i.id}, ${i.kind})`));
  }
  if (plan.failing.length > 0) {
    lines.push('', 'Genuine failing verdicts (fix the work, then re-audit):');
    plan.failing.forEach((i) => lines.push(`  - ${i.title} (${i.id})`));
  }

  return {
    dryRun: false,
    plan,
    backlog,
    shortCircuited: false,
    refreshed,
    stillFailing,
    skipped,
    hasRemaining,
    message: lines.join('\n'),
  };
}

/**
 * CLI entry for the `--refresh-audits` pre-flight action.
 *
 * Prints the plan/refresh report (or the remediation plan when the backlog
 * short-circuits) and returns a process exit code: 0 when nothing remains,
 * **12** when items still need attention — including a short-circuited backlog,
 * which is never reported as cleared.
 *
 * @param {string[]} [cliArgs] - CLI args (reads `--dry-run`).
 * @param {object} [options] - Forwarded to {@link refreshAudits} (injectable
 *   boundaries and the backlog threshold); the CLI passes none.
 * @returns {Promise<number>} Exit code.
 */
export async function runRefreshAuditsAction(cliArgs = [], options = {}) {
  const dryRun = cliArgs.includes('--dry-run');
  console.log('\nPre-flight audit refresh (no release will be performed)...');
  const report = await refreshAudits({ dryRun, ...options });
  console.log(report.message);
  return report.hasRemaining ? 12 : 0;
}
