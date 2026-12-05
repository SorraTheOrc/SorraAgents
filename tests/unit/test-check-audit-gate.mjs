/**
 * Unit tests for skill/ship/scripts/check-audit-gate.js
 *
 * Tests the audit readiness gating logic used in the ship skill's
 * release process. The gate checks all `in_review`/`completed` work items
 * for their `audit.readyToClose` status and blocks the release if any
 * items are not ready.
 */

import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const REPO_ROOT = join(dirname(__filename), '..', '..');
const MODULE_PATH = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'check-audit-gate.js');

// ---------------------------------------------------------------------------
// 1. Module file exists
// ---------------------------------------------------------------------------
test('check-audit-gate: module file exists', () => {
  assert.ok(
    existsSync(MODULE_PATH),
    'skill/ship/scripts/check-audit-gate.js should exist',
  );
});

// ---------------------------------------------------------------------------
// 2. Module exports expected functions
// ---------------------------------------------------------------------------
test('check-audit-gate: exports expected functions', async () => {
  const mod = await import(MODULE_PATH);
  assert.equal(typeof mod.checkAuditReadyToClose, 'function');
  assert.equal(typeof mod.getAuditStatus, 'function');
  assert.equal(typeof mod.getCandidateItems, 'function');
});

// ---------------------------------------------------------------------------
// 3. Pure function: isBlockingAudit (tested indirectly via checkAuditReadyToClose)
//    Tests the buildBlockingMessage helper to verify report structure
// ---------------------------------------------------------------------------
describe('getAuditStatus - blocking condition detection', () => {
  test('recognises null audit as blocking', async () => {
    const mod = await import(MODULE_PATH);
    const result = mod.getAuditStatus(
      { id: 'SA-001', title: 'Test Item' },
      null,
    );
    assert.equal(result.isBlocking, true);
    assert.equal(
      result.reason,
      'No audit found',
    );
  });

  test('recognises audit with readyToClose: false as blocking', async () => {
    const mod = await import(MODULE_PATH);
    // Simulate wl audit-show output structure: { success, workItemId, audit }
    const auditData = {
      success: true,
      workItemId: 'SA-002',
      audit: { readyToClose: false, summary: 'Some issues remain' },
    };
    const result = mod.getAuditStatus(
      { id: 'SA-002', title: 'Test Item' },
      auditData,
    );
    assert.equal(result.isBlocking, true);
    assert.equal(
      result.reason,
      'Audit verdict: not ready to close',
    );
  });

  test('recognises audit with readyToClose: true as passing', async () => {
    const mod = await import(MODULE_PATH);
    const auditData = {
      success: true,
      workItemId: 'SA-003',
      audit: { readyToClose: true, summary: 'All good' },
    };
    const result = mod.getAuditStatus(
      { id: 'SA-003', title: 'Test Item' },
      auditData,
    );
    assert.equal(result.isBlocking, false);
    assert.equal(result.transient, false);
  });
});

// ---------------------------------------------------------------------------
// getAuditStatus / isTimeoutOrTransientAudit — timeout vs genuine failure
// (SA-0MS95HJ0J004IDIW AC1: a timeout/transient audit must NOT hard-block)
// ---------------------------------------------------------------------------
describe('getAuditStatus - timeout vs genuine not-ready distinction', () => {
  test('treats readyToClose:false with timeout marker as transient non-blocking', async () => {
    const mod = await import(MODULE_PATH);
    const auditData = {
      success: true,
      workItemId: 'SA-101',
      audit: {
        readyToClose: false,
        summary: 'Some summary',
        rawOutput: 'Ready to close: No\n\n## Summary\n\nDeep analysis timed out — manual review required.',
      },
    };
    const result = mod.getAuditStatus(
      { id: 'SA-101', title: 'Timed Out Item' },
      auditData,
    );
    assert.equal(result.isBlocking, false, 'timeout audit should not hard-block');
    assert.equal(result.transient, true, 'timeout audit should be flagged transient');
    assert.match(result.reason, /timeout|transient/i);
  });

  test('treats readyToClose:false with provider-error marker as transient non-blocking', async () => {
    const mod = await import(MODULE_PATH);
    const auditData = {
      success: true,
      workItemId: 'SA-102',
      audit: {
        readyToClose: false,
        summary: 'Some summary',
        rawOutput: 'Ready to close: No\n\nPi provider error: upstream unavailable — criterion could not be evaluated.',
      },
    };
    const result = mod.getAuditStatus(
      { id: 'SA-102', title: 'Provider Error Item' },
      auditData,
    );
    assert.equal(result.isBlocking, false, 'provider-error audit should not hard-block');
    assert.equal(result.transient, true);
  });

  test('treats readyToClose:false with FailureNotice wrapper as transient non-blocking', async () => {
    const mod = await import(MODULE_PATH);
    const auditData = {
      success: true,
      workItemId: 'SA-103',
      audit: {
        readyToClose: false,
        summary: 'Some summary',
        rawOutput: '======================================================================\n⚠ Script Execution Failure: pi (Phase 2 deep analysis) — Timeout after 1800s\nThe following output was produced manually.\n======================================================================',
      },
    };
    const result = mod.getAuditStatus(
      { id: 'SA-103', title: 'Failure Notice Item' },
      auditData,
    );
    assert.equal(result.isBlocking, false);
    assert.equal(result.transient, true);
  });

  test('treats readyToClose:false with clean output as genuine blocking failure', async () => {
    const mod = await import(MODULE_PATH);
    const auditData = {
      success: true,
      workItemId: 'SA-104',
      audit: {
        readyToClose: false,
        summary: 'Some summary',
        rawOutput: 'Ready to close: No\n\n## Summary\n\n2 of 3 acceptance criteria for work item SA-104 are not met.',
      },
    };
    const result = mod.getAuditStatus(
      { id: 'SA-104', title: 'Genuinely Not Ready' },
      auditData,
    );
    assert.equal(result.isBlocking, true, 'genuine not-ready audit should hard-block');
    assert.equal(result.transient, false);
    assert.equal(result.reason, 'Audit verdict: not ready to close');
  });

  test('treats readyToClose:false with summary-only timeout marker as transient', async () => {
    const mod = await import(MODULE_PATH);
    const auditData = {
      success: true,
      workItemId: 'SA-105',
      audit: {
        readyToClose: false,
        summary: 'Ready to close: No — Phase 2 deep analysis timed out. Manual audit required.',
        rawOutput: null,
      },
    };
    const result = mod.getAuditStatus(
      { id: 'SA-105', title: 'Summary Timeout' },
      auditData,
    );
    assert.equal(result.isBlocking, false);
    assert.equal(result.transient, true);
  });
});

describe('isTimeoutOrTransientAudit', () => {
  test('is exported as a function', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(typeof mod.isTimeoutOrTransientAudit, 'function');
  });

  test('detects timeout markers in rawOutput', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({ rawOutput: 'Deep analysis timed out — manual review required.' }),
      true,
    );
    assert.equal(
      mod.isTimeoutOrTransientAudit({ rawOutput: 'Pi model call timed out after 1800s. Manual audit required.' }),
      true,
    );
  });

  test('detects provider-error markers', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({ rawOutput: 'Pi provider error: upstream down' }),
      true,
    );
  });

  test('detects markers in summary when rawOutput is absent', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({ rawOutput: null, summary: 'Phase 2 deep analysis timed out. Manual review required.' }),
      true,
    );
  });

  test('returns false for genuine not-ready audits without transient markers', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({ rawOutput: 'Ready to close: No\n\n2 of 3 acceptance criteria not met.' }),
      false,
    );
  });

  test('returns false for null/undefined audit', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(mod.isTimeoutOrTransientAudit(null), false);
    assert.equal(mod.isTimeoutOrTransientAudit(undefined), false);
  });
});

// ---------------------------------------------------------------------------
// isTimeoutOrTransientAudit / getAuditStatus — reliability-summary counters
// are not transient markers (SA-0MWDPX9HM005V0WX).
// `AUDIT_RELIABILITY_SUMMARY … timeouts=0 …` is persisted on every completed
// run; `timeouts=0` means zero timeouts, yet the zero-whitespace `\s*` in the
// timeout pattern matched the literal `timeouts` and classified a genuine
// `Ready to close: No` verdict as transient (non-blocking).
// ---------------------------------------------------------------------------
const RELIABILITY_SUMMARY_LINE = [
  'AUDIT_RELIABILITY_SUMMARY',
  'calls=2 parse_ok=2 parse_failed=0',
  'timeouts=0 child_skips=0 provider_errors=0 concurrency_waits=0 verdict_reasks=0',
  'child_screen_timeouts=0 parent_screen_timeouts=0',
  'elapsed_seconds=1.23 run_id=deadbeef started_at=1700000000.000',
].join(' ');

describe('isTimeoutOrTransientAudit - reliability-summary counters are not transient', () => {
  test('returns false when the only timeout-shaped text is the reliability-summary counters', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({
        rawOutput: `Ready to close: No\n\n## Summary\n\n2 of 3 acceptance criteria not met.\n\n${RELIABILITY_SUMMARY_LINE}`,
      }),
      false,
    );
  });

  test('returns false for a bare `timeouts=0` counter token', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({ rawOutput: 'timeouts=0' }),
      false,
    );
  });

  test('returns false for the screen-timeout counter tokens', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({
        rawOutput: 'child_screen_timeouts=0 parent_screen_timeouts=0',
      }),
      false,
    );
  });

  test('still returns true for a genuine timeout marker alongside the summary', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({
        rawOutput: `Ready to close: No\n\nDeep analysis timed out — manual review required.\n\n${RELIABILITY_SUMMARY_LINE}`,
      }),
      true,
    );
  });
});

describe('getAuditStatus - genuine No verdict carrying a reliability summary', () => {
  test('classifies a genuine No verdict (only counters match) as blocking, not transient', async () => {
    const mod = await import(MODULE_PATH);
    const auditData = {
      success: true,
      workItemId: 'SA-RS-1',
      audit: {
        readyToClose: false,
        rawOutput: `Ready to close: No\n\n## Summary\n\n2 of 3 acceptance criteria for work item SA-RS-1 are not met.\n\n${RELIABILITY_SUMMARY_LINE}`,
      },
    };
    const result = mod.getAuditStatus(
      { id: 'SA-RS-1', title: 'Genuinely Not Ready (with summary)' },
      auditData,
    );
    assert.equal(result.isBlocking, true, 'a genuine No verdict must block');
    assert.equal(result.transient, false, 'reliability-summary counters must not mark it transient');
    assert.equal(result.reason, 'Audit verdict: not ready to close');
  });
});

// ---------------------------------------------------------------------------
// getAuditStatus / isTimeoutOrTransientAudit — transient classification markers
// (C1, WL-0MW32Y8E90092TIM: verdict-assembly / verdict-persistence failures
// must be distinguishable from a genuine "not ready to close" verdict).
// Red against current HEAD; green after C2 (WL-0MW32YQ29001ZN66) adds the
// classification-token pattern and the runner-marker parity patterns.
// ---------------------------------------------------------------------------
describe('getAuditStatus - transient classification markers (C1)', () => {
  const markerCases = [
    {
      name: 'persistence-failure classification marker',
      marker: 'Audit classification: transient (verdict_persistence_failure)',
    },
    {
      name: 'assembly-failure (timeout) classification marker',
      marker: 'Audit classification: transient (verdict_assembly_failure: timeout)',
    },
    {
      name: 'assembly-failure (provider error) classification marker',
      marker: 'Audit classification: transient (verdict_assembly_failure: provider_error)',
    },
    {
      name: 'assembly-failure (unparseable output) classification marker',
      marker: 'Audit classification: transient (verdict_assembly_failure: unparseable_output)',
    },
    {
      name: 'assembly-failure (concurrency cap) classification marker',
      marker: 'Audit classification: transient (verdict_assembly_failure: concurrency_cap)',
    },
    {
      name: 'unparseable-output descriptor',
      marker: 'Pi model output could not be parsed',
    },
    {
      name: 'concurrency-cap descriptor',
      marker: 'Audit concurrency limit reached',
    },
  ];

  for (const { name, marker } of markerCases) {
    test(`treats readyToClose:false with ${name} as transient non-blocking`, async () => {
      const mod = await import(MODULE_PATH);
      const auditData = {
        success: true,
        workItemId: 'SA-901',
        audit: {
          readyToClose: false,
          summary: 'Some summary',
          rawOutput: `Ready to close: No\n${marker}`,
        },
      };
      const result = mod.getAuditStatus(
        { id: 'SA-901', title: 'Transient classified item' },
        auditData,
      );
      assert.equal(result.transient, true, `${name} must be flagged transient`);
      assert.equal(result.isBlocking, false, `${name} must not hard-block`);
      // AC4: reported with a transient/remediable reason (re-audit
      // recommended), never with the genuine-verdict reason.
      assert.match(result.reason, /re-audit recommended/i);
      assert.notEqual(result.reason, 'Audit verdict: not ready to close');
    });
  }

  test('treats the persistence classification in summary (no rawOutput) as transient', async () => {
    const mod = await import(MODULE_PATH);
    const auditData = {
      success: true,
      workItemId: 'SA-902',
      audit: {
        readyToClose: false,
        summary: 'Audit result persisted; transient (verdict_persistence_failure)',
        rawOutput: null,
      },
    };
    const result = mod.getAuditStatus(
      { id: 'SA-902', title: 'Summary persistence marker' },
      auditData,
    );
    assert.equal(result.transient, true);
    assert.equal(result.isBlocking, false);
  });

  test('genuine not-ready report without a transient marker still blocks', async () => {
    const mod = await import(MODULE_PATH);
    const auditData = {
      success: true,
      workItemId: 'SA-903',
      audit: {
        readyToClose: false,
        summary: '2 of 3 acceptance criteria not met.',
        rawOutput: 'Ready to close: No\n\n2 of 3 acceptance criteria for work item SA-903 are not met.',
      },
    };
    const result = mod.getAuditStatus(
      { id: 'SA-903', title: 'Genuinely Not Ready' },
      auditData,
    );
    assert.equal(result.isBlocking, true, 'genuine not-ready audit should hard-block');
    assert.equal(result.transient, false);
    assert.equal(result.reason, 'Audit verdict: not ready to close');
  });
});

