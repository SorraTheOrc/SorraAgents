/**
 * Unit tests for release-focus generation in
 * skill/ship/scripts/release/generate-changelog.js (SA-0MUVWKZQL0089GCB).
 *
 * Covers: focus generated from the categorised items and emitted as a
 * `> **Release focus:** …` marker directly under the version heading, focus
 * omitted when the LLM is unavailable, sentence clamping to 1–3 sentences,
 * and preservation of the existing changelog structure.
 *
 * The LLM boundary is injected via opts.fetchFn (no live network, no API key
 * required at rest).
 */

import { describe, test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { readFileSync } from 'node:fs';
import { createLlmPromptStub } from '../helpers/llm-prompt-stub.mjs';

const __filename = fileURLToPath(import.meta.url);
const REPO_ROOT = join(dirname(__filename), '..', '..');
const MODULE_PATH = join(
  REPO_ROOT,
  'skill', 'ship', 'scripts', 'release', 'generate-changelog.js',
);

/** A fetch stub returning a fixed assistant message. */
function stubFetch(content) {
  return async () => ({
    ok: true,
    json: async () => ({ choices: [{ message: { content } }] }),
  });
}

const CATEGORIZED = {
  features: ['- Add co-op mode (SA-1)'],
  bugFixes: ['- Fix login crash (SA-2)'],
  other: ['- Update dependencies (SA-3)'],
};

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

describe('generateReleaseFocus - LLM success and failure', () => {
  test('returns the LLM focus when the call succeeds', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { generateReleaseFocus } = await import(MODULE_PATH);

    const focus = await generateReleaseFocus(CATEGORIZED, {
      fetchFn: stubFetch('This release adds co-op mode and fixes a login crash.'),
    });

    assert.equal(
      focus,
      'This release adds co-op mode and fixes a login crash.',
      'focus should be the trimmed LLM content',
    );
  });

  test('returns null when no API key is configured', async () => {
    delete process.env.DEEPSEEK_API_KEY;
    const { generateReleaseFocus } = await import(MODULE_PATH);

    let called = false;
    const focus = await generateReleaseFocus(CATEGORIZED, {
      fetchFn: async () => { called = true; return { ok: true, json: async () => ({}) }; },
    });

    assert.equal(focus, null, 'missing key should yield null');
    assert.equal(called, false, 'fetch must not run without a key');
  });

  test('returns null when the LLM call fails', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { generateReleaseFocus } = await import(MODULE_PATH);

    const focus = await generateReleaseFocus(CATEGORIZED, {
      fetchFn: async () => { throw new Error('network down'); },
    });

    assert.equal(focus, null, 'failed LLM call should yield null');
  });

  test('returns null when there are no categorised items', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { generateReleaseFocus } = await import(MODULE_PATH);

    const focus = await generateReleaseFocus(
      { features: [], bugFixes: [], other: [] },
      { fetchFn: stubFetch('Should not be used.') },
    );

    assert.equal(focus, null, 'no items should yield null without an LLM call');
  });

  test('clamps an over-long focus to at most three sentences', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { generateReleaseFocus, RELEASE_FOCUS_MAX_SENTENCES } =
      await import(MODULE_PATH);

    const focus = await generateReleaseFocus(CATEGORIZED, {
      fetchFn: stubFetch('One. Two. Three. Four. Five.'),
    });

    assert.equal(focus, 'One. Two. Three.', 'focus should be clamped to 3 sentences');
    assert.equal(RELEASE_FOCUS_MAX_SENTENCES, 3);
  });

  test('generates a non-empty focus via the local proxy author model (SA-0MX10FLAI002LEBE)', async () => {
    process.env.LLM_BASE_URL = 'http://localhost:8000/v1';
    process.env.LLM_MODEL = 'author';
    // No DEEPSEEK_API_KEY: the proxy is keyless.
    const { generateReleaseFocus } = await import(MODULE_PATH);

    let requestUrl;
    const focus = await generateReleaseFocus(CATEGORIZED, {
      fetchFn: async (url) => {
        requestUrl = url;
        return { ok: true, json: async () => ({ choices: [{ message: { content: 'This release adds co-op mode and fixes a login crash.' } }] }) };
      },
    });

    assert.equal(requestUrl, 'http://localhost:8000/v1/chat/completions');
    assert.equal(focus, 'This release adds co-op mode and fixes a login crash.');
  });
});

describe('generateReleaseSection - focus marker placement and structure', () => {
  test('emits the release-focus marker directly under the version heading', async () => {
    const { generateReleaseSection } = await import(MODULE_PATH);

    const section = generateReleaseSection(
      '0.2.0', '2026-10-06', CATEGORIZED, 'Co-op mode lands.',
    );
    const lines = section.split('\n');

    assert.equal(lines[0], '## v0.2.0 (2026-10-06)', 'first line is the version heading');
    assert.equal(lines[1], '> **Release focus:** Co-op mode lands.', 'marker directly under the heading');
  });

  test('preserves the existing feature/bug-fix/other structure alongside the marker', async () => {
    const { generateReleaseSection } = await import(MODULE_PATH);

    const section = generateReleaseSection(
      '0.2.0', '2026-10-06', CATEGORIZED, 'Co-op mode lands.',
    );

    assert.ok(section.includes('### Features'), 'Features section preserved');
    assert.ok(section.includes('- Add co-op mode (SA-1)'));
    assert.ok(section.includes('### Bug Fixes'), 'Bug Fixes section preserved');
    assert.ok(section.includes('- Fix login crash (SA-2)'));
    assert.ok(section.includes('### Other'), 'Other section preserved');
    assert.ok(section.includes('- Update dependencies (SA-3)'));
  });

  test('omits the marker and renders the section unchanged when focus is null', async () => {
    const { generateReleaseSection } = await import(MODULE_PATH);

    const section = generateReleaseSection('0.2.0', '2026-10-06', CATEGORIZED);

    assert.ok(!section.includes('Release focus'), 'no marker when focus is absent');
    assert.ok(section.startsWith('## v0.2.0 (2026-10-06)\n### Features'), 'heading followed straight by sections');
  });
});

