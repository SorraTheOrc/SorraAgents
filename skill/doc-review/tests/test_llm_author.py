"""Tests for the author-model contract: resolution, override, no fallback."""

from __future__ import annotations

import subprocess

import llm_author
import pytest


def test_default_model_is_local_proxy_author() -> None:
    resolved = llm_author.resolve_model(None, env={})
    assert resolved == {"model": "Local Proxy/author", "source": "default"}


def test_env_override_then_cli_override() -> None:
    env = {"DOC_REVIEW_MODEL": "Local Proxy/other"}
    assert llm_author.resolve_model(None, env=env) == {
        "model": "Local Proxy/other",
        "source": "env",
    }
    assert llm_author.resolve_model("Local Proxy/cli", env=env) == {
        "model": "Local Proxy/cli",
        "source": "cli",
    }


def test_resolve_timeout_defaults_to_a_reasoning_model_budget() -> None:
    assert llm_author.DEFAULT_TIMEOUT >= 600
    assert llm_author.resolve_timeout({}) == llm_author.DEFAULT_TIMEOUT


def test_resolve_timeout_honours_env_override_and_ignores_invalid() -> None:
    assert llm_author.resolve_timeout({"DOC_REVIEW_TIMEOUT": "1200"}) == 1200.0
    assert llm_author.resolve_timeout({"DOC_REVIEW_TIMEOUT": " 45.5 "}) == 45.5
    for bad in ("", "abc", "0", "-5"):
        assert (
            llm_author.resolve_timeout({"DOC_REVIEW_TIMEOUT": bad})
            == llm_author.DEFAULT_TIMEOUT
        )


def test_author_client_uses_the_resolved_timeout() -> None:
    client = llm_author.AuthorClient(env={"DOC_REVIEW_TIMEOUT": "777"})
    assert client.timeout == 777.0


def test_wire_model_strips_proxy_provider_prefix() -> None:
    assert llm_author.wire_model_name("Local Proxy/author") == "author"
    assert llm_author.wire_model_name("deepseek-chat") == "deepseek-chat"


def test_normalize_chat_url() -> None:
    assert (
        llm_author.normalize_chat_url("http://proxy:8000/v1")
        == "http://proxy:8000/v1/chat/completions"
    )
    assert (
        llm_author.normalize_chat_url("http://proxy:8000")
        == "http://proxy:8000/v1/chat/completions"
    )
    assert (
        llm_author.normalize_chat_url("http://proxy/v1/chat/completions")
        == "http://proxy/v1/chat/completions"
    )


def test_complete_sends_author_wire_model_and_returns_content() -> None:
    seen = {}

    def transport(url, payload, timeout):
        seen["url"] = url
        seen["payload"] = payload
        return {"choices": [{"message": {"content": "rewritten prose"}}]}

    client = llm_author.AuthorClient(
        base_url="http://proxy:8000/v1",
        env={},
        transport=transport,
    )
    answer = client.complete("Rewrite this", system="system prompt")

    assert answer == "rewritten prose"
    assert seen["url"] == "http://proxy:8000/v1/chat/completions"
    assert seen["payload"]["model"] == "author"
    assert seen["payload"]["messages"][0]["role"] == "system"


def test_empty_content_is_retried_before_failing() -> None:
    responses = [
        {"choices": [{"message": {"content": "", "reasoning_content": "thinking"}}]},
        {"choices": [{"message": {"content": '{"edits": []}'}}]},
    ]
    calls = []

    def transport(url, payload, timeout):
        calls.append(payload)
        return responses[len(calls) - 1]

    client = llm_author.AuthorClient(
        base_url="http://proxy:8000/v1", env={}, transport=transport
    )
    assert client.complete("Go") == '{"edits": []}'
    assert len(calls) == 2


def test_persistent_empty_content_raises_after_bounded_retries() -> None:
    calls = []

    def transport(url, payload, timeout):
        calls.append(payload)
        return {"choices": [{"message": {"content": "   "}}]}

    client = llm_author.AuthorClient(
        base_url="http://proxy:8000/v1", env={}, transport=transport
    )
    with pytest.raises(llm_author.AuthorError):
        client.complete("Go")
    assert len(calls) == llm_author.MAX_EMPTY_CONTENT_ATTEMPTS


def test_unreachable_author_raises_no_fallback() -> None:
    def failing(url, payload, timeout):
        raise OSError("connection refused")

    client = llm_author.AuthorClient(env={}, transport=failing)
    with pytest.raises(llm_author.AuthorUnreachableError):
        client.complete("Rewrite")


def test_malformed_author_response_raises() -> None:
    client = llm_author.AuthorClient(
        env={}, transport=lambda url, payload, timeout: {"choices": []}
    )
    with pytest.raises(llm_author.AuthorError):
        client.complete("Rewrite")


def test_spawned_pi_pins_the_author_model_in_argv() -> None:
    captured = {}

    def runner(argv, **kwargs):
        captured["argv"] = argv
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout='{"message": {"content": [{"type": "text", "text": "ok"}]}}\n',
            stderr="",
        )

    output = llm_author.spawn_pi_author("prompt text", env={}, runner=runner)

    assert output == "ok"
    assert captured["argv"][:5] == [
        "pi",
        "-p",
        "--mode",
        "json",
        "--model",
    ]
    assert captured["argv"][5] == "Local Proxy/author"
    assert captured["argv"][6] == "prompt text"


def test_spawned_pi_failure_raises_without_fallback() -> None:
    def runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

    with pytest.raises(llm_author.AuthorUnreachableError):
        llm_author.spawn_pi_author("prompt", env={}, runner=runner)
