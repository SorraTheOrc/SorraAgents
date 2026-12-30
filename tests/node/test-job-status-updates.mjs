/**
 * Unit tests for the job-status-updates pi extension core
 * (SA-0MXN5377D0005LUA): watcher record reading, hybrid data sources,
 * interval/dedupe gating, timer lifecycle, watcher-disappearance stop and
 * optional rate-limited model summaries.
 *
 * The rendering primitives themselves are pinned by the contract tests in
 * tests/node/test-job-status-renderer.mjs; this file exercises the module
 * wiring around them with a stub ExtensionAPI/ExtensionContext (no live TUI).
 */

import { it, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import {
  safeName,
  watcherPath,
  readWatcher,
  readProgress,
  tailLogLines,
  resolveStoreRoot,
} from '../../pi-client/job-status-updates/watcher.js';
import {
  DEFAULT_INTERVAL_SECONDS,
  ENTRY_TYPE,
  WIDGET_KEY,
  resolveConfig,
  createStatusUpdateController,
  summarizeWithModel,
} from '../../pi-client/job-status-updates/controller.js';

const NOW = Date.UTC(2026, 11, 14, 12, 0, 0);

let tmp;
let store;
let logFile;

beforeEach(() => {
  tmp = mkdtempSync(join(tmpdir(), 'job-status-updates-'));
  store = join(tmp, 'progress-store');
  mkdirSync(store, { recursive: true });
  logFile = join(tmp, 'job.log');
});

afterEach(() => {
  rmSync(tmp, { recursive: true, force: true });
});

function envForStore() {
  return { WORKLOG_JOB_PROGRESS_DIR: store };
}

function writeWatcher(sessionId, overrides = {}) {
  const dir = join(store, safeName(sessionId));
  mkdirSync(dir, { recursive: true });
  const record = {
    schema_version: 1,
    record_type: 'watcher',
    job_id: 'job-1',
    session_id: sessionId,
    message: 'audit SA-0001 running',
    markers: [],
    logs: [logFile],
    timeout: 3600,
    started_at: '2026-12-14T11:45:00Z',
    progress_path: join(dir, 'job-1.json'),
    ...overrides,
  };
  writeFileSync(join(dir, '_watcher.json'), JSON.stringify(record));
  return record;
}

function writeProgress(sessionId, record) {
  const dir = join(store, safeName(sessionId));
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, 'job-1.json'), JSON.stringify(record));
  return record;
}

function sampleProgress(overrides = {}) {
  return {
    schema_version: 1,
    job_id: 'job-1',
    session_id: 'sess-1',
    message: 'Auditing SA-0001',
    status: 'running',
    started_at: '2026-12-14T11:45:00Z',
    updated_at: '2026-12-14T12:00:00Z',
    completed_at: null,
    steps: [
      { id: 'intake', label: 'Intake', status: 'done', eta_seconds: 0, eta_source: 'job' },
      { id: 'review', label: 'Deep review', status: 'running', eta_seconds: 300, eta_source: 'job' },
      { id: 'fixes', label: 'Apply fixes', status: 'pending', eta_seconds: 600, eta_source: 'extrapolated' },
    ],
    ...overrides,
  };
}

