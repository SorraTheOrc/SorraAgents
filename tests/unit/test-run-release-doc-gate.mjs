/**
 * Unit and ordering tests for the release documentation gate in
 * skill/ship/scripts/run-release.js (SA-0MXKAJC83003ZUAT, Features 1-2).
 *
 * Authored test-first: the gate is not implemented yet, so these tests pin
 * the contract the implementation children must satisfy:
 *
 *   - The gate runs after the Step 3.7 final-validation sweep and before the
 *     merge script (Release Process step 5), inside the Code Freeze window.
 *   - A documentation gate failure exits 15 and suppresses the merge plus the
 *     whole post-release tail (verify merge, notify, close, cleanup, dev sync).
 *   - The Code Freeze marker exists while the gate runs and is cleared on both
 *     success and exit 15.
 *   - `--skip-doc-review` is a wrapper-only argument (parsed, documented as an
 *     emergency-only escape, stripped before the merge script argv) that skips
 *     only the documentation gate (Features 1-2) with a loud warning while
 *     every other gate, the merge and the tail still run.
 *   - `--skip-checks` continues to bypass every gate, the documentation gate
 *     included.
 *
 * The harness runs the REAL run-release.js in a temp skill layout. Every gate
 * module is replaced by a recording stub; the release/doc-gate.js module is a
 * recording stub driven by DOC_GATE_TEST_MODE (`pass` or `fail`), so the
 * orchestration (placement, exit mapping, tail suppression, marker lifecycle)
 * is tested deterministically without a live worklog, docs or network. The
 * doc-gate module itself is unit-tested in skill/ship/tests/test_doc_gate.mjs.
 */

import { test as nodeTest, describe } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { join, dirname } from 'node:path';
import { mkdirSync, writeFileSync, readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

import { makeTempDir } from '../helpers/temp-dir.mjs';
import { hermeticGitEnv } from '../helpers/hermeticGitEnv.mjs';
import {
  DISCORD_NOTIFY_LOG_ENV,
  writeStubDiscordNotify,
} from '../helpers/release-notify-stub.mjs';
import {
  WRAPPER_USAGE,
  parseReleaseArgs,
  releaseScriptForwardArgs,
} from '../../skill/ship/scripts/run-release.js';

const __filename = fileURLToPath(import.meta.url);
const REPO_ROOT = join(dirname(__filename), '..', '..');
const RUN_RELEASE_SRC = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'run-release.js');
const TIMING_SRC = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'timing.js');
const LLM_SRC = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'llm.js');

// ── Test-first red guard (SA-0MXN5RNMS002LW7U) ───────────────────────────────
//
// The documentation gate is delivered by the implementation children
// (SA-0MXN5RUOQ001KYE1, SA-0MXN5S1N0005SA16). Until run-release.js imports the
// gate and parses `--skip-doc-review`, the tests below execute and fail RED
// as `todo` entries so the dev suite stays green. The guard clears itself as
// soon as the implementation lands, then every assertion is enforced.
const RUN_RELEASE_SOURCE = readFileSync(RUN_RELEASE_SRC, 'utf8');
const DOC_GATE_IMPLEMENTED =
  RUN_RELEASE_SOURCE.includes('--skip-doc-review') &&
  RUN_RELEASE_SOURCE.includes('doc-gate');
const RED_FIRST = !DOC_GATE_IMPLEMENTED;

/** Register a test that runs red-first (todo) until the doc gate lands. */
function test(name, fn) {
  return nodeTest(name, { todo: RED_FIRST }, fn);
}

// ── Recording gate-module stubs (no live worklog queries) ────────────────────

const STUB_HEADER = `import { appendFileSync } from 'node:fs';
const record = (line) => {
  const log = process.env.EVENT_LOG;
  if (log) appendFileSync(log, line + '\\n');
};
`;

const UNMERGED_BRANCHES_STUB = `${STUB_HEADER}
export function checkUnmergedBranches() {
  record('gate unmerged-branches');
  return { hasUnmergedBranches: false, message: '' };
}
`;