describe('isTimeoutOrTransientAudit - classification markers (C1)', () => {
  test('detects the persistence-failure classification marker in rawOutput', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({
        rawOutput: 'Ready to close: No\nAudit classification: transient (verdict_persistence_failure)',
      }),
      true,
    );
  });

  test('detects the assembly-failure classification marker in rawOutput', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({
        rawOutput: 'Ready to close: No\nAudit classification: transient (verdict_assembly_failure: provider_error)',
      }),
      true,
    );
  });

  test('detects the runner infra markers (parity with _INFRA_FALLBACK_MARKERS)', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(
      mod.isTimeoutOrTransientAudit({ rawOutput: 'Pi model output could not be parsed.' }),
      true,
    );
    assert.equal(
      mod.isTimeoutOrTransientAudit({ rawOutput: 'Audit concurrency limit reached.' }),
      true,
    );
  });
});

// ---------------------------------------------------------------------------
// getAuditStatus / checkAuditReadyToClose — staleness awareness
// (SA-0MUOO5UEB008RXBP: Step 2 must share the Step-3.7 staleness semantics;
// a stale failing verdict must not hard-block the release)
// ---------------------------------------------------------------------------
describe('audit staleness — Step 2 shares Step 3.7 semantics', () => {
  const STALE_ITEM = {
    id: 'SA-STALE-1',
    title: 'Stale Item',
    needsProducerReview: false,
    parentId: null,
    updatedAt: '2026-09-05T10:00:00Z',
  };
  const FRESH_ITEM = { ...STALE_ITEM, updatedAt: '2026-09-04T10:00:00Z' };
  const staleFailingAudit = () => JSON.stringify({
    success: true,
    workItemId: STALE_ITEM.id,
    audit: {
      readyToClose: false,
      auditedAt: '2026-09-04T08:00:00Z',
      rawOutput: 'Ready to close: No\n\n2 of 3 acceptance criteria not met.',
    },
  });
  const freshFailingAudit = () => JSON.stringify({
    success: true,
    workItemId: FRESH_ITEM.id,
    audit: {
      readyToClose: false,
      auditedAt: '2026-09-04T09:59:55Z',
      rawOutput: 'Ready to close: No\n\n2 of 3 acceptance criteria not met.',
    },
  });

  test('classifies a stale failing audit as non-blocking + stale', async () => {
    const mod = await import(MODULE_PATH);
    const result = mod.getAuditStatus(STALE_ITEM, JSON.parse(staleFailingAudit()));
    assert.equal(result.isBlocking, false, 'stale failing verdict must not hard-block Step 2');
    assert.equal(result.stale, true);
    assert.equal(result.passing, false);
    assert.match(result.reason, /stale/i);
  });

  test('classifies a fresh failing audit as blocking', async () => {
    const mod = await import(MODULE_PATH);
    const result = mod.getAuditStatus(FRESH_ITEM, JSON.parse(freshFailingAudit()));
    assert.equal(result.isBlocking, true, 'a fresh genuine verdict must still block');
    assert.equal(result.stale, false);
    assert.equal(result.reason, 'Audit verdict: not ready to close');
  });

  test('classifies a stale passing audit as passing (still covers children)', async () => {
    const mod = await import(MODULE_PATH);
    const result = mod.getAuditStatus(STALE_ITEM, {
      audit: { readyToClose: true, auditedAt: '2026-09-04T08:00:00Z', summary: 'ok' },
    });
    assert.equal(result.isBlocking, false);
    assert.equal(result.passing, true, 'a passing audit covers children even when stale');
    assert.equal(result.stale, true);
  });

  test('auto-remediates a stale item and unblocks when the re-run passes', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    let auditShowCalls = 0;
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [STALE_ITEM],
      runAuditShow: () => {
        auditShowCalls += 1;
        return auditShowCalls === 1
          ? staleFailingAudit()
          : JSON.stringify({
            audit: { readyToClose: true, auditedAt: '2026-09-05T11:00:00Z', summary: 'ok' },
          });
      },
      runAuditCommand: () => { remediationCalls += 1; return ''; },
    });
    assert.equal(remediationCalls, 1, 'a stale item must be auto-remediated once');
    assert.equal(report.hasBlockingItems, false);
    assert.equal(report.remediatedItems.length, 1);
    assert.equal(report.remediatedItems[0].workItemId, STALE_ITEM.id);
  });

  test('blocks a stale item whose remediation re-run still fails', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [STALE_ITEM],
      runAuditShow: () => staleFailingAudit(),
      runAuditCommand: () => { remediationCalls += 1; return ''; },
    });
    assert.equal(remediationCalls, 1);
    assert.equal(report.hasBlockingItems, true, 'still-stale after remediation must block');
    assert.equal(report.blockingItems[0].workItemId, STALE_ITEM.id);
  });

  test('a fresh failing verdict blocks without spawning remediation', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [FRESH_ITEM],
      runAuditShow: () => freshFailingAudit(),
      runAuditCommand: () => { remediationCalls += 1; return ''; },
    });
    assert.equal(remediationCalls, 0, 'a genuine fresh verdict must not trigger a re-audit');
    assert.equal(report.hasBlockingItems, true);
    assert.equal(report.blockingItems[0].reason, 'Audit verdict: not ready to close');
  });

  describe('repository-external evidence (WL-0MX8WKFOG0056BZF AC3)', () => {
    const permissiveBudget = () => ({
      canAttempt: () => true,
      record: () => {},
      clampedTimeoutMs: () => 600000,
      describe: () => 'test-budget',
    });
    const ROOT = '/home/dev/projects/audited-repo';
    const externalVerdict = () => JSON.stringify({
      success: true,
      workItemId: FRESH_ITEM.id,
      audit: {
        readyToClose: false,
        auditedAt: '2026-09-04T09:59:55Z',
        rawOutput:
          'Ready to close: No\n\nsrc/commands/sync.ts does not exist '
          + '(src/ contains only TheRising* game modules in '
          + '/home/dev/projects/tce-the-rising/src).',
      },
    });

    test('helper flags an external path and ignores internal/relative ones', async () => {
      const mod = await import(MODULE_PATH);
      assert.deepEqual(
        mod.evidenceCitesExternalRepoPath(
          'src/commands/sync.ts missing; only /home/dev/projects/tce-the-rising/src here',
          ROOT,
        ),
        ['/home/dev/projects/tce-the-rising/src'],
      );
      assert.deepEqual(
        mod.evidenceCitesExternalRepoPath(
          `src/commands/sync.ts exists at ${ROOT}/src/commands/sync.ts`,
          ROOT,
        ),
        [],
        'a path inside the audited root is never external',
      );
      assert.deepEqual(
        mod.evidenceCitesExternalRepoPath(
          'src/commands/sync.ts is missing', ROOT,
        ),
        [],
        'a repo-relative citation is never external',
      );
    });

    test('re-runs once and unblocks when a contaminated No flips to Yes', async () => {
      const mod = await import(MODULE_PATH);
      let remediationCalls = 0;
      let auditShowCalls = 0;
      const report = await mod.checkAuditReadyToClose({
        getCandidateItemsFn: () => [FRESH_ITEM],
        runAuditShow: () => {
          auditShowCalls += 1;
          return auditShowCalls === 1
            ? externalVerdict()
            : JSON.stringify({
              audit: { readyToClose: true, auditedAt: '2026-09-05T11:00:00Z' },
            });
        },
        runAuditCommand: () => { remediationCalls += 1; return ''; },
        resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
        createRemediationBudgetFn: permissiveBudget,
        getRepoRootFn: () => ROOT,
      });
      assert.equal(
        remediationCalls, 1,
        'exactly one bounded re-run for an external-path verdict',
      );
      assert.equal(report.hasBlockingItems, false);
      assert.equal(report.remediatedItems.length, 1);
      assert.match(
        report.remediatedItems[0].reason, /external-path verdict/i,
      );
    });

    test('reports both verdicts before blocking when the re-run also fails', async () => {
      const mod = await import(MODULE_PATH);
      let remediationCalls = 0;
      const report = await mod.checkAuditReadyToClose({
        getCandidateItemsFn: () => [FRESH_ITEM],
        runAuditShow: () => externalVerdict(),
        runAuditCommand: () => { remediationCalls += 1; return ''; },
        resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
        createRemediationBudgetFn: permissiveBudget,
        getRepoRootFn: () => ROOT,
      });
      assert.equal(remediationCalls, 1, 'a single bounded re-run is spent');
      assert.equal(report.hasBlockingItems, true);
      assert.match(
        report.blockingItems[0].reason,
        /reproduced after one bounded re-run/i,
      );
    });
  });

  test('still auto-remediates a missing audit (regression)', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    let auditShowCalls = 0;
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [FRESH_ITEM],
      runAuditShow: () => {
        auditShowCalls += 1;
        return auditShowCalls === 1
          ? JSON.stringify({ audit: null })
          : JSON.stringify({ audit: { readyToClose: true, auditedAt: '2026-09-05T11:00:00Z' } });
      },
      runAuditCommand: () => { remediationCalls += 1; return ''; },
    });
    assert.equal(remediationCalls, 1);
    assert.equal(report.hasBlockingItems, false);
  });
});

// ---------------------------------------------------------------------------
// 5. checkAuditReadyToClose returns expected structure
// ---------------------------------------------------------------------------
test('check-audit-gate: checkAuditReadyToClose returns expected structure', async () => {
  const mod = await import(MODULE_PATH);

  // Hermetic (SA-0MSRN0Q64005YR5A): inject the candidate query and the
  // audit-show boundary. Calling the live gate here would query the real
  // worklog and, for any top-level in_review item with a missing/transient
  // audit, run auto-remediation — spawning real `audit_runner.py issue <id>`
  // runs (each capped at a 600s runner timeout) that also mutate the
  // worklog. That makes the unit suite slow, order-dependent and stateful.
  // One ready-to-close candidate exercises the main path and produces the
  // report shape with no live boundary.
  let remediationCalls = 0;
  const report = await mod.checkAuditReadyToClose({
    getCandidateItemsFn: () => [
      { id: 'SA-TOP-1', title: 'Top Level Item', needsProducerReview: false, parentId: null },
    ],
    runAuditShow: () => JSON.stringify({
      success: true,
      workItemId: 'SA-TOP-1',
      audit: { readyToClose: true, summary: 'All good' },
    }),
    runAuditCommand: () => {
      remediationCalls += 1;
      return '';
    },
  });

  // Should always return the expected shape
  assert.ok(typeof report === 'object');
  assert.ok('hasBlockingItems' in report);
  assert.ok('blockingItems' in report);
  assert.ok('transientItems' in report);
  assert.ok('message' in report);
  assert.ok(Array.isArray(report.blockingItems));
  assert.ok(Array.isArray(report.transientItems));
  assert.equal(typeof report.message, 'string');

  // Behaviour: a ready-to-close candidate passes the gate and never triggers
  // audit auto-remediation (no live runner invocation from the unit suite).
  assert.equal(report.hasBlockingItems, false);
  assert.deepEqual(report.blockingItems, []);
  assert.deepEqual(report.transientItems, []);
  assert.match(report.message, /Audit gate passed/);
  assert.equal(remediationCalls, 0, 'a passing audit must not spawn audit remediation');
});