function makeHarness({ config, env = envForStore(), now = () => NOW, modelSummarizer } = {}) {
  const calls = {
    widget: [],
    notify: [],
    entries: [],
    sendUserMessage: [],
    timers: [],
    cleared: [],
  };
  const ctx = {
    hasUI: true,
    sessionManager: {
      getSessionId: () => 'sess-1',
      getCwd: () => tmp,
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
    const h = ++handle;
    calls.timers.push({ id: h, cb, ms });
    return h;
  };
  const clearIntervalFn = (h) => calls.cleared.push(h);
  const controller = createStatusUpdateController({
    pi,
    ctx,
    config: config ?? resolveConfig(env),
    env,
    now,
    setIntervalFn,
    clearIntervalFn,
    ...(modelSummarizer ? { modelSummarizer } : {}),
  });
  return { calls, ctx, pi, controller };
}

// ── watcher.js ──────────────────────────────────────────────────────────────

it('safeName mirrors the Python job_progress sanitiser', () => {
  assert.equal(safeName('sess-1'), 'sess-1');
  assert.equal(safeName('sess/1 a'), 'sess_1_a');
  assert.equal(safeName('../escape'), 'escape');
  assert.equal(safeName(''), '_empty_');
  assert.equal(safeName('a'.repeat(200)).length, 120);
});

it('resolveStoreRoot prefers WORKLOG_JOB_PROGRESS_DIR and falls back to repoRoot', () => {
  assert.equal(resolveStoreRoot({ env: envForStore() }), store);
  assert.equal(
    resolveStoreRoot({ env: {}, repoRoot: tmp }),
    join(tmp, '.worklog', 'tmp', 'job-progress'),
  );
});

it('readWatcher returns the watcher only for its own session', () => {
  writeWatcher('sess-1');
  writeWatcher('sess-2');

  const own = readWatcher('sess-1', { env: envForStore() });
  assert.equal(own.job_id, 'job-1');
  assert.equal(own.session_id, 'sess-1');

  const other = readWatcher('sess-2', { env: envForStore() });
  assert.equal(other.session_id, 'sess-2');

  assert.equal(readWatcher('sess-3', { env: envForStore() }), null);
  assert.equal(watcherPath('sess-1', { env: envForStore() }).endsWith('_watcher.json'), true);
});

it('readWatcher rejects a record whose session_id does not match its directory', () => {
  writeWatcher('sess-1', { session_id: 'someone-else' });
  assert.equal(readWatcher('sess-1', { env: envForStore() }), null);
});

it('readWatcher tolerates corrupt and non-watcher records', () => {
  const dir = join(store, 'sess-corrupt');
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, '_watcher.json'), '{"broken":');
  assert.equal(readWatcher('sess-corrupt', { env: envForStore() }), null);

  writeWatcher('sess-wrongtype', { record_type: 'progress' });
  assert.equal(readWatcher('sess-wrongtype', { env: envForStore() }), null);
});

it('readProgress uses progress_path first and derives the path otherwise', () => {
  const watcher = writeWatcher('sess-1');
  writeProgress('sess-1', sampleProgress());
  const record = readProgress(watcher, 'sess-1', { env: envForStore() });
  assert.equal(record.job_id, 'job-1');

  // progress_path absent → derived from session dir + job id
  const derivedWatcher = writeWatcher('sess-derived', { progress_path: null });
  writeProgress('sess-derived', sampleProgress({ session_id: 'sess-derived' }));
  const derived = readProgress(derivedWatcher, 'sess-derived', { env: envForStore() });
  assert.equal(derived.job_id, 'job-1');
});

it('readProgress refuses a record owned by another session and degrades on corruption', () => {
  const watcher = writeWatcher('sess-1');
  writeProgress('sess-1', sampleProgress({ session_id: 'sess-other' }));
  assert.equal(readProgress(watcher, 'sess-1', { env: envForStore() }), null);

  writeFileSync(watcher.progress_path, '{not json');
  assert.equal(readProgress(watcher, 'sess-1', { env: envForStore() }), null);
});

it('tailLogLines deterministically returns bounded trailing log lines', () => {
  writeFileSync(logFile, 'line 1\nline 2\nline 3\nline 4\n\n');
  const lines = tailLogLines([logFile, join(tmp, 'missing.log')], { maxLines: 2 });
  assert.equal(lines.length, 2);
  assert.ok(lines[0].includes('line 3'));
  assert.ok(lines[1].includes('line 4'));
  // Deterministic across calls.
  assert.deepEqual(lines, tailLogLines([logFile], { maxLines: 2 }));
  assert.deepEqual(tailLogLines([], {}), []);
});

// ── resolveConfig ───────────────────────────────────────────────────────────

it('resolveConfig defaults to 900s and reads env overrides', () => {
  const base = resolveConfig({});
  assert.equal(base.intervalSeconds, DEFAULT_INTERVAL_SECONDS);
  assert.equal(base.intervalSeconds, 900);
  assert.equal(base.modelSummary, false);

  const tuned = resolveConfig({
    PI_JOB_STATUS_INTERVAL_SECONDS: '2',
    PI_JOB_STATUS_MODEL_SUMMARY: '1',
  });
  assert.equal(tuned.intervalSeconds, 2);
  assert.equal(tuned.modelSummary, true);

  // Invalid intervals fall back to the default.
  assert.equal(resolveConfig({ PI_JOB_STATUS_INTERVAL_SECONDS: 'nope' }).intervalSeconds, 900);
  assert.equal(resolveConfig({ PI_JOB_STATUS_INTERVAL_SECONDS: '-5' }).intervalSeconds, 900);
});

// ── controller: injection and data paths ────────────────────────────────────

it('stays silent when there is no active watcher for the session', async () => {
  const { calls, controller } = makeHarness();
  const result = await controller.tick();
  assert.equal(result.emitted, false);
  assert.equal(result.reason, 'no-watcher');
  assert.equal(calls.entries.length, 0);
  assert.equal(calls.notify.length, 0);
});

