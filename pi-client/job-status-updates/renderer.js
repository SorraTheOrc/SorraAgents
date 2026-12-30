/**
 * renderer.js — pure, dependency-free rendering and update gating for the
 * `job-status-updates` pi client extension (SA-0MXN5377D0005LUA).
 *
 * NO Pi imports: this module is unit tested in plain Node by
 * `tests/node/test-job-status-renderer.mjs` (contract) and
 * `tests/node/test-job-status-updates.mjs`.
 */

/** Default update interval in seconds (15 minutes). */
export const DEFAULT_INTERVAL_SECONDS = 900;

/**
 * Format a duration (seconds) compactly: 45 -> `45s`, 300 -> `5m`,
 * 600 -> `10m`, 1200 -> `20m`.
 *
 * @param {unknown} seconds
 * @returns {string}
 */
export function formatDuration(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return 'unknown';
  const total = Math.round(value);
  if (total < 60) return `${total}s`;
  if (total < 3600) {
    const minutes = Math.floor(total / 60);
    const remainder = total % 60;
    return remainder === 0 ? `${minutes}m` : `${minutes}m${remainder}s`;
  }
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  return minutes === 0 ? `${hours}h` : `${hours}h${minutes}m`;
}

/**
 * Label ETA provenance distinctly: `job` -> `job-supplied`,
 * `extrapolated` -> `extrapolated`.
 *
 * @param {unknown} source
 * @returns {string}
 */
export function etaProvenance(source) {
  const value = String(source ?? '').trim().toLowerCase();
  if (value === 'job') return 'job-supplied';
  if (value === 'extrapolated') return 'extrapolated';
  return 'unspecified';
}

function stepLabel(step) {
  return String(step?.label || step?.id || 'step');
}

function formatEta(step) {
  const eta = formatDuration(step?.eta_seconds);
  const source = etaProvenance(step?.eta_source);
  return eta === 'unknown' ? 'ETA unknown' : `ETA ${eta} (${source})`;
}

function renderStructured(record, steps) {
  const message = String(record?.message || 'job progress');
  const done = steps.filter((step) => step?.status === 'done');
  const running = steps.find((step) => step?.status === 'running') || null;
  const remaining = steps.filter(
    (step) => step?.status !== 'done' && step?.status !== 'running',
  );

  const lines = [`[job-status] ${message}`];
  lines.push(
    `Completed: ${done.length ? done.map(stepLabel).join(', ') : 'none'}`,
  );
  lines.push(
    `Current: ${running ? `${stepLabel(running)} — ${formatEta(running)}` : 'none'}`,
  );
  lines.push(
    `Remaining: ${remaining.length ? remaining.map(stepLabel).join(', ') : 'none'}`,
  );
  if (remaining.length) {
    lines.push('Remaining ETAs:');
    for (const step of remaining) {
      lines.push(`  - ${stepLabel(step)}: ${formatEta(step)}`);
    }
  }
  return lines.join('\n');
}

function renderFallback(record, fallbackLines) {
  const message = String(record?.message || '(no progress record)');
  const lines = [`[job-status] ${message}`];
  lines.push('Progress source: fallback (no structured progress data)');
  if (record?.status) lines.push(`Status: ${record.status}`);
  if (record?.started_at) lines.push(`Started: ${record.started_at}`);
  if (Array.isArray(fallbackLines) && fallbackLines.length > 0) {
    lines.push('Recent log:');
    for (const line of fallbackLines) {
      lines.push(`  - ${String(line)}`);
    }
  } else {
    lines.push('Recent log: (no log lines available)');
  }
  return lines.join('\n');
}

/**
 * Render one four-part status update from a progress record (or the
 * deterministic fallback when no structured steps exist).
 *
 * The four required content elements are: (a) completed steps, (b) the
 * currently running step, (c) remaining steps and (d) an ETA per remaining
 * major step with job-supplied vs extrapolated provenance labelled distinctly.
 *
 * @param {object | null | undefined} record Structured progress record.
 * @param {string[]} [fallbackLines] Deterministic log/state lines.
 * @param {{ now?: number }} [options]
 * @returns {string}
 */
export function renderStatusUpdate(record, fallbackLines = [], { now: _now } = {}) {
  const steps = Array.isArray(record?.steps) ? record.steps : [];
  if (steps.length > 0) return renderStructured(record, steps);
  return renderFallback(record, fallbackLines);
}

/**
 * Create an interval/dedupe gate.
 *
 * `shouldEmit(text, nowMs)` returns true for the first call, suppresses
 * identical consecutive renders (without consuming the interval) and allows a
 * changed render only once at least `intervalSeconds * 1000` ms have elapsed
 * since the last emitted update.
 *
 * @param {{ intervalSeconds?: number }} [options]
 * @returns {{ shouldEmit: (text: string, nowMs: number) => boolean }}
 */
export function createUpdateGate({ intervalSeconds = DEFAULT_INTERVAL_SECONDS } = {}) {
  const seconds = Number(intervalSeconds);
  const intervalMs = (Number.isFinite(seconds) && seconds > 0 ? seconds : DEFAULT_INTERVAL_SECONDS) * 1000;
  let lastText = null;
  let lastEmitMs = null;

  return {
    shouldEmit(text, nowMs) {
      const value = String(text ?? '');
      if (lastEmitMs === null) {
        lastText = value;
        lastEmitMs = nowMs;
        return true;
      }
      if (value === lastText) return false;
      if (nowMs - lastEmitMs >= intervalMs) {
        lastText = value;
        lastEmitMs = nowMs;
        return true;
      }
      return false;
    },
  };
}