describe('shared changelog wording rules (SA-0MX9HJ59D007CEHO)', () => {
  const ITEM = {
    id: 'SA-P1',
    title: 'Add co-op mode',
    issueType: 'feature',
    description: 'Play with friends',
  };
  const EXAMPLE_PAIR =
    '"Prevent bar from crashing…" → "Hardened foo to prevent bar from crashing when …"';

  function userPrompt(call) {
    return call.messages.find((m) => m.role === 'user').content;
  }

  test('exports one shared wording-rules constant with the framing rule and one example pair', async () => {
    const { CHANGELOG_WORDING_RULES } = await import(MODULE_PATH);

    assert.equal(typeof CHANGELOG_WORDING_RULES, 'string');
    assert.match(CHANGELOG_WORDING_RULES, /name the area that changed/i);
    assert.match(CHANGELOG_WORDING_RULES, /outcome as intent/i);
    assert.match(CHANGELOG_WORDING_RULES, /absolute outcome\/status claim/i);
    for (const forbidden of ['"Prevent bar from crashing"', '"X no longer fails"', '"now always works"']) {
      assert.ok(
        CHANGELOG_WORDING_RULES.includes(forbidden),
        `names the forbidden shape ${forbidden}`,
      );
    }
    assert.ok(CHANGELOG_WORDING_RULES.includes(EXAMPLE_PAIR), 'carries the contrasting example pair');
    assert.equal((CHANGELOG_WORDING_RULES.match(/Hardened foo/g) || []).length, 1,
      'exactly one contrasting example');
    assert.equal((CHANGELOG_WORDING_RULES.match(/→/g) || []).length, 1,
      'exactly one before/after arrow');
  });

  test('module defines the example once and both prompts use the shared constant', async () => {
    const source = readFileSync(MODULE_PATH, 'utf-8');

    assert.equal((source.match(/Hardened foo/g) || []).length, 1,
      'example literal is not duplicated in the module');
    assert.equal((source.match(/export const CHANGELOG_WORDING_RULES/g) || []).length, 1,
      'exactly one exported wording-rules constant');
    assert.equal((source.match(/\$\{CHANGELOG_WORDING_RULES\}/g) || []).length, 2,
      'constant interpolated into both prompts');
  });

  test('generatePlayerDescription prompt carries the rule, example and existing text constraints', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { generatePlayerDescription, CHANGELOG_WORDING_RULES } = await import(MODULE_PATH);
    const { fetchFn, calls } = createLlmPromptStub('Play co-op with friends.');

    await generatePlayerDescription(ITEM, { fetchFn });

    const prompt = userPrompt(calls[0]);
    assert.ok(prompt.includes(CHANGELOG_WORDING_RULES), 'rule text present verbatim');
    assert.ok(prompt.includes(EXAMPLE_PAIR), 'contrasting example present');
    assert.ok(prompt.includes('player-friendly'), 'player-facing wording preserved');
    assert.ok(prompt.includes('under 100 characters'), 'length cap preserved');
    assert.ok(prompt.includes('Do NOT include the work item ID'), 'no work-item IDs preserved');
    assert.ok(prompt.includes('UK English'), 'UK English constraint present');
  });

  test('generateReleaseFocus prompt carries the same rule, example and focus instruction', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { generateReleaseFocus, CHANGELOG_WORDING_RULES } = await import(MODULE_PATH);
    const { fetchFn, calls } = createLlmPromptStub('Co-op mode lands.');

    await generateReleaseFocus(CATEGORIZED, { fetchFn });

    const prompt = userPrompt(calls[0]);
    assert.ok(prompt.includes(CHANGELOG_WORDING_RULES), 'rule text present verbatim');
    assert.ok(prompt.includes(EXAMPLE_PAIR), 'contrasting example present');
    assert.ok(prompt.includes('Release focus (1-3 sentences):'), 'focus instruction preserved');
  });

  test('preserves UK English spelling and the 1–3 sentence focus clamp', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const {
      generateReleaseFocus, CHANGELOG_WORDING_RULES, RELEASE_FOCUS_MAX_SENTENCES,
    } = await import(MODULE_PATH);

    assert.doesNotMatch(
      CHANGELOG_WORDING_RULES,
      /\b(behavior|color|organi[sz]e|summari[sz]e|recogni[sz]e)\b/i,
      'shared rule uses UK English spelling',
    );
    assert.equal(RELEASE_FOCUS_MAX_SENTENCES, 3, 'focus sentence cap unchanged');

    const focus = await generateReleaseFocus(CATEGORIZED, {
      fetchFn: stubFetch('One. Two. Three. Four. Five.'),
    });
    assert.equal(focus, 'One. Two. Three.', 'focus clamp unchanged');
  });
});