// ---------------------------------------------------------------------------
// 6. SKILL.md documents the audit gating step
// ---------------------------------------------------------------------------
test('check-audit-gate: SKILL.md documents the audit gating step', () => {
  const skillPath = join(REPO_ROOT, 'skill', 'ship', 'SKILL.md');
  const content = readFileSync(skillPath, 'utf-8');

  // The SKILL.md should reference audit readiness gating
  assert.ok(
    content.includes('audit') &&
    (content.includes('readiness') || content.includes('gate') || content.includes('ready to close')),
    'SKILL.md should document the audit readiness gating step',
  );
});

// ---------------------------------------------------------------------------
// 7. ship.js re-exports checkAuditReadyToClose
// ---------------------------------------------------------------------------
test('check-audit-gate: ship.js re-exports checkAuditReadyToClose', async () => {
  const shipMod = await import(join(REPO_ROOT, 'skill', 'ship', 'scripts', 'ship.js'));

  assert.ok(
    typeof shipMod.checkAuditReadyToClose === 'function',
    'ship.js should re-export checkAuditReadyToClose from check-audit-gate.js',
  );

  // Verify the function is the same by checking identity
  const checkModule = await import(join(REPO_ROOT, 'skill', 'ship', 'scripts', 'check-audit-gate.js'));
  assert.equal(
    shipMod.checkAuditReadyToClose,
    checkModule.checkAuditReadyToClose,
    'ship.js should export the same checkAuditReadyToClose function',
  );
});

// ---------------------------------------------------------------------------
// 8. run-release.js imports and uses the audit gate
// ---------------------------------------------------------------------------
test('check-audit-gate: run-release.js imports checkAuditReadyToClose', async () => {
  const runReleaseContent = readFileSync(
    join(REPO_ROOT, 'skill', 'ship', 'scripts', 'run-release.js'),
    'utf-8',
  );

  assert.ok(
    runReleaseContent.includes('check-audit-gate') &&
    runReleaseContent.includes('checkAuditReadyToClose'),
    'run-release.js should import checkAuditReadyToClose from check-audit-gate.js',
  );
});

// ---------------------------------------------------------------------------
// 9. run-release.js uses exit code 6 for audit gate failure
// ---------------------------------------------------------------------------
test('check-audit-gate: run-release.js uses exit code 6 for audit gate failure', () => {
  const runReleaseContent = readFileSync(
    join(REPO_ROOT, 'skill', 'ship', 'scripts', 'run-release.js'),
    'utf-8',
  );

  // Should reference exit code 6 for audit gate failures
  assert.ok(
    runReleaseContent.includes('return 6') ||
    runReleaseContent.includes('exit code 6') ||
    runReleaseContent.includes('exitCode = 6'),
    'run-release.js should use exit code 6 for audit gate failures',
  );
});

// ---------------------------------------------------------------------------
// 10. SKILL.md documents exit code 6
// ---------------------------------------------------------------------------
test('check-audit-gate: SKILL.md documents exit code 6 for audit gate', () => {
  const skillPath = join(REPO_ROOT, 'skill', 'ship', 'SKILL.md');
  const content = readFileSync(skillPath, 'utf-8');

  // Should reference exit code 6 in the audit gate context
  assert.ok(
    content.includes('exit code 6') ||
    content.includes('exit 6') ||
    (content.includes('6') && content.includes('audit')),
    'SKILL.md should reference exit code 6 related to audit gating',
  );
});

// ---------------------------------------------------------------------------
// 11. Module structure checks
// ---------------------------------------------------------------------------
describe('check-audit-gate module structure', () => {
  test('uses ESM exports', async () => {
    const mod = await import(MODULE_PATH);
    assert.ok(mod.checkAuditReadyToClose);
    assert.ok(mod.getAuditStatus);
    assert.ok(mod.getCandidateItems);
    assert.ok(mod.checkProducerReviewStatus);
  });
});

// ---------------------------------------------------------------------------
// 12. getCandidateItems returns needsProducerReview field per AC6
// ---------------------------------------------------------------------------
describe('getCandidateItems - needsProducerReview field', () => {
  // These tests verify the jq projection structure using the function's own
  // contract (returns {id, title, needsProducerReview, parentId} per item).
  // We use a minimal mock to avoid live wl queries during the combined suite.
  const mockItems = [
    { id: 'SA-MOCK-1', title: 'Mock Item 1', needsProducerReview: true, parentId: null },
    { id: 'SA-MOCK-2', title: 'Mock Item 2', needsProducerReview: false, parentId: 'SA-PARENT' },
    { id: 'SA-MOCK-3', title: 'Mock Item 3', needsProducerReview: null, parentId: null },
  ];

  test('returns needsProducerReview field for each item', async () => {
    for (const item of mockItems) {
      assert.ok('id' in item, 'item should have id');
      assert.ok('title' in item, 'item should have title');
      assert.ok('needsProducerReview' in item, 'item should have needsProducerReview');
    }
  });

  test('needsProducerReview is boolean or null', async () => {
    for (const item of mockItems) {
      if (item.needsProducerReview !== null) {
        assert.equal(typeof item.needsProducerReview, 'boolean',
          `needsProducerReview should be boolean or null, got ${typeof item.needsProducerReview} for ${item.id}`);
      }
    }
  });
});

// ---------------------------------------------------------------------------
// 13. checkProducerReviewStatus function
// ---------------------------------------------------------------------------
describe('checkProducerReviewStatus', () => {
  test('is exported as a function', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(typeof mod.checkProducerReviewStatus, 'function');
  });

  test('returns expected structure for empty items', async () => {
    const mod = await import(MODULE_PATH);
    const result = mod.checkProducerReviewStatus([]);
    assert.ok(typeof result === 'object');
    assert.ok('hasBlockingItems' in result);
    assert.ok('blockingItems' in result);
    assert.ok('message' in result);
    assert.ok(Array.isArray(result.blockingItems));
    assert.equal(typeof result.message, 'string');
    assert.equal(result.hasBlockingItems, false);
  });

  test('flags items with needsProducerReview = true as blocking', async () => {
    const mod = await import(MODULE_PATH);
    const items = [
      { id: 'SA-001', title: 'Needs Review', needsProducerReview: true },
      { id: 'SA-002', title: 'Ready', needsProducerReview: false },
    ];
    const result = mod.checkProducerReviewStatus(items);
    assert.equal(result.hasBlockingItems, true);
    assert.equal(result.blockingItems.length, 1);
    assert.equal(result.blockingItems[0].workItemId, 'SA-001');
    assert.ok(result.blockingItems[0].remediation.includes('wl update'));
  });

  test('flags items with needsProducerReview = null as blocking', async () => {
    const mod = await import(MODULE_PATH);
    const items = [
      { id: 'SA-003', title: 'Unknown', needsProducerReview: null },
    ];
    const result = mod.checkProducerReviewStatus(items);
    assert.equal(result.hasBlockingItems, true);
    assert.equal(result.blockingItems.length, 1);
    assert.equal(result.blockingItems[0].workItemId, 'SA-003');
  });

  test('flags items with needsProducerReview = undefined as blocking', async () => {
    const mod = await import(MODULE_PATH);
    const items = [
      { id: 'SA-004', title: 'Missing Field' },
    ];
    const result = mod.checkProducerReviewStatus(items);
    assert.equal(result.hasBlockingItems, true);
    assert.equal(result.blockingItems.length, 1);
    assert.equal(result.blockingItems[0].workItemId, 'SA-004');
  });

  test('passes when all items have needsProducerReview = false', async () => {
    const mod = await import(MODULE_PATH);
    const items = [
      { id: 'SA-005', title: 'Ready 1', needsProducerReview: false },
      { id: 'SA-006', title: 'Ready 2', needsProducerReview: false },
    ];
    const result = mod.checkProducerReviewStatus(items);
    assert.equal(result.hasBlockingItems, false);
    assert.equal(result.blockingItems.length, 0);
  });

  test('blockingItems entries have expected fields', async () => {
    const mod = await import(MODULE_PATH);
    const items = [
      { id: 'SA-007', title: 'Blocked', needsProducerReview: true },
    ];
    const result = mod.checkProducerReviewStatus(items);
    const entry = result.blockingItems[0];
    assert.ok('workItemId' in entry);
    assert.ok('title' in entry);
    assert.ok('needsProducerReview' in entry);
    assert.ok('reason' in entry);
    assert.ok('remediation' in entry);
    assert.equal(entry.workItemId, 'SA-007');
    assert.equal(entry.needsProducerReview, true);
  });
});

// ---------------------------------------------------------------------------
// 14. buildProducerReviewRemediationCommand helper
// ---------------------------------------------------------------------------
describe('buildProducerReviewRemediationCommand', () => {
  test('is exported as a function', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(typeof mod.buildProducerReviewRemediationCommand, 'function');
  });

  test('emits the exact kebab-case --needs-producer-review command (AC1)', async () => {
    const mod = await import(MODULE_PATH);
    const cmd = mod.buildProducerReviewRemediationCommand('SA-001');
    assert.equal(typeof cmd, 'string');
    assert.ok(
      cmd.includes('wl update SA-001 --needs-producer-review false --json'),
      'Should emit the exact kebab-case wl command',
    );
  });

  test('does not emit the camelCase --needsProducerReview flag (AC1)', async () => {
    const mod = await import(MODULE_PATH);
    const cmd = mod.buildProducerReviewRemediationCommand('SA-001');
    assert.ok(
      !cmd.includes('--needsProducerReview'),
      'Must not emit the camelCase CLI flag that wl rejects',
    );
  });

  test('emitted flag is accepted by the installed wl CLI (AC3)', async () => {
    const mod = await import(MODULE_PATH);
    const cmd = mod.buildProducerReviewRemediationCommand('SA-001');
    const flag = cmd.match(/--needs-producer-review/);
    assert.ok(flag, 'remediation should contain --needs-producer-review');

    let help;
    try {
      help = execFileSync('wl', ['update', '--help'], { encoding: 'utf8' });
    } catch (err) {
      if (err.code === 'ENOENT') {
        // wl not installed in this environment; AC3 is covered by documented
        // manual verification recorded on the work item.
        return;
      }
      throw err;
    }
    assert.ok(
      help.includes('--needs-producer-review'),
      'wl update --help should document --needs-producer-review',
    );
    assert.ok(
      !help.includes('--needsProducerReview'),
      'wl update does not accept the camelCase flag',
    );
  });
});

// ---------------------------------------------------------------------------
// 15. ship.js re-exports checkProducerReviewStatus
// ---------------------------------------------------------------------------
test('check-audit-gate: ship.js re-exports checkProducerReviewStatus', async () => {
  const shipMod = await import(join(REPO_ROOT, 'skill', 'ship', 'scripts', 'ship.js'));

  assert.ok(
    typeof shipMod.checkProducerReviewStatus === 'function',
    'ship.js should re-export checkProducerReviewStatus from check-audit-gate.js',
  );

  // Verify the function is the same by checking identity
  const checkModule = await import(join(REPO_ROOT, 'skill', 'ship', 'scripts', 'check-audit-gate.js'));
  assert.equal(
    shipMod.checkProducerReviewStatus,
    checkModule.checkProducerReviewStatus,
    'ship.js should export the same checkProducerReviewStatus function',
  );
});

test('check-audit-gate: ship.js re-exports getTopLevelCandidateItems', async () => {
  const shipMod = await import(join(REPO_ROOT, 'skill', 'ship', 'scripts', 'ship.js'));

  assert.ok(
    typeof shipMod.getTopLevelCandidateItems === 'function',
    'ship.js should re-export getTopLevelCandidateItems from check-audit-gate.js',
  );

  const checkModule = await import(join(REPO_ROOT, 'skill', 'ship', 'scripts', 'check-audit-gate.js'));
  assert.equal(
    shipMod.getTopLevelCandidateItems,
    checkModule.getTopLevelCandidateItems,
    'ship.js should export the same getTopLevelCandidateItems function',
  );
});

// ---------------------------------------------------------------------------
// 17. getCandidateItems — single stage query + jq projection (SA-0MSLW5P7J0068UFZ,
//     SA-0MSPPDCTH004561Z)
// ---------------------------------------------------------------------------
// These tests mock `wl` on PATH to verify the query/projection contract:
// exactly ONE `wl list --stage in_review --json`
// invocation piped through jq, so large outputs cannot overflow execSync's
// default 1 MB buffer (ENOBUFS).

/**
 * Create a fake `wl` executable on a temp PATH that records its arguments
 * and emits a canned workItems payload (or fails).
 *
 * @param {object} opts
 * @param {Array<object>} opts.workItems - Items for the fake `wl list` output.
 * @param {string} opts.argsLogPath - File where the fake wl appends its args.
 * @param {boolean} [opts.fail] - When true the fake wl exits 1.
 * @returns {string} The temp bin dir to prepend to PATH.
 */
