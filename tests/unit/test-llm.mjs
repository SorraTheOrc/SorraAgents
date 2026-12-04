/**
 * Unit tests for skill/ship/scripts/llm.js (SA-0MUVV6DK0002ISW4,
 * SA-0MX10FLAI002LEBE).
 *
 * Verifies the shared LLM caller contract:
 *   - null when no provider is configured (no key for the default DeepSeek
 *     provider, no fetch attempted)
 *   - null on HTTP error and on network rejection
 *   - assistant content on the success path
 *   - request shape (endpoint, auth, model, defaults, opts overrides)
 *   - provider resolution precedence (explicit opts > env > DeepSeek default)
 *   - local-proxy retargeting via LLM_BASE_URL/LLM_MODEL with an optional key
 *     and no stale DeepSeek auth header
 *
 * The network boundary is injected via opts.fetchFn, so the suite never
 * touches the live DeepSeek API or the local proxy.
 */

import { describe, test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const __filename = fileURLToPath(import.meta.url);
const REPO_ROOT = join(dirname(__filename), '..', '..');
const MODULE_PATH = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'llm.js');

/** Env vars the module reads; saved and cleared around each test. */
const LLM_ENV_KEYS = [
  'DEEPSEEK_API_KEY',
  'LLM_BASE_URL',
  'LLM_MODEL',
  'LLM_API_KEY_ENV',
  'LLM_API_KEY',
  'LLM_TIMEOUT_MS',
];

/** Clear LLM config so each test starts from a blank provider slate. */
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

/** Build a fetchFn stub that records the request and returns assistant content. */
function stubFetch(content) {
  return async (url, options) => {
    stubFetch.lastCall = { url, options };
    return {
      ok: true,
      json: async () => ({ choices: [{ message: { content } }] }),
    };
  };
}

const MESSAGES = [{ role: 'user', content: 'hi' }];

describe('callLlm - graceful fallback', () => {
  test('returns null and does not call fetch with no provider configured', async () => {
    let fetchCalls = 0;
    const { callLlm } = await import(MODULE_PATH);

    const result = await callLlm(MESSAGES, {
      fetchFn: async () => { fetchCalls += 1; return { ok: true, json: async () => ({}) }; },
    });

    assert.equal(result, null, 'no provider should yield null');
    assert.equal(fetchCalls, 0, 'fetch must not be attempted without a provider');
  });

  test('returns null and does not call fetch when only the DeepSeek key is missing', async () => {
    // A custom endpoint is keyless, so without LLM_BASE_URL the DeepSeek
    // default applies and requires DEEPSEEK_API_KEY — no key, no fetch.
    let fetchCalls = 0;
    const { callLlm } = await import(MODULE_PATH);

    const result = await callLlm(MESSAGES, {
      fetchFn: async () => { fetchCalls += 1; return { ok: true, json: async () => ({}) }; },
    });

    assert.equal(result, null, 'missing key should yield null');
    assert.equal(fetchCalls, 0, 'fetch must not be attempted without a key');
  });

  test('returns null on an HTTP error response', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { callLlm } = await import(MODULE_PATH);

    const result = await callLlm(MESSAGES, {
      fetchFn: async () => ({ ok: false, status: 429, statusText: 'Too Many Requests' }),
    });

    assert.equal(result, null, 'non-ok response should yield null');
  });

  test('returns null when the network call rejects', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { callLlm } = await import(MODULE_PATH);

    const result = await callLlm(MESSAGES, {
      fetchFn: async () => { throw new Error('network down'); },
    });

    assert.equal(result, null, 'rejected fetch should yield null');
  });

  test('returns null when the response body has no choices', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { callLlm } = await import(MODULE_PATH);

    const result = await callLlm(MESSAGES, {
      fetchFn: async () => ({ ok: true, json: async () => ({}) }),
    });

    assert.equal(result, null, 'malformed response should yield null');
  });

});