const AUDIT_GATE_STUB = `${STUB_HEADER}
import { existsSync } from 'node:fs';
import { join } from 'node:path';

export async function checkAuditReadyToClose() {
  const marker = existsSync(join(process.cwd(), '.worklog', 'code-freeze.json'));
  record('gate audit-readiness marker=' + marker);
  if (process.env.GATE_FAIL === 'audit') {
    return { hasBlockingItems: true, message: 'fixture audit-readiness failure' };
  }
  return { hasBlockingItems: false, message: '' };
}
export function getTopLevelCandidateItems() {
  record('query top-level candidates');
  return [{ id: 'SA-PARENT1', title: 'Parent One', needsProducerReview: false }];
}
export function checkProducerReviewStatus() {
  record('gate producer-review');
  return { hasBlockingItems: false, message: '' };
}
export function getCandidateItems() {
  record('query candidates');
  return [{
    id: 'SA-PARENT1',
    title: 'Parent One',
    needsProducerReview: false,
    parentId: null,
    updatedAt: '2026-01-01T00:00:00.000Z',
  }];
}
`;

const CRITICAL_ITEMS_STUB = `${STUB_HEADER}
export function checkCriticalItems() {
  record('gate critical-items');
  return { hasBlockingItems: false, message: '' };
}
`;

const WORKLOG_REFS_STUB = `${STUB_HEADER}
export function checkWorklogRefs() {
  record('gate worklog-refs');
  return { hasWorklogRefs: false, message: '' };
}
`;

const FINAL_VALIDATION_STUB = `${STUB_HEADER}
export async function checkFinalValidation() {
  record('gate final-validation');
  if (process.env.GATE_FAIL === 'final') {
    return { hasBlockingItems: true, message: 'fixture final-validation failure' };
  }
  return { hasBlockingItems: false, message: '' };
}
export function resolveChildScope(item) {
  return { ...item, children: [] };
}
export function getItemById(id) {
  return { id, title: 'Parent One', parentId: null };
}
export function getItemLifecycle() {
  return { status: 'completed', stage: 'done' };
}
export function shellQuote(value) {
  return JSON.stringify(String(value));
}
`;

const REFRESH_AUDITS_STUB = `${STUB_HEADER}
export async function runRefreshAuditsAction() {
  record('action refresh-audits');
  return 0;
}
`;

/**
 * Stub of skill/ship/scripts/release/doc-gate.js. Records whether the Code
 * Freeze marker was present when the gate ran (`marker=true`) and whether the
 * bypass flag was forwarded (`skip=<bool>`), then returns a pass or a blocking
 * failure according to DOC_GATE_TEST_MODE.
 */
const DOC_GATE_STUB = `import { appendFileSync, existsSync } from 'node:fs';
import { join } from 'node:path';

const record = (line) => {
  const log = process.env.EVENT_LOG;
  if (log) appendFileSync(log, line + '\\n');
};

export const DOC_GATE_EXIT_CODE = 15;

export async function runDocGate(options = {}) {
  const root = options.projectRoot || process.cwd();
  const markerPresent = existsSync(join(root, '.worklog', 'code-freeze.json'));
  const skipped = options.skipDocReview === true;
  const dry = options.dryRun === true;
  record('doc-gate marker=' + markerPresent + ' skip=' + skipped + ' dry=' + dry);
  if (skipped) {
    console.error('⚠️  --skip-doc-review: documentation gate bypassed (emergency-only escape).');
    return { ok: true, exitCode: 0, skipped: true, warning: 'documentation gate bypassed' };
  }
  if (process.env.DOC_GATE_TEST_MODE === 'fail') {
    return {
      ok: false,
      exitCode: 15,
      hasBlockingItems: true,
      dryRun: dry,
      message: dry
        ? 'Documentation gate (dry-run): blocking gaps would be authored.'
        : 'Documentation gate failed: per-item documentation validation is not satisfied.',
      verdicts: [{
        id: 'SA-DOCGAP1',
        verdict: 'missing',
        blocking: true,
        reason: 'no documentation entry reachable from README.md',
      }],
      ...(dry ? {
        selfCheck: {
          ok: true,
          checks: [
            { id: 'wl-create', ok: true, detail: 'ok' },
            { id: 'author-json', ok: true, detail: 'ok' },
            { id: 'commit-permissions', ok: true, detail: 'ok' },
          ],
        },
      } : {}),
    };
  }
  return {
    ok: true,
    exitCode: 0,
    hasBlockingItems: false,
    verdicts: [],
    ...(dry ? {
      dryRun: true,
      selfCheck: {
        ok: true,
        checks: [
          { id: 'wl-create', ok: true, detail: 'ok' },
          { id: 'author-json', ok: true, detail: 'ok' },
          { id: 'commit-permissions', ok: true, detail: 'ok' },
        ],
      },
    } : {}),
  };
}
`;