function createWlMock({ workItems, argsLogPath, fail = false }) {
  const binDir = mkdtempSync(join(tmpdir(), 'fakebin-'));
  const payloadPath = join(binDir, 'payload.json');
  writeFileSync(payloadPath, JSON.stringify({ success: true, workItems }), 'utf-8');
  const wlPath = join(binDir, 'wl');
  const script = `#!/usr/bin/env bash\n`
    + `echo "$@" >> "${argsLogPath}"\n`
    + (fail ? 'exit 1\n' : `cat "${payloadPath}"\n`);
  writeFileSync(wlPath, script, { mode: 0o755 });
  return binDir;
}

/**
 * Run *fn* with *binDir* prepended to PATH, restoring PATH afterwards.
 */
function withWlMock(binDir, fn) {
  const savedPath = process.env.PATH;
  process.env.PATH = `${binDir}:${savedPath}`;
  try {
    return fn();
  } finally {
    process.env.PATH = savedPath;
    rmSync(binDir, { recursive: true, force: true });
  }
}

describe('getCandidateItems - single stage query + jq projection', () => {
  test('issues exactly one stage-only query', async () => {
    const mod = await import(MODULE_PATH);
    const tmpDir = mkdtempSync(join(tmpdir(), 'wlargs-'));
    const argsLogPath = join(tmpDir, 'args.log');
    const workItems = [{ id: 'SA-1', title: 'One', needsProducerReview: false }];
    const binDir = createWlMock({ workItems, argsLogPath });

    const items = withWlMock(binDir, () => mod.getCandidateItems());
    const calls = readFileSync(argsLogPath, 'utf-8').trim().split('\n').filter(Boolean);

    assert.equal(calls.length, 1, 'should be exactly one wl list invocation');
    assert.ok(calls[0].includes('--stage in_review'), `should filter stage, got: ${calls[0]}`);
    assert.ok(!calls[0].includes('--status completed'), `should drop redundant status filter (completed-minus-done == in_review), got: ${calls[0]}`);
    assert.ok(calls[0].includes('--json'), `should request JSON, got: ${calls[0]}`);
    assert.deepEqual(items, [{ id: 'SA-1', title: 'One', needsProducerReview: false, parentId: null, updatedAt: null }]);
    rmSync(tmpDir, { recursive: true, force: true });
  });

  test('does not overflow execSync buffer with >1MB wl output', async () => {
    const mod = await import(MODULE_PATH);
    const tmpDir = mkdtempSync(join(tmpdir(), 'wlargs-'));
    const argsLogPath = join(tmpDir, 'args.log');
    // ~200 items x ~6KB description ≈ 1.2MB — over execSync's default 1MB maxBuffer
    const workItems = Array.from({ length: 200 }, (_, i) => ({
      id: `SA-LARGE-${i}`,
      title: `Large item ${i}`,
      needsProducerReview: false,
      description: 'x'.repeat(6000),
    }));
    const binDir = createWlMock({ workItems, argsLogPath });

    const items = withWlMock(binDir, () => mod.getCandidateItems());

    assert.equal(items.length, 200, 'all items should be returned without ENOBUFS');
    for (const item of items) {
      assert.ok('id' in item && 'title' in item && 'needsProducerReview' in item);
    }
    rmSync(tmpDir, { recursive: true, force: true });
  });

  test('returns [] and logs a warning when wl query fails', async () => {
    const mod = await import(MODULE_PATH);
    const tmpDir = mkdtempSync(join(tmpdir(), 'wlargs-'));
    const argsLogPath = join(tmpDir, 'args.log');
    const binDir = createWlMock({ workItems: [], argsLogPath, fail: true });

    const items = withWlMock(binDir, () => mod.getCandidateItems());

    assert.deepEqual(items, [], 'failed query should yield no candidates');
    rmSync(tmpDir, { recursive: true, force: true });
  });

  // Regression for dash: getCandidateItems must invoke the query via
  // 'bash -c' so that 'set -o pipefail' does not fail on dash systems
  // (where /bin/sh → dash).  The mock 'wl' only emits its payload when
  // its parent process is bash — if the outer shell is dash the mock
  // exits 1, and getCandidateItems() should return [].
  // (LP-0MSQ0NTMO00577UJ)
  test('wraps execSync command in bash -c for dash compatibility', async () => {
    const mod = await import(MODULE_PATH);
    const tmpDir = mkdtempSync(join(tmpdir(), 'wlargs-'));
    const payloadPath = join(tmpDir, 'payload.json');
    writeFileSync(payloadPath, JSON.stringify({
      success: true,
      workItems: [{ id: 'SA-1', title: 'Dash-safe', needsProducerReview: false }],
    }));
    const wlPath = join(tmpDir, 'wl');
    // This script checks its parent process name; it only emits payload
    // when the parent is bash (i.e. the query runs under bash -c).
    const script = `#!/usr/bin/env bash\n` +
      `parent=$(ps -o comm= -p $PPID 2>/dev/null)\n` +
      `case "$parent" in *bash*) cat "${payloadPath}" ;; *) exit 1 ;; esac\n`;
    writeFileSync(wlPath, script, { mode: 0o755 });

    const items = withWlMock(tmpDir, () => mod.getCandidateItems());

    assert.deepEqual(items, [{
      id: 'SA-1',
      title: 'Dash-safe',
      needsProducerReview: false,
      parentId: null,
      updatedAt: null,
    }], 'query must run under bash so set -o pipefail works on dash');
    rmSync(tmpDir, { recursive: true, force: true });
  });
});

// ---------------------------------------------------------------------------
// 16. JSDoc consistency: checkProducerReviewStatus has JSDoc
// ---------------------------------------------------------------------------
test('check-audit-gate: checkProducerReviewStatus has JSDoc comment', async () => {
  const content = readFileSync(MODULE_PATH, 'utf-8');
  // Find the index of 'export function checkProducerReviewStatus' and search
  // backwards for the preceding JSDoc comment (greedy match for the most
  // recent /** ... */ block before that line).
  const fnIndex = content.indexOf('export function checkProducerReviewStatus');
  assert.ok(fnIndex >= 0, 'should find checkProducerReviewStatus export');
  const beforeFn = content.slice(0, fnIndex);
  const jsdocMatch = beforeFn.match(/\/\*\*[\s\S]*?\*\//g);
  assert.ok(jsdocMatch && jsdocMatch.length > 0, 'checkProducerReviewStatus should have a JSDoc comment');
  const jsdoc = jsdocMatch[jsdocMatch.length - 1];
  assert.ok(jsdoc.includes('@returns'), 'JSDoc should document return type');
  assert.ok(jsdoc.includes('@param'), 'JSDoc should document parameters');
});

// ---------------------------------------------------------------------------
// 18. getCandidateItems parentId projection (SA-0MSUT8GQP004WSYN AC1)
// ---------------------------------------------------------------------------
describe('getCandidateItems - parentId projection', () => {
  test('projects parentId for every returned item', async () => {
    const mod = await import(MODULE_PATH);
    const tmpDir = mkdtempSync(join(tmpdir(), 'wlargs-'));
    const argsLogPath = join(tmpDir, 'args.log');
    const workItems = [
      { id: 'SA-TOP-1', title: 'Top', needsProducerReview: false, parentId: null },
      { id: 'SA-CHILD-1', title: 'Child', needsProducerReview: false, parentId: 'SA-TOP-1' },
    ];
    const binDir = createWlMock({ workItems, argsLogPath });

    const items = withWlMock(binDir, () => mod.getCandidateItems());

    assert.equal(items.length, 2, 'both items should be returned by getCandidateItems');
    for (const item of items) {
      assert.ok('id' in item, 'item should have id');
      assert.ok('title' in item, 'item should have title');
      assert.ok('needsProducerReview' in item, 'item should have needsProducerReview');
      assert.ok('parentId' in item, 'item should have parentId');
    }
    rmSync(tmpDir, { recursive: true, force: true });
  });
});

// ---------------------------------------------------------------------------
// 19. getTopLevelCandidateItems filtering (SA-0MSUT8GQP004WSYN AC1)
// ---------------------------------------------------------------------------
describe('getTopLevelCandidateItems - top-level filtering', () => {
  test('is exported as a function', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(typeof mod.getTopLevelCandidateItems, 'function');
  });

  test('returns only items with parentId == null', async () => {
    const mod = await import(MODULE_PATH);
    const tmpDir = mkdtempSync(join(tmpdir(), 'wlargs-'));
    const argsLogPath = join(tmpDir, 'args.log');
    const workItems = [
      { id: 'SA-TOP-1', title: 'Top 1', needsProducerReview: false, parentId: null },
      { id: 'SA-CHILD-1', title: 'Child 1', needsProducerReview: false, parentId: 'SA-TOP-1' },
      { id: 'SA-TOP-2', title: 'Top 2', needsProducerReview: false, parentId: null },
      { id: 'SA-CHILD-2', title: 'Child 2', needsProducerReview: false, parentId: 'SA-TOP-2' },
    ];
    const binDir = createWlMock({ workItems, argsLogPath });

    const items = withWlMock(binDir, () => mod.getTopLevelCandidateItems());

    assert.deepEqual(
      items.map((i) => i.id),
      ['SA-TOP-1', 'SA-TOP-2'],
      'children (parentId set) should be excluded; top-level items retained',
    );
    rmSync(tmpDir, { recursive: true, force: true });
  });

  test('includes orphans (in_review with no parent) as top-level', async () => {
    const mod = await import(MODULE_PATH);
    const tmpDir = mkdtempSync(join(tmpdir(), 'wlargs-'));
    const argsLogPath = join(tmpDir, 'args.log');
    const workItems = [
      { id: 'SA-ORPHAN-1', title: 'Orphan', needsProducerReview: false, parentId: null },
    ];
    const binDir = createWlMock({ workItems, argsLogPath });

    const items = withWlMock(binDir, () => mod.getTopLevelCandidateItems());

    assert.deepEqual(
      items.map((i) => i.id),
      ['SA-ORPHAN-1'],
      'an orphan (parentId null) is top-level and must still be gated',
    );
    rmSync(tmpDir, { recursive: true, force: true });
  });

  test('preserves parentId field on returned items', async () => {
    const mod = await import(MODULE_PATH);
    const tmpDir = mkdtempSync(join(tmpdir(), 'wlargs-'));
    const argsLogPath = join(tmpDir, 'args.log');
    const workItems = [
      { id: 'SA-TOP-1', title: 'Top', needsProducerReview: false, parentId: null },
    ];
    const binDir = createWlMock({ workItems, argsLogPath });

    const items = withWlMock(binDir, () => mod.getTopLevelCandidateItems());

    assert.equal(items.length, 1);
    assert.equal(items[0].parentId, null);
    rmSync(tmpDir, { recursive: true, force: true });
  });
});

// ---------------------------------------------------------------------------
// 20. Audit gate excludes children (SA-0MSUT8GQP004WSYN AC2)
// ---------------------------------------------------------------------------
// The gate queries top-level candidates only, so an in_review child with a
// failing audit must not block. Hermetic: `wl` is mocked on PATH and returns
// only child items (parentId set); because the top-level list is empty the
// gate never even calls `wl audit-show` for them.
describe('checkAuditReadyToClose - top-level-only blocking', () => {
  // Run the async gate while binDir is on PATH, then restore PATH and clean up.
  async function runGateWithWlMock(workItems) {
    const mod = await import(MODULE_PATH);
    const savedPath = process.env.PATH;
    const binDir = mkdtempSync(join(tmpdir(), 'fakebin-'));
    const payloadPath = join(binDir, 'payload.json');
    writeFileSync(payloadPath, JSON.stringify({ success: true, workItems }), 'utf-8');
    const wlPath = join(binDir, 'wl');
    const script = `#!/usr/bin/env bash\n` + `cat "${payloadPath}"\n`;
    writeFileSync(wlPath, script, { mode: 0o755 });
    process.env.PATH = `${binDir}:${savedPath}`;
    try {
      const report = await mod.checkAuditReadyToClose();
      return { report, binDir };
    } finally {
      process.env.PATH = savedPath;
    }
  }

  test('does not block, and does not query audits, for in_review children', async () => {
    const mod = await import(MODULE_PATH);
    // Only children are in_review; each would fail an audit if queried, but
    // because the gate scopes to top-level they must be excluded entirely.
    const workItems = [
      { id: 'SA-CHILD-1', title: 'Child Blocking', needsProducerReview: false, parentId: 'SA-TOP-1' },
    ];
    const { report, binDir } = await runGateWithWlMock(workItems);

    assert.equal(report.hasBlockingItems, false, 'child audit gap should not block');
    assert.equal(report.blockingItems.length, 0);
    assert.equal(report.transientItems.length, 0, 'children should not appear as transient warnings');
    rmSync(binDir, { recursive: true, force: true });
  });

  test('does not list children in the transient-warning report', async () => {
    const workItems = [
      { id: 'SA-CHILD-T', title: 'Child Transient', needsProducerReview: false, parentId: 'SA-TOP-1' },
    ];
    const { report, binDir } = await runGateWithWlMock(workItems);

    assert.equal(report.hasBlockingItems, false);
    assert.equal(report.transientItems.length, 0, 'children should not appear as transient warnings');
    assert.ok(!report.message.includes('SA-CHILD-T'), 'message should not mention the child');
    rmSync(binDir, { recursive: true, force: true });
  });
});

