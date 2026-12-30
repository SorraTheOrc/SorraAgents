"""Author-model client for the doc-review skill.

All judgement and all prose the skill writes run on the local proxy's
``author`` model — doc review is authoring work, not code analysis. Two call
paths are supported:

* **In-process** (:class:`AuthorClient`) — a keyless OpenAI-compatible
  chat-completions caller modelled on ``skill/ship/scripts/llm.js``: the
  resolved model is sent as ``author`` (the ``Local Proxy/`` prefix selects
  the proxy, not a wire model name) and no API key is required.
* **Spawned** (:func:`spawn_pi_author`) — a ``pi -p --mode json`` call pinned
  exactly as ``audit_runner.py`` pins ``Local Proxy/plan``:
  ``pi -p --mode json --model "Local Proxy/author" ...``.

Model resolution precedence is **explicit CLI value > ``DOC_REVIEW_MODEL`` >
``LLM_MODEL`` (the shared ship caller's variable, e.g. ``LLM_MODEL=author``) >
default ``Local Proxy/author``**. There is **no silent fallback**: any
transport error, non-2xx status, malformed response or missing content raises
:class:`AuthorUnreachableError` (or the narrower :class:`AuthorError`) so the
skill stops, restores the tree and exits non-zero rather than half-rewriting
documentation with an unintended model.
"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

DEFAULT_MODEL = "Local Proxy/author"
MODEL_ENV = "DOC_REVIEW_MODEL"
#: Shared model variable also honoured (skill/ship/scripts/llm.js reads it).
SHARED_MODEL_ENV = "LLM_MODEL"
BASE_URL_ENV = "DOC_REVIEW_BASE_URL"
FALLBACK_BASE_URL_ENV = "LLM_BASE_URL"
DEFAULT_BASE_URL = "http://192.168.0.199:8000/v1"
TIMEOUT_ENV = "DOC_REVIEW_TIMEOUT"
DEFAULT_TIMEOUT = 900.0
#: Total attempts when the model returns empty (reasoning-only) content.
MAX_EMPTY_CONTENT_ATTEMPTS = 3

PROXY_PROVIDER_PREFIX = "Local Proxy/"


class AuthorError(RuntimeError):
    """A call to the author model failed (malformed response, empty content)."""


class AuthorUnreachableError(AuthorError):
    """The author model could not be reached or refused the request."""


def resolve_model(
    cli_model: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Resolve the model and its precedence source."""
    environ = os.environ if env is None else env
    if cli_model and cli_model.strip():
        return {"model": cli_model.strip(), "source": "cli"}
    from_env = str(environ.get(MODEL_ENV, "") or "").strip()
    if from_env:
        return {"model": from_env, "source": "env"}
    shared_env = str(environ.get(SHARED_MODEL_ENV, "") or "").strip()
    if shared_env:
        return {"model": shared_env, "source": f"env:{SHARED_MODEL_ENV}"}
    return {"model": DEFAULT_MODEL, "source": "default"}


def resolve_base_url(env: Mapping[str, str] | None = None) -> str:
    """Resolve the proxy base URL (doc-review env, then LLM_BASE_URL)."""
    environ = os.environ if env is None else env
    for key in (BASE_URL_ENV, FALLBACK_BASE_URL_ENV):
        value = str(environ.get(key, "") or "").strip()
        if value:
            return value
    return DEFAULT_BASE_URL


