#!/usr/bin/env node

/**
 * llm.js — shared LLM chat-completion caller for the ship skill.
 *
 * Extracted from generate-changelog.js (SA-0MUVV6DK0002ISW4) so that other
 * release-time modules (e.g. discord-notify.js) can reuse the exact same call
 * without importing generate-changelog.js — that module runs `git rev-parse`
 * at import time, which would make it awkward to import from a notification
 * helper.
 *
 * The caller is a **provider-configurable**, OpenAI-compatible chat-completions
 * client (SA-0MX10FLAI002LEBE). By default it talks to the DeepSeek API using
 * `DEEPSEEK_API_KEY`, exactly as before. Setting the local proxy's `author`
 * model retargets both release-time generators (project pitch and release
 * focus) at the proxy without requiring a `DEEPSEEK_API_KEY`:
 *
 *   LLM_BASE_URL=http://localhost:8000/v1 LLM_MODEL=author
 *
 * Resolution precedence is **explicit config (opts) > environment > DeepSeek
 * default** for every axis (base URL, model, API-key env var). The API key is
 * optional for a custom endpoint (the local proxy is keyless) but is still
 * sent as `Authorization: Bearer …` whenever one is resolved for the selected
 * provider.
 *
 * The caller always degrades gracefully: when the key is absent (for the
 * default DeepSeek provider), the request fails, or the response is malformed
 * it returns `null`, letting callers fall back to their non-LLM behaviour. The
 * release path is therefore never blocked by an LLM failure.
 *
 * No runtime dependencies beyond Node.js 18+ built-ins (`fetch`,
 * `AbortSignal`).
 */

/**
 * Default provider configuration (DeepSeek, OpenAI-compatible API). These are
 * the historical hardcoded values and remain the fallback when nothing is
 * configured, so existing installations behave exactly as before.
 */
export const LLM_DEFAULTS = Object.freeze({
  baseUrl: 'https://api.deepseek.com/chat/completions',
  model: 'deepseek-chat',
  apiKeyEnv: 'DEEPSEEK_API_KEY',
  timeoutMs: 30000,
});

/**
 * Generic key env var used for a custom (local proxy) endpoint when no
 * explicit key env var is configured. Keyless proxies simply leave it unset;
 * a stale `DEEPSEEK_API_KEY` from the environment is deliberately ignored for
 * a custom endpoint so it is never sent to a proxy that rejects it.
 */
const PROXY_API_KEY_ENV = 'LLM_API_KEY';

/**
 * Return the first non-empty, trimmed string from the given values, or
 * `undefined` when none qualify. Numbers and other non-strings are ignored.
 *
 * @param {...(string|undefined|null)} values
 * @returns {string|undefined}
 */
function firstNonEmpty(...values) {
  for (const value of values) {
    if (typeof value === 'string' && value.trim() !== '') return value.trim();
  }
  return undefined;
}

/**
 * Coerce a value to a positive finite number, or return `undefined`.
 *
 * @param {*} value
 * @returns {number|undefined}
 */
function positiveNumber(value) {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : undefined;
}

/**
 * Normalise a configured base URL to the chat-completions endpoint.
 *
 * Accepts either a full `/chat/completions` URL (the DeepSeek default) or a
 * `/v1`-suffixed base URL (the local proxy), so the `/v1` path segment is not
 * duplicated: `http://localhost:8000/v1` → `http://localhost:8000/v1/chat/completions`.
 *
 * @param {string} baseUrl
 * @returns {string}
 */
export function normalizeChatCompletionsUrl(baseUrl) {
  const trimmed = String(baseUrl).trim().replace(/\/+$/, '');
  if (/\/chat\/completions$/.test(trimmed)) return trimmed;
  return `${trimmed}/chat/completions`;
}

