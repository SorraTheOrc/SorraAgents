"""Hermetic tests for the shared headless-safe extension allow-list.

Parent epic SA-0MXXYFQ2A005MPIS (implementation child SA-0MXXZO5Y200553MX):
``skill/shared/headless_extensions.py`` is the single shared definition the
audit runner and the implement-skill driven-child spawners use to load the
ContextHub ``local-preference`` extension via an explicit ``-e`` flag under
``--no-extensions``. These tests pin the resolution contract and the
admission-wait bound the runners account for; nothing here spawns a live Pi
or proxy.
"""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from shared.headless_extensions import (
    ADMISSION_MAX_WAIT_ENV,
    CONTEXTHUB_ROOT_ENV,
    DEFAULT_ADMISSION_MAX_WAIT_SECONDS,
    FORBIDDEN_HEADLESS_EXTENSION_MARKERS,
    LOCAL_PREFERENCE_ENV,
    LOCAL_PREFERENCE_RELATIVE_PATH,
    local_preference_extension_argv,
    resolve_admission_max_wait_seconds,
    resolve_local_preference_extension,
)


def _fake_contexthub_checkout(tmp_path: Path) -> Path:
    """A ContextHub checkout carrying the local-preference extension."""
    root = tmp_path / "ContextHub"
    extension = root / LOCAL_PREFERENCE_RELATIVE_PATH
    extension.parent.mkdir(parents=True)
    extension.write_text("// fake local-preference extension\n", encoding="utf-8")
    return root

#: The local-preference knob the runners forward to children.
LOCAL_PREFERENCE_KNOB = LOCAL_PREFERENCE_ENV


def _fake_checkout(tmp_path: Path) -> Path:
    """A ContextHub checkout containing the local-preference extension."""
    root = tmp_path / "ContextHub"
    extension = root / LOCAL_PREFERENCE_RELATIVE_PATH
    extension.parent.mkdir(parents=True)
    extension.write_text(
        "// fake local-preference extension (test fixture)\n",
        encoding="utf-8",
    )
    return root


class TestLocalPreferenceResolution:
    """``HERDR_CONTEXTHUB_ROOT`` resolution, fail-open on every miss."""

    def test_resolves_under_the_declared_checkout(self, tmp_path):
        root = _fake_checkout(tmp_path)

        resolved = resolve_local_preference_extension(
            {CONTEXTHUB_ROOT_ENV: str(root)},
        )

        assert resolved == root / LOCAL_PREFERENCE_RELATIVE_PATH

    def test_reads_os_environ_by_default(self, tmp_path, monkeypatch):
        root = _fake_checkout(tmp_path)
        monkeypatch.setenv(CONTEXTHUB_ROOT_ENV, str(root))

        assert resolve_local_preference_extension() == (
            root / LOCAL_PREFERENCE_RELATIVE_PATH
        )

    def test_skips_when_the_declared_checkout_lacks_the_extension(
        self, tmp_path,
    ):
        """A declared checkout without the file is a logged skip, never a
        hard failure (fail-open)."""
        empty_root = tmp_path / "no-such-checkout"
        empty_root.mkdir()

        assert resolve_local_preference_extension(
            {CONTEXTHUB_ROOT_ENV: str(empty_root)},
        ) is None

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_skips_when_the_env_is_unset_or_blank(self, tmp_path, value):
        env = {} if value is None else {CONTEXTHUB_ROOT_ENV: value}

        assert resolve_local_preference_extension(env) is None


class TestLocalPreferenceArgv:
    """The ``-e`` argv pair mirrors the resolution (fail-open)."""

    def test_argv_pair_when_resolved(self, tmp_path):
        root = _fake_checkout(tmp_path)

        argv = local_preference_extension_argv({CONTEXTHUB_ROOT_ENV: str(root)})

        assert argv == ["-e", str(root / LOCAL_PREFERENCE_RELATIVE_PATH)]

    def test_argv_empty_when_skipped(self, tmp_path):
        empty_root = tmp_path / "no-such-checkout"
        empty_root.mkdir()

        assert local_preference_extension_argv(
            {CONTEXTHUB_ROOT_ENV: str(empty_root)},
        ) == []


