/**
 * Prompt-capturing stub for the injectable `fetchFn` LLM boundary
 * (SA-0MX9HIXZ900932BO).
 *
 * Purpose: give changelog, digest and prompt tests a deterministic offline
 * stand-in for the OpenAI-compatible chat-completions endpoint used by
 * `skill/ship/scripts/llm.js`. Each invocation parses the request body and
 * records it in `calls`, so a test can assert the exact system and user
 * prompt text that production code sent, while every call resolves a canned
 * OpenAI-compatible assistant message.
 *
 * This helper **never touches the network**: it performs no `fetch`, opens no
 * socket, never falls through to the global `fetch`, and requires no API key
 * (no `DEEPSEEK_API_KEY`).
 *
 * Import by relative path from tests under `tests/unit/` or `tests/node/`:
 * `import { createLlmPromptStub } from '../helpers/llm-prompt-stub.mjs';`
 */

/** Default assistant content resolved when none is supplied. */
export const DEFAULT_LLM_STUB_CONTENT = 'Stubbed assistant response.';

/**
 * Create a prompt-capturing LLM fetch stub.
 *
 * @param {string} [content=DEFAULT_LLM_STUB_CONTENT] Assistant message content
 *   returned by every call (placed at `choices[0].message.content`).
 * @returns {{ fetchFn: Function, calls: Array<object> }}
 *   `fetchFn` is the injectable `fetch` boundary (pass as `opts.fetchFn`);
 *   `calls` holds the parsed request body of every invocation, in call order.
 */
export function createLlmPromptStub(content = DEFAULT_LLM_STUB_CONTENT) {
  const calls = [];

  /**
   * Offline fetch stand-in: record the parsed request body and resolve a
   * canned OpenAI-compatible chat-completions response.
   *
   * @param {string} _url Request URL (ignored — no network I/O).
   * @param {{body?: string|object}} [init] Fetch options whose `body` is the
   *   JSON chat-completions request payload.
   * @returns {Promise<{ok: boolean, status: number, statusText: string,
   *   json: () => Promise<object>}>}
   */
  const fetchFn = async (_url, init = {}) => {
    const rawBody = init.body;
    const body = typeof rawBody === 'string'
      ? JSON.parse(rawBody)
      : (rawBody && typeof rawBody === 'object' ? rawBody : {});
    calls.push(body);

    return {
      ok: true,
      status: 200,
      statusText: 'OK',
      json: async () => ({
        choices: [{ message: { role: 'assistant', content } }],
      }),
    };
  };

  return { fetchFn, calls };
}