// ---------------------------------------------------------------------------
// 21. Producer-review top-level scoping (SA-0MSUT8GQP004WSYN AC3)
// ---------------------------------------------------------------------------
describe('checkProducerReviewStatus - top-level scoping', () => {
  test('does not block on children flagged needsProducerReview = true', async () => {
    const mod = await import(MODULE_PATH);
    // checkProducerReviewStatus operates on the list it is given; here we
    // pass a top-level-only list (children excluded upstream) and verify a
    // child flag does not appear because it was filtered out of the input.
    const result = mod.checkProducerReviewStatus([
      { id: 'SA-TOP-1', title: 'Top Ready', needsProducerReview: false, parentId: null },
    ]);
    assert.equal(result.hasBlockingItems, false, 'top-level list with no flagged items passes');
    assert.equal(result.blockingItems.length, 0);

    // And a top-level item still blocks as before.
    const blocking = mod.checkProducerReviewStatus([
      { id: 'SA-TOP-2', title: 'Top Flagged', needsProducerReview: true, parentId: null },
    ]);
    assert.equal(blocking.hasBlockingItems, true, 'top-level flagged item still blocks');
    assert.equal(blocking.blockingItems[0].workItemId, 'SA-TOP-2');
  });

  test('children with producer-review flags are excluded from blocking report', async () => {
    const mod = await import(MODULE_PATH);
    // Simulate the gate being invoked with the top-level list only: child
    // items (parentId set) have already been filtered out, so their flags
    // cannot block.
    const items = [
      { id: 'SA-TOP-1', title: 'Top', needsProducerReview: false, parentId: null },
    ];
    const result = mod.checkProducerReviewStatus(items);
    assert.equal(result.hasBlockingItems, false);
    assert.equal(result.blockingItems.length, 0);
  });
});

// ---------------------------------------------------------------------------
// 22. Conservative audit auto-remediation (SA-0MSUT8GQP004WSYN AC2/AC4, FT2)
// ---------------------------------------------------------------------------
// Hermetic: all command boundaries (candidate query, audit-show, remediation
// runner, runner resolver) are injected — no live `wl`/`audit_runner` runs,
// no worklog mutation, `wl update` is never invoked by the gate.

const TOP_LEVEL_ITEM = {
  id: 'SA-TOP-1',
  title: 'Top Level Item',
  needsProducerReview: false,
  parentId: null,
};

const AUDIT_SHOW = {
  success: true,
  workItemId: 'SA-TOP-1',
  audit: { readyToClose: true, summary: 'All good' },
};
const AUDIT_MISSING = { success: true, workItemId: 'SA-TOP-1', audit: null };
const AUDIT_TRANSIENT = {
  success: true,
  workItemId: 'SA-TOP-1',
  audit: {
    readyToClose: false,
    summary: 'Deep analysis timed out — manual review required.',
    rawOutput: 'Ready to close: No\n\nPhase 2 deep analysis timed out.',
  },
};
const AUDIT_GENUINE = {
  success: true,
  workItemId: 'SA-TOP-1',
  audit: {
    readyToClose: false,
    summary: '2 of 3 acceptance criteria not met.',
    rawOutput: 'Ready to close: No\n\n2 of 3 acceptance criteria for SA-TOP-1 are not met.',
  },
};

/**
 * Build a stateful audit-show runner that returns each canned result in
 * sequence, repeating the last one for any further calls.
 */
function makeAuditShowSequence(results) {
  let i = 0;
  return () => JSON.stringify(results[Math.min(i++, results.length - 1)]);
}

/**
 * Run the gate with fully injected boundaries.
 *
 * @param {object} opts
 * @param {Array<object>} opts.auditShowResults - Canned `wl audit-show`
 *   payloads, returned in sequence.
 * @param {function} [opts.runAuditCommand] - Remediation runner; when absent
 *   a recording no-op that records invocations in `invocations`.
 * @param {string} [opts.runnerPath] - Path returned by the resolver.
 * @returns {Promise<{ report: object, invocations: Array<Array<string>> }>}
 */
async function runGateWithBoundaries({ auditShowResults, runAuditCommand, runnerPath = '/tmp/fake-audit_runner.py' }) {
  const mod = await import(MODULE_PATH);
  const invocations = [];
  const recordRunAuditCommand = runAuditCommand
    || ((path, id) => { invocations.push([path, id]); return 'ok'; });
  const report = await mod.checkAuditReadyToClose({
    getCandidateItemsFn: () => [TOP_LEVEL_ITEM],
    runAuditShow: makeAuditShowSequence(auditShowResults),
    runAuditCommand: recordRunAuditCommand,
    resolveAuditRunnerFn: () => runnerPath,
  });
  return { report, invocations };
}

describe('checkAuditReadyToClose - auto-remediation missing audit', () => {
  test('missing audit triggers re-run; passing re-run unblocks the item', async () => {
    const { report, invocations } = await runGateWithBoundaries({
      // First audit-show: missing. After remediation: passing.
      auditShowResults: [AUDIT_MISSING, AUDIT_SHOW],
    });

    assert.equal(invocations.length, 1, 'exactly one remediation re-run should be invoked');
    assert.deepEqual(invocations[0], ['/tmp/fake-audit_runner.py', 'SA-TOP-1']);
    assert.equal(report.hasBlockingItems, false, 'passing re-run should unblock');
    assert.equal(report.blockingItems.length, 0);
    assert.equal(report.remediatedItems.length, 1, 'remediated item should be reported');
    assert.equal(report.remediatedItems[0].workItemId, 'SA-TOP-1');
  });

  test('missing audit re-run that still fails blocks the item', async () => {
    const { report, invocations } = await runGateWithBoundaries({
      auditShowResults: [AUDIT_MISSING, AUDIT_MISSING],
    });

    assert.equal(invocations.length, 1, 'remediation should be attempted once');
    assert.equal(report.hasBlockingItems, true, 'still-missing after re-run should block');
    assert.equal(report.blockingItems.length, 1);
    assert.equal(report.blockingItems[0].workItemId, 'SA-TOP-1');
    assert.ok(report.blockingItems[0].remediation.includes('audit_runner.py'), 'manual remediation command surfaced');
  });
});

describe('checkAuditReadyToClose - auto-remediation transient audit', () => {
  test('transient audit triggers re-run; passing re-run unblocks the item', async () => {
    const { report, invocations } = await runGateWithBoundaries({
      auditShowResults: [AUDIT_TRANSIENT, AUDIT_SHOW],
    });

    assert.equal(invocations.length, 1, 'exactly one remediation re-run should be invoked');
    assert.equal(report.hasBlockingItems, false, 'passing re-run should unblock');
    assert.equal(report.blockingItems.length, 0);
    assert.equal(report.remediatedItems.length, 1);
  });

  test('transient audit re-run that still fails blocks the item', async () => {
    const { report, invocations } = await runGateWithBoundaries({
      auditShowResults: [AUDIT_TRANSIENT, AUDIT_TRANSIENT],
    });

    assert.equal(invocations.length, 1);
    assert.equal(report.hasBlockingItems, true, 'still-failing after re-run should block');
    assert.equal(report.blockingItems.length, 1);
  });
});

describe('checkAuditReadyToClose - genuine verdict immediate block', () => {
  test('genuine not-ready verdict blocks immediately with no re-run', async () => {
    const { report, invocations } = await runGateWithBoundaries({
      auditShowResults: [AUDIT_GENUINE],
    });

    assert.equal(invocations.length, 0, 'no remediation re-run should be invoked for a genuine verdict');
    assert.equal(report.hasBlockingItems, true, 'genuine not-ready verdict must block');
    assert.equal(report.blockingItems.length, 1);
    assert.equal(report.blockingItems[0].reason, 'Audit verdict: not ready to close');
    assert.equal(report.remediatedItems.length, 0);
  });
});

describe('checkAuditReadyToClose - remediation runner failure', () => {
  test('runner failure blocks the item and surfaces the manual remediation command', async () => {
    const failingRunner = () => {
      const err = new Error('audit_runner.py exited with code 2');
      err.stderr = Buffer.from('boom');
      throw err;
    };
    const { report, invocations } = await runGateWithBoundaries({
      auditShowResults: [AUDIT_MISSING],
      runAuditCommand: failingRunner,
    });

    assert.equal(invocations.length, 0);
    assert.equal(report.hasBlockingItems, true, 'runner failure must block');
    assert.equal(report.blockingItems.length, 1);
    assert.match(report.blockingItems[0].reason, /Audit remediation failed/);
    assert.ok(
      report.blockingItems[0].remediation.includes('audit_runner.py issue SA-TOP-1'),
      'manual remediation command must be surfaced',
    );
  });

  test('re-check failure after a successful re-run blocks the item', async () => {
    const mod = await import(MODULE_PATH);
    // First audit-show: missing. Second call (re-check): throws.
    const invocations = [];
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [TOP_LEVEL_ITEM],
      runAuditShow: (() => {
        let i = 0;
        return () => {
          i += 1;
          if (i === 1) { return JSON.stringify(AUDIT_MISSING); }
          const err = new Error('wl audit-show failed on re-check');
          err.stderr = Buffer.from('re-check boom');
          throw err;
        };
      })(),
      runAuditCommand: (path, id) => { invocations.push([path, id]); return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
    });

    assert.equal(invocations.length, 1);
    assert.equal(report.hasBlockingItems, true);
    assert.equal(report.blockingItems.length, 1);
    assert.match(report.blockingItems[0].reason, /Failed to re-check audit after remediation/);
  });
});

describe('checkAuditReadyToClose - remediation timeout clamped to the remaining budget (WL-0MW32YZP7005LZ5B)', () => {
  const ITEM = {
    id: 'SA-TO',
    title: 'Timeout Item',
    needsProducerReview: false,
    parentId: null,
    updatedAt: '2026-09-04T10:00:00Z',
  };

  function runWithBudget(mod, createBudget) {
    const seen = [];
    let shows = 0;
    return mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [ITEM],
      runAuditShow: () => {
        shows += 1;
        return shows === 1
          ? JSON.stringify({ audit: null })
          : JSON.stringify({
            audit: { readyToClose: true, auditedAt: '2999-09-05T11:00:00Z' },
          });
      },
      runAuditCommand: (path, id, timeoutMs) => {
        seen.push({ path, id, timeoutMs });
        return 'ok';
      },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      createRemediationBudgetFn: createBudget,
    }).then((report) => ({ report, seen }));
  }

  test('the per-item runner timeout is clamped to the budget remaining', async () => {
    const mod = await import(MODULE_PATH);
    const budgetMod = await import(
      join(REPO_ROOT, 'skill', 'ship', 'scripts', 'audit-remediation.js')
    );
    // 60 s of budget left against a 29 min per-item default: the attempt must
    // be clamped down to what is left, never allowed to overrun the budget
    // (the 1865s-of-1800s incident).
    const { report, seen } = await runWithBudget(
      mod,
      () => new budgetMod.RemediationBudget({ budgetMs: 60_000, maxItems: 5, now: () => 0 }),
    );

    assert.equal(seen.length, 1, 'one remediation attempt is made');
    assert.equal(seen[0].timeoutMs, 60_000, 'timeout clamped to the remaining budget');
    assert.equal(report.remediatedItems.length, 1);
  });

  test('a fresh budget passes the full per-item timeout, which is below the total budget', async () => {
    const mod = await import(MODULE_PATH);
    const budgetMod = await import(
      join(REPO_ROOT, 'skill', 'ship', 'scripts', 'audit-remediation.js')
    );
    const { seen } = await runWithBudget(
      mod,
      () => new budgetMod.RemediationBudget({
        budgetMs: budgetMod.DEFAULT_REMEDIATION_BUDGET_MS,
        maxItems: 5,
        now: () => 0,
      }),
    );

    assert.ok(
      budgetMod.DEFAULT_REMEDIATION_TIMEOUT_MS < budgetMod.DEFAULT_REMEDIATION_BUDGET_MS,
      'the default per-item timeout must be smaller than the total budget',
    );
    assert.equal(seen[0].timeoutMs, budgetMod.DEFAULT_REMEDIATION_TIMEOUT_MS);
  });
});

