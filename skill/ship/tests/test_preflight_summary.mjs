/**
 * Tests for preflight-summary.js — the ship skill's initial read-only
 * pre-release readiness summary step.
 *
 * Covers:
 *   - audit-plan summarisation (missing / stale / transient / failing /
 *     errors) and item-list preservation;
 *   - producer-review summarisation (top-level only; true/null/undefined
 *     count as unreviewed, false as reviewed);
 *   - the combined summary packet (version bump + readiness counts + item
 *     lists + recommended next step);
 *   - fail-safe behaviour when either readiness boundary throws (warning,
 *     never throws, still renders the bump packet);
 *   - the read-only contract and reuse of the shared boundaries;
 *   - the SKILL.md ordering contract: the summary step is documented before
 *     the gating checks and names the script.
 *
 * Node.js built-in `node --test` runner; no network, no live worklog, no real
 * git state.
 */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const MODULE_PATH = join(__dirname, '..', 'scripts', 'release', 'preflight-summary.js');
const SKILL_PATH = join(__dirname, '..', 'SKILL.md');

const {
  AUDIT_NEED_KINDS,
  summariseAuditPlan,
  summariseProducerReview,
  gatherReadiness,
  renderPreflightSummary,
  runPreflightSummary,
} = await import(MODULE_PATH);

const SKILL_TEXT = readFileSync(SKILL_PATH, 'utf-8');

// ── Fixtures ─────────────────────────────────────────────────────────────────

const AUDIT_PLAN = {
  toRefresh: [
    { id: 'SA-MISS1', title: 'Missing audit item', kind: 'missing' },
    { id: 'SA-STALE1', title: 'Stale audit item', kind: 'stale' },
    { id: 'SA-TRANS1', title: 'Transient audit item', kind: 'transient' },
  ],
  fresh: [
    { id: 'SA-FRESH1', title: 'Fresh audit item' },
  ],
  failing: [
    { id: 'SA-FAIL1', title: 'Failing verdict item', reason: 'Ready to close: No' },
  ],
  errors: [
    { id: 'SA-ERR1', title: 'Query error item', reason: 'wl audit-show failed' },
  ],
};

const TOP_LEVEL_ITEMS = [
  {
    id: 'SA-REV1',
    title: 'Already reviewed item',
    needsProducerReview: false,
    parentId: null,
  },
  {
    id: 'SA-HOLD1',
    title: 'Held item',
    needsProducerReview: true,
    parentId: null,
  },
  {
    id: 'SA-UNK1',
    title: 'Unknown review flag item',
    needsProducerReview: null,
    parentId: null,
  },
  {
    id: 'SA-CHILD1',
    title: 'Child item with flag',
    needsProducerReview: true,
    parentId: 'SA-HOLD1',
  },
];

const BUMP_RESULT = {
  candidates: [
    { id: 'SA-REV1', title: 'Already reviewed item', issueType: 'feature', priority: 'high', impact: 'Users can do a new thing.', descriptionExcerpt: 'excerpt' },
    { id: 'SA-HOLD1', title: 'Held item', issueType: 'bug', priority: 'medium', impact: 'Users stop seeing a crash.', descriptionExcerpt: 'excerpt' },
  ],
  currentVersion: '0.3.1',
  proposals: { patch: '0.3.2', minor: '0.4.0', major: '1.0.0' },
  proposedBump: 'patch',
  warning: null,
  packet: [
    '# Version bump review packet',
    '',
    'Current version: 0.3.1',
    'Proposed bump: patch (default — the agent judges from the evidence below)',
    '',
    '## Candidate outcomes',
    '',
    '| Bump | Version |',
    '| --- | --- |',
    '| patch | 0.3.2 |',
    '| minor | 0.4.0 |',
    '| major | 1.0.0 |',
    '',
    '## Release candidates (2)',
    '',
  ].join('\n'),
};

// ── Audit plan summarisation ─────────────────────────────────────────────────

describe('summariseAuditPlan', () => {
  it('counts every audit bucket and preserves the item lists', () => {
    const summary = summariseAuditPlan(AUDIT_PLAN);

    assert.equal(summary.total, 6);
    assert.equal(summary.fresh, 1);
    assert.equal(summary.needAudit, 3);
    assert.equal(summary.failing, 1);
    assert.equal(summary.errors, 1);
    assert.equal(summary.auditNotReady, 5);
    assert.deepEqual(summary.byKind.missing.map((i) => i.id), ['SA-MISS1']);
    assert.deepEqual(summary.byKind.stale.map((i) => i.id), ['SA-STALE1']);
    assert.deepEqual(summary.byKind.transient.map((i) => i.id), ['SA-TRANS1']);
    assert.deepEqual(summary.failingItems.map((i) => i.id), ['SA-FAIL1']);
    assert.deepEqual(summary.errorItems.map((i) => i.id), ['SA-ERR1']);
    assert.deepEqual([...AUDIT_NEED_KINDS], ['missing', 'stale', 'transient']);
  });

  it('tolerates an empty or partial plan without throwing', () => {
    const empty = summariseAuditPlan();
    assert.equal(empty.total, 0);
    assert.equal(empty.needAudit, 0);
    assert.equal(empty.failing, 0);
    assert.equal(empty.errors, 0);

    const partial = summariseAuditPlan({ toRefresh: [{ id: 'X', title: 'X' }] });
    assert.equal(partial.needAudit, 1);
    assert.equal(partial.byKind.unknown.length, 1, 'unknown kind is preserved, never dropped');
  });
});

