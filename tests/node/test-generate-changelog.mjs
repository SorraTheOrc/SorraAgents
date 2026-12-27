/**
 * Tests for generate-changelog.js — CHANGELOG.md generator for the ship release process.
 *
 * These tests verify that the key functions work correctly:
 * - Release section generation with proper version/date format
 * - Categorization of items into Features, Bug Fixes, Other
 * - Miscategorization detection (keyword-based heuristic)
 * - CHANGELOG.md file updating (prepending new sections)
 *
 * Run with:
 *   node tests/node/test-generate-changelog.mjs
 */

import { strict as assert } from 'node:assert';
import { spawnSync, execSync } from 'node:child_process';
import { existsSync, readFileSync, writeFileSync, unlinkSync, mkdtempSync, rmSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { tmpdir } from 'node:os';
import { dirname, resolve, join } from 'node:path';

// Real implementations imported for the new parent-filtering and
// entry-generation tests (AC5). These fall back to deterministic behaviour
// when no DEEPSEEK_API_KEY is set, so the tests stay offline.
import {
  getParentsOnly,
  generatePlayerDescription,
  reviewClassification,
  categorizeItems,
  generateReleaseFocus,
  CHANGELOG_WORDING_RULES,
} from '../../skill/ship/scripts/release/generate-changelog.js';
import { createLlmPromptStub } from '../helpers/llm-prompt-stub.mjs';

// ── Load script functions by importing the module ──────────────────────────

// The script exports the pure logic functions used by the tests below
// (getParentsOnly, generatePlayerDescription, reviewClassification,
// categorizeItems). The older tests below still mirror the internal
// helpers (checkMiscategorization, generateReleaseSection, updateChangelog)
// for historical reasons; both styles assert observable behaviour.

// ── Test helpers (mirror script logic) ──────────────────────────────────────

const FEATURE_KEYWORDS = [
  'add', 'new', 'feature', 'implement', 'create', 'support',
  'introduce', 'enable', 'allow', 'ability', 'can now',
];

const BUG_KEYWORDS = [
  'fix', 'bug', 'error', 'crash', 'incorrect', 'wrong',
  'issue', 'broken', 'failing', 'fail', 'regression',
];

function testCheckMiscategorization(item) {
  const title = (item.title || '').toLowerCase();
  const desc = (item.description || '').toLowerCase();
  const combined = `${title} ${desc}`;

  const isBug = item.issueType === 'bug';
  const isFeature = item.issueType === 'feature';

  if (isBug) {
    const featureHits = FEATURE_KEYWORDS.filter(kw => combined.includes(kw)).length;
    const bugHits = BUG_KEYWORDS.filter(kw => combined.includes(kw)).length;
    if (featureHits > bugHits && featureHits >= 2) {
      return 'feature';
    }
  } else if (isFeature) {
    const bugHits = BUG_KEYWORDS.filter(kw => combined.includes(kw)).length;
    const featureHits = FEATURE_KEYWORDS.filter(kw => combined.includes(kw)).length;
    if (bugHits > featureHits && bugHits >= 2) {
      return 'bug';
    }
  }

  return item.issueType;
}

function testGenerateReleaseSection(version, date, categorized) {
  const lines = [];
  const push = (s) => { if (s !== '') lines.push(s); };

  push(`## v${version} (${date})`);
  push('');

  if (categorized.features && categorized.features.length > 0) {
    push('### Features');
    push('');
    categorized.features.forEach(e => push(e));
    push('');
  }

  if (categorized.bugFixes && categorized.bugFixes.length > 0) {
    push('### Bug Fixes');
    push('');
    categorized.bugFixes.forEach(e => push(e));
    push('');
  }

  if (categorized.other && categorized.other.length > 0) {
    push('### Other');
    push('');
    categorized.other.forEach(e => push(e));
    push('');
  }

  return lines.join('\n');
}

function testUpdateChangelog(existingContent, newSection) {
  if (!existingContent.trim()) {
    existingContent = '# Changelog\n\n';
  } else if (!/^#\s/.test(existingContent)) {
    existingContent = '# Changelog\n\n' + existingContent;
  }

  const headingEnd = existingContent.indexOf('\n\n');
  if (headingEnd >= 0) {
    const header = existingContent.substring(0, headingEnd + 2);
    const rest = existingContent.substring(headingEnd + 2);
    existingContent = header + newSection + '\n\n' + rest;
  } else {
    existingContent = existingContent.trimEnd() + '\n\n' + newSection + '\n\n';
  }

  return existingContent;
}

// ── Test runner ────────────────────────────────────────────────────────────

function test(name, fn) {
  try {
    fn();
    console.log(`  ✓ ${name}`);
  } catch (err) {
    console.error(`  ✗ ${name}\n    ${err.message}`);
    process.exitCode = 1;
  }
}

function asyncTest(name, fn) {
  fn().then(
    () => console.log(`  ✓ ${name}`),
    (err) => {
      console.error(`  ✗ ${name}\n    ${err.message}`);
      process.exitCode = 1;
    },
  );
}

// Run a function with DEEPSEEK_API_KEY disabled so LLM-based functions
// exercise their deterministic fallback paths (no network, no cost).
async function withoutApiKey(fn) {
  const saved = process.env.DEEPSEEK_API_KEY;
  process.env.DEEPSEEK_API_KEY = '';
  try {
    return await fn();
  } finally {
    if (saved === undefined) delete process.env.DEEPSEEK_API_KEY;
    else process.env.DEEPSEEK_API_KEY = saved;
  }
}

function cliTest(name, args, expected) {
  const scriptPath = resolve(
    dirname(fileURLToPath(import.meta.url)),
    '../../skill/ship/scripts/release/generate-changelog.js',
  );
  const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), '../..');

  try {
    const { stdout, stderr, status } = spawnSync(
      'node', [scriptPath, ...args],
      { encoding: 'utf-8', cwd: repoRoot },
    );

    // Numeric expected = exit code check
    if (typeof expected === 'number') {
      if (status === expected) {
        console.log(`  ✓ ${name}`);
      } else {
        console.error(`  ✗ ${name}\n    Expected exit code ${expected}, got ${status}.`);
        console.error(`    stderr: ${stderr.trim()}`);
        process.exitCode = 1;
      }
      return;
    }

    // Regex: check both stdout and stderr
    if (expected instanceof RegExp) {
      const combined = (stdout + '\n' + stderr).trim();
      if (expected.test(combined)) {
        console.log(`  ✓ ${name}`);
      } else {
        console.error(`  ✗ ${name}\n    Expected pattern ${expected} not found.`);
        console.error(`    stdout: "${stdout.trim()}"`);
        console.error(`    stderr: "${stderr.trim()}"`);
        process.exitCode = 1;
      }
      return;
    }

    // String: exact match on any output
    const combined = (stdout + '\n' + stderr).trim();
    if (combined.includes(expected)) {
      console.log(`  ✓ ${name}`);
    } else {
      console.error(`  ✗ ${name}\n    Expected "${expected}", got "${combined}"`);
      process.exitCode = 1;
    }
  } catch (err) {
    console.error(`  ✗ ${name}\n    ${err.message}`);
    process.exitCode = 1;
  }
}

