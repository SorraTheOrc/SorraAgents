/**
 * Tests for feeding the prior-release digest into both changelog text
 * generators (SA-0MX9HJ29X007SXE7) — mirrored copy of
 * tests/unit/test-generate-changelog-prior-digest-prompt.mjs under the ship
 * skill's own test directory.
 *
 * Covers:
 * - `generatePlayerDescription(item, opts)` and `generateReleaseFocus(categorized, opts)`
 *   emit an "Already published — do not restate" instruction block only when
 *   the digest is non-empty, and otherwise leave the prompt unchanged (no
 *   prior-work section, no `undefined` text).
 * - The block tells the model to differentiate restated work by focus area or
 *   to say the new change extends/builds on the earlier one.
 * - `categorizeItems(items, opts)` forwards the digest to every description
 *   prompt, and all three functions keep their existing call signatures.
 * - Missing/empty digest, unreadable CHANGELOG.md and LLM failures degrade to
 *   today's behaviour (raw title for entries, focus omitted).
 * - `main()` reads CHANGELOG.md once, logs the digest size to stderr and
 *   preserves existing sections when prepending the new one.
 *
 * The LLM boundary is stubbed via the injectable `fetchFn` (no network, no
 * live API key, no filesystem writes outside a throwaway temp directory).
 */

import { describe, test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import {
  mkdtempSync, mkdirSync, writeFileSync, readFileSync, existsSync, rmSync, chmodSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { spawnSync } from 'node:child_process';
import { createLlmPromptStub } from '../../../tests/helpers/llm-prompt-stub.mjs';

const __filename = fileURLToPath(import.meta.url);
const MODULE_PATH = join(dirname(__filename), '..', 'scripts', 'release', 'generate-changelog.js');
const SCRIPT_PATH = MODULE_PATH;
const FIXTURE_PATH = join(
  dirname(__filename), '..', '..', '..', 'tests', 'fixtures', 'changelog-sample.md',
);

const LLM_ENV_KEYS = [
  'DEEPSEEK_API_KEY', 'LLM_BASE_URL', 'LLM_MODEL', 'LLM_API_KEY_ENV',
  'LLM_API_KEY', 'LLM_TIMEOUT_MS',
];

let savedEnv;
beforeEach(() => {
  savedEnv = {};
  for (const key of LLM_ENV_KEYS) {
    savedEnv[key] = process.env[key];
    delete process.env[key];
  }
});
afterEach(() => {
  for (const key of LLM_ENV_KEYS) {
    if (savedEnv[key] === undefined) delete process.env[key];
    else process.env[key] = savedEnv[key];
  }
});

const DIGEST = '## v2.2.0\nRelease focus: Faster releases.\n- Release notes explain player impact.';
const MARKER = 'Already published — do not restate';

const ITEM = {
  id: 'SA-P1',
  title: 'Add co-op mode',
  issueType: 'feature',
  description: 'Play with friends',
};

const CATEGORIZED = {
  features: ['- Add co-op mode (SA-1)'],
  bugFixes: ['- Fix login crash (SA-2)'],
  other: ['- Update dependencies (SA-3)'],
};

/** User prompt text of the last captured LLM call. */
function lastUserPrompt(calls) {
  const call = calls[calls.length - 1];
  const user = call.messages.find((m) => m.role === 'user');
  return user ? user.content : '';
}

describe('generatePlayerDescription - prior-release digest instruction', () => {
  test('includes the digest and the do-not-restate guidance when supplied', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { generatePlayerDescription } = await import(MODULE_PATH);
    const { fetchFn, calls } = createLlmPromptStub('Play co-op with friends.');

    const result = await generatePlayerDescription(ITEM, {
      fetchFn,
      priorReleaseDigest: DIGEST,
    });

    assert.equal(result, 'Play co-op with friends.');
    assert.equal(calls.length, 1, 'one description request');
    const prompt = lastUserPrompt(calls);
    assert.ok(prompt.includes(MARKER), 'carries the already-published instruction block');
    assert.ok(prompt.includes(DIGEST), 'carries the digest text verbatim');
    assert.match(prompt, /differentiate it by focus area/i, 'offers the focus-area differentiation');
    assert.match(prompt, /extends\/builds on the earlier one/i, 'offers the extends/builds phrasing');
    assert.ok(prompt.includes('Title: Add co-op mode'), 'existing prompt content preserved');
  });

  for (const [label, value] of [
    ['undefined', undefined],
    ['empty', ''],
    ['whitespace-only', '   \n  '],
  ]) {
    test(`omits the prior-work block when the digest is ${label}`, async () => {
      process.env.DEEPSEEK_API_KEY = 'test-key';
      const { generatePlayerDescription } = await import(MODULE_PATH);
      const { fetchFn, calls } = createLlmPromptStub('Play co-op with friends.');

      await generatePlayerDescription(ITEM, { fetchFn, priorReleaseDigest: value });

      const prompt = lastUserPrompt(calls);
      assert.ok(!prompt.includes(MARKER), 'no prior-work section');
      assert.ok(!prompt.includes('undefined'), 'no undefined text in prompt');
      assert.ok(prompt.includes('Player-facing description:'), 'existing prompt preserved');
    });
  }

  test('keeps the raw-title fallback when no API key is configured', async () => {
    const { generatePlayerDescription } = await import(MODULE_PATH);
    let called = false;
    const fetchFn = async () => { called = true; throw new Error('must not be called'); };

    const result = await generatePlayerDescription(ITEM, {
      fetchFn,
      priorReleaseDigest: DIGEST,
    });

    assert.equal(result, 'Add co-op mode', 'raw title fallback unchanged');
    assert.equal(called, false, 'no request without an API key');
  });

  test('keeps the raw-title fallback when the LLM call fails', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { generatePlayerDescription } = await import(MODULE_PATH);

    const result = await generatePlayerDescription(ITEM, {
      fetchFn: async () => { throw new Error('network down'); },
      priorReleaseDigest: DIGEST,
    });

    assert.equal(result, 'Add co-op mode', 'raw title fallback unchanged on failure');
  });
});

