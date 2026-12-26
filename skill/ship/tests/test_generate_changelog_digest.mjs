/**
 * Tests for the prior-release digest extractor in generate-changelog.js
 * (SA-0MX9HJ1CT0091XWO) — mirrored copy of
 * tests/unit/test-generate-changelog-digest.mjs under the ship skill's own
 * test directory.
 *
 * Covers: newest-first ordering, the exported release and character caps,
 * trailing ` (SA-…)` ID-suffix stripping, sections without a release-focus
 * paragraph, sections that contribute nothing, and every empty/missing/
 * unparseable input path. Fully deterministic: no network, no API key, no
 * filesystem writes.
 */

import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const __filename = fileURLToPath(import.meta.url);
const MODULE_PATH = join(dirname(__filename), '..', 'scripts', 'release', 'generate-changelog.js');
const FIXTURE_PATH = join(
  dirname(__filename), '..', '..', '..', 'tests', 'fixtures', 'changelog-sample.md',
);

/** Build a changelog with *count* sections, newest first (v<count>.0.0 ...). */
function changelogWithSections(count, entryFor) {
  const sections = [];
  for (let i = count; i >= 1; i--) {
    sections.push(`## v${i}.0.0 (2026-01-${String(i).padStart(2, '0')})`);
    const entry = entryFor(i);
    if (entry) sections.push(entry);
    sections.push('');
  }
  return `# Changelog\n\n${sections.join('\n')}`;
}

describe('extractPriorReleaseSummaries - bounds are exported constants', () => {
  test('exports the release and character cap as positive numbers', async () => {
    const mod = await import(MODULE_PATH);

    assert.equal(typeof mod.extractPriorReleaseSummaries, 'function');
    assert.equal(typeof mod.PRIOR_RELEASE_DIGEST_MAX_SECTIONS, 'number');
    assert.equal(typeof mod.PRIOR_RELEASE_DIGEST_MAX_CHARS, 'number');
    assert.ok(mod.PRIOR_RELEASE_DIGEST_MAX_SECTIONS > 0);
    assert.ok(mod.PRIOR_RELEASE_DIGEST_MAX_CHARS > 0);
  });
});

describe('extractPriorReleaseSummaries - newest-first ordering', () => {
  test('walks the fixture sections newest-first in document order', async () => {
    const { extractPriorReleaseSummaries } = await import(MODULE_PATH);
    const changelog = readFileSync(FIXTURE_PATH, 'utf-8');

    const digest = extractPriorReleaseSummaries(changelog);

    const i220 = digest.indexOf('## v2.2.0');
    const i210 = digest.indexOf('## v2.1.0');
    const i200 = digest.indexOf('## v2.0.0');
    assert.ok(i220 >= 0 && i210 >= 0 && i200 >= 0, 'all fixture releases appear');
    assert.ok(i220 < i210 && i210 < i200, 'digest is newest-first');

    assert.match(digest, /Release focus: This release makes releases faster/);
    assert.match(digest, /Release notes now explain the player impact/);
    assert.match(digest, /Added a co-op lobby so friends can play together\./);
  });

  test('strips trailing (SA-…) ID suffixes from collected entries', async () => {
    const { extractPriorReleaseSummaries } = await import(MODULE_PATH);
    const changelog = [
      '# Changelog',
      '',
      '## v1.0.0 (2026-01-01)',
      '> **Release focus:** A clearer release. (SA-FOCUS1)',
      '### Features',
      '- Added a feature. (SA-ABC123)',
      '- Another feature (SA-0MX9HJ1CT0091XWO)',
      '',
    ].join('\n');

    const digest = extractPriorReleaseSummaries(changelog);

    assert.match(digest, /Release focus: A clearer release\.$/m);
    assert.match(digest, /- Added a feature\.$/m);
    assert.match(digest, /- Another feature$/m);
    assert.ok(!/SA-[A-Z0-9]+/.test(digest), 'no ID suffix survives');
  });
});

