/**
 * Node-suite check that the prompt-capturing stub helper is importable by
 * relative path from `tests/node/` and captures prompts through production
 * code (SA-0MX9HIXZ900932BO).
 *
 * No live network and no DEEPSEEK_API_KEY: the helper is the injectable
 * `fetchFn` boundary passed to generateReleaseFocus.
 */

import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { createLlmPromptStub } from '../helpers/llm-prompt-stub.mjs';

const __filename = fileURLToPath(import.meta.url);
const REPO_ROOT = join(dirname(__filename), '..', '..');
const MODULE_PATH = join(
  REPO_ROOT,
  'skill', 'ship', 'scripts', 'release', 'generate-changelog.js',
);

const LLM_ENV_KEYS = [
  'DEEPSEEK_API_KEY', 'LLM_BASE_URL', 'LLM_MODEL', 'LLM_API_KEY_ENV',
  'LLM_API_KEY', 'LLM_TIMEOUT_MS',
];

describe('llm-prompt-stub import from tests/node/', () => {
  test('captures the release-focus system and user prompts without an API key', async () => {
    const savedEnv = {};
    for (const key of LLM_ENV_KEYS) {
      savedEnv[key] = process.env[key];
      delete process.env[key];
    }
    process.env.LLM_BASE_URL = 'http://localhost:8000/v1';
    process.env.LLM_MODEL = 'author';
    try {
      const { generateReleaseFocus } = await import(MODULE_PATH);
      const { fetchFn, calls } = createLlmPromptStub('Canned release focus.');

      const focus = await generateReleaseFocus(
        { features: ['- Add co-op mode (SA-1)'], bugFixes: [], other: [] },
        { fetchFn },
      );

      assert.equal(focus, 'Canned release focus.');
      assert.equal(calls.length, 1, 'one request captured');
      assert.equal(calls[0].messages[0].role, 'system');
      assert.match(calls[0].messages[0].content, /release-notes editor/i);
      assert.match(calls[0].messages[1].content, /Add co-op mode/);
    } finally {
      for (const key of LLM_ENV_KEYS) {
        if (savedEnv[key] === undefined) delete process.env[key];
        else process.env[key] = savedEnv[key];
      }
    }
  });
});
