/**
 * Contract tests for pi-client/job-status-updates/renderer.js
 * (SA-0MXN527L50031KWM, contract for sibling SA-0MXN5377D0005LUA).
 *
 * These tests are authored **before** the renderer so the pure rendering and
 * update-gating contract is pinned by executable specification. Until the
 * module lands every case is registered as skipped with the missing-module
 * reason so the dev suite stays green (the Node runner counts a failing `todo`
 * subtest as a suite failure). The guard clears itself the moment the module
 * exists, at which point every assertion is enforced normally — the
 * implementation child leaves this file unchanged.
 *
 * Contract exercised here
 * -----------------------
 * Module: `pi-client/job-status-updates/renderer.js` — pure ESM, no Pi imports.
 *
 * `renderStatusUpdate(record, fallbackLines = [], { now } = {}) => string`
 *   - Renders the four required content elements: completed steps, the
 *     currently running step, remaining steps, and a per-step ETA for every
 *     remaining step. `now` is epoch milliseconds.
 *   - Includes the record's narrative `message`.
 *   - Durations render compactly: 45s -> `45s`, 300s -> `5m`, 600s -> `10m`.
 *   - ETA provenance is labelled distinctly: eta_source `job` -> text
 *     `job-supplied`; eta_source `extrapolated` -> text `extrapolated`.
 *   - Fallback path: when there is no structured step data (empty/missing
 *     `record`, or `record.steps` empty/absent), renders a deterministic
 *     summary that carries the `message` and every supplied fallback log line
 *     and marks itself as fallback / no-structured-data.
 *
 * `createUpdateGate({ intervalSeconds = 900 } = {}) => { shouldEmit(text, nowMs) }`
 *   - `shouldEmit(text, nowMs)` returns a boolean; `nowMs` is epoch
 *     milliseconds and `intervalSeconds` is seconds (default 900 = 15 min).
 *   - The first call emits.
 *   - Identical consecutive renders are suppressed, even at a later interval
 *     boundary; suppression never consumes the interval.
 *   - Changed text emits only once at least `intervalSeconds * 1000` ms have
 *     elapsed since the last emit, so an interval boundary produces exactly
 *     one update no matter how many times it is polled.
 *
 * Run with:
 *   node --test tests/node/test-job-status-renderer.mjs
 */

import { it as nodeIt } from 'node:test';
import assert from 'node:assert/strict';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const MODULE_PATH = join(
  __dirname,
  '..',
  '..',
  'pi-client',
  'job-status-updates',
  'renderer.js',
);

// Red-first guard: every case records the missing-module reason as a skip
// until renderer.js exists, self-clearing the moment the module lands.
let renderer = null;
let importError = null;
try {
  renderer = await import(pathToFileURL(MODULE_PATH).href);
} catch (err) {
  importError = err;
}
const RED_FIRST = renderer === null;

/** Register a test that is visibly red-first (skipped) until renderer.js exists. */
function it(name, fn) {
  if (RED_FIRST) {
    const reason = `red-first missing module renderer.js: ${importError?.message || 'module not found'}`;
    return nodeIt(name, { skip: reason }, fn);
  }
  return nodeIt(name, fn);
}

function api() {
  if (!renderer) {
    throw new Error(
      `renderer.js is not implemented yet (${importError?.message || 'module missing'})`,
    );
  }
  return renderer;
}

function renderStatusUpdate(...args) {
  return api().renderStatusUpdate(...args);
}

function createUpdateGate(...args) {
  return api().createUpdateGate(...args);
}

// ── Fixtures ────────────────────────────────────────────────────────────────

const NOW = Date.UTC(2026, 11, 14, 12, 0, 0);

function sampleRecord(overrides = {}) {
  return {
    schema_version: 1,
    job_id: 'job-1',
    session_id: 'sess-1',
    message: 'Auditing SA-0MX',
    status: 'running',
    started_at: '2026-12-14T11:45:00Z',
    updated_at: '2026-12-14T12:00:00Z',
    completed_at: null,
    steps: [
      {
        id: 'intake',
        label: 'Intake',
        status: 'done',
        eta_seconds: 0,
        eta_source: 'job',
      },
      {
        id: 'review',
        label: 'Deep review',
        status: 'running',
        eta_seconds: 300,
        eta_source: 'job',
      },
      {
        id: 'fixes',
        label: 'Apply fixes',
        status: 'pending',
        eta_seconds: 600,
        eta_source: 'extrapolated',
      },
      {
        id: 'report',
        label: 'Write report',
        status: 'pending',
        eta_seconds: 1200,
        eta_source: 'extrapolated',
      },
    ],
    ...overrides,
  };
}

// ── Four content elements ───────────────────────────────────────────────────

