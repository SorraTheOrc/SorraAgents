/**
 * watcher.js — session-scoped watcher/progress reader and deterministic log
 * tailing for the `job-status-updates` pi client extension.
 *
 * Pure Node (no Pi imports). Mirrors the file layout and `_safe_name`
 * sanitiser of `skill/shared/job_progress.py` (SA-0MXN52K7R004QBU6) and reads
 * the watcher record published by `wait_for_job.py` (SA-0MXN52VIY0065RDP).
 */

import { closeSync, openSync, readFileSync, readSync, statSync } from 'node:fs';
import { basename, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export const WATCHER_FILENAME = '_watcher.json';
export const PROGRESS_DIR_ENV = 'WORKLOG_JOB_PROGRESS_DIR';
export const DEFAULT_STORE_RELATIVE = ['.worklog', 'tmp', 'job-progress'];

const UNSAFE = /[^A-Za-z0-9._-]/g;
const REPO_ROOT_FALLBACK = fileURLToPath(new URL('../..', import.meta.url));

/**
 * Filesystem-safe form of an id, mirroring `job_progress._safe_name`.
 *
 * @param {unknown} value
 * @returns {string}
 */
export function safeName(value) {
  const cleaned = String(value ?? '')
    .replace(UNSAFE, '_')
    .replace(/^[._]+/, '')
    .replace(/[._]+$/, '');
  return (cleaned || '_empty_').slice(0, 120);
}

/**
 * Resolve the progress-store root.
 *
 * @param {{ env?: Record<string, string | undefined>, repoRoot?: string }} [options]
 * @returns {string}
 */
export function resolveStoreRoot({ env = process.env, repoRoot } = {}) {
  const override = String(env?.[PROGRESS_DIR_ENV] ?? '').trim();
  if (override) return resolve(override);
  const root = repoRoot ? String(repoRoot) : REPO_ROOT_FALLBACK;
  return join(resolve(root), ...DEFAULT_STORE_RELATIVE);
}

/**
 * Path of the watcher record for a session.
 *
 * @param {string} sessionId
 * @param {{ env?: Record<string, string | undefined>, repoRoot?: string }} [options]
 * @returns {string}
 */
export function watcherPath(sessionId, options = {}) {
  return join(resolveStoreRoot(options), safeName(sessionId), WATCHER_FILENAME);
}

function readJsonObject(path) {
  try {
    const data = JSON.parse(readFileSync(path, 'utf8'));
    return data && typeof data === 'object' && !Array.isArray(data) ? data : null;
  } catch {
    return null;
  }
}

/**
 * Read the watcher record belonging to *sessionId*; returns `null` when
 * absent, corrupt or owned by a different session.
 *
 * @param {string} sessionId
 * @param {{ env?: Record<string, string | undefined>, repoRoot?: string }} [options]
 * @returns {object | null}
 */
export function readWatcher(sessionId, options = {}) {
  if (!sessionId) return null;
  const record = readJsonObject(watcherPath(sessionId, options));
  if (!record) return null;
  if (record.record_type !== 'watcher') return null;
  if (String(record.session_id ?? '') !== String(sessionId)) return null;
  return record;
}

/**
 * Read the structured progress record named by a watcher record.
 *
 * @param {object} watcher Validated watcher record.
 * @param {string} sessionId
 * @param {{ env?: Record<string, string | undefined>, repoRoot?: string }} [options]
 * @returns {object | null}
 */
export function readProgress(watcher, sessionId, options = {}) {
  if (!watcher || !sessionId) return null;
  let path;
  if (typeof watcher.progress_path === 'string' && watcher.progress_path.trim()) {
    path = watcher.progress_path;
  } else if (watcher.job_id) {
    path = join(
      resolveStoreRoot(options),
      safeName(sessionId),
      `${safeName(watcher.job_id)}.json`,
    );
  } else {
    return null;
  }
  const record = readJsonObject(path);
  if (!record) return null;
  if (record.session_id && String(record.session_id) !== String(sessionId)) {
    return null;
  }
  return record;
}

function tailOneFile(path, maxBytes) {
  let size;
  try {
    const stat = statSync(path);
    if (!stat.isFile()) return '';
    size = stat.size;
  } catch {
    return '';
  }
  if (size <= 0) return '';
  const length = Math.min(size, maxBytes);
  const start = size - length;
  const buffer = Buffer.alloc(length);
  let fd;
  try {
    fd = openSync(path, 'r');
    readSync(fd, buffer, 0, length, start);
  } catch {
    return '';
  } finally {
    if (fd !== undefined) {
      try {
        closeSync(fd);
      } catch {
        // ignore close failure on already-broken file
      }
    }
  }
  return buffer.toString('utf8');
}

/**
 * Deterministically collect trailing non-empty lines from the job logs.
 * Missing/unreadable logs are skipped. Each line is prefixed with its log
 * basename so multiple logs stay distinguishable.
 *
 * @param {string[]} logPaths
 * @param {{ maxLines?: number, maxBytes?: number }} [options]
 * @returns {string[]}
 */
export function tailLogLines(logPaths, { maxLines = 5, maxBytes = 8192 } = {}) {
  const paths = Array.isArray(logPaths) ? logPaths : [];
  const collected = [];
  for (const rawPath of paths) {
    const path = String(rawPath ?? '');
    if (!path) continue;
    const text = tailOneFile(path, maxBytes);
    if (!text) continue;
    const name = basename(path);
    const lines = text
      .split(/\r?\n/)
      .map((line) => line.trimEnd())
      .filter((line) => line.trim().length > 0);
    for (const line of lines) collected.push(`${name}: ${line}`);
  }
  return collected.slice(-Math.max(0, maxLines));
}
