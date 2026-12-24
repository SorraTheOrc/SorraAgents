"""Tests for the implement skill's driven child-session spawn command.

``implement.py drive`` spawns a fresh Pi session per child via
``_default_session_spawner``. That command MUST construct extensions-disabled
child sessions so a globally installed ``turn_end`` extension cannot trigger
Pi core's ``_dispatchTurnEndBoundary`` error (``Extension error (<boundary>):
turn_end could not resolve the persisted assistant entry ID``) and flood the
child's captured stderr (SA-0MUY9PYBD009Y7J5).

These tests exercise ``_default_session_spawner`` directly, patching the two
external boundaries (``_resolve_pi_bin`` for binary discovery and
``subprocess.run`` for the process spawn) so no real ``pi`` session is
started. They assert observable command construction via the captured
``subprocess.run`` arguments.

The pane-driven transport (SA-0MVPHYIIE002OBC8) is covered at the end of the
module: the Herdr CLI boundary is faked with
``skill/shared/tests/fake_herdr_cli.py``, so the split → start → prompt argv,
the env isolation and the opt-in selection matrix are all asserted without a
live Herdr session.

The final section pins the per-child lock's *lifetime* (parent epic
SA-0MVXWMVTH007MNJR AC5): the driver must hold the child's lock for the whole
spawned session, exposed to that session as ``IMPLEMENT_CHILD_LOCK_TOKEN``,
and release it once the session exits. The assertions run synchronously
inside an injectable fake spawner that ``phase_drive`` awaits — no sleep, no
clock.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

from shared.work_item_lock import ENV_LOCK_TOKEN, WorkItemLock, lock_file_path

from skill.implement.scripts import implement as impl_mod
from skill.implement.scripts.implement import _default_session_spawner
from skill.shared.tests import fake_herdr_cli as fake

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

#: Sentinel: an omitted ``model`` must not be forwarded to the spawner (so the
#: "caller omits the pair" backward-compatibility case stays observable).
_UNSET = object()


class _FakeCompleted:
    """Minimal ``subprocess.CompletedProcess`` stand-in."""

    def __init__(
        self,
        stdout: str = "",
        stderr: str = "",
        returncode: int = 0,
    ):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _spawn(
    *,
    child_id: str = "SA-CHILD",
    verbose: bool = False,
    pi_bin: str | None = "/usr/local/bin/pi",
    proc: _FakeCompleted | None = None,
    raises: Exception | None = None,
    model: object = _UNSET,
):
    """Invoke ``_default_session_spawner`` with external boundaries patched.

    Returns a ``(result, captured)`` tuple where *captured* exposes the
    ``subprocess.run`` command and keyword arguments for assertion. A
    non-sentinel *model* is forwarded as the resolved ``provider/model`` pair
    the F4 slice adds to the spawner signature
    (SA-0MWOVCDJ50076081).
    """
    captured: dict = {}

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        if raises is not None:
            raise raises
        return proc or _FakeCompleted()

    spawn_kwargs: dict = {}
    if model is not _UNSET:
        spawn_kwargs["model"] = model

    with (
        patch(
            "skill.implement.scripts.implement._resolve_pi_bin",
            return_value=pi_bin,
        ),
        patch(
            "skill.implement.scripts.implement.subprocess.run",
            side_effect=_fake_run,
        ),
    ):
        result = _default_session_spawner(
            child_id,
            worktree_path="/tmp/wt",
            timeout=3600,
            env={"PATH": "/usr/local/bin"},
            verbose=verbose,
            **spawn_kwargs,
        )

    return result, captured


def _expected_cmd(child_id: str, *, verbose: bool = False) -> list[str]:
    """The canonical extensions-disabled child-session command."""
    cmd = [
        "/usr/local/bin/pi",
        "-p",
        f"/skill:implement {child_id}",
        "--approve",
        "--no-extensions",
        "-e",
        str(impl_mod._confinement_extension_path()),
    ]
    if verbose:
        cmd.append("--verbose")
    return cmd


# ---------------------------------------------------------------------------
# 1. Extension isolation is present in the spawned command (AC1)
# ---------------------------------------------------------------------------


class TestExtensionsDisabled:
    """The child-session command must disable extension discovery."""

    def test_command_includes_no_extensions_with_core_flags(self):
        """``-p``, the ``/skill:implement <id>`` prompt, ``--approve`` and
        ``--no-extensions`` are all present, in canonical order."""
        result, captured = _spawn(child_id="SA-CHILD")
        assert result["success"] is True
        cmd = captured["cmd"]
        assert "--no-extensions" in cmd
        assert "-p" in cmd
        assert "/skill:implement SA-CHILD" in cmd
        assert "--approve" in cmd
        assert cmd == _expected_cmd("SA-CHILD")

    def test_no_extensions_immediately_follows_approve(self):
        """The flag is placed alongside the other isolation flags (not after
        ``--verbose``) so it cannot be lost when verbose output is enabled."""
        _result, captured = _spawn(child_id="SA-CHILD", verbose=True)
        cmd = captured["cmd"]
        assert cmd.index("--no-extensions") == cmd.index("--approve") + 1

    # Regression guard: this is the "mutation" test. If a future edit removes
    # ``--no-extensions`` from ``_default_session_spawner`` the exact-equality
    # assertion below fails, making the isolation regression visible.
    def test_removing_no_extensions_would_break_the_command_contract(self):
        """A command built without ``--no-extensions`` must not match the
        contract the spawner produces — proving the flag is load-bearing."""
        contract = _expected_cmd("SA-CHILD")
        mutated = [arg for arg in contract if arg != "--no-extensions"]

        _result, captured = _spawn(child_id="SA-CHILD")

        assert captured["cmd"] == contract
        assert captured["cmd"] != mutated
        assert "--no-extensions" in captured["cmd"]


# ---------------------------------------------------------------------------
# 2. Existing spawn behaviour is preserved (AC1, AC4)
# ---------------------------------------------------------------------------


class TestSpawnBehaviourPreserved:
    """The flag must not disturb cwd/env/timeout/verbose handling."""

    def test_verbose_appends_after_no_extensions(self):
        """``--verbose`` is still honoured and appended last."""
        _result, captured = _spawn(child_id="SA-CHILD", verbose=True)
        assert captured["cmd"] == _expected_cmd("SA-CHILD", verbose=True)
        assert captured["cmd"][-1] == "--verbose"

    def test_spawn_uses_worktree_cwd_env_and_timeout(self):
        """The process still runs in the child's worktree with the child env
        and the requested timeout (capture_output/text/check unchanged)."""
        _result, captured = _spawn(child_id="SA-CHILD")
        kwargs = captured["kwargs"]
        assert kwargs["cwd"] == "/tmp/wt"
        assert kwargs["env"] == {"PATH": "/usr/local/bin"}
        assert kwargs["timeout"] == 3600
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True
        assert kwargs["check"] is False

    def test_missing_pi_binary_reports_actionable_reason(self):
        """When no ``pi`` binary is found the spawner returns a failure that
        points at ``IMPLEMENT_DRIVE_PI_BIN`` (unchanged behaviour)."""
        result, captured = _spawn(pi_bin=None)
        assert result["success"] is False
        assert "IMPLEMENT_DRIVE_PI_BIN" in result["reason"]
        assert "cmd" not in captured

    def test_nonzero_exit_surfaces_stderr_tail(self):
        """A failed session still surfaces the real stderr tail, not noise."""
        result, _captured = _spawn(
            child_id="SA-CHILD",
            proc=_FakeCompleted(
                stderr="boom: real failure",
                returncode=7,
            ),
        )
        assert result["success"] is False
        assert result["returncode"] == 7
        assert "boom: real failure" in result["reason"]


# ---------------------------------------------------------------------------
# 3. The flag leaves the prompt intact (AC4: /skill: expansion unaffected)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("child_id", ["SA-CHILD", "MS-0MUXWGT7G009THBO", "OSL-0MUKDXAD80052O1D"])
def test_prompt_preserved_for_various_ids(child_id):
    """The ``/skill:implement <id>`` prompt is passed verbatim — skills load
    via ``--no-skills``, not extensions, so ``--no-extensions`` must not
    affect skill expansion."""
    _result, captured = _spawn(child_id=child_id)
    assert f"/skill:implement {child_id}" in captured["cmd"]


# ---------------------------------------------------------------------------
# 4. Pane-driven transport (SA-0MVPHYIIE002OBC8)
# ---------------------------------------------------------------------------
#
# ``--pane-sessions`` drives each child as an interactive Pi TUI agent in a
# sibling Herdr pane of the calling tab. Detection + opt-in decide the
# transport (fail-open to the headless ``pi -p`` spawner); the pane spawner
# reuses ``shared.herdr_session.HerdrSessionClient``, so these tests fake the
# herdr CLI boundary and assert the *exact* invocations it builds.

PANE_CHILD = "SA-0MVPHYIIE002OBC8"
PANE_WORKTREE = "/wt/pane-child"
PANE_TITLE = "Fix pane naming"
FAKE_HERDR_BIN = "/fake/bin/herdr"
PANE_AGENT_NAME = impl_mod.agent_name_for_child(PANE_CHILD)


def _pane_env(**overrides) -> dict:
    """The child environment ``_child_session_env`` would build in Herdr."""
    env = {
        "PATH": "/usr/local/bin",
        "HERDR_ENV": "1",
        "HERDR_BIN_PATH": FAKE_HERDR_BIN,
    }
    env.update(overrides)
    return env


def _pane_script(*, status: str = "done") -> list[dict]:
    """The four successful herdr responses: split, rename, start, prompt."""
    return [
        {"stdout": fake.pane_info_response("w1:p9")},
        {"stdout": fake.pane_info_response("w1:p9")},
        {"stdout": fake.agent_started_response(PANE_AGENT_NAME, "w1:p9")},
        {
            "stdout": fake.agent_prompted_response(
                PANE_AGENT_NAME, "w1:p9", status=status,
            )
        },
    ]


def _pane_client(script: list[dict], *, env: dict | None = None):
    """A ``HerdrSessionClient`` wired to a recording fake herdr CLI."""
    runner = fake.FakeHerdrRunner(script)
    client = impl_mod.HerdrSessionClient(
        herdr_bin=FAKE_HERDR_BIN, env=env or _pane_env(), runner=runner,
    )
    return client, runner


@pytest.fixture(autouse=True)
def _neutralise_ambient_pane_transport(monkeypatch):
    """Keep this module hermetic when the suite runs inside a driven session.

    A driven session exports ``IMPLEMENT_DRIVE_ACTIVE=1`` (recursion guard) and
    inherits ``HERDR_ENV=1`` with a real herdr binary on PATH, so an ambient
    opt-in variable would silently switch the ``phase_drive`` tests to the pane
    transport — or make them refuse to drive at all. Remove all four and let
    each pane test opt in explicitly.
    """
    for name in (
        impl_mod.PANE_SESSIONS_ENV,
        impl_mod.DRIVE_RECURSION_ENV,
        "HERDR_ENV",
        "HERDR_BIN_PATH",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _neutralise_ambient_contexthub_root(monkeypatch):
    """Keep the allow-list extension unambiguous for this module's hermetic tests.

    The spawners resolve the ContextHub ``local-preference`` extension from
    the *ambient* ``HERDR_CONTEXTHUB_ROOT`` (``resolve_local_preference_extension``
    reads ``os.environ``), and when it names a checkout carrying the extension
    they add a second explicit ``-e`` flag. The exact-argv tests here pin the
    fail-open shape (confinement ``-e`` only), so the variable must be unset
    regardless of the host environment (SA-0MXXZO5Y200553MX).
    """
    monkeypatch.delenv("HERDR_CONTEXTHUB_ROOT", raising=False)


class TestPaneSessionSpawner:
    """``_pane_session_spawner`` builds split → start → prompt, fail-open."""

    def test_splits_the_callers_tab_pane_and_prompts_the_child(self):
        env = impl_mod._child_session_env(
            _pane_env(), worktree_path=PANE_WORKTREE,
        )
        client, runner = _pane_client(_pane_script(), env=env)

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 3600, env,
            client=client, child_title=PANE_TITLE,
        )

        calls = runner.arguments()
        assert calls == [
            [
                "pane", "split", "--current", "--direction", "right",
                "--cwd", PANE_WORKTREE,
                "--env", "IMPLEMENT_DRIVE_ACTIVE=1",
                "--env", f"IMPLEMENT_WORKTREE_PATH={PANE_WORKTREE}",
                "--no-focus",
            ],
            [
                "pane", "rename", "w1:p9",
                f"Implement {PANE_TITLE} - {PANE_CHILD}",
            ],
            [
                "agent", "start", PANE_AGENT_NAME, "--kind", "pi",
                "--pane", "w1:p9", "--timeout", "300000",
                "--", "--approve", "--no-extensions",
                "-e", str(impl_mod._confinement_extension_path()),
            ],
            [
                "agent", "prompt", PANE_AGENT_NAME,
                f"/skill:implement {PANE_CHILD}", "--wait",
                "--until", "done", "--until", "blocked",
                "--timeout", "3600000",
            ],
        ]
        # No tab/workspace is ever created: children are siblings in the
        # caller's tab (AC1).
        for argv in calls:
            assert "tab" not in argv
            assert "workspace" not in argv
        assert result["success"] is True
        assert result["pane_id"] == "w1:p9"
        assert result["transport"] == "pane"
        assert result["returncode"] == 0
        assert result["agent_status"] == "done"
        assert result["pane_label"] == (
            f"Implement {PANE_TITLE} - {PANE_CHILD}"
        )
        assert result["pane_label_updated"] is True

    def test_pane_is_named_after_the_split_and_before_the_agent_starts(self):
        """AC1 ordering: split → rename → agent start → prompt."""
        client, runner = _pane_client(_pane_script())

        impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(),
            client=client, child_title=PANE_TITLE,
        )

        assert [argv[:2] for argv in runner.arguments()] == [
            ["pane", "split"], ["pane", "rename"],
            ["agent", "start"], ["agent", "prompt"],
        ]

    def test_a_blank_title_falls_back_to_the_id_only_label(self):
        client, runner = _pane_client(_pane_script())

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(), client=client,
        )

        assert runner.arguments()[1] == [
            "pane", "rename", "w1:p9", f"Implement - {PANE_CHILD}",
        ]
        assert result["pane_label"] == f"Implement - {PANE_CHILD}"

    def test_a_long_title_is_truncated_and_keeps_the_id_suffix(self):
        client, runner = _pane_client(_pane_script())
        long_title = (
            "A very long child title that cannot possibly fit inside the "
            "sixty unit pane limit " + "x" * 50
        )

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(),
            client=client, child_title=long_title,
        )

        rename_label = runner.arguments()[1][3]
        assert rename_label.endswith(f" - {PANE_CHILD}")
        assert "\u2026" in rename_label
        assert len(rename_label.encode("utf-16-le")) // 2 <= 60
        assert result["pane_label"] == rename_label

    def test_rename_failure_is_fail_open_and_the_session_still_runs(self):
        """AC3: a failed rename is reported; split/start/prompt continue."""
        client, runner = _pane_client([
            {"stdout": fake.pane_info_response("w1:p9")},
            {
                "stdout": fake.error_response("rename_failed", "nope"),
                "exit_code": 1,
            },
            {"stdout": fake.agent_started_response(PANE_AGENT_NAME, "w1:p9")},
            {
                "stdout": fake.agent_prompted_response(
                    PANE_AGENT_NAME, "w1:p9", status="done",
                )
            },
        ])

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(),
            client=client, child_title=PANE_TITLE,
        )

        assert result["success"] is True
        assert result["agent_status"] == "done"
        assert result["pane_label_updated"] is False
        assert "rename_failed" in result["pane_label_reason"]
        # The chain still reached the agent: nothing after the split was
        # suppressed by the naming failure.
        assert [argv[:2] for argv in runner.arguments()] == [
            ["pane", "split"], ["pane", "rename"],
            ["agent", "start"], ["agent", "prompt"],
        ]

    def test_result_shape_is_a_superset_of_the_headless_spawner(self):
        client, _runner = _pane_client(_pane_script())

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(), client=client,
        )

        for key in ("success", "returncode", "reason"):
            assert key in result
        assert result["pane_id"]
        assert result["transport"] == "pane"

    def test_default_focus_is_no_focus_and_focus_switches_the_flag(self):
        client, runner = _pane_client(_pane_script())
        impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(), client=client,
        )
        assert "--no-focus" in runner.arguments()[0]
        assert "--focus" not in runner.arguments()[0]

        focus_client, focus_runner = _pane_client(_pane_script())
        impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(),
            client=focus_client, focus=True,
        )
        split_argv = focus_runner.arguments()[0]
        assert "--focus" in split_argv
        assert "--no-focus" not in split_argv

    def test_split_failure_is_fail_open_and_names_the_herdr_reason(self):
        client, runner = _pane_client([
            {"stdout": fake.error_response("pane_limit_reached", "no room"), "exit_code": 1},
        ])

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(), client=client,
        )

        assert result["success"] is False
        assert result["pane_id"] is None
        assert "pane_limit_reached" in result["reason"]
        # The chain stops after the failed split: no agent is ever started.
        assert len(runner.arguments()) == 1

    def test_start_failure_is_reported_with_the_created_pane(self):
        client, runner = _pane_client([
            {"stdout": fake.pane_info_response("w1:p9")},
            {"stdout": fake.pane_info_response("w1:p9")},
            {
                "stdout": fake.error_response(
                    "pane_not_found", "pane vanished",
                ),
                "exit_code": 1,
            },
        ])

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(), client=client,
        )

        assert result["success"] is False
        assert "pane_not_found" in result["reason"]
        # The pane exists: the caller can retain/report it (AC4 next slice).
        assert result["pane_id"] == "w1:p9"
        assert len(runner.arguments()) == 3

    def test_agent_not_ready_is_retried_within_the_readiness_budget(self):
        now = [0.0]

        def _clock() -> float:
            return now[0]

        def _sleep(seconds: float) -> None:
            now[0] += seconds

        runner = fake.FakeHerdrRunner([
            {"stdout": fake.pane_info_response("w1:p9")},
            {"stdout": fake.pane_info_response("w1:p9")},
            {
                "stdout": fake.error_response(
                    "agent_not_ready", "pane is not at a shell prompt",
                ),
                "exit_code": 1,
            },
            {"stdout": fake.agent_started_response(PANE_AGENT_NAME, "w1:p9")},
            {
                "stdout": fake.agent_prompted_response(
                    PANE_AGENT_NAME, "w1:p9", status="done",
                )
            },
        ])
        client = impl_mod.HerdrSessionClient(
            herdr_bin=FAKE_HERDR_BIN,
            env=_pane_env(),
            runner=runner,
            clock=_clock,
            sleep=_sleep,
        )

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(), client=client,
        )

        assert result["success"] is True
        # split, rename, start (not ready), start (ready), prompt
        assert [argv[:2] for argv in runner.arguments()] == [
            ["pane", "split"], ["pane", "rename"], ["agent", "start"],
            ["agent", "start"], ["agent", "prompt"],
        ]

    def test_prompt_timeout_is_reported_as_a_timeout(self):
        client, _runner = _pane_client([
            {"stdout": fake.pane_info_response("w1:p9")},
            {"stdout": fake.pane_info_response("w1:p9")},
            {"stdout": fake.agent_started_response(PANE_AGENT_NAME, "w1:p9")},
            {"stdout": fake.error_response("timeout", "wait expired"), "exit_code": 1},
        ])

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 600, _pane_env(), client=client,
        )

        assert result["success"] is False
        # The inherited reconciliation classifies on this phrase.
        assert "timed out" in result["reason"]
        assert result["pane_id"] == "w1:p9"

    def test_blocked_agent_settles_without_being_reported_as_a_crash(self):
        client, _runner = _pane_client(_pane_script(status="blocked"))

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, _pane_env(), client=client,
        )

        # A blocked turn is a settled state, not a transport failure: the
        # spawner reports it so the lifecycle slice can retain the pane.
        assert result["success"] is True
        assert result["agent_status"] == "blocked"
        assert result["pane_id"] == "w1:p9"

    # SA-0MW7PAKSF008H8OH — a real (multi-minute) child turn must outlive the
    # client's 60 s default subprocess timeout. The default client is built
    # with a subprocess timeout scaled *above* the child budget, so a turn that
    # runs its full budget is stopped by the herdr CLI's own ``--timeout``
    # verdict, never killed by the client. An injected client is left alone —
    # tests own its timeout.
    def test_default_client_subprocess_timeout_scales_with_child_budget(self, monkeypatch):
        """AC2: the client's subprocess timeout exceeds the child budget."""
        runner = fake.FakeHerdrRunner(_pane_script())
        monkeypatch.setattr(subprocess, "run", runner)
        child_budget = 600

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, child_budget, _pane_env(),
        )

        assert result["success"] is True
        assert len(runner.kwargs) == 4
        # Every herdr subprocess call (split, rename, start, prompt) runs under
        # the scaled timeout — the prompt wait (the long turn) above all.
        assert all(
            kwargs["timeout"] > child_budget for kwargs in runner.kwargs
        )

    def test_long_turn_records_the_cli_timeout_verdict_never_a_client_kill(self, monkeypatch):
        """AC1: a >60 s turn surfaces the herdr CLI's ``--timeout`` verdict,
        not the client's ``herdr call timed out`` kill message."""
        runner = fake.FakeHerdrRunner([
            {"stdout": fake.pane_info_response("w1:p9")},
            {"stdout": fake.pane_info_response("w1:p9")},
            {"stdout": fake.agent_started_response(PANE_AGENT_NAME, "w1:p9")},
            {
                "stdout": fake.error_response("timeout", "wait expired"),
                "exit_code": 1,
            },
        ])
        monkeypatch.setattr(subprocess, "run", runner)
        child_budget = 120

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, child_budget, _pane_env(),
        )

        assert result["success"] is False
        assert "timed out after 120s" in result["reason"]
        assert "herdr call timed out" not in result["reason"]
        # The client did not kill the subprocess: the budget-scale timeout was
        # in place for the wait that produced the CLI verdict.
        assert runner.kwargs[3]["timeout"] > child_budget