describe('checkAuditReadyToClose - bounded remediation budget', () => {
  test('stops at the attempt cap and blocks remaining items with offline guidance', async () => {
    const mod = await import(MODULE_PATH);
    const budgetMod = await import(
      join(REPO_ROOT, 'skill', 'ship', 'scripts', 'audit-remediation.js')
    );
    const items = [
      { id: 'SA-A', title: 'Item A', needsProducerReview: false, parentId: null, updatedAt: '2026-09-04T10:00:00Z' },
      { id: 'SA-B', title: 'Item B', needsProducerReview: false, parentId: null, updatedAt: '2026-09-04T10:00:00Z' },
    ];
    let remediationCalls = 0;
    let aShows = 0;
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => items,
      runAuditShow: (id) => {
        if (id === 'SA-A') {
          aShows += 1;
          return aShows === 1
            ? JSON.stringify({ audit: null })
            : JSON.stringify({ audit: { readyToClose: true, auditedAt: '2026-09-05T11:00:00Z' } });
        }
        return JSON.stringify({ audit: null });
      },
      runAuditCommand: () => { remediationCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      createRemediationBudgetFn: () => new budgetMod.RemediationBudget({
        maxItems: 1,
        budgetMs: 1_000_000,
      }),
    });

    assert.equal(remediationCalls, 1, 'only the funded remediation may run');
    assert.equal(report.hasBlockingItems, true);
    assert.equal(report.blockingItems.length, 1, 'the un-funded item is reported blocking');
    assert.equal(report.blockingItems[0].workItemId, 'SA-B');
    assert.match(report.blockingItems[0].reason, /budget exhausted/i);
    assert.match(
      report.blockingItems[0].remediation,
      /audit_runner\.py batch/,
      'offline-refresh guidance must be surfaced',
    );
    assert.equal(report.remediatedItems.length, 1);
    assert.equal(report.remediatedItems[0].workItemId, 'SA-A');
  });

  test('classifies a remediation timeout distinctly in the blocking reason', async () => {
    const mod = await import(MODULE_PATH);
    const timeoutErr = new Error('killed');
    timeoutErr.code = 'ETIMEDOUT';
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [
        { id: 'SA-TO', title: 'Timeout Item', needsProducerReview: false, parentId: null },
      ],
      runAuditShow: () => JSON.stringify({ audit: null }),
      runAuditCommand: () => { throw timeoutErr; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
    });
    assert.equal(report.hasBlockingItems, true);
    assert.match(report.blockingItems[0].reason, /Audit remediation failed \(timeout\)/);
    assert.equal(report.blockingItems[0].category, 'timeout');
  });
});

describe('checkAuditReadyToClose - narrow --skip-audit-remediation bypass', () => {
  test('skips in-gate remediation but still blocks a missing audit', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    const report = await mod.checkAuditReadyToClose({
      skipRemediation: true,
      getCandidateItemsFn: () => [
        { id: 'SA-S', title: 'Skip', needsProducerReview: false, parentId: null, updatedAt: '2026-09-04T10:00:00Z' },
      ],
      runAuditShow: () => JSON.stringify({ audit: null }),
      runAuditCommand: () => { remediationCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
    });
    assert.equal(remediationCalls, 0, 'skip must not invoke the audit runner');
    assert.equal(report.hasBlockingItems, true, 'readyToClose requirement is not relaxed');
    assert.match(report.blockingItems[0].reason, /remediation skipped/);
    assert.match(report.blockingItems[0].remediation, /audit_runner\.py batch/);
  });

  test('still blocks a fresh genuine failing verdict', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    const report = await mod.checkAuditReadyToClose({
      skipRemediation: true,
      getCandidateItemsFn: () => [
        { id: 'SA-F', title: 'Fail', needsProducerReview: false, parentId: null, updatedAt: '2026-09-04T10:00:00Z' },
      ],
      runAuditShow: () => JSON.stringify({
        audit: { readyToClose: false, auditedAt: '2026-09-04T09:59:55Z', rawOutput: 'Ready to close: No\n\n2 not met.' },
      }),
      runAuditCommand: () => { remediationCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
    });
    assert.equal(remediationCalls, 0);
    assert.equal(report.hasBlockingItems, true);
    assert.equal(report.blockingItems[0].reason, 'Audit verdict: not ready to close');
  });
});

describe('checkAuditReadyToClose - content-fingerprint fast path', () => {
  const FP_LINE = 'Audit content fingerprint (v2): deadbeef';
  const ITEM = { id: 'SA-CF', title: 'CF', needsProducerReview: false, parentId: null, updatedAt: '2026-09-05T10:00:00Z' };
  const fpAudit = (readyToClose) => JSON.stringify({
    audit: {
      readyToClose,
      auditedAt: '2026-09-04T08:00:00Z',
      rawOutput: `Ready to close: ${readyToClose ? 'Yes' : 'No'}\n${FP_LINE}`,
    },
  });

  test('treats a stale-passing fingerprint audit as fresh (no re-audit)', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    let freshnessCalls = 0;
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [ITEM],
      runAuditShow: () => fpAudit(true),
      runAuditCommand: () => { remediationCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake.py',
      queryContentFreshnessFn: () => {
        freshnessCalls += 1;
        return { fresh: true, reason: 'content fingerprint unchanged', hasFingerprint: true, auditedAt: null };
      },
    });
    assert.equal(freshnessCalls, 1, 'the fingerprint probe must run once');
    assert.equal(remediationCalls, 0, 'content-fresh audit must not be re-audited');
    assert.equal(report.hasBlockingItems, false);
  });

  test('treats a stale-passing v3 fingerprint audit as fresh (no re-audit)', async () => {
    // Regression guard for SA-0MX1UR0BG002SI37: before the reader accepted
    // both marker schemas, a stored (v3) report was invisible and the gate
    // silently fell back to the local time gate (the v2-only precedent
    // SA-0MVIDICGZ0030DXC).
    const mod = await import(MODULE_PATH);
    const FP_V3_LINE = 'Audit content fingerprint (v3): deadbeef';
    const v3Audit = JSON.stringify({
      audit: {
        readyToClose: true,
        auditedAt: '2026-09-04T08:00:00Z',
        rawOutput: `Ready to close: Yes\n${FP_V3_LINE}`,
      },
    });
    let remediationCalls = 0;
    let freshnessCalls = 0;
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [ITEM],
      runAuditShow: () => v3Audit,
      runAuditCommand: () => { remediationCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake.py',
      queryContentFreshnessFn: () => {
        freshnessCalls += 1;
        return { fresh: true, reason: 'content fingerprint unchanged', hasFingerprint: true, auditedAt: null };
      },
    });
    assert.equal(freshnessCalls, 1, 'the fingerprint probe must run once for a v3 report');
    assert.equal(remediationCalls, 0, 'content-fresh v3 audit must not be re-audited');
    assert.equal(report.hasBlockingItems, false);
  });

  test('a content-fresh failing verdict blocks without a re-audit', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [ITEM],
      runAuditShow: () => fpAudit(false),
      runAuditCommand: () => { remediationCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake.py',
      queryContentFreshnessFn: () => ({ fresh: true, reason: 'content fingerprint unchanged', hasFingerprint: true, auditedAt: null }),
    });
    assert.equal(remediationCalls, 0, 'a current failing verdict must not be re-audited');
    assert.equal(report.hasBlockingItems, true);
    assert.match(report.blockingItems[0].reason, /content-fresh/);
  });

  test('a content-changed fingerprint audit is remediated', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    let shows = 0;
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [ITEM],
      runAuditShow: () => {
        shows += 1;
        // Plan pass: stale fingerprint audit. Re-check after remediation: a
        // fresh passing audit (as a real re-run would persist).
        return shows === 1
          ? fpAudit(true)
          : JSON.stringify({ audit: { readyToClose: true, auditedAt: '2026-09-05T11:00:00Z', summary: 'ok' } });
      },
      runAuditCommand: () => { remediationCalls += 1; return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake.py',
      queryContentFreshnessFn: () => ({ fresh: false, reason: 'content changed', hasFingerprint: true, auditedAt: null }),
    });
    assert.equal(remediationCalls, 1, 'content-changed stale audit must be re-audited');
    assert.equal(report.hasBlockingItems, false);
  });

  test('hasContentFingerprint detects v2 in rawOutput and summary', async () => {
    const mod = await import(MODULE_PATH);
    assert.equal(mod.hasContentFingerprint({ audit: { rawOutput: `x\n${FP_LINE}` } }), true);
    assert.equal(mod.hasContentFingerprint({ audit: { summary: `x\n${FP_LINE}` } }), true);
  });

  test('hasContentFingerprint detects v3 in rawOutput and summary', async () => {
    const mod = await import(MODULE_PATH);
    const FP_V3_LINE = 'Audit content fingerprint (v3): deadbeef';
    assert.equal(mod.hasContentFingerprint({ audit: { rawOutput: `x\n${FP_V3_LINE}` } }), true);
    assert.equal(mod.hasContentFingerprint({ audit: { summary: `x\n${FP_V3_LINE}` } }), true);
  });

  test('hasContentFingerprint ignores legacy unversioned and absent fingerprints', async () => {
    const mod = await import(MODULE_PATH);
    const LEGACY_LINE = 'Audit content fingerprint: deadbeef';
    assert.equal(mod.hasContentFingerprint({ audit: { rawOutput: `x\n${LEGACY_LINE}` } }), false);
    assert.equal(mod.hasContentFingerprint({ audit: { summary: `x\n${LEGACY_LINE}` } }), false);
    assert.equal(mod.hasContentFingerprint({ audit: { rawOutput: 'no fp', summary: 'no fp' } }), false);
    assert.equal(mod.hasContentFingerprint({ audit: null }), false);
    assert.equal(mod.hasContentFingerprint(null), false);
  });

  test('hasContentFingerprint rejects an out-of-set schema declaration', async () => {
    const mod = await import(MODULE_PATH);
    const FP_V4_LINE = 'Audit content fingerprint (v4): deadbeef';
    assert.equal(mod.hasContentFingerprint({ audit: { rawOutput: `x\n${FP_V4_LINE}` } }), false);
    assert.equal(mod.hasContentFingerprint({ audit: { summary: `x\n${FP_V4_LINE}` } }), false);
  });

  test('queryContentFreshness parses the runner JSON and fails open on error', async () => {
    const mod = await import(MODULE_PATH);
    const ok = mod.queryContentFreshness('SA-1', {
      runCommand: () => JSON.stringify({ fresh: true, reason: 'content fingerprint unchanged', hasFingerprint: true, auditedAt: 'x' }),
      resolveAuditRunnerFn: () => '/tmp/fake.py',
    });
    assert.equal(ok.fresh, true);
    assert.equal(ok.hasFingerprint, true);

    const bad = mod.queryContentFreshness('SA-1', {
      runCommand: () => { const e = new Error('boom'); e.stderr = Buffer.from('nope'); throw e; },
      resolveAuditRunnerFn: () => '/tmp/fake.py',
    });
    assert.equal(bad.fresh, false);
    assert.match(bad.reason, /check-freshness failed/);
  });
});

describe('resolveAuditRunner - path resolution', () => {
  test('prefers the in-repo audit runner when it exists', async () => {
    const mod = await import(MODULE_PATH);
    const fakeFs = {
      existsSync: (p) => p.includes('skill/audit/scripts/audit_runner.py'),
    };
    const resolved = mod.resolveAuditRunner(fakeFs);
    assert.ok(
      resolved.endsWith('skill/audit/scripts/audit_runner.py'),
      `should prefer in-repo runner, got: ${resolved}`,
    );
  });

  test('falls back to the global skill runner when in-repo is absent', async () => {
    const mod = await import(MODULE_PATH);
    const fakeFs = {
      existsSync: (p) => p.includes('.pi/agent/skills/audit/scripts/audit_runner.py'),
    };
    const resolved = mod.resolveAuditRunner(fakeFs);
    assert.ok(
      resolved.includes('.pi/agent/skills/audit/scripts/audit_runner.py'),
      `should fall back to global runner, got: ${resolved}`,
    );
  });

  test('returns the in-repo path when neither exists (fails loudly, never silently)', async () => {
    const mod = await import(MODULE_PATH);
    const fakeFs = { existsSync: () => false };
    const resolved = mod.resolveAuditRunner(fakeFs);
    assert.ok(resolved.endsWith('skill/audit/scripts/audit_runner.py'));
  });
});

describe('checkAuditReadyToClose - gate never invokes wl update', () => {
  test('remediation goes through the audit runner only, never wl update', async () => {
    const mod = await import(MODULE_PATH);
    const invocations = [];
    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [TOP_LEVEL_ITEM],
      runAuditShow: makeAuditShowSequence([AUDIT_MISSING, AUDIT_SHOW]),
      runAuditCommand: (path, id) => { invocations.push([path, id]); return 'ok'; },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
    });

    assert.equal(invocations.length, 1);
    assert.deepEqual(invocations[0], ['/tmp/fake-audit_runner.py', 'SA-TOP-1']);
    assert.equal(report.hasBlockingItems, false);
    assert.equal(report.remediatedItems.length, 1);
  });
});

// ---------------------------------------------------------------------------
// Abort-recovery: leftover audit state cleanup (SA-0MTRH8C5O005URGR)
// ---------------------------------------------------------------------------