// ── Mock binaries and cleanup stubs ──────────────────────────────────────────

const GIT_MOCK = `#!/usr/bin/env bash
echo "git $*" >> "$EVENT_LOG"
case "$1" in
  rev-parse)
    case "$2" in
      --show-toplevel) echo "$MOCK_TOPLVL" ;;
      --verify) echo "abcd1234abcd1234abcd1234abcd1234abcd1234" ;;
    esac
    ;;
  fetch) exit 0 ;;
  checkout) exit 0 ;;
  merge) exit 0 ;;
  push) exit 0 ;;
  describe) echo "v9.9.9" ;;
  tag)
    if [[ "$2" == "--list" ]] && [[ "$GIT_MOCK_MODE" == "present-tag" ]]; then
      echo "v9.9.9"
    fi
    exit 0
    ;;
  ls-remote)
    if [[ "$*" == *"refs/tags/v9.9.9"* ]] && [[ "$GIT_MOCK_MODE" != "missing-tag" ]]; then
      printf 'abcd1234abcd1234abcd1234abcd1234abcd1234\\trefs/tags/v9.9.9\\n'
    fi
    ;;
  merge-base)
    if [[ "$GIT_MOCK_MODE" == "not-ancestor" ]]; then
      exit 1
    fi
    exit 0
    ;;
esac
exit 0
`;

const WL_MOCK = `#!/usr/bin/env bash
echo "wl $*" >> "$EVENT_LOG"
case "$1" in
  list)
    if [[ "$*" == *"--stage in_review"* ]]; then
      echo '{"success":true,"workItems":[{"id":"SA-PARENT1","title":"Parent One","needsProducerReview":false,"parentId":null,"updatedAt":"2026-01-01T00:00:00.000Z"}]}'
    else
      echo '{"success":true,"workItems":[]}'
    fi
    ;;
  show)
    echo '{"success":true,"workItem":{"id":"'"$2"'","status":"completed","stage":"done"},"children":[]}'
    ;;
  comment)
    echo '{"success":true,"comments":[]}'
    ;;
  *)
    echo '{"success":true}'
    ;;
esac
`;

function writeCleanupStub(dir, name, marker) {
  mkdirSync(dir, { recursive: true });
  writeFileSync(
    join(dir, name),
    `#!/usr/bin/env python3
import json, os, sys

log = os.environ.get('EVENT_LOG')
if log:
    with open(log, 'a') as fh:
        fh.write('cleanup ${marker}\\n')

args = sys.argv[1:]
if '--report' in args:
    idx = args.index('--report')
    if idx + 1 < len(args):
        with open(args[idx + 1], 'w') as fh:
            json.dump({'branches': []}, fh)

print(json.dumps({'summary': {'deleted': 0}}))
sys.exit(0)
`,
    { mode: 0o755 },
  );
}

// ── Harness ──────────────────────────────────────────────────────────────────

/**
 * Build a temp skill layout around the real run-release.js, stub every gate
 * module + doc-gate.js, and run the wrapper with the given CLI args.
 *
 * @param {object} [opts]
 * @param {string[]} [opts.cliArgs] - Arguments passed to run-release.js.
 * @param {'pass'|'fail'} [opts.docGateMode] - Outcome of the doc-gate stub.
 * @param {string|null} [opts.gateFail] - Force another gate stub to fail.
 * @param {string} [opts.gitMode] - Mock git mode (success/...).
 * @param {string} [opts.workItemId] - Optional work-item id env for triage.
 * @returns {{ res: import('node:child_process').SpawnSyncReturns<string>, eventLog: string, tmpDir: string, markerPath: string }}
 */