describe('callLlm - success path and request shape', () => {
  test('returns the assistant message content', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const { callLlm } = await import(MODULE_PATH);

    const result = await callLlm(MESSAGES, {
      fetchFn: stubFetch('Hello there'),
    });

    assert.equal(result, 'Hello there', 'should return the raw assistant content');
  });

  test('POSTs to the DeepSeek endpoint with auth, model and default sampling opts', async () => {
    process.env.DEEPSEEK_API_KEY = 'secret-key';
    const { callLlm } = await import(MODULE_PATH);

    const result = await callLlm(MESSAGES, {
      fetchFn: stubFetch('ok'),
    });

    assert.equal(result, 'ok');
    const { url, options } = stubFetch.lastCall;
    assert.equal(url, 'https://api.deepseek.com/chat/completions');
    assert.equal(options.method, 'POST');
    assert.equal(options.headers.Authorization, 'Bearer secret-key');
    assert.equal(options.headers['Content-Type'], 'application/json');

    const body = JSON.parse(options.body);
    assert.equal(body.model, 'deepseek-chat');
    assert.deepEqual(body.messages, MESSAGES, 'messages should be passed through unchanged');
    assert.equal(body.max_tokens, 120, 'default max_tokens should be 120');
    assert.equal(body.temperature, 0.3, 'default temperature should be 0.3');
  });

  test('honours maxTokens and temperature overrides', async () => {
    process.env.DEEPSEEK_API_KEY = 'secret-key';
    const { callLlm } = await import(MODULE_PATH);

    await callLlm(MESSAGES, {
      maxTokens: 10,
      temperature: 0.1,
      fetchFn: stubFetch('ok'),
    });

    const body = JSON.parse(stubFetch.lastCall.options.body);
    assert.equal(body.max_tokens, 10);
    assert.equal(body.temperature, 0.1);
  });
});

describe('callLlm - provider resolution precedence', () => {
  test('DeepSeek defaults apply when nothing is configured (AC1 default fallback)', async () => {
    const { resolveLlmConfig } = await import(MODULE_PATH);

    const config = resolveLlmConfig({});

    assert.equal(config.baseUrl, 'https://api.deepseek.com/chat/completions');
    assert.equal(config.model, 'deepseek-chat');
    assert.equal(config.apiKeyEnv, 'DEEPSEEK_API_KEY');
    assert.equal(config.apiKey, null);
    assert.equal(config.requiresApiKey, true);
    assert.equal(config.timeoutMs, 30000);
  });

  test('environment variable values override DeepSeek defaults (env > default)', async () => {
    process.env.LLM_BASE_URL = 'http://localhost:8000/v1';
    process.env.LLM_MODEL = 'author';
    const { resolveLlmConfig } = await import(MODULE_PATH);

    const config = resolveLlmConfig({});

    assert.equal(config.baseUrl, 'http://localhost:8000/v1/chat/completions');
    assert.equal(config.model, 'author');
    assert.equal(config.apiKeyEnv, 'LLM_API_KEY', 'custom endpoint defaults to generic key env');
    assert.equal(config.requiresApiKey, false, 'a custom endpoint is keyless-capable');
  });

  test('explicit opts override environment values (explicit > env)', async () => {
    process.env.LLM_BASE_URL = 'http://env.example/v1';
    process.env.LLM_MODEL = 'env-model';
    process.env.LLM_API_KEY = 'env-key';
    const { resolveLlmConfig } = await import(MODULE_PATH);

    const config = resolveLlmConfig({
      baseUrl: 'http://opts.example/v1/',
      model: 'opts-model',
      apiKey: 'opts-key',
      apiKeyEnv: 'LLM_API_KEY',
    });

    assert.equal(config.baseUrl, 'http://opts.example/v1/chat/completions');
    assert.equal(config.model, 'opts-model');
    assert.equal(config.apiKey, 'opts-key');
  });

  test('LLM_API_KEY_ENV selects which env var holds the key (explicit env name)', async () => {
    process.env.LLM_API_KEY_ENV = 'MY_CUSTOM_KEY';
    process.env.MY_CUSTOM_KEY = 'custom-env-key';
    const { callLlm } = await import(MODULE_PATH);

    let called = false;
    const result = await callLlm(MESSAGES, {
      fetchFn: async (url, options) => {
        called = true;
        assert.equal(options.headers.Authorization, 'Bearer custom-env-key');
        return { ok: true, json: async () => ({ choices: [{ message: { content: 'ok' } }] }) };
      },
    });

    assert.equal(result, 'ok');
    assert.equal(called, true, 'key resolved via LLM_API_KEY_ENV should be sent');
  });

  test('LLM_TIMEOUT_MS env is used when opts.timeoutMs is absent (env > default)', async () => {
    process.env.LLM_TIMEOUT_MS = '9000';
    const { resolveLlmConfig } = await import(MODULE_PATH);

    assert.equal(resolveLlmConfig({}).timeoutMs, 9000);
    assert.equal(resolveLlmConfig({ timeoutMs: 3000 }).timeoutMs, 3000, 'explicit wins');
  });
});

