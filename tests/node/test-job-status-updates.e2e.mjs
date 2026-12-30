/**
 * End-to-end injection validation for the job-status-updates extension
 * (SA-0MXN53J74002XITK, parent SA-0MXGQ6IQT0081OLO).
 *
 * Drives the *real* path end to end — a real `tests/fixtures/fake_long_job.py`
 * publishing progress through `skill/shared/job_progress.py`, a real
 * `skill/shared/wait_for_job.py` publishing/removing the session watcher
 * record, and the real extension controller/renderer/watcher modules — while
 * the Pi `ExtensionAPI`/`ExtensionContext` boundary is a deterministic stub
 * (no live TUI required). A shortened interval (`PI_JOB_STATUS_INTERVAL_SECONDS=1`)
 * and a controlled clock make the interval-boundary assertions exact:
 *
 *   - an update is injected at the interval boundary (never before it);
 *   - the injected update carries all four content elements — completed steps,
 *     the current running step, remaining steps, and an ETA per remaining
 *     major step with job-supplied vs extrapolated provenance;
 *   - nothing is injected twice within one interval;
 *   - injection stops once `wait_for_job.py` removes the watcher record after
 *     job completion (no entry/notification, widget cleared);
 *   - both data paths are exercised: the structured progress record and the
 *     deterministic log/state fallback for an un-instrumented job.
 *
 * Run with:
 *   node --test tests/node/test-job-status-updates.e2e.mjs
 */

import { it } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import {
  closeSync,
  existsSync,
  mkdtempSync,
  openSync,
  readFileSync,
  rmSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  ENTRY_TYPE,
  WIDGET_KEY,
  createStatusUpdateController,
  resolveConfig,
} from '../../pi-client/job-status-updates/controller.js';
import {
  readProgress,
  readWatcher,
  watcherPath,
} from '../../pi-client/job-status-updates/watcher.js';

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
const FAKE_JOB = join(REPO_ROOT, 'tests', 'fixtures', 'fake_long_job.py');
const WAIT_FOR_JOB = join(REPO_ROOT, 'skill', 'shared', 'wait_for_job.py');

function sleep(ms) {
  return new Promise((resolveSleep) => setTimeout(resolveSleep, ms));
}

async function waitFor(predicate, { timeoutMs = 8000, intervalMs = 10, description = 'condition' } = {}) {
  const deadline = Date.now() + timeoutMs;
  let lastError = null;
  while (Date.now() < deadline) {
    try {
      const value = await predicate();
      if (value) return value;
    } catch (error) {
      lastError = error;
    }
    await sleep(intervalMs);
  }
  const suffix = lastError ? ` (last error: ${lastError.message})` : '';
  throw new Error(`timed out waiting for ${description}${suffix}`);
}

function makeEnv({ store, sessionId, intervalSeconds = '1' }) {
  return {
    ...process.env,
    WORKLOG_JOB_PROGRESS_DIR: store,
    PI_JOB_STATUS_INTERVAL_SECONDS: intervalSeconds,
    PI_SESSION_ID: sessionId,
    // Keep the fixture's waiter quiet: no herdr sidebar, no desktop bell.
    HERDR_SOCKET_PATH: '',
    HERDR_PANE_ID: '',
    WAIT_NOTIFY: '',
    PYTHONUNBUFFERED: '1',
  };
}

function spawnFakeJob({ env, logFile, args }) {
  const fd = openSync(logFile, 'a');
  const child = spawn('python3', [FAKE_JOB, ...args], {
    cwd: REPO_ROOT,
    env,
    stdio: ['ignore', fd, fd],
  });
  closeSync(fd);
  const done = new Promise((resolveExit) => {
    child.on('close', (code, signal) => resolveExit({ code, signal }));
  });
  return { child, done };
}