function runReleaseWithDocGate({
  cliArgs = [],
  docGateMode = 'pass',
  gateFail = null,
  gitMode = 'success',
  workItemId = null,
} = {}) {
  const tmpDir = makeTempDir('run-release-doc-gate-');
  const skillScriptDir = join(tmpDir, 'skill', 'ship', 'scripts');
  mkdirSync(skillScriptDir, { recursive: true });

  writeFileSync(join(skillScriptDir, 'run-release.js'), readFileSync(RUN_RELEASE_SRC, 'utf8'));
  writeFileSync(join(skillScriptDir, 'timing.js'), readFileSync(TIMING_SRC, 'utf8'));
  writeFileSync(join(skillScriptDir, 'llm.js'), readFileSync(LLM_SRC, 'utf8'));

  // Recording gate stubs (never touch the live worklog).
  writeFileSync(join(skillScriptDir, 'check-unmerged-branches.js'), UNMERGED_BRANCHES_STUB);
  writeFileSync(join(skillScriptDir, 'check-audit-gate.js'), AUDIT_GATE_STUB);
  writeFileSync(join(skillScriptDir, 'check-critical-items.js'), CRITICAL_ITEMS_STUB);
  writeFileSync(join(skillScriptDir, 'check-worklog-refs.js'), WORKLOG_REFS_STUB);
  writeFileSync(join(skillScriptDir, 'check-final-validation.js'), FINAL_VALIDATION_STUB);
  writeFileSync(join(skillScriptDir, 'refresh-audits.js'), REFRESH_AUDITS_STUB);

  const releaseDir = join(skillScriptDir, 'release');
  mkdirSync(releaseDir, { recursive: true });
  writeFileSync(join(releaseDir, 'doc-gate.js'), DOC_GATE_STUB);
  writeFileSync(
    join(releaseDir, 'merge-dev-to-main.sh'),
    '#!/bin/bash\necho "merge $*" >> "$EVENT_LOG"\necho "mock release script completed"\nexit 0\n',
    { mode: 0o755 },
  );

  // Never reach a real Discord webhook.
  writeStubDiscordNotify(skillScriptDir);

  // Recording cleanup stubs (the cleanup step shells out to python).
  const cleanupDir = join(tmpDir, 'skill', 'cleanup', 'scripts');
  writeCleanupStub(cleanupDir, 'summarize_branches.py', 'summarize');
  writeCleanupStub(cleanupDir, 'prune_local_branches.py', 'prune-local');
  writeCleanupStub(cleanupDir, 'delete_remote_branches.py', 'delete-remote');

  const binDir = join(tmpDir, 'bin');
  mkdirSync(binDir, { recursive: true });
  writeFileSync(join(binDir, 'git'), GIT_MOCK, { mode: 0o755 });
  writeFileSync(join(binDir, 'wl'), WL_MOCK, { mode: 0o755 });
  writeFileSync(join(binDir, 'gh'), '#!/usr/bin/env bash\nexit 0\n', { mode: 0o755 });

  const eventLog = join(tmpDir, 'events.log');
  const env = {
    ...hermeticGitEnv(),
    PATH: `${binDir}:${process.env.PATH}`,
    MOCK_TOPLVL: tmpDir,
    EVENT_LOG: eventLog,
    [DISCORD_NOTIFY_LOG_ENV]: eventLog,
    DOC_GATE_TEST_MODE: docGateMode,
    GIT_MOCK_MODE: gitMode,
  };
  if (gateFail) env.GATE_FAIL = gateFail;
  if (workItemId) env.WORK_ITEM_ID = workItemId;

  const res = spawnSync(
    process.execPath,
    [join(skillScriptDir, 'run-release.js'), ...cliArgs],
    { cwd: tmpDir, encoding: 'utf-8', timeout: 30_000, env },
  );

  return {
    res,
    eventLog,
    tmpDir,
    markerPath: join(tmpDir, '.worklog', 'code-freeze.json'),
  };
}

function readEvents(eventLog) {
  if (!existsSync(eventLog)) return [];
  return readFileSync(eventLog, 'utf-8').split('\n').filter(Boolean);
}

function assertOrderedSubsequence(events, expected, label) {
  let searchFrom = 0;
  for (const want of expected) {
    let found = -1;
    for (let i = searchFrom; i < events.length; i += 1) {
      if (events[i].includes(want)) {
        found = i;
        break;
      }
    }
    assert.ok(
      found >= 0,
      `${label}: expected "${want}" at or after event index ${searchFrom}, got:\n${events.join('\n')}`,
    );
    searchFrom = found + 1;
  }
}

// ── Argument contract ────────────────────────────────────────────────────────

