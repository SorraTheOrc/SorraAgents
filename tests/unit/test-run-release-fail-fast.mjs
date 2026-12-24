/**
 * Regression tests for the ship release wrapper's fail-fast argument handling
 * and newly-created-release-tag gating (SA-0MV0PZYMI004SUFR).
 *
 * The 2026-10-09 spurious-close incident: `run-release.js --help` forwarded
 * `--help` to the canonical merge script (which printed usage and exited 0
 * without merging), then stepped through the post-release tail, read the
 * newest *reachable* tag (`v0.1.18`) via `git describe`, verified that already
 * shipped tag as if it were this run's release, and closed 98 work items.
 *
 * These tests pin the two fixes:
 *
 *  1. `--help`/`-h` print wrapper usage and exit 0 with zero side effects
 *     (no gate, merge, `wl`, git-mutation, notification, or close commands).
 *  2. An unrecognised flag exits non-zero with usage and is never forwarded
 *     to the merge script.
 *  3. Post-release steps are refused unless the released tag was newly
 *     created by this run and is an ancestor of `origin/main`.
 *
 * Layout mirrors `test-run-release-merge-guard.mjs`: the real wrapper is
 * copied into a temp skill layout with mocked `git`, `wl` and `gh`, plus a
 * recording merge script that exits 0 without producing a tag.
 */

import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { createServer } from 'node:http';
import { join, dirname } from 'node:path';
import { mkdirSync, writeFileSync, readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

import { parseReleaseArgs, WRAPPER_USAGE, isNewlyCreatedTag } from '../../skill/ship/scripts/run-release.js';
// Shared no-I/O notifier stub: the harness must never fall back to the real
// discord-notify.js / global webhook (WL-0MUYA98Z8003HU8X / SA-0MU3VIW8C0035KKL).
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

// ── Helpers ──────────────────────────────────────────────────────────────────

/**
 * Build a temp skill layout with the real wrapper + deps, a recording merge
 * script, and mocked `git`/`wl`/`gh` binaries that log their invocations.
 *
 * The git mock reports `$GIT_TAGS` for `git tag --list`, `$GIT_DESCRIBE` for
 * `git describe`, and fails `git tag --list` when `$GIT_TAG_LIST_FAIL` is set.
 *
 * @returns {{ tmpDir: string, runReleasePath: string, logs: object }}
 */
function buildLayout(opts = {}) {
  const tmpDir = makeTempDir('run-release-failfast-');
  const skillScriptDir = join(tmpDir, 'skill', 'ship', 'scripts');
  mkdirSync(skillScriptDir, { recursive: true });

  // Point the resolved Discord webhook at a caller-supplied loopback URL so a
  // test can observe whether a notification POST is attempted. Written to
  // <projectRoot>/.worklog/config.yaml — the second of the three layers
  // resolveDiscordWebhookUrl() consults (after config.private.yaml).
  if (opts.webhookUrl) {
    const worklogDir = join(tmpDir, '.worklog');
    mkdirSync(worklogDir, { recursive: true });
    writeFileSync(
      join(worklogDir, 'config.yaml'),
      `discord:\n  webhook_url: ${opts.webhookUrl}\n`,
    );
  }

  writeFileSync(join(skillScriptDir, 'run-release.js'), readFileSync(join(SKILL_SCRIPTS, 'run-release.js'), 'utf8'));
  for (const dep of DEP_FILES) {
    // discord-notify.js is written below — never blindly copy the real module.
    if (dep === 'discord-notify.js') continue;
    writeFileSync(join(skillScriptDir, dep), readFileSync(join(SKILL_SCRIPTS, dep), 'utf8'));
  }

  // Test isolation (WL-0MUYA98Z8003HU8X / SA-0MU3VIW8C0035KKL): Step 8.5 must
  // never fall back to the operator's global ~/.pi/agent/config.yaml webhook.
  // Only tests that deliberately observe a loopback POST get the REAL module —
  // and even then only because they also write a project webhook config above.
  // Every other test gets a recording stub with zero network I/O, so a
  // genuinely-new-tag run can no longer POST a real "Release v0.2.0".
  if (opts.webhookUrl) {
    writeFileSync(join(skillScriptDir, 'discord-notify.js'), readFileSync(join(SKILL_SCRIPTS, 'discord-notify.js'), 'utf8'));
  } else {
    writeStubDiscordNotify(skillScriptDir);
  }

  const releaseDir = join(skillScriptDir, 'release');
  mkdirSync(releaseDir, { recursive: true });
  writeFileSync(
    join(releaseDir, 'merge-dev-to-main.sh'),
    '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$MERGE_LOG"\nexit 0\n',
  );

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
  tag)
    if [ -n "$GIT_TAG_LIST_FAIL" ]; then exit 1; fi
    printf '%s\\n' "$GIT_TAGS"
    ;;
  ls-remote) printf 'abcd1234abcd1234abcd1234abcd1234abcd1234\\trefs/tags/%s\\n' "$GIT_DESCRIBE" ;;
  fetch|checkout|merge|push) exit 0 ;;
  merge-base) exit 0 ;;