def resolve_timeout(env: Mapping[str, str] | None = None) -> float:
    """Resolve the author-call timeout (seconds).

    ``DOC_REVIEW_TIMEOUT`` (a positive float) overrides the default; an empty
    or invalid value falls back to :data:`DEFAULT_TIMEOUT`. The default leaves
    room for a reasoning model to produce the edit payload.
    """
    environ = os.environ if env is None else env
    raw = str(environ.get(TIMEOUT_ENV, "") or "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    return DEFAULT_TIMEOUT


def normalize_chat_url(base_url: str) -> str:
    """Normalise a base URL to its chat-completions endpoint."""
    trimmed = str(base_url).strip().rstrip("/")
    if trimmed.endswith("/chat/completions"):
        return trimmed
    if trimmed.endswith("/v1"):
        return trimmed + "/chat/completions"
    return trimmed + "/v1/chat/completions"


def wire_model_name(model: str) -> str:
    """Return the model name sent to the OpenAI-compatible endpoint.

    The local proxy is addressed as ``Local Proxy/<name>`` throughout the
    skill surface (mirroring ``audit_runner.py``'s ``Local Proxy/plan``); the
    proxy's chat-completions API takes the bare ``<name>``.
    """
    if model.startswith(PROXY_PROVIDER_PREFIX):
        return model[len(PROXY_PROVIDER_PREFIX) :]
    return model


def _urllib_transport(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        status = getattr(response, "status", 200)
        text = response.read().decode("utf-8")
        if status >= 400:
            raise AuthorUnreachableError(
                f"Author endpoint {url} returned HTTP {status}"
            )
        return json.loads(text) if text.strip() else {}


class AuthorClient:
    """Keyless chat-completions client pinned to the ``author`` model."""

    def __init__(
        self,
        model: str | None = None,
        *,
        base_url: str | None = None,
        env: Mapping[str, str] | None = None,
        transport: Callable[[str, dict[str, Any], float], dict[str, Any]] | None = None,
        timeout: float | None = None,
    ) -> None:
        resolved = resolve_model(model, env)
        self.model = resolved["model"]
        self.model_source = resolved["source"]
        self.base_url = resolve_base_url(env) if base_url is None else base_url
        self.endpoint = normalize_chat_url(self.base_url)
        self._transport = transport or _urllib_transport
        self.timeout = resolve_timeout(env) if timeout is None else timeout
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int | None = None,
    ) -> str:
        """Send one completion request; raise on any failure (no fallback)."""
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload: dict[str, Any] = {
            "model": wire_model_name(self.model),
            "messages": messages,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        for _attempt in range(MAX_EMPTY_CONTENT_ATTEMPTS):
            self.calls.append({"endpoint": self.endpoint, "payload": payload})
            try:
                response = self._transport(self.endpoint, payload, self.timeout)
            except AuthorError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                raise AuthorUnreachableError(
                    f"Author model {self.model!r} is unreachable at "
                    f"{self.endpoint}: {exc}"
                ) from exc
            if not isinstance(response, Mapping):
                raise AuthorError(
                    f"Author model {self.model!r} returned a non-object response"
                )
            try:
                content = response["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                raise AuthorError(
                    f"Author model {self.model!r} returned a malformed response "
                    "without choices[0].message.content"
                ) from exc
            if not isinstance(content, str):
                raise AuthorError(
                    f"Author model {self.model!r} returned non-string content"
                )
            if content.strip():
                return content
        raise AuthorError(
            f"Author model {self.model!r} returned empty content after "
            f"{MAX_EMPTY_CONTENT_ATTEMPTS} attempt(s)"
        )


def spawn_pi_author(
    prompt: str,
    *,
    model: str | None = None,
    env: Mapping[str, str] | None = None,
    pi_bin: str = "pi",
    cwd: str | None = None,
    timeout: float | None = None,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> str:
    """Run a spawned ``pi`` call pinned to the resolved author model.

    The argv mirrors ``audit_runner.py``'s pinning of ``Local Proxy/plan``:
    ``pi -p --mode json --model "<model>" <prompt>``.
    """
    resolved = resolve_model(model, env)
    argv = [pi_bin, "-p", "--mode", "json", "--model", resolved["model"], prompt]
    run = runner or subprocess.run
    try:
        proc = run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AuthorUnreachableError(
            f"Could not spawn pi with author model {resolved['model']!r}: {exc}"
        ) from exc
    if proc.returncode != 0:
        raise AuthorUnreachableError(
            f"Author model {resolved['model']!r} spawn failed "
            f"(exit {proc.returncode}): {(proc.stderr or '').strip()[:500]}"
        )
    text = extract_pi_text(proc.stdout or "")
    if not text.strip():
        raise AuthorError(
            f"Author model {resolved['model']!r} produced no text output"
        )
    return text


def extract_pi_text(stdout: str) -> str:
    """Extract concatenated assistant text from ``pi --mode json`` stdout."""
    chunks: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            chunks.append(line)
            continue
        message = event.get("message") if isinstance(event, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    chunk = part.get("text")
                    if isinstance(chunk, str):
                        chunks.append(chunk)
        elif isinstance(content, str):
            chunks.append(content)
    return "".join(chunks)