describe('run-release: --skip-doc-review argument contract', () => {
  test('parseReleaseArgs accepts --skip-doc-review and sets flags.skipDocReview', () => {
    const parsed = parseReleaseArgs(['--skip-doc-review']);
    assert.equal(parsed.action, 'run');
    assert.equal(parsed.flags.skipDocReview, true);
  });

  test('WRAPPER_USAGE documents --skip-doc-review as an emergency-only escape', () => {
    assert.match(WRAPPER_USAGE, /--skip-doc-review/);
    assert.match(WRAPPER_USAGE, /emergency/i);
  });

  test('releaseScriptForwardArgs strips --skip-doc-review as a wrapper-only flag', () => {
    assert.deepEqual(
      releaseScriptForwardArgs(['--skip-doc-review', '--force']),
      ['--force'],
    );
  });
});

// ── Gate placement, exit 15 and tail suppression ─────────────────────────────

describe('run-release: documentation gate placement and tail suppression', () => {
  test('doc gate runs after the final-validation sweep and before the merge, inside the Code Freeze window', () => {
    const { res, eventLog, markerPath } = runReleaseWithDocGate({ docGateMode: 'pass' });

    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${res.stdout}\n${res.stderr}`);

    const events = readEvents(eventLog);
    assertOrderedSubsequence(
      events,
      [
        'gate unmerged-branches',
        'gate audit-readiness',
        'gate critical-items',
        'gate worklog-refs',
        'gate producer-review',
        'gate final-validation',
        'doc-gate marker=true skip=false',
        'merge ',
      ],
      'gate ordering',
    );

    // The tail still runs after the merge on success.
    assertOrderedSubsequence(
      events,
      [
        'merge ',
        'git ls-remote origin refs/tags/v9.9.9',
        '"stubbed":true',
        'wl close SA-PARENT1',
        'cleanup summarize',
        'git push origin dev',
      ],
      'post-release tail after the documentation gate',
    );

    // The marker is cleared after a successful release.
    assert.equal(existsSync(markerPath), false, 'Code Freeze marker must be cleared on success');
  });

  test('exit 15 suppresses the merge and the whole post-release tail, and still clears the Code Freeze marker', () => {
    const { res, eventLog, markerPath } = runReleaseWithDocGate({ docGateMode: 'fail' });

    assert.equal(res.status, 15, `expected exit 15, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    const out = `${res.stdout}\n${res.stderr}`;
    assert.match(out, /documentation/i, `stderr should name the documentation gate failure, got:\n${out}`);

    const events = readEvents(eventLog);
    assert.ok(
      events.some((e) => e.includes('gate final-validation')),
      'final-validation sweep should have run before the doc gate',
    );
    assert.ok(
      events.some((e) => e.includes('doc-gate marker=true skip=false')),
      'the doc gate should have run inside the Code Freeze window',
    );
    assert.ok(
      !events.some((e) => e.startsWith('merge')),
      'the merge script must not run after a documentation gate failure',
    );
    assert.ok(
      !events.some((e) => e.includes('"stubbed":true')),
      'no Discord notification may be emitted on exit 15',
    );
    assert.ok(
      !events.some((e) => e.startsWith('wl close')),
      'no work items may be closed on exit 15',
    );
    assert.ok(
      !events.some((e) => e.startsWith('cleanup ')),
      'no branch cleanup may run on exit 15',
    );
    assert.ok(
      !events.some((e) => e.includes('git ls-remote origin refs/tags/')),
      'verify-release-merge must not run on exit 15',
    );
    assert.ok(
      !events.some((e) => e.includes('git push origin dev')),
      'dev sync must not run on exit 15',
    );
    assert.equal(existsSync(markerPath), false, 'Code Freeze marker must be cleared on exit 15');
  });
});

// ── Code Freeze marker lifecycle on every exit path ──────────────────────────