class TestPaneEnvironmentIsolation:
    """The child pane gets the markers but never the driving identity (AC3)."""

    def test_pane_env_pairs_are_an_allow_list(self):
        env = impl_mod._child_session_env(
            {
                "PATH": "/usr/local/bin",
                "PI_SESSION_ID": "parent-id",
                "PI_SESSION_FILE": "/sessions/parent.jsonl",
                "DEEPSEEK_API_KEY": "secret",
            },
            worktree_path=PANE_WORKTREE,
        )

        pairs = impl_mod._pane_child_env(env)

        assert pairs == {
            "IMPLEMENT_DRIVE_ACTIVE": "1",
            "IMPLEMENT_WORKTREE_PATH": PANE_WORKTREE,
        }
        assert "PI_SESSION_ID" not in pairs
        assert "PI_SESSION_FILE" not in pairs
        assert "DEEPSEEK_API_KEY" not in pairs

    def test_split_env_args_and_herdr_process_env_carry_no_identity(self):
        child_env = impl_mod._child_session_env(
            {
                "PATH": "/usr/local/bin",
                "PI_SESSION_ID": "parent-id",
                "PI_SESSION_FILE": "/sessions/parent.jsonl",
            },
            worktree_path=PANE_WORKTREE,
        )
        client, runner = _pane_client(_pane_script(), env=child_env)

        impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, child_env, client=client,
        )

        split_argv = runner.arguments()[0]
        env_pairs = [
            split_argv[index + 1]
            for index, token in enumerate(split_argv)
            if token == "--env"
        ]
        assert env_pairs == [
            "IMPLEMENT_DRIVE_ACTIVE=1",
            f"IMPLEMENT_WORKTREE_PATH={PANE_WORKTREE}",
        ]
        # ``agent start`` has no unset option, so the ``env -u PI_SESSION_ID
        # -u PI_SESSION_FILE`` equivalent is applied to the herdr CLI itself.
        for kwargs in runner.kwargs:
            assert kwargs["env"]["IMPLEMENT_DRIVE_ACTIVE"] == "1"
            assert "PI_SESSION_ID" not in kwargs["env"]
            assert "PI_SESSION_FILE" not in kwargs["env"]

    def test_default_client_is_built_from_the_scrubbed_child_env(self, monkeypatch):
        captured: dict = {}
        client, _runner = _pane_client(_pane_script())
        child_env = impl_mod._child_session_env(
            {"PI_SESSION_ID": "parent", "PI_SESSION_FILE": "/p"},
            worktree_path=PANE_WORKTREE,
        )

        def _factory(**kwargs):
            captured.update(kwargs)
            return client

        monkeypatch.setattr(impl_mod, "HerdrSessionClient", _factory)

        impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 60, dict(child_env),
        )

        assert captured["env"]["IMPLEMENT_DRIVE_ACTIVE"] == "1"
        assert "PI_SESSION_ID" not in captured["env"]
        assert "PI_SESSION_FILE" not in captured["env"]


