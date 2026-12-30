/**
 * controller.js — Pi-independent orchestration for the `job-status-updates`
 * pi client extension (SA-0MXN5377D0005LUA).
 *
 * Holds the per-session timer, reads only this session's watcher record,
 * renders via `renderer.js`, optionally asks a model for one rate-limited
 * narrative summary per interval, and injects through the non-turn-starting
 * channels (`ctx.ui.setWidget`, `ctx.ui.notify`, `pi.appendEntry`). It never
 * calls `pi.sendUserMessage`, so an in-flight run is never restarted/steered.
 *
 * NO Pi imports: unit tested in plain Node with a stub ExtensionAPI/Context.
 */

import {
  DEFAULT_INTERVAL_SECONDS as RENDERER_DEFAULT_INTERVAL,
  createUpdateGate,
  renderStatusUpdate,
} from './renderer.js';
import { readProgress, readWatcher, tailLogLines } from './watcher.js';

export const DEFAULT_INTERVAL_SECONDS = RENDERER_DEFAULT_INTERVAL;
export const ENTRY_TYPE = 'job-status-update';
export const WIDGET_KEY = 'job-status-updates';

const INTERVAL_ENV = 'PI_JOB_STATUS_INTERVAL_SECONDS';
const MODEL_SUMMARY_ENV = 'PI_JOB_STATUS_MODEL_SUMMARY';
const FALLBACK_LOG_LINES = 5;

function truthy(value) {
  return ['1', 'true', 'yes', 'on'].includes(String(value ?? '').trim().toLowerCase());
}

/**
 * Resolve extension configuration from the environment.
 *
 * @param {Record<string, string | undefined>} [env]
 * @returns {{ intervalSeconds: number, modelSummary: boolean }}
 */
export function resolveConfig(env = process.env) {
  let intervalSeconds = DEFAULT_INTERVAL_SECONDS;
  const rawInterval = env?.[INTERVAL_ENV];
  if (rawInterval !== undefined && String(rawInterval).trim() !== '') {
    const parsed = Number(rawInterval);
    if (Number.isFinite(parsed) && parsed > 0) intervalSeconds = parsed;
  }
  return Object.freeze({
    intervalSeconds,
    modelSummary: truthy(env?.[MODEL_SUMMARY_ENV]),
  });
}

function safeSessionId(ctx) {
  try {
    const id = ctx?.sessionManager?.getSessionId?.();
    return id ? String(id) : null;
  } catch {
    return null;
  }
}

function safeCwd(ctx) {
  try {
    const cwd = ctx?.sessionManager?.getCwd?.();
    return cwd ? String(cwd) : undefined;
  } catch {
    return undefined;
  }
}

function safeSetWidget(ctx, lines) {
  try {
    ctx?.ui?.setWidget?.(WIDGET_KEY, lines);
  } catch {
    // Stale/replaced UI handle — nothing to do.
  }
}

function safeNotify(ctx, text) {
  try {
    ctx?.ui?.notify?.(text, 'info');
  } catch {
    // Stale/replaced UI handle — nothing to do.
  }
}

/**
 * Optional model-generated narrative summary via `ctx.modelRegistry`.
 * Returns `null` when no usable model exists or the call fails, so the caller
 * degrades to the deterministic summary.
 *
 * @param {{ ctx: any, text: string, nowMs?: number }} args
 * @returns {Promise<string | null>}
 */
export async function summarizeWithModel({ ctx, text, nowMs = Date.now() }) {
  try {
    const registry = ctx?.modelRegistry;
    if (!registry || typeof registry.complete !== 'function') return null;

    let model = null;
    const available =
      typeof registry.getAvailable === 'function' ? registry.getAvailable() : [];
    if (Array.isArray(available) && available.length > 0) {
      if (typeof registry.hasConfiguredAuth === 'function') {
        model =
          available.find((candidate) => {
            try {
              return registry.hasConfiguredAuth(candidate);
            } catch {
              return false;
            }
          }) || null;
      } else {
        model = available[0];
      }
    }
    if (!model) return null;

    const response = await registry.complete(
      model,
      {
        messages: [
          {
            role: 'user',
            content: [
              {
                type: 'text',
                text: `In one short sentence, summarise this background job status for the operator:\n${text}`,
              },
            ],
            timestamp: nowMs,
          },
        ],
      },
      {
        maxTokens: 120,
        ...(ctx.signal ? { signal: ctx.signal } : {}),
      },
    );

    const content = response?.content;
    if (!Array.isArray(content)) return null;
    const summary = content
      .filter((part) => part?.type === 'text' && typeof part.text === 'string')
      .map((part) => part.text)
      .join(' ')
      .replace(/\s+/g, ' ')
      .trim();
    return summary ? summary.slice(0, 300) : null;
  } catch {
    return null;
  }
}