describe('generateReleaseFocus - prior-release digest instruction', () => {
  test('includes the digest and the do-not-restate guidance when supplied', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { generateReleaseFocus } = await import(MODULE_PATH);
    const { fetchFn, calls } = createLlmPromptStub('Co-op mode lands.');

    const focus = await generateReleaseFocus(CATEGORIZED, {
      fetchFn,
      priorReleaseDigest: DIGEST,
    });

    assert.equal(focus, 'Co-op mode lands.');
    const prompt = lastUserPrompt(calls);
    assert.ok(prompt.includes(MARKER), 'carries the already-published instruction block');
    assert.ok(prompt.includes(DIGEST), 'carries the digest text verbatim');
    assert.match(prompt, /differentiate it by focus area/i);
    assert.match(prompt, /extends\/builds on the earlier one/i);
    assert.ok(prompt.includes('Release focus (1-3 sentences):'), 'existing prompt preserved');
  });

  for (const [label, value] of [
    ['undefined', undefined],
    ['empty', ''],
    ['whitespace-only', '  '],
  ]) {
    test(`omits the prior-work block when the digest is ${label}`, async () => {
      process.env.DEEPSEEK_API_KEY = 'test-key';
      const { generateReleaseFocus } = await import(MODULE_PATH);
      const { fetchFn, calls } = createLlmPromptStub('Co-op mode lands.');

      await generateReleaseFocus(CATEGORIZED, { fetchFn, priorReleaseDigest: value });

      const prompt = lastUserPrompt(calls);
      assert.ok(!prompt.includes(MARKER), 'no prior-work section');
      assert.ok(!prompt.includes('undefined'), 'no undefined text in prompt');
    });
  }

  test('omits the focus (null) without an API key even with a digest', async () => {
    const { generateReleaseFocus } = await import(MODULE_PATH);
    let called = false;
    const focus = await generateReleaseFocus(CATEGORIZED, {
      fetchFn: async () => { called = true; return { ok: true, json: async () => ({}) }; },
      priorReleaseDigest: DIGEST,
    });

    assert.equal(focus, null, 'focus omitted without a key');
    assert.equal(called, false, 'fetch must not run without a key');
  });

  test('omits the focus (null) when the LLM call fails with a digest', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { generateReleaseFocus } = await import(MODULE_PATH);

    const focus = await generateReleaseFocus(CATEGORIZED, {
      fetchFn: async () => { throw new Error('network down'); },
      priorReleaseDigest: DIGEST,
    });

    assert.equal(focus, null, 'focus omitted on LLM failure');
  });
});

describe('categorizeItems - forwards the prior-release digest', () => {
  test('every description prompt carries the digest, existing signatures still work', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { categorizeItems } = await import(MODULE_PATH);
    const { fetchFn, calls } = createLlmPromptStub('Player-facing line.');

    const items = [
      { id: 'SA-P1', title: 'Add co-op mode', issueType: 'feature', description: 'Play with friends', parentId: null },
      { id: 'SA-P2', title: 'Fix login crash', issueType: 'bug', description: 'Stop the crash', parentId: null },
    ];

    await categorizeItems(items, { fetchFn, priorReleaseDigest: DIGEST });

    const descriptionCalls = calls.filter((c) =>
      c.messages.some((m) => m.role === 'system' && /changelog writer/i.test(m.content)));
    assert.equal(descriptionCalls.length, 2, 'one description prompt per item');
    for (const call of descriptionCalls) {
      const user = call.messages.find((m) => m.role === 'user').content;
      assert.ok(user.includes(MARKER), 'description prompt carries the block');
      assert.ok(user.includes(DIGEST), 'description prompt carries the digest');
    }
  });

  test('remains callable with its current signature (no digest, no opts)', async () => {
    delete process.env.DEEPSEEK_API_KEY;
    const { categorizeItems } = await import(MODULE_PATH);

    const categorized = await categorizeItems([
      { id: 'SA-P1', title: 'Add co-op mode', issueType: 'feature', description: 'Play with friends', parentId: null },
    ]);

    assert.deepEqual(categorized.features, ['- Add co-op mode (SA-P1)']);
  });
});