esac
exit 0
`, { mode: 0o755 });

  writeFileSync(join(binDir, 'wl'), `#!/usr/bin/env bash
printf 'wl %s\\n' "$*" >> "$WL_LOG"
case "$1" in
  list)
    if [[ "$*" == *"--stage in_review"* ]]; then
      printf '{"success":true,"workItems":[{"id":"SA-PARENT1","title":"Parent One","needsProducerReview":false}]}\\n'
    else
      printf '{"success":true,"workItems":[]}\\n'
    fi
    ;;
  close)
    printf '%s\\n' "$*" >> "$WL_CLOSE_LOG"
    printf '{"success":true}\\n'
    ;;
  *) printf '{"success":true}\\n' ;;
esac
`, { mode: 0o755 });

  writeFileSync(join(binDir, 'gh'), '#!/usr/bin/env bash\nexit 0\n', { mode: 0o755 });

  return { tmpDir, runReleasePath: join(skillScriptDir, 'run-release.js'), binDir, logs };
}

/**
 * Run the wrapper in a freshly built temp layout.
 *
 * @param {string[]} args - CLI args passed to run-release.js.
 * @param {object} [opts]
 * @param {string} [opts.gitTags] - Newline-separated `git tag --list` output.
 * @param {string} [opts.gitDescribe] - `git describe --tags --abbrev=0` output.
 * @param {boolean} [opts.tagListFails] - Make `git tag --list` exit non-zero.
 * @returns {{ status: number|null, stdout: string, stderr: string, read: Function }}
 */
function runWrapper(args, opts = {}) {
  const { tmpDir, runReleasePath, binDir, logs } = buildLayout(opts);
  const res = spawnSync(process.execPath, [runReleasePath, ...args], {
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
      GIT_DESCRIBE: opts.gitDescribe || 'v0.1.18',
      GIT_TAGS: opts.gitTags || '',
      GIT_TAG_LIST_FAIL: opts.tagListFails ? '1' : '',
      [DISCORD_NOTIFY_LOG_ENV]: logs.notify,
    },
  });
  const read = (path) => (existsSync(path) ? readFileSync(path, 'utf-8').trim() : '');
  return {
    status: res.status,
    stdout: res.stdout || '',
    stderr: res.stderr || '',
    readGit: () => read(logs.git),
    readWl: () => read(logs.wl),
    readClose: () => read(logs.close),
    readMerge: () => read(logs.merge),
    readNotify: () => read(logs.notify),
  };
}

const combined = (res) => `${res.stdout}\n${res.stderr}`;

/**
 * Start a throwaway loopback HTTP server that records every request it
 * receives, standing in for the Discord webhook endpoint.
 *
 * Notification tests must use the async `runWrapperAsync` spawner rather than
 * `runWrapper`: `spawnSync` blocks the event loop, so an in-process server
 * could never accept a request (a real POST would look like a miss).
 *
 * @returns {Promise<{url: string, hits: object[], close: Function}>}
 */
function startNotifyServer() {
  const hits = [];
  const server = createServer((req, res) => {
    let body = '';
    req.on('data', (chunk) => { body += chunk; });
    req.on('end', () => {
      hits.push({ method: req.method, url: req.url, body });
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end('{}');
    });
  });
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        url: `http://127.0.0.1:${port}/webhook`,
        hits,
        close: () => new Promise((done) => server.close(done)),
      });
    });
  });
}

/**
 * Async sibling of `runWrapper` that spawns the wrapper without blocking the
 * event loop, so an in-process webhook server can record notification POSTs.
 *
 * @param {string[]} args - CLI args passed to run-release.js.
 * @param {object} [opts] - Same options as `runWrapper`, plus `webhookUrl`.
 * @returns {Promise<object>} `{ status, stdout, stderr, readGit, ... }`.
 */