/**
 * Create a per-session status-update controller.
 *
 * @param {object} options
 * @param {any} options.pi
 * @param {any} [options.ctx] Initial session context (normal flow supplies it via `start`).
 * @param {{ intervalSeconds: number, modelSummary: boolean }} [options.config]
 * @param {Record<string, string | undefined>} [options.env]
 * @param {() => number} [options.now]
 * @param {typeof setInterval} [options.setIntervalFn]
 * @param {typeof clearInterval} [options.clearIntervalFn]
 * @param {(args: any) => Promise<string | null>} [options.modelSummarizer]
 */
export function createStatusUpdateController({
  pi,
  ctx: initialCtx,
  config = resolveConfig(process.env),
  env = process.env,
  now = () => Date.now(),
  setIntervalFn = setInterval,
  clearIntervalFn = clearInterval,
  modelSummarizer = summarizeWithModel,
} = {}) {
  let activeCtx = initialCtx ?? null;
  let timer = null;
  let gate = createUpdateGate({ intervalSeconds: config.intervalSeconds });
  let lastModelSummaryMs = null;
  let tickInFlight = false;

  async function tick() {
    if (tickInFlight) return { emitted: false, reason: 'in-progress' };
    tickInFlight = true;
    try {
      const ctx = activeCtx;
      const sessionId = safeSessionId(ctx);
      if (!sessionId) return { emitted: false, reason: 'no-session' };
      const repoRoot = safeCwd(ctx);

      const watcher = readWatcher(sessionId, { env, repoRoot });
      if (!watcher) {
        safeSetWidget(ctx, undefined);
        return { emitted: false, reason: 'no-watcher', sessionId };
      }

      const progress = readProgress(watcher, sessionId, { env, repoRoot });
      const hasStructuredSteps =
        Array.isArray(progress?.steps) && progress.steps.length > 0;
      const fallbackLines = hasStructuredSteps
        ? []
        : tailLogLines(watcher.logs || [], { maxLines: FALLBACK_LOG_LINES });

      const renderRecord = hasStructuredSteps
        ? progress
        : progress && Object.keys(progress).length > 0 && Array.isArray(progress.steps)
          ? progress
          : {
              job_id: watcher.job_id || '',
              session_id: sessionId,
              message:
                watcher.message || `watching ${watcher.job_id || 'background job'}`,
              status: 'running',
              started_at: watcher.started_at || '',
              steps: [],
            };

      const nowMs = now();
      let text = renderStatusUpdate(renderRecord, fallbackLines, { now: nowMs });

      if (
        config.modelSummary &&
        (lastModelSummaryMs === null ||
          nowMs - lastModelSummaryMs >= config.intervalSeconds * 1000)
      ) {
        lastModelSummaryMs = nowMs;
        let modelText = null;
        try {
          modelText = await modelSummarizer({
            ctx,
            text,
            record: renderRecord,
            fallbackLines,
            nowMs,
          });
        } catch {
          modelText = null;
        }
        if (typeof modelText === 'string' && modelText.trim()) {
          text = `${text}\nModel summary: ${modelText.trim().replace(/\s+/g, ' ')}`;
        }
      }

      if (!gate.shouldEmit(text, nowMs)) {
        return { emitted: false, reason: 'suppressed', sessionId, text };
      }

      safeSetWidget(ctx, text.split('\n'));
      safeNotify(ctx, text);
      try {
        pi?.appendEntry?.(ENTRY_TYPE, {
          text,
          timestamp: nowMs,
          sessionId,
          jobId: watcher.job_id || renderRecord.job_id || '',
        });
      } catch {
        // Transcript durability is best-effort; never break the session.
      }
      return { emitted: true, sessionId, text, jobId: watcher.job_id || '' };
    } catch {
      // A status-update tick must never raise into the pi session.
      return { emitted: false, reason: 'error' };
    } finally {
      tickInFlight = false;
    }
  }

  function start(ctx) {
    if (timer !== null) {
      clearIntervalFn(timer);
      timer = null;
    }
    activeCtx = ctx ?? null;
    gate = createUpdateGate({ intervalSeconds: config.intervalSeconds });
    lastModelSummaryMs = null;
    timer = setIntervalFn(() => {
      void tick();
    }, config.intervalSeconds * 1000);
    return timer;
  }

  function stop() {
    if (timer !== null) {
      clearIntervalFn(timer);
      timer = null;
    }
    activeCtx = null;
  }

  return { start, stop, tick };
}