function spawnWaiter({ env, args }) {
  const child = spawn('python3', [WAIT_FOR_JOB, ...args], {
    cwd: REPO_ROOT,
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let stdout = '';
  let stderr = '';
  child.stdout.on('data', (chunk) => {
    stdout += chunk;
  });
  child.stderr.on('data', (chunk) => {
    stderr += chunk;
  });
  const done = new Promise((resolveExit) => {
    child.on('close', (code, signal) => resolveExit({ code, signal, stdout, stderr }));
  });
  return { child, done };
}

function createStubHarness({ sessionId, env, cwd, startMs = 1_000_000 }) {
  const calls = {
    widget: [],
    notify: [],
    entries: [],
    sendUserMessage: [],
    timers: [],
    cleared: [],
  };
  let clock = startMs;

  const ctx = {
    hasUI: true,
    sessionManager: {
      getSessionId: () => sessionId,
      getCwd: () => cwd,
    },
    ui: {
      setWidget: (...args) => calls.widget.push(args),
      notify: (...args) => calls.notify.push(args),
    },
    modelRegistry: undefined,
  };
  const pi = {
    appendEntry: (...args) => calls.entries.push(args),
    sendUserMessage: (...args) => {
      calls.sendUserMessage.push(args);
      throw new Error('sendUserMessage must never be used by job-status-updates');
    },
  };
  let handle = 0;
  const setIntervalFn = (cb, ms) => {
    const id = ++handle;
    calls.timers.push({ id, cb, ms });
    return id;
  };
  const clearIntervalFn = (id) => calls.cleared.push(id);

  const controller = createStatusUpdateController({
    pi,
    ctx,
    config: resolveConfig(env),
    env,
    now: () => clock,
    setIntervalFn,
    clearIntervalFn,
  });

  return {
    calls,
    ctx,
    controller,
    advance(ms) {
      clock += ms;
    },
    fireTimer() {
      const timer = calls.timers.at(-1);
      assert.ok(timer, 'controller.start must register an interval timer');
      timer.cb();
    },
  };
}

it('injects a four-part update at the interval boundary from a real instrumented job, dedupes and stops on completion', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'job-status-e2e-structured-'));
  const store = join(tmp, 'job-progress');
  const logFile = join(tmp, 'job.log');
  const sessionId = 'e2e-session-structured';
  const jobId = 'e2e-job-structured';
  const env = makeEnv({ store, sessionId });

  let job = null;
  let waiter = null;
  try {
    job = spawnFakeJob({
      env,
      logFile,
      args: ['--job-id', jobId, '--session-id', sessionId, '--cadence', '0.5'],
    });
    waiter = spawnWaiter({
      env,
      args: [
        '--pid', String(job.child.pid),
        '--job-id', jobId,
        '--log', logFile,
        '--timeout', '30',
        '--interval', '0.05',
        '--message', 'Fake long job running',
      ],
    });

    await waitFor(() => existsSync(watcherPath(sessionId, { env })), {
      description: 'wait_for_job watcher record',
    });

    const harness = createStubHarness({ sessionId, env, cwd: tmp });
    harness.controller.start(harness.ctx);
    assert.equal(harness.calls.timers.length, 1);
    assert.equal(harness.calls.timers[0].ms, 1000, 'shortened 1s interval from env');

    // Baseline update inside the interval records the opening state.
    const first = await harness.controller.tick();
    assert.equal(first.emitted, true);
    assert.equal(harness.calls.entries.length, 1);

    // Wait for the real fake job to finish one step and start the next, so the
    // record has completed steps, a current running step and remaining steps.
    const watcher = readWatcher(sessionId, { env });
    assert.ok(watcher, 'watcher record must be readable for this session');
    await waitFor(() => {
      const record = readProgress(watcher, sessionId, { env });
      const steps = record?.steps ?? [];
      const done = steps.filter((step) => step.status === 'done');
      const running = steps.filter((step) => step.status === 'running');
      return done.length >= 1 && running.length === 1 ? record : null;
    }, { description: 'structured progress step transition' });

    // Before the interval boundary the changed render is suppressed.
    harness.advance(999);
    const beforeBoundary = await harness.controller.tick();
    assert.equal(beforeBoundary.emitted, false);
    assert.equal(beforeBoundary.reason, 'suppressed');
    assert.equal(harness.calls.entries.length, 1);

    // At the interval boundary the timer callback injects the four-part update.
    harness.advance(1);
    harness.fireTimer();
    await waitFor(() => harness.calls.entries.length === 2, {
      description: 'update injected by the timer at the interval boundary',
    });

    const injected = harness.calls.entries.at(-1);
    assert.equal(injected[0], ENTRY_TYPE);
    const text = injected[1].text;

    // (a) completed steps
    assert.match(text, /Completed: Prepare workspace/);
    // (b) current running step (with its job-supplied ETA)
    assert.match(text, /Current: Build packages — ETA 20s \(job-supplied\)/);
    // (c) remaining steps
    assert.match(text, /Remaining: Run test suite, Package release/);
    // (d) an ETA per remaining major step, provenance labelled distinctly
    assert.match(text, /Run test suite: ETA 30s \(extrapolated\)/);
    assert.match(text, /Package release: ETA 40s \(extrapolated\)/);
    assert.match(text, /job-supplied/);
    assert.match(text, /extrapolated/);

    // Visible through the non-turn-starting channels only.
    assert.equal(harness.calls.notify.length, 2);
    assert.ok(harness.calls.notify.at(-1)[0].includes('Build packages'));
    assert.equal(harness.calls.widget.length, 2);
    assert.equal(harness.calls.widget.at(-1)[0], WIDGET_KEY);
    assert.ok(harness.calls.widget.at(-1)[1].join('\n').includes('Build packages'));
    assert.equal(harness.calls.sendUserMessage.length, 0);

    // No duplicate injection within the interval, even as the job advances.
    harness.advance(500);
    const withinInterval = await harness.controller.tick();
    assert.equal(withinInterval.emitted, false);
    assert.equal(withinInterval.reason, 'suppressed');
    const sameBoundary = await harness.controller.tick();
    assert.equal(sameBoundary.emitted, false);
    assert.equal(harness.calls.entries.length, 2);
    assert.equal(harness.calls.notify.length, 2);

    // Job completion: the waiter exits and removes the watcher record.
    const jobExit = await job.done;
    assert.equal(jobExit.code, 0);
    const waiterExit = await waiter.done;
    assert.equal(waiterExit.code, 0, `waiter stderr: ${waiterExit.stderr}`);
    await waitFor(() => !existsSync(watcherPath(sessionId, { env })), {
      description: 'watcher record removal after job completion',
    });

    // No update after the watcher is gone; the status widget is cleared.
    harness.advance(10_000_000);
    const afterCompletion = await harness.controller.tick();
    assert.equal(afterCompletion.emitted, false);
    assert.equal(afterCompletion.reason, 'no-watcher');
    assert.equal(harness.calls.entries.length, 2, 'no entry after watcher removal');
    assert.equal(harness.calls.notify.length, 2, 'no notification after watcher removal');
    const cleared = harness.calls.widget.at(-1);
    assert.equal(cleared[0], WIDGET_KEY);
    assert.equal(cleared[1], undefined);
    assert.equal(harness.calls.sendUserMessage.length, 0);

    harness.controller.stop();
  } finally {
    if (job?.child && job.child.exitCode === null) job.child.kill('SIGKILL');
    if (waiter?.child && waiter.child.exitCode === null) waiter.child.kill('SIGKILL');
    rmSync(tmp, { recursive: true, force: true });
  }
});