// ── Tests ──────────────────────────────────────────────────────────────────

console.log('\ngenerateReleaseSection() — Markdown release section generation\n');

test('generates correct heading with version and date', () => {
  const result = testGenerateReleaseSection('0.2.0', '2026-07-08', { features: [], bugFixes: [], other: [] });
  assert.ok(result.includes('## v0.2.0 (2026-07-08)'), 'should contain version heading with date');
});

test('includes Features subsection when features present', () => {
  const result = testGenerateReleaseSection('0.2.0', '2026-07-08', {
    features: ['- Add login feature (SA-0001)'],
    bugFixes: [],
    other: [],
  });
  assert.ok(result.includes('### Features'), 'should include Features subsection');
  assert.ok(result.includes('- Add login feature (SA-0001)'), 'should include feature entry');
});

test('includes Bug Fixes subsection when bugs present', () => {
  const result = testGenerateReleaseSection('0.1.1', '2026-07-08', {
    features: [],
    bugFixes: ['- Fix crash on startup (SA-0002)'],
    other: [],
  });
  assert.ok(result.includes('### Bug Fixes'), 'should include Bug Fixes subsection');
  assert.ok(result.includes('- Fix crash on startup (SA-0002)'), 'should include bug entry');
});

test('includes Other subsection when other items present', () => {
  const result = testGenerateReleaseSection('0.1.1', '2026-07-08', {
    features: [],
    bugFixes: [],
    other: ['- Update dependencies (SA-0003)'],
  });
  assert.ok(result.includes('### Other'), 'should include Other subsection');
  assert.ok(result.includes('- Update dependencies (SA-0003)'), 'should include other entry');
});

