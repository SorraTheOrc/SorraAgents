/**
 * Unit tests for the prompt-capturing LLM stub helper and the sample
 * changelog fixture (SA-0MX9HIXZ900932BO).
 *
 * Verifies the helper records the parsed request body (exact user and system
 * prompt text) and returns the stubbed assistant content through the real
 * injectable `fetchFn` boundary in skill/ship/scripts/llm.js — with no live
 * network and no DEEPSEEK_API_KEY. Also pins the shape of the changelog
 * fixture the later digest and prompt tests reuse.
 */

import { describe, test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { readFileSync } from 'node:fs';
import { createLlmPromptStub } from '../helpers/llm-prompt-stub.mjs';

const __filename = fileURLToPath(import.meta.url);
const REPO_ROOT = join(dirname(__filename), '..', '..');
const LLM_MODULE_PATH = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'llm.js');
const FIXTURE_PATH = join(REPO_ROOT, 'tests', 'fixtures', 'changelog-sample.md');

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

const SYSTEM_PROMPT = 'You are a test changelog writer. Respond with one line.';
const USER_PROMPT = 'Title: Add co-op mode\n\nPlayer-facing description:';

describe('createLlmPromptStub', () => {
  test('returns fetchFn and an initially empty calls list', () => {
    const { fetchFn, calls } = createLlmPromptStub('Canned content.');

    assert.equal(typeof fetchFn, 'function', 'fetchFn should be callable');
    assert.deepEqual(calls, [], 'no calls recorded before invocation');
  });

  test('captures exact system and user prompts and returns the canned content via callLlm', async () => {
    // Prove the stub never falls through to the network: global fetch throws.
    const realFetch = globalThis.fetch;
    globalThis.fetch = async () => { throw new Error('live network is forbidden'); };
    try {
      const { callLlm } = await import(LLM_MODULE_PATH);
      const content = 'Stubbed player-facing summary.';
      const { fetchFn, calls } = createLlmPromptStub(content);

      const messages = [
        { role: 'system', content: SYSTEM_PROMPT },
        { role: 'user', content: USER_PROMPT },
      ];
      const result = await callLlm(messages, {
        // Keyless custom endpoint: no DEEPSEEK_API_KEY is set (or needed).
        baseUrl: 'http://localhost:8000/v1',
        model: 'author',
        fetchFn,
      });

      assert.equal(result, content, 'callLlm should return the stubbed content');
      assert.equal(calls.length, 1, 'exactly one request should be captured');
      const body = calls[0];
      assert.equal(body.model, 'author', 'captured body includes the requested model');
      assert.deepEqual(
        body.messages,
        messages,
        'captured messages match the exact system and user prompt text',
      );
      assert.equal(body.messages[0].content, SYSTEM_PROMPT);
      assert.equal(body.messages[1].content, USER_PROMPT);
    } finally {
      globalThis.fetch = realFetch;
    }
  });

  test('records the parsed body of every invocation in call order', async () => {
    const { fetchFn, calls } = createLlmPromptStub('First canned.');
    const request = {
      model: 'deepseek-chat',
      messages: [{ role: 'user', content: 'Prompt one' }],
    };

    await fetchFn('https://example.invalid/chat/completions', {
      method: 'POST',
      body: JSON.stringify(request),
    });
    await fetchFn('https://example.invalid/chat/completions', {
      method: 'POST',
      body: JSON.stringify({
        model: 'deepseek-chat',
        messages: [{ role: 'user', content: 'Prompt two' }],
      }),
    });

    assert.equal(calls.length, 2);
    assert.deepEqual(calls[0], request, 'first invocation parsed and recorded');
    assert.equal(calls[1].messages[0].content, 'Prompt two');
  });

  test('resolves an OpenAI-compatible assistant message', async () => {
    const { fetchFn } = createLlmPromptStub('Hello from the stub.');

    const response = await fetchFn('https://example.invalid/chat/completions', {
      body: JSON.stringify({ messages: [] }),
    });

    assert.equal(response.ok, true);
    const data = await response.json();
    assert.equal(data.choices[0].message.role, 'assistant');
    assert.equal(data.choices[0].message.content, 'Hello from the stub.');
  });
});

describe('changelog-sample fixture', () => {
  const changelog = readFileSync(FIXTURE_PATH, 'utf-8');
  const sections = changelog.split(/^## v/m).slice(1).map((s) => `## v${s}`);

  test('contains at least three published version sections', () => {
    assert.ok(sections.length >= 3, `expected >= 3 sections, got ${sections.length}`);
  });

  test('has a section with a Release focus paragraph, one without, and ID-suffixed bullets', () => {
    assert.ok(
      sections.some((s) => /^> \*\*Release focus:\*\* .+/m.test(s)),
      'one section carries a Release focus paragraph',
    );
    assert.ok(
      sections.some((s) => s.split('\n')[1] && !s.split('\n')[1].startsWith('> **Release focus:**')),
      'one section has no Release focus paragraph',
    );
    assert.ok(
      sections.some((s) => /^- .+ \(SA-[A-Z0-9]+\)$/m.test(s)),
      'one section has bullet entries with trailing (SA-…) ID suffixes',
    );
  });
});
