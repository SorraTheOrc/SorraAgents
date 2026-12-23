"""Tests for the explicit Local Proxy model metadata in the tracked config.

The Local Proxy (`http://192.168.0.199:8000/v1`) serves `plan`, `code` and
`author`, all routed to the same upstream Qwen model. Pi falls back to
`maxTokens: 16384` and `contextWindow: 128000` when a model entry carries
neither, so the tracked config declares both explicitly (SA-0MY02WG8G002L4H7):

* ``contextWindow: 256000`` — per operator decision; this aligns pi's
  context accounting with the declared window, it does **not** enlarge the
  upstream Qwen window (the proxy still performs server-side compaction at
  ~88k/120k tokens).
* ``maxTokens: 65536`` — live-probed against the proxy on 2026-12-23:
  chat completions with ``max_tokens: 65536`` returned ``finish_reason:
  stop`` for all three model ids (probe evidence recorded in a work-item
  comment).

These tests pin the values so a later edit cannot silently drop them.
"""

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MODELS_JSON = REPO_ROOT / ".pi-config" / "agent" / "models.json"

EXPECTED_CONTEXT_WINDOW = 256000
EXPECTED_MAX_TOKENS = 65536

# All three served ids share the same upstream (probe responses reported
# model "Qwen" for each), so all three carry the declared metadata.
LOCAL_PROXY_MODEL_IDS = ("plan", "code", "author")


def load_models_config():
    return json.loads(MODELS_JSON.read_text(encoding="utf-8"))


def local_proxy_models():
    models = load_models_config()["providers"]["Local Proxy"]["models"]
    return {model["id"]: model for model in models}


def test_local_proxy_code_entry_declares_context_window_and_max_tokens():
    """AC (SA-A0MY02WXYV00349V9): the code entry's metadata is pinned."""
    code = local_proxy_models()["code"]
    assert code.get("contextWindow") == EXPECTED_CONTEXT_WINDOW, (
        "Local Proxy code contextWindow was dropped or changed; "
        f"expected {EXPECTED_CONTEXT_WINDOW}"
    )
    assert code.get("maxTokens") == EXPECTED_MAX_TOKENS, (
        "Local Proxy code maxTokens was dropped or changed; "
        f"expected {EXPECTED_MAX_TOKENS} (live-probed against the proxy)"
    )


def test_local_proxy_plan_and_author_share_the_declared_metadata():
    """plan/author route to the same upstream, so they carry the same values."""
    models = local_proxy_models()
    for model_id in LOCAL_PROXY_MODEL_IDS:
        model = models[model_id]
        assert model.get("contextWindow") == EXPECTED_CONTEXT_WINDOW, (
            f"Local Proxy {model_id} contextWindow must be "
            f"{EXPECTED_CONTEXT_WINDOW} (shared upstream)"
        )
        assert model.get("maxTokens") == EXPECTED_MAX_TOKENS, (
            f"Local Proxy {model_id} maxTokens must be {EXPECTED_MAX_TOKENS} "
            "(shared upstream, live-probed)"
        )


def test_local_proxy_metadata_values_are_sane():
    """Guard against a future edit reintroducing the 16k output ceiling."""
    for model in local_proxy_models().values():
        max_tokens = model.get("maxTokens")
        context_window = model.get("contextWindow")
        assert isinstance(max_tokens, int) and max_tokens >= 32768, (
            "maxTokens must be an explicit, probed value above the pi "
            "default of 16384"
        )
        assert isinstance(context_window, int) and context_window > 0
        assert max_tokens < context_window