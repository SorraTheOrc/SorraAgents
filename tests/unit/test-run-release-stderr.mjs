/**
 * Regression tests for the ship release wrapper's stderr forwarding and the
 * Step 5 timing row on a failed release script (SA-0MX6NR66O002XKV7).
 *
 * The Phonon v0.1.0 release (2026-12-02) aborted in ~0 s with only
 * "Release script exited with code 1." in the wrapper log — the merge
 * script's abort reason (written to stderr) was swallowed because
 * `run-release.js` never wrote `child.stderr` anywhere, and the Step 5
 * timer was never stopped on the early-return path, so the timing report
 * showed `Step 5: execute release script 0.000` (a second red herring).
 *
 * These tests run the REAL run-release.js (copied into a temp skill layout,
 * mirroring test-run-release-fail-fast.mjs) with mocked `git`/`wl`/`gh`
 * binaries and a merge script that:
 *
 *  1. writes a distinctive marker to stderr and exits 1 with NOTHING on
 *     stdout — the abort reason must appear in the wrapper's output (AC1,
 *     AC4) and the Step 5 timing row must be non-zero (AC2);
 *  2. exits 0 while writing a warning to stderr — the warning must still be
 *     surfaced on a successful release (AC3).
 *
 * Useful because the failure mode is invisible to every existing wrapper
 * test: none of them assert on stderr forwarding or on the timing report
 * rows, so the v0.1.0 regression passed the entire suite.
 */