it('stays silent and never throws when the session context is stale', async () => {
  const { calls, controller, ctx } = makeHarness();
  ctx.sessionManager = {
    getSessionId: () => {
      throw new Error('stale ctx');
    },
    getCwd: () => tmp,
  };
  const result = await controller.tick();
  assert.equal(result.emitted, false);
  assert.equal(calls.entries.length, 0);
});

it('injects a four-part structured update via setWidget, notify and appendEntry only', async () => {
  writeWatcher('sess-1');
  writeProgress('sess-1', sampleProgress());
  const { calls, controller } = makeHarness();

  const result = await controller.tick();
  assert.equal(result.emitted, true);

  // Transcript durability through appendEntry (never sendUserMessage).
  assert.equal(calls.entries.length, 1);
  assert.equal(calls.entries[0][0], ENTRY_TYPE);
  const text = calls.entries[0][1].text;
  assert.match(text, /completed/i);
  assert.match(text, /current/i);
  assert.match(text, /remaining/i);
  assert.ok(text.includes('Deep review'));
  assert.ok(text.includes('Apply fixes'));
  assert.ok(text.includes('5m'));
  assert.ok(text.includes('10m'));
  assert.match(text, /job-supplied/i);
  assert.match(text, /extrapolated/i);
  assert.equal(calls.sendUserMessage.length, 0);

  // Immediate visibility channels during a blocking tool call.
  assert.equal(calls.notify.length, 1);
  assert.ok(calls.notify[0][0].includes('Deep review'));
  assert.equal(calls.widget.length, 1);
  assert.equal(calls.widget[0][0], WIDGET_KEY);
  assert.ok(Array.isArray(calls.widget[0][1]));
  assert.ok(calls.widget[0][1].join('\n').includes('Deep review'));
});

it('uses the deterministic log/state fallback when no structured record exists', async () => {
  writeWatcher('sess-1', { progress_path: join(store, 'sess-1', 'missing.json') });
  writeFileSync(logFile, 'compiling shared package\nrunning unit tests\n');
  const { calls, controller } = makeHarness();

  const result = await controller.tick();
  assert.equal(result.emitted, true);
  const text = calls.entries[0][1].text;
  assert.match(text, /fallback|no structured/i);
  assert.ok(text.includes('running unit tests'));
  assert.ok(text.includes('audit SA-0001 running'));
});

// ── controller: interval gating and watcher disappearance ───────────────────

it('dedupes within an interval and emits again at the next boundary', async () => {
  writeWatcher('sess-1');
  writeProgress('sess-1', sampleProgress());
  let clock = NOW;
  const { calls, controller } = makeHarness({ now: () => clock });

  assert.equal((await controller.tick()).emitted, true);
  assert.equal((await controller.tick()).emitted, false);
  clock += 899_999;
  assert.equal((await controller.tick()).emitted, false);
  clock += 1; // boundary reached; structured content unchanged → identical render
  assert.equal((await controller.tick()).emitted, false); // identical text suppressed
  assert.equal(calls.entries.length, 1);

  // Changed content at the original boundary emits (suppression must not
  // consume the interval), then dedupes again.
  writeProgress('sess-1', sampleProgress({ message: 'Auditing SA-0002' }));
  assert.equal((await controller.tick()).emitted, true);
  assert.equal((await controller.tick()).emitted, false);
  assert.equal(calls.entries.length, 2);
  assert.ok(calls.entries[1][1].text.includes('Auditing SA-0002'));

  // The next interval boundary emits the next changed update.
  clock += 900_000;
  writeProgress('sess-1', sampleProgress({ message: 'Auditing SA-0003' }));
  assert.equal((await controller.tick()).emitted, true);
  assert.equal(calls.entries.length, 3);
  assert.ok(calls.entries[2][1].text.includes('Auditing SA-0003'));
});

it('stops updating when the watcher disappears and clears the widget', async () => {
  writeWatcher('sess-1');
  writeProgress('sess-1', sampleProgress());
  let clock = NOW;
  const { calls, controller } = makeHarness({ now: () => clock });

  assert.equal((await controller.tick()).emitted, true);
  rmSync(watcherPath('sess-1', { env: envForStore() }));

  clock += 1_800_000;
  const result = await controller.tick();
  assert.equal(result.emitted, false);
  assert.equal(result.reason, 'no-watcher');
  assert.equal(calls.entries.length, 1, 'no entry appended after watcher removal');
  assert.equal(calls.notify.length, 1, 'no notification after watcher removal');
  const cleared = calls.widget.at(-1);
  assert.equal(cleared[0], WIDGET_KEY);
  assert.equal(cleared[1], undefined);
});