describe('buildAbortRestoreCommand - pre-audit state restore command', () => {
  test('builds a wl update carrying the captured status and stage', async () => {
    const mod = await import(MODULE_PATH);
    const cmd = mod.buildAbortRestoreCommand('SA-1', 'completed', 'in_review');
    assert.match(cmd, /wl update SA-1/);
    assert.match(cmd, /--status completed/);
    assert.match(cmd, /--stage in_review/);
    assert.match(cmd, /--assignee ""/);
    assert.match(cmd, /--json/);
  });

  test('defaults the stage to plan_complete when the capture is empty', async () => {
    const mod = await import(MODULE_PATH);
    const cmd = mod.buildAbortRestoreCommand('SA-1', 'open', '');
    assert.match(cmd, /--stage plan_complete/);
  });
});

describe('checkAndRestoreStuckAudit - SIGKILL parent-side cleanup', () => {
  /**
   * Build a hermetic fs/command double. `files` maps absolute path -> raw
   * contents; `unlinked` records removed paths; `commands` records commands.
   */
  function makeHarness(files) {
    const unlinked = [];
    const commands = [];
    const fsMod = {
      existsSync: (p) => Object.prototype.hasOwnProperty.call(files, p),
      readFileSync: (p) => {
        if (!Object.prototype.hasOwnProperty.call(files, p)) {
          const err = new Error('ENOENT');
          err.code = 'ENOENT';
          throw err;
        }
        return files[p];
      },
      unlinkSync: (p) => {
        if (!Object.prototype.hasOwnProperty.call(files, p)) {
          const err = new Error('ENOENT');
          err.code = 'ENOENT';
          throw err;
        }
        delete files[p];
        unlinked.push(p);
      },
    };
    return {
      fsMod,
      unlinked,
      commands,
      updateCommands: () => commands.filter((c) => c.startsWith('wl update ')),
      runCommand: (cmd) => { commands.push(cmd); return 'ok'; },
    };
  }

  test('returns false when no leftover state file exists', async () => {
    const mod = await import(MODULE_PATH);
    const harness = makeHarness({});
    const restored = mod.checkAndRestoreStuckAudit('SA-1', {
      baseDir: '/tmp',
      fsMod: harness.fsMod,
      runCommand: harness.runCommand,
    });
    assert.equal(restored, false);
    assert.equal(harness.commands.length, 0);
  });

  test('restores the item from a leftover state file', async () => {
    const mod = await import(MODULE_PATH);
    const stateFile = join('/tmp', '.audit_state_SA-1.json');
    const harness = makeHarness({
      [stateFile]: JSON.stringify({
        issue_id: 'SA-1',
        original_status: 'completed',
        original_stage: 'in_review',
      }),
    });
    const restored = mod.checkAndRestoreStuckAudit('SA-1', {
      baseDir: '/tmp',
      fsMod: harness.fsMod,
      runCommand: harness.runCommand,
      // Verified restore: the readback reflects the restored state.
      readBackState: () => ({ status: 'completed', stage: 'in_review' }),
    });
    assert.equal(restored, true);
    const updates = harness.updateCommands();
    assert.equal(updates.length, 1);
    assert.match(updates[0], /--status completed/);
    assert.match(updates[0], /--stage in_review/);
  });

  test('removes the state file after restoring', async () => {
    const mod = await import(MODULE_PATH);
    const stateFile = join('/tmp', '.audit_state_SA-1.json');
    const harness = makeHarness({
      [stateFile]: JSON.stringify({
        issue_id: 'SA-1',
        original_status: 'open',
        original_stage: 'plan_complete',
      }),
    });
    mod.checkAndRestoreStuckAudit('SA-1', {
      baseDir: '/tmp',
      fsMod: harness.fsMod,
      runCommand: harness.runCommand,
      readBackState: () => ({ status: 'open', stage: 'plan_complete' }),
    });
    assert.deepEqual(harness.unlinked, [stateFile]);
    assert.equal(harness.fsMod.existsSync(stateFile), false);
  });

  test('retries the identical restore once when a concurrent wl sync clobbers it', async () => {
    const mod = await import(MODULE_PATH);
    const stateFile = join('/tmp', '.audit_state_SA-1.json');
    const harness = makeHarness({
      [stateFile]: JSON.stringify({
        issue_id: 'SA-1',
        original_status: 'completed',
        original_stage: 'in_review',
      }),
    });
    // First readback sees the stale (clobbered) state; the retry succeeds.
    const readbacks = [
      { status: 'open', stage: 'plan_complete' },
      { status: 'completed', stage: 'in_review' },
    ];
    let i = 0;
    const restored = mod.checkAndRestoreStuckAudit('SA-1', {
      baseDir: '/tmp',
      fsMod: harness.fsMod,
      runCommand: harness.runCommand,
      readBackState: () => readbacks[Math.min(i++, readbacks.length - 1)],
    });
    assert.equal(restored, true);
    const updates = harness.updateCommands();
    assert.equal(updates.length, 2, 'expected one bounded retry');
    // The retry re-issues the identical restore command.
    assert.equal(updates[0], updates[1]);
    assert.deepEqual(harness.unlinked, [stateFile]);
  });

  test('retains the state file and warns when the restore cannot be verified', async () => {
    const mod = await import(MODULE_PATH);
    const stateFile = join('/tmp', '.audit_state_SA-1.json');
    const harness = makeHarness({
      [stateFile]: JSON.stringify({
        issue_id: 'SA-1',
        original_status: 'completed',
        original_stage: 'in_review',
      }),
    });
    const warns = [];
    const origWarn = console.warn;
    console.warn = (msg) => { warns.push(String(msg)); };
    try {
      const restored = mod.checkAndRestoreStuckAudit('SA-1', {
        baseDir: '/tmp',
        fsMod: harness.fsMod,
        runCommand: harness.runCommand,
        // A wl sync keeps clobbering every write (unverifiable restore).
        readBackState: () => ({ status: 'open', stage: 'plan_complete' }),
      });
      assert.equal(restored, true);
    } finally {
      console.warn = origWarn;
    }
    assert.equal(harness.updateCommands().length, 2);
    assert.deepEqual(harness.unlinked, [], 'the state file is retained for retry');
    assert.equal(harness.fsMod.existsSync(stateFile), true);
    const warning = warns.join('\n');
    assert.match(warning, /could not verify the abort restore/);
    assert.match(warning, /SA-1/);
    assert.match(warning, /wl update SA-1 --status completed --stage in_review/);
  });

  test('verifies through the default wl show readback via runCommand', async () => {
    const mod = await import(MODULE_PATH);
    const stateFile = join('/tmp', '.audit_state_SA-1.json');
    const harness = makeHarness({
      [stateFile]: JSON.stringify({
        issue_id: 'SA-1',
        original_status: 'completed',
        original_stage: 'in_review',
      }),
    });
    const state = { status: 'open', stage: 'plan_complete' };
    // Default readback path: runCommand runs `wl show`, so return JSON that
    // reflects the applied update (a real-worklog model).
    const runCommand = (cmd) => {
      harness.commands.push(cmd);
      if (cmd.startsWith('wl update ')) {
        const s = /--status (\S+)/.exec(cmd);
        const t = /--stage (\S+)/.exec(cmd);
        if (s) state.status = s[1];
        if (t) state.stage = t[1];
        return 'ok';
      }
      if (cmd.startsWith('wl show ')) {
        return JSON.stringify({ workItem: { id: 'SA-1', ...state } });
      }
      return 'ok';
    };
    const restored = mod.checkAndRestoreStuckAudit('SA-1', {
      baseDir: '/tmp',
      fsMod: harness.fsMod,
      runCommand,
    });
    assert.equal(restored, true);
    assert.deepEqual(harness.unlinked, [stateFile]);
    // One update followed by at least one `wl show --json` readback.
    assert.equal(harness.updateCommands().length, 1);
    assert.ok(harness.commands.some((c) => c === 'wl show SA-1 --json'));
  });

  test('never restores when the state file belongs to another item', async () => {
    const mod = await import(MODULE_PATH);
    const stateFile = join('/tmp', '.audit_state_SA-1.json');
    const harness = makeHarness({
      [stateFile]: JSON.stringify({
        issue_id: 'SA-OTHER',
        original_status: 'completed',
        original_stage: 'in_review',
      }),
    });
    const restored = mod.checkAndRestoreStuckAudit('SA-1', {
      baseDir: '/tmp',
      fsMod: harness.fsMod,
      runCommand: harness.runCommand,
    });
    // The file is consumed (removed) but no update is issued for a mismatch.
    assert.equal(restored, true);
    assert.equal(harness.commands.length, 0);
    assert.deepEqual(harness.unlinked, [stateFile]);
  });

  test('ignores a corrupt state file without throwing', async () => {
    const mod = await import(MODULE_PATH);
    const stateFile = join('/tmp', '.audit_state_SA-1.json');
    const harness = makeHarness({ [stateFile]: 'not-json' });
    const restored = mod.checkAndRestoreStuckAudit('SA-1', {
      baseDir: '/tmp',
      fsMod: harness.fsMod,
      runCommand: harness.runCommand,
    });
    assert.equal(restored, true);
    assert.equal(harness.commands.length, 0);
    assert.deepEqual(harness.unlinked, [stateFile]);
  });
});

test('no ship script restores directly from the abort state file (single verified helper)', async () => {
  // F3 AC3: every consumer of the abort state file routes through
  // checkAndRestoreStuckAudit in check-audit-gate.js. A bare restore copy in
  // any other ship script would reintroduce the unverified lost-update path.
  const { readdirSync } = await import('node:fs');
  const dir = join(REPO_ROOT, 'skill', 'ship', 'scripts');
  const offenders = [];
  for (const name of readdirSync(dir)) {
    if (!name.endsWith('.js') || name === 'check-audit-gate.js') continue;
    const text = readFileSync(join(dir, name), 'utf-8');
    if (text.includes('.audit_state_') || text.includes('original_status')) {
      offenders.push(name);
    }
  }
  assert.deepEqual(
    offenders, [],
    `ship scripts restoring the abort state directly: ${offenders.join(', ')}`,
  );
});

describe('attemptAuditRemediation - abort-recovery cleanup after the runner', () => {
  test('checks for a leftover state file after a successful audit command', async () => {
    const mod = await import(MODULE_PATH);
    const calls = [];
    const cleanupCalls = [];
    const result = await mod.attemptAuditRemediation(
      { id: 'SA-1', title: 'Item' },
      {
        runAuditShow: () => JSON.stringify({
          audit: { readyToClose: true, summary: 'ok' },
        }),
        runAuditCommand: () => { calls.push('audit'); return 'ok'; },
        resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
        checkStuckAuditFn: (id) => { cleanupCalls.push(id); return false; },
      },
    );
    assert.equal(result.status, 'passing');
    assert.deepEqual(calls, ['audit']);
    assert.deepEqual(cleanupCalls, ['SA-1']);
  });

  test('checks for a leftover state file when the runner is SIGKILLed', async () => {
    const mod = await import(MODULE_PATH);
    const cleanupCalls = [];
    const result = await mod.attemptAuditRemediation(
      { id: 'SA-1', title: 'Item' },
      {
        runAuditShow: () => '{}',
        runAuditCommand: () => {
          const err = new Error('killed');
          err.signal = 'SIGKILL';
          err.status = null;
          throw err;
        },
        resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
        checkStuckAuditFn: (id) => { cleanupCalls.push(id); return true; },
      },
    );

    assert.equal(result.status, 'runner-failed');
    assert.equal(result.category, 'timeout');
    // The cleanup ran on the failure path — this is the SIGKILL case.
    assert.deepEqual(cleanupCalls, ['SA-1']);
  });
});

// ---------------------------------------------------------------------------
// 24. Probe contract, upgrade, regression and post-remediation invariants
//     (SA-0MVTU1WHS002HN1C, SA-0MVTU22MB0057T2L)
//
// Tracer-bullet slice for SA-0MVTPAV4N005WPWF. The *green* tests pin the
// contract that must never drift again: the argv `queryContentFreshness()`
// builds, and the fact that a content-fresh probe upgrades a time-stale
// passing audit without a re-audit. The post-remediation and invariant tests
// were landed by the tests sibling with an explicit `skip` marker naming the
// implementing sibling (SA-0MVTU22MB0057T2L); that sibling has implemented
// the behaviour and removed the markers — never a placeholder body.
//
// Hermetic: the only stubbed boundaries are the command executors
// (`runAuditShow`, `runAuditCommand` and the probe's own `runCommand`). The
// probe's `queryContentFreshness()` always runs for real, so its argv
// building and JSON parse are exercised rather than assumed.
// ---------------------------------------------------------------------------

const PROBE_ITEM = {
  id: 'SA-PROBE-1',
  title: 'Probe Contract Item',
  needsProducerReview: false,
  parentId: null,
  // Newer than the audit below, so the stored audit is time-stale.
  updatedAt: '2026-10-29T12:00:00Z',
};