class TestSessionSpawnerSelection:
    """Detection + opt-in pick the transport; everything else falls back."""

    @pytest.mark.parametrize(
        ("pane_sessions", "env", "herdr_bin", "expect_pane"),
        [
            # Herdr present + explicit opt-in → pane transport.
            (True, {"HERDR_ENV": "1"}, FAKE_HERDR_BIN, True),
            # Opted in but no resolvable binary → headless.
            (True, {"HERDR_ENV": "1"}, None, False),
            # Opted in but not inside Herdr → headless.
            (True, {}, FAKE_HERDR_BIN, False),
            # Env opt-in counts the same as the flag.
            (None, {"HERDR_ENV": "1", impl_mod.PANE_SESSIONS_ENV: "1"},
             FAKE_HERDR_BIN, True),
            # Herdr present but nobody opted in → headless.
            (None, {"HERDR_ENV": "1"}, FAKE_HERDR_BIN, False),
            # Explicit opt-out wins over an ambient env opt-in.
            (False, {"HERDR_ENV": "1", impl_mod.PANE_SESSIONS_ENV: "1"},
             FAKE_HERDR_BIN, False),
        ],
    )
    def test_transport_selection_matrix(
        self, monkeypatch, pane_sessions, env, herdr_bin, expect_pane,
    ):
        def _headless(*_args, **_kwargs):
            return {"success": True, "returncode": 0, "reason": ""}

        monkeypatch.setattr(
            impl_mod, "_resolve_herdr_bin_path", lambda _env: herdr_bin,
        )

        spawner = impl_mod._select_session_spawner(
            pane_sessions, env=env, default=_headless,
        )

        if expect_pane:
            assert isinstance(spawner, functools.partial)
            assert spawner.func is impl_mod._pane_session_spawner
        else:
            assert spawner is _headless

    def test_focus_is_threaded_into_the_selected_pane_spawner(self, monkeypatch):
        monkeypatch.setattr(
            impl_mod, "_resolve_herdr_bin_path", lambda _env: FAKE_HERDR_BIN,
        )

        spawner = impl_mod._select_session_spawner(
            True, focus=True, env={"HERDR_ENV": "1"},
        )

        assert spawner.keywords["focus"] is True

    def test_default_transport_outside_herdr_is_the_headless_spawner(
        self, monkeypatch,
    ):
        monkeypatch.setattr(
            impl_mod, "_resolve_herdr_bin_path", lambda _env: None,
        )

        spawner = impl_mod._select_session_spawner(
            True, env={"HERDR_ENV": "1"},
        )

        assert spawner is impl_mod._default_session_spawner


class TestPhaseDrivePaneTransport:
    """``phase_drive`` wires the selected transport end to end (AC1/AC5)."""

    def test_drives_a_child_through_the_pane_transport(self, monkeypatch):
        monkeypatch.setenv("HERDR_ENV", "1")
        monkeypatch.setenv("HERDR_BIN_PATH", FAKE_HERDR_BIN)
        client, runner = _pane_client(_pane_script())
        parent_reports = [
            {"success": True, "next_child": PANE_CHILD,
             "worktree_path": PANE_WORKTREE},
            {"success": True, "parent_advanced": True, "message": "advanced",
             "children_processed": []},
        ]

        def _parent_runner(action, work_item_id, no_refactor=False, verbose=False):
            return parent_reports.pop(0)

        with (
            patch.object(impl_mod, "wl_show", return_value={"id": "SA-PARENT"}),
            patch.object(impl_mod, "wl_show_children", return_value=[
                {"id": PANE_CHILD, "status": "open", "stage": "intake_complete"},
            ]),
            patch.object(impl_mod, "_discover_worktree", return_value=""),
            patch.object(impl_mod, "wl_add_comment", return_value=True),
        ):
            report = impl_mod.phase_drive(
                "SA-PARENT",
                parent_runner=_parent_runner,
                pane_sessions=True,
                pane_client=client,
            )

        assert report["parent_advanced"] is True
        assert report["success"] is True
        assert report["sessions_spawned"] == 1
        # The production selector chose the pane spawner: herdr really ran.
        assert [argv[:2] for argv in runner.arguments()] == [
            ["pane", "split"], ["pane", "rename"],
            ["agent", "start"], ["agent", "prompt"],
        ]
        entry = report["children_driven"][0]
        assert entry["id"] == PANE_CHILD
        assert entry["result"] == "finished"
        assert entry["pane_label"] == f"Implement - {PANE_CHILD}"
        assert entry["pane_label_updated"] is True

    def test_drive_threads_the_child_title_into_the_pane_label(self, monkeypatch):
        """AC1: the rename argv carries the child's display title."""
        monkeypatch.setenv("HERDR_ENV", "1")
        monkeypatch.setenv("HERDR_BIN_PATH", FAKE_HERDR_BIN)
        client, runner = _pane_client(_pane_script())
        parent_reports = [
            {"success": True, "next_child": PANE_CHILD,
             "worktree_path": PANE_WORKTREE},
            {"success": True, "parent_advanced": True, "message": "advanced",
             "children_processed": []},
        ]

        with (
            patch.object(impl_mod, "wl_show", return_value={"id": "SA-PARENT"}),
            patch.object(impl_mod, "wl_show_children", return_value=[
                {
                    "id": PANE_CHILD,
                    "title": PANE_TITLE,
                    "status": "open",
                    "stage": "intake_complete",
                },
            ]),
            patch.object(impl_mod, "_discover_worktree", return_value=""),
            patch.object(impl_mod, "wl_add_comment", return_value=True),
        ):
            report = impl_mod.phase_drive(
                "SA-PARENT",
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                pane_sessions=True,
                pane_client=client,
            )

        assert report["success"] is True
        assert runner.arguments()[1] == [
            "pane", "rename", "w1:p9",
            f"Implement {PANE_TITLE} - {PANE_CHILD}",
        ]

    def test_injected_spawner_without_the_title_kwarg_still_runs(self):
        """AC4: the ``spawn_session`` injection point is unchanged.

        A test double (or an older caller) that does not accept ``child_title``
        must still be called with the original four positional arguments, even
        when the child carries a title.
        """
        seen: list[tuple] = []

        def _headless(child_id, worktree_path, timeout, env, verbose=False):
            seen.append((child_id, worktree_path, timeout, env))
            return {"success": True, "returncode": 0, "reason": ""}

        parent_reports = [
            {"success": True, "next_child": PANE_CHILD,
             "worktree_path": PANE_WORKTREE},
            {"success": True, "parent_advanced": True, "message": "advanced",
             "children_processed": []},
        ]

        with (
            patch.object(impl_mod, "wl_show", return_value={"id": "SA-PARENT"}),
            patch.object(impl_mod, "wl_show_children", return_value=[
                {
                    "id": PANE_CHILD,
                    "title": PANE_TITLE,
                    "status": "open",
                    "stage": "intake_complete",
                },
            ]),
            patch.object(impl_mod, "_discover_worktree", return_value=""),
            patch.object(impl_mod, "wl_add_comment", return_value=True),
        ):
            report = impl_mod.phase_drive(
                "SA-PARENT",
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                spawn_session=_headless,
            )

        assert seen and seen[0][0] == PANE_CHILD
        assert report["parent_advanced"] is True

    def test_drive_without_opt_in_keeps_the_headless_spawner(self):
        spawned: list[str] = []

        def _headless(child_id, worktree_path, timeout, env, verbose=False):
            spawned.append(child_id)
            return {"success": True, "returncode": 0, "reason": ""}

        parent_reports = [
            {"success": True, "next_child": PANE_CHILD,
             "worktree_path": PANE_WORKTREE},
            {"success": True, "parent_advanced": True, "message": "advanced",
             "children_processed": []},
        ]

        with (
            patch.object(impl_mod, "wl_show", return_value={"id": "SA-PARENT"}),
            patch.object(impl_mod, "wl_show_children", return_value=[
                {"id": PANE_CHILD, "status": "open", "stage": "intake_complete"},
            ]),
            patch.object(impl_mod, "_discover_worktree", return_value=""),
            patch.object(impl_mod, "wl_add_comment", return_value=True),
        ):
            report = impl_mod.phase_drive(
                "SA-PARENT",
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                spawn_session=_headless,
            )

        assert spawned == [PANE_CHILD]
        assert report["parent_advanced"] is True

    def test_drive_closes_the_pane_once_the_child_is_terminal(self, monkeypatch):
        """Terminality (from the next `parent` re-read) is the close signal."""
        monkeypatch.setenv("HERDR_ENV", "1")
        monkeypatch.setenv("HERDR_BIN_PATH", FAKE_HERDR_BIN)
        script = [*_pane_script(), {"stdout": fake.ok_response()}]
        client, runner = _pane_client(script)
        parent_reports = [
            {"success": True, "next_child": PANE_CHILD,
             "worktree_path": PANE_WORKTREE},
            {"success": True, "parent_advanced": True, "message": "advanced",
             "children_processed": [{
                 "id": PANE_CHILD, "status": "completed", "action": "finished",
             }]},
        ]

        with (
            patch.object(impl_mod, "wl_show", return_value={"id": "SA-PARENT"}),
            patch.object(impl_mod, "wl_show_children", return_value=[
                {"id": PANE_CHILD, "status": "open", "stage": "intake_complete"},
            ]),
            patch.object(impl_mod, "_discover_worktree", return_value=""),
            patch.object(impl_mod, "wl_add_comment", return_value=True),
        ):
            report = impl_mod.phase_drive(
                "SA-PARENT",
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                pane_sessions=True,
                pane_client=client,
            )

        assert report["success"] is True
        # The pane is closed exactly once, after the terminal confirmation.
        assert runner.arguments()[-1] == ["pane", "close", "w1:p9"]
        entry = report["children_driven"][0]
        assert entry["transport"] == "pane"
        assert entry["pane_id"] == "w1:p9"
        assert entry["pane_closed"] is True
        assert "retained_panes" not in report

    def test_blocked_pane_is_retained_and_never_closed(
        self, monkeypatch,
    ):
        """A `blocked` session stops the chain; its pane is left open."""
        monkeypatch.setenv("HERDR_ENV", "1")
        monkeypatch.setenv("HERDR_BIN_PATH", FAKE_HERDR_BIN)
        monkeypatch.setattr(
            impl_mod, "_update_pane_title",
            lambda status, **kw: {"updated": False, "status": status},
        )
        client, runner = _pane_client(_pane_script(status="blocked"))
        parent_reports = [
            {"success": True, "next_child": PANE_CHILD,
             "worktree_path": PANE_WORKTREE},
        ]

        with (
            patch.object(impl_mod, "wl_show", return_value={"id": "SA-PARENT"}),
            patch.object(impl_mod, "wl_show_children", return_value=[
                {"id": PANE_CHILD, "status": "open", "stage": "intake_complete"},
            ]),
            patch.object(impl_mod, "_discover_worktree", return_value=""),
            patch.object(impl_mod, "wl_add_comment", return_value=True),
        ):
            report = impl_mod.phase_drive(
                "SA-PARENT",
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                pane_sessions=True,
                pane_client=client,
            )

        assert report["success"] is False
        assert report["blocked_child"] == PANE_CHILD
        assert report["blocked_pane"] == "w1:p9"
        # No `pane close` was ever issued: split, rename, start, prompt only.
        assert [argv[:2] for argv in runner.arguments()] == [
            ["pane", "split"], ["pane", "rename"],
            ["agent", "start"], ["agent", "prompt"],
        ]
        assert report["children_driven"][0]["result"] == "blocked"
        retained = report["retained_panes"]
        assert [p["pane_id"] for p in retained] == ["w1:p9"]
        assert retained[0]["remedy"] == "herdr pane read w1:p9"