describe('main() - reads CHANGELOG.md once and logs digest size', () => {
  const tempDirs = [];
  afterEach(() => {
    for (const dir of tempDirs) rmSync(dir, { recursive: true, force: true });
    tempDirs.length = 0;
  });

  /** Create a throwaway git repo with a stub `wl` on PATH. */
  function makeTempRepo({ changelog } = {}) {
    const dir = mkdtempSync(join(tmpdir(), 'changelog-digest-main-'));
    tempDirs.push(dir);
    const git = spawnSync('git', ['init', '-q'], { cwd: dir, encoding: 'utf-8' });
    assert.equal(git.status, 0, `git init failed: ${git.stderr}`);
    if (changelog !== undefined) {
      writeFileSync(join(dir, 'CHANGELOG.md'), changelog, 'utf-8');
    }
    const binDir = join(dir, 'fakebin');
    mkdirSync(binDir);
    const wlPath = join(binDir, 'wl');
    writeFileSync(
      wlPath,
      '#!/usr/bin/env bash\n'
      + 'case "$1" in\n'
      + '  list) echo \'{"workItems":[{"id":"SA-T1","title":"Add co-op mode","issueType":"feature","parentId":null}]}\' ;;\n'
      + '  show) echo \'{"success":true,"workItem":{"id":"SA-T1","description":"Play with friends"}}\' ;;\n'
      + '  update) exit 0 ;;\n'
      + '  *) exit 0 ;;\n'
      + 'esac\n',
      { mode: 0o755 },
    );
    return { dir, binDir };
  }

  function runCli(dir, binDir) {
    const env = { ...process.env, PATH: `${binDir}:${process.env.PATH}`, DEEPSEEK_API_KEY: '' };
    for (const key of LLM_ENV_KEYS) {
      if (key !== 'DEEPSEEK_API_KEY') delete env[key];
    }
    return spawnSync('node', [SCRIPT_PATH, '9.9.9'], {
      cwd: dir, encoding: 'utf-8', env,
    });
  }

  test('logs digest entries and characters and preserves earlier releases', () => {
    const fixture = readFileSync(FIXTURE_PATH, 'utf-8');
    const { dir, binDir } = makeTempRepo({ changelog: fixture });

    const result = runCli(dir, binDir);

    assert.equal(result.status, 0, `CLI failed: ${result.stderr}`);
    const match = /Prior-release digest: (\d+) entr(?:y|ies), (\d+) characters/.exec(result.stderr);
    assert.ok(match, 'digest size logged to stderr');
    assert.ok(Number(match[1]) > 0, 'at least one digest entry reported');
    assert.ok(Number(match[2]) > 0, 'non-zero digest character count reported');

    const written = readFileSync(join(dir, 'CHANGELOG.md'), 'utf-8');
    assert.ok(written.includes('## v9.9.9'), 'new release section prepended');
    assert.ok(written.includes('## v2.2.0 (2026-12-10)'), 'earlier release section preserved');
  });

  test('missing CHANGELOG.md degrades to an empty digest without failing the release', () => {
    const { dir, binDir } = makeTempRepo();

    const result = runCli(dir, binDir);

    assert.equal(result.status, 0, `CLI failed: ${result.stderr}`);
    assert.match(
      result.stderr,
      /Prior-release digest: 0 entries, 0 characters/,
      'empty digest logged when CHANGELOG.md is missing',
    );
    assert.ok(existsSync(join(dir, 'CHANGELOG.md')), 'new CHANGELOG.md created');
  });

  test('unreadable CHANGELOG.md degrades without failing or overwriting it', () => {
    const fixture = readFileSync(FIXTURE_PATH, 'utf-8');
    const { dir, binDir } = makeTempRepo({ changelog: fixture });
    const changelogPath = join(dir, 'CHANGELOG.md');
    chmodSync(changelogPath, 0o000);

    const result = runCli(dir, binDir);

    chmodSync(changelogPath, 0o644);
    assert.equal(result.status, 0, `CLI should not fail the release: ${result.stderr}`);
    assert.match(result.stderr, /Prior-release digest: 0 entries, 0 characters/);
    assert.match(result.stderr, /could not read CHANGELOG\.md/);
    assert.equal(
      readFileSync(changelogPath, 'utf-8'),
      fixture,
      'existing changelog must not be overwritten when it could not be read',
    );
  });
});