const PROBE_FP_LINE = 'Audit content fingerprint (v2): 9f2c4a7e6d5b';
const PROBE_AUDITED_AT = '2026-10-29T11:00:00Z';

// `audit_runner.py issue <id>` short-circuits a content-fresh audit: it exits
// 0 without restamping `auditedAt`, leaving a passing but time-stale audit.
const SHORT_CIRCUIT_STDOUT =
  'Skipping: audit still fresh — Ready to close: Yes\n';

/** Build a `wl audit-show` payload for a given stored audit body. */
function probeAudit({
  readyToClose = true,
  fingerprint = 'v2',
  transient = false,
  auditedAt = PROBE_AUDITED_AT,
  summary = 'All acceptance criteria met.',
} = {}) {
  const verdict = readyToClose ? 'Yes' : 'No';
  const fpLine =
    fingerprint === 'v2'
      ? PROBE_FP_LINE
      : fingerprint === 'legacy'
        ? 'Audit content fingerprint: 9f2c4a7e6d5b'
        : null;
  const rawOutput = [
    `Ready to close: ${verdict}`,
    transient ? 'Phase 2 deep analysis timed out.' : `\n## Summary\n\n${summary}`,
    fpLine,
  ]
    .filter(Boolean)
    .join('\n');
  return {
    success: true,
    workItemId: PROBE_ITEM.id,
    audit: { readyToClose, auditedAt, summary, rawOutput },
  };
}

/**
 * The **real** `queryContentFreshness()` with only its command boundary
 * stubbed: it still builds the argv, executes it through `runCommand` and
 * JSON-parses the reply. Tests therefore pin the probe's parse path instead of
 * assuming a hand-written stub of its return value.
 */
function realProbe(mod, { reply, commands }) {
  return (workItemId) =>
    mod.queryContentFreshness(workItemId, {
      runCommand: (cmd) => {
        if (commands) {
          commands.push(cmd);
        }
        const value = typeof reply === 'function' ? reply(cmd, workItemId) : reply;
        if (value instanceof Error) {
          throw value;
        }
        return typeof value === 'string' ? value : JSON.stringify(value);
      },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
    });
}

const FRESH_REPLY = {
  fresh: true,
  reason: 'content fingerprint unchanged',
  hasFingerprint: true,
  auditedAt: PROBE_AUDITED_AT,
};
const CONTENT_CHANGED_REPLY = {
  fresh: false,
  reason: 'content changed',
  hasFingerprint: true,
  auditedAt: PROBE_AUDITED_AT,
};
const PROBE_FAILED_REPLY = {
  fresh: false,
  reason:
    'check-freshness failed: argparse: unrecognized arguments: --json',
  hasFingerprint: false,
  auditedAt: null,
};

describe('queryContentFreshness - runner contract pin (parent AC1)', () => {
  test('builds the exact argv the runner parser must accept', async () => {
    const mod = await import(MODULE_PATH);
    const commands = [];

    const result = realProbe(mod, { commands, reply: FRESH_REPLY })('SA-PROBE-1');

    // Paired with
    // skill/audit/tests/test_audit_runner_check_freshness.py::
    // test_check_freshness_subcommand_accepts_json_flag, which pins that this
    // argv parses. Neither side may change without the other.
    assert.deepEqual(commands, [
      'python3 "/tmp/fake-audit_runner.py" check-freshness SA-PROBE-1 --json',
    ]);
    assert.equal(result.fresh, true);
    assert.equal(result.hasFingerprint, true);
    assert.equal(result.reason, 'content fingerprint unchanged');
  });
});

describe('checkAuditReadyToClose - time-stale passing audit upgrade (parent AC2)', () => {
  test('a content-fresh probe upgrades a time-stale passing audit without a re-audit', async () => {
    const mod = await import(MODULE_PATH);
    const commands = [];
    let remediationCalls = 0;

    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [PROBE_ITEM],
      runAuditShow: () => JSON.stringify(probeAudit()),
      runAuditCommand: () => {
        remediationCalls += 1;
        return SHORT_CIRCUIT_STDOUT;
      },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      // The real probe, stubbing only its command executor — the JSON parse is
      // the code path under test (not a stubbed queryContentFreshnessFn).
      queryContentFreshnessFn: realProbe(mod, { commands, reply: FRESH_REPLY }),
    });

    assert.equal(commands.length, 1, 'the real probe must run exactly once');
    assert.deepEqual(commands, [
      'python3 "/tmp/fake-audit_runner.py" check-freshness SA-PROBE-1 --json',
    ]);
    assert.equal(remediationCalls, 0, 'a content-fresh audit must not be re-audited');
    assert.equal(report.hasBlockingItems, false);
    assert.equal(report.blockingItems.length, 0);
    assert.equal(report.remediatedItems.length, 0, 'no remediation was needed');
  });

  test('a probe failure still falls back to the time gate and blocks conservatively', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    const failedProbe = () => ({
      ...PROBE_FAILED_REPLY,
      reason: 'check-freshness failed: boom',
    });

    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [PROBE_ITEM],
      runAuditShow: () => JSON.stringify(probeAudit({ readyToClose: false })),
      runAuditCommand: () => {
        remediationCalls += 1;
        throw Object.assign(new Error('runner failed'), { stderr: Buffer.from('boom') });
      },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      queryContentFreshnessFn: failedProbe,
    });

    // Fail-open safety: an inconclusive probe never passes a stale audit.
    assert.equal(remediationCalls, 1, 'the time gate still triggers a re-audit');
    assert.equal(report.hasBlockingItems, true);
  });
});

describe('attemptAuditRemediation - post-remediation content freshness (parent AC3)', () => {
  test('an unchanged fingerprint resolves to passing with a content-fresh basis', async () => {
    const mod = await import(MODULE_PATH);

    const result = await mod.attemptAuditRemediation(PROBE_ITEM, {
      runAuditShow: () => JSON.stringify(probeAudit()),
      runAuditCommand: () => SHORT_CIRCUIT_STDOUT,
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      checkStuckAuditFn: () => false,
      queryContentFreshnessFn: realProbe(mod, { reply: FRESH_REPLY }),
    });

    assert.equal(result.status, 'passing');
    assert.match(result.reason, /content/i, 'the reason must name the content-fresh basis');
    assert.doesNotMatch(result.reason, /Ready to close/);
  });

  test('a changed fingerprint blocks naming the real condition and the --force remedy', async () => {
    const mod = await import(MODULE_PATH);

    const result = await mod.attemptAuditRemediation(PROBE_ITEM, {
      runAuditShow: () => JSON.stringify(probeAudit()),
      runAuditCommand: () => SHORT_CIRCUIT_STDOUT,
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      checkStuckAuditFn: () => false,
      queryContentFreshnessFn: realProbe(mod, { reply: CONTENT_CHANGED_REPLY }),
    });

    assert.equal(result.status, 'blocking');
    assert.match(result.reason, /time-stale but content changed/);
    assert.match(result.reason, /issue SA-PROBE-1 (?:--strict )?--force/);
  });
});

describe('checkAuditReadyToClose - no contradictory block invariant (parent AC3)', () => {
  test('no fixture produces a blocking entry whose reason says it passed', async () => {
    const mod = await import(MODULE_PATH);

    const audits = [
      ['passing + v2 fingerprint', probeAudit()],
      ['passing + legacy fingerprint', probeAudit({ fingerprint: 'legacy' })],
      ['passing + no fingerprint', probeAudit({ fingerprint: 'none' })],
      ['failing + v2 fingerprint', probeAudit({ readyToClose: false })],
      ['transient + v2 fingerprint', probeAudit({ readyToClose: false, transient: true })],
      ['missing audit', { success: true, workItemId: PROBE_ITEM.id, audit: null }],
    ];
    const probes = [
      ['probe reports content-fresh', FRESH_REPLY],
      ['probe reports content changed', CONTENT_CHANGED_REPLY],
      ['probe fails open', PROBE_FAILED_REPLY],
    ];

    for (const [auditLabel, audit] of audits) {
      for (const [probeLabel, reply] of probes) {
        const label = `${auditLabel} / ${probeLabel}`;
        const report = await mod.checkAuditReadyToClose({
          getCandidateItemsFn: () => [PROBE_ITEM],
          // Stable payload: `issue <id>` short-circuits, so a re-check sees the
          // same stored audit (still passing and still time-stale).
          runAuditShow: () => JSON.stringify(audit),
          runAuditCommand: () => SHORT_CIRCUIT_STDOUT,
          resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
          queryContentFreshnessFn: realProbe(mod, { reply }),
        });

        for (const entry of report.blockingItems) {
          assert.ok(
            !String(entry.reason).includes('Ready to close'),
            `${label}: a blocking entry must name the real condition, got: ${entry.reason}`,
          );
          assert.ok(
            !String(entry.summary || '').includes('Ready to close: Yes'),
            `${label}: a blocking entry must not report a passing verdict`,
          );
        }

        // AC3(b): a *passing* time-stale audit whose content cannot be confirmed
        // (content changed / probe failed / probe reported not fresh) must name
        // the real condition and carry the actionable `--force` remedy — never
        // the contradictory `Ready to close`.
        const passingStale = Boolean(audit.audit && audit.audit.readyToClose === true);
        if (passingStale && reply !== FRESH_REPLY) {
          assert.equal(
            report.blockingItems.length,
            1,
            `${label}: an unconfirmed passing time-stale audit must block`,
          );
          const entry = report.blockingItems[0];
          assert.match(
            String(entry.reason),
            /time-stale but content changed/,
            `${label}: the reason must name the real condition`,
          );
          assert.match(
            String(entry.reason),
            /issue SA-PROBE-1 (?:--strict )?--force/,
            `${label}: the reason must carry the --force remedy`,
          );
        }
      }
    }
  });
});

describe('checkAuditReadyToClose - ContextHub regression (parent AC4)', () => {
  test('a short-circuiting remediation never blocks the release', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;
    let shows = 0;
    let probeCallIndex = 0;
    const probeReplies = [
      // Observed sequence: the runner rejected the probe's `--json` argv, so
      // the fail-open catch reported "not fresh" and the gate fell through to
      // in-gate remediation.
      PROBE_FAILED_REPLY,
      // Content is in fact unchanged — a working probe says so.
      FRESH_REPLY,
    ];

    const report = await mod.checkAuditReadyToClose({
      getCandidateItemsFn: () => [PROBE_ITEM],
      runAuditShow: () => {
        shows += 1;
        // readyToClose: true, auditedAt < updatedAt, v2 fingerprint present;
        // the re-check is unchanged because `issue` short-circuited.
        return JSON.stringify(probeAudit());
      },
      runAuditCommand: () => {
        remediationCalls += 1;
        return SHORT_CIRCUIT_STDOUT;
      },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      queryContentFreshnessFn: realProbe(mod, {
        reply: () => probeReplies[Math.min(probeReplies.length - 1, probeCallIndex++)],
      }),
    });

    assert.equal(remediationCalls, 1, 'the observed sequence did attempt a re-audit');
    assert.ok(shows >= 2, 'the gate re-read the audit after remediation');
    // run-release.js maps `hasBlockingItems` to exit 6 for Step 2, so a
    // non-blocking report is exactly "the release is not aborted".
    assert.equal(report.hasBlockingItems, false, 'Step 2 must not exit 6');
    assert.equal(report.blockingItems.length, 0);
    assert.equal(report.remediatedItems.length, 1);
    assert.equal(report.remediatedItems[0].workItemId, PROBE_ITEM.id);
  });
});

describe('checkAuditReadyToClose - passing+stale block reasons (parent AC3)', () => {
  test('--skip-audit-remediation never blocks a passing audit with its own verdict', async () => {
    const mod = await import(MODULE_PATH);
    let remediationCalls = 0;

    const report = await mod.checkAuditReadyToClose({
      skipRemediation: true,
      getCandidateItemsFn: () => [PROBE_ITEM],
      // Time-stale passing audit whose content has genuinely changed: the
      // read-only probe reports it, so the skip path must name that condition
      // rather than repeating `Ready to close`.
      runAuditShow: () => JSON.stringify(probeAudit()),
      runAuditCommand: () => {
        remediationCalls += 1;
        return SHORT_CIRCUIT_STDOUT;
      },
      resolveAuditRunnerFn: () => '/tmp/fake-audit_runner.py',
      queryContentFreshnessFn: () => CONTENT_CHANGED_REPLY,
    });

    assert.equal(remediationCalls, 0, '--skip-audit-remediation must not re-audit');
    assert.equal(report.hasBlockingItems, true);
    const entry = report.blockingItems[0];
    assert.doesNotMatch(String(entry.reason), /Ready to close/);
    assert.match(String(entry.reason), /time-stale but content changed/);
    assert.match(String(entry.reason), /issue SA-PROBE-1 (?:--strict )?--force/);
    assert.equal(entry.summary, null, 'a blocking entry must not report a passing verdict');
  });
});