it('drives the fallback log/state path for a real un-instrumented job', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'job-status-e2e-fallback-'));
  const store = join(tmp, 'job-progress');
  const logFile = join(tmp, 'fallback-job.log');
  const sessionId = 'e2e-session-fallback';
  const jobId = 'e2e-job-fallback';
  const env = makeEnv({ store, sessionId });

  let job = null;
  let waiter = null;
  try {
    job = spawnFakeJob({
      env,
      logFile,
      args: [
        '--job-id', jobId,
        '--cadence', '0.5',
        '--no-instrument',
      ],
    });
    waiter = spawnWaiter({
      env,
      args: [
        '--pid', String(job.child.pid),
        '--job-id', jobId,
        '--log', logFile,
        '--timeout', '30',
        '--interval', '0.05',
        '--message', 'Un-instrumented fake job running',
      ],
    });

    await waitFor(() => existsSync(watcherPath(sessionId, { env })), {
      description: 'wait_for_job watcher record for the un-instrumented job',
    });

    // Ensure the un-instrumented job has written at least one log line so the
    // fallback render has log data to show.
    await waitFor(
      () => readFileSync(logFile, 'utf8').includes('fake_long_job: prepare started'),
      { description: 'un-instrumented job log output' },
    );

    const harness = createStubHarness({ sessionId, env, cwd: tmp });
    harness.controller.start(harness.ctx);
    assert.equal(harness.calls.timers[0].ms, 1000);

    const first = await harness.controller.tick();
    assert.equal(first.emitted, true);
    assert.equal(harness.calls.entries.length, 1);
    const initialText = harness.calls.entries[0][1].text;
    assert.match(initialText, /Un-instrumented fake job running/);
    assert.match(initialText, /Progress source: fallback/);
    assert.match(initialText, /no structured/i);
    assert.match(initialText, /fallback-job\.log: fake_long_job:/);
    assert.doesNotMatch(initialText, /Completed:/);
    assert.match(initialText, /Recent log:/);

    // Wait for the job to write a later log line so the fallback render changes.
    await waitFor(
      () => readFileSync(logFile, 'utf8').includes('fake_long_job: build started'),
      { description: 'un-instrumented job log to advance' },
    );

    // Suppressed within the interval...
    harness.advance(500);
    const suppressed = await harness.controller.tick();
    assert.equal(suppressed.emitted, false);
    assert.equal(suppressed.reason, 'suppressed');
    assert.equal(harness.calls.entries.length, 1);

    // ...then a fresh fallback update at the interval boundary.
    harness.advance(500);
    const boundary = await harness.controller.tick();
    assert.equal(boundary.emitted, true);
    assert.equal(harness.calls.entries.length, 2);
    const updatedText = harness.calls.entries[1][1].text;
    assert.match(updatedText, /Progress source: fallback/);
    assert.ok(updatedText.includes('fake_long_job:'));
    assert.notEqual(updatedText, initialText);
    assert.equal(harness.calls.sendUserMessage.length, 0);

    // Completion stops injection exactly as on the structured path.
    const jobExit = await job.done;
    assert.equal(jobExit.code, 0);
    const waiterExit = await waiter.done;
    assert.equal(waiterExit.code, 0, `waiter stderr: ${waiterExit.stderr}`);
    await waitFor(() => !existsSync(watcherPath(sessionId, { env })), {
      description: 'watcher record removal for the un-instrumented job',
    });

    harness.advance(10_000_000);
    const afterCompletion = await harness.controller.tick();
    assert.equal(afterCompletion.emitted, false);
    assert.equal(afterCompletion.reason, 'no-watcher');
    assert.equal(harness.calls.entries.length, 2);
    assert.equal(harness.calls.notify.length, 2);
    const cleared = harness.calls.widget.at(-1);
    assert.equal(cleared[0], WIDGET_KEY);
    assert.equal(cleared[1], undefined);

    harness.controller.stop();
  } finally {
    if (job?.child && job.child.exitCode === null) job.child.kill('SIGKILL');
    if (waiter?.child && waiter.child.exitCode === null) waiter.child.kill('SIGKILL');
    rmSync(tmp, { recursive: true, force: true });
  }
});