describe('run-release: Code Freeze marker lifecycle on every exit path', () => {
  test('the marker exists while the gates run (set before gating)', () => {
    const { res, eventLog } = runReleaseWithDocGate({ docGateMode: 'pass' });

    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    const events = readEvents(eventLog);
    assert.ok(
      events.some((e) => e.includes('gate audit-readiness marker=true')),
      `the Code Freeze marker must exist while the audit-readiness gate runs, got:\n${events.join('\n')}`,
    );
  });

  test('a pre-doc-gate failure (audit-readiness, exit 6) still clears the Code Freeze marker', () => {
    const { res, eventLog, markerPath } = runReleaseWithDocGate({
      docGateMode: 'pass',
      gateFail: 'audit',
    });

    assert.equal(res.status, 6, `expected audit-gate exit 6, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    const events = readEvents(eventLog);
    assert.ok(
      !events.some((e) => e.startsWith('doc-gate ')),
      'the documentation gate must not run after an audit-readiness failure',
    );
    assert.equal(existsSync(markerPath), false, 'Code Freeze marker must be cleared on exit 6');
  });

  test('--skip-checks success path still clears the Code Freeze marker', () => {
    const { res, markerPath } = runReleaseWithDocGate({
      cliArgs: ['--skip-checks'],
      docGateMode: 'fail',
    });

    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    assert.equal(
      existsSync(markerPath),
      false,
      'Code Freeze marker must be cleared on the --skip-checks path',
    );
  });

  test('--dry-run still clears the Code Freeze marker', () => {
    const { res, markerPath } = runReleaseWithDocGate({
      cliArgs: ['--dry-run'],
      docGateMode: 'pass',
    });

    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    assert.equal(existsSync(markerPath), false, 'Code Freeze marker must be cleared on --dry-run');
  });
});

// ── --skip-doc-review bypass scope ───────────────────────────────────────────

describe('run-release: --skip-doc-review bypass scope', () => {
  test('skips only the documentation gate, logs a loud warning, and every other gate + merge still run', () => {
    // Even with the doc gate stub in fail mode, the bypass must let the
    // release proceed — proving it skips Features 1-2 rather than masking them.
    const { res, eventLog, markerPath } = runReleaseWithDocGate({
      cliArgs: ['--skip-doc-review'],
      docGateMode: 'fail',
    });

    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    const out = `${res.stdout}\n${res.stderr}`;
    assert.match(out, /skip-doc-review/i, `warning should name the bypass flag, got:\n${out}`);
    assert.match(out, /emergency/i, `warning should mark the bypass emergency-only, got:\n${out}`);
    assert.match(out, /⚠|warning/i, `warning should be loud, got:\n${out}`);

    const events = readEvents(eventLog);
    for (const gate of [
      'gate unmerged-branches',
      'gate audit-readiness',
      'gate critical-items',
      'gate worklog-refs',
      'gate producer-review',
      'gate final-validation',
    ]) {
      assert.ok(events.some((e) => e.includes(gate)), `gate "${gate}" must still run under --skip-doc-review`);
    }

    // The blocking documentation gate must not run its validation/editing pass.
    assert.ok(
      !events.some((e) => e.includes('skip=false')),
      `documentation gate must not run blocking validation under --skip-doc-review:\n${events.join('\n')}`,
    );

    // Merge and tail still ran, and the wrapper-only flag never reached the merge script.
    const mergeLine = events.find((e) => e.startsWith('merge '));
    assert.ok(mergeLine, `merge should run under --skip-doc-review:\n${events.join('\n')}`);
    assert.ok(
      !mergeLine.includes('--skip-doc-review'),
      `merge script must not receive --skip-doc-review, got argv: "${mergeLine}"`,
    );
    assert.ok(
      events.some((e) => e.includes('git push origin dev')),
      'post-release tail should still run under --skip-doc-review',
    );
    assert.equal(existsSync(markerPath), false, 'Code Freeze marker must be cleared on success');
  });

  test('does not bypass another gate: an audit-readiness failure still exits 6', () => {
    const { res, eventLog } = runReleaseWithDocGate({
      cliArgs: ['--skip-doc-review'],
      docGateMode: 'pass',
      gateFail: 'audit',
    });

    assert.equal(res.status, 6, `expected audit-gate exit 6, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    const events = readEvents(eventLog);
    assert.ok(
      !events.some((e) => e.startsWith('merge')),
      'merge must not run when another gate fails under --skip-doc-review',
    );
  });

  test('--skip-checks continues to bypass every gate, the documentation gate included', () => {
    const { res, eventLog } = runReleaseWithDocGate({
      cliArgs: ['--skip-checks'],
      docGateMode: 'fail',
    });

    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    const events = readEvents(eventLog);
    assert.ok(
      !events.some((e) => e.startsWith('doc-gate marker=')),
      'the documentation gate must not block under --skip-checks',
    );
    assert.ok(
      events.some((e) => e.startsWith('merge')),
      'the merge should run under --skip-checks',
    );
  });
});

// ── Pre-release dry-run (SA-0MY1K5BQ50086T39) ────────────────────────────────

describe('run-release: pre-release dry-run', () => {
  test('passes dryRun to the doc gate and prints the ordered full-gate verdict report', () => {
    const { res } = runReleaseWithDocGate({
      cliArgs: ['--dry-run'],
      docGateMode: 'pass',
    });

    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    assert.match(res.stdout, /── Pre-release dry-run gate verdicts ──/);

    const report = res.stdout.slice(res.stdout.indexOf('── Pre-release dry-run gate verdicts ──'));
    const expectedOrder = [
      'unmerged-branches',
      'audit-readiness',
      'critical-items',
      'worklog-refs',
      'producer-review',
      'final-validation',
      'documentation-gate',
      'doc-gate-author-self-check',
    ];
    let cursor = -1;
    for (const gate of expectedOrder) {
      const index = report.indexOf(gate);
      assert.ok(index > cursor, `expected "${gate}" after the previous gate in report:\n${report}`);
      cursor = index;
    }
    assert.match(report, /\[PASS\] unmerged-branches/);
    assert.match(report, /\[PASS\] documentation-gate/);
    assert.match(report, /\[PASS\] doc-gate-author-self-check/);
    assert.match(report, /Pre-release dry-run verdict: PASS/);
  });

  test('traverses every gate including the doc gate even when an earlier gate fails, then exits with the first failure code', () => {
    const { res, eventLog, markerPath } = runReleaseWithDocGate({
      cliArgs: ['--dry-run'],
      docGateMode: 'pass',
      gateFail: 'final',
    });

    assert.equal(res.status, 12, `expected final-validation exit 12, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    const events = readEvents(eventLog);
    assert.ok(
      events.some((e) => e.includes('doc-gate marker=true skip=false dry=true')),
      `the doc gate must still run in dry-run after an earlier gate fails:\n${events.join('\n')}`,
    );
    assert.ok(
      !events.some((e) => e.startsWith('merge')),
      'the merge must not run when a gate failed in dry-run',
    );
    const report = res.stdout.slice(res.stdout.indexOf('── Pre-release dry-run gate verdicts ──'));
    assert.match(report, /\[FAIL\] final-validation \(exit 12\)/);
    assert.match(report, /\[PASS\] documentation-gate/);
    assert.match(report, /Pre-release dry-run verdict: FAIL — first failing gate "final-validation" \(exit 12\)/);
    assert.equal(existsSync(markerPath), false, 'Code Freeze marker must be cleared on dry-run failure');
  });

  test('reports a doc-gate failure in dry-run without running the merge', () => {
    const { res, eventLog } = runReleaseWithDocGate({
      cliArgs: ['--dry-run'],
      docGateMode: 'fail',
    });

    assert.equal(res.status, 15, `expected exit 15, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    const events = readEvents(eventLog);
    assert.ok(
      events.some((e) => e.includes('doc-gate marker=true skip=false dry=true')),
      'the doc gate must receive dryRun=true under --dry-run',
    );
    assert.ok(
      !events.some((e) => e.startsWith('merge')),
      'the merge must not run after a dry-run doc-gate failure',
    );
    const report = res.stdout.slice(res.stdout.indexOf('── Pre-release dry-run gate verdicts ──'));
    assert.match(report, /SA-DOCGAP1: missing \(blocking\)/);
    assert.match(report, /\[FAIL\] documentation-gate \(exit 15\)/);
  });

  test('normal (non-dry-run) run does not pass dryRun to the doc gate', () => {
    const { res, eventLog } = runReleaseWithDocGate({ docGateMode: 'pass' });

    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${res.stdout}\n${res.stderr}`);
    const events = readEvents(eventLog);
    assert.ok(
      events.some((e) => e.includes('doc-gate marker=true skip=false dry=false')),
      `expected dry=false in the normal run, got:\n${events.join('\n')}`,
    );
    assert.ok(
      !res.stdout.includes('Pre-release dry-run gate verdicts'),
      'no dry-run report should be printed on a normal release',
    );
  });
});