// ── controller: timer lifecycle ─────────────────────────────────────────────

it('start creates the interval timer from config and stop clears it', async () => {
  writeWatcher('sess-1');
  writeProgress('sess-1', sampleProgress());
  const { calls, controller, ctx } = makeHarness({
    env: { ...envForStore(), PI_JOB_STATUS_INTERVAL_SECONDS: '2' },
  });

  controller.start(ctx);
  assert.equal(calls.timers.length, 1);
  assert.equal(calls.timers[0].ms, 2_000);

  // Firing the timer callback runs a tick and injects.
  calls.timers[0].cb();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(calls.entries.length, 1);

  controller.stop();
  assert.deepEqual(calls.cleared, [calls.timers[0].id]);
  controller.stop(); // idempotent
  assert.deepEqual(calls.cleared, [calls.timers[0].id]);
});

it('default timer interval is 15 minutes', () => {
  const { calls, controller, ctx } = makeHarness({ env: envForStore() });
  controller.start(ctx);
  assert.equal(calls.timers[0].ms, 900_000);
  controller.stop();
});

// ── controller: optional model summary ──────────────────────────────────────

it('does not invoke the model summariser unless model-summary is opted in', async () => {
  writeWatcher('sess-1');
  writeProgress('sess-1', sampleProgress());
  let modelCalls = 0;
  const { controller } = makeHarness({
    env: envForStore(), // no PI_JOB_STATUS_MODEL_SUMMARY
    modelSummarizer: async () => {
      modelCalls += 1;
      return 'model note';
    },
  });

  const result = await controller.tick();
  assert.equal(result.emitted, true);
  assert.equal(modelCalls, 0);
  assert.ok(!result.text.includes('model note'));
});

it('appends one rate-limited model summary per interval when opted in', async () => {
  writeWatcher('sess-1');
  writeProgress('sess-1', sampleProgress());
  let clock = NOW;
  const modelCalls = [];
  const { calls, controller } = makeHarness({
    env: { ...envForStore(), PI_JOB_STATUS_MODEL_SUMMARY: 'true' },
    now: () => clock,
    modelSummarizer: async ({ text }) => {
      modelCalls.push(text);
      return 'model note: healthy';
    },
  });

  assert.equal((await controller.tick()).emitted, true);
  assert.equal(modelCalls.length, 1);
  assert.match(calls.entries[0][1].text, /model note: healthy/);
  // All four deterministic elements remain present alongside the model note.
  assert.match(calls.entries[0][1].text, /completed/i);
  assert.match(calls.entries[0][1].text, /remaining/i);

  // Within the interval the model is not called again.
  writeProgress('sess-1', sampleProgress({ message: 'Auditing SA-0003' }));
  clock += 100_000;
  assert.equal((await controller.tick()).emitted, false);
  assert.equal(modelCalls.length, 1);

  // Next interval allows one more call.
  clock += 800_000;
  assert.equal((await controller.tick()).emitted, true);
  assert.equal(modelCalls.length, 2);
});

it('degrades to the deterministic summary when the model call fails', async () => {
  writeWatcher('sess-1');
  writeProgress('sess-1', sampleProgress());
  const { calls, controller } = makeHarness({
    env: { ...envForStore(), PI_JOB_STATUS_MODEL_SUMMARY: '1' },
    modelSummarizer: async () => {
      throw new Error('provider unavailable');
    },
  });

  const result = await controller.tick();
  assert.equal(result.emitted, true);
  assert.match(calls.entries[0][1].text, /completed/i);
  assert.match(calls.entries[0][1].text, /remaining/i);
  assert.ok(!/model note/i.test(calls.entries[0][1].text));
});

it('summarizeWithModel returns null without a usable model or on failure', async () => {
  assert.equal(await summarizeWithModel({ ctx: {}, text: 'status' }), null);

  const failing = {
    modelRegistry: {
      getAvailable: () => [{ id: 'm' }],
      hasConfiguredAuth: () => true,
      complete: async () => {
        throw new Error('boom');
      },
    },
  };
  assert.equal(await summarizeWithModel({ ctx: failing, text: 'status' }), null);

  const ok = {
    modelRegistry: {
      getAvailable: () => [{ id: 'm' }],
      hasConfiguredAuth: () => true,
      complete: async () => ({
        content: [
          { type: 'thinking', thinking: 'hidden' },
          { type: 'text', text: '  still reviewing fixes  ' },
        ],
      }),
    },
  };
  assert.equal(await summarizeWithModel({ ctx: ok, text: 'status' }), 'still reviewing fixes');
});
