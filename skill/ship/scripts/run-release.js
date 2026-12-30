#!/usr/bin/env node
// run-release.js — safe wrapper to invoke repository-level release script
// Usage: node run-release.js [--dry-run] [--work-item-id <id>] [--force] [--skip-checks] [--bump patch|minor|major] [--refresh-audits]
//
// The --bump flag is passed through to the canonical release script
// (merge-dev-to-main.sh) and controls which part of the semver is
// incremented before the merge. Default is 'patch'.
//
// The bump itself is decided by the ship skill's "Version bump evaluation"
// step (SA-0MW978ONE008WMIB): the agent judges the release from the shipped
// items, `patch` proceeds automatically and `minor`/`major` need the
// producer's in-session approval. This wrapper echoes the bump it forwards
// (`Version bump: <type> …`) as a log-only line and adds no side effect.

import {
  existsSync, realpathSync, mkdirSync, writeFileSync, rmSync, readFileSync,
  mkdtempSync, openSync, closeSync,
} from 'node:fs';
import { spawnSync, spawn, execSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { dirname, join, resolve } from 'node:path';
import { checkUnmergedBranches } from './check-unmerged-branches.js';
import { checkAuditReadyToClose, getCandidateItems, getTopLevelCandidateItems, checkProducerReviewStatus } from './check-audit-gate.js';
import { checkFinalValidation, resolveChildScope, getItemById, getItemLifecycle, shellQuote } from './check-final-validation.js';
import { runRefreshAuditsAction } from './refresh-audits.js';
import { checkCriticalItems } from './check-critical-items.js';
import { checkWorklogRefs } from './check-worklog-refs.js';
import { sendReleaseNotification } from './discord-notify.js';
import { Timer } from './timing.js';
import { tmpdir } from 'node:os';

// Canonical release script path relative to repository root
const REPO_RELEASE_SCRIPT = 'scripts/release/merge-dev-to-main.sh';

// Also accept a skill-level release script (e.g., installed under the skill directory)
// Skill layout: <skill-dir>/scripts/release/merge-dev-to-main.sh
const skillDir = dirname(dirname(fileURLToPath(import.meta.url)));
const SKILL_RELEASE_SCRIPT = join(skillDir, 'scripts', 'release', 'merge-dev-to-main.sh');

// Path to the cleanup scripts (relative to repository root)
const SKILL_CLEANUP_DIR = join(skillDir, '..', 'cleanup', 'scripts');

// Background-job wiring (SA-0MVDP9B83004UD5E). The PR status-check wait is a
// background job: `wait_for_pr_checks.py` polls `gh` and writes a terminal
// outcome marker, and the shared completion-aware helper `wait_for_job.py`
// waits on it (returning the moment the marker/process completes, with a
// heartbeat) instead of the deprecated fixed `sleep 10` poll loop.
// See skill/shared/background-job-etiquette.md.
const SKILL_WAIT_HELPER_CANDIDATES = [
  join(skillDir, '..', 'shared', 'wait_for_job.py'),
  join(skillDir, '..', '..', 'skill', 'shared', 'wait_for_job.py'),
];
const SKILL_PR_POLLER_CANDIDATES = [
  join(skillDir, 'scripts', 'release', 'wait_for_pr_checks.py'),
  join(skillDir, '..', '..', 'skill', 'ship', 'scripts', 'release', 'wait_for_pr_checks.py'),
];

// Timeout (ms) for the release-script subprocess. A hung git/gh operation
// must fail the release loudly after a bounded time instead of blocking
// indefinitely — the Code Freeze marker stays set for the whole run, so an
// unbounded spawn means an unbounded project-wide freeze (SA-0MSDX3KTV0092B7N).
//
// The default is 60 min. The canonical merge script runs the **full test suite
// on the merged dev→main tree** before bumping/tagging/pushing; the observed
// Step 5 runtime on this repository is ≈ 1 982 s (~33 min), so the previous
// 600 s default guaranteed a kill on every release (SA-0MWXIXV2R008MRT3).
// Overridable via SHIP_RELEASE_TIMEOUT_MS (operators/tests); the bound from
// SA-0MSDX3KTV0092B7N is retained, only widened.
const DEFAULT_RELEASE_SCRIPT_TIMEOUT_MS = 60 * 60 * 1000; // 3 600 000 ms
export const RELEASE_SCRIPT_TIMEOUT_MS = resolveReleaseScriptTimeout();

/**
 * Resolve the release-script timeout, honouring the SHIP_RELEASE_TIMEOUT_MS
 * override. Exported so unit tests can assert the default and the override
 * without spawning a release.
 *
 * @param {NodeJS.ProcessEnv} [env=process.env] - Environment to read from.
 * @returns {number} Timeout in milliseconds.
 */
export function resolveReleaseScriptTimeout(env = process.env) {
  const override = Number(env.SHIP_RELEASE_TIMEOUT_MS);
  return Number.isFinite(override) && override > 0
    ? override
    : DEFAULT_RELEASE_SCRIPT_TIMEOUT_MS;
}

// ── Code Freeze marker (contract: WL-0MSBU4KMA004PKSR) ──────────────────────

/**
 * Resolve the project root directory (where .worklog/ lives).
 *
 * Resolution order:
 *   1. The git top-level (``git rev-parse --show-toplevel``) when inside a
 *      git worktree/checkout.
 *   2. ``process.cwd()`` as a fallback.
 *
 * @returns {string} Absolute project root path.
 */
export function resolveProjectRoot() {
  try {
    const out = execSync('git rev-parse --show-toplevel', {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    const root = (out || '').trim();
    if (root) return root;
  } catch {
    // not a git checkout — fall through to cwd
  }
  return process.cwd();
}

/**
 * Absolute path to the Code Freeze marker file for a project root.
 *
 * @param {string} [projectRoot] - Project root (default: resolveProjectRoot()).
 * @returns {string} Absolute path to <root>/.worklog/code-freeze.json.
 */
export function codeFreezeMarkerPath(projectRoot = resolveProjectRoot()) {
  return join(projectRoot, '.worklog', 'code-freeze.json');
}

/**
 * Write the Code Freeze marker file.
 *
 * Contract (WL-0MSBU4KMA004PKSR):
 *   `{ "active": true, "reason": "ship release in progress",
 *      "startedAt": "<ISO>", "pid": <pid> }`
 *
 * @param {string} [projectRoot] - Project root (default: resolveProjectRoot()).
 * @returns {string} Absolute path to the marker file written.
 */
export function setCodeFreezeMarker(projectRoot = resolveProjectRoot()) {
  const markerPath = codeFreezeMarkerPath(projectRoot);
  mkdirSync(dirname(markerPath), { recursive: true });
  const marker = {
    active: true,
    reason: 'ship release in progress',
    startedAt: new Date().toISOString(),
    pid: process.pid,
  };
  writeFileSync(markerPath, JSON.stringify(marker, null, 2));
  return markerPath;
}

/**
 * Remove the Code Freeze marker file (idempotent; missing file is a no-op).
 *
 * @param {string} [projectRoot] - Project root (default: resolveProjectRoot()).
 * @returns {void}
 */
export function clearCodeFreezeMarker(projectRoot = resolveProjectRoot()) {
  const markerPath = codeFreezeMarkerPath(projectRoot);
  try {
    rmSync(markerPath, { force: true });
  } catch {
    // ignore — removal is best-effort
  }
}

// ── releaseScriptForwardArgs ─────────────────────────────────────────────────

// Flags consumed by run-release.js itself (e.g. gate bypass) and therefore
// NEVER forwarded to the canonical merge script, which rejects unknown flags
// with exit 2 ("Unknown arg: ..."). See SA-0MSKYGAWJ0009M3P.
const WRAPPER_ONLY_FLAGS = new Set(['--skip-checks', '--refresh-audits', '--skip-audit-remediation', '--skip-doc-review']);

/**
 * Compute the argument list to forward to the canonical merge script.
 *
 * Strips wrapper-only flags (currently just `--skip-checks`) so the merge
 * script never sees arguments it does not understand. All other flags
 * (`--dry-run`, `--force`, `--work-item-id`, `--bump`) pass through unchanged.
 *
 * @param {string[]} [cliArgs] - Full CLI arguments given to run-release.js.
 * @returns {string[]} Arguments safe to forward to the merge script.
 */
export function releaseScriptForwardArgs(cliArgs) {
  return (cliArgs || []).filter((arg) => !WRAPPER_ONLY_FLAGS.has(arg));
}

// ── parseReleaseArgs / WRAPPER_USAGE ─────────────────────────────────────────

/**
 * Wrapper usage text, printed for `--help`/`-h` and on an invalid argument.
 *
 * `run-release.js` invoked with an unsupported flag must fail fast instead of
 * forwarding the flag to the canonical merge script (which printed its own
 * usage and exited 0 without merging) — the 2026-10-09 incident where the
 * wrapper's post-release tail then closed work items against a stale tag
 * (SA-0MV0PZYMI004SUFR).
 *
 * @type {string}
 */
export const WRAPPER_USAGE = [
  'Usage: node run-release.js [options]',
  '',
  'Options:',
  '  -h, --help                  Show this help and exit',
  '  --dry-run                   Read-only pre-release dry-run: traverse every gate',
  '                              in order (including the documentation gate and its',
  '                              author-path self-check), print a verdict report and',
  '                              leave the live worklog, checkout and branches untouched',
  '  --force                     Skip the PR status-check wait',
  '  --work-item-id <id>         Associate the release with a work item',
  '  --bump <patch|minor|major>  Semver part to increment (default: patch)',
  '  --skip-checks               Bypass the pre-merge gating checks',
  '  --skip-doc-review           Emergency-only: bypass the release documentation gate',
  '  --refresh-audits            Pre-flight only: refresh in_review audits, then exit',
  '  --skip-audit-remediation    Skip in-gate audit remediation (audits still required)',
  '  --finish-release <version>  Recovery: run only the verified post-release tail for',
  '                              an already-landed release (no merge/PR/tag/bump/freeze)',
].join('\n');

// Boolean wrapper flags mapped to their parsed property name.
const BOOLEAN_FLAGS = {
  '--dry-run': 'dryRun',
  '--force': 'force',
  '--skip-checks': 'skipChecks',
  '--skip-doc-review': 'skipDocReview',
  '--refresh-audits': 'refreshAudits',
  '--skip-audit-remediation': 'skipAuditRemediation',
};

// Value-taking wrapper flags mapped to their parsed property name.
const VALUE_FLAGS = {
  '--work-item-id': 'workItemId',
  '--bump': 'bump',
  '--finish-release': 'finishRelease',
};

// Semver-ish shape accepted by `--finish-release`: a numeric `major.minor.patch`
// with optional leading `v` and optional pre-release/build suffix. Deliberately
// permissive (the recovered release may carry a pre-release tag) but strict
// enough to reject an accidental path/flag-as-value before any side effect.
const SEMVERISH_PATTERN = /^v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$/;

/**
 * Whether a value is a semver-ish release version accepted by
 * `--finish-release`.
 *
 * @param {unknown} value - Candidate version string.
 * @returns {boolean} True when the trimmed value matches `major.minor.patch`
 *   with an optional leading `v` and optional suffix.
 */
export function isSemverishVersion(value) {
  return typeof value === 'string' && SEMVERISH_PATTERN.test(value.trim());
}

/**
 * Strictly parse the wrapper's CLI arguments.
 *
 * Returns one of:
 *   - `{ action: 'help' }` — `--help`/`-h` was given.
 *   - `{ action: 'error', message }` — an unknown flag or a missing value.
 *   - `{ action: 'run', flags }` — the validated flag set.
 *
 * Unknown flags are NEVER accepted: they are rejected here so they can never
 * be silently forwarded to the merge script (SA-0MV0PZYMI004SUFR).
 *
 * @param {string[]} [argv] - CLI arguments (defaults to an empty list).
 * @returns {{action: 'help'} | {action: 'error', message: string} | {action: 'run', flags: object}}
 */
export function parseReleaseArgs(argv = []) {
  const flags = {
    dryRun: false,
    force: false,
    skipChecks: false,
    skipDocReview: false,
    refreshAudits: false,
    skipAuditRemediation: false,
    workItemId: null,
    bump: null,
    finishRelease: null,
  };

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--help' || arg === '-h') {
      return { action: 'help' };
    }
    if (Object.prototype.hasOwnProperty.call(BOOLEAN_FLAGS, arg)) {
      flags[BOOLEAN_FLAGS[arg]] = true;
      continue;
    }
    if (Object.prototype.hasOwnProperty.call(VALUE_FLAGS, arg)) {
      const value = argv[i + 1];
      if (value === undefined || value.startsWith('-')) {
        return { action: 'error', message: `Missing value for ${arg}` };
      }
      flags[VALUE_FLAGS[arg]] = value;
      i += 1;
      continue;
    }
    return { action: 'error', message: `Unknown argument: ${arg}` };
  }

  // A `--finish-release` value that is not semver-ish is an argument error: the
  // recovery path must never be entered with an invalid version, so nothing is
  // executed (exit 13) before any git/worklog side effect.
  if (flags.finishRelease !== null && !isSemverishVersion(flags.finishRelease)) {
    return {
      action: 'error',
      message: `Invalid --finish-release version: ${flags.finishRelease}`,
    };
  }

  return { action: 'run', flags };
}

// ── parsePRUrl ───────────────────────────────────────────────────────────────

/**
 * Extract a GitHub PR URL from the output of the release script.
 * Looks for lines matching `https://github.com/.../pull/<number>`.
 *
 * @param {string} output - The stdout/stderr output from the release script.
 * @returns {string|null} The PR URL, or null if not found.
 */
export function parsePRUrl(output) {
  if (!output) return null;
  const match = output.match(/https:\/\/github\.com\/[^\/]+\/[^\/]+\/pull\/\d+/);
  return match ? match[0] : null;
}

// ── snapshotReleaseTags ──────────────────────────────────────────────────────

/**
 * Snapshot the git tags that exist before the merge script runs.
 *
 * Used by the newly-created-tag gate: after the merge, the released version is
 * only trusted when its tag was absent from this snapshot. Returns `null` when
 * the tag list cannot be read so the caller can fail closed
 * (SA-0MV0PZYMI004SUFR).
 *
 * @returns {Set<string>|null} Tag names (e.g. `v0.2.0`), or null on error.
 */
export function snapshotReleaseTags() {
  try {
    const output = execSync('git tag --list', {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
    }).trim();
    return new Set(output ? output.split('\n').map((t) => t.trim()).filter(Boolean) : []);
  } catch {
    return null;
  }
}

/**
 * Whether the released version's tag was newly created by this run.
 *
 * Pure decision helper for the post-release gate (SA-0MV0PZYMI004SUFR): the
 * version read from `git describe` is only trustworthy when its tag was
 * absent from the pre-run snapshot. A missing version or an unreadable
 * snapshot (`null`) fails closed by returning `false`.
 *
 * @param {string|null} version - Released semver (e.g. "0.2.0").
 * @param {Set<string>|null} preRunTags - Tags present before the merge.
 * @returns {boolean} True only when `v<version>` is absent from the snapshot.
 */
export function isNewlyCreatedTag(version, preRunTags) {
  if (!version) return false;
  if (!(preRunTags instanceof Set)) return false;
  return !preRunTags.has(`v${version}`);
}

// ── verifyReleaseMerge ───────────────────────────────────────────────────────

/**
 * Verify that a release actually landed on main before work items are closed.
 *
 * Defense-in-depth guard for the close-work-items step (SA-0MSJ2XMQL006CVQS):
 * a dev→main merge must be verified before any "Shipped in v<version>" close
 * may run. Without this, invoking the close step outside a real release (or
 * after a failed merge) spuriously closes real work items.
 *
 * Both conditions must hold:
 *   1. The version tag `v<version>` exists on origin (the release script
 *      creates and pushes it on the merge commit).
 *   2. The tag commit is an ancestor of `origin/main` — i.e. the release
 *      merge actually landed on main.
 *
 * @param {string|null} version - The released semver version (e.g., "0.2.0").
 * @param {object} [options] - Optional injection point (used by unit tests).
 * @param {(cmd: string) => string} [options.run] - Command runner; defaults
 *   to `execSync` returning trimmed stdout. Tests inject a fake runner to
 *   simulate git state without touching a real repository.
 * @returns {{ success: boolean, message: string }}
 */
export function verifyReleaseMerge(version, options = {}) {
  const run = options.run || ((cmd) => execSync(cmd, {
    encoding: 'utf-8',
    stdio: ['pipe', 'pipe', 'pipe'],
    maxBuffer: 10 * 1024 * 1024,
  }).toString().trim());

  if (!version) {
    return {
      success: false,
      message: 'No version provided; cannot verify the release merge.',
    };
  }

  // Refresh remote refs so `origin/main` and the version tag reflect the
  // just-completed release. A fetch failure means we cannot prove the merge
  // landed — fail closed and refuse to close work items.
  try {
    run('git fetch origin --prune');
  } catch {
    return {
      success: false,
      message: 'Failed to fetch origin; cannot verify the release merge.',
    };
  }

  // 1. The released version tag must exist on origin.
  let lsRemote = '';
  try {
    lsRemote = run(`git ls-remote origin refs/tags/v${version}`);
  } catch {
    return {
      success: false,
      message: `Failed to query origin for tag v${version}; cannot verify the release merge.`,
    };
  }
  if (!lsRemote.includes(`refs/tags/v${version}`)) {
    return {
      success: false,
      message: `Release tag v${version} was not found on origin; refusing to close work items.`,
    };
  }

  // 2. The tag commit must be an ancestor of origin/main — the dev→main
  //    merge actually landed on main.
  let tagCommit = '';
  try {
    tagCommit = run(`git rev-parse --verify v${version}^{commit}`);
  } catch {
    return {
      success: false,
      message: `Could not resolve tag v${version} to a commit; refusing to close work items.`,
    };
  }
  if (!tagCommit) {
    return {
      success: false,
      message: `Could not resolve tag v${version} to a commit; refusing to close work items.`,
    };
  }

  try {
    run(`git merge-base --is-ancestor ${tagCommit} origin/main`);
  } catch {
    return {
      success: false,
      message: `Release v${version} is not an ancestor of origin/main — the dev→main merge did not land; refusing to close work items.`,
    };
  }

  return {
    success: true,
    message: `Release merge verified: v${version} is on origin/main.`,
  };
}

// ── resolveCandidateCoverage ────────────────────────────────────────────────

/**
 * Resolve whether a close-candidate child is covered by an audit-ready
 * `in_review` ancestor (SA-0MUJLWPB10038Z8Q).
 *
 * Reuses the final-validation parent-coverage walk so the close step
 * (Step 9) and the final-validation gate (Step 3.7) apply identical
 * `covered` / `uncovered` / `excluded` semantics. Only a `covered` outcome
 * (nearest `in_review` ancestor with `readyToClose === true`) authorises
 * clearing the child's `needsProducerReview` flag (AC1, AC3).
 *
 * Command boundaries are injectable for hermetic tests.
 *
 * @param {{id: string, title: string, parentId: string|null}} item - Child candidate.
 * @param {object} [options] - Optional injection point (used by unit tests).
 * @param {(id: string) => (object|null)} [options.getItemByIdFn] - Resolves a
 *   work item by id; defaults to {@link getItemById}.
 * @param {(id: string) => string} [options.runAuditShow] - Runs
 *   `wl audit-show <id> --json`; defaults to a live query.
 * @returns {{ outcome: 'covered'|'excluded'|'uncovered', reason: string, ancestorId: string|null, parentStage: string|null }}
 */
export function resolveCandidateCoverage(item, options = {}) {
  const {
    getItemByIdFn = getItemById,
    runAuditShow = (workItemId) => execSync(
      `wl audit-show ${workItemId} --json`,
      { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
    ),
  } = options;
  return resolveChildScope(item, { getItemByIdFn, runAuditShow });
}

// ── getDescendants ───────────────────────────────────────────────────────────

/**
 * Recursively resolve all descendant ids of a work item.
 *
 * Uses `wl show <id> --children --json` per node, bounded by a visited set so
 * cycles terminate, and returns descendant ids excluding the root. The close
 * step uses this to refuse closing a candidate whose `wl close --force` would
 * sweep in descendants that are not themselves release candidates
 * (SA-0MU2OY1N9000XL2H AC9/AC10).
 *
 * @param {string} itemId - Root work item id.
 * @returns {string[]} Descendant ids (excluding `itemId`).
 */
export function getDescendants(itemId) {
  const found = [];
  const visited = new Set([itemId]);
  const stack = [itemId];
  while (stack.length > 0) {
    const current = stack.pop();
    let parsed = null;
    try {
      const output = execSync(`wl show ${current} --children --json`, {
        encoding: 'utf-8',
        stdio: ['pipe', 'pipe', 'pipe'],
      });
      parsed = JSON.parse(output);
    } catch (_err) {
      continue;
    }
    const children = (parsed && parsed.children) || [];
    for (const child of children) {
      if (!child || !child.id || visited.has(child.id)) {
        continue;
      }
      visited.add(child.id);
      found.push(child.id);
      stack.push(child.id);
    }
  }
  return found;
}

// ── getParentAudit ──────────────────────────────────────────────────────────

/**
 * Resolve a work item's own audit readiness.
 *
 * Used by the fallback cascade (SA-0MUR7Y3BJ004FGPP recurrence): when a
 * release candidate parent is audit-ready (`readyToClose === true`) but its
 * descendants are still non-terminal, the close step cascades the descendants
 * before closing the parent. This is the situation produced when the audit was
 * recorded outside the audit runner (manual `wl audit-set` / manual approval),
 * which bypasses the runner's own descendant cascade and would otherwise leave
 * the audit-ready parent refused and stuck `in_review` after a release.
 *
 * Read-only and fail-safe: a failed/unparseable `wl audit-show` resolves to
 * `readyToClose: false`, so the cascade is never authorised without a verified
 * passing verdict.
 *
 * @param {string} itemId - Work item id.
 * @returns {{readyToClose: boolean, auditedAt: string|null}}
 */
export function getParentAudit(itemId) {
  try {
    const output = execSync(`wl audit-show ${itemId} --json`, {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    const parsed = JSON.parse(output);
    const audit = (parsed && parsed.audit) || null;
    if (!audit) {
      return { readyToClose: false, auditedAt: null };
    }
    return {
      readyToClose: audit.readyToClose === true,
      auditedAt: audit.auditedAt || audit.time || null,
    };
  } catch (_err) {
    return { readyToClose: false, auditedAt: null };
  }
}

// ── close-state verification helpers (SA-0MUXA5ZNZ0019QY5) ──────────────────

/**
 * Terminal lifecycle for a closed work item: `status === "completed"` and
 * `stage === "done"`.
 *
 * @param {{status: string|null, stage: string|null}|null} lifecycle
 * @returns {boolean}
 */
function isTerminalCloseState(lifecycle) {
  return !!lifecycle
    && lifecycle.status === 'completed'
    && lifecycle.stage === 'done';
}

/**
 * Read a just-closed item's persisted lifecycle via the injectable verification
 * boundary.
 *
 * Fail-safe: a throwing boundary or a `null` result resolves to `null`, which
 * {@link isTerminalCloseState} treats as unverified/unclosed — the close step
 * never counts an unreadable item as closed (SA-0MUXA5ZNZ0019QY5).
 *
 * @param {(itemId: string) => ({status: string|null, stage: string|null}|null)} getCloseStateFn
 * @param {string} itemId
 * @returns {{status: string|null, stage: string|null}|null}
 */
function readCloseState(getCloseStateFn, itemId) {
  try {
    return getCloseStateFn(itemId);
  } catch (err) {
    console.warn(`  ⚠ Could not verify close state for ${itemId}: ${err.message}`);
    return null;
  }
}

// ── shipped-in close markers ────────────────────────────────────────────────

/**
 * Build the regex matching a `Shipped in v<version>` close marker.
 *
 * Idempotency helper for the post-release close sweep
 * (SA-0MUECDK14002J37J): the marker recorded by `wl close --reason` is
 * `Closed with reason: Shipped in v<version>`, so the match is performed
 * anywhere in the comment text. The version is regex-escaped and followed by
 * a semver boundary, so `0.1.1` never matches a `v0.1.18` marker (and vice
 * versa) — a prefix match would wrongly suppress a genuine later release.
 *
 * @param {string|null|undefined} version - Release semver (with or without a
 *   leading `v`).
 * @returns {RegExp|null} The marker pattern, or null when no version is given.
 */
export function shippedMarkerPattern(version) {
  if (version === null || version === undefined) return null;
  const bare = String(version).trim().replace(/^v/, '');
  if (!bare) return null;
  const escaped = bare.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return new RegExp(`Shipped in v${escaped}(?![0-9A-Za-z.+-])`);
}

/**
 * Whether any of a work item's comments already carries the close marker for
 * `version`.
 *
 * A `true` result means the item was already closed (and annotated) for this
 * release, so the sweep must neither close it again nor add another comment
 * (SA-0MUECDK14002J37J AC1/AC2).
 *
 * @param {Array<{comment?: string, message?: string}|string>|null} comments -
 *   Comment records from `wl comment list` (or plain strings).
 * @param {string|null} version - Release semver.
 * @returns {boolean}
 */
export function carriesShippedMarker(comments, version) {
  const pattern = shippedMarkerPattern(version);
  if (!pattern || !Array.isArray(comments)) return false;
  return comments.some((entry) => {
    if (typeof entry === 'string') return pattern.test(entry);
    const text = (entry && (entry.comment || entry.message)) || '';
    return pattern.test(text);
  });
}

/**
 * Default comment boundary: list a work item's comments via `wl comment list`.
 *
 * Read-only. Returns an empty list when the worklog reports no comments so the
 * idempotency check is a no-op for unannotated items.
 *
 * @param {string} itemId - Work item id.
 * @returns {Array<{author?: string, comment?: string}>}
 */
export function getItemComments(itemId) {
  const output = execSync(`wl comment list ${shellQuote(itemId)} --json`, {
    encoding: 'utf-8',
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  const parsed = JSON.parse(output);
  if (!parsed || parsed.success === false) return [];
  return Array.isArray(parsed.comments) ? parsed.comments : [];
}

// ── closeWorkItemsAfterRelease ──────────────────────────────────────────────

/**
 * Close candidate work items after a successful release, filtering by
 * `needsProducerReview`.
 *
 * Uses `getCandidateItems()` from check-audit-gate.js to find items in
 * `in_review` stage or `completed` status (excluding `stage: done`).
 * Only items with `needsProducerReview === false` are closed. Items with
 * `needsProducerReview = true`, `null`, or `undefined` are skipped and
 * logged with "Skipped (needs producer review)".
 *
 * The existing audit gate (Step 2) already validates `audit.readyToClose`,
 * so this step does not re-check `readyToClose`.
 *
 * This is a non-blocking step: individual close failures are logged as
 * warnings and do not affect the return value. Empty candidate sets
 * are handled gracefully.
 *
 * Test-isolation note (SA-0MSJ2XMQL006CVQS): callers MUST NOT invoke this
 * function with the default worklog boundary unless a real, verified release
 * is in progress — the release flow gates the call behind `verifyReleaseMerge()`
 * (Step 8). Unit tests inject `getCandidateItemsFn`/`runCloseCommand`/
 * `getCloseStateFn` so the
 * test suite never mutates the live worklog.
 *
 * @param {string|null} version - The released semver version (e.g., "0.2.0").
 * @param {object} [options] - Optional injection point (used by unit tests).
 * @param {() => Array<{id: string, title: string, needsProducerReview: boolean|null}>} [options.getCandidateItemsFn] -
 *   Candidate-item query; defaults to `getCandidateItems()` from
 *   check-audit-gate.js (real `wl list`).
 * @param {(itemId: string, reason: string) => void} [options.runCloseCommand] -
 *   Close-command runner; defaults to `wl close <id> --force --reason <r>`.
 * @param {(itemId: string) => string[]} [options.getDescendantsFn] -
 *   Descendant resolver (for candidate-set scoping); defaults to
 *   {@link getDescendants}.
 * @param {(itemId: string) => ({status: string|null, stage: string|null}|null)} [options.getItemLifecycleFn] -
 *   Lifecycle resolver for descendants; terminal descendants (`stage: done`
 *   or `status: deleted`) are excluded from the collateral set so an
 *   audit-approved parent with a fully-cascaded terminal subtree closes
 *   without a false refusal (SA-0MUR7Y3BJ004FGPP AC4). Defaults to
 *   {@link getItemLifecycle}.
 * @param {(item: object) => {outcome: string, ancestorId: string|null}} [options.getAncestorAuditFn] -
 *   Resolves whether a child is covered by an audit-ready `in_review`
 *   ancestor; defaults to {@link resolveCandidateCoverage}. Only a `covered`
 *   outcome authorises clearing a child's `needsProducerReview` flag
 *   (SA-0MUJLWPB10038Z8Q AC1/AC3).
 * @param {(childId: string, ancestorId: string, reason: string) => void} [options.runOverrideCommand] -
 *   Clears the child's `needsProducerReview` flag and records the explanatory
 *   comment; defaults to `wl update <child> --needs-producer-review false`
 *   followed by `wl comment add <child>` (AC1/AC4).
 * @param {(itemId: string) => ({readyToClose: boolean, auditedAt: string|null}|null)} [options.getParentAuditFn] -
 *   Resolves a candidate's own audit readiness. When a candidate has
 *   non-terminal collateral descendants AND its audit is passing
 *   (`readyToClose === true`), the descendants are cascaded to
 *   `completed`/`done` before the parent is closed (SA-0MUR7Y3BJ004FGPP
 *   recurrence). Defaults to {@link getParentAudit}.
 * @param {(childId: string, parentId: string, auditTimestamp: string|null) => void} [options.runCascadeCommand] -
 *   Cascades one descendant to `status=completed, stage=done` and records the
 *   explanatory comment; defaults to `wl update` + `wl comment add`.
 * @param {(itemId: string) => ({status: string|null, stage: string|null}|null)} [options.getCloseStateFn] -
 *   Post-close verification read boundary. After each attempted close the
 *   item's persisted lifecycle is re-read and the item is counted as closed
 *   ONLY when `status === "completed"` AND `stage === "done"`; an item that
 *   exits 0 but did not persist is retried once and then reported in
 *   `unclosedItems` (SA-0MUXA5ZNZ0019QY5). Defaults to {@link getItemLifecycle}.
 *   A throwing/`null` read is fail-safe: the item is treated as unclosed.
 * @param {(itemId: string) => Array<{author?: string, comment?: string}>} [options.getCommentsFn] -
 *   Comment boundary used by the idempotency check. A candidate that already
 *   carries this version's `Shipped in v<version>` marker is skipped without a
 *   close or a new annotation (SA-0MUECDK14002J37J AC1). A throwing boundary is
 *   fail-safe: the item is treated as not-yet-shipped. Defaults to
 *   {@link getItemComments} (a read-only `wl comment list`).
 * @param {boolean} [options.dryRun=false] - When true, intended child
 *   overrides and cascades are reported but no `wl` mutation is performed
 *   (AC4).
 * @returns {{ success: boolean, message: string, closedCount: number, errorCount: number, unclosedCount: number, unclosedItems: Array<{id: string, title: string, reason: string}>, skippedCount: number, skippedItems: Array<{id: string, title: string, reason: string}>, alreadyShippedCount: number, alreadyShippedItems: Array<{id: string, title: string, reason: string}>, overriddenCount: number, overriddenItems: Array<{id: string, title: string, ancestorId: string}>, cascadedCount: number, cascadedItems: Array<{id: string, ancestorId: string, auditTimestamp: string|null}>, refusedCount: number, refusedItems: Array<{id: string, title: string, reason: string, collateral: string[], needsProducerReview: string[]}> }}
 */
export function closeWorkItemsAfterRelease(version, options = {}) {
  const {
    getCandidateItemsFn = getCandidateItems,
    runCloseCommand = (itemId, reason) => execSync(
      `wl close ${itemId} --force --reason "${reason}" --json`,
      { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
    ),
    getDescendantsFn = getDescendants,
    getItemLifecycleFn = getItemLifecycle,
    getCloseStateFn = getItemLifecycle,
    getAncestorAuditFn = (item) => resolveCandidateCoverage(item),
    runOverrideCommand = (childId, ancestorId, reason) => {
      execSync(
        `wl update ${childId} --needs-producer-review false --json`,
        { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
      );
      execSync(
        `wl comment add ${childId} --comment ${shellQuote(reason)} --author ship --json`,
        { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
      );
    },
    getParentAuditFn = getParentAudit,
    getCommentsFn = getItemComments,
    runCascadeCommand = (childId, parentId, auditTimestamp) => {
      execSync(
        `wl update ${childId} --status completed --stage done --json`,
        { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
      );
      const when = auditTimestamp ? ` (audit ${auditTimestamp})` : '';
      const comment = `Cascaded to completed/done by audit-ready parent `
        + `${parentId}${when}: the parent audit passed, so all its descendants `
        + 'are considered complete.';
      execSync(
        `wl comment add ${childId} --comment ${shellQuote(comment)} --author ship --json`,
        { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
      );
    },
    dryRun = false,
  } = options;

  if (!version) {
    return {
      success: false,
      message: 'No version provided; skipping close work items step.',
      closedCount: 0,
      errorCount: 0,
      unclosedCount: 0,
      unclosedItems: [],
      skippedCount: 0,
      skippedItems: [],
      alreadyShippedCount: 0,
      alreadyShippedItems: [],
      overriddenCount: 0,
      overriddenItems: [],
      cascadedCount: 0,
      cascadedItems: [],
      refusedCount: 0,
      refusedItems: [],
      dryRun,
    };
  }

  console.log('\nClosing work items shipped in this release...');

  const items = getCandidateItemsFn();

  if (items.length === 0) {
    const message = 'No work items to close — no in_review or completed items found.';
    console.log(message);
    return {
      success: true,
      message,
      closedCount: 0,
      errorCount: 0,
      unclosedCount: 0,
      unclosedItems: [],
      skippedCount: 0,
      skippedItems: [],
      alreadyShippedCount: 0,
      alreadyShippedItems: [],
      overriddenCount: 0,
      overriddenItems: [],
      cascadedCount: 0,
      cascadedItems: [],
      refusedCount: 0,
      refusedItems: [],
      dryRun,
    };
  }

  console.log(`Found ${items.length} work item(s).`);

  // Idempotency (SA-0MUECDK14002J37J): never close — or re-annotate — an item
  // that already carries this version's `Shipped in v<version>` marker. A
  // repeated post-release sweep (or a run resumed after the close step) must
  // be a no-op for already-shipped items instead of duplicating close
  // comments and churning their lifecycle.
  const alreadyShippedItems = [];
  const candidates = [];
  for (const item of items) {
    let comments = null;
    try {
      comments = getCommentsFn(item.id);
    } catch (err) {
      // Fail-safe (AC3): an unreadable comment source must never block a
      // release. Treat the item as not-yet-shipped and keep the existing
      // close behaviour; the warning keeps the degraded check visible.
      console.warn(`  ⚠ Could not read comments for ${item.id}: ${err.message}`);
      comments = null;
    }
    if (carriesShippedMarker(comments, version)) {
      alreadyShippedItems.push({
        id: item.id,
        title: item.title,
        reason: `Already carries the "Shipped in v${version}" close marker`,
      });
      continue;
    }
    candidates.push(item);
  }
  if (alreadyShippedItems.length > 0) {
    console.log(
      `\nSkipping ${alreadyShippedItems.length} work item(s) already shipped in v${version}:`,
    );
    for (const shipped of alreadyShippedItems) {
      console.log(`  ○ ${shipped.title || shipped.id} (${shipped.id}) — ${shipped.reason}`);
    }
    console.log('');
  }

  // Filter: close items where needsProducerReview === false. A child with
  // needsProducerReview === true whose nearest in_review ancestor is an
  // audit-ready release candidate (readyToClose === true) is OVERRIDDEN:
  // its flag is cleared (with an explanatory comment) and it is closed
  // (SA-0MUJLWPB10038Z8Q AC1). The override is authorised ONLY by the
  // parent's passing audit — never by status alone (AC3). Items with
  // needsProducerReview null/undefined, or true-but-uncovered, are skipped.
  const toClose = [];
  const overriddenItems = [];
  const skippedItems = [];
  for (const item of candidates) {
    if (item.needsProducerReview === false) {
      toClose.push(item);
      continue;
    }

    if (item.needsProducerReview === true && item.parentId) {
      let coverage = null;
      try {
        coverage = getAncestorAuditFn(item);
      } catch (err) {
        console.warn(`  ⚠ Could not resolve ancestor audit for ${item.id}: ${err.message}`);
      }
      if (coverage && coverage.outcome === 'covered') {
        const reason = `Auto-override by ship release (SA-0MUJLWPB10038Z8Q): `
          + `needsProducerReview cleared — this child is covered by the passing `
          + `audit of in_review ancestor ${coverage.ancestorId}.`;
        if (dryRun) {
          console.log(
            `  ○ ${item.title || item.id} (${item.id}) — dry-run: would override `
            + `needsProducerReview via ancestor ${coverage.ancestorId}`,
          );
        } else {
          try {
            runOverrideCommand(item.id, coverage.ancestorId, reason);
            console.log(
              `  ✓ ${item.title || item.id} (${item.id}) — cleared needsProducerReview `
              + `(covered by ${coverage.ancestorId})`,
            );
          } catch (err) {
            console.warn(
              `  ⚠ Failed to override ${item.id} (${item.title}): ${err.message}`,
            );
            skippedItems.push({
              id: item.id,
              title: item.title,
              reason: `Skipped (override failed: ${err.message})`,
            });
            continue;
          }
        }
        overriddenItems.push({
          id: item.id,
          title: item.title,
          ancestorId: coverage.ancestorId,
        });
        toClose.push(item);
        continue;
      }
    }

    skippedItems.push({
      id: item.id,
      title: item.title,
      reason: 'Skipped (needs producer review)',
    });
  }

  if (skippedItems.length > 0) {
    console.log(`\nSkipping ${skippedItems.length} work item(s) that need producer review:`);
    for (const skipped of skippedItems) {
      console.log(`  ○ ${skipped.title} (${skipped.id}) — ${skipped.reason}`);
    }
    console.log('');
  }

  // Scope the close (SA-0MU2OY1N9000XL2H AC9/AC10): `wl close --force`
  // recursively closes ALL descendants, so a candidate whose subtree contains
  // a descendant that is not itself a close candidate must not be force-closed
  // — it would close out-of-scope work. Such candidates are refused and
  // reported (an explicit, reversible exclusion decision) instead.
  if (overriddenItems.length > 0) {
    console.log(`\nChild producer-review overrides (${overriddenItems.length}):`);
    for (const entry of overriddenItems) {
      console.log(
        `  ✓ ${entry.title || entry.id} (${entry.id}) — covered by ${entry.ancestorId}`,
      );
    }
    console.log('');
  }

  const candidateIds = new Set(toClose.map((item) => item.id));
  // Full candidate set keyed by id. Used to classify a non-candidate,
  // non-terminal descendant that is held back solely because
  // `needsProducerReview === true` separately from generic out-of-scope
  // collateral (SA-0MUJKPDAA002VVDP AC2).
  const candidateItemsById = new Map(candidates.map((item) => [item.id, item]));
  const refusedItems = [];
  const closable = [];
  const cascadedItems = [];
  for (const item of toClose) {
    let descendants = [];
    try {
      descendants = getDescendantsFn(item.id) || [];
    } catch (err) {
      console.warn(`  ⚠ Could not resolve descendants for ${item.id}: ${err.message}`);
      descendants = [];
    }
    let collateral = descendants.filter((id) => {
      if (candidateIds.has(id)) return false;
      // Terminal descendants (`stage: done` or `status: deleted`) are NOT
      // collateral: `wl close --force` may sweep them harmlessly, and an
      // audit-approved parent routinely arrives with a fully-cascaded
      // terminal subtree (SA-0MUR7Y3BJ004FGPP). Only descendants still in a
      // non-terminal lifecycle state — or unresolvable ones (fail-safe) —
      // refuse the close, preserving the scope guard SA-0MU2OY1N9000XL2H.
      let lifecycle = null;
      try {
        lifecycle = getItemLifecycleFn(id);
      } catch (err) {
        console.warn(`  ⚠ Could not resolve lifecycle for descendant ${id}: ${err.message}`);
        lifecycle = null;
      }
      const terminal = !!lifecycle
        && (lifecycle.stage === 'done' || lifecycle.status === 'deleted');
      return !terminal;
    });

    // Fallback cascade (SA-0MUR7Y3BJ004FGPP recurrence): a candidate whose
    // audit is passing terminalises its non-terminal descendants before the
    // close. This covers audits recorded OUTSIDE the audit runner (manual
    // `wl audit-set` / manual approval), which bypass the runner's own
    // descendant cascade and would otherwise leave this audit-ready parent
    // refused and stuck `in_review` forever after a release. Authorised by the
    // passing audit verdict ONLY — never by status/stage (AC2/AC3). A failed
    // per-child cascade leaves that child as collateral, so a partially
    // cascaded subtree is still refused rather than force-closed.
    if (collateral.length > 0) {
      let parentAudit = null;
      try {
        parentAudit = getParentAuditFn(item.id);
      } catch (err) {
        console.warn(`  ⚠ Could not resolve audit for ${item.id}: ${err.message}`);
        parentAudit = null;
      }
      if (parentAudit && parentAudit.readyToClose === true) {
        const auditTimestamp = parentAudit.auditedAt || null;
        if (dryRun) {
          console.log(
            `  ○ ${item.title || item.id} (${item.id}) — dry-run: would cascade `
            + `${collateral.length} non-terminal descendant(s) via passing audit`,
          );
          for (const childId of collateral) {
            cascadedItems.push({
              id: childId,
              ancestorId: item.id,
              auditTimestamp,
            });
          }
          collateral = [];
        } else {
          const remaining = [];
          for (const childId of collateral) {
            try {
              runCascadeCommand(childId, item.id, auditTimestamp);
              cascadedItems.push({
                id: childId,
                ancestorId: item.id,
                auditTimestamp,
              });
              console.log(
                `  ✓ ${childId} — cascaded to completed/done `
                + `(parent ${item.id} audit passed)`,
              );
            } catch (err) {
              console.warn(
                `  ⚠ Failed to cascade descendant ${childId} of `
                + `${item.id}: ${err.message}`,
              );
              remaining.push(childId);
            }
          }
          collateral = remaining;
        }
      }
    }
    // AC2: a descendant held back solely because `needsProducerReview=true`
    // (a candidate skipped with its producer-review flag still set) must be
    // reported with a distinct reason rather than lumped under the generic
    // collateral message. The parent is still refused either way — this
    // classifies the cause, it does not weaken the scope guard (AC3).
    const needsProducerReview = collateral.filter((id) => {
      const candidate = candidateItemsById.get(id);
      return !!candidate && candidate.needsProducerReview === true;
    });
    const needsProducerReviewIds = new Set(needsProducerReview);
    const outsideSetCollateral = collateral.filter((id) => !needsProducerReviewIds.has(id));
    if (collateral.length > 0) {
      let reason;
      if (outsideSetCollateral.length > 0) {
        reason = `Refused: --force close would sweep descendant(s) outside the candidate set: ${outsideSetCollateral.join(', ')}`;
        if (needsProducerReview.length > 0) {
          reason += `; descendant(s) need producer review: ${needsProducerReview.join(', ')}`;
        }
      } else {
        reason = `Refused: descendant(s) need producer review: ${needsProducerReview.join(', ')}`;
      }
      console.log(`  ○ ${item.title || item.id} (${item.id}) — ${reason}`);
      refusedItems.push({
        id: item.id,
        title: item.title,
        reason,
        collateral,
        needsProducerReview,
      });
    } else {
      closable.push(item);
    }
  }

  // Recursive-close annotation dedupe (SA-0MUECDK14002J37J): `wl close --force`
  // on a parent already annotates every descendant with the same
  // `Shipped in v<version>` reason. Closing a descendant separately in the
  // same sweep would duplicate its close comment (the 25 double-closed items /
  // 99 close comments of the 2026-10-09 incident), so only the topmost
  // closable item of each subtree issues a close command; its covered
  // descendants are verified (never re-closed) afterwards.
  const closableIds = new Set(closable.map((item) => item.id));
  const coveredByAncestor = new Map();
  for (const item of closable) {
    let descendants = [];
    try {
      descendants = getDescendantsFn(item.id) || [];
    } catch (err) {
      console.warn(`  ⚠ Could not resolve descendants for ${item.id}: ${err.message}`);
      descendants = [];
    }
    for (const descendantId of descendants) {
      if (closableIds.has(descendantId) && !coveredByAncestor.has(descendantId)) {
        coveredByAncestor.set(descendantId, item.id);
      }
    }
  }
  const closingItems = dryRun
    ? closable
    : closable.filter((item) => !coveredByAncestor.has(item.id));
  const coveredItems = dryRun
    ? []
    : closable.filter((item) => coveredByAncestor.has(item.id));

  if (closable.length === 0) {
    const message = `No work items to close (${skippedItems.length} skipped, needs producer review; `
      + `${refusedItems.length} refused, descendants outside the candidate set or needing producer review).`
      + (alreadyShippedItems.length > 0
        ? ` ${alreadyShippedItems.length} already shipped in v${version}.`
        : '');
    console.log(message);
    return {
      success: true,
      message,
      closedCount: 0,
      errorCount: 0,
      unclosedCount: 0,
      unclosedItems: [],
      skippedCount: skippedItems.length,
      skippedItems,
      alreadyShippedCount: alreadyShippedItems.length,
      alreadyShippedItems,
      overriddenCount: overriddenItems.length,
      overriddenItems,
      cascadedCount: cascadedItems.length,
      cascadedItems,
      refusedCount: refusedItems.length,
      refusedItems,
      dryRun,
    };
  }

  console.log(`Closing ${closingItems.length} work item(s)...`);

  let closedCount = 0;
  let errorCount = 0;
  const errors = [];
  const unclosedItems = [];
  const reason = `Shipped in v${version}`;

  for (const item of closingItems) {
    if (dryRun) {
      // `--dry-run` must not mutate the worklog (AC4) — report the intended
      // close without invoking `wl close`.
      console.log(
        `  ○ ${item.title || item.id} — dry-run: would close with reason: "Shipped in v${version}"`,
      );
      continue;
    }
    try {
      // --force: the audit gate (Step 2) already verified audit readiness for
      // every candidate, so the close step may bypass the per-item stage/audit
      // re-check. Without it, a parent whose descendant is stuck in a
      // non-terminal state (e.g. left at in_progress by a crashed audit) fails
      // to close recursively, leaving items dangling after the release
      // (SA-0MSAL2NQV0008HY5).
      runCloseCommand(item.id, reason);
    } catch (err) {
      const errorMsg = err.stderr?.toString()?.trim() || err.message;
      console.warn(`  ⚠ Failed to close ${item.id} (${item.title}): ${errorMsg}`);
      errors.push({ id: item.id, title: item.title, error: errorMsg });
      errorCount++;
      continue;
    }

    // Verify the close persisted (SA-0MUXA5ZNZ0019QY5). A `wl close` can exit
    // 0 yet lose the update to the concurrent-`wl sync` lost-update race
    // (WL-0MUXA5RI2009EUTJ); only a re-read of persisted state proves the item
    // reached the terminal `completed`/`done` lifecycle.
    let lifecycle = readCloseState(getCloseStateFn, item.id);
    if (!isTerminalCloseState(lifecycle)) {
      // Bounded retry (exactly one): a transient lost close is re-issued and
      // re-verified before being reported unclosed.
      console.warn(
        `  ↻ Close of ${item.id} did not persist `
        + `(status=${lifecycle?.status ?? 'null'}, stage=${lifecycle?.stage ?? 'null'}); retrying once...`,
      );
      try {
        runCloseCommand(item.id, reason);
      } catch (err) {
        const errorMsg = err.stderr?.toString()?.trim() || err.message;
        console.warn(`  ⚠ Retry failed to close ${item.id} (${item.title}): ${errorMsg}`);
        errors.push({ id: item.id, title: item.title, error: errorMsg });
        errorCount++;
        continue;
      }
      lifecycle = readCloseState(getCloseStateFn, item.id);
    }

    if (isTerminalCloseState(lifecycle)) {
      console.log(`  ✓ ${item.title || item.id} — closed with reason: "${reason}"`);
      closedCount++;
    } else {
      // Fail-safe: never count an unverified close as closed. Report the item
      // by id so a lost close is visible instead of silently claimed.
      const detail = lifecycle
        ? `status=${lifecycle.status}, stage=${lifecycle.stage}`
        : 'state unreadable';
      const unclosedReason = `Attempted close did not persist (${detail})`;
      console.warn(`  ⚠ ${item.title || item.id} (${item.id}) — ${unclosedReason}`);
      unclosedItems.push({
        id: item.id,
        title: item.title,
        reason: unclosedReason,
      });
    }
  }

  // Verify descendants swept by their ancestor's recursive close. They are
  // never re-closed (that would duplicate the annotation), but they count as
  // closed only when their persisted lifecycle proves the sweep landed.
  for (const item of coveredItems) {
    const ancestorId = coveredByAncestor.get(item.id);
    const lifecycle = readCloseState(getCloseStateFn, item.id);
    if (isTerminalCloseState(lifecycle)) {
      console.log(
        `  ✓ ${item.title || item.id} — closed via recursive close of ${ancestorId} `
        + `with reason: "${reason}"`,
      );
      closedCount++;
    } else {
      const detail = lifecycle
        ? `status=${lifecycle.status}, stage=${lifecycle.stage}`
        : 'state unreadable';
      const unclosedReason = `Swept by recursive close of ${ancestorId} did not persist (${detail})`;
      console.warn(`  ⚠ ${item.title || item.id} (${item.id}) — ${unclosedReason}`);
      unclosedItems.push({
        id: item.id,
        title: item.title,
        reason: unclosedReason,
      });
    }
  }

  const unclosedCount = unclosedItems.length;
  let summary;
  if (dryRun) {
    summary = `Dry-run: ${closable.length} work item(s) would be closed`
      + ` (${overriddenItems.length} child override(s) planned).`;
  } else if (errorCount === 0 && unclosedCount === 0) {
    summary = `All ${closedCount} work item(s) closed successfully.`;
  } else {
    const parts = [`Closed ${closedCount} work item(s)`];
    if (errorCount > 0) {
      parts.push(`${errorCount} error(s) (non-fatal)`);
    }
    if (unclosedCount > 0) {
      parts.push(
        `${unclosedCount} attempted close(s) did not persist `
        + `(unclosed: ${unclosedItems.map((i) => i.id).join(', ')})`,
      );
    }
    summary = `${parts.join('; ')}.`;
  }

  if (skippedItems.length > 0) {
    summary += ` ${skippedItems.length} item(s) skipped (needs producer review).`;
  }
  if (overriddenItems.length > 0) {
    summary += ` ${overriddenItems.length} child(ren) overridden (parent audit authorises flag clear).`;
  }
  if (cascadedItems.length > 0) {
    summary += ` ${cascadedItems.length} descendant(s) cascaded via passing parent audit.`;
  }
  if (refusedItems.length > 0) {
    summary += ` ${refusedItems.length} item(s) refused (collateral descendants outside candidate set).`;
  }
  if (alreadyShippedItems.length > 0) {
    summary += ` ${alreadyShippedItems.length} item(s) skipped (already shipped in v${version}).`;
  }

  console.log(`\n${summary}`);

  return {
    success: errorCount === 0 && unclosedCount === 0,
    message: errors.length > 0
      ? `${summary}\nErrors: ${errors.map(e => `${e.id}: ${e.error}`).join('; ')}`
      : summary,
    closedCount,
    errorCount,
    unclosedCount,
    unclosedItems,
    skippedCount: skippedItems.length,
    skippedItems,
    alreadyShippedCount: alreadyShippedItems.length,
    alreadyShippedItems,
    overriddenCount: overriddenItems.length,
    overriddenItems,
    cascadedCount: cascadedItems.length,
    cascadedItems,
    refusedCount: refusedItems.length,
    refusedItems,
    dryRun,
  };
}

// ── runPostReleaseCleanup ─────────────────────────────────────────────────────

/**
 * Run post-release branch cleanup (non-blocking).
 *
 * Invokes the cleanup scripts to prune merged local branches and delete
 * stale remote branches after a successful release.
 *
 * Steps:
 *   1. Run `summarize_branches.py --report` to enumerate branches.
 *   2. Extract merged branch names from the report.
 *   3. Write the branch list to a temporary JSON file.
 *   4. Run `prune_local_branches.py --branches-file <file> --yes`
 *      (with `--dry-run` when the release was invoked with `--dry-run`).
 *   5. Run `delete_remote_branches.py --days 14 --yes`
 *      (with `--dry-run` when the release was invoked with `--dry-run`).
 *   6. Log results to the release output.
 *
 * Non-blocking: failures are logged as warnings and never change the release
 * exit code (AC3).
 *
 * @param {object} [options] - Optional parameters.
 * @param {boolean} [options.dryRun=false] - When true, cleanup runs in dry-run mode.
 * @returns {{ success: boolean, message: string, summary: object, dryRun: boolean }}
 */
export function runPostReleaseCleanup(options = {}) {
  const { dryRun = false } = options;
  const tempDir = tmpdir();
  let cleanupTmpDir = null;

  try {
    // Step 1: Run summarize_branches.py to get the branch list
    console.log('\nPost-release cleanup: enumerating branches...');

    const summaryResult = spawnSync(
      'python3',
      [
        join(SKILL_CLEANUP_DIR, 'summarize_branches.py'),
        '--report',
        `${tempDir}/cleanup-summary.json`,
        '--quiet',
      ],
      {
        encoding: 'utf-8',
        stdio: ['pipe', 'pipe', 'pipe'],
        timeout: 30000,
      },
    );

    if (summaryResult.status !== 0) {
      const errorMsg = summaryResult.stderr?.toString()?.trim() || summaryResult.stdout?.toString()?.trim() || 'summarize_branches.py failed';
      console.warn(`  ⚠ Branch enumeration failed: ${errorMsg}`);
      return {
        success: false,
        message: `Branch enumeration failed: ${errorMsg}`,
        summary: {},
        dryRun,
      };
    }

    // Step 2: Read the summarize report and extract merged branches
    let reportData = null;
    try {
      const reportContent = readFileSync(
        `${tempDir}/cleanup-summary.json`,
        'utf-8',
      );
      reportData = JSON.parse(reportContent);
    } catch (_err) {
      console.warn('  ⚠ Failed to read summarize report; skipping local cleanup.');
      reportData = { branches: [] };
    }

    // Extract branches that are merged into the default branch
    const mergedBranches = [];
    if (reportData?.branches) {
      for (const branch of reportData.branches) {
        if (branch.merged_into_default && !branch.protected) {
          mergedBranches.push(branch.branch);
        }
      }
    }

    // Step 3: Write branch list to temp file
    cleanupTmpDir = mkdtempSync(join(tempDir, 'cleanup-branches-'));
    const branchesFile = join(cleanupTmpDir, 'branches-to-delete.json');
    writeFileSync(branchesFile, JSON.stringify(mergedBranches));

    console.log(`Found ${mergedBranches.length} merged local branch(es) to clean up.`);

    // Step 4: Prune local branches
    const pruneArgs = [
      join(SKILL_CLEANUP_DIR, 'prune_local_branches.py'),
      '--branches-file',
      branchesFile,
      '--yes',
    ];
    if (dryRun) {
      pruneArgs.push('--dry-run');
    }

    console.log('\nPost-release cleanup: pruning local branches...');
    const pruneResult = spawnSync('python3', pruneArgs, {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
      timeout: 60000,
    });

    let pruneSummary = {};
    if (pruneResult.status === 0) {
      try {
        const pruneReport = JSON.parse(
          pruneResult.stdout || '{}',
        );
        pruneSummary = pruneReport?.summary || {};
        const deleted = pruneSummary.deleted || 0;
        console.log(`  Pruned ${deleted} local branch(es)${dryRun ? ' (dry-run)' : ''}.`);
      } catch (_err) {
        console.log(`  Local branch prune completed${dryRun ? ' (dry-run)' : ''}.`);
      }
    } else {
      const errorMsg = pruneResult.stderr?.toString()?.trim() || pruneResult.stdout?.toString()?.trim() || 'prune_local_branches.py failed';
      console.warn(`  ⚠ Local branch pruning failed: ${errorMsg}`);
    }

    // Step 5: Delete remote branches (older than 14 days)
    console.log('\nPost-release cleanup: pruning remote branches...');
    const remoteArgs = [
      join(SKILL_CLEANUP_DIR, 'delete_remote_branches.py'),
      '--days',
      '14',
      '--yes',
    ];
    if (dryRun) {
      remoteArgs.push('--dry-run');
    }

    const remoteResult = spawnSync('python3', remoteArgs, {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
      timeout: 60000,
    });

    let remoteSummary = {};
    if (remoteResult.status === 0) {
      try {
        const remoteReport = JSON.parse(remoteResult.stdout || '{}');
        remoteSummary = remoteReport?.summary || {};
        const deleted = remoteSummary.deleted || 0;
        console.log(`  Deleted ${deleted} remote branch(es)${dryRun ? ' (dry-run)' : ''}.`);
      } catch (_err) {
        console.log(`  Remote branch pruning completed${dryRun ? ' (dry-run)' : ''}.`);
      }
    } else {
      const errorMsg = remoteResult.stderr?.toString()?.trim() || remoteResult.stdout?.toString()?.trim() || 'delete_remote_branches.py failed';
      console.warn(`  ⚠ Remote branch pruning failed: ${errorMsg}`);
    }

    // Step 6: Produce summary report
    const summary = {
      localDeleted: pruneSummary.deleted || 0,
      localSkipped: pruneSummary.skip || 0,
      remoteDeleted: remoteSummary.deleted || 0,
      remoteSkipped: remoteSummary.skip || 0,
    };

    console.log('\nPost-release cleanup summary:');
    console.log(`  Local branches pruned: ${summary.localDeleted}`);
    console.log(`  Remote branches deleted: ${summary.remoteDeleted}`);
    if (dryRun) {
      console.log('  (dry-run mode — no branches were actually removed)');
    }

    return {
      success: true,
      message: 'Branch cleanup completed successfully.',
      summary,
      dryRun,
    };
  } catch (err) {
    console.warn(
      `  ⚠ Branch cleanup failed with error: ${err.message}`,
    );
    return {
      success: false,
      message: `Branch cleanup failed: ${err.message}`,
      summary: {},
      dryRun,
    };
  } finally {
    // Clean up temporary files
    if (cleanupTmpDir) {
      try {
        rmSync(cleanupTmpDir, { recursive: true, force: true });
      } catch (_err) {
        // best-effort cleanup
      }
    }
  }
}


// ── syncDevWithMain ──────────────────────────────────────────────────────────

/**
 * Strict allowlist of transport-class failure signatures for the post-release
 * `dev` sync (SA-0MWXMTQ4Q001N0WJ, parent SA-0MWXIY8D2001DGZ0 AC3).
 *
 * The 2026-11-26 release (v0.2.0) landed on `main` while its single
 * `git push origin dev` failed with "Connection to github.com closed by remote
 * host" — a transient fault a retry would have absorbed. Classification is an
 * allowlist because the sync sequence is NOT idempotent (`git merge`,
 * `git push`): an unrecognised failure is never replayed (fail closed), so a
 * merge conflict, a rejected push or a missing ref aborts on the first attempt.
 * Mirrored by `TRANSPORT_SIGNATURES` / `DETERMINISTIC_FAILURES` in
 * tests/unit/test-post-release-dev-sync.mjs.
 *
 * @type {ReadonlyArray<RegExp>}
 */
export const TRANSPORT_ERROR_PATTERNS = Object.freeze([
  // Connection dropped mid-transfer.
  /connection (?:to \S+ )?closed by remote host/i,
  /connection reset by peer/i,
  /remote end hung up unexpectedly/i,
  // Git transport / HTTP layer.
  /rpc failed/i,
  /early eof/i,
  // TLS / proxy.
  /ssl_error|ssl routines|tlsv1 alert|gnutls_handshake|certificate verify failed/i,
  /received http code \d+ from proxy|proxy after connect|connect tunnel failed/i,
  // DNS resolution.
  /could not resolve host|temporary failure in name resolution|name or service not known|getaddrinfo|enotfound/i,
  // Timeouts.
  /timeout was reached|operation timed out|timed out|curl 28/i,
]);

/** The full sync sequence; every attempt replays all of it from the fetch.
 * The checkout step is resolved per attempt by `resolveDevCheckoutCommand()`
 * so a second remote advertising `dev` can never make the checkout ambiguous
 * (SA-0MX9P7BTP005IHM6). */
const SYNC_COMMANDS = Object.freeze({
  fetch: 'git fetch origin --prune',
  merge: 'git merge origin/main',
  push: 'git push origin dev',
});

/** Local-ref probe deciding how to check out `dev` (local-only; no network). */
const DEV_LOCAL_REF_PROBE = 'git show-ref --verify --quiet refs/heads/dev';
/** Plain checkout — safe only when the local `dev` branch already exists. */
const DEV_CHECKOUT_COMMAND = 'git checkout dev';
/** Explicit recreate — unambiguous even when several remotes advertise `dev`. */
const DEV_CHECKOUT_CREATE_TRACKING_COMMAND = 'git checkout -b dev --track origin/dev';

/**
 * Resolve an unambiguous checkout command for `dev`.
 *
 * The v0.3.0 release tail (SA-0MX9P7BTP005IHM6) proved a plain
 * `git checkout dev` is unsafe: post-release cleanup pruned the local `dev`
 * branch while a stray remote (`denial-wiring`) also advertised a `dev`
 * branch, so git's DWIM aborted with
 * `fatal: 'dev' matched multiple (2) remote tracking branches`. Probing the
 * local ref first removes the ambiguity: when no local `dev` exists we
 * create it explicitly tracking `origin/dev`; otherwise the local branch is
 * unique and a plain checkout cannot DWIM.
 *
 * A probe failure is treated as "local dev missing" — if the recreate then
 * fails too (e.g. `origin/dev` absent), that failure is deterministic and
 * the sync aborts on the first attempt, as designed.
 *
 * @param {(cmd: string) => string} run - Command runner (the sync's `run`).
 * @returns {string} The checkout command for this attempt.
 */
export function resolveDevCheckoutCommand(run) {
  try {
    run(DEV_LOCAL_REF_PROBE);
    return DEV_CHECKOUT_COMMAND;
  } catch {
    return DEV_CHECKOUT_CREATE_TRACKING_COMMAND;
  }
}

const DEFAULT_SYNC_ATTEMPTS = 3;
const DEFAULT_SYNC_BACKOFF_MS = 500;

/**
 * Collect the failure text of a failed command: stderr first, then the message.
 *
 * @param {unknown} err - The thrown error (execSync errors carry `stderr`).
 * @returns {string} The combined failure text (empty for a bare throw).
 */
function syncFailureText(err) {
  const stderr = /** @type {{ stderr?: unknown }} */ (err)?.stderr;
  const stderrText = typeof stderr === 'string' ? stderr : stderr?.toString?.() || '';
  const message = /** @type {{ message?: unknown }} */ (err)?.message;
  const messageText = typeof message === 'string' ? message : '';
  return [stderrText, messageText]
    .map((text) => text.trim())
    .filter(Boolean)
    .join('\n');
}

/**
 * Decide whether a failed sync command is a transient transport fault worth
 * retrying. Fail closed: anything outside the allowlist is not retried.
 *
 * @param {unknown} err - The thrown error.
 * @returns {boolean} `true` only for a recognised transport signature.
 */
export function isTransportError(err) {
  const text = syncFailureText(err);
  if (!text) return false;
  return TRANSPORT_ERROR_PATTERNS.some((pattern) => pattern.test(text));
}

/**
 * Default backoff: block without a dependency or a busy loop.
 *
 * @param {number} ms - Milliseconds to wait.
 */
function defaultSyncSleep(ms) {
  if (!(ms > 0)) return;
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

/**
 * Sync the local `dev` branch with `main` after a successful release.
 *
 * Steps (replayed in full on every attempt):
 * 1. Fetch latest from origin
 * 2. Checkout `dev` deterministically (see `resolveDevCheckoutCommand()`):
 *    `git checkout dev` when the local branch exists, else
 *    `git checkout -b dev --track origin/dev` — so a missing local `dev`
 *    (e.g. pruned by cleanup) is recreated unambiguously even when a second
 *    remote also advertises `dev` (SA-0MX9P7BTP005IHM6)
 * 3. Merge `origin/main` into `dev` (fast-forward)
 * 4. Push `dev` to origin
 *
 * Transport-class failures (see `TRANSPORT_ERROR_PATTERNS`) are retried with
 * exponential backoff — default 3 attempts, waiting `backoffMs * 2 ** (n - 1)`
 * (500 ms, then 1000 ms) between them. Deterministic failures (merge conflict,
 * non-fast-forward rejection, missing ref, anything unrecognised) abort on the
 * first attempt because `git merge`/`git push` are not idempotent. Every retry
 * restarts from the fresh `git fetch origin --prune`, so a replayed merge never
 * compounds stale state.
 *
 * @param {object} [options] - Optional injection point (used by unit tests).
 * @param {(cmd: string) => string} [options.run] - Command runner; defaults
 *   to `execSync` with git's output streamed to stderr. Tests inject a fake
 *   runner to assert the command sequence without touching a real repository
 *   (SA-0MUY6U05F008RG86) — mirroring `verifyReleaseMerge`'s `options.run`.
 * @param {number} [options.attempts=3] - Maximum attempts (must be >= 1).
 * @param {number} [options.backoffMs=500] - Base backoff delay in ms.
 * @param {(ms: number) => void} [options.sleep] - Backoff implementation;
 *   tests inject a recorder so no test sleeps.
 * @returns {{ success: boolean, message: string, attempts: number }} The
 *   outcome, naming the attempt count and the last error on failure.
 * @throws {RangeError} When `attempts` is not a positive integer or
 *   `backoffMs` is negative.
 */
export function syncDevWithMain(options = {}) {
  const run = options.run || ((cmd) => execSync(cmd, {
    encoding: 'utf-8',
    stdio: ['pipe', 'inherit', 'pipe'],
  }));
  const sleep = options.sleep || defaultSyncSleep;
  const attempts = options.attempts ?? DEFAULT_SYNC_ATTEMPTS;
  const backoffMs = options.backoffMs ?? DEFAULT_SYNC_BACKOFF_MS;

  if (!Number.isInteger(attempts) || attempts < 1) {
    throw new RangeError(`syncDevWithMain: attempts must be a positive integer, got ${attempts}`);
  }
  if (!(backoffMs >= 0)) {
    throw new RangeError(`syncDevWithMain: backoffMs must be >= 0, got ${backoffMs}`);
  }

  console.log('\nSyncing dev branch with main...');

  let lastErrorText = '';
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    try {
      run(SYNC_COMMANDS.fetch);
      run(resolveDevCheckoutCommand(run));
      run(SYNC_COMMANDS.merge);
      run(SYNC_COMMANDS.push);

      const message = attempt === 1
        ? 'dev branch is now in sync with main and pushed to origin (1 attempt).'
        : `dev branch is now in sync with main and pushed to origin after ${attempt} attempts.`;
      console.log(message);
      return { success: true, message, attempts: attempt };
    } catch (err) {
      lastErrorText = syncFailureText(err) || 'unknown error';

      // Fail closed: only a recognised transport signature is replayed.
      if (!isTransportError(err)) {
        const errorMsg = `Failed to sync dev with main on attempt ${attempt}/${attempts}: ${lastErrorText}`;
        console.error(errorMsg);
        return { success: false, message: errorMsg, attempts: attempt };
      }

      if (attempt === attempts) {
        const errorMsg = `Failed to sync dev with main after ${attempts} attempt(s); last error: ${lastErrorText}`;
        console.error(errorMsg);
        return { success: false, message: errorMsg, attempts: attempt };
      }

      const delay = backoffMs * (2 ** (attempt - 1));
      console.warn(
        `⚠ dev sync attempt ${attempt}/${attempts} hit a transport error (${lastErrorText}); retrying in ${delay} ms.`,
      );
      sleep(delay);
    }
  }
}



// ── recoverFromReleaseTimeout ────────────────────────────────────────────────
/**
 * Recover the repository after a release-script spawn timeout.
 *
 * On a timeout the merge script may have created a `release/dev-to-main-*`
 * branch and left the main checkout on it. This function:
 *
 * 1. Restores the start branch (no `reset --hard` — local commits are preserved;
 *    if the start branch has diverged, the operator is warned).
 * 2. Identifies orphan release branches by diffing the pre-run branch list
 *    against the current branch list (not by glob — concurrent runs must not
 *    interfere, SA-0MWXIXV2R008MRT3).
 * 3. Deletes each orphan that is unpushed and not backed by an open PR.
 * 4. Returns structured data for the timeout error message.
 *
 * @param {string|null} startBranch - Branch that was checked out before the
 *   merge script spawned.
 * @param {string[]} preRunBranches - Local branch names before the merge
 *   script ran.
 * @returns {{ restoredBranch: string|null, restoreFailed: boolean,
 *   deletedBranches: string[], skippedBranches: Array<{name: string, reason: string}>,
 *   finalHead: string|null }}
 */
export function recoverFromReleaseTimeout(startBranch, preRunBranches) {
  const deletedBranches = [];
  const skippedBranches = [];
  let restoredBranch = null;
  let restoreFailed = false;

  // --- Step 1: Restore the start branch ---
  if (startBranch) {
    try {
      const result = execSync(`git rev-parse --verify ${shellQuote(startBranch)}`, {
        encoding: 'utf-8',
        stdio: ['pipe', 'pipe', 'pipe'],
      });
      if (result) {
        execSync(`git checkout ${shellQuote(startBranch)}`, {
          encoding: 'utf-8',
          stdio: ['pipe', 'pipe', 'pipe'],
        });
        restoredBranch = startBranch;
        // Warn if the start branch has local commits not on origin (those
        // commits are preserved — recovery never resets).
        try {
          const logResult = execSync(
            `git log --oneline ${shellQuote(`origin/${startBranch}`)}..${shellQuote(startBranch)}`,
            { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
          );
          if (logResult.trim()) {
            console.warn(
              `Warning: "${startBranch}" has local commits not on origin; ` +
              'they are preserved — re-run the release from a clean state.',
            );
          }
        } catch {
          // No origin ref (or unreachable remote) — nothing to compare.
        }
      }
    } catch {
      restoreFailed = true;
      console.warn(
        `Failed to restore start branch "${startBranch}"; ` +
        'orphan cleanup will still run.',
      );
    }
  }

  // --- Step 2: Identify orphan branches by pre/post diff ---
  let currentBranches = [];
  try {
    const branchOutput = execSync('git branch --format="%(refname:short)"', {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    currentBranches = (branchOutput || '')
      .split(/\r?\n/)
      .map(b => b.trim())
      .filter(b => b.length > 0);
  } catch {
    currentBranches = [];
  }

  const preSet = new Set(preRunBranches);
  const orphans = currentBranches.filter(b => !preSet.has(b));

  // --- Step 3: Delete safe orphans ---
  for (const branch of orphans) {
    // Only delete `release/dev-to-main-*` branches created by the merge script.
    if (!branch.startsWith('release/dev-to-main-')) continue;

    // Check whether the branch exists on origin. `--exit-code` gives three
    // states: 0 = found, 2 = not found, anything else = could not verify.
    // A branch that exists on origin, or whose origin state cannot be
    // verified, is never deleted (conservative recovery).
    let originState = 'unknown';
    try {
      execSync(`git ls-remote --exit-code --heads origin ${shellQuote(branch)}`, {
        encoding: 'utf-8',
        stdio: ['pipe', 'pipe', 'pipe'],
      });
      originState = 'present';
    } catch (err) {
      originState = err && err.status === 2 ? 'absent' : 'unknown';
    }

    if (originState === 'present') {
      skippedBranches.push({ name: branch, reason: 'exists on origin' });
      continue;
    }
    if (originState === 'unknown') {
      skippedBranches.push({
        name: branch,
        reason: 'could not verify origin state',
      });
      continue;
    }

    // Check whether the branch backs an open PR. Only a definitive "no open
    // PR" answer permits deletion; an unavailable `gh` or a query failure
    // leaves the branch in place.
    let prState = 'unknown';
    try {
      const prOutput = execSync(
        `gh pr list --head ${shellQuote(branch)} --state open --json url`,
        { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
      );
      const parsed = JSON.parse((prOutput || '').trim() || '[]');
      prState = Array.isArray(parsed) && parsed.length > 0 ? 'present' : 'absent';
    } catch {
      prState = 'unknown';
    }

    if (prState === 'present') {
      skippedBranches.push({ name: branch, reason: 'backs an open PR' });
      continue;
    }
    if (prState === 'unknown') {
      skippedBranches.push({
        name: branch,
        reason: 'could not verify open-PR state',
      });
      continue;
    }

    // Safe to delete — remove locally
    try {
      execSync(`git branch -D ${shellQuote(branch)}`, {
        encoding: 'utf-8',
        stdio: ['pipe', 'pipe', 'pipe'],
      });
      deletedBranches.push(branch);
    } catch {
      skippedBranches.push({
        name: branch,
        reason: 'failed to delete locally',
      });
    }
  }

  return {
    restoredBranch,
    restoreFailed,
    deletedBranches,
    skippedBranches,
    finalHead: readCurrentBranch(),
  };
}

/**
 * Read the branch currently checked out, or null if HEAD is detached/unreadable.
 *
 * @returns {string|null}
 */
function readCurrentBranch() {
  try {
    return execSync('git rev-parse --abbrev-ref HEAD', {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
    }).trim() || null;
  } catch {
    return null;
  }
}

// ── waitForPRMerge ───────────────────────────────────────────────────────────

/**
 * Wait for PR status checks to pass, then merge the PR.
 *
 * CI is OPTIONAL for a release:
 *  - If no status checks exist on the PR (repo has no CI), the PR is merged
 *    immediately without a CI gate.
 *  - If status checks are present, they must all complete successfully;
 *    any failed or cancelled check blocks the merge.
 *
 * @param {string} prUrl - The GitHub PR URL.
 * @param {number} [timeoutSeconds=600] - Maximum time to wait for checks.
 * @returns {{ success: boolean, message: string }}
 */
export function waitForPRMerge(prUrl, timeoutSeconds = 600) {
  if (!prUrl) {
    return { success: false, message: 'No PR URL provided; cannot wait for merge.' };
  }

  console.log(`\nWaiting for status checks on ${prUrl}...`);

  const prNumber = prUrl.split('/').pop();
  const outcome = waitForPRChecksOutcome(prNumber, timeoutSeconds);

  // No CI configured on this repo/branch — proceed without a CI gate.
  if (outcome === 'no_checks') {
    console.log('No CI status checks present on the PR — proceeding without a CI gate.');
    mergePR(prNumber);
    return {
      success: true,
      message: `PR ${prUrl} merged successfully.`,
    };
  }

  if (outcome === 'failed') {
    return {
      success: false,
      message: 'Some CI checks failed on the PR. Manual intervention required.',
    };
  }

  if (outcome === 'passed') {
    console.log('All status checks passed. Merging PR...');
    mergePR(prNumber);
    return {
      success: true,
      message: `PR ${prUrl} merged successfully.`,
    };
  }

  return {
    success: false,
    message: `Timed out waiting for status checks on ${prUrl} after ${timeoutSeconds} seconds. Merge the PR manually.`,
  };
}

/**
 * Merge a PR once its checks (if any) are green.
 *
 * @param {string} prNumber - The PR number extracted from the URL.
 */
function mergePR(prNumber) {
  execSync(`gh pr merge ${prNumber} --merge --delete-branch`, {
    encoding: 'utf-8',
    stdio: ['pipe', 'inherit', 'pipe'],
  });
}

/**
 * Wait completion-aware for a PR's status checks via the shared helper.
 *
 * Resolves the first existing candidate path from *candidates*, so both the
 * repository layout (`skill/ship/scripts/...`) and the installed global skill
 * layout (`~/.pi/agent/skills/ship/...`) resolve.
 *
 * @param {string[]} candidates - Absolute candidate paths.
 * @returns {string|null} The first existing path, or null.
 */
function resolveExistingPath(candidates) {
  for (const candidate of candidates) {
    if (existsSync(candidate)) return candidate;
  }
  return null;
}

/**
 * Launch the PR status-check poller in the background and wait on it
 * completion-aware with `wait_for_job.py` (SA-0MVDP9B83004UD5E).
 *
 * The poller (`wait_for_pr_checks.py`) polls `gh pr view` until the checks
 * settle and writes a terminal outcome marker. `wait_for_job.py` waits on
 * that marker/process — returning as soon as it completes (with a heartbeat)
 * instead of the deprecated fixed `sleep 10` poll loop. Returns the poller's
 * outcome string, or `'timeout'` when it did not settle in time.
 *
 * @param {string} prNumber - The PR number to poll.
 * @param {number} timeoutSeconds - Maximum time to wait for checks.
 * @returns {'no_checks'|'passed'|'failed'|'timeout'}
 */
function waitForPRChecksOutcome(prNumber, timeoutSeconds) {
  const python = process.env.PYTHON || 'python3';
  const poller = resolveExistingPath(SKILL_PR_POLLER_CANDIDATES);
  const helper = resolveExistingPath(SKILL_WAIT_HELPER_CANDIDATES);

  // Fall back to a bounded, single-shot query when the background-job
  // tooling is unavailable (e.g. an install predating SA-0MVCX570P003VLBK).
  // The fallback is intentionally NOT a fixed-sleep poll loop: the release
  // must never regress to blind polling.
  if (!poller || !helper) {
    try {
      const statusJson = execSync(
        `gh pr view ${prNumber} --json statusCheckRollup`,
        { encoding: 'utf-8', stdio: ['pipe', 'pipe', 'pipe'] },
      );
      const checks = (JSON.parse(statusJson).statusCheckRollup) || [];
      if (checks.length === 0) return 'no_checks';
      if (checks.some((c) => c.conclusion === 'FAILURE' || c.conclusion === 'CANCELLED')) {
        return 'failed';
      }
      if (checks.every((c) => c.status === 'COMPLETED')) return 'passed';
    } catch {
      // fall through to timeout
    }
    return 'timeout';
  }

  const workDir = mkdtempSync(join(tmpdir(), 'ship-pr-checks-'));
  const markerPath = join(workDir, 'outcome.json');
  const logPath = join(workDir, 'poller.log');
  // Poll/heartbeat cadence: keep the historical 10 s for long waits but stay
  // responsive for short timeouts (and tests).
  const interval = Math.max(0.2, Math.min(10, timeoutSeconds / 5));

  try {
    const logFd = openSync(logPath, 'a');
    let child;
    try {
      child = spawn(
        python,
        [poller, '--pr', String(prNumber), '--timeout', String(timeoutSeconds),
          '--interval', String(interval), '--marker', markerPath],
        { detached: true, stdio: ['ignore', logFd, logFd] },
      );
    } finally {
      closeSync(logFd);
    }
    child.unref();

    // Completion-aware wait: --pid (poller exit) + --marker (outcome file) +
    // --log/--pattern (terminal line) — whichever happens first wins.
    spawnSync(
      python,
      [helper,
        '--pid', String(child.pid),
        '--marker', markerPath,
        '--log', logPath, '--pattern', 'outcome:',
        '--timeout', String(timeoutSeconds + 15),
        '--interval', String(interval),
        '--message', `PR status checks for ${prNumber}`],
      { stdio: ['ignore', 'inherit', 'inherit'] },
    );

    try {
      const parsed = JSON.parse(readFileSync(markerPath, 'utf-8'));
      if (parsed && typeof parsed.outcome === 'string') return parsed.outcome;
    } catch {
      // marker missing/unreadable — treat as timeout
    }
    return 'timeout';
  } finally {
    rmSync(workDir, { recursive: true, force: true });
  }
}

// ── runFinishReleaseAction ───────────────────────────────────────────────────

/**
 * Recovery entry point: finish a partially-applied release tail.
 *
 * A release can land on `main` (merge + PR + tag pushed) while its post-release
 * tail never ran — the 2026-11-26 `v0.2.0` case — leaving shipped items at
 * `completed/in_review` and the announcement unsent. Re-running
 * `run-release.js` cannot fix this: the released tag already exists, so the
 * newly-created-tag gate refuses the run (exit 14, SA-0MV13B5WO008CYXA) by
 * design. `--finish-release <version>` is the supported recovery.
 *
 * Provenance is proven differently on this path. Instead of the pre-run tag
 * snapshot (which can no longer prove *this* run created the tag), the release
 * is verified by {@link verifyReleaseMerge} — the tag exists on `origin` and
 * its commit is an ancestor of `origin/main` — inside the shared
 * {@link runVerifiedPostReleaseTail}. When verification succeeds the tail is
 * told `{ tagCreatedByThisRun: true }` explicitly, so the confirmed release is
 * announced. `sendReleaseNotification` still fails closed by default, so a
 * pre-existing tag is never announced on the normal path
 * (SA-0MV0QEI3Q0063KH3).
 *
 * Nothing forward-looking happens here: no merge, no PR, no tag creation, no
 * version bump and no Code Freeze marker. Re-running is idempotent for the
 * closure (the `Shipped in v<version>` marker is honoured) but the notification
 * is at-most-once — a re-run re-announces, which is documented and accepted
 * (no dedupe store is added; explicitly out of scope).
 *
 * @param {object} [flags] - Parsed wrapper flags (`{ finishRelease, dryRun }`).
 * @param {string|null} [projectRoot] - Project root; resolved lazily (default:
 *   `resolveProjectRoot()`) only after the version validates, so an invalid
 *   argument never touches git.
 * @returns {Promise<number>} Exit code: 0 on success, 11 when merge
 *   verification fails, 13 on an invalid argument (nothing executed).
 */
export async function runFinishReleaseAction(flags = {}, projectRoot = null) {
  const requested = flags.finishRelease;
  // Tolerate a leading `v` so `v0.2.0` and `0.2.0` both verify the same tag.
  const version = typeof requested === 'string' ? requested.trim().replace(/^v/, '') : null;

  // Validation runs before any project-root resolution/git access: an invalid
  // version exits 13 with nothing executed, so the recovery path can never be
  // entered half-way.
  if (!version || !isSemverishVersion(version)) {
    process.stderr.write(`Invalid --finish-release version: ${requested}\n\n${WRAPPER_USAGE}\n`);
    return 13;
  }

  const root = projectRoot || resolveProjectRoot();
  const dryRun = Boolean(flags.dryRun);
  console.log(
    `\nFinishing release v${version} (recovery: verified post-release tail only)`
    + (dryRun ? ' — dry-run' : '')
    + '...',
  );

  // The shared tail owns the ordering (verify → notify → close → cleanup →
  // sync dev last) and the gating: when verification fails it performs no
  // notification, closure, cleanup or sync, and the caller maps it to exit 11.
  const tail = await runVerifiedPostReleaseTail({
    version,
    prUrl: null,
    projectRoot: root,
    dryRun,
    provenance: { tagCreatedByThisRun: true },
  });

  if (!tail.verified) {
    console.error('\nRefusing to finish the release tail (exit code 11).');
    return 11;
  }

  console.log(`\nRelease v${version} tail completed.`);
  return 0;
}

// ── runRelease ───────────────────────────────────────────────────────────────

/**
 * Main orchestrator for the release process.
 *
 * Steps:
 * 1. Check for unmerged branches (gating, exit code 3)
 * 2. Check audit readiness (gating, exit code 6)
 * 3. Check critical-priority items (gating, exit code 7)
 * 3.5. Check worklog refs (gating, exit code 8)
 * 3.6. Check producer-review status (gating, exit code 9)
 * 3.7. Final validation sweep — ALL in_review items (gating, exit code 12)
 * 3.8. Documentation gate — per-item documentation validation + doc-review
 *      editing pass (gating, exit code 15)
 * 4. Find and execute the release script
 * 5. Parse PR URL from release script output
 * 6. Wait for PR merge (if not already merged with --force)
 * 7. Sync dev with main
 * 8. Verify the release merge landed on main (gating, exit code 11)
 * 8.5. Post-release Discord notification (non-blocking)
 * 9. Close work items shipped in this release (non-blocking)
 * 10. Post-release branch cleanup — prune merged local branches and stale
 *     remote branches (non-blocking)
 *
 * @param {string[]} [cliArgs=[]] - Command-line arguments.
 * @returns {number} Exit code (0 = success).
 */
export async function runRelease(cliArgs = []) {
  // Fail-fast argument handling (SA-0MV0PZYMI004SUFR): `--help`/`-h` print the
  // wrapper usage and exit 0, and an unrecognised flag exits non-zero with
  // usage. This runs BEFORE the Code Freeze marker, project-root resolution
  // and every gate so a mistaken/exploratory invocation is completely inert.
  const parsed = parseReleaseArgs(cliArgs);
  if (parsed.action === 'help') {
    process.stdout.write(`${WRAPPER_USAGE}\n`);
    return 0;
  }
  if (parsed.action === 'error') {
    process.stderr.write(`${parsed.message}\n\n${WRAPPER_USAGE}\n`);
    return 13;
  }

  // Pre-flight-only audit refresh (SA-0MUOO5VMH005VF69): refresh the audits for
  // in_review items and exit WITHOUT merging and WITHOUT setting the Code
  // Freeze marker, so a large backlog never freezes the project.
  if (parsed.flags.refreshAudits) {
    return runRefreshAuditsAction(cliArgs);
  }

  // Partial-release recovery (SA-0MWXMTSKH0085UZZ): `--finish-release <version>`
  // runs ONLY the verified post-release tail for a release that already landed
  // (verify merge → notify → close items → cleanup → sync dev last) — no merge,
  // no PR, no tag creation, no version bump and no Code Freeze marker. Like the
  // `--refresh-audits` pre-flight, it exits BEFORE `setCodeFreezeMarker` and
  // `runReleaseImpl`, so a recovery run never freezes the project.
  if (parsed.flags.finishRelease) {
    return runFinishReleaseAction(parsed.flags);
  }

  const projectRoot = resolveProjectRoot();
  setCodeFreezeMarker(projectRoot);
  try {
    return await runReleaseImpl(cliArgs, projectRoot);
  } finally {
    // Cleared on EVERY exit path: success, failure, abort, dry-run, and
    // gating failures (trap/finally-equivalent, contract WL-0MSBU4KMA004PKSR).
    clearCodeFreezeMarker(projectRoot);
  }
}

/**
 * Render the ordered pre-release dry-run gate verdict report.
 *
 * @param {Array<{name: string, ok: boolean, skipped?: boolean, exitCode?: number,
 *   detail?: string, verdicts?: Array<object>}>} [verdicts] - Gate verdicts in
 *   evaluation order.
 * @returns {string} Human-readable report.
 */
export function renderDryRunReport(verdicts = []) {
  const lines = ['', '── Pre-release dry-run gate verdicts ──'];
  (Array.isArray(verdicts) ? verdicts : []).forEach((verdict, index) => {
    const status = verdict.skipped ? 'SKIP' : (verdict.ok ? 'PASS' : 'FAIL');
    const exit = !verdict.skipped && !verdict.ok && verdict.exitCode
      ? ` (exit ${verdict.exitCode})`
      : '';
    lines.push(`${index + 1}. [${status}] ${verdict.name}${exit}`);
    const detail = String(verdict.detail || '').replace(/\s+/g, ' ').trim();
    if (detail) lines.push(`   ${detail.slice(0, 400)}`);
    for (const item of verdict.verdicts || []) {
      if (!item || item.id === undefined) continue;
      const blocking = item.blocking ? ' (blocking)' : '';
      const reason = item.reason ? ` — ${item.reason}` : '';
      lines.push(`   - ${item.id}: ${item.verdict}${blocking}${reason}`);
    }
  });
  const firstFailure = (Array.isArray(verdicts) ? verdicts : [])
    .find((verdict) => !verdict.skipped && !verdict.ok);
  const skippedCount = (Array.isArray(verdicts) ? verdicts : [])
    .filter((verdict) => verdict.skipped).length;
  lines.push('');
  if (firstFailure) {
    lines.push(
      `Pre-release dry-run verdict: FAIL — first failing gate "${firstFailure.name}" `
      + `(exit ${firstFailure.exitCode ?? 1}).`,
    );
  } else if (skippedCount > 0) {
    lines.push(
      `Pre-release dry-run verdict: PASS — no failing gate (${skippedCount} gate(s) skipped); `
      + 'the live worklog, main checkout and branches were not mutated.',
    );
  } else {
    lines.push(
      'Pre-release dry-run verdict: PASS — all gates passed; the live worklog, '
      + 'main checkout and branches were not mutated.',
    );
  }
  return lines.join('\n');
}

async function runReleaseImpl(cliArgs = [], projectRoot) {
  const args = [...cliArgs];
  const skipChecks = args.includes('--skip-checks');
  // Narrow audit bypass (SA-0MUOO5WV0006D7UD): skip only the in-gate audit
  // *remediation* while still requiring every in-scope item to have a passing
  // audit. Distinct from --skip-checks (which bypasses every gate).
  const skipAuditRemediation = args.includes('--skip-audit-remediation');
  const isDryRun = args.includes('--dry-run');
  const isForce = args.includes('--force');

  // Pre-release dry-run verdicts (in gate-evaluation order). Under --dry-run
  // every gate is evaluated (no short-circuit) and the ordered report is
  // printed: a pre-release check surfaces every release-blocking defect at
  // once, before Code Freeze, without mutating the worklog, checkout or
  // branches.
  const dryRunVerdicts = [];
  const recordGateVerdict = (verdict) => {
    if (!isDryRun) return;
    dryRunVerdicts.push({
      name: verdict.name,
      ok: Boolean(verdict.ok),
      skipped: Boolean(verdict.skipped),
      exitCode: verdict.exitCode ?? 0,
      detail: verdict.detail || '',
      verdicts: verdict.verdicts || [],
    });
  };

  // Timing instrumentation (SA-0MT319YGQ002E801): every major step is
  // wrapped in a named Timer and the report is emitted on every exit path.
  const rootTimer = new Timer('runRelease');
  rootTimer.start();
  const stepTimers = {};
  const emitTimingReport = () => {
    // Stop any started-but-unstopped step timer before rendering: early-return
    // paths (gate failures, a non-zero release-script exit at Step 5, the
    // timeout/no-exit-status returns) call finish() without stopping the live
    // step timer, which left its row at 0.000 (SA-0MX6NR66O002XKV7). `stop()`
    // is idempotent, so already-stopped timers are untouched.
    for (const timer of Object.values(stepTimers)) {
      if (timer.startNs !== null && !timer.stopped) timer.stop();
    }
    if (!rootTimer.stopped) rootTimer.stop();
    console.error('\n' + rootTimer.render());
  };
  const startStep = (name) => {
    const t = new Timer(name, rootTimer);
    t.start();
    stepTimers[name] = t;
    return t;
  };
  const finish = (exitCode) => {
    emitTimingReport();
    return exitCode;
  };

  // ── Step 0: Locate the release script (fail fast) ──────────────────────
  // Resolved BEFORE the gating checks below: a missing canonical release
  // script makes every subsequent check pointless, and the gates issue
  // expensive live `wl` queries that must not run when the release cannot
  // proceed (SA-0MUIVIJFT0009ZNV). This also upholds the documented safety
  // contract — with no script, exit non-zero without running git/worklog
  // commands (tests/unit/test-run-release.mjs).
  startStep('Step 0: locate release script');
  let selectedScript = null;
  if (existsSync(SKILL_RELEASE_SCRIPT)) {
    selectedScript = SKILL_RELEASE_SCRIPT;
  } else if (existsSync(REPO_RELEASE_SCRIPT)) {
    selectedScript = REPO_RELEASE_SCRIPT;
  }

  if (!selectedScript) {
    const msg = [
      `Ship automated release unavailable: missing canonical release script.`,
      '',
      'Attempted locations: ',
      ` - skill: ${SKILL_RELEASE_SCRIPT}`,
      ` - repository: ${resolve(REPO_RELEASE_SCRIPT)}`,
      '',
      'Human fallback: perform the dev → main promotion manually using the Release Manager checklist:',
      '- See docs/dev/release-process.md for the manual merge workflow and checklist.',
      '- Example manual commands (from repo root):',
      '    git fetch origin',
      '    git checkout main',
      '    git merge origin/dev --no-ff',
      '    git push origin main',
      '',
      "If you want the agent to run an automated release, place the canonical script at '<skill-dir>/scripts/release/merge-dev-to-main.sh' or add it to the repository at 'scripts/release/merge-dev-to-main.sh'.",
    ].join('\n');

    console.error(msg);
    return finish(2);
  }
  stepTimers['Step 0: locate release script'].stop();

  // Decided-bump logging (SA-0MW978ONE008WMIB). Log-only, and deliberately
  // *after* the missing-script fail-fast: that path must stay completely inert
  // (no stdout, no git/`wl` commands — tests/unit/test-run-release.mjs). The
  // ship skill's "Version bump evaluation" step chooses the bump and passes it
  // as `--bump`; this wrapper continues to forward the flag unchanged
  // (`releaseScriptForwardArgs`) and adds no git, tag, PR or worklog side
  // effect. Without an explicit flag the merge script's own `patch` default
  // applies, which is what the line reports.
  const bumpFlagIndex = args.indexOf('--bump');
  const decidedBump = bumpFlagIndex >= 0 ? args[bumpFlagIndex + 1] : 'patch';
  console.log(
    `Version bump: ${decidedBump}`
    + (bumpFlagIndex >= 0 ? ' (explicit --bump)' : ' (default — no --bump given)'),
  );

  // ── Step 1: Check for unmerged branches (gating step) ──────────────────
  startStep('Step 1: unmerged branch check');
  if (!skipChecks) {
    const report = checkUnmergedBranches();
    if (report.hasUnmergedBranches) {
      console.error(
        '⚠️  Gating check failed — there are unmerged local branches that should be resolved first:\n',
      );
      console.error(report.message);
      console.error('\nTo bypass this check, re-run with --skip-checks.');
      recordGateVerdict({ name: 'unmerged-branches', ok: false, exitCode: 3, detail: report.message });
      if (!isDryRun) return finish(3);
    } else {
      recordGateVerdict({ name: 'unmerged-branches', ok: true });
    }
  } else {
    recordGateVerdict({ name: 'unmerged-branches', skipped: true });
  }
  stepTimers['Step 1: unmerged branch check'].stop();

  // ── Step 2: Check audit readiness (gating step) ────────────────────────
  startStep('Step 2: audit readiness check');
  if (!skipChecks) {
    // Dry-run never mutates the live worklog: in-gate audit remediation is
    // skipped so only the read-only audit assessment runs.
    const auditReport = await checkAuditReadyToClose({
      skipRemediation: skipAuditRemediation || isDryRun,
    });
    if (auditReport.hasBlockingItems) {
      console.error(
        '⚠️  Audit gate check failed — some work items are not ready to close:\n',
      );
      console.error(auditReport.message);
      console.error('\nTo bypass this check, re-run with --skip-checks.');
      recordGateVerdict({
        name: 'audit-readiness',
        ok: false,
        exitCode: 6,
        detail: auditReport.message,
      });
      if (!isDryRun) return finish(6);
    } else {
      recordGateVerdict({ name: 'audit-readiness', ok: true });
    }
  } else {
    recordGateVerdict({ name: 'audit-readiness', skipped: true });
  }
  stepTimers['Step 2: audit readiness check'].stop();

  // ── Step 3: Check critical-priority items (gating step) ────────────────
  startStep('Step 3: critical items check');
  if (!skipChecks) {
    const criticalReport = checkCriticalItems();
    if (criticalReport.hasBlockingItems) {
      console.error(
        '⚠️  Critical-items gate check failed — some critical items are not in a terminal state:\n',
      );
      console.error(criticalReport.message);
      console.error('\nTo bypass this check, re-run with --skip-checks.');
      recordGateVerdict({
        name: 'critical-items',
        ok: false,
        exitCode: 7,
        detail: criticalReport.message,
      });
      if (!isDryRun) return finish(7);
    } else {
      recordGateVerdict({ name: 'critical-items', ok: true });
    }
  } else {
    recordGateVerdict({ name: 'critical-items', skipped: true });
  }
  stepTimers['Step 3: critical items check'].stop();

  // ── Step 3.5: Check worklog refs (gating step) ─────────────────────────
  startStep('Step 3.5: worklog refs check');
  if (!skipChecks) {
    const worklogReport = checkWorklogRefs();
    if (worklogReport.hasWorklogRefs) {
      console.error(
        '⚠️  Worklog-ref gate check failed — worklog refs are present and must not be merged into main:\n',
      );
      console.error(worklogReport.message);
      console.error('\nTo bypass this check, re-run with --skip-checks.');
      recordGateVerdict({
        name: 'worklog-refs',
        ok: false,
        exitCode: 8,
        detail: worklogReport.message,
      });
      if (!isDryRun) return finish(8);
    } else {
      recordGateVerdict({ name: 'worklog-refs', ok: true });
    }
  } else {
    recordGateVerdict({ name: 'worklog-refs', skipped: true });
  }
  stepTimers['Step 3.5: worklog refs check'].stop();

  // ── Step 3.6: Check producer-review status (gating step) ───────────────
  startStep('Step 3.6: producer review check');
  if (!skipChecks) {
    // Top-level candidates only: a child's producer review is covered by its
    // parent's review, so children must not block the release
    // (SA-0MSUT8GQP004WSYN AC3).
    const items = getTopLevelCandidateItems();
    const producerReviewReport = checkProducerReviewStatus(items);
    if (producerReviewReport.hasBlockingItems) {
      console.error(
        '⚠️  Producer-review gate check failed — some work items need producer review:\n',
      );
      console.error(producerReviewReport.message);
      console.error('\nTo bypass this check, re-run with --skip-checks.');
      recordGateVerdict({
        name: 'producer-review',
        ok: false,
        exitCode: 9,
        detail: producerReviewReport.message,
      });
      if (!isDryRun) return finish(9);
    } else {
      recordGateVerdict({ name: 'producer-review', ok: true });
    }
  } else {
    recordGateVerdict({ name: 'producer-review', skipped: true });
  }
  stepTimers['Step 3.6: producer review check'].stop();

  // ── Step 3.7: Final validation sweep (gating step) ─────────────────────
  // Comprehensive sweep of ALL in_review items (top-level and children) for
  // missing/stale/failing audits and producer-review flags
  // (SA-0MTMSPKEX003JGIX). Missing/stale/transient audits are auto-remediated
  // conservatively (re-run `audit_runner.py issue <id>`, re-check); genuine
  // "not ready to close" verdicts block immediately. Unlike Steps 2 and 3.6
  // this gate is NOT scoped to top-level items — child audit gaps block too.
  startStep('Step 3.7: final validation check');
  if (!skipChecks) {
    // `dryRun` is threaded through so a dry-run reports planned child
    // overrides / parent escalations without mutating the worklog (AC4);
    // in-gate audit remediation is skipped in a dry-run for the same reason.
    const finalValidationReport = await checkFinalValidation({
      dryRun: isDryRun,
      skipRemediation: skipAuditRemediation || isDryRun,
    });
    if (finalValidationReport.hasBlockingItems) {
      console.error(
        '⚠️  Final-validation gate check failed — some in_review items have unresolved audit or producer-review issues:\n',
      );
      console.error(finalValidationReport.message);
      console.error('\nTo bypass this check, re-run with --skip-checks.');
      recordGateVerdict({
        name: 'final-validation',
        ok: false,
        exitCode: 12,
        detail: finalValidationReport.message,
      });
      if (!isDryRun) return finish(12);
    } else {
      recordGateVerdict({ name: 'final-validation', ok: true });
    }
  } else {
    recordGateVerdict({ name: 'final-validation', skipped: true });
  }
  stepTimers['Step 3.7: final validation check'].stop();

  // ── Step 3.8: Documentation gate (gating step, exit 15) ────────────────
  // Per-item validation of the release candidate set against the doc-review
  // completeness stage, followed by its editing pass, BEFORE the merge so the
  // docs commit is captured by the release. A surviving missing/partial verdict
  // exits 15 and suppresses the merge and the whole post-release tail.
  // `--skip-doc-review` skips ONLY this gate with a loud emergency-only
  // warning; `--skip-checks` continues to bypass every gate.
  startStep('Step 3.8: documentation gate');
  if (!skipChecks) {
    const skipDocReview = args.includes('--skip-doc-review');
    // Dynamic import: keeps every early-exit and `--skip-checks` path inert.
    const { runDocGate } = await import('./release/doc-gate.js');
    // `dryRun` makes the gate strictly read-only: it validates completeness
    // and runs the author-path self-check, but never invokes the editing pass
    // (no worklog item/comment, no doc commit, no push to dev).
    const docGateResult = await runDocGate({
      projectRoot,
      skipDocReview,
      dryRun: isDryRun,
      getCandidateItemsFn: getCandidateItems,
    });
    recordGateVerdict({
      name: 'documentation-gate',
      ok: Boolean(docGateResult.ok),
      exitCode: docGateResult.exitCode || 15,
      detail: docGateResult.message || docGateResult.error || '',
      verdicts: docGateResult.verdicts || [],
    });
    if (isDryRun && docGateResult.selfCheck) {
      const selfCheck = docGateResult.selfCheck;
      const failedChecks = (selfCheck.checks || [])
        .filter((check) => !check.ok)
        .map((check) => `${check.id}: ${check.detail}`)
        .join('; ');
      recordGateVerdict({
        name: 'doc-gate-author-self-check',
        ok: Boolean(selfCheck.ok),
        exitCode: 15,
        detail: selfCheck.ok
          ? 'wl create path, author JSON parser/config and commit permissions validated (read-only)'
          : failedChecks || 'author-path self-check failed',
      });
    }
    if (!docGateResult.ok) {
      console.error(
        '⚠️  Documentation gate check failed — shipped items have missing or partial documentation:\n',
      );
      if (docGateResult.message) {
        console.error(docGateResult.message);
      }
      for (const verdict of docGateResult.verdicts || []) {
        if (verdict.blocking) {
          console.error(
            `  - ${verdict.id}: ${verdict.verdict}`
            + (verdict.reason ? ` — ${verdict.reason}` : ''),
          );
        }
      }
      console.error(
        '\nEmergency-only bypass: re-run with --skip-doc-review (loud warning; skips only this gate).',
      );
      if (!isDryRun) return finish(docGateResult.exitCode || 15);
    }
  } else {
    recordGateVerdict({ name: 'documentation-gate', skipped: true });
  }
  stepTimers['Step 3.8: documentation gate'].stop();

  if (isDryRun) {
    // The dry-run traversed the full gate ordering without short-circuiting;
    // print the ordered verdicts (recorded by the agent as a comment/report
    // on the relevant work item) and stop before the merge on any failure.
    console.log(renderDryRunReport(dryRunVerdicts));
    const firstFailure = dryRunVerdicts.find((verdict) => !verdict.skipped && !verdict.ok);
    if (firstFailure) {
      return finish(firstFailure.exitCode ?? 1);
    }
  }

  // ── Step 5: Execute the release script ─────────────────────────────────
  startStep('Step 5: execute release script');
  console.log('Executing release script...\n');

  // Snapshot the tags that exist BEFORE the merge runs so Step 8 can prove
  // *this* run created the release tag (SA-0MV0PZYMI004SUFR). A null snapshot
  // means the state could not be read; post-release steps then fail closed.
  const preRunTags = snapshotReleaseTags();

  // Snapshot the start branch and local branch list so that, on a spawn
  // timeout, the wrapper can restore the checkout and identify orphan
  // release branches created by this run (SA-0MWXIXV2R008MRT3).
  let startBranch;
  try {
    startBranch = execSync('git rev-parse --abbrev-ref HEAD', {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
    }).trim();
    // A detached HEAD reports "HEAD" — there is no branch to restore.
    if (startBranch === 'HEAD') startBranch = null;
  } catch {
    startBranch = null;
  }
  let preRunBranches = [];
  try {
    const branchOutput = execSync('git branch --format="%(refname:short)"', {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    preRunBranches = (branchOutput || '')
      .split(/\r?\n/)
      .map(b => b.trim())
      .filter(b => b.length > 0);
  } catch {
    preRunBranches = [];
  }

  // Wrapper-only flags (e.g. --skip-checks) must not reach the merge script,
  // which rejects unknown arguments (SA-0MSKYGAWJ0009M3P).
  const forwardedArgs = releaseScriptForwardArgs(args);

  // Shared recovery report for the two abnormal terminations below: a
  // timed-out merge script and one that died without an exit status leave the
  // same mess behind (partial bump on an orphan `release/dev-to-main-*`
  // branch), so both restore the start branch and account for this run's
  // orphan branch(es) (SA-0MWXIXV2R008MRT3, MS-0MX6N0WQ6003ZWVW).
  const reportReleaseRecovery = (headline) => {
    const {
      restoredBranch, restoreFailed, deletedBranches, skippedBranches, finalHead,
    } = recoverFromReleaseTimeout(startBranch, preRunBranches);
    const parts = [headline, 'The Code Freeze marker has been cleared.'];
    if (restoredBranch) {
      parts.push(`The main checkout was restored to the "${restoredBranch}" branch.`);
    } else if (restoreFailed) {
      parts.push(
        `The start branch could not be restored` +
        (startBranch ? ` ("${startBranch}")` : '') +
        `; the checkout is now on "${finalHead || 'a detached HEAD'}" — recover it manually.`,
      );
    } else {
      parts.push('The start branch could not be determined; no branch restore was attempted.');
    }
    if (deletedBranches.length > 0) {
      parts.push(`Orphan branch(es) deleted: ${deletedBranches.join(', ')}.`);
    }
    if (skippedBranches.length > 0) {
      const reasons = skippedBranches.map(
        b => `"${b.name}" (${b.reason})`,
      );
      parts.push(
        'Orphan branch(es) left in place (pushed, PR-backed, or unverifiable): ' +
        `${reasons.join('; ')}.`,
      );
    }
    if (finalHead && restoredBranch && finalHead !== restoredBranch) {
      parts.push(`Post-recovery HEAD is "${finalHead}".`);
    }
    console.error(parts.join(' '));
  };

  const child = spawnSync('bash', [selectedScript, ...forwardedArgs], {
    encoding: 'utf-8',
    stdio: ['pipe', 'pipe', 'pipe'],
    timeout: RELEASE_SCRIPT_TIMEOUT_MS,
  });

  const timedOut = Boolean(child.error && child.error.code === 'ETIMEDOUT');
  const spawnError = timedOut ? null : (child.error || null);
  // `spawnSync` leaves `status` null when the child never produced an exit
  // status — it was killed by a signal, or could not be spawned at all.
  const noExitStatus = child.status === null || child.status === undefined;

  // Timeout: spawnSync reports a timed-out child with `error.code ===
  // 'ETIMEDOUT'` (status null, signal SIGTERM). Fail loudly — the Code Freeze
  // marker is cleared by the caller's finally on every exit path (exit code
  // 10, see SKILL.md).
  if (timedOut) {
    reportReleaseRecovery(
      `Release script timed out after ${Math.round(RELEASE_SCRIPT_TIMEOUT_MS / 1000)}s ` +
      'and was terminated.',
    );
    return finish(10);
  }

  // No exit status means the merge script was terminated by a signal (OOM
  // killer, operator kill) or could not be started (`EAGAIN`/`ENOMEM` under
  // host pressure). Coercing that into success (`child.status || 0`) reported
  // a release that never ran, ran the post-release steps against a tree with
  // no release, and skipped the recovery entirely — so fail closed through the
  // same recovery and exit 1 (MS-0MX6N0WQ6003ZWVW).
  if (noExitStatus || spawnError) {
    reportReleaseRecovery(
      spawnError
        ? `Release script could not be started (${spawnError.code || spawnError.message}); ` +
          'nothing was released.'
        : `Release script was terminated by ${child.signal || 'a signal'} without an exit ` +
          'status; nothing was released.',
    );
    return finish(1);
  }

  const exitCode = child.status;
  const stdout = child.stdout || '';
  const stderr = child.stderr || '';

  // Print the release script output so the user can see progress
  if (stdout) {
    process.stdout.write(stdout);
  }

  // Forward the release script's stderr on EVERY exit path (success and
  // failure): the merge script reports abort reasons on stderr only, so
  // discarding it hid the real cause of a failed release behind a bare
  // "Release script exited with code N." (SA-0MX6NR66O002XKV7). Warnings on a
  // successful release must not be lost either.
  if (stderr) {
    process.stderr.write(stderr);
  }

  if (exitCode !== 0) {
    console.error(`Release script exited with code ${exitCode}.`);
    return finish(exitCode);
  }

  // If dry-run, don't do post-release steps
  if (isDryRun) {
    console.log('\nDry-run complete. No post-release actions taken.');
    stepTimers['Step 5: execute release script'].stop();
    return finish(0);
  }
  stepTimers['Step 5: execute release script'].stop();

  // ── Step 6: Post-release - wait for PR merge ───────────────────────────
  startStep('Step 6: wait for PR merge');
  const prUrl = parsePRUrl(stdout);

  if (prUrl && !isForce) {
    const mergeResult = waitForPRMerge(prUrl);
    if (!mergeResult.success) {
      console.error(`\n⚠️  ${mergeResult.message}`);
      return finish(4);
    }
  } else if (!prUrl) {
    console.log('\nNo PR URL detected in release output. Skipping PR merge wait.');
  }
  stepTimers['Step 6: wait for PR merge'].stop();

  // ── Step 8: Resolve the released version and gate the post-release tail ─
  // Merge-verification and tag-provenance gates (SA-0MSJ2XMQL006CVQS,
  // SA-0MV0PZYMI004SUFR) run before ANY post-release step: the version must be
  // readable, its tag must be newly created by this run, and the tag commit
  // must be an ancestor of `origin/main`. The verify itself and the verified
  // tail live in `runVerifiedPostReleaseTail()` below.
  //
  // Read the released version from the git tag created by the release script
  let version = null;
  try {
    version = execSync('git describe --tags --abbrev=0', {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
    }).trim().replace(/^v/, '');
  } catch {
    // Fallback: read from package.json
    try {
      const pkg = JSON.parse(
        execSync('cat package.json', {
          encoding: 'utf-8',
          stdio: ['pipe', 'pipe', 'pipe'],
        })
      );
      version = pkg.version;
    } catch {
      version = null;
    }
  }

  if (!version) {
    console.warn('⚠ Unable to determine released version. Skipping close work items step.');
    return finish(0);
  }

  // Newly-created-tag gate (SA-0MV0PZYMI004SUFR): the version read from
  // `git describe` is only trustworthy when its tag did not already exist
  // before this run. An already-present tag means the merge script exited 0
  // without producing a release (the 2026-10-09 spurious-close incident), so
  // refuse every post-release step instead of closing against a stale tag.
  if (!isNewlyCreatedTag(version, preRunTags)) {
    const detail = preRunTags === null
      ? 'Could not read the pre-run git tag snapshot — cannot prove a new release tag was created.'
      : `Release tag v${version} already existed before this run — no new release tag was created.`;
    console.error(`\n⚠️  ${detail}`);
    console.error('Refusing to close work items (exit code 14).');
    return finish(14);
  }

  // ── Verified post-release tail ─────────────────────────────────────────
  // Extracted (SA-0MWXMTNIV006TJH5) so the normal release path and the
  // `--finish-release` recovery entry point share ONE implementation
  // verbatim. Order: verify release merge (gating) → Discord notification →
  // close work items → branch cleanup → sync dev with main LAST, so a
  // network-dependent `git push origin dev` can never suppress the verified
  // tail (the 2026-11-26 v0.2.0 incident).
  const tail = await runVerifiedPostReleaseTail({
    version,
    prUrl,
    projectRoot,
    dryRun: isDryRun,
    provenance: { preRunTags },
    startStep,
  });
  if (!tail.verified) {
    console.error('Refusing to close work items (exit code 11).');
    return finish(11);
  }

  return finish(0);
}

// ── runVerifiedPostReleaseTail ───────────────────────────────────────────────

/**
 * Run the verified post-release tail shared by the normal release path and the
 * `--finish-release <version>` recovery entry point (SA-0MWXMTNIV006TJH5).
 *
 * Order (and why):
 * 1. `verifyReleaseMerge` — gating: nothing is announced or closed unless the
 *    release provably landed on `main` (tag on origin, ancestor of
 *    `origin/main`). A failure returns `verified: false` and performs NO
 *    notification, closure, cleanup or sync; the caller maps it to exit 11.
 * 2. Discord notification — non-blocking (failures only warn).
 * 3. Close work items — non-blocking.
 * 4. Branch cleanup — non-blocking.
 * 5. Sync `dev` with `main` — **last** and **non-fatal**: the release has
 *    already landed, so a transport failure on `git push origin dev` must
 *    never discard the notification or the closures. It logs a loud `⚠️`
 *    warning naming the exact recovery command (`git push origin dev`) and
 *    leaves the exit code untouched. Exit code 5 is no longer emitted here
 *    (reserved — see skill/ship/SKILL.md).
 *
 * @param {object} opts - Tail options.
 * @param {string} opts.version - Released version (without a leading `v`).
 * @param {string|null} [opts.prUrl] - Release PR URL forwarded to the
 *   notifier (`null` on the recovery path).
 * @param {string} [opts.projectRoot] - Project root for the notifier.
 * @param {boolean} [opts.dryRun] - Dry-run: no close/cleanup mutations.
 * @param {object} [opts.provenance] - Provenance forwarded to
 *   `sendReleaseNotification`: `{ preRunTags }` on the normal path,
 *   `{ tagCreatedByThisRun: true }` on the recovery path.
 * @param {(name: string) => object|null} [opts.startStep] - Optional timing
 *   hook: the caller's step timer is registered for each tail step so the
 *   dev-sync outcome appears in its timing/summary report.
 * @returns {Promise<{
 *   version: string,
 *   verified: boolean,
 *   verification: { success: boolean, message: string },
 *   notified: boolean,
 *   close: object|null,
 *   cleanup: object|null,
 *   sync: { success: boolean, message: string }|null,
 * }>} The tail outcome. `sync` is `null` whenever the tail did not run.
 */
export async function runVerifiedPostReleaseTail({
  version,
  prUrl = null,
  projectRoot = resolveProjectRoot(),
  dryRun = false,
  provenance = {},
  startStep = null,
}) {
  // `startStep` is optional so the recovery entry point can call this helper
  // without the wrapper's timing instrumentation.
  const beginStep = (name) => (typeof startStep === 'function' ? startStep(name) : null);
  const endStep = (timer) => {
    if (timer) timer.stop();
  };

  // ── Verify the release merge (gating) ──────────────────────────────────
  const verifyTimer = beginStep('Step 8: verify release merge');
  const mergeVerification = verifyReleaseMerge(version);
  endStep(verifyTimer);
  if (!mergeVerification.success) {
    console.error(`\n⚠️  ${mergeVerification.message}`);
    return {
      version,
      verified: false,
      verification: mergeVerification,
      notified: false,
      close: null,
      cleanup: null,
      sync: null,
    };
  }

  // ── Discord notification (non-blocking) ────────────────────────────────
  // The provenance object is forwarded so the notifier can independently
  // refuse to announce a stale tag on the normal path (SA-0MV0QEI3Q0063KH3
  // AC5 defence in depth beneath the newly-created-tag gate) while the
  // recovery path supplies explicit `{ tagCreatedByThisRun: true }`.
  let notified = false;
  const notifyTimer = beginStep('Step 8.5: discord notification');
  try {
    const notifyResult = await sendReleaseNotification(
      { version, prUrl, projectRoot },
      provenance,
    );
    notified = Boolean(notifyResult && notifyResult.notified);
  } catch (err) {
    console.warn(`\n⚠ Discord notification step failed: ${err.message} (non-blocking).`);
  }
  endStep(notifyTimer);

  // ── Close work items shipped in this release (non-blocking) ────────────
  const closeTimer = beginStep('Step 9: close work items');
  const close = closeWorkItemsAfterRelease(version, { dryRun });
  if (!close.success && (close.errorCount > 0 || close.unclosedCount > 0)) {
    console.warn(`\n⚠ Non-critical: ${close.message}`);
  }
  endStep(closeTimer);

  // ── Post-release branch cleanup (non-blocking) ─────────────────────────
  // Prune merged local branches and stale remote branches after a successful
  // release. Failures are logged as warnings and never change the exit code.
  let cleanup = null;
  const cleanupTimer = beginStep('Step 10: post-release cleanup');
  try {
    cleanup = runPostReleaseCleanup({ dryRun });
    if (!cleanup.success) {
      console.warn(`\n⚠ Post-release cleanup failed: ${cleanup.message}`);
    }
  } catch (err) {
    console.warn(`\n⚠ Post-release cleanup threw an error: ${err.message}`);
  }
  endStep(cleanupTimer);

  // ── Sync dev with main (LAST, non-fatal) ───────────────────────────────
  // The release has landed; this is the only network-dependent step of the
  // tail and it must never suppress the verified work above. Transport-class
  // failures are retried with exponential backoff inside `syncDevWithMain()`
  // (SA-0MWXMTQ4Q001N0WJ); a failure that survives them warns loudly, names
  // the exact recovery command and leaves the exit code alone (exit code 5 is
  // reserved and no longer emitted). The attempt count is surfaced here so the
  // release log and its timing report say how much retrying happened.
  const syncTimer = beginStep('Step 11: sync dev with main');
  const sync = syncDevWithMain();
  if (!sync.success) {
    console.warn(`\n⚠️  ${sync.message}`);
    console.warn('The release itself landed; recover the dev sync with: git push origin dev');
  } else if (sync.attempts > 1) {
    console.log(`  dev sync needed ${sync.attempts} attempts (transport errors retried).`);
  }
  endStep(syncTimer);

  return {
    version,
    verified: true,
    verification: mergeVerification,
    notified,
    close,
    cleanup,
    sync,
  };
}

// ── CLI Entry Point ──────────────────────────────────────────────────────────

// Only run when executed directly, not when imported as a module
// Use realpathSync on both sides to handle symlinked install paths:
// import.meta.url resolves to the real path while process.argv[1]
// may retain the symlink path.
const isMainModule = process.argv[1] &&
  (realpathSync(fileURLToPath(import.meta.url)) === realpathSync(resolve(process.argv[1])));

if (isMainModule) {
  runRelease(process.argv.slice(2)).then((exitCode) => {
    process.exitCode = exitCode;
    process.exit(exitCode);
  });
}