test('omits empty subsections', () => {
  const result = testGenerateReleaseSection('0.1.0', '2026-07-08', {
    features: ['- Add feature (SA-0001)'],
    bugFixes: [],
    other: [],
  });
  assert.ok(!result.includes('### Bug Fixes'), 'should omit Bug Fixes when empty');
  assert.ok(!result.includes('### Other'), 'should omit Other when empty');
});

test('includes all three subsections when all present', () => {
  const result = testGenerateReleaseSection('0.1.0', '2026-07-08', {
    features: ['- Feature A (SA-001)'],
    bugFixes: ['- Bugfix A (SA-002)'],
    other: ['- Other A (SA-003)'],
  });
  assert.ok(result.includes('### Features'), 'should include Features');
  assert.ok(result.includes('### Bug Fixes'), 'should include Bug Fixes');
  assert.ok(result.includes('### Other'), 'should include Other');
});

console.log('\ncheckMiscategorization() — keyword-based reclassification\n');

test('reclassifies bug to feature when title suggests feature', () => {
  const item = {
    id: 'SA-0001',
    title: 'Add new user login feature',
    description: 'Implement user login with OAuth support',
    issueType: 'bug',
  };
  assert.equal(testCheckMiscategorization(item), 'feature', 'should reclassify bug→feature');
});

test('reclassifies feature to bug when title suggests bug fix', () => {
  const item = {
    id: 'SA-0002',
    title: 'Fix broken login flow',
    description: 'Fix the crashing login error for all users',
    issueType: 'feature',
  };
  assert.equal(testCheckMiscategorization(item), 'bug', 'should reclassify feature→bug');
});

test('keeps bug as bug when title matches bug keywords', () => {
  const item = {
    id: 'SA-0003',
    title: 'Fix navigation bug in sidebar',
    description: 'Resolved the broken sidebar navigation',
    issueType: 'bug',
  };
  assert.equal(testCheckMiscategorization(item), 'bug', 'should keep bug as bug');
});

test('keeps feature as feature when title matches feature keywords', () => {
  const item = {
    id: 'SA-0004',
    title: 'Add dark mode support',
    description: 'Implement dark mode throughout the app',
    issueType: 'feature',
  };
  assert.equal(testCheckMiscategorization(item), 'feature', 'should keep feature as feature');
});

test('keeps other types unchanged (chore)', () => {
  const item = {
    id: 'SA-0005',
    title: 'Update dependencies',
    description: 'Bump package versions',
    issueType: 'chore',
  };
  assert.equal(testCheckMiscategorization(item), 'chore', 'should keep chore as chore');
});

test('returns original type when keyword counts are low', () => {
  const item = {
    id: 'SA-0006',
    title: 'Fix something',
    description: 'A small adjustment',
    issueType: 'bug',
  };
  // Only 1 keyword match, threshold requires >=2
  assert.equal(testCheckMiscategorization(item), 'bug', 'should keep bug when few feature keywords match');
});

console.log('\nupdateChangelog() — prepending new sections\n');

test('creates initial content from empty input', () => {
  const result = testUpdateChangelog('', '## v0.1.0 (2026-07-08)\n\n### Features\n\n- Add feature (SA-0001)\n');
  assert.ok(result.startsWith('# Changelog'), 'should start with top-level heading');
  assert.ok(result.includes('## v0.1.0 (2026-07-08)'), 'should include the new section');
});