function runWrapperAsync(args, opts = {}) {
  const { tmpDir, runReleasePath, binDir, logs } = buildLayout(opts);
  const child = spawn(process.execPath, [runReleasePath, ...args], {
    cwd: tmpDir,
    env: {
      ...process.env,
      PATH: `${binDir}:${process.env.PATH}`,
      MOCK_TOPLVL: tmpDir,
      GIT_LOG: logs.git,
      WL_LOG: logs.wl,
      WL_CLOSE_LOG: logs.close,
      MERGE_LOG: logs.merge,
      GIT_DESCRIBE: opts.gitDescribe || 'v0.1.18',
      GIT_TAGS: opts.gitTags || '',
      GIT_TAG_LIST_FAIL: opts.tagListFails ? '1' : '',
      [DISCORD_NOTIFY_LOG_ENV]: logs.notify,
    },
  });
  let stdout = '';
  let stderr = '';
  child.stdout.on('data', (chunk) => { stdout += chunk; });
  child.stderr.on('data', (chunk) => { stderr += chunk; });
  return new Promise((resolve) => {
    child.on('close', (status) => {
      const read = (path) => (existsSync(path) ? readFileSync(path, 'utf-8').trim() : '');
      resolve({
        status,
        stdout,
        stderr,
        readGit: () => read(logs.git),
        readWl: () => read(logs.wl),
        readClose: () => read(logs.close),
        readMerge: () => read(logs.merge),
        readNotify: () => read(logs.notify),
      });
    });
  });
}

// ── Unit tests: parseReleaseArgs ─────────────────────────────────────────────

describe('run-release: parseReleaseArgs', () => {
  test('recognises --help and -h as the help action', () => {
    assert.deepEqual(parseReleaseArgs(['--help']), { action: 'help' });
    assert.deepEqual(parseReleaseArgs(['-h']), { action: 'help' });
  });

  test('rejects an unrecognised flag', () => {
    const parsed = parseReleaseArgs(['--nope']);
    assert.equal(parsed.action, 'error');
    assert.match(parsed.message, /--nope/);
  });

  test('rejects an unrecognised flag even when a known flag is present', () => {
    assert.equal(parseReleaseArgs(['--skip-checks', '--nope']).action, 'error');
  });

  test('parses the documented wrapper flags', () => {
    const parsed = parseReleaseArgs([
      '--dry-run',
      '--force',
      '--skip-checks',
      '--refresh-audits',
      '--skip-audit-remediation',
      '--work-item-id',
      'SA-123',
      '--bump',
      'minor',
    ]);
    assert.equal(parsed.action, 'run');
    assert.deepEqual(parsed.flags, {
      dryRun: true,
      force: true,
      skipChecks: true,
      skipDocReview: false,
      refreshAudits: true,
      skipAuditRemediation: true,
      workItemId: 'SA-123',
      bump: 'minor',
      finishRelease: null,
    });
  });

  test('defaults every flag to false/null for the no-arg release path', () => {
    const parsed = parseReleaseArgs([]);
    assert.equal(parsed.action, 'run');
    assert.deepEqual(parsed.flags, {
      dryRun: false,
      force: false,
      skipChecks: false,
      skipDocReview: false,
      refreshAudits: false,
      skipAuditRemediation: false,
      workItemId: null,
      bump: null,
      finishRelease: null,
    });
  });

  test('rejects a value flag with a missing value', () => {
    const parsed = parseReleaseArgs(['--bump']);
    assert.equal(parsed.action, 'error');
    assert.match(parsed.message, /--bump/);
  });

  test('exports a non-empty usage string', () => {
    assert.equal(typeof WRAPPER_USAGE, 'string');
    assert.match(WRAPPER_USAGE, /--help/);
  });
});

// ── Unit tests: isNewlyCreatedTag ────────────────────────────────────────────

describe('run-release: isNewlyCreatedTag', () => {
  test('accepts a version whose tag is absent from the snapshot', () => {
    assert.equal(isNewlyCreatedTag('0.2.0', new Set(['v0.1.18'])), true);
  });

  test('rejects a version whose tag already existed', () => {
    assert.equal(isNewlyCreatedTag('0.1.18', new Set(['v0.1.18'])), false);
  });

  test('fails closed on a missing version or an unreadable snapshot', () => {
    assert.equal(isNewlyCreatedTag(null, new Set(['v0.1.18'])), false);
    assert.equal(isNewlyCreatedTag('0.2.0', null), false);
    assert.equal(isNewlyCreatedTag('0.2.0', undefined), false);
  });
});