/**
 * Resolve the effective provider configuration.
 *
 * Precedence for each axis is **explicit opts > environment > DeepSeek
 * default**. The API-key env var name is itself configurable (`LLM_API_KEY_ENV`
 * / `opts.apiKeyEnv`); when unset it stays `DEEPSEEK_API_KEY` for the default
 * DeepSeek provider and falls back to the generic `LLM_API_KEY` for a custom
 * (local proxy) endpoint, so a stale `DEEPSEEK_API_KEY` is never sent to a
 * keyless proxy.
 *
 * @param {{baseUrl?:string, model?:string, apiKeyEnv?:string, apiKey?:string, timeoutMs?:number}} [opts]
 * @param {Record<string,string|undefined>} [env=process.env]
 * @returns {{baseUrl:string, model:string, apiKeyEnv:string, apiKey:string|null, requiresApiKey:boolean, timeoutMs:number}}
 */
export function resolveLlmConfig(opts = {}, env = process.env) {
  const rawBaseUrl = firstNonEmpty(opts.baseUrl, env.LLM_BASE_URL) ?? LLM_DEFAULTS.baseUrl;
  const model = firstNonEmpty(opts.model, env.LLM_MODEL) ?? LLM_DEFAULTS.model;

  const usingDefaultProvider = rawBaseUrl === LLM_DEFAULTS.baseUrl;
  const apiKeyEnv = firstNonEmpty(opts.apiKeyEnv, env.LLM_API_KEY_ENV)
    ?? (usingDefaultProvider ? LLM_DEFAULTS.apiKeyEnv : PROXY_API_KEY_ENV);

  const apiKey = firstNonEmpty(opts.apiKey, env[apiKeyEnv]) ?? null;
  const timeoutMs = positiveNumber(opts.timeoutMs)
    ?? positiveNumber(env.LLM_TIMEOUT_MS)
    ?? LLM_DEFAULTS.timeoutMs;

  return {
    baseUrl: normalizeChatCompletionsUrl(rawBaseUrl),
    model,
    apiKeyEnv,
    apiKey,
    // A custom (proxy) endpoint is keyless-capable; the default DeepSeek
    // provider still requires a key before a request is attempted.
    requiresApiKey: usingDefaultProvider,
    timeoutMs,
  };
}

/**
 * Shared LLM chat-completion caller (provider-configurable, OpenAI-compatible).
 *
 * Returns the assistant message content, or null when a required API key is
 * not configured or the call fails. Callers fall back to their non-LLM
 * behaviour in that case, so the release stays backward-compatible when no
 * provider is available.
 *
 * @param {Array<{role:string, content:string}>} messages - Chat messages.
 * @param {{maxTokens?:number, temperature?:number, fetchFn?:Function,
 *   baseUrl?:string, model?:string, apiKeyEnv?:string, apiKey?:string,
 *   timeoutMs?:number}} opts
 *   Optional overrides. `fetchFn` is an injectable fetch boundary (defaults
 *   to the global `fetch`) used by unit tests to avoid live network calls.
 *   `baseUrl`/`model`/`apiKeyEnv`/`apiKey` override the environment-derived
 *   provider configuration; `timeoutMs` overrides the 30 s request timeout.
 * @returns {Promise<string|null>} Assistant content, or null on fallback.
 */
export async function callLlm(messages, opts = {}) {
  const config = resolveLlmConfig(opts);

  // The default DeepSeek provider needs a key; a custom endpoint is keyless.
  if (config.requiresApiKey && !config.apiKey) return null;

  const fetchFn = opts.fetchFn ?? fetch;

  const headers = { 'Content-Type': 'application/json' };
  // Only send the auth header when a key is resolved for the selected
  // provider — a keyless local proxy must not receive a stale DeepSeek key.
  if (config.apiKey) headers.Authorization = `Bearer ${config.apiKey}`;

  try {
    const response = await fetchFn(config.baseUrl, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        model: config.model,
        messages,
        max_tokens: opts.maxTokens ?? 120,
        temperature: opts.temperature ?? 0.3,
      }),
      signal: AbortSignal.timeout(config.timeoutMs),
    });

    if (!response.ok) {
      throw new Error(`API error: ${response.status} ${response.statusText}`);
    }

    const data = await response.json();
    return data.choices?.[0]?.message?.content ?? null;
  } catch (err) {
    console.error(`[LLM] ${err.message}`);
    return null;
  }
}