describe('extractPriorReleaseSummaries - caps', () => {
  test('caps the digest to the most recent releases', async () => {
    const { extractPriorReleaseSummaries, PRIOR_RELEASE_DIGEST_MAX_SECTIONS } =
      await import(MODULE_PATH);
    const total = PRIOR_RELEASE_DIGEST_MAX_SECTIONS + 3;
    const changelog = changelogWithSections(total, (i) => `- Change ${i}.`);

    const digest = extractPriorReleaseSummaries(changelog);
    const headings = digest.match(/^## v/gm) || [];

    assert.equal(headings.length, PRIOR_RELEASE_DIGEST_MAX_SECTIONS);
    assert.ok(digest.includes(`## v${total}.0.0`), 'newest release kept');
    assert.ok(
      digest.includes(`## v${total - PRIOR_RELEASE_DIGEST_MAX_SECTIONS + 1}.0.0`),
      'oldest kept release is the cap boundary',
    );
    assert.ok(!digest.includes('## v1.0.0'), 'oldest releases dropped');
  });

  test('caps total characters deterministically', async () => {
    const { extractPriorReleaseSummaries, PRIOR_RELEASE_DIGEST_MAX_CHARS } =
      await import(MODULE_PATH);
    const entry = '- ' + 'x'.repeat(80);
    const changelog = changelogWithSections(1, (i) => {
      const bullets = [];
      for (let b = 0; b < 50; b++) bullets.push(`${entry} ${i}-${b}`);
      return bullets.join('\n');
    });

    const first = extractPriorReleaseSummaries(changelog);
    const second = extractPriorReleaseSummaries(changelog);

    assert.ok(first.length > 0, 'some entries survive');
    assert.ok(
      first.length <= PRIOR_RELEASE_DIGEST_MAX_CHARS,
      `digest length ${first.length} must not exceed cap ${PRIOR_RELEASE_DIGEST_MAX_CHARS}`,
    );
    assert.equal(first, second, 'truncation is deterministic');
    assert.ok(!first.includes('undefined') && !first.includes('null'));
  });
});

describe('extractPriorReleaseSummaries - section shapes', () => {
  test('a section without a focus paragraph still contributes its bullets', async () => {
    const { extractPriorReleaseSummaries } = await import(MODULE_PATH);
    const changelog = [
      '## v1.1.0 (2026-02-01)',
      '### Features',
      '- Bullets without a focus paragraph.',
      '',
      '## v1.0.0 (2026-01-01)',
      '> **Release focus:** Has a focus.',
      '- Older bullet.',
      '',
    ].join('\n');

    const digest = extractPriorReleaseSummaries(changelog);

    assert.match(digest, /- Bullets without a focus paragraph\./);
    assert.match(digest, /Release focus: Has a focus\./);
    const v11Block = digest.slice(
      digest.indexOf('## v1.1.0'),
      digest.indexOf('## v1.0.0'),
    );
    assert.ok(!v11Block.includes('Release focus:'), 'no fabricated focus line');
  });

  test('a section with neither focus nor bullets contributes nothing', async () => {
    const { extractPriorReleaseSummaries } = await import(MODULE_PATH);
    const changelog = [
      '## v2.0.0 (2026-03-01)',
      '### Features',
      '',
      '## v1.0.0 (2026-01-01)',
      '- Real content.',
      '',
    ].join('\n');

    const digest = extractPriorReleaseSummaries(changelog);

    assert.ok(!digest.includes('## v2.0.0'), 'empty section omitted');
    assert.match(digest, /## v1\.0\.0/);
    assert.match(digest, /- Real content\./);
  });
});

describe('extractPriorReleaseSummaries - degradation on empty/missing input', () => {
  const EMPTY_INPUTS = [
    ['undefined', undefined],
    ['null', null],
    ['empty string', ''],
    ['whitespace only', '   \n\t  \r\n'],
    ['number', 42],
    ['object', { changelog: '## v1.0.0\n- x' }],
    ['array', ['## v1.0.0', '- x']],
    ['markdown without release headings', '# Changelog\n\nJust prose, no releases.\n'],
    ['only empty release section', '## v1.0.0 (2026-01-01)\n\n'],
  ];

  for (const [label, input] of EMPTY_INPUTS) {
    test(`returns '' for ${label}`, async () => {
      const { extractPriorReleaseSummaries } = await import(MODULE_PATH);

      const digest = extractPriorReleaseSummaries(input);

      assert.equal(digest, '');
      assert.equal(typeof digest, 'string');
    });
  }

  test('never emits the literal text undefined or null', async () => {
    const { extractPriorReleaseSummaries } = await import(MODULE_PATH);
    const inputs = [
      undefined,
      null,
      '',
      '## v1.0.0\n> **Release focus:**\n- bullet\n',
    ];

    for (const input of inputs) {
      const digest = extractPriorReleaseSummaries(input);
      assert.ok(!digest.includes('undefined'));
      assert.ok(!digest.includes('null'));
    }
  });

  test('runs without an API key or network (pure helper)', async () => {
    const saved = process.env.DEEPSEEK_API_KEY;
    delete process.env.DEEPSEEK_API_KEY;
    try {
      const { extractPriorReleaseSummaries } = await import(MODULE_PATH);
      const digest = extractPriorReleaseSummaries('## v1.0.0\n- Offline bullet.\n');
      assert.match(digest, /- Offline bullet\./);
    } finally {
      if (saved === undefined) delete process.env.DEEPSEEK_API_KEY;
      else process.env.DEEPSEEK_API_KEY = saved;
    }
  });
});