class TestAdmissionWaitBound:
    """The admission-wait bound the runners keep their budgets above."""

    def test_default_when_unset(self):
        assert resolve_admission_max_wait_seconds({}) == (
            DEFAULT_ADMISSION_MAX_WAIT_SECONDS
        )
        assert DEFAULT_ADMISSION_MAX_WAIT_SECONDS == 300

    def test_env_override(self):
        assert resolve_admission_max_wait_seconds(
            {ADMISSION_MAX_WAIT_ENV: "45"},
        ) == 45

    @pytest.mark.parametrize("value", ["not-a-number", "0", "-5"])
    def test_invalid_or_non_positive_falls_back_to_the_default(self, value):
        assert resolve_admission_max_wait_seconds(
            {ADMISSION_MAX_WAIT_ENV: value},
        ) == DEFAULT_ADMISSION_MAX_WAIT_SECONDS


class TestHazardMarkers:
    """The forbidden-module list names the known ``turn_end`` hazards."""

    def test_known_turn_end_modules_are_forbidden(self):
        assert FORBIDDEN_HEADLESS_EXTENSION_MARKERS == (
            "Worklog",
            "proxy-sse-signals",
            "leaked-tool-call",
        )


class TestAuditStallFloor:
    """The audit stall-abort threshold never sits below the admission wait.

    A ``local-preferred`` call's admission wait produces no output; a stall
    threshold below it would misdiagnose a legitimate deferral as a stall
    (parent epic SA-0MXXYFQ2A005MPIS AC3).
    """

    @staticmethod
    def _capture_stall_timeout(
        monkeypatch, tmp_path, *, stall_env, admission_env, load_extension,
    ):
        from audit.scripts import audit_runner as mod

        monkeypatch.delenv(ADMISSION_MAX_WAIT_ENV, raising=False)
        if admission_env is not None:
            monkeypatch.setenv(ADMISSION_MAX_WAIT_ENV, admission_env)
        if stall_env is None:
            monkeypatch.delenv("AUDIT_STALL_TIMEOUT", raising=False)
        else:
            monkeypatch.setenv("AUDIT_STALL_TIMEOUT", stall_env)
        # The stall floor only engages when the allow-list extension is
        # actually loaded (that is the thing that waits).
        monkeypatch.delenv(CONTEXTHUB_ROOT_ENV, raising=False)
        if load_extension:
            monkeypatch.setenv(
                CONTEXTHUB_ROOT_ENV, str(_fake_contexthub_checkout(tmp_path)),
            )

        captured: dict = {}

        def _fake_communicate(process, cmd, effective_timeout, stall_timeout):
            captured["stall"] = stall_timeout
            return ("", "")

        process = mock.MagicMock()
        stream = (
            '{"type": "agent_end", "messages": [{"role": "assistant",'
            ' "content": \'{"verdict": "met", "evidence": "ok"}\'}]}'
        )
        process.communicate.return_value = (stream, "")
        with (
            mock.patch.object(
                mod.subprocess, "Popen", return_value=process,
            ),
            mock.patch.object(
                mod, "_communicate_with_stall", side_effect=_fake_communicate,
            ),
        ):
            mod._call_pi("test prompt", model="test-model")
        assert captured
        return captured["stall"]

    def test_stall_threshold_floors_at_the_default_admission_bound(
        self, monkeypatch, tmp_path,
    ):
        # With the extension loaded, a deliberately tiny stall threshold is
        # floored up to the default admission bound (300 s), never left below.
        assert self._capture_stall_timeout(
            monkeypatch, tmp_path,
            stall_env="5", admission_env=None, load_extension=True,
        ) == DEFAULT_ADMISSION_MAX_WAIT_SECONDS

    def test_stall_threshold_above_the_bound_is_preserved(
        self, monkeypatch, tmp_path,
    ):
        assert self._capture_stall_timeout(
            monkeypatch, tmp_path,
            stall_env="600", admission_env=None, load_extension=True,
        ) == 600

    def test_lowered_admission_bound_still_floors_the_stall_threshold(
        self, monkeypatch, tmp_path,
    ):
        # An operator-lowered admission bound (10 s) still floors a 5 s
        # stall threshold up to 10 s — the two budgets stay consistent.
        assert self._capture_stall_timeout(
            monkeypatch, tmp_path,
            stall_env="5", admission_env="10", load_extension=True,
        ) == 10

    def test_unloaded_extension_leaves_the_stall_threshold_untouched(
        self, monkeypatch, tmp_path,
    ):
        # No allow-list extension means no admission wait, so the operator's
        # stall threshold is honoured exactly (fail-open: no silent widening).
        assert self._capture_stall_timeout(
            monkeypatch, tmp_path,
            stall_env="5", admission_env=None, load_extension=False,
        ) == 5