# ---------------------------------------------------------------------------
# 5. The per-child lock lives for the driven session's whole lifetime
# ---------------------------------------------------------------------------
#
# Parent epic SA-0MVXWMVTH007MNJR AC5. While a driven child session is alive,
# ``<worklog>/locks/child-<id>.lock`` must be held by a live kernel ``flock``
# and name the **live driver's** pid, and the spawned session must receive the
# matching ownership token. Only then does the herdr hydrator's
# "busy = pane OR live claim holder" rule keep the child ``in-progress``
# instead of demoting it mid-implementation.
#
# The assertions run *inside* the injectable fake spawner, which
# ``phase_drive`` calls synchronously and waits on, so the check is made while
# the lock is provably supposed to be held — no sleep, no clock, no race.
#
# TDD ordering: this slice landed first and the fixing change set is
# SA-0MW7LMUUQ00701KJ (``phase_drive`` acquires the child lock before spawning
# and releases it after the session exits). That change set removed the
# ``xfail(strict=True)`` markers these tests originally carried; a strict
# xpass was the reminder, and the tests are now unconditional.
#
# The harness precondition — that ``phase_drive`` really calls the injected
# spawner and awaits it — is proven independently, before and after the fix,
# by ``TestPhaseDrivePaneTransport.test_drive_without_opt_in_keeps_the_
# headless_spawner`` above, so a failure here can only be about the lock.

LOCK_PARENT = "SA-LOCKPARENT"
LOCK_CHILD = "SA-LOCKCHILD"
LOCK_CHILD_TWO = "SA-LOCKCHILD2"
LOCK_WORKTREE = "/tmp/wt-lock-child"
LOCK_WORKTREE_TWO = "/tmp/wt-lock-child-two"


@pytest.fixture(autouse=True)
def _hermetic_child_lock_state(monkeypatch):
    """Never observe an ambient driver token or a leaked held lock.

    A driven child session exports ``IMPLEMENT_CHILD_LOCK_TOKEN``; inheriting
    it would make an "independent contender" probe a token-based re-entrant
    no-op instead of being refused. The module global is reset and any lock the
    code under test leaves behind is released at teardown.
    """
    monkeypatch.delenv(ENV_LOCK_TOKEN, raising=False)
    monkeypatch.setattr(impl_mod, "_child_lock_global", None)
    yield
    lock = impl_mod._child_lock_global
    if lock is not None:
        lock.release()
    impl_mod._child_lock_global = None  # monkeypatch restores the original


@contextlib.contextmanager
def _without_ambient_lock_token():
    """Unset the ambient ownership token so a probe is a *different* owner."""
    token = os.environ.pop(ENV_LOCK_TOKEN, None)
    try:
        yield
    finally:
        if token is not None:
            os.environ[ENV_LOCK_TOKEN] = token


def _lock_store() -> Path:
    """The per-test throwaway worklog store the child lock resolves to.

    ``skill/implement/tests/conftest.py`` points ``_child_lock_dir`` at a
    per-test directory via ``IMPLEMENT_CHILD_LOCK_DIR``, so the driver under
    test and the assertions below read and write the same lock file.
    """
    store = os.environ.get("IMPLEMENT_CHILD_LOCK_DIR")
    assert store, (
        "the package conftest fixture must point IMPLEMENT_CHILD_LOCK_DIR at "
        "a throwaway store"
    )
    return Path(store)


def _child_lock_metadata(child_id: str, store: Path) -> dict:
    """Read *child_id*'s lock metadata, failing when no lock file exists."""
    path = lock_file_path(child_id, store)
    assert path.is_file(), (
        f"no per-child lock file at {path} while the driver was spawning "
        f"{child_id}'s session: the driver must hold the child lock for the "
        "session's whole lifetime (SA-0MVXWMVTH007MNJR AC1)"
    )
    metadata = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(metadata, dict), metadata
    return metadata


def _assert_pid_alive(pid, child_id: str) -> None:
    """Assert *pid* names a live process (the hydrator trusts only these)."""
    assert isinstance(pid, int) and pid > 0, (
        f"the lock file for {child_id} records a non-pid {pid!r}"
    )
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        raise AssertionError(
            f"the lock file for {child_id} records pid {pid}, which is not a "
            "live process: the recorded owner is stale, so the herdr hydrator "
            "would demote the child mid-session (SA-0MVXWMVTH007MNJR AC1)"
        ) from None
    except PermissionError:  # pragma: no cover - pid owned by another user
        return  # the process exists; only our permission is missing


def _assert_lock_held_for_session(
    child_id: str, store: Path, env: dict[str, str],
) -> dict:
    """Assert, synchronously inside the spawner, that the driver holds the lock.

    Covers the three facts the hydrator and the driven session depend on:

    1. the kernel ``flock`` is live — an independent contender is refused;
    2. the lock file's recorded ``pid`` is the live driver process;
    3. the spawned session's environment carries the lock's ownership token
       (so its own ``start``/``finish`` re-enter the lock instead of blocking).

    Returns:
        The lock metadata observed while the session was running.
    """
    metadata = _child_lock_metadata(child_id, store)

    with _without_ambient_lock_token():
        probe = WorkItemLock(
            child_id,
            agent="intruder",
            session_id="intruder-probe",
            worklog_dir=store,
        )
        try:
            result = probe.acquire()
        finally:
            probe.release()
    assert result.acquired is False, (
        f"the driver did not hold {child_id}'s child lock while the session "
        "it spawned was running: an independent contender acquired it "
        "(SA-0MVXWMVTH007MNJR AC1)"
    )
    assert (result.held_by or {}).get("pid") == metadata.get("pid"), (
        "the contender was refused by a different owner than the one the lock "
        f"file records: held_by={result.held_by!r}, file={metadata!r}"
    )

    recorded_pid = metadata.get("pid")
    _assert_pid_alive(recorded_pid, child_id)
    assert recorded_pid == os.getpid(), (
        "the lock file must record the live driver process's pid "
        f"(expected {os.getpid()}, recorded {recorded_pid!r}) so the hydrator "
        "sees a live claim holder (SA-0MVXWMVTH007MNJR AC1)"
    )

    token = env.get(ENV_LOCK_TOKEN)
    assert token, (
        f"the spawned session for {child_id} did not receive "
        f"{ENV_LOCK_TOKEN}: its own start/finish would be refused as "
        "`skipped-held` instead of re-entering the lock "
        "(SA-0MVXWMVTH007MNJR AC2)"
    )
    assert token == metadata.get("token"), (
        "the token handed to the spawned session does not match the lock "
        f"file's token (env={token!r}, file={metadata.get('token')!r}) "
        "(SA-0MVXWMVTH007MNJR AC2)"
    )
    return metadata


def _assert_lock_free(child_id: str, store: Path) -> None:
    """Assert *child_id*'s lock is free (released when the session exited)."""
    with _without_ambient_lock_token():
        probe = WorkItemLock(
            child_id, agent="next", session_id="next-session", worklog_dir=store,
        )
        try:
            result = probe.acquire()
            assert result.acquired is True, (
                f"{child_id}'s child lock is still held after the driven "
                "session returned; the driver must release it once the "
                f"session exits (held by {result.held_by!r}) "
                "(SA-0MVXWMVTH007MNJR AC3)"
            )
        finally:
            probe.release()


@contextlib.contextmanager
def _driven_phase(children: list[dict]):
    """Patch ``phase_drive``'s worklog and worktree boundaries (no store I/O)."""
    with (
        patch.object(impl_mod, "wl_show", return_value={"id": LOCK_PARENT}),
        patch.object(impl_mod, "wl_show_children", return_value=children),
        patch.object(impl_mod, "_discover_worktree", return_value=""),
        patch.object(impl_mod, "wl_add_comment", return_value=True),
    ):
        yield


def _child_record(child_id: str) -> dict:
    """A startable child as ``wl_show_children`` reports it."""
    return {"id": child_id, "status": "open", "stage": "intake_complete"}


def _spawned() -> dict:
    """A successful spawner result (headless transport shape)."""
    return {"success": True, "returncode": 0, "reason": ""}


