#!/usr/bin/env node

/**
 * doc-gate.js — release documentation gate (SA-0MXN5RUOQ001KYE1, parent
 * SA-0MXKAJC83003ZUAT).
 *
 * Runs inside the Code Freeze window after the final-validation sweep and
 * before the dev→main merge. For the release candidate set (the unchanged
 * `getCandidateItems()` query) it validates each item's shipped capability has
 * a documentation entry reachable from `README.md`, judged by the doc-review
 * skill's completeness stage, then hands the blocking gaps to the doc-review
 * editing pass before re-validating. A successful editing-pass commit is
 * pushed to `dev` (fast-forward, never force) so the release merge captures
 * it; any surviving `missing`/`partial` verdict blocks the release with exit
 * code 15.
 *
 * Every external boundary (worklog query/mutation, git, filesystem, doc-review
 * invoker, completeness assessor) is injectable so unit tests never touch a
 * live worklog, docs tree or repository.
 */

import { execFileSync } from 'node:child_process';
import { realpathSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { getCandidateItems } from '../check-audit-gate.js';

/** Exit code reserved for a blocking documentation-gate failure. */
export const DOC_GATE_EXIT_CODE = 15;

/** Author model used when neither an explicit model nor DOC_REVIEW_MODEL is set. */
export const DEFAULT_AUTHOR_MODEL = 'Local Proxy/author';

const VALID_VERDICTS = new Set([
  'documented',
  'missing',
  'partial',
  'not-applicable',
]);

// Resolve the doc-review script relative to this module so the gate consumes
// the skill without modifying it.
const MODULE_DIR = dirname(fileURLToPath(import.meta.url));
const SKILL_SHIP_DIR = resolve(MODULE_DIR, '..', '..');
const DOC_REVIEW_SCRIPTS_DIR = resolve(
  SKILL_SHIP_DIR, '..', 'doc-review', 'scripts',
);
const DOC_REVIEW_SCRIPT = resolve(DOC_REVIEW_SCRIPTS_DIR, 'doc_review.py');
// Shared identity-aware filing helper CLI (SA-0MYASQVO9009HJ5V): every
// release-review work-item filing goes through it so a repeated run resolves
// the existing item instead of creating a same-titled twin.
const FINDING_FILING_CLI = resolve(
  SKILL_SHIP_DIR, '..', 'shared', 'finding_filing.py',
);

/** Finding-identity code for the release documentation review item. */
export const RELEASE_REVIEW_CODE = 'DOC-REVIEW-RELEASE';
/** Repo-relative identity path for a whole-project release review. */
export const RELEASE_REVIEW_FILE = 'README.md';

/**
 * Error thrown when the editing pass attempts to mutate a work item's title,
 * description or acceptance criteria during a release.
 */
export class WorklogImmutabilityError extends Error {
  constructor(message) {
    super(message);
    this.name = 'WorklogImmutabilityError';
  }
}

/**
 * Resolve the author model for the editing pass.
 *
 * Precedence: explicit `--model` > `DOC_REVIEW_MODEL` env > default
 * (`Local Proxy/author`), matching the doc-review skill's contract.
 *
 * @param {object} [options]
 * @param {string|null} [options.model] - Explicit model override.
 * @param {NodeJS.ProcessEnv} [options.env] - Environment to read from.
 * @returns {string} Resolved author model.
 */
export function resolveAuthorModel({ model = null, env = process.env } = {}) {
  const explicit = typeof model === 'string' ? model.trim() : '';
  if (explicit) return explicit;
  const fromEnv = env && typeof env.DOC_REVIEW_MODEL === 'string'
    ? env.DOC_REVIEW_MODEL.trim()
    : '';
  if (fromEnv) return fromEnv;
  return DEFAULT_AUTHOR_MODEL;
}

/**
 * Classify one release item from its completeness evidence.
 *
 * `missing` and `partial` block the release. `not-applicable` must carry a
 * non-empty reason — an exempt item is recorded explicitly, never silently
 * skipped. Absent evidence fails closed as `missing`.
 *
 * @param {{id: string}} item - Release candidate item.
 * @param {object|null} evidence - Completeness evidence from the assessor.
 * @returns {{id: string, verdict: string, blocking: boolean,
 *   docFile: string|null, heading: string|null, anchor: string|null,
 *   reason: string}} Verdict row.
 */
export function classifyItemVerdict(item, evidence) {
  const id = item && item.id !== undefined ? item.id : null;

  if (!evidence || typeof evidence !== 'object' || evidence.verdict === undefined) {
    return {
      id,
      verdict: 'missing',
      blocking: true,
      docFile: null,
      heading: null,
      anchor: null,
      reason: 'no completeness evidence was produced; treated as missing',
    };
  }

  const { verdict } = evidence;
  if (!VALID_VERDICTS.has(verdict)) {
    throw new Error(
      `Invalid documentation verdict: ${String(verdict)} `
      + `(expected ${[...VALID_VERDICTS].join(', ')})`,
    );
  }

  const reason = typeof evidence.reason === 'string' ? evidence.reason : '';
  if (verdict === 'not-applicable' && reason.trim() === '') {
    throw new Error(
      'A not-applicable verdict requires a non-empty reason '
      + '(exempt items must never be silently skipped)',
    );
  }

  const blocking = verdict === 'missing' || verdict === 'partial';
  const defaultReason = verdict === 'missing'
    ? 'no documentation entry reachable from README.md'
    : '';

  return {
    id,
    verdict,
    blocking,
    docFile: evidence.docFile ?? evidence.doc_file ?? evidence.file ?? null,
    heading: evidence.heading ?? null,
    anchor: evidence.anchor ?? null,
    reason: reason || defaultReason,
  };
}

const FORBIDDEN_MUTATION_KEYS = ['title', 'description', 'acceptanceCriteria', 'acceptance_criteria'];

/**
 * Throw when any update payload touches a forbidden field (title, description or
 * acceptance criteria). Guards every worklog mutation the editing pass can
 * attempt during a release.
 *
 * @param {Array<object|string>} args - Arguments passed to the worklog boundary.
 * @throws {WorklogImmutabilityError} On any forbidden mutation attempt.
 */
function assertNoForbiddenMutation(args) {
  for (const arg of args) {
    if (!arg || typeof arg !== 'object') continue;
    for (const key of Object.keys(arg)) {
      if (FORBIDDEN_MUTATION_KEYS.includes(key) || /^acceptance/i.test(key)) {
        throw new WorklogImmutabilityError(
          'Refusing worklog immutability violation: release mode forbids '
          + `changing work-item title, description or acceptance criteria `
          + `(attempted key "${key}")`,
        );
      }
    }
  }
}

/**
 * Wrap a worklog boundary so release-mode reads, item creation and comments
 * pass through, while any title/description/acceptance-criteria mutation is
 * refused BEFORE it reaches the underlying worklog.
 *
 * @param {object} worklog - Worklog boundary.
 * @returns {object} Guarded worklog boundary.
 */
export function guardWorklogImmutability(worklog) {
  if (!worklog || typeof worklog !== 'object') return worklog;
  return {
    get: (...args) => worklog.get(...args),
    createItem: (...args) => worklog.createItem(...args),
    comment: (...args) => worklog.comment(...args),
    update: (...args) => {
      assertNoForbiddenMutation(args);
      return worklog.update(...args);
    },
    updateItem: (...args) => {
      assertNoForbiddenMutation(args);
      return worklog.updateItem(...args);
    },
  };
}

// ── Default boundaries ───────────────────────────────────────────────────────

/**
 * Run the `wl` CLI and return its raw stdout.
 *
 * @param {string[]} args - CLI arguments.
 * @returns {string} Captured stdout.
 */
function runWl(args) {
  return execFileSync('wl', args, {
    encoding: 'utf-8',
    stdio: ['pipe', 'pipe', 'pipe'],
    maxBuffer: 32 * 1024 * 1024,
  });
}

/**
 * Run an argv (without a shell) and return its raw stdout.
 *
 * @param {string[]} argv - Executable and arguments.
 * @returns {string} Captured stdout.
 */
function defaultRunCommand(argv) {
  return execFileSync(argv[0], argv.slice(1), {
    encoding: 'utf-8',
    stdio: ['pipe', 'pipe', 'pipe'],
    maxBuffer: 32 * 1024 * 1024,
  });
}

function parseStdoutJson(output) {
  const text = String(output || '').trim();
  if (!text) return {};
  // Some wl commands emit log lines before the JSON body; take from the first
  // opening brace to the final closing brace.
  const start = text.indexOf('{');
  const end = text.lastIndexOf('}');
  const body = start >= 0 && end > start ? text.slice(start, end + 1) : text;
  return JSON.parse(body);
}

/**
 * Build the argv for filing a release-scoped documentation review item.
 *
 * Filing goes through the shared identity-aware helper CLI
 * (`finding_filing.py`, SA-0MYASQVO9009HJ5V): it creates the item with its
 * durable identity (`--code`/`--file`, per project/scope) and, on a repeated
 * run for the same identity, reuses the existing item and appends an
 * occurrence comment instead of creating a same-titled duplicate. The title
 * is passed via `--title`; the helper takes no positional title.
 *
 * @param {object} [payload] - Item fields (title, code, file, issueType, message).
 * @returns {string[]} Executable argv for the helper CLI.
 */
export function buildWorklogCreateArgv(payload = {}) {
  const args = [
    'python3',
    FINDING_FILING_CLI,
    '--code', payload.code || RELEASE_REVIEW_CODE,
    '--file', payload.file || RELEASE_REVIEW_FILE,
    '--title', payload.title || 'Release documentation review',
  ];
  const issueType = payload.issueType ?? payload.issue_type ?? 'task';
  if (issueType) args.push('--issue-type', issueType);
  if (payload.message) args.push('--message', payload.message);
  args.push('--json');
  return args;
}

/**
 * Default worklog boundary backed by the `wl` CLI: reads (`get`), one
 * release-scoped item filing (`createItem`, through the shared helper CLI)
 * and comments (`comment`) — the only mutations the release gate permits.
 *
 * @param {object} [options]
 * @param {(argv: string[]) => string} [options.runCommand] - Command runner.
 * @returns {object} Worklog boundary.
 */
export function defaultWorklogBoundary({ runCommand = defaultRunCommand } = {}) {
  return {
    get(id) {
      const data = parseStdoutJson(runWl(['show', id, '--json']));
      const workItem = data.workItem || data;
      const acceptanceCriteria = data.acceptanceCriteria
        ?? data.criteria
        ?? workItem.acceptanceCriteria
        ?? [];
      return { ...workItem, acceptanceCriteria };
    },
    createItem(payload = {}) {
      const data = parseStdoutJson(runCommand(buildWorklogCreateArgv(payload)));
      const item = data.item || data.workItem || {};
      const itemId = data.item_id || item.id || data.id || '';
      return {
        ...item,
        id: itemId,
        created: Boolean(data.created),
        outcome: data.outcome ?? null,
      };
    },
    comment(id, text) {
      const data = parseStdoutJson(runWl([
        'comment', 'add', id, '--comment', String(text),
        '--author', 'doc-review', '--json',
      ]));
      return data.comment || data;
    },
    update(id, payload = {}) {
      return defaultWorklogUpdate(id, payload);
    },
    updateItem(id, payload = {}) {
      return defaultWorklogUpdate(id, payload);
    },
  };
}

/**
 * Default worklog update: maps each camelCase payload key to its `--kebab-case`
 * CLI flag and invokes `wl update`.
 *
 * @param {string} id - Work item id.
 * @param {object} [payload] - Field updates.
 * @returns {object} Parsed `wl update` response.
 */
function defaultWorklogUpdate(id, payload) {
  const args = ['update', id];
  for (const [key, value] of Object.entries(payload)) {
    const flag = `--${key.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`;
    args.push(flag, String(value));
  }
  args.push('--json');
  return parseStdoutJson(runWl(args));
}

function defaultGitBoundary(projectRoot) {
  const run = (args) => execFileSync('git', args, {
    cwd: projectRoot,
    encoding: 'utf-8',
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  return {
    commit({ message, files = [] }) {
      if (files.length > 0) run(['add', '--', ...files]);
      run(['commit', '-m', message]);
      const hash = run(['rev-parse', 'HEAD']).trim();
      return { hash, message, files };
    },
    pushToDev() {
      // Push the documentation commit to dev only, fast-forward (never a
      // force-push or history rewrite). The release merge script merges
      // `origin/dev`, so the doc commit must land there before the merge.
      run(['push', 'origin', 'HEAD:refs/heads/dev']);
      return { ref: 'refs/heads/dev' };
    },
  };
}

/**
 * Extract the item's Key Files paths (its code surface) from the description.
 *
 * @param {object} item - Work item with a `description`.
 * @returns {string[]} Paths from the `## Key Files` section.
 */
function extractKeyFiles(item) {
  const description = typeof item?.description === 'string' ? item.description : '';
  const match = description.match(/^##\s*Key Files\s*$([\s\S]*?)(?=^##\s|(?![\s\S]))/im);
  if (!match) return [];
  return match[1]
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.startsWith('- ') || line.startsWith('* '))
    .map((line) => line.replace(/^[-*]\s+/, '').replace(/`/g, '').trim())
    .map((line) => line.split(/\s+/)[0])
    .filter(Boolean);
}

/**
 * Map an item's Key Files paths to capability ids (`skill:<name>`,
 * `command:<name>`, `script:<name>`) so the completeness verdicts can be
 * matched by capability rather than by prose.
 *
 * @param {string[]} keyFiles - Paths from the `## Key Files` section.
 * @returns {Set<string>} Capability ids.
 */
function capabilityIdsForKeyFiles(keyFiles) {
  const ids = new Set();
  for (const file of keyFiles) {
    const skill = file.match(/^skill\/([^/]+)\//);
    if (skill) ids.add(`skill:${skill[1]}`);
    const command = file.match(/^command\/(?:.*\/)?([^/]+)\.md$/);
    if (command) ids.add(`command:${command[1]}`);
    const script = file.match(/^scripts\/([^/.]+)\.[a-z]+$/);
    if (script) ids.add(`script:${script[1]}`);
  }
  return ids;
}

/**
 * Lower-cased searchable text of a work item (title, description, impact,
 * acceptance criteria) used for capability word-matching. Deliberately never
 * includes the docs themselves.
 *
 * @param {object} item - Work item.
 * @returns {string} Haystack text.
 */
function itemHaystack(item) {
  const parts = [
    item?.title,
    item?.description,
    item?.impact,
    Array.isArray(item?.acceptanceCriteria) ? item.acceptanceCriteria.join(' ') : '',
  ];
  return parts.filter((p) => typeof p === 'string').join('\n').toLowerCase();
}

/**
 * Classify obviously exempt items (chore/dependency bumps, pure internal
 * refactor tasks) so they are recorded `not-applicable` with a reason rather
 * than blocking.
 *
 * @param {object} item - Work item.
 * @returns {string|null} Exemption reason, or `null` when not obviously exempt.
 */
function isObviouslyExempt(item) {
  const type = String(item?.issueType ?? '').toLowerCase();
  if (type === 'chore') {
    return 'chore item (dependency bump / maintenance) with no user-visible capability';
  }
  const title = String(item?.title ?? '').toLowerCase();
  if (type === 'task' && /\b(refactor|internal cleanup|dependency bump|chore)\b/.test(title)) {
    return 'pure internal refactor/maintenance task with no user-visible capability';
  }
  return null;
}

/** Maximum documentation link hops from `README.md` (doc-review layout rule). */
export const MAX_DOC_LINK_HOPS = 2;

/**
 * Extract an explicit `## Documentation` declaration from an item description.
 *
 * List entries are repo-relative documentation paths with an optional
 * `#anchor` (e.g. `- docs/Guide.md#section`). Absence of the section returns
 * `{ present: false, refs: [] }`; when present the declaration is
 * authoritative for the item's documentation evidence.
 *
 * @param {object} item - Work item carrying a `description`.
 * @returns {{present: boolean, refs: Array<{raw: string, path: string,
 *   anchor: string|null}>}} Parsed declaration.
 */
export function extractDocumentationRefs(item) {
  const description = typeof item?.description === 'string' ? item.description : '';
  const match = description.match(
    /^##\s*Documentation\s*$([\s\S]*?)(?=^##\s|(?![\s\S]))/im,
  );
  if (!match) return { present: false, refs: [] };
  const refs = match[1]
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.startsWith('- ') || line.startsWith('* '))
    .map((raw) => {
      const entry = raw.replace(/^[-*]\s+/, '').trim();
      // A backtick-quoted entry keeps paths with spaces intact; unquoted
      // entries fall back to the first whitespace-separated token.
      const quoted = entry.match(/^`([^`]+)`/);
      const token = quoted ? quoted[1].trim() : (entry.replace(/`/g, '').split(/\s+/)[0] || '');
      const [pathPart, ...anchorParts] = token.split('#');
      const path = pathPart.replace(/^\.\//, '').trim();
      const anchor = anchorParts.length
        ? anchorParts.join('#').trim().replace(/^#/, '').toLowerCase()
        : null;
      return { raw: entry, path, anchor: anchor || null };
    })
    .filter((ref) => ref.raw.length > 0);
  return { present: true, refs };
}

/**
 * Validate a declared documentation entry set against the doc-review link
 * graph (reachable documents with their headings and hop distance).
 *
 * @param {{present: boolean, refs: Array<object>}} declaration - Parsed declaration.
 * @param {Array<object>} nodes - Link-graph nodes (`path`, `hop`, `headings`).
 * @returns {object} Evidence in the assessor shape.
 */
export function assessDeclaredDocumentation(declaration, nodes) {
  if (!declaration || declaration.refs.length === 0) {
    return {
      verdict: 'missing',
      reason: 'empty ## Documentation section; list at least one reachable '
        + 'documentation path (e.g. - docs/Guide.md#section)',
    };
  }
  const nodeByPath = new Map((nodes || []).map((node) => [node.path, node]));
  const problems = [];
  const valid = [];
  for (const ref of declaration.refs) {
    if (!ref.path) {
      problems.push(`"${ref.raw}" is not a documentation path`);
      continue;
    }
    if (ref.path.startsWith('/') || ref.path.split('/').includes('..')) {
      problems.push(`"${ref.path}" must be a repo-relative path without ".."`);
      continue;
    }
    const node = nodeByPath.get(ref.path);
    if (!node) {
      problems.push(`${ref.path} is not reachable from README.md`);
      continue;
    }
    const hop = Number.isInteger(node.hop) ? node.hop : null;
    if (hop === null || hop > MAX_DOC_LINK_HOPS) {
      problems.push(
        `${ref.path} is ${hop === null ? 'an unknown number of' : hop} link hops `
        + `from README.md (max ${MAX_DOC_LINK_HOPS})`,
      );
      continue;
    }
    const headings = Array.isArray(node.headings) ? node.headings : [];
    let heading = null;
    if (ref.anchor) {
      heading = headings.find(
        (h) => String(h.anchor || '').toLowerCase() === ref.anchor,
      ) || null;
      if (!heading) {
        problems.push(`${ref.path}#${ref.anchor} has no matching heading anchor`);
        continue;
      }
    } else {
      heading = headings.length ? headings[0] : null;
    }
    valid.push({
      path: ref.path,
      heading: heading ? heading.text : null,
      anchor: heading ? (heading.anchor || null) : null,
    });
  }
  if (problems.length > 0) {
    return {
      verdict: 'missing',
      reason: `declared documentation entry invalid: ${problems.join('; ')}`,
    };
  }
  const first = valid[0];
  return {
    verdict: 'documented',
    docFile: first.path,
    heading: first.heading,
    anchor: first.anchor,
    reason: 'declared documentation entry reachable from README.md '
      + `(${valid.map((entry) => entry.path).join(', ')})`,
  };
}

/**
 * Run the doc-review skill's completeness stage in report-only mode and return
 * its capability verdicts plus the reachable link-graph nodes (used to
 * validate declared `## Documentation` entries). Read-only: never mutates the
 * repo or the worklog.
 *
 * @param {string} projectRoot - Project root directory.
 * @returns {{verdicts: Array<object>, nodes: Array<object>}} Completeness evidence.
 */
function loadCompletenessReport(projectRoot) {
  const output = execFileSync('python3', [
    DOC_REVIEW_SCRIPT,
    '--root', projectRoot,
    '--report-only',
    '--stages', 'completeness',
    '--json',
  ], {
    encoding: 'utf-8',
    stdio: ['pipe', 'pipe', 'pipe'],
    maxBuffer: 64 * 1024 * 1024,
  });
  const report = parseStdoutJson(output);
  return {
    verdicts: report?.completeness?.verdicts ?? [],
    nodes: report?.link_graph?.nodes ?? [],
  };
}

/**
 * Normalise a completeness verdict and its evidence into the assessor's
 * `{ verdict, docFile, heading, anchor, reason }` evidence shape.
 *
 * @param {object} verdict - Completeness verdict from the doc-review stage.
 * @returns {object} Normalised evidence.
 */
function normalizeEvidence(verdict) {
  const ev = verdict && typeof verdict.evidence === 'object' && verdict.evidence
    ? verdict.evidence
    : {};
  return {
    verdict: verdict.verdict,
    docFile: ev.file ?? null,
    heading: ev.heading ?? null,
    anchor: ev.anchor ?? null,
    reason: verdict.reason ?? '',
  };
}

/**
 * Default completeness assessor: consumes the doc-review completeness stage
 * (cached per gate run) and maps the item's shipped surface (Key Files and
 * title/description/ACs, never the docs) onto the matching capability
 * verdicts.
 */
function defaultAssessCompleteness(
  item,
  { projectRoot, cache, loadReport = loadCompletenessReport },
) {
  // An explicit `## Documentation` declaration is authoritative: it is
  // validated against the link graph and an invalid declaration blocks even
  // when the item's prose incidentally matches a documented capability name.
  const declaration = extractDocumentationRefs(item);
  if (declaration.present) {
    if (cache && !cache.report) cache.report = loadReport(projectRoot);
    return assessDeclaredDocumentation(declaration, cache?.report?.nodes ?? []);
  }

  const keyFiles = extractKeyFiles(item);
  const capIds = capabilityIdsForKeyFiles(keyFiles);
  const haystack = itemHaystack(item);

  if (cache && !cache.report) {
    cache.report = loadReport(projectRoot);
  }
  const verdicts = cache?.report?.verdicts ?? [];

  const wordMatch = (name) => {
    const lower = String(name || '').toLowerCase();
    if (lower.length < 3) return false;
    return new RegExp(`\\b${lower.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\b`).test(haystack);
  };
  const matched = verdicts.filter((v) => (
    capIds.has(v.id)
    || wordMatch(v.name)
    || (v.source && keyFiles.includes(v.source))
  ));

  if (matched.length === 0) {
    const exemptReason = isObviouslyExempt(item);
    if (exemptReason) return { verdict: 'not-applicable', reason: exemptReason };
    return {
      verdict: 'missing',
      reason: 'no documentation reachable from README.md matches this item\'s '
        + 'shipped capability surface'
        + (keyFiles.length ? ` (Key Files: ${keyFiles.join(', ')})` : ''),
    };
  }

  if (matched.every((v) => v.verdict === 'not-applicable')) {
    const first = matched[0];
    return { verdict: 'not-applicable', reason: first.reason || 'explicitly exempt' };
  }
  if (matched.every((v) => v.verdict === 'documented')) {
    return normalizeEvidence(matched[0]);
  }
  const blockingHit = matched.find((v) => v.verdict === 'missing')
    || matched.find((v) => v.verdict === 'partial');
  if (blockingHit) {
    if (matched.length === 1) return normalizeEvidence(blockingHit);
    const reason = matched
      .map((v) => `${v.name}: ${v.verdict}${v.reason ? ` (${v.reason})` : ''}`)
      .join('; ');
    return { ...normalizeEvidence(blockingHit), reason };
  }
  return normalizeEvidence(matched[0]);
}

/**
 * Default doc-review editing-pass invoker: runs the doc-review skill in
 * `--release` mode (its single release-authorised exception) and returns the
 * report's change/commit/work-item fields.
 */
function defaultRunDocReview({ projectRoot, model, env = process.env }) {
  let stdout;
  try {
    stdout = execFileSync('python3', [
      DOC_REVIEW_SCRIPT,
      '--release',
      '--json',
      '--root', projectRoot,
      ...(model ? ['--model', model] : []),
    ], {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
      maxBuffer: 64 * 1024 * 1024,
      env,
    });
  } catch (err) {
    const detail = [err.stderr, err.stdout]
      .filter(Boolean)
      .map((s) => String(s).trim())
      .filter(Boolean)
      .join('\n');
    throw new Error(
      `Documentation review pass failed${detail ? `: ${detail}` : `: ${err.message}`}`,
    );
  }
  const report = parseStdoutJson(stdout);
  return {
    changed: Boolean(report.changed),
    changed_files: report.changed_files ?? [],
    commit: report.commit ?? null,
    work_item: report.work_item ?? null,
  };
}

// ── Pre-Code-Freeze author-path self-check ──────────────────────────────────

/**
 * Default `--help` probe for the filing path check: the shared helper CLI.
 *
 * @returns {string} Captured help output.
 */
function defaultRunWlHelp() {
  try {
    return execFileSync('python3', [FINDING_FILING_CLI, '--help'], {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
    });
  } catch (err) {
    const output = [err.stdout, err.stderr]
      .filter(Boolean)
      .map((chunk) => String(chunk).trim())
      .filter(Boolean)
      .join('\n');
    if (output) return output;
    throw err;
  }
}

const FILING_VALUE_FLAGS = new Set([
  '--code', '--file', '--title', '--issue-type', '--message',
  '--severity', '--source', '--run-id', '--line', '--repo-root',
  '--worklog-dir',
]);
const FILING_BOOLEAN_FLAGS = new Set(['--json']);

/**
 * Validate the work-item filing path used by the doc-review editing pass: the
 * argv built by {@link buildWorklogCreateArgv} must invoke the shared
 * identity-aware helper CLI (`finding_filing.py`) with `--code`, `--file` and
 * `--title` flags (never a positional title), and the installed helper must
 * advertise those flags. Read-only (`--help` probe only).
 *
 * @param {object} [options]
 * @param {(payload?: object) => string[]} [options.buildCreateArgv]
 * @param {() => string} [options.runWlHelp] - Helper CLI help probe.
 * @returns {{id: string, ok: boolean, detail: string}} Check result.
 */
export function checkWlCreatePath({
  buildCreateArgv = buildWorklogCreateArgv,
  runWlHelp = defaultRunWlHelp,
} = {}) {
  const problems = [];
  let argv = [];
  try {
    argv = buildCreateArgv({
      title: 'Release documentation review',
      issueType: 'task',
      priority: 'medium',
    });
  } catch (err) {
    problems.push(`could not build filing argv: ${err.message}`);
  }
  const scriptIndex = Array.isArray(argv)
    ? argv.findIndex((token) => String(token).endsWith('finding_filing.py'))
    : -1;
  if (scriptIndex < 0) {
    problems.push(
      'work-item filing argv must invoke the shared finding_filing.py helper CLI '
      + 'with --code/--file/--title flags',
    );
  } else {
    const optionArgs = argv.slice(scriptIndex + 1);
    const seen = new Set();
    for (let i = 0; i < optionArgs.length; i += 1) {
      const token = optionArgs[i];
      if (FILING_VALUE_FLAGS.has(token)) {
        const value = optionArgs[i + 1];
        if (value === undefined || String(value).startsWith('--')) {
          problems.push(`missing value for ${token}`);
        } else {
          seen.add(token);
          i += 1;
        }
      } else if (FILING_BOOLEAN_FLAGS.has(token)) {
        // Boolean flag; takes no value.
      } else if (String(token).startsWith('-')) {
        problems.push(`unexpected option "${token}"`);
      } else {
        problems.push(`unexpected positional argument "${token}"`);
      }
    }
    if (!seen.has('--code')) problems.push('missing --code identity flag');
    if (!seen.has('--file')) problems.push('missing --file identity flag');
    if (!seen.has('--title')) {
      problems.push(
        'title must be passed via --title <title> (never a positional argument)',
      );
    }
  }
  try {
    const help = String(runWlHelp() || '');
    if (!/--title\b/.test(help)) {
      problems.push('filing helper --help does not advertise --title');
    }
    if (!/--code\b/.test(help) || !/--file\b/.test(help)) {
      problems.push('filing helper --help does not advertise --code/--file');
    }
  } catch (err) {
    problems.push(`filing helper --help failed: ${err.message}`);
  }
  return {
    id: 'wl-create',
    ok: problems.length === 0,
    detail: problems.length
      ? problems.join('; ')
      : 'filing argv invokes the finding_filing.py helper CLI with --code/--file/--title and the helper advertises them',
  };
}

// Exercises the production doc-review author parser and author-model config
// resolution (no network call, no mutation). Kept as a script string so the
// check consumes the doc-review skill's real code instead of a duplicate.
const AUTHOR_PATH_PROBE = [
  'import json, os, sys, urllib.parse',
  'sys.path.insert(0, sys.argv[1])',
  'import doc_review, llm_author',
  'payload = {"edits": [{"file": "README.md", "old_text": "a", "new_text": "b"}]}',
  'body = json.dumps(payload)',
  'samples = {',
  '    "plain": body,',
  '    "fenced": "```json\\n" + body + "\\n```",',
  '    "prose": "Here is the edit:\\n" + body,',
  '}',
  'problems = []',
  'for name, raw in samples.items():',
  '    try:',
  '        parsed = doc_review._extract_edit_json(raw)',
  '        edits = parsed.get("edits") if isinstance(parsed, dict) else None',
  '        if not isinstance(edits, list) or not edits or not isinstance(edits[0], dict):',
  '            problems.append(name + ": parsed payload lacks an edits list")',
  '    except Exception as exc:',
  '        problems.append(name + ": " + type(exc).__name__ + ": " + str(exc))',
  'resolved = llm_author.resolve_model(None, dict(os.environ))',
  'if not str(resolved.get("model") or "").strip():',
  '    problems.append("author model did not resolve")',
  'timeout = llm_author.resolve_timeout(dict(os.environ))',
  'if not isinstance(timeout, (int, float)) or timeout <= 0:',
  '    problems.append("author timeout is invalid: " + repr(timeout))',
  'base_url = llm_author.resolve_base_url(dict(os.environ))',
  'parsed_url = urllib.parse.urlparse(str(base_url))',
  'if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:',
  '    problems.append("author base URL is invalid: " + repr(base_url))',
  'print(json.dumps({',
  '    "ok": not problems,',
  '    "problems": problems,',
  '    "model": resolved.get("model"),',
  '    "timeout": timeout,',
  '}))',
].join('\n');

/**
 * Default author-path probe: runs the production doc-review author payload
 * parser against plain, markdown-fenced and prose-wrapped JSON, and validates
 * the resolved author model, timeout and base URL. Read-only, no LLM call.
 *
 * @param {object} [options]
 * @param {NodeJS.ProcessEnv} [options.env]
 * @returns {{ok: boolean, detail: string}} Check outcome.
 */
export function defaultAuthorPathCheck({ env = process.env } = {}) {
  let stdout;
  try {
    stdout = execFileSync('python3', ['-c', AUTHOR_PATH_PROBE, DOC_REVIEW_SCRIPTS_DIR], {
      encoding: 'utf-8',
      stdio: ['pipe', 'pipe', 'pipe'],
      env,
      maxBuffer: 1024 * 1024,
    });
  } catch (err) {
    const detail = [err.stderr, err.stdout]
      .filter(Boolean)
      .map((chunk) => String(chunk).trim())
      .filter(Boolean)
      .join('\n');
    return {
      ok: false,
      detail: `author-path probe failed${detail ? `: ${detail}` : `: ${err.message}`}`,
    };
  }
  let payload;
  try {
    payload = parseStdoutJson(stdout);
  } catch (err) {
    return { ok: false, detail: `author-path probe returned non-JSON: ${err.message}` };
  }
  if (payload.ok) {
    return {
      ok: true,
      detail: 'author payload parser accepts plain/fenced/prose JSON '
        + `(model ${payload.model}, timeout ${payload.timeout}s)`,
    };
  }
  const problems = Array.isArray(payload.problems) && payload.problems.length
    ? payload.problems
    : ['author-path probe failed'];
  return { ok: false, detail: problems.join('; ') };
}

function defaultRunGit(projectRoot) {
  return (args) => execFileSync('git', args, {
    cwd: projectRoot,
    encoding: 'utf-8',
    stdio: ['pipe', 'pipe', 'pipe'],
    // Never block on an interactive credential prompt in a preflight probe.
    env: { ...process.env, GIT_TERMINAL_PROMPT: '0' },
  });
}

/**
 * Validate the commit/push preconditions of the doc-gate release path: the
 * checkout is a git work tree on `dev`, a commit identity is configured and a
 * non-mutating `git push --dry-run` to `origin dev` succeeds.
 *
 * @param {object} [options]
 * @param {string} [options.projectRoot]
 * @param {(args: string[]) => string} [options.runGit]
 * @returns {{id: string, ok: boolean, detail: string}} Check result.
 */
export function checkCommitPermissions({
  projectRoot = process.cwd(),
  runGit = defaultRunGit(projectRoot),
} = {}) {
  const problems = [];
  const attempt = (args) => {
    try {
      return { ok: true, stdout: String(runGit(args) || '') };
    } catch (err) {
      const stderr = [err.stderr, err.stdout]
        .filter(Boolean)
        .map((chunk) => String(chunk).trim())
        .filter(Boolean)
        .join(' ');
      return { ok: false, error: stderr || err.message || 'git failed' };
    }
  };

  const inside = attempt(['rev-parse', '--is-inside-work-tree']);
  if (!inside.ok) problems.push(`not a git work tree: ${inside.error}`);
  else if (inside.stdout.trim() !== 'true') problems.push('not inside a git work tree');

  const branch = attempt(['rev-parse', '--abbrev-ref', 'HEAD']);
  if (!branch.ok) problems.push(`could not read current branch: ${branch.error}`);
  else if (branch.stdout.trim() !== 'dev') {
    problems.push(
      `main checkout is on "${branch.stdout.trim()}", expected "dev" `
      + '(the doc gate commits and pushes to dev)',
    );
  }

  for (const key of ['user.name', 'user.email']) {
    const config = attempt(['config', key]);
    if (!config.ok || !config.stdout.trim()) {
      problems.push(`git ${key} is not configured (the doc commit would fail)`);
    }
  }

  const push = attempt(['push', '--dry-run', 'origin', 'HEAD:refs/heads/dev']);
  if (!push.ok) {
    problems.push(`push permission probe to origin dev failed: ${push.error}`);
  }

  return {
    id: 'commit-permissions',
    ok: problems.length === 0,
    detail: problems.length
      ? problems.join('; ')
      : 'main checkout on dev, git identity configured, push permission to origin dev verified (dry-run)',
  };
}

/**
 * Pre-Code-Freeze self-check of the doc-gate author path (AC2): validates the
 * `wl create` argv/CLI, the author model's JSON payload parsing and config,
 * and the commit/push permissions the release doc commit needs. Read-only:
 * every check is a `--help`/config/dry-run probe, never a mutation.
 *
 * @param {object} [options]
 * @param {string} [options.projectRoot]
 * @param {NodeJS.ProcessEnv} [options.env]
 * @param {() => string} [options.runWlHelp]
 * @param {(opts?: object) => {ok: boolean, detail: string}} [options.runAuthorCheck]
 * @param {(args: string[]) => string} [options.runGit]
 * @param {(payload?: object) => string[]} [options.buildCreateArgv]
 * @returns {{ok: boolean, checks: Array<{id: string, ok: boolean, detail: string}>}}
 */
export function runDocGateSelfCheck(options = {}) {
  const {
    projectRoot = process.cwd(),
    env = process.env,
    runWlHelp = defaultRunWlHelp,
    runAuthorCheck = ({ env: checkEnv } = {}) => defaultAuthorPathCheck({ env: checkEnv }),
    runGit = defaultRunGit(projectRoot),
    buildCreateArgv = buildWorklogCreateArgv,
  } = options;

  const checks = [];
  checks.push(checkWlCreatePath({ buildCreateArgv, runWlHelp }));

  try {
    const author = runAuthorCheck({ env });
    checks.push({
      id: 'author-json',
      ok: Boolean(author && author.ok),
      detail: author && author.detail
        ? author.detail
        : (author && author.ok ? 'author payload parser OK' : 'author payload parser failed'),
    });
  } catch (err) {
    checks.push({ id: 'author-json', ok: false, detail: err.message });
  }

  checks.push(checkCommitPermissions({ projectRoot, runGit }));
  return { ok: checks.every((check) => check.ok), checks };
}

/**
 * Run the release documentation gate.
 *
 * @param {object} [options]
 * @param {string|null} [options.version] - Release version (for the editing pass).
 * @param {string} [options.projectRoot] - Project root directory.
 * @param {() => Array<object>} [options.getCandidateItemsFn] - Candidate query.
 * @param {(item: object) => object|Promise<object>} [options.assessCompleteness] - Per-item assessor.
 * @param {(args: object) => object|Promise<object>} [options.runDocReview] - Editing-pass invoker.
 * @param {object} [options.worklog] - Worklog boundary.
 * @param {object} [options.git] - Git boundary.
 * @param {string|null} [options.model] - Author model override.
 * @param {NodeJS.ProcessEnv} [options.env] - Environment.
 * @param {boolean} [options.skipDocReview] - Emergency-only bypass.
 * @param {boolean} [options.dryRun] - Read-only pre-release dry-run: assess
 *   completeness and run the author-path self-check, never invoke the editing
 *   pass and never commit/push/create a work item.
 * @param {(opts?: object) => object} [options.runSelfCheck] - Self-check
 *   boundary (used in `dryRun`; defaults to {@link runDocGateSelfCheck}).
 * @param {object} [options.selfCheckArgs] - Extra arguments forwarded to the
 *   self-check boundary.
 * @param {(message: string) => void} [options.logWarning] - Warning sink.
 * @returns {Promise<object>} Gate result: `ok`, `exitCode`, `verdicts`,
 *   `hasBlockingItems`, `changed`, `changedFiles`, `commitHash`, `workItemId`,
 *   `pushed` and (under `dryRun`) `dryRun`, `wouldAuthor`, `selfCheck` (plus
 *   `error`/`message` on failure, `skipped`/`warning` on the `--skip-doc-review`
 *   bypass).
 */
export async function runDocGate(options = {}) {
  const {
    version = null,
    projectRoot = process.cwd(),
    getCandidateItemsFn = getCandidateItems,
    assessCompleteness,
    loadCompletenessReportFn = loadCompletenessReport,
    runDocReview,
    worklog = defaultWorklogBoundary(),
    git = defaultGitBoundary(projectRoot),
    model = null,
    env = process.env,
    skipDocReview = false,
    dryRun = false,
    runSelfCheck = runDocGateSelfCheck,
    selfCheckArgs = {},
    logWarning = (message) => console.warn(message),
  } = options;

  const failure = (extra) => ({
    ok: false,
    exitCode: DOC_GATE_EXIT_CODE,
    verdicts: [],
    hasBlockingItems: true,
    changed: false,
    changedFiles: [],
    commitHash: null,
    workItemId: null,
    ...extra,
  });

  if (skipDocReview) {
    const warning = '⚠️  WARNING: --skip-doc-review is an emergency-only escape; '
      + 'the release documentation gate (per-item validation and the doc-review '
      + 'editing pass) is bypassed.';
    logWarning(warning);
    return {
      ok: true,
      exitCode: 0,
      verdicts: [],
      hasBlockingItems: false,
      changed: false,
      changedFiles: [],
      commitHash: null,
      workItemId: null,
      skipped: true,
      warning,
      message: warning,
    };
  }

  const resolvedModel = resolveAuthorModel({ model, env });
  const guardedWorklog = guardWorklogImmutability(worklog);
  const cache = { report: null };
  const assess = assessCompleteness
    ?? ((item) => defaultAssessCompleteness(item, {
      projectRoot,
      cache,
      loadReport: loadCompletenessReportFn,
    }));
  const invokeDocReview = runDocReview ?? ((args) => defaultRunDocReview(args));

  try {
    let rawItems;
    try {
      rawItems = getCandidateItemsFn() || [];
    } catch (err) {
      return failure({
        error: err.message,
        message: `Documentation gate failed: could not query release candidates: ${err.message}`,
      });
    }

    const items = [];
    for (const raw of rawItems) {
      let item = raw;
      if (item && item.description === undefined && guardedWorklog
        && typeof guardedWorklog.get === 'function') {
        try {
          const detail = guardedWorklog.get(item.id);
          if (detail && typeof detail === 'object') {
            item = { ...item, ...detail, id: item.id };
          }
        } catch {
          // Keep the projected item; assessment fails closed without detail.
        }
      }
      items.push(item);
    }

    const initialVerdicts = [];
    for (const item of items) {
      const evidence = await assess(item);
      initialVerdicts.push(classifyItemVerdict(item, evidence));
    }

    const gaps = initialVerdicts.filter((v) => v.blocking);
    let changed = false;
    let changedFiles = [];
    let commitHash = null;
    let workItemId = null;
    let selfCheck = null;

    if (dryRun) {
      // Dry-run is strictly read-only: never invoke the editing pass (it
      // creates a work item, commits docs and pushes to dev) and validate the
      // author path with the read-only self-check instead.
      selfCheck = typeof runSelfCheck === 'function'
        ? runSelfCheck({ projectRoot, env, ...selfCheckArgs })
        : null;
    } else if (gaps.length > 0) {
      const reviewResult = await invokeDocReview({
        version,
        gaps,
        model: resolvedModel,
        env,
        worklog: guardedWorklog,
        git,
        projectRoot,
      }) || {};
      changed = Boolean(reviewResult.changed);
      changedFiles = reviewResult.changed_files ?? [];
      commitHash = reviewResult.commit?.hash ?? null;
      workItemId = reviewResult.work_item?.id ?? null;
      // Docs may have changed: re-read completeness evidence before re-validating.
      cache.report = null;
    }

    let finalVerdicts = initialVerdicts;
    if (!dryRun) {
      finalVerdicts = [];
      for (let i = 0; i < items.length; i += 1) {
        const item = items[i];
        const initial = initialVerdicts[i];
        if (!initial.blocking) {
          finalVerdicts.push(initial);
          continue;
        }
        const evidence = await assess(item);
        finalVerdicts.push(classifyItemVerdict(item, evidence));
      }
    }

    const blockingVerdicts = finalVerdicts.filter((v) => v.blocking);
    if (blockingVerdicts.length > 0) {
      const detail = blockingVerdicts
        .map((v) => `${v.id}: ${v.verdict}${v.reason ? ` — ${v.reason}` : ''}`)
        .join('; ');
      return {
        ok: false,
        exitCode: DOC_GATE_EXIT_CODE,
        verdicts: finalVerdicts,
        hasBlockingItems: true,
        changed,
        changedFiles,
        commitHash,
        workItemId,
        pushed: false,
        ...(dryRun ? { dryRun: true, wouldAuthor: true, selfCheck } : {}),
        error: detail,
        message: dryRun
          ? 'Documentation gate (dry-run): blocking documentation gaps would be sent '
            + 'to the doc-review authoring pass (editing pass skipped; live worklog, '
            + 'checkout and branches untouched).'
          : 'Documentation gate failed: per-item documentation validation is not satisfied.',
      };
    }

    if (dryRun && selfCheck && selfCheck.ok === false) {
      const failedChecks = (selfCheck.checks || [])
        .filter((check) => !check.ok)
        .map((check) => `${check.id}: ${check.detail}`)
        .join('; ') || 'self-check failed';
      return {
        ok: false,
        exitCode: DOC_GATE_EXIT_CODE,
        verdicts: finalVerdicts,
        hasBlockingItems: false,
        changed: false,
        changedFiles: [],
        commitHash: null,
        workItemId: null,
        pushed: false,
        dryRun: true,
        wouldAuthor: false,
        selfCheck,
        error: failedChecks,
        message: `Documentation gate (dry-run) author-path self-check failed: ${failedChecks}`,
      };
    }

    let pushed = false;
    if (changed && commitHash) {
      if (!git || typeof git.pushToDev !== 'function') {
        throw new Error(
          'Documentation commit was created but the git boundary cannot push it to dev',
        );
      }
      git.pushToDev(commitHash);
      pushed = true;
    }

    return {
      ok: true,
      exitCode: 0,
      verdicts: finalVerdicts,
      hasBlockingItems: false,
      changed,
      changedFiles,
      commitHash,
      workItemId,
      pushed,
      ...(dryRun ? { dryRun: true, wouldAuthor: gaps.length > 0, selfCheck } : {}),
    };
  } catch (err) {
    return failure({
      error: err.message,
      message: `Documentation gate failed: ${err.message}`,
    });
  }
}

// ── CLI Entry Point (pre-Code-Freeze author-path self-check) ────────────────

function printSelfCheckUsage() {
  console.error(
    'Usage: node doc-gate.js --self-check [--json] [--root <path>]\n\n'
    + 'Read-only pre-Code-Freeze validation of the doc-gate author path: the\n'
    + '`wl create` argv/CLI, the doc-review author JSON parser and config, and\n'
    + 'the commit/push permissions the release documentation commit needs.\n\n'
    + 'Exit codes: 0 all checks pass, 1 a check failed, 2 invalid usage.',
  );
}

function runSelfCheckCli(argv) {
  const args = Array.isArray(argv) ? argv : [];
  if (args.includes('--help') || args.includes('-h')) {
    console.log(
      'Usage: node doc-gate.js --self-check [--json] [--root <path>]',
    );
    return 0;
  }
  if (!args.includes('--self-check')) {
    printSelfCheckUsage();
    return 2;
  }
  const rootIndex = args.indexOf('--root');
  const projectRoot = rootIndex >= 0 && args[rootIndex + 1]
    ? resolve(args[rootIndex + 1])
    : process.cwd();
  const result = runDocGateSelfCheck({ projectRoot });
  if (args.includes('--json')) {
    process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
  } else {
    const lines = ['Documentation gate author-path self-check (read-only):'];
    for (const check of result.checks) {
      lines.push(`  [${check.ok ? 'PASS' : 'FAIL'}] ${check.id} — ${check.detail}`);
    }
    lines.push(result.ok
      ? 'Self-check passed.'
      : 'Self-check failed — fix the doc-gate author path before Code Freeze.');
    process.stdout.write(`${lines.join('\n')}\n`);
  }
  return result.ok ? 0 : 1;
}

const isMainModule = process.argv[1]
  && realpathSync(fileURLToPath(import.meta.url)) === realpathSync(resolve(process.argv[1]));

if (isMainModule) {
  process.exitCode = runSelfCheckCli(process.argv.slice(2));
}