import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { join, dirname } from 'node:path';
import { mkdirSync, writeFileSync, readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

// Shared no-I/O notifier stub: the harness must never fall back to the real
// discord-notify.js / global webhook (WL-0MUYA98Z8003HU8X).
import {
  DISCORD_NOTIFY_LOG_ENV,
  writeStubDiscordNotify,
} from '../helpers/release-notify-stub.mjs';
// Temp dirs are created via the shared helper so every harness sandbox is
// removed on process exit (no /tmp quota leak, SA-0MVTSV5SO008625I).
import { makeTempDir } from '../helpers/temp-dir.mjs';

const __filename = fileURLToPath(import.meta.url);
const REPO_ROOT = join(dirname(__filename), '..', '..');
const SKILL_SCRIPTS = join(REPO_ROOT, 'skill', 'ship', 'scripts');

const DEP_FILES = [
  'check-unmerged-branches.js',
  'check-audit-gate.js',
  'audit-freshness.js',
  'audit-remediation.js',
  'refresh-audits.js',
  'check-final-validation.js',
  'check-critical-items.js',
  'check-worklog-refs.js',
  'discord-notify.js',
  'timing.js',
  'llm.js',
];

// ── Helpers (temp-layout harness, pattern of test-run-release-fail-fast.mjs) ─

/**
 * Build a temp skill layout with the real wrapper + deps, a caller-supplied
 * merge script body, and mocked `git`/`wl`/`gh` binaries.
 *
 * @param {{mergeScript: string}} opts - `mergeScript` is the bash body of
 *   the replacement `merge-dev-to-main.sh`.
 * @returns {{ tmpDir: string, runReleasePath: string, binDir: string, logs: object }}
 */
function buildLayout(opts) {
  const tmpDir = makeTempDir('run-release-stderr-');
  const skillScriptDir = join(tmpDir, 'skill', 'ship', 'scripts');
  mkdirSync(skillScriptDir, { recursive: true });

  writeFileSync(join(skillScriptDir, 'run-release.js'), readFileSync(join(SKILL_SCRIPTS, 'run-release.js'), 'utf8'));
  for (const dep of DEP_FILES) {
    // discord-notify.js is written below — never blindly copy the real module.
    if (dep === 'discord-notify.js') continue;
    writeFileSync(join(skillScriptDir, dep), readFileSync(join(SKILL_SCRIPTS, dep), 'utf8'));
  }
  // Recording stub: zero network I/O for every case in this file.
  writeStubDiscordNotify(skillScriptDir);

  const releaseDir = join(skillScriptDir, 'release');
  mkdirSync(releaseDir, { recursive: true });
  writeFileSync(join(releaseDir, 'merge-dev-to-main.sh'), opts.mergeScript);

  const logs = {
    git: join(tmpDir, 'git.log'),
    wl: join(tmpDir, 'wl.log'),
    close: join(tmpDir, 'close.log'),
    merge: join(tmpDir, 'merge.log'),
    notify: join(tmpDir, 'notify.log'),
  };

  const binDir = join(tmpDir, 'bin');
  mkdirSync(binDir, { recursive: true });

  writeFileSync(join(binDir, 'git'), `#!/usr/bin/env bash
printf 'git %s\\n' "$*" >> "$GIT_LOG"
case "$1" in
  rev-parse)
    case "$2" in
      --show-toplevel) printf '%s\\n' "$MOCK_TOPLVL" ;;
      --verify) printf 'abcd1234abcd1234abcd1234abcd1234abcd1234\\n' ;;
      *) printf '%s\\n' "$MOCK_TOPLVL" ;;
    esac
    ;;
  describe) printf '%s\\n' "$GIT_DESCRIBE" ;;
  tag) printf '%s\\n' "$GIT_TAGS" ;;
  ls-remote) printf 'abcd1234abcd1234abcd1234abcd1234abcd1234\\trefs/tags/%s\\n' "$GIT_DESCRIBE" ;;
  fetch|checkout|merge|push) exit 0 ;;
  merge-base) exit 0 ;;
esac
exit 0
`, { mode: 0o755 });

  writeFileSync(join(binDir, 'wl'), `#!/usr/bin/env bash
printf 'wl %s\\n' "$*" >> "$WL_LOG"
case "$1" in
  list) printf '{"success":true,"workItems":[]}\\n' ;;
  close) printf '%s\\n' "$*" >> "$WL_CLOSE_LOG"; printf '{"success":true}\\n' ;;
  *) printf '{"success":true}\\n' ;;
esac
`, { mode: 0o755 });

  writeFileSync(join(binDir, 'gh'), '#!/usr/bin/env bash\nexit 0\n', { mode: 0o755 });

  return { tmpDir, runReleasePath: join(skillScriptDir, 'run-release.js'), binDir, logs };
}

/**
 * Run the wrapper against a caller-supplied merge script and return its
 * captured output.
 *
 * @param {{mergeScript: string}} opts - Merge script body (see buildLayout).
 * @param {object} [runOpts]
 * @param {string} [runOpts.gitDescribe] - `git describe` output.
 * @param {string} [runOpts.gitTags] - `git tag --list` output.
 * @returns {{ status: number|null, stdout: string, stderr: string }}
 */
function runWithMergeScript(opts, runOpts = {}) {
  const { tmpDir, runReleasePath, binDir, logs } = buildLayout(opts);
  const res = spawnSync(process.execPath, [runReleasePath, '--skip-checks'], {
    cwd: tmpDir,
    encoding: 'utf-8',
    timeout: 30000,
    env: {
      ...process.env,
      PATH: `${binDir}:${process.env.PATH}`,
      MOCK_TOPLVL: tmpDir,
      GIT_LOG: logs.git,
      WL_LOG: logs.wl,
      WL_CLOSE_LOG: logs.close,
      MERGE_LOG: logs.merge,
      GIT_DESCRIBE: runOpts.gitDescribe || 'v0.2.0',
      GIT_TAGS: runOpts.gitTags || 'v0.1.18',
      [DISCORD_NOTIFY_LOG_ENV]: logs.notify,
    },
  });
  return {
    status: res.status,
    stdout: res.stdout || '',
    stderr: res.stderr || '',
  };
}

const combined = (res) => `${res.stdout}\n${res.stderr}`;

/**
 * Parse the elapsed value (seconds) of the `Step 5: execute release script`
 * row from a timing report, instead of matching a literal `0.000` so the
 * assertion is not tied to a fixed value or column width.
 *
 * @param {string} report - Wrapper output containing a Timing Report.
 * @returns {number|null} The parsed elapsed seconds, or null if the row is
 *   absent (which the tests fail on explicitly).
 */
function parseStep5Elapsed(report) {
  const match = report.match(/Step 5: execute release script\s+(\d+(?:\.\d+)?)/);
  return match ? Number(match[1]) : null;
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe('run-release: release-script stderr forwarding (SA-0MX6NR66O002XKV7)', () => {
  test('a failing merge script surfaces its stderr abort reason with empty stdout', () => {
    // The v0.1.0 failure mode: abort reason on stderr ONLY, nothing on stdout.
    const res = runWithMergeScript({
      mergeScript: [
        '#!/usr/bin/env bash',
        'printf "%s\\n" "$*" >> "$MERGE_LOG"',
        'sleep 0.2',
        'echo "MARKER: working tree is not clean" >&2',
        'exit 1',
        '',
      ].join('\n'),
    });

    assert.notEqual(res.status, 0, `expected non-zero exit, got ${res.status}`);
    assert.equal(res.status, 1, `expected exit 1, got ${res.status}`);
    assert.match(
      combined(res),
      /MARKER: working tree is not clean/,
      `the merge script's stderr abort reason must appear in the wrapper output, got:\n${combined(res)}`,
    );
    assert.match(
      combined(res),
      /Release script exited with code 1\./,
      'the existing exit-code diagnostic must be retained',
    );
  });

  test('the Step 5 timing row reports non-zero elapsed for a failed release script', () => {
    const res = runWithMergeScript({
      mergeScript: [
        '#!/usr/bin/env bash',
        'printf "%s\\n" "$*" >> "$MERGE_LOG"',
        'sleep 0.2',
        'echo "MARKER: working tree is not clean" >&2',
        'exit 1',
        '',
      ].join('\n'),
    });

    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /Timing Report/, 'the timing report must be emitted on the failure path');
    const elapsed = parseStep5Elapsed(res.stderr);
    assert.notEqual(
      elapsed,
      null,
      `expected a "Step 5: execute release script" timing row, got:\n${res.stderr}`,
    );
    assert.ok(
      elapsed > 0.000,
      `Step 5 row must report the real elapsed time (the ~0.2s sleep), got ${elapsed}s`,
    );
  });

  test('a successful merge script still surfaces stderr warnings', () => {
    const res = runWithMergeScript({
      mergeScript: [
        '#!/usr/bin/env bash',
        'printf "%s\\n" "$*" >> "$MERGE_LOG"',
        'echo "WARN-MARKER: deprecated flag used" >&2',
        'echo "progress: release complete"',
        'exit 0',
        '',
      ].join('\n'),
    });

    assert.equal(res.status, 0, `expected a clean exit, got ${res.status}\n${combined(res)}`);
    assert.match(
      combined(res),
      /WARN-MARKER: deprecated flag used/,
      `a warning on stderr must not be lost on a passing release, got:\n${combined(res)}`,
    );
    // Progress output on stdout is still forwarded (no regression).
    assert.match(res.stdout, /progress: release complete/);
  });
});