class TestDriveHoldsChildLockForSessionLifetime:
    """``phase_drive`` owns the child lock while the spawned session runs."""

    def test_lock_is_held_inside_the_spawner_and_released_afterwards(self):
        """Held for the session's lifetime (flock live, pid live, token passed)."""
        store = _lock_store()
        observed: list[str] = []

        def _fake_spawner(
            child_id, worktree_path, timeout, env, verbose=False,
        ):
            # All three facts are asserted here, synchronously: ``phase_drive``
            # is waiting on this call, so the session is "alive".
            _assert_lock_held_for_session(child_id, store, env)
            observed.append(child_id)
            return _spawned()

        parent_reports = [
            {
                "success": True,
                "next_child": LOCK_CHILD,
                "worktree_path": LOCK_WORKTREE,
            },
            {
                "success": True,
                "parent_advanced": True,
                "message": "advanced",
                "children_processed": [],
            },
        ]

        with _driven_phase([_child_record(LOCK_CHILD)]):
            report = impl_mod.phase_drive(
                LOCK_PARENT,
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                spawn_session=_fake_spawner,
            )

        assert observed == [LOCK_CHILD], (
            "the fake spawner never ran, so the lock lifetime was never "
            f"observed: {observed}"
        )
        assert report["sessions_spawned"] == 1, report
        assert report["success"] is True, report["message"]
        assert report["parent_advanced"] is True, report

        # AC3: released once the spawner (the session) returned.
        _assert_lock_free(LOCK_CHILD, store)

    def test_each_child_gets_a_fresh_lock_token(self):
        """A second child never inherits the first child's token (no reuse)."""
        store = _lock_store()
        observed: dict[str, dict] = {}

        def _fake_spawner(
            child_id, worktree_path, timeout, env, verbose=False,
        ):
            observed[child_id] = _assert_lock_held_for_session(
                child_id, store, env,
            )
            return _spawned()

        parent_reports = [
            {
                "success": True,
                "next_child": LOCK_CHILD,
                "worktree_path": LOCK_WORKTREE,
            },
            {
                "success": True,
                "next_child": LOCK_CHILD_TWO,
                "worktree_path": LOCK_WORKTREE_TWO,
            },
            {
                "success": True,
                "parent_advanced": True,
                "message": "advanced",
                "children_processed": [],
            },
        ]

        with _driven_phase([_child_record(LOCK_CHILD), _child_record(LOCK_CHILD_TWO)]):
            report = impl_mod.phase_drive(
                LOCK_PARENT,
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                spawn_session=_fake_spawner,
            )

        assert set(observed) == {LOCK_CHILD, LOCK_CHILD_TWO}, observed
        assert report["sessions_spawned"] == 2, report

        first = observed[LOCK_CHILD]
        second = observed[LOCK_CHILD_TWO]
        # Each lock file records its own ownership token, and the env token
        # handed to each session matched that child's lock (asserted above), so
        # the two tokens being distinct proves there is no stale-token reuse.
        assert first["token"] != second["token"], (
            "the second child inherited the first child's lock token; a stale "
            "token would let `_probe_child_lock` misclassify a different "
            "child's lock as self-owned (SA-0MVXWMVTH007MNJR risk: stale "
            "token reuse across children)"
        )
        _assert_lock_free(LOCK_CHILD, store)
        _assert_lock_free(LOCK_CHILD_TWO, store)

    def test_release_is_bounded_to_the_session(self):
        """AC3: success, non-zero exit and timeout all leave no stale flock.

        The lock is held *inside* each spawner call (the session is alive) and
        free immediately after ``phase_drive`` returns, whatever the session's
        outcome — so the next ``parent``/``start`` acquires it cleanly.
        """
        store = _lock_store()
        outcomes = [
            {"success": True, "returncode": 0, "reason": ""},
            {"success": False, "returncode": 1, "reason": "session failed"},
            {"success": False, "returncode": -9, "reason": "session timed out"},
        ]
        for outcome in outcomes:
            observed: list[str] = []

            def _fake_spawner(
                child_id, worktree_path, timeout, env, verbose=False,
                _outcome=outcome, _observed=observed,
            ):
                _assert_lock_held_for_session(child_id, store, env)
                _observed.append(child_id)
                return dict(_outcome)

            parent_reports = [
                {
                    "success": True,
                    "next_child": LOCK_CHILD,
                    "worktree_path": LOCK_WORKTREE,
                },
                # Only consumed when the session succeeded: a failure stops
                # the chain, so its lock release is observed on return.
                {
                    "success": True,
                    "parent_advanced": True,
                    "message": "advanced",
                    "children_processed": [],
                },
            ]
            # The failure paths reconcile the child against the store and
            # inspect its worktree; those boundaries are covered elsewhere, so
            # they are stubbed to isolate the lock's lifetime (AC3).
            with (
                _driven_phase([_child_record(LOCK_CHILD)]),
                patch.object(
                    impl_mod,
                    "_reconcile_spawn_failure",
                    return_value={
                        "timed_out": outcome["returncode"] == -9,
                        "timeout_seconds": 1,
                        "terminal": False,
                        "status": "in_progress",
                        "stage": "in_progress",
                        "reason": outcome["reason"],
                        "evidence": "",
                    },
                ),
                patch.object(
                    impl_mod,
                    "_release_orphaned_child_claim",
                    return_value={"released": False, "reason": "stubbed"},
                ),
                patch.object(
                    impl_mod,
                    "_detect_stranded_child",
                    return_value={
                        "stranded": False,
                        "commit": None,
                        "evidence": "",
                        "reason": "",
                    },
                ),
            ):
                report = impl_mod.phase_drive(
                    LOCK_PARENT,
                    parent_runner=(
                        lambda *a, _reports=parent_reports, **k:
                        _reports.pop(0)
                    ),
                    spawn_session=_fake_spawner,
                )

            assert observed == [LOCK_CHILD], (outcome, observed)
            assert report["sessions_spawned"] == 1, report
            _assert_lock_free(LOCK_CHILD, store)

    def test_lock_is_released_when_the_spawner_raises(self):
        """AC3: the release is in a ``finally``, so a raise cannot leak it."""
        store = _lock_store()

        def _fake_spawner(child_id, worktree_path, timeout, env, verbose=False):
            _assert_lock_held_for_session(child_id, store, env)
            raise RuntimeError("spawner blew up")

        parent_reports = [
            {
                "success": True,
                "next_child": LOCK_CHILD,
                "worktree_path": LOCK_WORKTREE,
            },
        ]

        with (
            _driven_phase([_child_record(LOCK_CHILD)]),
            pytest.raises(RuntimeError, match="spawner blew up"),
        ):
            impl_mod.phase_drive(
                LOCK_PARENT,
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                spawn_session=_fake_spawner,
            )

        _assert_lock_free(LOCK_CHILD, store)

    def test_a_different_live_owner_is_refused_with_skipped_held(self):
        """AC4: a contended child is reported held and no session is spawned."""
        store = _lock_store()
        other = WorkItemLock(
            LOCK_CHILD,
            agent="other-session",
            session_id="sess-other",
            worklog_dir=store,
        )
        contended = other.acquire()
        assert contended.acquired is True, contended

        spawned: list[str] = []

        def _fake_spawner(child_id, worktree_path, timeout, env, verbose=False):
            spawned.append(child_id)
            return _spawned()

        parent_reports = [
            {
                "success": True,
                "next_child": LOCK_CHILD,
                "worktree_path": LOCK_WORKTREE,
                "children_processed": [],
            },
        ]

        try:
            with _driven_phase([_child_record(LOCK_CHILD)]):
                report = impl_mod.phase_drive(
                    LOCK_PARENT,
                    parent_runner=lambda *a, **k: parent_reports.pop(0),
                    spawn_session=_fake_spawner,
                )
        finally:
            other.release()

        assert spawned == [], (
            "a session was spawned for a child whose lock a different live "
            "owner holds (SA-0MW7LMUUQ00701KJ AC4)"
        )
        assert report["sessions_spawned"] == 0, report
        assert report["action"] == "skipped-held", report
        assert report["skipped_held"] is True, report
        assert report["success"] is False, report
        assert report["held_by"]["agent"] == "other-session", report
        assert report["held_children"] == [LOCK_CHILD], report
        assert str(store) in report["lock_path"], report

    def test_signal_cleanup_does_not_misreport_the_parent_as_start(self):
        """A held *child* lock during drive is not a parent ``start`` marker.

        ``drive`` sets the process-wide work item to the parent while it holds
        the child's lock across the spawned session. A signal in that window
        must release the lock but must not post the "start phase interrupted
        before the worktree was created" comment on the **parent** item — the
        child's worktree exists and the parent was never being started
        (SA-0MW7LMUUQ00701KJ).
        """
        store = _lock_store()
        lock = WorkItemLock(
            LOCK_CHILD,
            agent="implement",
            session_id="sess-drive",
            worklog_dir=store,
        )
        acquired = lock.acquire()
        assert acquired.acquired is True, acquired
        impl_mod._child_lock_global = lock
        impl_mod._work_item_id_global = LOCK_PARENT
        impl_mod._worktree_path_global = ""
        impl_mod._repo_root_global = ""

        comments: list[tuple[str, str]] = []
        with (
            patch.object(
                impl_mod.StatusLifecycle,
                "show",
                return_value={"workItem": {"status": "in-progress"}},
            ),
            patch.object(impl_mod.StatusLifecycle, "update_status"),
            patch.object(
                impl_mod,
                "wl_add_comment",
                side_effect=lambda wid, c: comments.append((wid, c)),
            ),
        ):
            impl_mod._handle_signal_cleanup(signal.SIGTERM)

        assert comments == [], (
            "a signal while the driver held the child's lock was reported as "
            f"an interrupted `start` on the parent: {comments}"
        )
        assert impl_mod._child_lock_global is None
        _assert_lock_free(LOCK_CHILD, store)


# ---------------------------------------------------------------------------
# 6. Spawn-argv model pinning for both transports (F2, SA-0MWOVC3OJ005K2NI)
# ---------------------------------------------------------------------------
#
# This is the F2 *test-first* slice for the epic "drive cannot spawn headless
# child sessions — `pi -p` fails model resolution" (parent SA-0MWOUI3Q0006TTSY).
# F3 (SA-0MWOVCA0Z006RPIP) resolves a concrete `provider/model` pair before the
# child loop; F4 (SA-0MWOVCDJ50076081) threads that pair into both spawners and
# appends `--provider <p> --model <m>` to the child argv.
#
# These cases landed as **strict xfail tracer bullets** (red against the
# pre-F4 spawners, neither of which accepted a `model` argument or emitted the
# flags). F4 has landed the shared `_provider_model_argv` helper, the `model`
# parameter on both spawners and the `_select_session_spawner` forwarding, so
# the strict markers are removed here and the cases are live regression tests.
#
# Contract pinned here (single source of truth for F4):
#
#   ``_default_session_spawner(..., model: str | None = None)`` appends
#   ``["--provider", provider, "--model", model_id]`` to the headless ``pi -p``
#   command **before** ``--approve``/``--no-extensions``:
#
#       [pi_bin, "-p", "/skill:implement <child>",
#        "--provider", provider, "--model", model_id,
#        "--approve", "--no-extensions", "-e", confinement_extension]
#
#   ``_pane_session_spawner(..., model: str | None = None)`` appends the same
#   pair inside the ``herdr agent start … -- <args>`` argument list, again
#   **before** ``--approve``/``--no-extensions``:
#
#       ["agent", "start", <agent>, "--kind", "pi", "--pane", <id>,
#        "--timeout", <ms>, "--",
#        "--provider", provider, "--model", model_id,
#        "--approve", "--no-extensions", "-e", confinement_extension]
#
#   ``model`` is the resolved single ``"provider/model"`` string (F3's verdict
#   shape). The spawner splits it at the **first** ``/`` so a model id that
#   itself contains a slash (``MunitoAI/deepseek-ai/deepseek-v4-flash``) keeps
#   its full model half; only the provider/model boundary splits.
#
#   ``model=None`` (or omitted) keeps today's command byte-for-byte unchanged
#   for direct/manual callers. The pair is authority in **argv only** — it never
#   travels through the environment, so ``PANE_CHILD_ENV_KEYS`` is unchanged and
#   no credential or model material is added to the pane environment.
#
# Post-F4 observation (recorded on SA-0MWOVC3OJ005K2NI): every case failed
# with ``TypeError: … got an unexpected keyword argument 'model'`` before F4.
# The live (non-xfail) cases pin the unchanged behaviour that F4 must preserve:
# omitting the pair, and the pane env allow-list.

#: The concrete pair F3 hands to a spawner for the historical "affected
#: machine" configuration. Its provider contains a space and its model id does
#: not — the two facts that make a naive ``split()``/``rsplit("/")`` wrong.
_F2_MODEL = "Local Proxy/code"
_F2_PROVIDER = "Local Proxy"
_F2_MODEL_ID = "code"

#: A concrete pair whose **model id itself contains a slash** — the case that
#: pins "split at the first slash, not the last".
_F2_SLASHED_MODEL = "MunitoAI/deepseek-ai/deepseek-v4-flash"
_F2_SLASHED_PROVIDER = "MunitoAI"
_F2_SLASHED_MODEL_ID = "deepseek-ai/deepseek-v4-flash"