// ── Producer-review summarisation ────────────────────────────────────────────

describe('summariseProducerReview', () => {
  it('counts top-level items by flag, treating true/null/undefined as unreviewed', () => {
    const summary = summariseProducerReview(TOP_LEVEL_ITEMS);

    assert.equal(summary.total, 3, 'children are excluded from the top-level count');
    assert.equal(summary.reviewed, 1);
    assert.equal(summary.notReviewed, 2);
    assert.deepEqual(
      summary.blockingItems.map((i) => i.id).sort(),
      ['SA-HOLD1', 'SA-UNK1'],
    );
    const unknown = summary.blockingItems.find((i) => i.id === 'SA-UNK1');
    assert.match(unknown.reason, /unknown/i);
  });

  it('reports zero outstanding when every top-level item is reviewed', () => {
    const summary = summariseProducerReview([
      { id: 'SA-A', title: 'A', needsProducerReview: false, parentId: null },
    ]);
    assert.equal(summary.total, 1);
    assert.equal(summary.reviewed, 1);
    assert.equal(summary.notReviewed, 0);
    assert.deepEqual(summary.blockingItems, []);
  });

  it('tolerates a non-array input', () => {
    const summary = summariseProducerReview(null);
    assert.equal(summary.total, 0);
    assert.equal(summary.notReviewed, 0);
  });
});

// ── Combined summary ─────────────────────────────────────────────────────────

