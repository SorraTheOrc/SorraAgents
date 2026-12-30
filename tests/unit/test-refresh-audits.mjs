/**
 * Unit tests for skill/ship/scripts/refresh-audits.js
 *
 * Covers the ship pre-flight-only audit refresh (SA-0MUOO5VMH005VF69):
 * planning/classification, bounded execution, dry-run no-op, and that the
 * pre-flight path never sets the Code Freeze marker — plus the backlog-aware
 * short-circuit (SA-0MY1K56MQ0051UIH): a backlog beyond the bounded remediation
 * budget refuses to spend it and renders a remediation plan instead.
 *
 * Command boundaries are injected (or `wl` is mocked) so the suite is
 * hermetic — no live worklog/audit-runner mutation.
 */

import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const REPO_ROOT = join(dirname(__filename), '..', '..');
const MODULE_PATH = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'refresh-audits.js');
const REMEDIATION_PATH = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'audit-remediation.js');
const RUN_RELEASE_PATH = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'run-release.js');

const ITEM_BASE = (id, updatedAt) => ({
  id,
  title: `Item ${id}`,
  needsProducerReview: false,
  parentId: null,
  updatedAt,
});

// Audit payloads for classification.
const PASSING = { audit: { readyToClose: true, auditedAt: '2026-09-04T09:59:55Z', summary: 'ok' } };
const MISSING = { audit: null };
const STALE = { audit: { readyToClose: true, auditedAt: '2026-09-01T08:00:00Z', summary: 'old' } };
const TRANSIENT = {
  audit: {
    readyToClose: false,
    auditedAt: '2026-09-04T09:59:55Z',
    rawOutput: 'Ready to close: No\n\nDeep analysis timed out — manual review required.',
  },
};
const FAILING = {
  audit: {
    readyToClose: false,
    auditedAt: '2026-09-04T09:59:55Z',
    rawOutput: 'Ready to close: No\n\n2 of 3 acceptance criteria not met.',
  },
};

describe('refresh-audits: planAuditRefresh', () => {
  test('classifies fresh / toRefresh / failing', async () => {
    const mod = await import(MODULE_PATH);
    const items = [
      ITEM_BASE('SA-FRESH', '2026-09-04T10:00:00Z'),
      ITEM_BASE('SA-MISSING', '2026-09-04T10:00:00Z'),
      ITEM_BASE('SA-STALE', '2026-09-04T10:00:00Z'),
      ITEM_BASE('SA-TRANSIENT', '2026-09-04T10:00:00Z'),
      ITEM_BASE('SA-FAILING', '2026-09-04T10:00:00Z'),
    ];
    const audits = {
      'SA-FRESH': PASSING,
      'SA-MISSING': MISSING,
      'SA-STALE': STALE,
      'SA-TRANSIENT': TRANSIENT,
      'SA-FAILING': FAILING,
    };
    const plan = mod.planAuditRefresh({
      getItemsFn: () => items,
      runAuditShow: (id) => JSON.stringify(audits[id]),
    });

    assert.deepEqual(plan.fresh.map((i) => i.id), ['SA-FRESH']);
    assert.deepEqual(plan.failing.map((i) => i.id), ['SA-FAILING']);
    assert.deepEqual(
      plan.toRefresh.map((i) => [i.id, i.kind]).sort(),
      [['SA-MISSING', 'missing'], ['SA-STALE', 'stale'], ['SA-TRANSIENT', 'transient']],
    );
    assert.deepEqual(plan.errors, []);
  });

  test('records a query failure as an error, not a refresh', async () => {
    const mod = await import(MODULE_PATH);
    const plan = mod.planAuditRefresh({
      getItemsFn: () => [ITEM_BASE('SA-ERR', '2026-09-04T10:00:00Z')],
      runAuditShow: () => { const e = new Error('wl failed'); e.stderr = Buffer.from('boom'); throw e; },
    });
    assert.equal(plan.toRefresh.length, 0);
    assert.equal(plan.errors.length, 1);
    assert.match(plan.errors[0].reason, /boom/);
  });
});