describe('callLlm - local proxy retargeting (AC2/AC3/AC4)', () => {
  test('POSTs to the proxy /v1/chat/completions with model author and no auth header', async () => {
    process.env.LLM_BASE_URL = 'http://localhost:8000/v1';
    process.env.LLM_MODEL = 'author';
    const { callLlm } = await import(MODULE_PATH);

    const result = await callLlm(MESSAGES, {
      fetchFn: async (url, options) => {
        assert.equal(url, 'http://localhost:8000/v1/chat/completions');
        assert.equal(options.method, 'POST');
        assert.equal(options.headers.Authorization, undefined, 'keyless proxy gets no auth header');
        const body = JSON.parse(options.body);
        assert.equal(body.model, 'author');
        return { ok: true, json: async () => ({ choices: [{ message: { content: 'proxy pitch' } }] }) };
      },
    });

    assert.equal(result, 'proxy pitch', 'keyless proxy call should succeed (key optional)');
  });

  test('a stale DEEPSEEK_API_KEY is not sent to a custom proxy endpoint', async () => {
    process.env.DEEPSEEK_API_KEY = 'stale-deepseek-key';
    process.env.LLM_BASE_URL = 'http://localhost:8000/v1';
    process.env.LLM_MODEL = 'author';
    const { callLlm } = await import(MODULE_PATH);

    let authHeader;
    await callLlm(MESSAGES, {
      fetchFn: async (_url, options) => {
        authHeader = options.headers.Authorization;
        return { ok: true, json: async () => ({ choices: [{ message: { content: 'ok' } }] }) };
      },
    });

    assert.equal(authHeader, undefined, 'stale DeepSeek key must not reach the proxy');
  });

  test('an explicit proxy key is sent when LLM_API_KEY is set', async () => {
    process.env.LLM_BASE_URL = 'http://localhost:8000/v1';
    process.env.LLM_MODEL = 'author';
    process.env.LLM_API_KEY = 'proxy-key';
    const { callLlm } = await import(MODULE_PATH);

    let authHeader;
    await callLlm(MESSAGES, {
      fetchFn: async (_url, options) => {
        authHeader = options.headers.Authorization;
        return { ok: true, json: async () => ({ choices: [{ message: { content: 'ok' } }] }) };
      },
    });

    assert.equal(authHeader, 'Bearer proxy-key');
  });

  test('opts.baseUrl/opts.model/opts.apiKey override env for a proxy call', async () => {
    process.env.LLM_BASE_URL = 'http://env.example/v1';
    process.env.LLM_MODEL = 'env-model';
    const { callLlm } = await import(MODULE_PATH);

    const result = await callLlm(MESSAGES, {
      baseUrl: 'http://localhost:8000/v1/',
      model: 'author',
      apiKey: 'opts-proxy-key',
      fetchFn: async (url, options) => {
        assert.equal(url, 'http://localhost:8000/v1/chat/completions', 'trailing slash is normalised');
        assert.equal(JSON.parse(options.body).model, 'author');
        assert.equal(options.headers.Authorization, 'Bearer opts-proxy-key');
        return { ok: true, json: async () => ({ choices: [{ message: { content: 'ok' } }] }) };
      },
    });

    assert.equal(result, 'ok');
  });
});