def _pane_spawn(*, model: object = _UNSET):
    """Invoke ``_pane_session_spawner`` against a recording fake herdr CLI.

    Returns ``(result, runner)`` so the caller can assert the exact herdr argv.
    A non-sentinel *model* is forwarded as the resolved pair.
    """
    env = impl_mod._child_session_env(_pane_env(), worktree_path=PANE_WORKTREE)
    client, runner = _pane_client(_pane_script(), env=env)
    spawn_kwargs: dict = {}
    if model is not _UNSET:
        spawn_kwargs["model"] = model
    result = impl_mod._pane_session_spawner(
        PANE_CHILD, PANE_WORKTREE, 3600, env, client=client, **spawn_kwargs,
    )
    return result, runner


class TestHeadlessSpawnerArgvModelPinning:
    """The headless ``pi -p`` argv names the resolved pair explicitly (AC1)."""

    def test_resolved_pair_adds_explicit_provider_and_model_flags(self):
        """A resolvable pair yields an exact argv naming provider and model."""
        result, captured = _spawn(child_id="SA-CHILD", model=_F2_MODEL)

        assert result["success"] is True
        assert captured["cmd"] == [
            "/usr/local/bin/pi",
            "-p",
            "/skill:implement SA-CHILD",
            "--provider",
            _F2_PROVIDER,
            "--model",
            _F2_MODEL_ID,
            "--approve",
            "--no-extensions",
            "-e",
            str(impl_mod._confinement_extension_path()),
        ]

    def test_model_id_containing_a_slash_is_not_truncated(self):
        """The provider/model split happens at the first ``/`` only.

        A model id such as ``deepseek-ai/deepseek-v4-flash`` must reach the
        child argv intact; a ``rsplit("/")`` would corrupt it into
        ``provider="MunitoAI/deepseek-ai"``/``model="deepseek-v4-flash"``.
        """
        _result, captured = _spawn(
            child_id="SA-CHILD", model=_F2_SLASHED_MODEL,
        )

        cmd = captured["cmd"]
        assert cmd[3:7] == [
            "--provider", _F2_SLASHED_PROVIDER,
            "--model", _F2_SLASHED_MODEL_ID,
        ]

    @pytest.mark.parametrize(
        ("model", "provider", "model_id"),
        [
            (_F2_MODEL, _F2_PROVIDER, _F2_MODEL_ID),
            (
                _F2_SLASHED_MODEL,
                _F2_SLASHED_PROVIDER,
                _F2_SLASHED_MODEL_ID,
            ),
            ("deepseek/deepseek-flash", "deepseek", "deepseek-flash"),
        ],
    )
    def test_child_argv_carries_a_concrete_pair_without_wildcards(
        self, model, provider, model_id,
    ):
        """AC4: a resolved pair is always concrete — no ``*``/``?`` is forwarded.

        A wildcard can only ever be resolved (F3) to a concrete catalogue
        entry before it reaches a spawner; this pins that the argv never
        carries the literal pattern.
        """
        _result, captured = _spawn(child_id="SA-CHILD", model=model)

        cmd = captured["cmd"]
        assert provider in cmd
        assert model_id in cmd
        assert not any("*" in arg or "?" in arg for arg in cmd), (
            f"a glob/wildcard reached the child argv: {cmd}"
        )

    def test_omitting_the_pair_keeps_the_current_command_unchanged(self):
        """F4 AC2: a direct/manual caller that omits the pair is unchanged.

        Live (not xfail) deliberately: this behaviour holds today and must keep
        holding after F4 adds the optional argument.
        """
        _result, captured = _spawn(child_id="SA-CHILD")

        assert captured["cmd"] == _expected_cmd("SA-CHILD")


class TestPaneSpawnerArgvModelPinning:
    """The pane ``herdr agent start`` argv names the same resolved pair (AC2)."""

    def test_agent_start_argv_carries_provider_and_model_before_isolation(self):
        """The pair sits inside ``herdr agent start … -- <args>``, pre-isolation."""
        result, runner = _pane_spawn(model=_F2_MODEL)

        assert result["success"] is True
        start_argv = runner.arguments()[2]
        assert start_argv == [
            "agent", "start", PANE_AGENT_NAME, "--kind", "pi",
            "--pane", "w1:p9", "--timeout", "300000",
            "--",
            "--provider", _F2_PROVIDER, "--model", _F2_MODEL_ID,
            "--approve", "--no-extensions",
            "-e", str(impl_mod._confinement_extension_path()),
        ]

    def test_pane_argv_carries_a_concrete_pair_without_wildcards(self):
        """AC4 parity: the pane transport forwards no literal wildcard either."""
        _result, runner = _pane_spawn(model=_F2_SLASHED_MODEL)

        start_argv = runner.arguments()[2]
        assert _F2_SLASHED_PROVIDER in start_argv
        assert _F2_SLASHED_MODEL_ID in start_argv
        assert not any("*" in arg or "?" in arg for arg in start_argv), (
            f"a glob/wildcard reached the pane child argv: {start_argv}"
        )

    def test_model_authority_is_argv_and_never_the_pane_environment(self):
        """AC3: the pair is never smuggled through ``pane split --env``.

        The pane environment stays a strict allow-list: only
        ``PANE_CHILD_ENV_KEYS`` are forwarded, so neither the resolved model
        pair nor credential material can ride along with it.
        """
        env = _pane_env(
            DEEPSEEK_API_KEY="sk-secret",
            PI_SESSION_ID="parent",
            PI_SESSION_FILE="/sessions/parent.jsonl",
        )
        child_env = impl_mod._child_session_env(env, worktree_path=PANE_WORKTREE)
        client, runner = _pane_client(_pane_script(), env=child_env)

        impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 3600, child_env,
            client=client, model=_F2_MODEL,
        )

        split_argv = runner.arguments()[0]
        env_pairs = [
            split_argv[index + 1]
            for index, token in enumerate(split_argv)
            if token == "--env"
        ]
        # The allow-list forwards only the keys that are actually set; this
        # child env sets just the recursion guard and the worktree marker, so
        # those are the only pairs (HERDR_LOCAL_PREFERENCE is unset here and is
        # never exported as an empty value — fail-open).
        assert env_pairs == [
            "IMPLEMENT_DRIVE_ACTIVE=1",
            f"IMPLEMENT_WORKTREE_PATH={PANE_WORKTREE}",
        ]
        for pair in env_pairs:
            key, _, value = pair.partition("=")
            assert key in impl_mod.PANE_CHILD_ENV_KEYS, pair
            # No model/provider/credential material is added to the pane env.
            assert _F2_PROVIDER not in value, pair
            assert _F2_MODEL not in value, pair
            assert "sk-secret" not in value, pair

    def test_pane_child_env_keys_are_unchanged(self):
        """AC3: the allow-list carries only the deliberate markers.

        Holds today and must keep holding: F4 adds the pair to argv only.
        ``WORKLOG_DIR_ENV`` joined the allow-list in SA-0MWROFAG800719G4 so a
        pane-spawned child can resolve its own (possibly foreign) store, the
        same way a headless child's inherited environment does.
        ``CODE_ROOT_ENV`` joined it with the cross-repo worktree fix so a
        pane-spawned child resolves the same delivery checkout.
        ``LOCAL_PREFERENCE_ENV`` joined it in SA-0MXXZO5Y200553MX (parent epic
        SA-0MXXYFQ2A005MPIS AC3) so ``pane split --env`` can forward the
        local-preference knob to a pane child — without it the allow-list
        ``local-preference`` extension would send no header from a pane. The
        knob is still exact-match (never a prefix), so no secret material rides
        the pane env.
        """
        assert impl_mod.PANE_CHILD_ENV_KEYS == (
            impl_mod.DRIVE_RECURSION_ENV,
            impl_mod.WORKTREE_ENV,
            impl_mod.CODE_ROOT_ENV,
            impl_mod.WORKLOG_DIR_ENV,
            impl_mod.ENV_LOCK_TOKEN,
            impl_mod.LOCAL_PREFERENCE_ENV,
        )


class TestUnresolvedModelIsRefused:
    """AC3: a non-concrete pair refuses rather than spawning without flags.

    F3's pre-flight keeps this unreachable in a production drive; the spawner
    asserts it as a fail-safe so a direct caller can never silently fall back
    to ambient model resolution.
    """

    @pytest.mark.parametrize(
        "bad_model", ["MunitoAI/*", "Local Proxy", "", "Local Proxy/"],
    )
    def test_headless_spawner_refuses_without_spawning(self, bad_model):
        result, captured = _spawn(child_id="SA-CHILD", model=bad_model)

        assert result["success"] is False
        # The process boundary was never reached: no flags-less spawn.
        assert "cmd" not in captured
        assert "Refusing to spawn" in result["reason"]
        assert impl_mod.DRIVE_PROVIDER_ENV in result["reason"]

    def test_headless_refusal_names_the_glob(self):
        result, _captured = _spawn(child_id="SA-CHILD", model="MunitoAI/*")

        assert "MunitoAI/*" in result["reason"]

    def test_pane_spawner_refuses_before_splitting_a_pane(self):
        result, runner = _pane_spawn(model="MunitoAI/*")

        assert result["success"] is False
        assert "Refusing to spawn" in result["reason"]
        # No pane was split, no agent started, nothing prompted.
        assert runner.arguments() == []


class TestSelectSessionSpawnerForwardsTheResolvedPair:
    """AC2: the selected spawner carries the pair for **both** transports."""

    def test_headless_selection_binds_the_pair(self):
        spawner = impl_mod._select_session_spawner(False, model=_F2_MODEL)

        assert isinstance(spawner, functools.partial)
        assert spawner.func is impl_mod._default_session_spawner
        assert spawner.keywords["model"] == _F2_MODEL

    def test_headless_selection_without_a_pair_is_the_plain_spawner(self):
        assert impl_mod._select_session_spawner(False) is (
            impl_mod._default_session_spawner
        )

    def test_injected_headless_spawner_receives_the_pair(self):
        calls: list[dict] = []

        def _recording(*_args, **kwargs):
            calls.append(kwargs)
            return {"success": True, "returncode": 0, "reason": ""}

        spawner = impl_mod._select_session_spawner(
            False, default=_recording, model=_F2_MODEL,
        )
        spawner("SA-CHILD", "/tmp/wt", 60, {})

        assert calls == [{"model": _F2_MODEL}]

    def test_pane_selection_binds_the_pair_with_focus_and_client(
        self, monkeypatch,
    ):
        monkeypatch.setattr(
            impl_mod, "_resolve_herdr_bin_path", lambda _env: FAKE_HERDR_BIN,
        )

        spawner = impl_mod._select_session_spawner(
            True, env={"HERDR_ENV": "1"}, model=_F2_MODEL,
        )

        assert isinstance(spawner, functools.partial)
        assert spawner.func is impl_mod._pane_session_spawner
        assert spawner.keywords["model"] == _F2_MODEL
        assert spawner.keywords["focus"] is False

    def test_herdr_unavailable_fallback_still_binds_the_pair(
        self, monkeypatch,
    ):
        """AC2: the fail-open headless fallback keeps the resolved pair."""
        monkeypatch.setattr(
            impl_mod, "_resolve_herdr_bin_path", lambda _env: None,
        )

        spawner = impl_mod._select_session_spawner(
            True, env={"HERDR_ENV": "1"}, model=_F2_MODEL,
        )

        assert isinstance(spawner, functools.partial)
        assert spawner.func is impl_mod._default_session_spawner
        assert spawner.keywords["model"] == _F2_MODEL