describe('refresh-audits: refreshAudits', () => {
  test('re-audits a missing item and reports it refreshed', async () => {
    const mod = await import(MODULE_PATH);
    let runnerCalls = 0;
    let shows = 0;
    const report = await mod.refreshAudits({
      getItemsFn: () => [ITEM_BASE('SA-M', '2026-09-04T10:00:00Z')],
      runAuditShow: () => {
        shows += 1;
        return JSON.stringify(shows === 1 ? MISSING : PASSING);
      },
      runAuditCommand: () => { runnerCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
    });
    assert.equal(runnerCalls, 1);
    assert.deepEqual(report.refreshed.map((i) => i.id), ['SA-M']);
    assert.equal(report.hasRemaining, false);
  });

  test('reports still-failing items and surfaces offline guidance', async () => {
    const mod = await import(MODULE_PATH);
    const report = await mod.refreshAudits({
      getItemsFn: () => [ITEM_BASE('SA-M', '2026-09-04T10:00:00Z')],
      runAuditShow: () => JSON.stringify(MISSING),
      runAuditCommand: () => 'ok',
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
    });
    assert.equal(report.hasRemaining, true);
    assert.deepEqual(report.stillFailing.map((i) => i.id), ['SA-M']);
    assert.match(report.message, /audit_runner\.py batch/);
  });

  test('dry-run performs no runner call and no mutation', async () => {
    const mod = await import(MODULE_PATH);
    let runnerCalls = 0;
    const report = await mod.refreshAudits({
      dryRun: true,
      getItemsFn: () => [ITEM_BASE('SA-M', '2026-09-04T10:00:00Z')],
      runAuditShow: () => JSON.stringify(MISSING),
      runAuditCommand: () => { runnerCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
    });
    assert.equal(runnerCalls, 0, 'dry-run must not invoke the audit runner');
    assert.equal(report.dryRun, true);
    assert.deepEqual(report.skipped.map((i) => i.id), ['SA-M']);
    assert.match(report.message, /dry-run/i);
  });

  test('respects the remediation budget (skips beyond the cap)', async () => {
    const mod = await import(MODULE_PATH);
    const budgetMod = await import(REMEDIATION_PATH);
    let runnerCalls = 0;
    const callCounts = {};
    const items = [
      ITEM_BASE('SA-1', '2026-09-04T10:00:00Z'),
      ITEM_BASE('SA-2', '2026-09-04T10:00:00Z'),
    ];
    const report = await mod.refreshAudits({
      getItemsFn: () => items,
      runAuditShow: (id) => {
        callCounts[id] = (callCounts[id] || 0) + 1;
        // SA-1: missing on the plan pass, passing on the re-check. SA-2: missing.
        if (id === 'SA-1') {
          return JSON.stringify(callCounts[id] === 1 ? MISSING : PASSING);
        }
        return JSON.stringify(MISSING);
      },
      runAuditCommand: () => { runnerCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      createRemediationBudgetFn: () => new budgetMod.RemediationBudget({ maxItems: 1, budgetMs: 1_000_000 }),
    });
    assert.equal(runnerCalls, 1, 'only the funded attempt runs');
    assert.equal(report.skipped.length, 1);
    assert.equal(report.hasRemaining, true);
  });
});

describe('refresh-audits: backlog-aware planning (SA-0MY1K56MQ0051UIH)', () => {
  /** A plan whose backlog is `missing` × `missingCount`, `stale` × `staleCount`. */
  function backlogPlan({ missingCount = 0, staleCount = 0, failing = [] } = {}) {
    const toRefresh = [
      ...Array.from({ length: missingCount }, (_, n) => ({ id: `SA-M${n}`, title: `M${n}`, kind: 'missing' })),
      ...Array.from({ length: staleCount }, (_, n) => ({ id: `SA-S${n}`, title: `S${n}`, kind: 'stale' })),
    ];
    return { toRefresh, fresh: [], failing, errors: [] };
  }

  test('resolveBacklogThreshold defaults to the remediation item cap and honours the env override', async () => {
    const mod = await import(MODULE_PATH);
    const budgetMod = await import(REMEDIATION_PATH);
    assert.equal(mod.DEFAULT_BACKLOG_THRESHOLD, budgetMod.DEFAULT_REMEDIATION_MAX_ITEMS);
    assert.equal(mod.resolveBacklogThreshold({}), mod.DEFAULT_BACKLOG_THRESHOLD);
    // An unset/invalid value must never break a release.
    assert.equal(mod.resolveBacklogThreshold({ [mod.BACKLOG_THRESHOLD_ENV]: '' }), mod.DEFAULT_BACKLOG_THRESHOLD);
    assert.equal(
      mod.resolveBacklogThreshold({ [mod.BACKLOG_THRESHOLD_ENV]: 'not-a-number' }),
      mod.DEFAULT_BACKLOG_THRESHOLD,
    );
    assert.equal(
      mod.resolveBacklogThreshold({ [mod.BACKLOG_THRESHOLD_ENV]: '0' }),
      mod.DEFAULT_BACKLOG_THRESHOLD,
    );
    assert.equal(
      mod.resolveBacklogThreshold({ [mod.BACKLOG_THRESHOLD_ENV]: '12' }),
      12,
    );
  });

  test('assessRefreshBacklog counts by kind and estimates the total effort', async () => {
    const mod = await import(MODULE_PATH);
    const assessment = mod.assessRefreshBacklog({
      plan: backlogPlan({ missingCount: 4, staleCount: 2, failing: [{ id: 'SA-F', title: 'F' }] }),
      threshold: 5,
      perItemTimeoutMs: 1_740_000, // 29 min per item
    });
    assert.equal(assessment.backlogSize, 6);
    assert.equal(assessment.threshold, 5);
    assert.equal(assessment.exceedsThreshold, true);
    assert.deepEqual(assessment.counts, {
      missing: 4, stale: 2, transient: 0, other: 0, failing: 1, errors: 0,
    });
    assert.equal(assessment.perItemMinutes, 29);
    assert.equal(assessment.totalMinutes, 6 * 29);
    assert.equal(assessment.totalHours, Math.round((174 / 60) * 100) / 100);

    // Within budget → no short-circuit.
    const within = mod.assessRefreshBacklog({
      plan: backlogPlan({ missingCount: 3 }),
      threshold: 5,
      perItemTimeoutMs: 1_740_000,
    });
    assert.equal(within.exceedsThreshold, false);
  });

  test('a large backlog short-circuits without spending the remediation budget', async () => {
    const mod = await import(MODULE_PATH);
    let runnerCalls = 0;
    const report = await mod.refreshAudits({
      getItemsFn: () => Array.from({ length: 51 }, (_, n) => ITEM_BASE(`SA-B${n}`, '2026-09-04T10:00:00Z')),
      runAuditShow: () => JSON.stringify(MISSING),
      runAuditCommand: () => { runnerCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      backlogThreshold: 5,
    });
    assert.equal(runnerCalls, 0, 'a short-circuited backlog must not invoke the audit runner');
    assert.equal(report.shortCircuited, true);
    assert.equal(report.refreshed.length, 0);
    assert.equal(report.stillFailing.length, 0);
    assert.equal(report.skipped.length, 51, 'the whole backlog is reported as not started');
    assert.equal(report.hasRemaining, true, 'a short-circuit is never a cleared backlog');
    assert.equal(report.backlog.exceedsThreshold, true);
    assert.match(report.message, /exceeds what the bounded remediation budget can clear/);
  });

  test('a backlog within budget still refreshes as today', async () => {
    const mod = await import(MODULE_PATH);
    const calls = {};
    let runnerCalls = 0;
    const report = await mod.refreshAudits({
      getItemsFn: () => [
        ITEM_BASE('SA-A', '2026-09-04T10:00:00Z'),
        ITEM_BASE('SA-B', '2026-09-04T10:00:00Z'),
      ],
      runAuditShow: (id) => {
        calls[id] = (calls[id] || 0) + 1;
        // First read: missing (needs refresh); after the re-audit: passing.
        return JSON.stringify(calls[id] === 1 ? MISSING : PASSING);
      },
      runAuditCommand: () => { runnerCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      backlogThreshold: 5,
    });
    assert.equal(report.shortCircuited, false);
    assert.equal(report.dryRun, false);
    assert.equal(runnerCalls, 2, 'both in-budget items are re-audited');
    assert.deepEqual(report.refreshed.map((i) => i.id), ['SA-A', 'SA-B']);
    assert.equal(report.hasRemaining, false);
  });

  test('dry-run reports the plan and the short-circuit it would take, invoking no runner', async () => {
    const mod = await import(MODULE_PATH);
    let runnerCalls = 0;
    const report = await mod.refreshAudits({
      dryRun: true,
      getItemsFn: () => Array.from({ length: 9 }, (_, n) => ITEM_BASE(`SA-D${n}`, '2026-09-04T10:00:00Z')),
      runAuditShow: () => JSON.stringify(MISSING),
      runAuditCommand: () => { runnerCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      backlogThreshold: 5,
    });
    assert.equal(runnerCalls, 0, 'dry-run must not invoke the audit runner');
    assert.equal(report.dryRun, true);
    assert.equal(report.shortCircuited, false, 'dry-run plans; it does not act');
    assert.match(report.message, /dry-run/i);
    assert.match(report.message, /would short-circuit/);
    assert.match(report.message, /audit_runner\.py batch --strict/);
  });

  test('the rendered plan carries the counts, the effort estimate and the drain commands', async () => {
    const mod = await import(MODULE_PATH);
    const assessment = mod.assessRefreshBacklog({
      plan: backlogPlan({ missingCount: 40, staleCount: 6, failing: [{ id: 'SA-F', title: 'F' }] }),
      threshold: 5,
      perItemTimeoutMs: 1_740_000,
    });
    const plan = mod.renderRemediationPlan(assessment);
    assert.match(plan, /Backlog: 46 item\(s\) need a re-audit \(threshold: 5\)/);
    assert.match(plan, /missing: 40/);
    assert.match(plan, /stale: 6/);
    assert.match(plan, /transient: 0/);
    assert.match(plan, /genuine failing verdicts[^\n]*: 1/);
    assert.match(plan, /~29 min per item/);
    assert.match(plan, /~1334 min \(~22\.23 h\) for the whole backlog/);
    assert.match(plan, /audit_runner\.py issue <id> --strict/);
    assert.match(plan, /audit_runner\.py batch --strict/);
    assert.match(plan, /preflight-summary\.js/);
    assert.match(plan, /Pre-release remediation|pre-release remediation/);
    // A surfaced manual command must stay marker-free (independent audit).
    assert.doesNotMatch(plan, /--ship-triggered/);
  });

  test('the CLI action exits 12 for a short-circuited backlog', async () => {
    const mod = await import(MODULE_PATH);
    const savedLog = console.log;
    const messages = [];
    console.log = (...args) => messages.push(args.join(' '));
    const boundaries = {
      getItemsFn: () => Array.from({ length: 4 }, (_, n) => ITEM_BASE(`SA-C${n}`, '2026-09-04T10:00:00Z')),
      runAuditShow: () => JSON.stringify(MISSING),
      runAuditCommand: () => { throw new Error('runner must not be invoked'); },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
    };
    try {
      // Too large for the threshold → plan, exit 12, nothing refreshed.
      const savedThreshold = process.env[mod.BACKLOG_THRESHOLD_ENV];
      process.env[mod.BACKLOG_THRESHOLD_ENV] = '2';
      try {
        const planCode = await mod.runRefreshAuditsAction([], boundaries);
        assert.equal(planCode, 12, 'a short-circuited backlog still needs attention');
      } finally {
        if (savedThreshold === undefined) delete process.env[mod.BACKLOG_THRESHOLD_ENV];
        else process.env[mod.BACKLOG_THRESHOLD_ENV] = savedThreshold;
      }
      assert.ok(
        messages.some((m) => /exceeds what the bounded remediation budget can clear/.test(m)),
        'the remediation plan must be printed',
      );
    } finally {
      console.log = savedLog;
    }
  });
});

describe('refresh-audits: run-release wiring', () => {
  test('--refresh-audits is recognised and an unknown flag fails fast before the freeze', async () => {
    const { parseReleaseArgs, runRelease } = await import(RUN_RELEASE_PATH);
    assert.equal(
      parseReleaseArgs(['--refresh-audits']).flags.refreshAudits,
      true,
      '--refresh-audits must be a recognised wrapper flag',
    );

    // Strict argument parsing runs before the refresh branch and the Code
    // Freeze marker: an unknown flag must not trigger a refresh nor freeze
    // the project (SA-0MV0PZYMI004SUFR).
    const cwd = mkdtempSync(join(tmpdir(), 'refresh-failfast-'));
    const savedCwd = process.cwd();
    try {
      process.chdir(cwd);
      const code = await runRelease(['--refresh-audits', '--nope']);
      assert.notEqual(
        code,
        0,
        'an unknown flag alongside --refresh-audits must exit non-zero',
      );
      assert.equal(
        existsSync(join(cwd, '.worklog', 'code-freeze.json')),
        false,
        'an invalid invocation must not set the Code Freeze marker',
      );
    } finally {
      process.chdir(savedCwd);
      rmSync(cwd, { recursive: true, force: true });
    }
  });

  test('pre-flight refresh does not set the Code Freeze marker', async () => {
    const { runRelease } = await import(RUN_RELEASE_PATH);
    const cwd = mkdtempSync(join(tmpdir(), 'refresh-preflight-'));
    const savedPath = process.env.PATH;
    // Mock `wl` so getInReviewItems() returns no items (nothing to refresh).
    const binDir = mkdtempSync(join(tmpdir(), 'refresh-fakebin-'));
    const payload = join(binDir, 'payload.json');
    writeFileSync(payload, JSON.stringify({ success: true, workItems: [] }));
    writeFileSync(join(binDir, 'wl'), `#!/usr/bin/env bash\ncat "${payload}"\n`, { mode: 0o755 });
    process.env.PATH = `${binDir}:${savedPath}`;
    const savedCwd = process.cwd();
    try {
      process.chdir(cwd);
      const code = await runRelease(['--refresh-audits']);
      assert.equal(code, 0, 'empty backlog → exit 0');
      assert.equal(
        existsSync(join(cwd, '.worklog', 'code-freeze.json')),
        false,
        'pre-flight must not create the Code Freeze marker',
      );
    } finally {
      process.chdir(savedCwd);
      process.env.PATH = savedPath;
      rmSync(cwd, { recursive: true, force: true });
      rmSync(binDir, { recursive: true, force: true });
    }
  });
});