test('prepends new section after heading when content exists', () => {
  const existing = '# Changelog\n\n## v0.1.0 (2026-07-01)\n\n### Features\n\n- Old feature (SA-0000)\n\n';
  const newSection = '## v0.2.0 (2026-07-08)\n\n### Features\n\n- New feature (SA-0001)\n';
  const result = testUpdateChangelog(existing, newSection);

  assert.ok(result.startsWith('# Changelog'), 'should keep top-level heading');
  assert.ok(result.includes('## v0.2.0 (2026-07-08)'), 'should include new section');
  assert.ok(result.includes('## v0.1.0 (2026-07-01)'), 'should preserve old section');
  // The new section should appear before the old one
  const newIdx = result.indexOf('## v0.2.0 (2026-07-08)');
  const oldIdx = result.indexOf('## v0.1.0 (2026-07-01)');
  assert.ok(newIdx < oldIdx, 'new section should be prepended before old section');
});

test('adds heading if no heading exists in legacy content', () => {
  const existing = 'Legacy content without heading.\n\nSome notes.';
  const newSection = '## v0.2.0 (2026-07-08)\n\n### Features\n\n- Feature (SA-0001)\n';
  const result = testUpdateChangelog(existing, newSection);
  assert.ok(result.startsWith('# Changelog'), 'should add top-level heading');
});

console.log('\ngetParentsOnly() — filtering to parent-level work items (AC1)\n');

test('keeps only items with no parentId', () => {
  const items = [
    { id: 'SA-P1', title: 'Add co-op mode', issueType: 'feature', parentId: null },
    { id: 'SA-C1', title: 'Co-op backend', issueType: 'task', parentId: 'SA-P1' },
    { id: 'SA-P2', title: 'Fix login crash', issueType: 'bug' },
  ];
  const parents = getParentsOnly(items);
  assert.deepEqual(
    parents.map(i => i.id),
    ['SA-P1', 'SA-P2'],
    'should exclude items with a parentId and keep parents (null or missing)',
  );
});

test('handles empty input', () => {
  assert.deepEqual(getParentsOnly([]), [], 'should return empty array');
});

test('handles parentId as empty string (treated as child — only null/undefined are parents)', () => {
  const items = [{ id: 'SA-C1', title: 'Child', issueType: 'task', parentId: '' }];
  const parents = getParentsOnly(items);
  assert.deepEqual(parents, [], 'empty-string parentId should be excluded');
});

console.log('\ngeneratePlayerDescription() / reviewClassification() — LLM fallback without API key (AC2/AC3)\n');

asyncTest('generatePlayerDescription falls back to raw title without API key (backward compatible)', async () => {
  await withoutApiKey(async () => {
    const desc = await generatePlayerDescription({
      id: 'SA-P1',
      title: 'Add co-op mode',
      issueType: 'feature',
      description: 'Implement co-op support',
    });
    assert.equal(desc, 'Add co-op mode', 'should return the raw title as fallback');
  });
});

asyncTest('reviewClassification returns keyword classification without API key', async () => {
  await withoutApiKey(async () => {
    const review = await reviewClassification({
      id: 'SA-P2',
      title: 'Fix login crash',
      issueType: 'bug',
      description: 'Fix the crash when logging in',
    });
    assert.deepEqual(review, { type: 'bug', flagged: false, note: '' }, 'should keep bug classification un-flagged');
  });
});

console.log('\ncategorizeItems() — entry generation with player-focused descriptions (AC5)\n');

asyncTest('generates categorized entries falling back to raw titles without API key', async () => {
  await withoutApiKey(async () => {
    const items = [
      { id: 'SA-P1', title: 'Add co-op mode', issueType: 'feature', description: 'Play with friends', parentId: null },
      { id: 'SA-P2', title: 'Fix login crash', issueType: 'bug', description: 'Stop the crash', parentId: null },
      { id: 'SA-P3', title: 'Update dependencies', issueType: 'chore', description: 'Bump versions', parentId: null },
    ];
    const categorized = await categorizeItems(items);
    assert.deepEqual(
      categorized.features,
      ['- Add co-op mode (SA-P1)'],
      'feature entry should be "- title (id)" without API key',
    );
    assert.deepEqual(
      categorized.bugFixes,
      ['- Fix login crash (SA-P2)'],
      'bug entry should be "- title (id)" without API key',
    );
    assert.deepEqual(
      categorized.other,
      ['- Update dependencies (SA-P3)'],
      'other entry should be "- title (id)" without API key',
    );
  });
});

