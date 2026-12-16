"""Regression: a leaked ``WL_WORKLOG_DIR`` cannot redirect a suite subprocess's store.

Tracer-bullet coverage for SA-0MXPLVKQA000GLNA. ``implement.py drive`` exports
``WL_WORKLOG_DIR`` into every driven child session so a plain ``wl`` call
reaches the child's owning store (SA-0MWROFAG800719G4). The child's
dev-push full-suite gate then spawns the full suite through the test runner,
whose subprocesses inherited that pointer. ``wl`` honours ``WL_WORKLOG_DIR``
over cwd-based discovery, so fresh-repo/temp-project fixtures
(``skill/intake/tests/test_intake_fresh_repo_e2e.py`` and the shared group's
temp-project tests) resolved the SorraAgents store instead of their own temp
store and failed (~8 failures).

The fix layers a store-pointer scrub over every test subprocess environment at
the canonical chokepoint (:func:`test_runner.subprocess_env_with_scrubbed_overrides`,
which :func:`run_tests._suite_command_env` builds on) — never touching the
driven child session's own environment, which keeps the variable for ``wl``
store resolution.

Pinned contracts:

* ``run_tests._suite_command_env()`` carries no ``WL_WORKLOG_DIR`` even when the
  process exports one (AC1);
* a real suite subprocess spawned through ``run_tests._run_cmd`` cannot see
  the exported pointer, and a fresh temp project's ``wl create`` lands in its
  own store, not the exported pointer's store — the driven-child full-suite
  gate is green under an exported ``WL_WORKLOG_DIR`` (AC2);
* ``test_runner.subprocess_env_with_scrubbed_overrides`` scrubs the pointer
  (AC1);
* the driven child session environment built by ``implement.py`` still exports
  ``WL_WORKLOG_DIR`` for a foreign-prefix child, so SA-0MWROFAG800719G4 is not
  regressed (AC3).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (
    str(REPO_ROOT),
    str(REPO_ROOT / "skill"),
    str(REPO_ROOT / "skill" / "test" / "scripts"),
):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import run_tests
from test_runner import subprocess_env_with_scrubbed_overrides

_POINTER = "WL_WORKLOG_DIR"


def _init_store(store: Path, name: str, prefix: str) -> None:
    """Initialise a minimal ``.worklog`` store at *store*."""
    import subprocess

    proc = subprocess.run(
        [
            "wl", "init",
            "--worklog-dir", str(store),
            "--project-name", name,
            "--prefix", prefix,
            "--auto-export", "no",
            "--auto-sync", "no",
            "--json",
        ],
        input="\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, f"wl init failed: {proc.stdout} {proc.stderr}"
    assert store.is_dir(), f"store not created: {store}"


def test_suite_command_env_scrubs_worklog_store_pointer(monkeypatch):
    """AC1: the suite command env strips an exported ``WL_WORKLOG_DIR``."""
    monkeypatch.setenv(_POINTER, "/projects/SorraAgents/.worklog")

    env = run_tests._suite_command_env()

    assert _POINTER not in env
    # Scrubbing is env-only — the exporting process keeps its own pointer for
    # ``wl`` store resolution (the driven child session's contract).
    import os

    assert os.environ[_POINTER] == "/projects/SorraAgents/.worklog"


def test_subprocess_env_helper_scrubs_worklog_store_pointer(monkeypatch):
    """AC1: the shared test-subprocess env builder scrubs the pointer."""
    monkeypatch.setenv(_POINTER, "/projects/SorraAgents/.worklog")

    env = subprocess_env_with_scrubbed_overrides()

    assert _POINTER not in env
    assert env.get("PATH"), "unrelated variables must be preserved"


def test_run_cmd_spawned_suite_cannot_see_exported_pointer(tmp_path, monkeypatch):
    """AC2 (behavioural): a real spawned suite subprocess sees no pointer."""
    monkeypatch.setenv(_POINTER, "/projects/SorraAgents/.worklog")

    proc = run_tests._run_cmd(
        [sys.executable, "-c", "import os; print(os.environ.get('WL_WORKLOG_DIR', ''))"],
        tmp_path,
        timeout=120,
    )

    assert proc.returncode == 0, f"probe failed: {proc.stdout} {proc.stderr}"
    assert proc.stdout.strip() == "", (
        "suite subprocess inherited the exported WL_WORKLOG_DIR pointer"
    )


def test_exported_pointer_does_not_redirect_fresh_project_store(tmp_path, monkeypatch):
    """AC2: a fresh project's ``wl`` through the gate env uses its own store.

    Reproduces the leaked-pointer mechanism end to end: the driven child
    session exports ``WL_WORKLOG_DIR`` pointing at a *victim* store; a suite
    subprocess spawned from a fresh temp project runs a plain ``wl create``
    (no ``--worklog-dir`` flag, cwd-based discovery). With the pointer scrubbed
    the item lands in the temp project's own store; without it, ``wl`` writes
    into the victim store.
    """
    victim_store = tmp_path / "victim" / ".worklog"
    _init_store(victim_store, "Pointer-Victim", "VIC")

    project = tmp_path / "fresh-project"
    project.mkdir()
    project_store = project / ".worklog"
    _init_store(project_store, "Fresh-Project", "PRJ")

    monkeypatch.setenv(_POINTER, str(victim_store))

    proc = run_tests._run_cmd(
        ["wl", "create", "--title", "pointer isolation probe", "--json"],
        project,
        timeout=120,
    )

    assert proc.returncode == 0, (
        f"wl create in fresh project failed: {proc.stdout} {proc.stderr}"
    )
    import json

    data = json.loads(proc.stdout)
    item = data.get("workItem", data)
    assert str(item["id"]).startswith("PRJ-"), (
        f"item {item['id']!r} landed in the exported pointer's store, not the "
        "fresh project's own store"
    )

    victim_listing = run_tests._run_cmd(
        ["wl", "list", "--worklog-dir", str(victim_store), "--json"],
        tmp_path,
        timeout=60,
    )
    assert victim_listing.returncode == 0, victim_listing.stderr
    assert json.loads(victim_listing.stdout).get("count") == 0, (
        "the exported pointer's store was mutated by the fresh project's wl call"
    )


def test_driven_child_session_keeps_pointer_for_foreign_worktree():
    """AC3: the driven child's own env still exports its owning store."""
    sys.path.insert(0, str(REPO_ROOT / "skill" / "implement" / "scripts"))
    import implement as impl_mod

    foreign_store = Path("/projects/ContextHub/.worklog")
    from unittest.mock import patch

    with patch.object(impl_mod, "resolve_worklog_dir", return_value=foreign_store):
        env = impl_mod._child_session_env(
            {},
            worktree_path="/tmp/wt-foreign",
            work_item_id="WL-0MWR2YY26002T6ZD",
        )

    assert env[_POINTER] == str(foreign_store)


@pytest.mark.parametrize("pointer", ("WL_WORKLOG_DIR",))
def test_scrubbed_pointer_names_are_not_leaked_in_diagnostics(pointer, monkeypatch, capsys):
    """The diagnostic names scrubbed variables (never their values)."""
    from test_runner import _reset_scrub_diagnostic, log_repository_override_scrub

    _reset_scrub_diagnostic()
    monkeypatch.setenv(pointer, "/secret/store/.worklog")
    log_repository_override_scrub()

    err = capsys.readouterr().err
    assert pointer in err, "the diagnostic must name the scrubbed variable"
    assert "/secret/store" not in err, "the diagnostic must never print values"