class TestPhaseDrivePinsTheResolvedPair:
    """AC2/AC6: ``phase_drive`` supplies the resolved pair to both spawners."""

    def test_pane_drive_names_the_resolved_pair_in_agent_start(
        self, monkeypatch,
    ):
        monkeypatch.setenv("HERDR_ENV", "1")
        monkeypatch.setenv("HERDR_BIN_PATH", FAKE_HERDR_BIN)
        client, runner = _pane_client(_pane_script())
        parent_reports = [
            {"success": True, "next_child": PANE_CHILD,
             "worktree_path": PANE_WORKTREE},
            {"success": True, "parent_advanced": True, "message": "advanced",
             "children_processed": []},
        ]
        resolution = {
            "resolved": _F2_MODEL,
            "source": "settings",
            "pattern": _F2_MODEL,
            "error": "",
            "available_providers": ("Local Proxy",),
        }

        with (
            patch.object(impl_mod, "wl_show", return_value={"id": "SA-PARENT"}),
            patch.object(impl_mod, "wl_show_children", return_value=[
                {"id": PANE_CHILD, "status": "open", "stage": "intake_complete"},
            ]),
            patch.object(impl_mod, "_discover_worktree", return_value=""),
            patch.object(impl_mod, "wl_add_comment", return_value=True),
        ):
            report = impl_mod.phase_drive(
                "SA-PARENT",
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                pane_sessions=True,
                pane_client=client,
                resolve_drive_model=lambda _env, _wt: dict(resolution),
            )

        assert report["success"] is True
        start_argv = runner.arguments()[2]
        assert start_argv[
            start_argv.index("--provider"):
        ] == [
            "--provider", _F2_PROVIDER,
            "--model", _F2_MODEL_ID,
            "--approve", "--no-extensions",
            "-e", str(impl_mod._confinement_extension_path()),
        ]
        assert report["children_driven"][0]["resolved_model"] == _F2_MODEL


# ---------------------------------------------------------------------------
# Driven-child store resolution (SA-0MWROFAG800719G4)
# ---------------------------------------------------------------------------
# A driven child's worktree lives in the *host* repository, but the child
# works a work item that may be owned by a different project's store (a
# ``WL-`` item driven from a SorraAgents worktree). ``_child_session_env``
# exports the store resolved for that specific child id as
# ``WL_WORKLOG_DIR`` so a plain ``wl`` call in the child reaches its own item
# instead of silently mutating a throwaway ``worktree/.worklog`` database.


class TestDrivenChildStoreResolution:
    """``_child_session_env`` exports the per-child owning store."""

    def test_foreign_prefix_child_exports_owning_store(self):
        foreign_store = Path("/projects/ContextHub/.worklog")
        with patch.object(
            impl_mod, "resolve_worklog_dir", return_value=foreign_store,
        ) as resolve:
            env = impl_mod._child_session_env(
                {},
                worktree_path="/tmp/wt-foreign",
                work_item_id="WL-0MWR2YY26002T6ZD",
            )

        resolve.assert_called_once_with("WL-0MWR2YY26002T6ZD")
        assert env[impl_mod.WORKLOG_DIR_ENV] == str(foreign_store)

    def test_same_prefix_child_exports_repository_store(self):
        repo_store = Path("/projects/SorraAgents/.worklog")
        with patch.object(
            impl_mod, "resolve_worklog_dir", return_value=repo_store,
        ) as resolve:
            env = impl_mod._child_session_env(
                {},
                worktree_path="/tmp/wt-same",
                work_item_id="SA-0MWROFAG800719G4",
            )

        resolve.assert_called_once_with("SA-0MWROFAG800719G4")
        assert env[impl_mod.WORKLOG_DIR_ENV] == str(repo_store)

    def test_unresolvable_store_omits_variable_and_warns(self, caplog):
        base = {
            "PATH": "/usr/local/bin",
            # A stale inherited value must never leak to a child whose own
            # store could not be resolved (AC Q4: degrade to cwd resolution).
            impl_mod.WORKLOG_DIR_ENV: "/stale/.worklog",
        }
        with (
            patch.object(impl_mod, "resolve_worklog_dir", return_value=None),
            caplog.at_level(logging.WARNING, logger=impl_mod.LOG.name),
        ):
            env = impl_mod._child_session_env(
                base,
                worktree_path="/tmp/wt-none",
                work_item_id="WL-0UNRESOLVABLE",
            )

        assert impl_mod.WORKLOG_DIR_ENV not in env
        assert "WL-0UNRESOLVABLE" in caplog.text

    def test_without_child_id_store_resolution_is_untouched(self):
        with patch.object(
            impl_mod, "resolve_worklog_dir", side_effect=AssertionError("called"),
        ):
            env = impl_mod._child_session_env(
                {"PATH": "/usr/local/bin"},
                worktree_path="/tmp/wt-plain",
            )

        assert impl_mod.WORKLOG_DIR_ENV not in env

    def test_real_resolver_maps_prefix_to_sibling_store(self, tmp_path, monkeypatch):
        """Integration with the real (unpatched) prefix-to-sibling resolver."""
        from shared import status_lifecycle

        sa_store = tmp_path / "SorraAgents" / ".worklog"
        sa_store.mkdir(parents=True)
        (sa_store / "config.yaml").write_text("prefix: SA\n", encoding="utf-8")
        wl_store = tmp_path / "ContextHub" / ".worklog"
        wl_store.mkdir(parents=True)
        (wl_store / "config.yaml").write_text("prefix: WL\n", encoding="utf-8")
        monkeypatch.setattr(status_lifecycle, "SIBLING_SCAN_ROOT", tmp_path)

        foreign_env = impl_mod._child_session_env(
            {}, worktree_path="/tmp/wt-foreign", work_item_id="WL-0FOREIGN",
        )
        same_env = impl_mod._child_session_env(
            {}, worktree_path="/tmp/wt-same", work_item_id="SA-0SAME",
        )

        assert foreign_env[impl_mod.WORKLOG_DIR_ENV] == str(wl_store)
        assert same_env[impl_mod.WORKLOG_DIR_ENV] == str(sa_store)

    def test_pane_allow_list_forwards_store_pointer(self):
        with patch.object(
            impl_mod, "resolve_worklog_dir",
            return_value=Path("/projects/ContextHub/.worklog"),
        ):
            env = impl_mod._child_session_env(
                {"PATH": "/usr/local/bin", "PI_SESSION_ID": "parent"},
                worktree_path=PANE_WORKTREE,
                work_item_id="WL-0FOREIGN",
            )

        pairs = impl_mod._pane_child_env(env)

        assert pairs[impl_mod.WORKLOG_DIR_ENV] == "/projects/ContextHub/.worklog"
        assert impl_mod.WORKLOG_DIR_ENV in impl_mod.PANE_CHILD_ENV_KEYS


class TestPhaseDriveChildStoreResolution:
    """``phase_drive`` hands each child the store resolved for *its* id."""

    def test_each_child_env_carries_its_own_resolved_store(self):
        stores = {
            "WL-FOREIGNCHILD": Path("/projects/ContextHub/.worklog"),
            "SA-SAMECHILD": Path("/projects/SorraAgents/.worklog"),
        }
        observed: dict[str, str] = {}

        def _fake_spawner(
            child_id, worktree_path, timeout, env, verbose=False,
        ):
            observed[child_id] = env.get(impl_mod.WORKLOG_DIR_ENV, "")
            return _spawned()

        parent_reports = [
            {
                "success": True,
                "next_child": "WL-FOREIGNCHILD",
                "worktree_path": LOCK_WORKTREE,
            },
            {
                "success": True,
                "next_child": "SA-SAMECHILD",
                "worktree_path": LOCK_WORKTREE_TWO,
            },
            {
                "success": True,
                "parent_advanced": True,
                "message": "advanced",
                "children_processed": [],
            },
        ]

        with (
            _driven_phase([
                _child_record("WL-FOREIGNCHILD"),
                _child_record("SA-SAMECHILD"),
            ]),
            patch.object(
                impl_mod, "resolve_worklog_dir",
                side_effect=lambda cid: stores.get(cid),
            ),
        ):
            report = impl_mod.phase_drive(
                LOCK_PARENT,
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                spawn_session=_fake_spawner,
            )

        assert report["success"] is True, report["message"]
        assert observed == {
            "WL-FOREIGNCHILD": str(stores["WL-FOREIGNCHILD"]),
            "SA-SAMECHILD": str(stores["SA-SAMECHILD"]),
        }


# ---------------------------------------------------------------------------
# Driven-child store resolution — end to end with the real ``wl`` CLI
# (SA-0MWROFAG800719G4 AC1/AC2/AC3/AC5/AC6)
# ---------------------------------------------------------------------------
# The unit tests above pin ``_child_session_env`` with the resolver patched.
# These tests exercise the *real* seam: a real host git repo with a managed
# git worktree (carrying the repo-tracked ``.worklog/config.yaml``) plus a
# real sibling foreign repo with its own initialised store.
# ``_child_session_env`` is built from the real prefix-to-sibling resolver,
# then the real ``wl`` CLI is run from the host worktree with that env:
#
#   * the foreign-prefix child reads/claims/comments on its own item (AC1);
#   * a same-prefix child keeps resolving the host repository's store (AC2);
#   * flag > env > cwd precedence holds against the real CLI (AC3);
#   * ``wl sync`` from the foreign worktree is still refused and no throwaway
#     ``worktree/.worklog/worklog.db`` appears (AC5);
#   * the precedence + cross-project driven-child path is automated (AC6).

_REAL_GIT = shutil.which("git")
_REAL_WL = shutil.which("wl")

#: Fixture prefixes deliberately outside the real sibling stores (``SA``,
#: ``WL``, ``OSL``) so a stray real-store match can never satisfy assertions.
_HOST_PREFIX = "HX"
_FOREIGN_PREFIX = "WX"


def _wl_honours_worklog_dir_env() -> bool:
    """Whether the installed ``wl`` honours the ``WL_WORKLOG_DIR`` fallback.

    The fallback landed in wl 1.5.1 (ContextHub WL-0MXNREW6F0059ZB0). An
    older CLI on PATH would make the E2E assertions fail for a reason outside
    this repository, so those tests skip instead.
    """
    if _REAL_WL is None:
        return False
    proc = subprocess.run(
        [_REAL_WL, "--version"], capture_output=True, text=True, check=False,
    )
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", proc.stdout or proc.stderr or "")
    if match is None:
        return False
    return tuple(int(part) for part in match.groups()) >= (1, 5, 1)


@dataclass(frozen=True)
class _RealStoreFixture:
    """A host repo + managed worktree and a sibling foreign repo's store."""

    host_root: Path
    host_store: Path
    host_worktree: Path
    foreign_root: Path
    foreign_store: Path
    foreign_item_id: str
    host_item_id: str
    base_env: dict[str, str]


def _fixture_env() -> dict[str, str]:
    """Hermetic environment for fixture git/wl subprocesses."""
    from shared.git_sandbox import fixture_git_env
    from shared.store_pointer_env import scrub_store_pointers

    return scrub_store_pointers(fixture_git_env(os.environ))


