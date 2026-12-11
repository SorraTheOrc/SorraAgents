"""Tests for the pre-edit worktree confinement extension (SA-0MX0G2AL0007WKPX).

Two layers are pinned here:

1. **The extension's real behaviour**, driven by plain Node through
   ``skill/implement/extensions/tests/confinement_harness.mjs``. The
   ``confinement-check`` boundary is a stub executable supplied through
   ``IMPLEMENT_CONFINEMENT_CHECK``, so no test needs a real git worktree (and
   the path rule itself stays tested once, in Python, by
   ``test_driven_confinement_guard.py``). These tests skip cleanly when
   ``node`` is unavailable.
2. **The spawner wiring**: both driven-child spawners keep
   ``--no-extensions`` *and* pass the explicit ``-e <extension>`` that Pi
   honours regardless of discovery being disabled, resolving the path
   relative to ``implement.py`` (so the installed
   ``~/.pi/agent/skills/implement`` symlink works), and both report it for
   diagnosis — including in the ``phase_drive`` ``children_driven`` entry.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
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

from skill.implement.scripts import implement as impl_mod
from skill.shared.tests import fake_herdr_cli as fake

SKILL_ROOT = _SKILLS_ROOT / "implement"
EXTENSION_TS = SKILL_ROOT / "extensions" / "worktree_confinement.ts"
EXTENSION_JS = SKILL_ROOT / "extensions" / "worktree_confinement.js"
HARNESS = SKILL_ROOT / "extensions" / "tests" / "confinement_harness.mjs"

PANE_CHILD = "SA-0MX0G2AL0007WKPX"
PANE_WORKTREE = "/wt/confinement-child"
PANE_TITLE = "Pre-edit confinement"
FAKE_HERDR_BIN = "/fake/bin/herdr"
PANE_AGENT_NAME = impl_mod.agent_name_for_child(PANE_CHILD)

_NODE = shutil.which("node")
_WORKTREE_ENV = "IMPLEMENT_WORKTREE_PATH"
_CHECKER_ENV = "IMPLEMENT_CONFINEMENT_CHECK"

#: Emitted by the stub boundary; ``$STUB_LOG`` / ``$STUB_JSON`` / ``$STUB_EXIT``
#: let each scenario choose the verdict without reimplementing the path policy.
_STUB_CHECKER = """#!/bin/sh
printf '%s\\n' "$@" >> "$STUB_LOG"
printf '%s\\n' "$STUB_JSON"
exit "${STUB_EXIT:-0}"
"""


def _require_node() -> str:
    """The node binary, or skip (AC: the harness skips cleanly without node)."""
    if _NODE is None:
        pytest.skip("node is not installed; the extension harness needs it")
    return _NODE


def _stub_checker(tmp_path: Path) -> tuple[Path, Path]:
    """Write the stub ``confinement-check`` executable and its invocation log."""
    checker = tmp_path / "confinement-check"
    checker.write_text(_STUB_CHECKER, encoding="utf-8")
    checker.chmod(0o755)
    return checker, tmp_path / "checker.log"


def _run_harness(
    node: str,
    *,
    tool: str = "write",
    target: str,
    cwd: str,
    worktree: str | None,
    checker: Path | None,
    tmp_path: Path,
    verdict: dict | None = None,
    exit_code: int = 0,
    extra_env: dict[str, str] | None = None,
) -> tuple[dict, list[str]]:
    """Drive the extension's handler once; return its JSON + checker argv log."""
    log = tmp_path / "checker.log"
    if log.exists():
        log.unlink()
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {_WORKTREE_ENV, _CHECKER_ENV, "STUB_LOG", "STUB_JSON",
                       "STUB_EXIT"}
    }
    if worktree is not None:
        env[_WORKTREE_ENV] = worktree
    if checker is not None:
        env[_CHECKER_ENV] = str(checker)
    env.update(
        {
            "STUB_LOG": str(log),
            "STUB_JSON": json.dumps(verdict if verdict is not None else {}),
            "STUB_EXIT": str(exit_code),
        }
    )
    env.update(extra_env or {})

    proc = subprocess.run(
        [
            node,
            str(HARNESS),
            "--tool", tool,
            "--path", target,
            "--cwd", cwd,
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, (
        f"harness failed: {proc.stdout!r} {proc.stderr!r}"
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["error"] is None, payload["error"]
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return payload, calls


def _checker_targets(calls: list[str]) -> list[str]:
    """The ``--path`` values the stub checker was invoked with."""
    return [
        calls[index + 1]
        for index, token in enumerate(calls)
        if token == "--path"
    ]


# ---------------------------------------------------------------------------
# 1. Extension behaviour (real handler, stub policy boundary)
# ---------------------------------------------------------------------------


class TestExtensionBehaviour:
    """The handler maps the checker's verdict, never its own path policy."""

    def test_allowed_target_is_not_blocked(self, tmp_path):
        node = _require_node()
        checker, _ = _stub_checker(tmp_path)
        worktree = "/wt/allowed"

        payload, calls = _run_harness(
            node,
            target=f"{worktree}/src/a.ts",
            cwd=worktree,
            worktree=worktree,
            checker=checker,
            tmp_path=tmp_path,
            verdict={
                "allowed": True,
                "worktree": worktree,
                "cwd": f"{worktree}/src/a.ts",
                "reason": "inside the declared worktree",
            },
            exit_code=0,
        )

        assert payload["result"] is None
        assert _checker_targets(calls) == [f"{worktree}/src/a.ts"]

    def test_main_checkout_target_is_blocked_naming_worktree_and_path(
        self, tmp_path,
    ):
        node = _require_node()
        checker, _ = _stub_checker(tmp_path)
        worktree = "/wt/driven-child"
        main_checkout = "/repo/main"

        payload, _ = _run_harness(
            node,
            target=f"{main_checkout}/src/a.ts",
            cwd=worktree,
            worktree=worktree,
            checker=checker,
            tmp_path=tmp_path,
            verdict={
                "allowed": False,
                "worktree": worktree,
                "cwd": f"{main_checkout}/src/a.ts",
                "checkout_root": main_checkout,
                "reason": (
                    "outside the declared worktree: the main checkout"
                ),
            },
            exit_code=1,
        )

        result = payload["result"]
        assert result is not None and result["block"] is True
        reason = result["reason"]
        assert worktree in reason
        assert f"{main_checkout}/src/a.ts" in reason
        assert "inside" in reason

    def test_sibling_worktree_target_is_blocked(self, tmp_path):
        node = _require_node()
        checker, _ = _stub_checker(tmp_path)
        worktree = "/wt/mine"
        sibling = "/wt/sibling-item"

        payload, _ = _run_harness(
            node,
            target=f"{sibling}/docs/x.md",
            cwd=worktree,
            worktree=worktree,
            checker=checker,
            tmp_path=tmp_path,
            verdict={
                "allowed": False,
                "worktree": worktree,
                "cwd": f"{sibling}/docs/x.md",
                "checkout_root": sibling,
                "reason": "outside the declared worktree",
            },
            exit_code=1,
        )

        result = payload["result"]
        assert result is not None and result["block"] is True
        assert sibling in result["reason"]
        assert worktree in result["reason"]

    def test_edit_tool_calls_are_inspected_too(self, tmp_path):
        node = _require_node()
        checker, _ = _stub_checker(tmp_path)
        worktree = "/wt/mine"

        payload, calls = _run_harness(
            node,
            tool="edit",
            target="/repo/main/src/a.ts",
            cwd=worktree,
            worktree=worktree,
            checker=checker,
            tmp_path=tmp_path,
            verdict={"allowed": False, "worktree": worktree, "cwd": "/repo/main/src/a.ts"},
            exit_code=1,
        )

        assert payload["result"]["block"] is True
        assert len(_checker_targets(calls)) == 1

    def test_relative_target_resolves_against_the_session_cwd(self, tmp_path):
        node = _require_node()
        checker, _ = _stub_checker(tmp_path)
        worktree = "/wt/mine"

        _payload, calls = _run_harness(
            node,
            target="src/nested/b.ts",
            cwd=worktree,
            worktree=worktree,
            checker=checker,
            tmp_path=tmp_path,
            verdict={"allowed": True, "worktree": worktree},
            exit_code=0,
        )

        assert _checker_targets(calls) == [f"{worktree}/src/nested/b.ts"]

    def test_home_relative_target_is_expanded_not_resolved_under_cwd(
        self, tmp_path,
    ):
        """``~/x`` must be judged as the home path the tool will write.

        Resolving it as ``<cwd>/~/x`` would make an out-of-worktree write look
        confined — a bypass, not a convenience.
        """
        node = _require_node()
        checker, _ = _stub_checker(tmp_path)
        worktree = "/wt/mine"
        home = str(tmp_path / "home")
        Path(home).mkdir()

        _payload, calls = _run_harness(
            node,
            target="~/notes.txt",
            cwd=worktree,
            worktree=worktree,
            checker=checker,
            tmp_path=tmp_path,
            verdict={"allowed": False, "worktree": worktree},
            exit_code=1,
            extra_env={"HOME": home},
        )

        assert _checker_targets(calls) == [f"{home}/notes.txt"]

    def test_verdict_is_authoritative_no_local_policy(self, tmp_path):
        """A checker that allows a main-checkout path is obeyed (AC2).

        This is the anti-duplication pin: if the extension ever grew its own
        prefix rule, this allowed verdict would be overridden by it.
        """
        node = _require_node()
        checker, _ = _stub_checker(tmp_path)
        worktree = "/wt/mine"

        payload, calls = _run_harness(
            node,
            target="/repo/main/src/a.ts",
            cwd=worktree,
            worktree=worktree,
            checker=checker,
            tmp_path=tmp_path,
            verdict={"allowed": True, "worktree": worktree},
            exit_code=0,
        )

        assert payload["result"] is None
        assert _checker_targets(calls) == ["/repo/main/src/a.ts"]

    def test_unusable_declaration_fails_closed(self, tmp_path):
        node = _require_node()
        checker, _ = _stub_checker(tmp_path)

        payload, _ = _run_harness(
            node,
            target="/wt/mine/a.ts",
            cwd="/wt/mine",
            worktree="relative/not-absolute",
            checker=checker,
            tmp_path=tmp_path,
            verdict={
                "allowed": False,
                "worktree": "relative/not-absolute",
                "cwd": "/wt/mine/a.ts",
                "reason": (
                    "IMPLEMENT_WORKTREE_PATH='relative/not-absolute' is not an "
                    "absolute path"
                ),
            },
            exit_code=1,
        )

        result = payload["result"]
        assert result is not None and result["block"] is True
        assert "relative/not-absolute" in result["reason"]

    def test_missing_checker_fails_closed(self, tmp_path):
        node = _require_node()
        missing = tmp_path / "does-not-exist"

        payload, _ = _run_harness(
            node,
            target="/wt/mine/a.ts",
            cwd="/wt/mine",
            worktree="/wt/mine",
            checker=missing,
            tmp_path=tmp_path,
        )

        result = payload["result"]
        assert result is not None and result["block"] is True
        assert "/wt/mine" in result["reason"]

    def test_unset_worktree_env_is_a_noop_and_never_runs_the_checker(
        self, tmp_path,
    ):
        node = _require_node()
        checker, _ = _stub_checker(tmp_path)

        payload, calls = _run_harness(
            node,
            target="/anywhere/a.ts",
            cwd="/anywhere",
            worktree=None,
            checker=checker,
            tmp_path=tmp_path,
        )

        assert payload["result"] is None
        assert calls == []

    def test_bash_tool_calls_are_not_inspected(self, tmp_path):
        """Documented limitation: shell redirects are not classified (AC7)."""
        node = _require_node()
        checker, _ = _stub_checker(tmp_path)

        payload, calls = _run_harness(
            node,
            tool="bash",
            target="/repo/main/a.ts",
            cwd="/wt/mine",
            worktree="/wt/mine",
            checker=checker,
            tmp_path=tmp_path,
            verdict={"allowed": False, "worktree": "/wt/mine"},
            exit_code=1,
        )

        assert payload["result"] is None
        assert calls == []


# ---------------------------------------------------------------------------
# 2. Spawner wiring (AC4) and report diagnosis
# ---------------------------------------------------------------------------


class _FakeCompleted:
    """Minimal ``subprocess.CompletedProcess`` stand-in."""

    def __init__(self, returncode: int = 0):
        self.stdout = ""
        self.stderr = ""
        self.returncode = returncode


def _spawn_headless() -> tuple[dict, dict]:
    """Invoke ``_default_session_spawner`` with external boundaries patched."""
    captured: dict = {}

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        return _FakeCompleted()

    with (
        patch.object(
            impl_mod, "_resolve_pi_bin", return_value="/usr/local/bin/pi",
        ),
        patch.object(impl_mod.subprocess, "run", side_effect=_fake_run),
    ):
        result = impl_mod._default_session_spawner(
            "SA-CHILD",
            worktree_path="/tmp/wt",
            timeout=3600,
            env={"PATH": "/usr/local/bin"},
        )
    return result, captured


def _pane_env() -> dict:
    return {
        "PATH": "/usr/local/bin",
        "HERDR_ENV": "1",
        "HERDR_BIN_PATH": FAKE_HERDR_BIN,
    }


def _pane_client():
    script = [
        {"stdout": fake.pane_info_response("w1:p9")},
        {"stdout": fake.pane_info_response("w1:p9")},
        {"stdout": fake.agent_started_response(PANE_AGENT_NAME, "w1:p9")},
        {
            "stdout": fake.agent_prompted_response(
                PANE_AGENT_NAME, "w1:p9",
            )
        },
    ]
    runner = fake.FakeHerdrRunner(script)
    client = impl_mod.HerdrSessionClient(
        herdr_bin=FAKE_HERDR_BIN, env=_pane_env(), runner=runner,
    )
    return client, runner


class TestSpawnersLoadTheConfinementExtension:
    """Both transports pass ``-e <extension>`` while keeping isolation."""

    def test_headless_spawner_passes_extension_with_no_extensions(self):
        result, captured = _spawn_headless()
        cmd = captured["cmd"]
        extension = str(impl_mod._confinement_extension_path())

        assert result["success"] is True
        assert "--no-extensions" in cmd
        assert cmd[cmd.index("-e") + 1] == extension
        assert Path(extension).is_file()

    def test_headless_spawner_reports_the_extension_path(self):
        result, _captured = _spawn_headless()

        assert result["confinement_extension"] == str(
            impl_mod._confinement_extension_path()
        )

    def test_pane_spawner_passes_extension_with_no_extensions(self):
        client, runner = _pane_client()

        result = impl_mod._pane_session_spawner(
            PANE_CHILD, PANE_WORKTREE, 3600, impl_mod._child_session_env(
                _pane_env(), worktree_path=PANE_WORKTREE,
            ),
            client=client, child_title=PANE_TITLE,
        )

        start_argv = runner.arguments()[2]
        assert result["success"] is True
        assert "--no-extensions" in start_argv
        assert start_argv[start_argv.index("-e") + 1] == str(
            impl_mod._confinement_extension_path()
        )
        assert result["confinement_extension"] == str(
            impl_mod._confinement_extension_path()
        )

    def test_extension_path_is_resolved_relative_to_implement_py(self):
        module_file = Path(impl_mod.__file__).resolve()

        assert impl_mod._confinement_extension_path() == (
            module_file.parent.parent
            / "extensions"
            / "worktree_confinement.ts"
        )

    def test_extension_path_survives_the_installed_symlink(self, tmp_path):
        """``~/.pi/agent/skills/implement`` is a symlink: resolve through it."""
        installed = tmp_path / "skills" / "implement"
        installed.parent.mkdir(parents=True)
        installed.symlink_to(SKILL_ROOT, target_is_directory=True)

        with patch.object(
            impl_mod, "__file__", str(installed / "scripts" / "implement.py"),
        ):
            resolved = impl_mod._confinement_extension_path()

        assert resolved == EXTENSION_TS.resolve()
        assert resolved.is_file()
        assert not str(resolved).startswith(str(installed))

    def test_drive_report_records_the_extension_path(self):
        """The ``children_driven`` entry carries the loaded extension (AC4)."""
        extension = str(impl_mod._confinement_extension_path())
        seen: list[str] = []

        def _headless(child_id, worktree_path, timeout, env, verbose=False):
            seen.append(child_id)
            return {
                "success": True,
                "returncode": 0,
                "reason": "",
                "confinement_extension": extension,
            }

        parent_reports = [
            {
                "success": True,
                "next_child": PANE_CHILD,
                "worktree_path": PANE_WORKTREE,
            },
            {
                "success": True,
                "parent_advanced": True,
                "message": "advanced",
                "children_processed": [],
            },
        ]

        with (
            patch.object(impl_mod, "wl_show", return_value={"id": "SA-PARENT"}),
            patch.object(
                impl_mod,
                "wl_show_children",
                return_value=[
                    {
                        "id": PANE_CHILD,
                        "status": "open",
                        "stage": "intake_complete",
                    },
                ],
            ),
            patch.object(impl_mod, "_discover_worktree", return_value=""),
            patch.object(impl_mod, "wl_add_comment", return_value=True),
        ):
            report = impl_mod.phase_drive(
                "SA-PARENT",
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                spawn_session=_headless,
            )

        assert seen == [PANE_CHILD]
        assert report["children_driven"][0]["confinement_extension"] == extension


# ---------------------------------------------------------------------------
# 3. Structure: no duplicated path policy, write/edit only
# ---------------------------------------------------------------------------


class TestExtensionStructure:
    """The rule lives in Python; the extension is the thin Pi entry point."""

    def test_logic_module_defers_to_confinement_check(self):
        source = EXTENSION_JS.read_text(encoding="utf-8")

        assert "confinement-check" in source
        assert "implement.py" in source
        # No second classification scheme: the module never shells out to git.
        assert "rev-parse" not in source

    def test_entry_point_registers_write_and_edit_only(self):
        source = EXTENSION_TS.read_text(encoding="utf-8")

        assert 'pi.on("tool_call"' in source
        assert 'isToolCallEventType("write", event)' in source
        assert 'isToolCallEventType("edit", event)' in source
        assert 'isToolCallEventType("bash", event)' not in source

    def test_no_policy_duplication_in_the_entry_point(self):
        source = EXTENSION_TS.read_text(encoding="utf-8")

        # The entry point only wires the handler; the judgement (and the
        # checker subprocess) lives in worktree_confinement.js.
        assert "child_process" not in source
        assert "execFile" not in source
        assert "rev-parse" not in source
        assert "checkWriteTarget" in source