asyncTest('categorizeItems does not include items with a parentId', async () => {
  await withoutApiKey(async () => {
    const items = [
      { id: 'SA-P1', title: 'Add co-op mode', issueType: 'feature', description: 'Play with friends', parentId: null },
      { id: 'SA-C1', title: 'Co-op backend', issueType: 'task', description: 'Backend work', parentId: 'SA-P1' },
    ];
    const categorized = await categorizeItems(items);
    const allEntries = [
      ...categorized.features,
      ...categorized.bugFixes,
      ...categorized.other,
    ];
    assert.ok(allEntries.every(e => !e.includes('SA-C1')), 'child work items should not appear as entries');
  });
});

asyncTest('categorizeItems lazily fetches descriptions for skinny parent items (AC2/AC4)', async () => {
  await withoutApiKey(async () => {
    // Skinny items (no description), exactly as getCompletedOrInReviewItems now
    // projects them. The description is only available via a lazy `wl show`
    // fetch; the bug→feature reclassification below can only happen if that
    // fetched description reaches the keyword classifier.
    const items = [
      { id: 'SA-E2E-1', title: 'Address failing widget', issueType: 'bug', parentId: null },
    ];
    const tmp = mkdtempSync(join(tmpdir(), 'wlshow-'));
    const wlPath = join(tmp, 'wl');
    writeFileSync(
      wlPath,
      '#!/usr/bin/env bash\n'
      + 'case "$1" in\n'
      + "  show) echo '{\"success\":true,\"workItem\":{\"id\":\"SA-E2E-1\",\"description\":\"Add a new feature and implement create support\"}}' ;;\n"
      + '  update) exit 0 ;;\n'
      + '  *) exit 0 ;;\n'
      + 'esac\n',
      { mode: 0o755 },
    );
    const savedPath = process.env.PATH;
    process.env.PATH = `${tmp}:${savedPath}`;
    try {
      const categorized = await categorizeItems(items);
      assert.deepEqual(
        categorized.features,
        ['- Address failing widget (SA-E2E-1)'],
        'the lazily-fetched description should drive the bug→feature reclassification',
      );
      assert.deepEqual(categorized.bugFixes, [], 'item should not remain a bug fix');
    } finally {
      process.env.PATH = savedPath;
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

console.log('\nprior-release digest — both prompts carry the do-not-restate block (SA-0MX9HJ29X007SXE7)\n');

const PRIOR_DIGEST_SAMPLE = '## v2.2.0\nRelease focus: Faster releases.\n- Release notes explain player impact.';
const PRIOR_DIGEST_MARKER = 'Already published — do not restate';

// Explicit `apiKey` (not the env var) keeps these stub tests independent of
// the concurrent env-mutating asyncTests in this script.
const STUB_API_KEY = 'test-key';

function userPromptOf(call) {
  return call.messages.find((m) => m.role === 'user').content;
}

asyncTest('generatePlayerDescription carries the digest block when supplied', async () => {
  const { fetchFn, calls } = createLlmPromptStub('Play co-op with friends.');
  const desc = await generatePlayerDescription(
      { id: 'SA-P1', title: 'Add co-op mode', issueType: 'feature', description: 'Play with friends' },
      { fetchFn, apiKey: STUB_API_KEY, priorReleaseDigest: PRIOR_DIGEST_SAMPLE },
    );
  assert.equal(desc, 'Play co-op with friends.');
  const prompt = userPromptOf(calls[0]);
  assert.ok(prompt.includes(PRIOR_DIGEST_MARKER), 'already-published block present');
  assert.ok(prompt.includes(PRIOR_DIGEST_SAMPLE), 'digest text present');
  assert.match(prompt, /differentiate it by focus area/i);
  assert.match(prompt, /extends\/builds on the earlier one/i);
});

asyncTest('generatePlayerDescription omits the digest block when the digest is empty', async () => {
  const { fetchFn, calls } = createLlmPromptStub('Play co-op with friends.');
  await generatePlayerDescription(
      { id: 'SA-P1', title: 'Add co-op mode', issueType: 'feature', description: 'Play with friends' },
      { fetchFn, apiKey: STUB_API_KEY, priorReleaseDigest: '' },
    );
  const prompt = userPromptOf(calls[0]);
  assert.ok(!prompt.includes(PRIOR_DIGEST_MARKER), 'no prior-work section');
  assert.ok(!prompt.includes('undefined'), 'no undefined text');
});

asyncTest('generateReleaseFocus carries the digest block when supplied and omits it when empty', async () => {
  const categorized = {
      features: ['- Add co-op mode (SA-1)'],
      bugFixes: ['- Fix login crash (SA-2)'],
      other: ['- Update dependencies (SA-3)'],
    };
  const withDigest = createLlmPromptStub('Co-op mode lands.');
  await generateReleaseFocus(categorized, {
      fetchFn: withDigest.fetchFn,
      apiKey: STUB_API_KEY,
      priorReleaseDigest: PRIOR_DIGEST_SAMPLE,
    });
  const prompt = userPromptOf(withDigest.calls[0]);
  assert.ok(prompt.includes(PRIOR_DIGEST_MARKER), 'already-published block present');
  assert.ok(prompt.includes(PRIOR_DIGEST_SAMPLE), 'digest text present');

  const emptyDigest = createLlmPromptStub('Co-op mode lands.');
  await generateReleaseFocus(categorized, {
      fetchFn: emptyDigest.fetchFn,
      apiKey: STUB_API_KEY,
      priorReleaseDigest: '   ',
    });
  const emptyPrompt = userPromptOf(emptyDigest.calls[0]);
  assert.ok(!emptyPrompt.includes(PRIOR_DIGEST_MARKER), 'no prior-work section');
  assert.ok(!emptyPrompt.includes('undefined'), 'no undefined text');
});

asyncTest('categorizeItems forwards the digest to every description prompt', async () => {
  const { fetchFn, calls } = createLlmPromptStub('Player-facing line.');
    await categorizeItems(
      [
        { id: 'SA-P1', title: 'Add co-op mode', issueType: 'feature', description: 'Play with friends', parentId: null },
        { id: 'SA-P2', title: 'Fix login crash', issueType: 'bug', description: 'Stop the crash', parentId: null },
      ],
      { fetchFn, apiKey: STUB_API_KEY, priorReleaseDigest: PRIOR_DIGEST_SAMPLE },
    );
  const descriptionPrompts = calls
    .filter((c) => c.messages.some((m) => m.role === 'system' && /changelog writer/i.test(m.content)))
    .map(userPromptOf);
  assert.equal(descriptionPrompts.length, 2, 'one description prompt per item');
  for (const prompt of descriptionPrompts) {
    assert.ok(prompt.includes(PRIOR_DIGEST_MARKER), 'digest block forwarded');
    assert.ok(prompt.includes(PRIOR_DIGEST_SAMPLE), 'digest text forwarded');
    }
});

asyncTest('no-LLM fallbacks are unchanged even when a digest is supplied', async () => {
  await withoutApiKey(async () => {
    const desc = await generatePlayerDescription(
      { id: 'SA-P1', title: 'Add co-op mode', issueType: 'feature', description: 'Implement co-op support' },
      { priorReleaseDigest: PRIOR_DIGEST_SAMPLE },
    );
    assert.equal(desc, 'Add co-op mode', 'raw title fallback unchanged');
    const focus = await generateReleaseFocus(
      { features: ['- Add co-op mode (SA-1)'], bugFixes: [], other: [] },
      { priorReleaseDigest: PRIOR_DIGEST_SAMPLE },
    );
    assert.equal(focus, null, 'focus omitted without an LLM');
  });
});


console.log('\nshared changelog wording rules (SA-0MX9HJ59D007CEHO)\n');

const WORDING_EXAMPLE_PAIR =
  '"Prevent bar from crashing…" → "Hardened foo to prevent bar from crashing when …"';

asyncTest('both prompts carry the shared wording rules and contrasting example', async () => {
  const item = { id: 'SA-P1', title: 'Add co-op mode', issueType: 'feature', description: 'Play with friends' };
  const categorized = {
    features: ['- Add co-op mode (SA-1)'],
    bugFixes: [],
    other: [],
  };

  const description = createLlmPromptStub('Play co-op with friends.');
  await generatePlayerDescription(item, { fetchFn: description.fetchFn, apiKey: STUB_API_KEY });
  const descriptionPrompt = userPromptOf(description.calls[0]);
  assert.ok(descriptionPrompt.includes(CHANGELOG_WORDING_RULES), 'description prompt carries rule');
  assert.ok(descriptionPrompt.includes(WORDING_EXAMPLE_PAIR), 'description prompt carries example');
  assert.ok(descriptionPrompt.includes('under 100 characters'), 'length cap preserved');
  assert.ok(descriptionPrompt.includes('Do NOT include the work item ID'), 'no work-item IDs preserved');

  const focus = createLlmPromptStub('Co-op mode lands.');
  await generateReleaseFocus(categorized, { fetchFn: focus.fetchFn, apiKey: STUB_API_KEY });
  const focusPrompt = userPromptOf(focus.calls[0]);
  assert.ok(focusPrompt.includes(CHANGELOG_WORDING_RULES), 'focus prompt carries rule');
  assert.ok(focusPrompt.includes(WORDING_EXAMPLE_PAIR), 'focus prompt carries example');
});

console.log('\n--- All generate-changelog logic tests complete ---\n');

// ── CLI invocation test ────────────────────────────────────────────────────

console.log('CLI invocation (via child process):\n');

const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const changelogPath = resolve(repoRoot, 'CHANGELOG.md');

// Only test CLI with --help (no side effects) since the full CLI
// would need `wl` to be available and would modify files.
cliTest('CLI: --help exits with 0', ['--help'], 0);
cliTest('CLI: no args exits with 1', [], 1);

// If wl is available, run a dry-run style test that generates into a temp dir
let wlAvailable = false;
try {
  execSync('wl list --status completed --json 2>/dev/null', { stdio: ['pipe', 'pipe', 'pipe'] });
  wlAvailable = true;
} catch {
  // wl not available in this environment
}

if (wlAvailable) {
  console.log('  (wl CLI detected: running full CLI test)');
  // Temporarily save the real CHANGELOG.md if it exists and restore after
  const hadChangelog = existsSync(changelogPath);
  const savedContent = hadChangelog ? readFileSync(changelogPath, 'utf-8') : null;

  try {
    // Generate a test changelog (strip DEEPSEEK_API_KEY so the CLI uses
    // its deterministic offline fallback paths — no network, no cost)
    const result = spawnSync(
      'node', [
        resolve(dirname(fileURLToPath(import.meta.url)), '../../skill/ship/scripts/release/generate-changelog.js'),
        '0.0.0-test',
      ],
      {
        encoding: 'utf-8',
        cwd: repoRoot,
        env: { ...process.env, DEEPSEEK_API_KEY: '' },
      },
    );

    if (result.status === 0) {
      console.log('  ✓ CLI generates CHANGELOG.md successfully');
    } else {
      console.error(`  ✗ CLI failed with exit code ${result.status}`);
      console.error(`    stderr: ${result.stderr.trim()}`);
      process.exitCode = 1;
    }
  } finally {
    // Restore original CHANGELOG.md if it existed
    if (hadChangelog && savedContent !== null) {
      writeFileSync(changelogPath, savedContent, 'utf-8');
    } else if (existsSync(changelogPath)) {
      // Remove the test-generated file
      try { unlinkSync(changelogPath); } catch {}
    }
  }
} else {
  console.log('  (skipping full CLI test — wl not available in this environment)');
}

console.log('\n');
