#!/usr/bin/env node

/**
 * generate-changelog.js — CHANGELOG.md generator for the ship release process.
 *
 * Queries Worklog for all completed / in_review work items, filters to
 * parent-level items, categorizes them by issue_type with an LLM review
 * pass, generates player-focused descriptions via an LLM prompt, and
 * updates / creates CHANGELOG.md in the repository root.
 *
 * Usage:
 *   node generate-changelog.js <version>
 *
 * Options:
 *   <version>   Semantic version string (e.g. "0.2.0") for the new release
 *
 * Example:
 *   node generate-changelog.js 0.2.0
 *
 * Exit codes:
 *   0  Success (new section prepended to CHANGELOG.md)
 *   1  Error
 */

import { readFileSync, writeFileSync, existsSync, realpathSync } from 'node:fs';
import { resolve } from 'node:path';
import { execSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

// Shared LLM caller, extracted so discord-notify.js can reuse it without
// importing this module (which runs `git rev-parse` at import time)
// (SA-0MUVV6DK0002ISW4).
import { callLlm } from '../llm.js';
// CTA resolver — reuse the same three-layer precedence as discord-notify.js.
import { resolveCta } from '../discord-notify.js';

// ── Resolve repo root ──────────────────────────────────────────────────────
const REPO_ROOT = execSync('git rev-parse --show-toplevel', { encoding: 'utf-8' }).trim();
const CHANGELOG_PATH = resolve(REPO_ROOT, 'CHANGELOG.md');

// ── Worklog helpers ────────────────────────────────────────────────────────

/**
 * Explicit `maxBuffer` for the bulk `wl list` projection (64 MB).
 *
 * The projection is skinny (see `getCompletedOrInReviewItems`), but the
 * buffer must still comfortably hold the projected JSON for a very large
 * in_review backlog. Left at Node's default (1 MB) an oversized projection
 * trips `ENOBUFS`; the historical bug then swallowed the error and emitted an
 * empty changelog section (SA-0MWE4BT63005N8OE AC1).
 */
export const WL_QUERY_MAX_BUFFER = 64 * 1024 * 1024;

/**
 * Explicit `maxBuffer` for a single-item `wl show` description fetch (1 MB).
 * A single work item description is never legitimately larger than this, and
 * keeping it small bounds the lazy-fetch path independently of the bulk query
 * (SA-0MWE4BT63005N8OE AC2 constraint).
 */
export const DESCRIPTION_FETCH_MAX_BUFFER = 1024 * 1024;

/**
 * Render an execSync error as `CODE: message` for an actionable warning.
 *
 * @param {unknown} err
 * @returns {string}
 */
function describeExecError(err) {
  if (!err) return String(err);
  const code = err.code ? `${err.code}: ` : '';
  return `${code}${err.message || String(err)}`;
}

/**
 * Fetch all work items that should appear in the changelog:
 * those with stage=in_review (status=completed — the release candidate
 * set per the stage/status model).
 *
 * A single `--stage in_review` query replaces the previous union
 * (SA-0MSPPHTYA002212R): the old `--status completed` arm contributed only
 * stage=done items, which are already released and already appear in prior
 * changelog sections (a correctness bug — previously released items were
 * re-listed). The output is piped through `jq` so only the needed field
 * projection enters execSync's buffer — the full `wl list --json` output
 * for a large worklog can exceed the default 1 MB buffer (ENOBUFS), while
 * the OS pipe between `wl` and `jq` is unbounded. The command is
 * invoked via `bash -c` (not plain /bin/sh) because `set -o pipefail`
 * is a bash-ism not supported by dash — see LP-0MSQ0NTMO00577UJ.
 * `set -o pipefail` ensures a `wl` failure still surfaces as an execSync
 * error so the warning path below fires.
 *
 * The projection is deliberately **skinny**: `description` is omitted and
 * fetched lazily (via `enrichWithDescriptions`) for the small subset of
 * parent items that survive `getParentsOnly`. This bounds the projected
 * output regardless of backlog size, so a huge in_review set can never
 * overflow the buffer (SA-0MWE4BT63005N8OE AC2). `maxBuffer` is still set
 * explicitly as a safety net (AC1).
 *
 * @returns {Array<{id:string, title:string, issueType:string, parentId?:string|null}>}
 */
export function getCompletedOrInReviewItems() {
  try {
    // Single query (stage=in_review implies status=completed), piped through
    // jq so only {id, title, issueType, parentId} enters the buffer. parentId
    // is needed to filter parent-only work items for the changelog.
    const output = execSync(
      `bash -c 'set -o pipefail; wl list --stage in_review --json ` +
      `| jq -c \"[.workItems[] | {id, title, issueType, parentId}]\"'`,
      { encoding: 'utf-8', maxBuffer: WL_QUERY_MAX_BUFFER, stdio: ['pipe', 'pipe', 'pipe'] },
    );
    return JSON.parse(output) || [];
  } catch (err) {
    // Surface the real failure (e.g. ENOBUFS, wl missing, jq error) instead
    // of a misleading "wl not available?" warning (SA-0MWE4BT63005N8OE AC3).
    console.error(
      `Warning: could not query in_review work items: ${describeExecError(err)}`,
    );
    return [];
  }
}

// ── Parent-only filtering ──────────────────────────────────────────────────

/**
 * Filter work items to only parent items (those with no parentId).
 * This excludes child/subtask items that would create redundant changelog entries.
 *
 * @param {Array<{id:string, title:string, issueType:string, parentId?:string|null}>} items
 * @returns {Array<{id:string, title:string, issueType:string, parentId?:string|null}>}
 */
export function getParentsOnly(items) {
  return items.filter(
    (item) => item.parentId === null || item.parentId === undefined,
  );
}

/**
 * Fetch a single work item's full description by id.
 *
 * Uses a single-item `wl show <id> --json` wrapped in `bash -c` (dash-safe
 * `set -o pipefail`) with its own explicit `maxBuffer`. Returns '' and logs a
 * warning when the id is invalid or the fetch fails, so a bad lookup degrades
 * to a title-only changelog entry instead of aborting the release
 * (SA-0MWE4BT63005N8OE AC2 constraint).
 *
 * @param {string} id
 * @returns {string}
 */
export function fetchItemDescription(id) {
  // Defence in depth: ids are shell-substituted, so reject anything that is
  // not a work-item-shaped token before it reaches the command string.
  if (!/^[A-Za-z0-9][A-Za-z0-9_-]*$/.test(String(id))) {
    console.error(`Warning: could not fetch description for invalid work item id: ${String(id)}`);
    return '';
  }
  try {
    const output = execSync(
      `bash -c 'set -o pipefail; wl show ${id} --json'`,
      { encoding: 'utf-8', maxBuffer: DESCRIPTION_FETCH_MAX_BUFFER, stdio: ['pipe', 'pipe', 'pipe'] },
    );
    const data = JSON.parse(output);
    return (data && data.workItem && data.workItem.description) || '';
  } catch (err) {
    console.error(
      `Warning: could not fetch description for ${id}: ${describeExecError(err)}`,
    );
    return '';
  }
}

/**
 * Fill in missing `description` fields by fetching each item's description
 * lazily with a single bounded `wl show <id> --json` call.
 *
 * Defence in depth (SA-0MWE4BT63005N8OE AC2): the bulk query projects skinny
 * fields only, so descriptions are fetched here for just the (small) set of
 * parent items that reach the changelog. Each fetch has its own explicit
 * `maxBuffer`, so a huge description can never re-introduce `ENOBUFS` on the
 * bulk query; a single failed fetch degrades to a title-only entry.
 *
 * Items that already carry a non-empty description are returned unchanged, so
 * callers with pre-enriched items trigger no subprocesses.
 *
 * @param {Array<{id:string, title:string, issueType:string, description?:string, parentId?:string|null}>} items
 * @returns {Array<{id:string, title:string, issueType:string, description:string, parentId?:string|null}>}
 */
export function enrichWithDescriptions(items) {
  return items.map((item) => {
    if (typeof item.description === 'string' && item.description.length > 0) {
      return item;
    }
    return { ...item, description: fetchItemDescription(item.id) };
  });
}

// ── LLM-based player description generation ─────────────────────────────────

/**
 * Build the "already published — do not restate" instruction block inserted
 * into changelog prompts when a prior-release digest is available
 * (SA-0MX9HJ29X007SXE7).
 *
 * The block instructs the model to either differentiate restated work by
 * focus area or state explicitly that the new change extends/builds on the
 * earlier one. Returns `''` for a missing, non-string, or whitespace-only
 * digest, so both prompts are unchanged in that case (no prior-work section
 * and no `undefined` text).
 *
 * @param {unknown} priorReleaseDigest Bounded digest of previously published
 *   changelog text, as returned by {@link extractPriorReleaseSummaries}.
 * @returns {string} Instruction block, or `''` when there is nothing to add.
 */
/**
 * Shared wording rules for generated changelog text, included verbatim in both
 * the per-entry (`generatePlayerDescription`) and release-focus
 * (`generateReleaseFocus`) prompts (SA-0MX9HJ59D007CEHO).
 *
 * Generated entries must lead with the area that changed and express the
 * outcome as intent, instead of opening with an absolute outcome/status claim
 * such as "Prevent bar from crashing", "X no longer fails" or "now always
 * works". A single contrasting before/after example makes the framing rule
 * concrete for the model, and holding the whole rule in one exported constant
 * keeps the two prompts identical (no duplicated literal).
 *
 * @type {string}
 */
export const CHANGELOG_WORDING_RULES =
  'Wording rules: name the area that changed and express the outcome as intent ' +
  'instead of opening with an absolute outcome/status claim ' +
  '(for example, do not start with "Prevent bar from crashing", ' +
  '"X no longer fails" or "now always works"). ' +
  'For example: "Prevent bar from crashing…" → ' +
  '"Hardened foo to prevent bar from crashing when …". ' +
  'Use UK English spelling.';

function buildPriorReleaseInstructions(priorReleaseDigest) {
  const digest = typeof priorReleaseDigest === 'string' ? priorReleaseDigest.trim() : '';
  if (!digest) return '';
  return (
    'Already published — do not restate the work below:\n\n' +
    `${digest}\n\n` +
    'When a new entry would restate already-published work, either differentiate ' +
    'it by focus area or state explicitly that the new change extends/builds on ' +
    'the earlier one.'
  );
}

/**
 * Generate a player-focused description for a work item using an LLM.
 *
 * Uses the DeepSeek API (OpenAI-compatible) if the DEEPSEEK_API_KEY
 * environment variable is set; otherwise falls back to the raw title.
 *
 * @param {{id:string, title:string, issueType:string, description:string}} item
 * @param {{fetchFn?:Function, priorReleaseDigest?:string,
 *   maxTokens?:number, temperature?:number}} [opts]
 *   Optional LLM boundary/sampling overrides (used by tests) and an optional
 *   `priorReleaseDigest` — a bounded digest of previously published changelog
 *   text. When non-empty, the prompt carries an "Already published — do not
 *   restate" instruction block telling the model to differentiate restated
 *   work by focus area or to say the change extends/builds on the earlier
 *   one. When empty/absent the prompt is unchanged.
 * @returns {Promise<string>} A player-friendly description.
 */
export async function generatePlayerDescription(item, opts = {}) {
  const priorInstructions = buildPriorReleaseInstructions(opts && opts.priorReleaseDigest);
  const prompt = `
You are a changelog writer for a game. Convert the following work item into a short, player-friendly description.

Focus on WHY this change matters to players, not technical implementation details.
Keep it concise (under 100 characters). Do NOT include the work item ID, technical jargon, or markdown formatting.

${CHANGELOG_WORDING_RULES}

Title: ${escapeForPrompt(item.title)}
Description: ${escapeForPrompt(item.description || 'No additional description.')}

${priorInstructions ? `${priorInstructions}\n\n` : ''}Player-facing description:`;

  const content = await callLlm([
    { role: 'system', content: 'You are a helpful changelog writer. Always respond with a single line — the player-friendly description. No extra text, no quotes, no ID references.' },
    { role: 'user', content: prompt.trim() },
  ], opts);

  if (content === null) {
    // No LLM API available: fall back to the raw title (backward compatible)
    return item.title;
  }

  // Clean up the response: remove surrounding quotes, extra whitespace
  return content
    .trim()
    .replace(/^"|"$/g, '')
    .replace(/^'|'$/g, '');
}

/**
 * Escape special characters in a string for safe inclusion in a prompt.
 *
 * @param {string} str
 * @returns {string}
 */
function escapeForPrompt(str) {
  return str
    .replace(/\\/g, '\\\\')
    .replace(/\n/g, '\\n')
    .replace(/"/g, '\\"');
}

// ── Miscategorization keywords ─────────────────────────────────────────────

const FEATURE_KEYWORDS = [
  'add', 'new', 'feature', 'implement', 'create', 'support',
  'introduce', 'enable', 'allow', 'ability', 'can now',
];

const BUG_KEYWORDS = [
  'fix', 'bug', 'error', 'crash', 'incorrect', 'wrong',
  'issue', 'broken', 'failing', 'fail', 'regression',
];

/**
 * Simple keyword-based miscategorization check for a work item.
 *
 * If the item is typed "bug" but its title/description strongly suggest
 * a feature, or typed "feature" but strongly suggests a bug fix, the
 * item's issue_type is updated and the corrected type is returned.
 *
 * @param {{id:string, title:string, issueType:string, description:string}} item
 * @returns {string} The (possibly corrected) issue type.
 */
function checkMiscategorization(item) {
  const title = (item.title || '').toLowerCase();
  const desc = (item.description || '').toLowerCase();
  const combined = `${title} ${desc}`;

  const isBug = item.issueType === 'bug';
  const isFeature = item.issueType === 'feature';

  let suggestedType = null;

  if (isBug) {
    const featureHits = FEATURE_KEYWORDS.filter(kw => combined.includes(kw)).length;
    const bugHits = BUG_KEYWORDS.filter(kw => combined.includes(kw)).length;

    if (featureHits > bugHits && featureHits >= 2) {
      suggestedType = 'feature';
      console.error(
        `[miscategorization] ${item.id}: reclassifying bug→feature ` +
        `(title matched ${featureHits}x feature keywords vs ${bugHits}x bug keywords)`,
      );
    }
  } else if (isFeature) {
    const bugHits = BUG_KEYWORDS.filter(kw => combined.includes(kw)).length;
    const featureHits = FEATURE_KEYWORDS.filter(kw => combined.includes(kw)).length;

    if (bugHits > featureHits && bugHits >= 2) {
      suggestedType = 'bug';
      console.error(
        `[miscategorization] ${item.id}: reclassifying feature→bug ` +
        `(title matched ${bugHits}x bug keywords vs ${featureHits}x feature keywords)`,
      );
    }
  }

  if (suggestedType) {
    try {
      execSync(`wl update ${item.id} --issue-type ${suggestedType} 2>/dev/null`, {
        encoding: 'utf-8',
        stdio: ['pipe', 'pipe', 'pipe'],
      });
    } catch {
      console.error(`[miscategorization] ${item.id}: failed to update issue_type`);
    }
    return suggestedType;
  }

  return item.issueType;
}

// ── Classification review ──────────────────────────────────────────────────

/**
 * Map a Worklog issue type to a changelog category.
 *
 * @type {Record<string, 'feature'|'bug'|'other'>}
 */
const ISSUE_TYPE_CATEGORY = {
  feature: 'feature',
  bug: 'bug',
  chore: 'other',
  docs: 'other',
  task: 'other',
  epic: 'other',
};

/**
 * Convert a Worklog issue type to a changelog category.
 *
 * @param {string} issueType
 * @returns {'feature'|'bug'|'other'}
 */
export function toCategory(issueType) {
  return ISSUE_TYPE_CATEGORY[issueType] || 'other';
}

/**
 * Review and validate the classification of a work item.
 *
 * Starts from the keyword-based classification (including the
 * miscategorization heuristic) and, when an LLM API key is configured,
 * asks the LLM to confirm or correct it. If the LLM disagrees, its
 * classification wins and the entry is flagged for the operator's
 * attention in stderr.
 *
 * @param {{id:string, title:string, issueType:string, description:string}} item
 * @param {{fetchFn?:Function, maxTokens?:number, temperature?:number}} [opts]
 *   Optional LLM boundary/sampling overrides forwarded to `callLlm` (used by
 *   tests and by `categorizeItems`).
 * @returns {Promise<{type:'feature'|'bug'|'other', flagged:boolean, note:string}>}
 */
export async function reviewClassification(item, opts = {}) {
  const keywordType = toCategory(checkMiscategorization(item));

  const prompt = `
Classify this work item as exactly one of: feature, bug, other.

Work item title: ${escapeForPrompt(item.title)}
Description: ${escapeForPrompt(item.description || 'No description.')}
Current classification: ${keywordType}

Respond with ONLY the word 'feature', 'bug', or 'other' — nothing else.`;

  const content = await callLlm([
    { role: 'system', content: 'You are a changelog classifier. Always respond with exactly one word: feature, bug, or other.' },
    { role: 'user', content: prompt.trim() },
  ], { maxTokens: 10, temperature: 0.1, ...opts });

  if (content === null) {
    // No LLM API available: keyword-based classification stands
    return { type: keywordType, flagged: false, note: '' };
  }

  const llmType = content.trim().toLowerCase();
  if (llmType === 'feature' || llmType === 'bug' || llmType === 'other') {
    if (llmType !== keywordType) {
      return {
        type: llmType,
        flagged: true,
        note: `${item.id}: LLM reclassified ${keywordType} → ${llmType}`,
      };
    }
    return { type: keywordType, flagged: false, note: '' };
  }

  // Unparseable LLM response: keep keyword-based classification
  console.error(`[classification review] ${item.id}: unexpected LLM response "${content.trim()}"`);
  return { type: keywordType, flagged: false, note: '' };
}

// ── Categorization ─────────────────────────────────────────────────────────

/**
 * Map `fn` over `items` with a bounded concurrency limit.
 *
 * Prevents overwhelming the LLM API when a release has many work items.
 *
 * @param {Array} items
 * @param {number} limit  Maximum concurrent executions
 * @param {(item: unknown) => Promise<unknown>} fn
 * @returns {Promise<Array<unknown>>}
 */
async function mapWithConcurrency(items, limit, fn) {
  const results = new Array(items.length);
  let next = 0;

  async function worker() {
    while (next < items.length) {
      const idx = next;
      next += 1;
      results[idx] = await fn(items[idx]);
    }
  }

  const workers = Array.from({ length: Math.min(limit, items.length) }, worker);
  await Promise.all(workers);
  return results;
}

/**
 * Group items into Features, Bug Fixes, and Other categories.
 *
 * Only parent-level items (no parentId) are processed — child items are
 * skipped so they never create redundant changelog entries (AC1). Each item
 * is processed by the LLM to generate a player-focused description (AC2) and
 * its classification is reviewed and corrected if needed (AC3). When no LLM
 * API key is configured the raw title and keyword-based classification are
 * used — backward-compatible behaviour.
 *
 * @param {Array} items
 * @param {{fetchFn?:Function, priorReleaseDigest?:string}} [opts]
 *   Optional context forwarded to `generatePlayerDescription` (and the LLM
 *   boundary overrides to `reviewClassification`). `priorReleaseDigest` is a
 *   bounded digest of previously published changelog text; when non-empty it
 *   is included in every item's description prompt so entries stop restating
 *   earlier releases.
 * @returns {Promise<{features:string[], bugFixes:string[], other:string[]}>}
 */
export async function categorizeItems(items, opts = {}) {
  const features = [];
  const bugFixes = [];
  const other = [];

  const parents = enrichWithDescriptions(getParentsOnly(items));
  const processed = await mapWithConcurrency(parents, 4, async (item) => {
    const description = await generatePlayerDescription(item, opts);
    const review = await reviewClassification(item, opts);
    return { item, description, ...review };
  });

  for (const { item, description, type, flagged, note } of processed) {
    if (flagged) console.error(`[classification review] ${note}`);
    const entry = `- ${description} (${item.id})`;

    switch (type) {
      case 'feature':
        features.push(entry);
        break;
      case 'bug':
        bugFixes.push(entry);
        break;
      default:
        other.push(entry);
        break;
    }
  }

  return { features, bugFixes, other };
}

// ── Prior-release digest extraction ────────────────────────────────────────

/**
 * Maximum number of most-recent published releases folded into the
 * prior-release digest. Releases are read newest-first in document order, so
 * the oldest releases beyond this cap are omitted.
 */
export const PRIOR_RELEASE_DIGEST_MAX_SECTIONS = 5;

/**
 * Maximum total characters of the prior-release digest (including release
 * headings and line breaks). Entries are added whole until the next one would
 * exceed this cap; truncation is therefore deterministic and never splits a
 * line mid-entry.
 */
export const PRIOR_RELEASE_DIGEST_MAX_CHARS = 1200;

/** Matches a published release heading, e.g. `## v2.2.0 (2026-12-10)`. */
const RELEASE_HEADING_RE = /^##\s+v([^\s]+)/;

/** Matches any level-2 heading (ends the current release section). */
const ANY_H2_HEADING_RE = /^##\s+/;

/** Matches the `> **Release focus:**` marker line. */
const RELEASE_FOCUS_RE = /^\s*>\s*\*\*Release focus:\*\*\s*(.*)$/;

/** Matches a bullet line (`- ` or `* `). */
const BULLET_RE = /^\s*[-*]\s+(.*\S)\s*$/;

/** Matches a trailing ` (SA-…)` work-item ID suffix on a collected entry. */
const ID_SUFFIX_RE = /\s*\(SA-[A-Za-z0-9]+\)\s*$/;

/**
 * Strip a trailing ` (SA-…)` work-item ID suffix and surrounding whitespace.
 *
 * @param {string} text
 * @returns {string}
 */
function stripIdSuffix(text) {
  return String(text).replace(ID_SUFFIX_RE, '').trim();
}

/**
 * Parse published `## v<version>` sections from changelog Markdown, in
 * document order (newest first for a `CHANGELOG.md` generated by this tool).
 *
 * Each section captures its `> **Release focus:**` paragraph (including any
 * contiguous blockquote continuation lines) and its bullet lines. Text that
 * is neither a release heading, a focus marker, nor a bullet is ignored.
 *
 * @param {string} markdown
 * @returns {Array<{version:string, focus:string, bullets:string[]}>}
 */
function parseReleaseSections(markdown) {
  const lines = markdown.split(/\r?\n/);
  const sections = [];
  let current = null;
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const heading = RELEASE_HEADING_RE.exec(line);

    if (heading) {
      current = { version: heading[1], focus: '', bullets: [] };
      sections.push(current);
      i++;
      continue;
    }

    if (ANY_H2_HEADING_RE.test(line)) {
      // A non-release level-2 heading ends the current release section.
      current = null;
      i++;
      continue;
    }

    if (!current) {
      i++;
      continue;
    }

    const focusMatch = RELEASE_FOCUS_RE.exec(line);
    if (focusMatch) {
      const parts = [focusMatch[1].trim()];
      i++;
      // Fold contiguous blockquote continuation lines into the paragraph.
      while (i < lines.length) {
        const next = lines[i];
        if (!/^\s*>/.test(next) || /^\s*>\s*$/.test(next)) break;
        parts.push(next.replace(/^\s*>\s?/, '').trim());
        i++;
      }
      current.focus = parts.filter(Boolean).join(' ').trim();
      continue;
    }

    const bullet = BULLET_RE.exec(line);
    if (bullet) {
      current.bullets.push(bullet[1].trim());
    }
    i++;
  }

  return sections;
}

/**
 * Extract a bounded digest of previously published release text from
 * `CHANGELOG.md` for use in the changelog generator prompts
 * (SA-0MX9HJ1CT0091XWO).
 *
 * The helper is **pure**: it performs no filesystem, subprocess, network or
 * LLM access — the caller passes the changelog Markdown it already read.
 *
 * Contract:
 * - Walks published `## v<version>` sections newest-first in document order,
 *   capped at {@link PRIOR_RELEASE_DIGEST_MAX_SECTIONS} releases.
 * - Collects each section's `> **Release focus:**` paragraph and bullet
 *   lines, stripping trailing ` (SA-…)` work-item ID suffixes.
 * - A section with no focus paragraph still contributes its bullets; a
 *   section with neither contributes nothing.
 * - Total output is capped at {@link PRIOR_RELEASE_DIGEST_MAX_CHARS}
 *   characters. Entries are added whole until the next would exceed the cap,
 *   so truncation is deterministic.
 * - Degrades to `''` for a missing (`undefined`/`null`), empty, whitespace-only
 *   or unparseable changelog (including a non-string). The digest never
 *   contains `undefined` or `null` interpolated from absent data.
 *
 * Optional `opts.maxSections` / `opts.maxChars` lower the respective bound for
 * callers/tests; invalid or missing values fall back to the exported
 * constants. Non-positive bounds yield `''`.
 *
 * @param {string} changelog Published CHANGELOG.md Markdown.
 * @param {{maxSections?:number, maxChars?:number}} [opts]
 * @returns {string} Bounded digest, or `''` when nothing is extractable.
 */
export function extractPriorReleaseSummaries(changelog, opts = {}) {
  if (typeof changelog !== 'string') return '';
  if (changelog.trim() === '') return '';

  const options = opts || {};
  const maxSections = Number.isFinite(options.maxSections)
    ? Math.floor(options.maxSections)
    : PRIOR_RELEASE_DIGEST_MAX_SECTIONS;
  const maxChars = Number.isFinite(options.maxChars)
    ? Math.floor(options.maxChars)
    : PRIOR_RELEASE_DIGEST_MAX_CHARS;
  if (maxSections <= 0 || maxChars <= 0) return '';

  const sections = parseReleaseSections(changelog).slice(0, maxSections);
  const blocks = [];
  let truncated = false;

  for (const section of sections) {
    if (truncated) break;

    const entries = [];
    if (section.focus) {
      const focus = stripIdSuffix(section.focus);
      if (focus) entries.push(`Release focus: ${focus}`);
    }
    for (const bullet of section.bullets) {
      const cleaned = stripIdSuffix(bullet);
      if (cleaned) entries.push(`- ${cleaned}`);
    }
    if (entries.length === 0) continue;

    const heading = `## v${section.version}`;
    let blockLines = null;

    for (const entry of entries) {
      const candidateLines = blockLines === null
        ? [heading, entry]
        : [...blockLines, entry];
      const candidateBlock = candidateLines.join('\n');
      const candidateBlocks = [...blocks, candidateBlock];
      if (candidateBlocks.join('\n\n').length <= maxChars) {
        blockLines = candidateLines;
      } else {
        truncated = true;
        break;
      }
    }

    if (blockLines !== null) {
      blocks.push(blockLines.join('\n'));
    }
  }

  return blocks.join('\n\n');
}

// ── Release focus generation ───────────────────────────────────────────────

/** Maximum number of sentences in the generated release focus (focus AC2). */
export const RELEASE_FOCUS_MAX_SENTENCES = 3;

/**
 * Clamp *text* to at most *max* sentences (sentence boundaries are
 * whitespace following `.`, `!` or `?`), so an over-long LLM response can
 * never bloat the changelog.
 *
 * @param {string} text
 * @param {number} [max=RELEASE_FOCUS_MAX_SENTENCES]
 * @returns {string}
 */
function clampSentences(text, max = RELEASE_FOCUS_MAX_SENTENCES) {
  const trimmed = (text || '').trim();
  if (!trimmed) return '';
  const sentences = trimmed.split(/(?<=[.!?])\s+/).filter(Boolean);
  return sentences.slice(0, max).join(' ').trim();
}

/**
 * Generate a 1–3 sentence summary of the release's main focus from the
 * categorised work items.
 *
 * The focus is persisted by the caller as a `> **Release focus:** …` marker
 * directly under the version heading so discord-notify.js can extract it.
 * Returns null when there are no items, no LLM API key is configured, or the
 * call fails — callers then omit the marker and produce the section as before
 * (focus AC3).
 *
 * @param {{features:string[], bugFixes:string[], other:string[]}} categorized
 * @param {{fetchFn?:Function, maxTokens?:number, temperature?:number,
 *   priorReleaseDigest?:string}} [opts]
 *   Injectable LLM boundary and sampling overrides (used by unit tests), plus
 *   an optional `priorReleaseDigest` — a bounded digest of previously published
 *   changelog text. When non-empty, the prompt carries an "Already published —
 *   do not restate" instruction block telling the model to differentiate
 *   restated work by focus area or to say the change extends/builds on the
 *   earlier one. When empty/absent the prompt is unchanged.
 * @returns {Promise<string|null>}
 */
export async function generateReleaseFocus(categorized, opts = {}) {
  const entries = [
    ...(categorized.features || []),
    ...(categorized.bugFixes || []),
    ...(categorized.other || []),
  ].filter(Boolean);

  if (entries.length === 0) return null;

  const priorInstructions = buildPriorReleaseInstructions(opts && opts.priorReleaseDigest);
  const content = await callLlm([
    {
      role: 'system',
      content: 'You are a release-notes editor. Respond with a single plain-text ' +
        'paragraph of one to three sentences summarising the main focus of the ' +
        'release. No markdown, no bullets, no quotes.',
    },
    {
      role: 'user',
      content: `Release notes:\n${entries.map((e) => `- ${e}`).join('\n')}\n\n` +
        `${CHANGELOG_WORDING_RULES}\n\n` +
        (priorInstructions ? `${priorInstructions}\n\n` : '') +
        'Release focus (1-3 sentences):',
    },
  ], { maxTokens: 200, temperature: 0.3, ...opts });

  if (content === null) return null;

  const cleaned = clampSentences(
    content.trim().replace(/^"|"$/g, '').replace(/^'|'$/g, ''),
  );
  return cleaned || null;
}

// ── Markdown generation ────────────────────────────────────────────────────

/**
 * Generate the Markdown section for a single release.
 *
 * When *focus* is provided it is emitted as a `> **Release focus:** …`
 * marker on the first line directly under the version heading (focus AC2).
 * When *cta* is provided it is rendered as a blockquote after the changelog
 * items (cta AC1). Absent CTA produces no output change.
 *
 * @param {string} version  e.g. "0.2.0"
 * @param {string} date     e.g. "2026-07-08"
 * @param {{features:string[], bugFixes:string[], other:string[]}} categorized
 * @param {string|null} [focus]  1–3 sentence release focus, or null to omit.
 * @param {string|null} [cta]      Call-to-action Markdown string, or null to omit.
 * @returns {string}
 */
export function generateReleaseSection(version, date, categorized, focus = null, cta = null) {
  const lines = [];
  const push = (s) => { if (s !== '') lines.push(s); };

  push(`## v${version} (${date})`);
  push('');

  if (focus) {
    push(`> **Release focus:** ${focus}`);
    push('');
  }

  if (categorized.features.length > 0) {
    push('### Features');
    push('');
    categorized.features.forEach(e => push(e));
    push('');
  }

  if (categorized.bugFixes.length > 0) {
    push('### Bug Fixes');
    push('');
    categorized.bugFixes.forEach(e => push(e));
    push('');
  }

  if (categorized.other.length > 0) {
    push('### Other');
    push('');
    categorized.other.forEach(e => push(e));
    push('');
  }

  if (cta) {
    push(`> ${cta}`);
    push('');
  }

  return lines.join('\n');
}

/**
 * Get today's date in ISO format (YYYY-MM-DD).
 *
 * @returns {string}
 */
function getTodaysDate() {
  const now = new Date();
  const yyyy = now.getFullYear();
  const mm = String(now.getMonth() + 1).padStart(2, '0');
  const dd = String(now.getDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

/**
 * Prepend a new release section to CHANGELOG.md.
 *
 * If the file does not exist it is created with a top-level heading.
 * If it exists, the new section is inserted after the first heading block.
 *
 * @param {string} newSection  Markdown section to prepend
 * @param {string} [preloadedContent] Existing CHANGELOG.md text already read
 *   by `main()` (so a run reads the file only once). When omitted the file is
 *   read here, preserving the historical behaviour.
 */
function updateChangelog(newSection, preloadedContent = undefined) {
  let existingContent = '';

  if (preloadedContent !== undefined) {
    existingContent = preloadedContent;
  } else if (existsSync(CHANGELOG_PATH)) {
    existingContent = readFileSync(CHANGELOG_PATH, 'utf-8');
  }

  // Ensure file starts with a top-level heading
  if (!existingContent.trim()) {
    existingContent = '# Changelog\n\n';
  } else if (!/^#\s/.test(existingContent)) {
    existingContent = '# Changelog\n\n' + existingContent;
  }

  // Prepend the new section after the first heading + blank line
  const headingEnd = existingContent.indexOf('\n\n');
  if (headingEnd >= 0) {
    const header = existingContent.substring(0, headingEnd + 2); // include \n\n
    const rest = existingContent.substring(headingEnd + 2);
    existingContent = header + newSection + '\n\n' + rest;
  } else {
    existingContent = existingContent.trimEnd() + '\n\n' + newSection + '\n\n';
  }

  writeFileSync(CHANGELOG_PATH, existingContent, 'utf-8');
}

// ── Main ───────────────────────────────────────────────────────────────────

/**
 * Read CHANGELOG.md once for digest extraction, degrading to an empty digest
 * when the file is missing or unreadable — a digest is advisory and must
 * never fail the release. The `readable` flag distinguishes a missing file
 * (safe to create) from an unreadable one (must not be overwritten, or the
 * previous releases would be lost).
 *
 * @returns {{text:string, readable:boolean}} Existing changelog Markdown and
 *   whether the file could be read (or is absent and safe to create).
 */
function readChangelogForDigest() {
  try {
    if (!existsSync(CHANGELOG_PATH)) return { text: '', readable: true };
    return { text: readFileSync(CHANGELOG_PATH, 'utf-8'), readable: true };
  } catch (err) {
    console.error(
      `Warning: could not read CHANGELOG.md for prior-release digest: ${describeExecError(err)}`,
    );
    return { text: '', readable: false };
  }
}

/**
 * Count the digest entries (non-heading lines) in a prior-release digest, for
 * the release-traceability log line.
 *
 * @param {string} digest
 * @returns {number}
 */
function countDigestEntries(digest) {
  if (!digest) return 0;
  return digest
    .split('\n')
    .filter((line) => line.trim() !== '' && !/^##\s/.test(line))
    .length;
}

function printUsage() {
  console.error(`
Usage: node generate-changelog.js <version>

Arguments:
  <version>   Semantic version string (e.g. "0.2.0")

Examples:
  node generate-changelog.js 0.2.0
  node generate-changelog.js 1.0.0
`);
}

async function main() {
  const args = process.argv.slice(2);

  if (args.length < 1 || args[0] === '-h' || args[0] === '--help') {
    printUsage();
    process.exit(args.length < 1 ? 1 : 0);
  }

  const version = args[0];
  const date = getTodaysDate();

  console.error(`Generating CHANGELOG.md for v${version} (${date}) ...`);

  const allItems = getCompletedOrInReviewItems();
  if (allItems.length === 0) {
    // Loud, actionable warning: an empty set silently produced a header-only
    // changelog section in v1.0.29 (SA-0MWE4BT63005N8OE AC5).
    console.error(
      'WARNING: no work items in stage=in_review — the generated changelog ' +
      'section will be EMPTY. Check that the release candidate set is staged.',
    );
  }
  console.error(`Found ${allItems.length} work item(s) (completed + in_review)`);

  const parentItems = getParentsOnly(allItems);
  console.error(`Of those, ${parentItems.length} parent item(s) will appear in the changelog`);

  // Read CHANGELOG.md once per run: derive the bounded prior-release digest
  // used by both generators and reuse the same text when prepending the new
  // section. Missing/unreadable/empty degrades to an empty digest (no
  // prior-work prompt section).
  const changelogSource = readChangelogForDigest();
  const existingChangelog = changelogSource.text;
  const priorReleaseDigest = extractPriorReleaseSummaries(existingChangelog);
  const digestEntries = countDigestEntries(priorReleaseDigest);
  console.error(
    `Prior-release digest: ${digestEntries} entr` +
    `${digestEntries === 1 ? 'y' : 'ies'}, ${priorReleaseDigest.length} characters`,
  );

  const categorized = await categorizeItems(parentItems, { priorReleaseDigest });
  console.error(
    `Categorised: ${categorized.features.length} feature(s), ` +
    `${categorized.bugFixes.length} bug fix(es), ` +
    `${categorized.other.length} other`,
  );

  const focus = await generateReleaseFocus(categorized, { priorReleaseDigest });
  if (focus) {
    console.error(`Release focus: ${focus}`);
  } else {
    console.error('Release focus omitted (LLM unavailable or no work items).');
  }

  // Resolve the per-project CTA (same precedence as discord-notify.js).
  // Non-blocking: a missing/malformed CTA is simply omitted.
  const cta = resolveCta();
  if (cta) {
    console.error(`CTA resolved: ${cta}`);
  }

  if (changelogSource.readable) {
    const newSection = generateReleaseSection(version, date, categorized, focus, cta);
    updateChangelog(newSection, existingChangelog);
    console.error(`CHANGELOG.md updated at ${CHANGELOG_PATH}`);
  } else {
    console.error(
      'Warning: CHANGELOG.md not updated because the existing file is unreadable.',
    );
  }
}

// Allow both ESM import and direct CLI execution
const isMainModule = process.argv[1] &&
  realpathSync(fileURLToPath(import.meta.url)) === realpathSync(resolve(process.argv[1]));

if (isMainModule) {
  main().catch((err) => {
    console.error(`Error generating changelog: ${err.message}`);
    process.exit(1);
  });
}