def _run_fixture(cmd: list[str], *, cwd: Path, env: dict[str, str]) -> str:
    proc = subprocess.run(
        cmd, cwd=str(cwd), env=env, input="\n",
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 0, (
        f"command failed: {cmd}\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
    )
    return proc.stdout


def _wl_json(
    args: list[str], *, cwd: Path, env: dict[str, str],
) -> tuple[subprocess.CompletedProcess, dict]:
    """Run the real ``wl`` with *args* and parse its JSON payload.

    ``wl`` writes the JSON payload to stdout on success and to stderr for
    some failure paths (e.g. ``--worklog-dir`` pointing at a store that
    does not hold the item), so either stream is accepted.
    """
    proc = subprocess.run(
        [_REAL_WL, *args], cwd=str(cwd), env=env, input="\n",
        capture_output=True, text=True, timeout=120, check=False,
    )
    text = proc.stdout.strip() or proc.stderr.strip()
    return proc, json.loads(text)


def _build_real_store_fixture(
    tmp_path: Path, monkeypatch,
) -> _RealStoreFixture:
    """Create two sibling repos with real ``wl`` stores and a host worktree."""
    from shared import status_lifecycle

    env = _fixture_env()
    host_root = tmp_path / "HostProject"
    foreign_root = tmp_path / "ForeignProject"
    for root in (host_root, foreign_root):
        root.mkdir()
        _run_fixture([_REAL_GIT, "init", "-q", "-b", "dev"], cwd=root, env=env)
        _run_fixture(
            [_REAL_GIT, "config", "user.email", "fixture@example.com"],
            cwd=root, env=env,
        )
        _run_fixture(
            [_REAL_GIT, "config", "user.name", "store resolution fixture"],
            cwd=root, env=env,
        )

    def _init_store(root: Path, prefix: str, project: str) -> None:
        _run_fixture(
            [
                _REAL_WL, "init",
                "--worklog-dir", str(root / ".worklog"),
                "--project-name", project,
                "--prefix", prefix,
                "--auto-export", "no",
                "--auto-sync", "no",
                "--agents-template", "skip",
                "--json",
            ],
            cwd=root, env=env,
        )
        # Track only ``.worklog/config.yaml`` (as the framework repository
        # does) so the host worktree carries the repo-tracked store config
        # that triggered the wrong-store resolution (SA-0MWROFAG800719G4).
        (root / ".gitignore").write_text(
            ".worklog/*\n!.worklog/config.yaml\n", encoding="utf-8",
        )

    _init_store(host_root, _HOST_PREFIX, "HostProject")
    _init_store(foreign_root, _FOREIGN_PREFIX, "ForeignProject")

    _run_fixture([_REAL_GIT, "add", "-A"], cwd=host_root, env=env)
    _run_fixture(
        [_REAL_GIT, "commit", "-qm", "fixture initial store config"],
        cwd=host_root, env=env,
    )
    host_worktree = host_root / ".worklog" / "worktrees" / "wl-fixture-child"
    _run_fixture(
        [_REAL_GIT, "worktree", "add", "-q", "--detach", str(host_worktree), "HEAD"],
        cwd=host_root, env=env,
    )

    def _create(root: Path, title: str) -> str:
        proc = subprocess.run(
            [
                _REAL_WL, "create", "-t", title,
                "--worklog-dir", str(root / ".worklog"), "--json",
            ],
            cwd=str(root), env=env, input="\n",
            capture_output=True, text=True, timeout=120, check=False,
        )
        assert proc.returncode == 0, f"wl create failed: {proc.stdout} {proc.stderr}"
        item_id = json.loads(proc.stdout)["workItem"]["id"]
        # Every real work item carries acceptance criteria; completing one
        # without them is refused by wl, so the fixture needs one too for
        # the finish-path assertions.
        _run_fixture(
            [
                _REAL_WL, "ac", "add", item_id,
                "--text", "fixture criterion",
                "--worklog-dir", str(root / ".worklog"), "--json",
            ],
            cwd=root, env=env,
        )
        return item_id

    foreign_item = _create(foreign_root, "foreign-prefix driven child fixture")
    host_item = _create(host_root, "same-prefix driven child fixture")

    # The real prefix-to-sibling scan runs against the fixture root.
    monkeypatch.setattr(status_lifecycle, "SIBLING_SCAN_ROOT", tmp_path)

    return _RealStoreFixture(
        host_root=host_root,
        host_store=host_root / ".worklog",
        host_worktree=host_worktree,
        foreign_root=foreign_root,
        foreign_store=foreign_root / ".worklog",
        foreign_item_id=foreign_item,
        host_item_id=host_item,
        base_env=env,
    )


@pytest.fixture
def real_store_fixture(tmp_path, monkeypatch):
    if _REAL_GIT is None or _REAL_WL is None:
        pytest.skip("requires git and wl on PATH for store-resolution E2E")
    if not _wl_honours_worklog_dir_env():
        pytest.skip("wl on PATH lacks the WL_WORKLOG_DIR fallback (needs >= 1.5.1)")
    return _build_real_store_fixture(tmp_path, monkeypatch)


class TestDrivenChildStoreResolutionEndToEnd:
    """Real-``wl`` evidence for the driven child's store pointer."""

    def test_foreign_child_resolves_claims_reads_and_comments_on_own_store(
        self, real_store_fixture,
    ):
        fx = real_store_fixture
        child_env = impl_mod._child_session_env(
            fx.base_env,
            worktree_path=str(fx.host_worktree),
            work_item_id=fx.foreign_item_id,
        )

        # The child env carries the store resolved for this specific id.
        assert child_env[impl_mod.WORKLOG_DIR_ENV] == str(fx.foreign_store)

        # Read from the host worktree: the foreign item is found via env.
        _proc, payload = _wl_json(
            ["show", fx.foreign_item_id, "--json"],
            cwd=fx.host_worktree, env=child_env,
        )
        assert payload["success"] is True, payload
        assert payload["workItem"]["id"] == fx.foreign_item_id

        # Claim and comment land in the foreign store, not the host one.
        _proc, payload = _wl_json(
            [
                "update", fx.foreign_item_id,
                "--status", "in_progress", "--assignee", "e2e-child", "--json",
            ],
            cwd=fx.host_worktree, env=child_env,
        )
        assert payload["success"] is True, payload

        _proc, payload = _wl_json(
            [
                "comment", "add", fx.foreign_item_id,
                "--comment", "foreign driven-child probe",
                "--author", "e2e-child", "--json",
            ],
            cwd=fx.host_worktree, env=child_env,
        )
        assert payload["success"] is True, payload

        # Persisted in the foreign store (explicit flag, neutral cwd).
        _proc, payload = _wl_json(
            [
                "comment", "list", fx.foreign_item_id,
                "--worklog-dir", str(fx.foreign_store), "--json",
            ],
            cwd=fx.foreign_root, env=fx.base_env,
        )
        comments = [c.get("comment") for c in payload["comments"]]
        assert "foreign driven-child probe" in comments

        # No throwaway store/database was created in the host worktree.
        assert not (fx.host_worktree / ".worklog" / "worklog.db").exists()

    def test_foreign_child_can_finish_item_in_own_store(self, real_store_fixture):
        fx = real_store_fixture
        child_env = impl_mod._child_session_env(
            fx.base_env,
            worktree_path=str(fx.host_worktree),
            work_item_id=fx.foreign_item_id,
        )

        # Claim the foreign child, then perform the terminal lifecycle write
        # that ``implement.py finish`` makes — both resolve through the env.
        _proc, payload = _wl_json(
            [
                "update", fx.foreign_item_id,
                "--status", "in_progress", "--assignee", "e2e-child", "--json",
            ],
            cwd=fx.host_worktree, env=child_env,
        )
        assert payload["success"] is True, payload

        _proc, payload = _wl_json(
            [
                "update", fx.foreign_item_id,
                "--status", "completed", "--stage", "in_review",
                "--assignee", "", "--json",
            ],
            cwd=fx.host_worktree, env=child_env,
        )
        assert payload["success"] is True, payload
        assert payload["workItem"]["status"] == "completed"
        assert payload["workItem"]["stage"] == "in_review"
        assert payload["workItem"]["assignee"] == ""

        _proc, payload = _wl_json(
            [
                "comment", "add", fx.foreign_item_id,
                "--comment", "foreign driven-child finish probe",
                "--author", "e2e-child", "--json",
            ],
            cwd=fx.host_worktree, env=child_env,
        )
        assert payload["success"] is True, payload

        # The terminal state and comment landed in the owning (foreign) store.
        _proc, payload = _wl_json(
            [
                "show", fx.foreign_item_id,
                "--worklog-dir", str(fx.foreign_store), "--json",
            ],
            cwd=fx.foreign_root, env=fx.base_env,
        )
        assert payload["success"] is True, payload
        assert payload["workItem"]["status"] == "completed"
        assert payload["workItem"]["stage"] == "in_review"

        _proc, payload = _wl_json(
            [
                "comment", "list", fx.foreign_item_id,
                "--worklog-dir", str(fx.foreign_store), "--json",
            ],
            cwd=fx.foreign_root, env=fx.base_env,
        )
        comments = [c.get("comment") for c in payload["comments"]]
        assert "foreign driven-child finish probe" in comments

        # The host repository's store never saw the foreign item.
        _proc, payload = _wl_json(
            ["show", fx.foreign_item_id, "--json"],
            cwd=fx.host_root, env=fx.base_env,
        )
        assert payload["success"] is False, payload

        # No throwaway store/database was created in the host worktree.
        assert not (fx.host_worktree / ".worklog" / "worklog.db").exists()

    def test_same_prefix_child_keeps_repository_store(self, real_store_fixture):
        fx = real_store_fixture
        child_env = impl_mod._child_session_env(
            fx.base_env,
            worktree_path=str(fx.host_worktree),
            work_item_id=fx.host_item_id,
        )

        assert child_env[impl_mod.WORKLOG_DIR_ENV] == str(fx.host_store)

        _proc, payload = _wl_json(
            ["show", fx.host_item_id, "--json"],
            cwd=fx.host_worktree, env=child_env,
        )
        assert payload["success"] is True, payload
        assert payload["workItem"]["id"] == fx.host_item_id

    def test_flag_beats_env_and_env_beats_cwd_on_real_cli(
        self, real_store_fixture,
    ):
        fx = real_store_fixture
        child_env = impl_mod._child_session_env(
            fx.base_env,
            worktree_path=str(fx.host_worktree),
            work_item_id=fx.foreign_item_id,
        )

        # flag > env: --worklog-dir <host store> wins over the env pointer,
        # so the foreign id is not found.
        _proc, payload = _wl_json(
            [
                "--worklog-dir", str(fx.host_store),
                "show", fx.foreign_item_id, "--json",
            ],
            cwd=fx.host_worktree, env=child_env,
        )
        assert payload["success"] is False, payload
        assert "not found" in payload["error"].lower()

        # env > cwd: the same show without the flag finds the foreign item,
        # even though the worktree carries the host repo's config.yaml.
        _proc, payload = _wl_json(
            ["show", fx.foreign_item_id, "--json"],
            cwd=fx.host_worktree, env=child_env,
        )
        assert payload["success"] is True, payload

        # cwd alone (no env pointer) does not resolve the foreign store.
        env_without_pointer = dict(child_env)
        env_without_pointer.pop(impl_mod.WORKLOG_DIR_ENV, None)
        _proc, payload = _wl_json(
            ["show", fx.foreign_item_id, "--json"],
            cwd=fx.host_worktree, env=env_without_pointer,
        )
        assert payload["success"] is False, payload

    def test_sync_from_foreign_worktree_is_refused_no_throwaway_db(
        self, real_store_fixture,
    ):
        fx = real_store_fixture
        child_env = impl_mod._child_session_env(
            fx.base_env,
            worktree_path=str(fx.host_worktree),
            work_item_id=fx.foreign_item_id,
        )

        # ``wl sync`` keeps its refusal: the pointer targets a foreign store
        # from inside the host worktree's git repository.
        proc, payload = _wl_json(
            ["sync", "--json"], cwd=fx.host_worktree, env=child_env,
        )
        assert proc.returncode != 0
        assert payload["success"] is False, payload
        assert "Cross-project sync blocked" in payload["error"]

        # No throwaway store/database was created in the host worktree.
        assert not (fx.host_worktree / ".worklog" / "worklog.db").exists()