// ── Integration: --help / -h make no side effects ────────────────────────────

describe('run-release: --help is side-effect free', () => {
  test('--help exits 0, prints usage, and touches nothing', () => {
    const res = runWrapper(['--help']);
    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${combined(res)}`);
    assert.match(res.stdout, /Usage:/, `expected usage on stdout, got:\n${combined(res)}`);
    assert.equal(res.readMerge(), '', 'merge script must not be invoked');
    assert.equal(res.readWl(), '', 'no wl command may run');
    assert.equal(res.readClose(), '', 'no close command may run');
    assert.equal(res.readGit(), '', 'no git command may run');
  });

  test('-h behaves identically to --help', () => {
    const res = runWrapper(['-h']);
    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${combined(res)}`);
    assert.match(res.stdout, /Usage:/, `expected usage on stdout, got:\n${combined(res)}`);
    assert.equal(res.readMerge(), '', 'merge script must not be invoked');
    assert.equal(res.readWl(), '', 'no wl command may run');
    assert.equal(res.readGit(), '', 'no git command may run');
  });

  test('--help wins even alongside a documented flag', () => {
    const res = runWrapper(['--skip-checks', '--help']);
    assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${combined(res)}`);
    assert.equal(res.readMerge(), '', 'merge script must not be invoked');
    assert.equal(res.readWl(), '', 'no wl command may run');
  });
});

// ── Integration: unknown flag fails fast ─────────────────────────────────────

describe('run-release: unrecognised flag fails fast', () => {
  test('a bogus flag exits non-zero with usage and no side effects', () => {
    const res = runWrapper(['--nope']);
    assert.notEqual(res.status, 0, 'bogus flag must exit non-zero');
    assert.match(combined(res), /Unknown argument: --nope/, `expected unknown-arg diagnostic, got:\n${combined(res)}`);
    assert.match(combined(res), /Usage:/, `expected usage text, got:\n${combined(res)}`);
    assert.equal(res.readMerge(), '', 'bogus flag must never reach the merge script');
    assert.equal(res.readWl(), '', 'no wl command may run for a bogus flag');
    assert.equal(res.readGit(), '', 'no git command may run for a bogus flag');
  });

  test('a bogus flag is not forwarded even with --skip-checks', () => {
    const res = runWrapper(['--skip-checks', '--bogus']);
    assert.notEqual(res.status, 0, 'bogus flag must exit non-zero');
    assert.equal(res.readMerge(), '', 'bogus flag must never reach the merge script');
  });
});

// ── Integration: newly-created-tag gating ────────────────────────────────────

describe('run-release: post-release gated on a newly created tag', () => {
  test('refuses post-release steps when the resolved tag already existed', () => {
    const res = runWrapper(['--skip-checks'], {
      gitTags: 'v0.1.18\nv0.1.17',
      gitDescribe: 'v0.1.18',
    });
    assert.notEqual(res.status, 0, 'stale tag must not exit 0');
    assert.match(
      combined(res),
      /already existed|newly created|no new release/i,
      `expected a newly-created-tag diagnostic, got:\n${combined(res)}`,
    );
    assert.equal(res.readClose(), '', 'no work items may be closed against a stale tag');
  });

  test('proceeds when a genuinely new tag is present but older tags exist', () => {
    const res = runWrapper(['--skip-checks'], {
      gitTags: 'v0.1.18\nv0.1.17',
      gitDescribe: 'v0.2.0',
    });
    assert.equal(res.status, 0, `expected a clean exit, got ${res.status}\n${combined(res)}`);
    assert.doesNotMatch(combined(res), /already existed|no new release/i);

    // Regression guard (AC1/AC3, WL-0MUYA98Z8003HU8X): this path reaches Step
    // 8.5 with a genuinely new tag — exactly where the harness used to POST a
    // real "Release v0.2.0" notification via the global webhook fallback. The
    // Step 8.5 call must be served by the recording stub, which writes a
    // `stubbed: true` log line; the real module writes no such line, so a
    // regression back to copying it fails here instead of silently notifying.
    const notifyCalls = res
      .readNotify()
      .split('\n')
      .filter(Boolean)
      .map((line) => JSON.parse(line));
    assert.equal(
      notifyCalls.length,
      1,
      'Step 8.5 must invoke the stubbed notifier exactly once on a genuine release',
    );
    assert.equal(
      notifyCalls[0].stubbed,
      true,
      'the harness must use the recording stub, not the real discord-notify.js',
    );
  });

  test('fails closed when the pre-run tag snapshot is unavailable', () => {
    const res = runWrapper(['--skip-checks'], {
      gitTags: '',
      gitDescribe: 'v0.2.0',
      tagListFails: true,
    });
    assert.notEqual(res.status, 0, 'an unavailable tag snapshot must not exit 0');
    assert.equal(res.readClose(), '', 'no work items may be closed without a tag snapshot');
  });
});

// ── Integration: fail-fast paths never reach the Discord notification ────────
// Parent AC4 (SA-0MV0PZYMI004SUFR): with `--help` and with a bogus flag the
// wrapper must produce zero side effects, explicitly including *no*
// `sendReleaseNotification` call. These tests drive the real wrapper (with a
// mocked git/wl/gh and a recording merge script) against a live loopback
// webhook server and assert on the POSTs it actually receives — so a
// regression that reconnects the post-release tail after a fail-fast path is
// caught, not merely inferred from logs.

describe('run-release: fail-fast paths do not notify Discord', () => {
  test('a genuinely new release POSTs to the webhook (positive control)', async () => {
    const server = await startNotifyServer();
    try {
      const res = await runWrapperAsync(['--skip-checks'], {
        gitTags: 'v0.1.18\nv0.1.17',
        gitDescribe: 'v0.2.0',
        webhookUrl: server.url,
      });
      assert.equal(res.status, 0, `expected a clean exit, got ${res.status}\n${combined(res)}`);
      assert.equal(
        server.hits.length,
        1,
        'a genuine release must POST exactly one Discord notification',
      );
      assert.match(
        res.stdout,
        /Discord release notification sent for v0\.2\.0/,
        `expected a notification-sent log, got:\n${combined(res)}`,
      );
    } finally {
      await server.close();
    }
  });

  test('--help never POSTs to the Discord webhook', async () => {
    const server = await startNotifyServer();
    try {
      const res = await runWrapperAsync(['--help'], { webhookUrl: server.url });
      assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${combined(res)}`);
      assert.match(res.stdout, /Usage:/);
      assert.equal(
        server.hits.length,
        0,
        'no Discord notification may be sent for --help',
      );
      assert.doesNotMatch(
        combined(res),
        /Discord release notification/,
        'sendReleaseNotification must not even be attempted for --help',
      );
    } finally {
      await server.close();
    }
  });

  test('-h never POSTs to the Discord webhook', async () => {
    const server = await startNotifyServer();
    try {
      const res = await runWrapperAsync(['-h'], { webhookUrl: server.url });
      assert.equal(res.status, 0, `expected exit 0, got ${res.status}\n${combined(res)}`);
      assert.equal(
        server.hits.length,
        0,
        'no Discord notification may be sent for -h',
      );
      assert.doesNotMatch(
        combined(res),
        /Discord release notification/,
        'sendReleaseNotification must not even be attempted for -h',
      );
    } finally {
      await server.close();
    }
  });

  test('a bogus flag never POSTs to the Discord webhook', async () => {
    const server = await startNotifyServer();
    try {
      const res = await runWrapperAsync(['--nope'], { webhookUrl: server.url });
      assert.notEqual(res.status, 0, 'bogus flag must exit non-zero');
      assert.equal(
        server.hits.length,
        0,
        'no Discord notification may be sent for a bogus flag',
      );
      assert.doesNotMatch(
        combined(res),
        /Discord release notification/,
        'sendReleaseNotification must not even be attempted for a bogus flag',
      );
    } finally {
      await server.close();
    }
  });

  test('a stale tag never POSTs to the Discord webhook', async () => {
    const server = await startNotifyServer();
    try {
      const res = await runWrapperAsync(['--skip-checks'], {
        gitTags: 'v0.1.18\nv0.1.17',
        gitDescribe: 'v0.1.18',
        webhookUrl: server.url,
      });
      assert.notEqual(res.status, 0, 'stale tag must not exit 0');
      assert.equal(
        server.hits.length,
        0,
        'no Discord notification may be sent for a stale tag',
      );
    } finally {
      await server.close();
    }
  });
});