describe('runPreflightSummary', () => {
  it('combines the version bump packet with readiness counts and item lists', () => {
    const sink = { messages: [], logWarning: (m) => sink.messages.push(m) };
    const result = runPreflightSummary({
      bumpPreflightFn: (opts) => {
        // No warning, just return the fixture; honour the injected sink shape.
        assert.equal(typeof opts.logWarning, 'function');
        return BUMP_RESULT;
      },
      planAuditRefreshFn: () => AUDIT_PLAN,
      getTopLevelCandidatesFn: () => TOP_LEVEL_ITEMS,
      logWarning: sink.logWarning,
    });

    assert.equal(result.bump.currentVersion, '0.3.1');
    assert.equal(result.audit.needAudit, 3);
    assert.equal(result.audit.failing, 1);
    assert.equal(result.producerReview.notReviewed, 2);
    assert.equal(result.warning, null);
    assert.equal(sink.messages.length, 0);

    const { packet } = result;
    assert.match(packet, /^# Pre-release preflight summary/);
    assert.match(packet, /## Version bump/);
    assert.match(packet, /Current version: 0\.3\.1/);
    assert.match(packet, /\| minor \| 0\.4\.0 \|/);
    assert.match(packet, /\| Release candidates \(`stage: in_review`\) \| 2 \|/);
    assert.match(packet, /\| Need an audit \(missing\/stale\/transient\) \| 3 \|/);
    assert.match(packet, /\| Genuine failing audit verdicts \| 1 \|/);
    assert.match(packet, /\| Not yet producer reviewed \(flag true\/unknown\) \| 2 \|/);
    assert.match(packet, /SA-MISS1/);
    assert.match(packet, /Missing audit item \(SA-MISS1\)/);
    assert.match(packet, /SA-FAIL1/);
    assert.match(packet, /Held item \(SA-HOLD1\)/);
    assert.match(packet, /Remediation is required before starting the full release/);
    assert.doesNotMatch(packet, /no pre-release remediation is outstanding/i);
  });

  it('reports a clean readiness state when nothing needs remediation', () => {
    const result = runPreflightSummary({
      bumpPreflightFn: () => BUMP_RESULT,
      planAuditRefreshFn: () => ({ toRefresh: [], fresh: [{ id: 'A', title: 'A' }], failing: [], errors: [] }),
      getTopLevelCandidatesFn: () => [
        { id: 'SA-A', title: 'A', needsProducerReview: false, parentId: null },
      ],
      logWarning: () => {},
    });

    assert.match(result.packet, /No pre-release remediation is outstanding/);
    assert.match(result.packet, /None — every release candidate has a current passing audit/);
    assert.match(result.packet, /None — every top-level candidate has been producer reviewed/);
  });

  it('fails safe with a warning when the audit query throws, still rendering the bump packet', () => {
    const messages = [];
    const result = runPreflightSummary({
      bumpPreflightFn: () => BUMP_RESULT,
      planAuditRefreshFn: () => {
        throw new Error('audit queue exploded');
      },
      getTopLevelCandidatesFn: () => TOP_LEVEL_ITEMS,
      logWarning: (m) => messages.push(m),
    });

    assert.equal(result.audit, null);
    assert.match(result.warning, /could not evaluate the audit backlog/i);
    assert.match(result.warning, /audit queue exploded/);
    assert.equal(messages.length, 1);
    assert.match(result.packet, /\| Audit readiness \| unavailable \|/);
    assert.match(result.packet, /Current version: 0\.3\.1/);
    assert.match(result.packet, /Some readiness checks could not be read/);
  });

  it('fails safe when the producer-review boundary returns a non-list', () => {
    const result = runPreflightSummary({
      bumpPreflightFn: () => BUMP_RESULT,
      planAuditRefreshFn: () => AUDIT_PLAN,
      getTopLevelCandidatesFn: () => ({ workItems: [] }),
      logWarning: () => {},
    });

    assert.equal(result.producerReview, null);
    assert.match(result.warning, /could not evaluate producer-review status/i);
    assert.match(result.packet, /\| Producer-review status \| unavailable \|/);
  });

  it('records a bump-preflight warning in the combined warning', () => {
    const messages = [];
    const result = runPreflightSummary({
      bumpPreflightFn: () => ({
        ...BUMP_RESULT,
        warning: 'No release candidates found.',
      }),
      planAuditRefreshFn: () => AUDIT_PLAN,
      getTopLevelCandidatesFn: () => [],
      logWarning: (m) => messages.push(m),
    });

    assert.match(result.warning, /No release candidates found/);
    assert.equal(messages.length, 1);
    assert.match(result.packet, /## Warning/);
  });
});

describe('gatherReadiness', () => {
  it('returns both summaries through the injected boundaries', () => {
    const { audit, producerReview, warnings } = gatherReadiness({
      planAuditRefreshFn: () => AUDIT_PLAN,
      getTopLevelCandidatesFn: () => TOP_LEVEL_ITEMS,
    });
    assert.equal(audit.needAudit, 3);
    assert.equal(producerReview.notReviewed, 2);
    assert.deepEqual(warnings, []);
  });
});

describe('renderPreflightSummary', () => {
  it('handles a missing bump packet gracefully', () => {
    const text = renderPreflightSummary({ bump: {} });
    assert.match(text, /version bump packet unavailable/);
    assert.match(text, /Audit readiness \| unavailable/);
  });
});

// ── Read-only contract ───────────────────────────────────────────────────────

describe('read-only contract', () => {
  it('performs no mutation and reuses the shared boundaries', () => {
    const source = readFileSync(MODULE_PATH, 'utf-8');

    for (const mutation of [
      'writeFileSync',
      'unlinkSync',
      'rmSync',
      'mkdirSync',
      'appendFileSync',
      'renameSync',
      'spawnSync',
      'execSync',
    ]) {
      assert.ok(
        !source.includes(mutation),
        `preflight-summary.js must stay read-only (found ${mutation})`,
      );
    }
    assert.doesNotMatch(source, /wl (close|update|comment|create|delete|sync|import)/);
    assert.doesNotMatch(source, /git (merge|tag|push|commit)/);

    assert.match(source, /runBumpPreflight/);
    assert.match(source, /planAuditRefresh/);
    assert.match(source, /getTopLevelCandidateItems/);
    assert.match(source, /checkProducerReviewStatus/);
    assert.doesNotMatch(source, /major \+ 1|minor \+ 1|patch \+ 1/);
  });
});

// ── Documented workflow contract ─────────────────────────────────────────────

describe('SKILL.md pre-release preflight contract', () => {
  it('documents the preflight summary step before the gating checks', () => {
    const summaryIndex = SKILL_TEXT.indexOf('## Pre-release preflight summary');
    const gatingIndex = SKILL_TEXT.indexOf('## Gating');
    assert.ok(summaryIndex > 0, 'the preflight summary section must exist');
    assert.ok(gatingIndex > 0, 'the gating section must exist');
    assert.ok(summaryIndex < gatingIndex, 'the summary must be documented before the gates');

    const section = SKILL_TEXT.slice(summaryIndex, SKILL_TEXT.indexOf('## ', summaryIndex + 3));
    assert.match(section, /preflight-summary\.js/);
    assert.match(section, /not yet (?:been )?producer reviewed/i);
    assert.match(section, /need an audit|audit/i);
    assert.match(section, /before starting the full release process/i);
    assert.match(section, /read-only/i);
  });
});