it('renderStatusUpdate includes all four required content elements', () => {
  const text = renderStatusUpdate(sampleRecord(), [], { now: NOW });
  assert.equal(typeof text, 'string');
  assert.ok(text.trim().length > 0, 'render should not be empty');

  // Narrative message
  assert.ok(text.includes('Auditing SA-0MX'), 'message should be rendered');

  // (a) completed steps
  assert.match(text, /completed/i);
  assert.ok(text.includes('Intake'), 'completed step label missing');

  // (b) current running step
  assert.match(text, /current/i);
  assert.ok(text.includes('Deep review'), 'current step label missing');

  // (c) remaining steps
  assert.match(text, /remaining/i);
  assert.ok(text.includes('Apply fixes'), 'remaining step label missing');
  assert.ok(text.includes('Write report'), 'second remaining step label missing');

  // (d) per-step ETA for each remaining step
  assert.ok(text.includes('5m'), 'current step ETA missing');
  assert.ok(text.includes('10m'), 'first remaining step ETA missing');
  assert.ok(text.includes('20m'), 'second remaining step ETA missing');
});

it('renderer formats short duration ETAs', () => {
  const record = sampleRecord({
    steps: [
      {
        id: 'short',
        label: 'Short step',
        status: 'running',
        eta_seconds: 45,
        eta_source: 'job',
      },
    ],
  });
  const text = renderStatusUpdate(record, [], { now: NOW });
  assert.ok(text.includes('45s'), `expected 45s in:\n${text}`);
});

// ── ETA provenance labelling ────────────────────────────────────────────────

it('job-supplied and extrapolated ETAs are labelled distinctly', () => {
  const text = renderStatusUpdate(sampleRecord(), [], { now: NOW });
  assert.match(text, /job-supplied/i);
  assert.match(text, /extrapolated/i);
});

it('job-supplied ETA is not labelled extrapolated', () => {
  const record = sampleRecord({
    steps: [
      {
        id: 'only',
        label: 'Only step',
        status: 'running',
        eta_seconds: 300,
        eta_source: 'job',
      },
    ],
  });
  const text = renderStatusUpdate(record, [], { now: NOW });
  assert.ok(text.includes('5m'));
  assert.match(text, /job-supplied/i);
  assert.ok(!/extrapolated/i.test(text), 'job ETA must not be labelled extrapolated');
});

// ── Fallback path ───────────────────────────────────────────────────────────

it('fallback path renders log/state lines when structured steps are absent', () => {
  const record = sampleRecord({ steps: [] });
  const fallbackLines = [
    'last log: compiling shared package',
    'last log: running unit tests',
  ];
  const text = renderStatusUpdate(record, fallbackLines, { now: NOW });

  assert.ok(text.includes('Auditing SA-0MX'), 'message missing from fallback');
  for (const line of fallbackLines) {
    assert.ok(text.includes(line), `fallback line missing: ${line}`);
  }
  assert.match(text, /fallback|no structured/i);
});

it('fallback path tolerates a null record and renders deterministically', () => {
  const fallbackLines = ['job log line one', 'job log line two'];
  const text = renderStatusUpdate(null, fallbackLines, { now: NOW });
  for (const line of fallbackLines) {
    assert.ok(text.includes(line), `fallback line missing: ${line}`);
  }
  assert.equal(text, renderStatusUpdate(null, fallbackLines, { now: NOW }));

  const empty = renderStatusUpdate({}, [], { now: NOW });
  assert.equal(typeof empty, 'string');
  assert.ok(empty.trim().length > 0);
});

// ── Interval / dedupe gating ────────────────────────────────────────────────

it('identical consecutive renders are suppressed even at later boundaries', () => {
  const gate = createUpdateGate();
  const t0 = 1_000_000;

  assert.equal(gate.shouldEmit('same update', t0), true);
  assert.equal(gate.shouldEmit('same update', t0 + 1), false);
  assert.equal(gate.shouldEmit('same update', t0 + 900_000), false);
  assert.equal(gate.shouldEmit('same update', t0 + 1_800_000), false);
});

it('interval boundary produces exactly one update by default (15 minutes)', () => {
  const gate = createUpdateGate();
  const t0 = 1_000_000;

  assert.equal(gate.shouldEmit('first', t0), true);
  // Before the boundary: suppressed.
  assert.equal(gate.shouldEmit('second', t0 + 899_999), false);
  // At the boundary: emits exactly once, however often it is polled.
  assert.equal(gate.shouldEmit('second', t0 + 900_000), true);
  assert.equal(gate.shouldEmit('second', t0 + 900_000), false);
  assert.equal(gate.shouldEmit('third', t0 + 900_001), false);
  // Next boundary emits the next changed update once.
  assert.equal(gate.shouldEmit('third', t0 + 1_800_000), true);
  assert.equal(gate.shouldEmit('third', t0 + 1_800_000), false);
});

it('suppression does not consume the interval', () => {
  const gate = createUpdateGate();
  const t0 = 1_000_000;

  assert.equal(gate.shouldEmit('a', t0), true);
  // Suppressed because identical — must not reset the interval clock.
  assert.equal(gate.shouldEmit('a', t0 + 500_000), false);
  // Changed text at the original boundary still emits.
  assert.equal(gate.shouldEmit('b', t0 + 900_000), true);
});

it('the interval is configurable', () => {
  const gate = createUpdateGate({ intervalSeconds: 60 });

  assert.equal(gate.shouldEmit('one', 0), true);
  assert.equal(gate.shouldEmit('two', 59_999), false);
  assert.equal(gate.shouldEmit('two', 60_000), true);
  assert.equal(gate.shouldEmit('three', 119_999), false);
  assert.equal(gate.shouldEmit('three', 120_000), true);
});
