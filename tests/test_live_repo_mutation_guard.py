"""Guard-fires proofs for both live-repo mutation guard entry points (F2, SA-0MUG30HV8004HV94).

Covers:

- AC3 — the repo-root-conftest guard (``skill/shared/live_repo_guard.py``)
  fires on a mutation and names the offending test, run as a real nested
  pytest session inside a ``tmp_path`` repository;
- AC4 — the ``run_tests.py`` snapshot guard (F4) exits non-zero when the
  configured suite command mutates a ref;
- AC5 — no false positives: churn in an unrelated repository, a no-op run, and
  agent-worktree churn (branch advance, plus registration/removal mid-run
  including the ``--track`` branch config) do not trip the guard
  (SA-0MUINEW6X0034C65);
- working-tree attribution (SA-0MUIJAHXS003M7BG): a concurrent sibling commit
  of already-dirty work keeps the session green and prints the exclusion note,
  while damage starting from a clean checkout still fails and names the test.

No live checkout is mutated to obtain any proof; every mutation happens in a
``tmp_path`` repository created through ``shared.git_sandbox``.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from shared import git_sandbox as gs
from shared.process_semaphore import nested_semaphore_dir
from test.scripts.run_tests import guarded_run_all

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD_MODULE = REPO_ROOT / "skill" / "shared" / "live_repo_guard.py"
RUN_TESTS = REPO_ROOT / "skill" / "test" / "scripts" / "run_tests.py"
MARKER_ENV = "LIVE_REPO_GUARD_ACTIVE"

#: Outer wall-time ceiling for every nested subprocess in this module. It must
#: stay strictly above the *internal* bound a nested run can wait out, or the
#: proof dies as ``TimeoutExpired`` instead of reporting the mutation
#: (SA-0MY7IRRFX0062ZZY). ``_NESTED_PACING_ENV`` holds that bound to
#: ``NESTED_LOCK_TIMEOUT_SECONDS`` so the arithmetic leaves real headroom for
#: the nested pytest startup plus the suite itself.
NESTED_RUN_TIMEOUT_SECONDS = 180

#: Bounded slot wait a nested run may take (seconds) — see ``_child_env``.
NESTED_LOCK_TIMEOUT_SECONDS = 30

#: Host-pacing overrides a nested run must carry (SA-0MY7IRRFX0062ZZY).
#:
#: ``TEST_CPU_THRESHOLD`` above 100 is the runner's documented escape hatch:
#: host CPU usage is reported on a 0-100 scale, so the availability gate
#: (SA-0MXIV59PR008683O) returns immediately without sampling. Without it a
#: nested ``run_tests.py`` on a busy host waits up to ``TEST_CPU_WAIT_TIMEOUT``
#: (default 1800 s) for CPU headroom — ten times this module's outer ceiling,
#: hence the observed ``TimeoutExpired`` flake. ``TEST_LOCK_TIMEOUT`` bounds
#: the semaphore wait to a fraction of the outer ceiling; the isolated
#: namespace above means it is normally instant.
#:
#: Neither override weakens a production guarantee: concurrency and CPU pacing
#: are covered by their own suites (``skill/test/tests/test_run_tests_cpu_gate.py``,
#: ``skill/shared/tests/test_wait_for_cpu.py``), and the guard behaviour under
#: proof here is orthogonal to them.
_NESTED_PACING_ENV = {
    "TEST_CPU_THRESHOLD": "101",
    "TEST_LOCK_TIMEOUT": str(NESTED_LOCK_TIMEOUT_SECONDS),
}


def _child_env() -> dict[str, str]:
    """Environment for a nested run: no repo overrides, no guard marker, and
    an isolated semaphore namespace.

    ``PI_SEMAPHORE_DIR`` is set by the autouse ``_isolated_nested_semaphore``
    fixture to a directory beside (never inside) the fixture repo, so the
    nested runner never contends for the host-wide ``"test"`` slot this outer
    suite holds (SA-0MUY6U05F008RG86). It is copied explicitly so the
    isolation is visible at the call site rather than an implicit inheritance.

    ``fixture_git_env`` (not ``sanitized_git_env``) is used so the nested suites'
    own ``git add``/``commit`` in throwaway repositories can never stage into an
    inherited ``GIT_INDEX_FILE`` — the finish gate's temporary index
    (SA-0MVWQ4FZ4003S0GE).

    ``_NESTED_PACING_ENV`` is applied **last** so an ambient host-pacing
    variable (``TEST_CPU_THRESHOLD``, ``TEST_LOCK_TIMEOUT``) can never stall a
    nested run past ``NESTED_RUN_TIMEOUT_SECONDS`` — see its comment for the
    timeout-flake this removes (SA-0MY7IRRFX0062ZZY).
    """
    env = gs.fixture_git_env()
    env.pop(MARKER_ENV, None)
    if "PI_SEMAPHORE_DIR" in os.environ:
        env["PI_SEMAPHORE_DIR"] = os.environ["PI_SEMAPHORE_DIR"]
    env.update(_NESTED_PACING_ENV)
    return env


@pytest.fixture(autouse=True)
def _isolated_nested_semaphore(tmp_path, monkeypatch):
    """Isolate nested-run semaphore acquisition (SA-0MUY6U05F008RG86).

    The nested ``run_tests.py`` invocations in this module execute while the
    outer suite already holds a host-wide ``"test"`` semaphore slot; without
    an isolated namespace they would wait behind it and deadlock when two
    full suites run concurrently. The directory lives beside every fixture
    repo (``tmp_path``), never inside one, so it cannot trip the live-repo
    guard.
    """
    monkeypatch.setenv("PI_SEMAPHORE_DIR", str(nested_semaphore_dir(tmp_path)))


def _init_guard_repo(base: Path, name: str = "victim") -> Path:
    """Create a committed repo with the conventional Python ignores.

    The initial commit gives the default branch a valid object so fixtures can
    create branches; the ``.gitignore`` mirrors a real repo (``__pycache__`` and
    ``.pytest_cache`` are generated by the nested pytest run and must not be
    mistaken for a mutation).
    """
    repo = gs.init_repo(base / name)
    (repo / ".gitignore").write_text(
        "__pycache__/\n*.pyc\n.pytest_cache/\n.worklog/\n", encoding="utf-8"
    )
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    return repo


def _write_guard_conftest(repo: Path) -> None:
    """Write a conftest that arms the shared guard for *repo*."""
    (repo / "conftest.py").write_text(
        textwrap.dedent(
            f"""
            import importlib.util
            from pathlib import Path

            _GUARD = Path({str(GUARD_MODULE)!r})
            _spec = importlib.util.spec_from_file_location("_live_repo_guard", _GUARD)
            _module = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_module)


            def pytest_configure(config):
                _module.register(config, root=Path(__file__).resolve().parent)
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )


def _run_nested_pytest(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args],
        cwd=str(repo),
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=NESTED_RUN_TIMEOUT_SECONDS,
        check=False,
    )


# ---------------------------------------------------------------------------
# AC3 — conftest entry point
# ---------------------------------------------------------------------------


class TestConftestGuardFires:
    def test_mutating_test_is_failed_and_named(self, tmp_path):
        repo = _init_guard_repo(tmp_path)
        _write_guard_conftest(repo)
        (repo / "test_mutator.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            "def test_creates_a_branch():\n"
            "    subprocess.run(\n"
            "        ['git', '-C', str(Path(__file__).resolve().parent),\n"
            "         'branch', 'intruder'],\n"
            "        check=True,\n"
            "    )\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(repo)

        combined = proc.stdout + proc.stderr
        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined
        assert "test_creates_a_branch" in combined
        # The guard is real: the branch really was created.
        assert gs.run_git(repo, ["rev-parse", "--verify", "refs/heads/intruder"]).returncode == 0

    def test_config_rewrite_is_failed_and_named(self, tmp_path):
        """Config rewrites are still genuine mutations after the exclusion fix."""
        repo = _init_guard_repo(tmp_path)
        _write_guard_conftest(repo)
        (repo / "test_config_mutator.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            "def test_rewrites_config():\n"
            "    subprocess.run(['git', '-C', str(Path(__file__).resolve().parent),\n"
            "                    'config', '--local', 'user.name', 'intruder'], check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(repo)

        combined = proc.stdout + proc.stderr
        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined
        assert "user.name" in combined


# ---------------------------------------------------------------------------
# AC4 — run_tests.py entry point
# ---------------------------------------------------------------------------


def _run_configured_suite(repo: Path) -> subprocess.CompletedProcess:
    """Run the repository's configured suite through ``run_tests.py``.

    A single invocation point so every nested runner call in this module shares
    one outer wall-time ceiling (``NESTED_RUN_TIMEOUT_SECONDS``) and one child
    environment (``_child_env``, including the host-pacing overrides).
    """
    return subprocess.run(
        [
            sys.executable,
            str(RUN_TESTS),
            "--project-root",
            str(repo),
            "--scope",
            "full",
            "--json",
        ],
        cwd=str(repo),
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=NESTED_RUN_TIMEOUT_SECONDS,
        check=False,
    )


class TestRunTestsGuardFires:
    def test_configured_command_mutating_a_ref_fails_the_run(self, tmp_path):
        repo = _init_guard_repo(tmp_path)
        (repo / ".pi").mkdir()
        (repo / ".pi" / "test-config.json").write_text(
            json.dumps({"suiteCommands": ["bash mutate.sh"]}), encoding="utf-8"
        )
        (repo / "mutate.sh").write_text(
            "#!/bin/sh\ngit branch intruder\n", encoding="utf-8"
        )
        (repo / "mutate.sh").chmod(0o755)
        (repo / "tests").mkdir()
        (repo / "tests" / "test_noop.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )

        proc = _run_configured_suite(repo)

        combined = proc.stdout + proc.stderr
        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined
        assert "refs/heads/intruder" in combined

    def test_clean_configured_suite_passes(self, tmp_path):
        repo = _init_guard_repo(tmp_path, "clean")
        (repo / ".pi").mkdir()
        (repo / ".pi" / "test-config.json").write_text(
            json.dumps({"suiteCommands": ["bash noop.sh"]}), encoding="utf-8"
        )
        (repo / "noop.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (repo / "noop.sh").chmod(0o755)

        proc = _run_configured_suite(repo)

        assert proc.returncode == 0, proc.stdout + proc.stderr


class TestNestedRunPacingIsolation:
    """Host-pacing immunity of the nested runner (SA-0MY7IRRFX0062ZZY).

    A nested ``run_tests.py`` gates on host CPU availability before it takes a
    concurrency slot, bounded by ``TEST_CPU_WAIT_TIMEOUT`` (default 1800 s).
    On a busy host that bound is ten times this module's outer ceiling, so the
    guard proof died as ``TimeoutExpired`` from ``communicate()`` rather than
    reporting the mutation — the flake this class pins. Both bounds are
    overridden in ``_child_env``; these tests keep it that way.
    """

    def test_child_env_pins_the_host_pacing_overrides(self):
        """The nested environment overrides both bounds, well under the ceiling."""
        env = _child_env()

        # Above 100 is the runner's documented "gate disabled" threshold.
        assert float(env["TEST_CPU_THRESHOLD"]) > 100.0
        lock_timeout = float(env["TEST_LOCK_TIMEOUT"])
        assert 0.0 < lock_timeout < NESTED_RUN_TIMEOUT_SECONDS

    def test_hostile_ambient_pacing_still_reports_the_mutation(self, tmp_path, monkeypatch):
        """An ambient hostile threshold cannot stall the guard proof.

        The ambient values here are deliberately pathological (every CPU reading
        is at or above the threshold, with a one-second bound and no slot wait),
        so a nested run honouring them fails *fast but blind* — a CPU/slot
        notice, never ``live-repo mutation``. The override in ``_child_env`` must
        win, leaving the mutation itself as the only failure.
        """
        monkeypatch.setenv("TEST_CPU_THRESHOLD", "0")
        monkeypatch.setenv("TEST_CPU_WAIT_TIMEOUT", "1")
        monkeypatch.setenv("TEST_LOCK_TIMEOUT", "0")

        repo = _init_guard_repo(tmp_path)
        (repo / ".pi").mkdir()
        (repo / ".pi" / "test-config.json").write_text(
            json.dumps({"suiteCommands": ["bash mutate.sh"]}), encoding="utf-8"
        )
        (repo / "mutate.sh").write_text(
            "#!/bin/sh\ngit branch intruder\n", encoding="utf-8"
        )
        (repo / "mutate.sh").chmod(0o755)

        proc = _run_configured_suite(repo)
        combined = proc.stdout + proc.stderr

        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined, combined
        assert "refs/heads/intruder" in combined, combined


class TestGuardedRunAllOwnership:
    """Guard-ownership parity at the canonical programmatic API (SA-0MUH1MJL6003767Q).

    ``guarded_run_all`` is the single source of truth for outer live-repo
    guard ownership: the CLI and ``implement.py``'s finish gate both delegate
    to it. These tests exercise it programmatically and assert the ownership
    contract — owns when the marker is unset (snapshot + detect + clear),
    stands down when the marker is already set by an outer guard.
    """

    def _isolate_pacer(self, monkeypatch) -> None:
        """Neutralise the host-wide test semaphore for in-process runs.

        The guard-ownership contract is orthogonal to concurrency pacing; a
        saturated shared semaphore (other agents running suites) would make
        these tests wait/time out. The pacer is exercised elsewhere
        (SA-0MTG5U75A001F1RG).
        """
        from test.scripts import run_tests as _rt

        monkeypatch.setattr(_rt, "_test_concurrency_slot", lambda: contextlib.nullcontext())

    def _mutating_repo(self, tmp_path: Path, name: str = "victim") -> Path:
        repo = _init_guard_repo(tmp_path, name)
        (repo / ".pi").mkdir()
        (repo / ".pi" / "test-config.json").write_text(
            json.dumps({"suiteCommands": ["bash mutate.sh"]}), encoding="utf-8"
        )
        (repo / "mutate.sh").write_text(
            "#!/bin/sh\ngit branch intruder\n", encoding="utf-8"
        )
        (repo / "mutate.sh").chmod(0o755)
        return repo

    def test_owns_checkout_and_detects_mutation(self, tmp_path, monkeypatch):
        """Marker unset → own the checkout: mutation detected, marker cleared."""
        repo = self._mutating_repo(tmp_path)
        monkeypatch.delenv(MARKER_ENV, raising=False)
        self._isolate_pacer(monkeypatch)

        result = guarded_run_all(cwd=repo, use_cache=False)

        assert result["success"] is False
        assert "live_repo_mutation" in result
        assert "intruder" in result["live_repo_mutation"]
        assert MARKER_ENV not in os.environ

    def test_clean_run_reports_no_mutation(self, tmp_path, monkeypatch):
        """Marker unset, clean suite → success with no mutation key."""
        repo = _init_guard_repo(tmp_path, "clean")
        (repo / ".pi").mkdir()
        (repo / ".pi" / "test-config.json").write_text(
            json.dumps({"suiteCommands": ["bash noop.sh"]}), encoding="utf-8"
        )
        (repo / "noop.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (repo / "noop.sh").chmod(0o755)
        monkeypatch.delenv(MARKER_ENV, raising=False)
        self._isolate_pacer(monkeypatch)

        result = guarded_run_all(cwd=repo, use_cache=False)

        assert result["success"] is True
        assert "live_repo_mutation" not in result
        assert MARKER_ENV not in os.environ

    def test_stands_down_when_marker_preset(self, tmp_path, monkeypatch):
        """Marker preset → an outer guard owns; do not detect or clear."""
        repo = self._mutating_repo(tmp_path, "nested")
        monkeypatch.setenv(MARKER_ENV, "1")
        self._isolate_pacer(monkeypatch)

        result = guarded_run_all(cwd=repo, use_cache=False)

        # The nested call must NOT double-report the mutation...
        assert "live_repo_mutation" not in result
        # ...and must not clear the outer guard's marker.
        assert os.environ.get(MARKER_ENV) == "1"

    def test_marker_set_during_owned_run(self, tmp_path, monkeypatch):
        """Marker unset → set for the duration of run_all (inner guard down)."""
        repo = _init_guard_repo(tmp_path, "owned")
        (repo / ".pi").mkdir()
        (repo / ".pi" / "test-config.json").write_text(
            json.dumps({"suiteCommands": ["bash probe.sh"]}), encoding="utf-8"
        )
        # Probe writes the marker value it observes to a file OUTSIDE the repo
        # (writing inside the checkout would itself be a mutation), proving the
        # marker is exported to the suite subprocess (so the inner conftest
        # guard stands down) while the outer guard owns the checkout.
        probe_out = tmp_path / "marker_seen.txt"
        (repo / "probe.sh").write_text(
            f'#!/bin/sh\nprintf "%s" "$LIVE_REPO_GUARD_ACTIVE" > "{probe_out}"\n',
            encoding="utf-8",
        )
        (repo / "probe.sh").chmod(0o755)
        monkeypatch.delenv(MARKER_ENV, raising=False)
        self._isolate_pacer(monkeypatch)

        result = guarded_run_all(cwd=repo, use_cache=False)

        assert result["success"] is True
        assert probe_out.read_text(encoding="utf-8") == "1"
        assert MARKER_ENV not in os.environ


# ---------------------------------------------------------------------------
# AC5 — no false positives
# ---------------------------------------------------------------------------


class TestNoFalsePositives:
    def test_unrelated_repo_churn_does_not_trip_the_guard(self, tmp_path):
        root = _init_guard_repo(tmp_path, "root")
        _write_guard_conftest(root)
        other = _init_guard_repo(tmp_path, "other")
        (root / "test_ok.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            f"OTHER = Path({str(other)!r})\n\n"
            "def test_churns_other_repo():\n"
            "    subprocess.run(['git', '-C', str(OTHER), 'branch', 'other-only'],\n"
            "                   check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(root)

        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert gs.run_git(other, ["rev-parse", "--verify", "refs/heads/other-only"]).returncode == 0

    def test_noop_session_reports_clean(self, tmp_path):
        root = _init_guard_repo(tmp_path, "root")
        _write_guard_conftest(root)
        (root / "test_ok.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )

        proc = _run_nested_pytest(root)

        assert proc.returncode == 0, proc.stdout + proc.stderr

    def test_agent_worktree_churn_does_not_trip_the_guard(self, tmp_path):
        root = _init_guard_repo(tmp_path, "root")
        agent_wt = root / ".worklog" / "worktrees" / "wl-agent"
        gs.add_worktree(root, agent_wt, "wl-agent")
        _write_guard_conftest(root)
        (root / "test_ok.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            f"WT = Path({str(agent_wt)!r})\n\n"
            "def test_agent_worktree_commits():\n"
            "    (WT / 'agent.txt').write_text('agent')\n"
            "    subprocess.run(['git', '-C', str(WT), 'add', '-A'], check=True)\n"
            "    subprocess.run(['git', '-C', str(WT), 'commit', '-qm', 'agent work'],\n"
            "                   check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(root)

        assert proc.returncode == 0, proc.stdout + proc.stderr

    def test_worktree_registration_churn_does_not_trip_the_guard(self, tmp_path):
        """Registering an agent worktree mid-run is churn, not a mutation.

        Regression for SA-0MUINEW6X0034C65: the excluded set grows while the
        authoritative diff stays empty, which used to fail the running test
        with ``(no differences)``.
        """
        root = _init_guard_repo(tmp_path, "root")
        agent_wt = root / ".worklog" / "worktrees" / "wl-mid"
        _write_guard_conftest(root)
        (root / "test_registers_worktree.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            f"ROOT = Path({str(root)!r})\n"
            f"WT = Path({str(agent_wt)!r})\n\n"
            "def test_registers_worktree():\n"
            "    subprocess.run(['git', '-C', str(ROOT), 'worktree', 'add',\n"
            "                    '-b', 'wl-mid', str(WT)], check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(root)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "live-repo mutation" not in combined
        assert agent_wt.exists()  # the worktree really was registered

    def test_tracked_worktree_registration_churn_does_not_trip_the_guard(
        self, tmp_path
    ):
        """``--track`` registration writes branch config: still not a mutation."""
        root = _init_guard_repo(tmp_path, "root")
        agent_wt = root / ".worklog" / "worktrees" / "wl-mid"
        _write_guard_conftest(root)
        (root / "test_registers_tracked_worktree.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            f"ROOT = Path({str(root)!r})\n"
            f"WT = Path({str(agent_wt)!r})\n\n"
            "def test_registers_tracked_worktree():\n"
            "    subprocess.run(['git', '-C', str(ROOT), 'worktree', 'add',\n"
            "                    '--track', '-b', 'wl-mid', str(WT), 'dev'],\n"
            "                   check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(root)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "live-repo mutation" not in combined

    def test_worktree_removal_churn_does_not_trip_the_guard(self, tmp_path):
        """Removing an agent worktree mid-run (branch retained) is not a mutation."""
        root = _init_guard_repo(tmp_path, "root")
        agent_wt = root / ".worklog" / "worktrees" / "wl-agent"
        gs.add_worktree(root, agent_wt, "wl-agent")
        _write_guard_conftest(root)
        (root / "test_removes_worktree.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            f"ROOT = Path({str(root)!r})\n"
            f"WT = Path({str(agent_wt)!r})\n\n"
            "def test_removes_worktree():\n"
            "    subprocess.run(['git', '-C', str(ROOT), 'worktree', 'remove', str(WT)],\n"
            "                   check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(root)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "live-repo mutation" not in combined

    def test_linked_worktree_guard_ignores_sibling_worktree_churn(self, tmp_path):
        """Guard armed at a linked-worktree root ignores sibling churn.

        ``implement.py finish`` runs the suite from a linked worktree; the
        exclusion anchor must therefore be the main checkout, or every sibling
        commit looks like a mutation (SA-0MUINEW6X0034C65).
        """
        root = _init_guard_repo(tmp_path, "root")
        guarded_wt = root / ".worklog" / "worktrees" / "wl-guarded"
        sibling_wt = root / ".worklog" / "worktrees" / "wl-sibling"
        gs.add_worktree(root, guarded_wt, "wl-guarded")
        gs.add_worktree(root, sibling_wt, "wl-sibling")
        _write_guard_conftest(guarded_wt)
        (guarded_wt / "test_ok.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            f"SIBLING = Path({str(sibling_wt)!r})\n\n"
            "def test_sibling_commits():"
            "\n"
            "    (SIBLING / 'sibling.txt').write_text('sibling')\n"
            "    subprocess.run(['git', '-C', str(SIBLING), 'add', '-A'], check=True)\n"
            "    subprocess.run(['git', '-C', str(SIBLING), 'commit', '-qm', 'sibling work'],\n"
            "                   check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(guarded_wt)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "live-repo mutation" not in combined


# ---------------------------------------------------------------------------
# SA-0MV8311B3005DNG8 — ownership-based exclusion (nested-pytest proofs)
#
# End-to-end proofs that the ownership fix works through the real inner guard
# (``live_repo_guard.py``) and the outer guard (``guarded_run_all``): a ref
# checked out in a registered worktree **other than the guard's own root** is
# concurrent-infrastructure churn; everything under the main checkout's
# ``.worklog/`` (including ``.worklog/tmp-worktree-*``) is churn; and the
# guard root's own branch stays monitored. Confirmed-fires proofs that must
# stay green are unmarked.
# ---------------------------------------------------------------------------

def _main_with_linked_guard_worktree(tmp_path):
    """A main checkout on ``dev`` plus a linked guard worktree.

    Mirrors the shape ``implement.py`` creates: the main checkout owns
    ``dev`` and the guard runs from a linked worktree under
    ``<main>/.worklog/worktrees/``. Returns ``(main_checkout, guard_root)``.
    """
    repo = gs.init_repo(tmp_path / "main", default_branch="dev")
    (repo / ".gitignore").write_text(
        ".worklog/\n__pycache__/\n*.pyc\n.pytest_cache/\n", encoding="utf-8"
    )
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    guarded = repo / ".worklog" / "worktrees" / "wl-guarded"
    gs.add_worktree(repo, guarded, "wl-guarded")
    return repo, guarded


class TestOwnershipNoFalsePositivesNested:
    """End-to-end proofs that concurrent infrastructure churn is invisible.

    These arm the **real** inner guard (``live_repo_guard.py`` via a conftest)
    and the **real** outer guard (``guarded_run_all``) at a linked-worktree
    root inside a ``tmp_path`` repo, then mutate the main checkout exactly as
    a concurrent ``implement.py finish`` does. Both entry points must exit 0
    with no "live-repo mutation" text. RED (guard fires on the false
    positive) until the ownership fix lands.
    """

    def test_concurrent_dev_fast_forward_yields_clean_diff(self, tmp_path):
        """AC1 (direct): snapshots taken around a concurrent finish's
        ``fetch`` + ``merge --ff-only`` of the main checkout's ``dev`` (the
        local ref and the remote-tracking ref) must yield
        ``diff_snapshots(before, after)["changed"] is False`` when armed at
        the linked worktree root."""
        repo, guarded = _main_with_linked_guard_worktree(tmp_path)
        origin = gs.init_bare_remote(tmp_path / "origin.git")
        gs.add_remote(repo, "origin", str(origin))
        gs.run_git(repo, ["push", "-u", "origin", "dev"], check=True)
        scratch = tmp_path / "scratch"
        gs.run_git(tmp_path, ["clone", "-q", "-b", "dev", str(origin), "scratch"],
                   check=True)
        (scratch / "advance.txt").write_text("advance\n", encoding="utf-8")
        gs.commit_all(scratch, "advance dev")
        gs.run_git(scratch, ["push", "origin", "dev"], check=True)

        before = gs.snapshot_repo_state(guarded)
        gs.run_git(repo, ["fetch", "origin", "dev"], check=True)
        gs.run_git(repo, ["merge", "--ff-only", "origin/dev"], check=True)
        after = gs.snapshot_repo_state(guarded)

        assert gs.diff_snapshots(before, after)["changed"] is False
        # The fast-forward really happened.
        assert after["refs"]["refs/heads/dev"] != before["refs"]["refs/heads/dev"]

    def test_concurrent_dev_fast_forward_does_not_trip_linked_guard(
        self, tmp_path,
    ):
        """AC2: a concurrent finish fast-forwards the main checkout's
        ``refs/heads/dev`` (fetch + ``merge --ff-only``, remote-tracking ref
        included); the guard armed at the guarded worktree must stay green."""
        repo, guarded = _main_with_linked_guard_worktree(tmp_path)
        origin = gs.init_bare_remote(tmp_path / "origin.git")
        gs.add_remote(repo, "origin", str(origin))
        gs.run_git(repo, ["push", "-u", "origin", "dev"], check=True)
        _write_guard_conftest(guarded)

        # Advance ``dev`` on origin the way another agent's finish does: a
        # scratch clone commits and pushes; the main checkout then fetches and
        # fast-forwards its local ``dev`` (plus the remote-tracking ref).
        scratch = tmp_path / "scratch"
        gs.run_git(tmp_path, ["clone", "-q", "-b", "dev", str(origin), "scratch"],
                   check=True)
        (scratch / "advance.txt").write_text("advance\n", encoding="utf-8")
        gs.commit_all(scratch, "advance dev")
        gs.run_git(scratch, ["push", "origin", "dev"], check=True)

        # The nested test (running inside the guard worktree) reproduces the
        # concurrent finish's main-checkout fetch + ff.
        dev_before = gs.run_git(repo, ["rev-parse", "refs/heads/dev"]).stdout.strip()
        (guarded / "test_concurrent_finish.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            f"MAIN = Path({str(repo)!r})\n\n"
            "def test_finish_fast_forwards_dev():\n"
            "    subprocess.run(['git', '-C', str(MAIN), 'fetch', 'origin', 'dev'],\n"
            "                   check=True)\n"
            "    subprocess.run(['git', '-C', str(MAIN), 'merge', '--ff-only',\n"
            "                   'origin/dev'], check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(guarded)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "live-repo mutation" not in combined
        # The fast-forward really happened: the shared integration ref moved.
        dev_after = gs.run_git(repo, ["rev-parse", "refs/heads/dev"]).stdout.strip()
        assert dev_after != dev_before

    def test_concurrent_dev_fast_forward_outer_guard_stays_green(
        self, tmp_path, monkeypatch,
    ):
        """AC2 (outer entry point): ``guarded_run_all`` armed at the linked
        worktree root must exit 0 when ``dev`` fast-forwards concurrently."""
        repo, guarded = _main_with_linked_guard_worktree(tmp_path)
        origin = gs.init_bare_remote(tmp_path / "origin.git")
        gs.add_remote(repo, "origin", str(origin))
        gs.run_git(repo, ["push", "-u", "origin", "dev"], check=True)

        scratch = tmp_path / "scratch"
        gs.run_git(tmp_path, ["clone", "-q", "-b", "dev", str(origin), "scratch"],
                   check=True)
        (scratch / "advance.txt").write_text("advance\n", encoding="utf-8")
        gs.commit_all(scratch, "advance dev")
        gs.run_git(scratch, ["push", "origin", "dev"], check=True)

        # The suite command (run by the outer guard inside the guarded
        # worktree) reproduces the concurrent finish fast-forward.
        (guarded / ".pi").mkdir(exist_ok=True)
        (guarded / ".pi" / "test-config.json").write_text(
            json.dumps({"suiteCommands": ["bash concurrent_finish.sh"]}),
            encoding="utf-8",
        )
        (guarded / "concurrent_finish.sh").write_text(
            "#!/bin/sh\n"
            f"git -C {repo} fetch origin dev\n"
            f"git -C {repo} merge --ff-only origin/dev\n",
            encoding="utf-8",
        )
        (guarded / "concurrent_finish.sh").chmod(0o755)

        from test.scripts import run_tests as _rt

        monkeypatch.setattr(_rt, "_test_concurrency_slot", lambda: contextlib.nullcontext())
        result = guarded_run_all(cwd=guarded, use_cache=False)

        assert result["success"] is True, result
        assert "live_repo_mutation" not in result, result

    def test_tmp_worktree_churn_does_not_trip_linked_guard(self, tmp_path):
        """AC3: registering + committing in a ``.worklog/tmp-worktree-*``
        worktree mid-run is churn, not a mutation — the worktree stays
        registered (before and after the run), so its branch is excluded via
        the worktree-list anchor even though it lives outside the legacy
        ``.worklog/worktrees/`` directory."""
        repo, guarded = _main_with_linked_guard_worktree(tmp_path)
        _write_guard_conftest(guarded)
        tmp_wt = repo / ".worklog" / "tmp-worktree-abc123"

        (guarded / "test_tmp_churn.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            f"REPO = Path({str(repo)!r})\n"
            f"TMP_WT = Path({str(tmp_wt)!r})\n\n"
            "def test_registers_and_commits_tmp_worktree():\n"
            "    subprocess.run(['git', '-C', str(REPO), 'worktree', 'add',\n"
            "                    '-b', 'tmp-branch', str(TMP_WT)], check=True)\n"
            "    (TMP_WT / 'tmp.txt').write_text('tmp\\n')\n"
            "    subprocess.run(['git', '-C', str(TMP_WT), 'add', '-A'], check=True)\n"
            "    subprocess.run(['git', '-C', str(TMP_WT), 'commit', '-qm', 'tmp work'],\n"
            "                   check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(guarded)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "live-repo mutation" not in combined
        assert "(no differences)" not in combined

    def test_tmp_worktree_register_remove_cycle_is_invisible(self, tmp_path):
        """AC3: a ``--track`` register→remove cycle that completes entirely
        inside the guard window (branch and tracking config retained) must
        not trip the guard and must never produce the "(no differences)"
        false failure (SA-0MUINEW6X0034C65)."""
        repo, guarded = _main_with_linked_guard_worktree(tmp_path)
        _write_guard_conftest(guarded)
        cycle_wt = repo / ".worklog" / "tmp-worktree-in-window"

        (guarded / "test_cycle.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            f"REPO = Path({str(repo)!r})\n"
            f"CYCLE_WT = Path({str(cycle_wt)!r})\n\n"
            "def test_register_then_remove_inside_window():\n"
            "    subprocess.run(['git', '-C', str(REPO), 'worktree', 'add',\n"
            "                    '--track', '-b', 'window-branch', str(CYCLE_WT),\n"
            "                    'dev'], check=True)\n"
            "    subprocess.run(['git', '-C', str(REPO), 'worktree', 'remove',\n"
            "                   '--force', str(CYCLE_WT)], check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(guarded)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "live-repo mutation" not in combined
        assert "(no differences)" not in combined
        # The branch really was created and retained by the cycle.
        assert gs.run_git(repo, ["rev-parse", "--verify", "refs/heads/window-branch"]).returncode == 0


class TestOwnershipConfirmedFiresNested:
    """Genuine mutations must keep failing at both entry points.

    The ownership fix must NOT hide: (a) a non-excluded config rewrite
    (``core.bare``), (b) adding/deleting a tracked file in the guarded
    working tree, or (c) moving the guard's **own** root branch. Proofs (a)
    and (b) fire against the current code and stay green (unmarked); proof
    (c) only fires once the guard root's own branch is monitored by the fix,
    so it is a red tracer until then.
    """

    def test_core_bare_config_rewrite_is_failed_and_named(self, tmp_path):
        """A non-excluded config key rewrite still fails the guarded run."""
        _repo, guarded = _main_with_linked_guard_worktree(tmp_path)
        _write_guard_conftest(guarded)
        (guarded / "test_config_mutator.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            "def test_rewrites_core_bare():\n"
            "    subprocess.run(['git', '-C', str(Path(__file__).resolve().parent),\n"
            "                    'config', '--local', 'core.bare', 'true'],\n"
            "                   check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(guarded)

        combined = proc.stdout + proc.stderr
        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined
        assert "core.bare" in combined

    def test_tracked_file_add_is_failed_and_named(self, tmp_path):
        """Adding a tracked file in the guarded working tree still fails."""
        _repo, guarded = _main_with_linked_guard_worktree(tmp_path)
        _write_guard_conftest(guarded)
        (guarded / "test_file_add.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            "def test_adds_tracked_file():\n"
            "    root = Path(__file__).resolve().parent\n"
            "    (root / 'intruder.txt').write_text('intruder\\n')\n"
            "    subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(guarded)

        combined = proc.stdout + proc.stderr
        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined
        assert "intruder.txt" in combined

    def test_tracked_file_delete_is_failed_and_named(self, tmp_path):
        """Deleting a tracked file in the guarded working tree still fails."""
        _repo, guarded = _main_with_linked_guard_worktree(tmp_path)
        _write_guard_conftest(guarded)
        (guarded / "test_file_delete.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            "def test_deletes_tracked_file():\n"
            "    root = Path(__file__).resolve().parent\n"
            "    (root / 'README.md').unlink()\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(guarded)

        combined = proc.stdout + proc.stderr
        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined
        assert "README.md" in combined

    def test_guard_own_root_branch_move_is_failed(self, tmp_path):
        """AC1: the guard root's own branch stays monitored — moving
        ``refs/heads/wl-guarded`` must fail the run (currently the own root IS
        excluded by the ``.worklog/worktrees/`` anchor, so this is RED until
        the ownership fix monitors it).

        The move is a tree-identical ``commit-tree`` + ``update-ref`` from the
        main checkout so ONLY the branch ref moves (the guarded working tree
        stays untouched) — a real commit would also churn untracked fixture
        files and give a false positive.
        """
        repo, guarded = _main_with_linked_guard_worktree(tmp_path)
        _write_guard_conftest(guarded)
        (guarded / "test_moves_own_root_branch.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            f"REPO = Path({str(repo)!r})\n"
            f"GUARDED = Path({str(guarded)!r})\n\n"
            "def test_moves_guard_root_branch():\n"
            "    parent = subprocess.run(['git', '-C', str(GUARDED), 'rev-parse', 'HEAD'],\n"
            "                           check=True, capture_output=True, text=True).stdout.strip()\n"
            "    tree = subprocess.run(['git', '-C', str(GUARDED), 'rev-parse', 'HEAD^{tree}'],\n"
            "                          check=True, capture_output=True, text=True).stdout.strip()\n"
            "    sub = subprocess.run(['git', '-C', str(GUARDED), 'commit-tree', tree, '-p', parent,\n"
            "                          '-m', 'fresh'],\n"
            "                         check=True, capture_output=True, text=True)\n"
            "    fresh = sub.stdout.strip()\n"
            "    subprocess.run(['git', '-C', str(REPO), 'update-ref',\n"
            "                   'refs/heads/wl-guarded', fresh], check=True)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(guarded)

        combined = proc.stdout + proc.stderr
        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined


# ---------------------------------------------------------------------------
# Teardown ordering — guard must run AFTER fixture finalisation
# ---------------------------------------------------------------------------


class TestTeardownRunsAfterFixtureFinalisation:
    """Regression: the guard's own ``subprocess`` call must not observe a
    still-active ``monkeypatch`` of ``subprocess``.

    ``pytest_runtest_teardown`` is the hook pytest uses to finalise fixtures,
    including ``monkeypatch``. If the guard's implementation of that hook runs
    first, a test that replaces ``subprocess.Popen`` (as the audit queue tests
    do) leaves the replacement active while the guard snapshots the repo — the
    guard then calls ``subprocess.run`` and raises
    ``TypeError: ... does not support the context manager protocol``, the
    monkeypatch finaliser never runs, and every later test errors.
    """

    def test_monkeypatched_subprocess_popen_does_not_break_guard(self, tmp_path):
        repo = _init_guard_repo(tmp_path)
        _write_guard_conftest(repo)
        (repo / "test_patches_subprocess.py").write_text(
            "import subprocess\n\n"
            "class _NoContextPopen:\n"
            "    returncode = 0\n"
            "    def communicate(self, timeout=None):\n"
            "        return '', ''\n"
            "    def kill(self):\n"
            "        pass\n\n"
            "def test_patches_popen(monkeypatch):\n"
            "    monkeypatch.setattr(subprocess, 'Popen', _NoContextPopen)\n"
            "    assert subprocess.Popen is _NoContextPopen\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(repo)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "TypeError" not in combined, combined
        assert "live-repo mutation" not in combined, combined


# ---------------------------------------------------------------------------
# WL-0MV5MYBKJ0033P8U — concurrent dev / remote-tracking ref movement must not
# trip either guard entry point; genuine mutations still do
# ---------------------------------------------------------------------------


def _repo_with_origin_refs(tmp_path: Path, name: str = "victim") -> Path:
    """A dev-checkout repo with origin remote-tracking refs (dev + feature-x)."""
    repo = gs.init_repo(tmp_path / name, default_branch="dev")
    (repo / ".gitignore").write_text(
        "__pycache__/\n*.pyc\n.pytest_cache/\n.worklog/\n", encoding="utf-8"
    )
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    origin = gs.init_bare_remote(tmp_path / f"{name}-origin.git")
    gs.add_remote(repo, "origin", str(origin))
    gs.run_git(repo, ["push", "-u", "origin", "dev"], check=True)
    gs.run_git(
        repo, ["update-ref", "refs/remotes/origin/feature-x", "HEAD"], check=True
    )
    return repo


class TestConcurrencyExcludedNested:
    """Concurrent dev/origin ref movement is invisible to the inner per-test guard.

    AC4 (parent WL-0MV5MYBKJ0033P8U): a test body that advances
    ``refs/heads/dev`` and ``refs/remotes/origin/dev`` mid-run passes the
    session clean via the shared helper exclusion; a sibling test creating a
    new non-excluded branch still fails and names the test.
    """

    def test_dev_and_origin_ref_moves_pass_session_clean(self, tmp_path):
        """AC4: advancing dev + origin/dev + an arbitrary origin/* ref between
        the guard snapshots must not trip the inner per-test guard."""
        repo = _repo_with_origin_refs(tmp_path)
        _write_guard_conftest(repo)
        (repo / "test_concurrent_moves.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            "ROOT = Path(r'" + str(repo) + "')\n\n"
            "def _advance_ref(ref):\n"
            "    parent = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'],\n"
            "                           check=True, capture_output=True, text=True).stdout.strip()\n"
            "    tree = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD^{tree}'],\n"
            "                          check=True, capture_output=True, text=True).stdout.strip()\n"
            "    fresh = subprocess.run(['git', '-C', str(ROOT), 'commit-tree', tree, '-p', parent,\n"
            "                           '-m', 'advance'],\n"
            "                          check=True, capture_output=True, text=True).stdout.strip()\n"
            "    subprocess.run(['git', '-C', str(ROOT), 'update-ref', ref, fresh], check=True)\n\n"
            "def test_advances_dev_and_origin_refs():\n"
            "    for ref in ('refs/heads/dev', 'refs/remotes/origin/dev',\n"
            "                 'refs/remotes/origin/feature-x'):\n"
            "        _advance_ref(ref)\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(repo)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "live-repo mutation" not in combined

    def test_new_non_excluded_branch_still_fails_and_names_test(self, tmp_path):
        """AC4: a sibling test creating a new non-excluded branch still fails
        and names the offending test (both before and after the exclusion)."""
        repo = _repo_with_origin_refs(tmp_path, "adversary")
        _write_guard_conftest(repo)
        (repo / "test_mutator.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            "def test_creates_feature_branch():\n"
            "    subprocess.run(\n"
            "        ['git', '-C', str(Path(__file__).resolve().parent),\n"
            "         'branch', 'feature-x'],\n"
            "        check=True,\n"
            "    )\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(repo)

        combined = proc.stdout + proc.stderr
        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined
        assert "test_creates_feature_branch" in combined


class TestConcurrencyExcludedOuterGuard:
    """AC5: ``guarded_run_all`` tolerates dev/origin ref movement mid-run.

    A suite command that moves ``refs/heads/dev`` + ``refs/remotes/origin/*``
    (as a sibling agent's finish fast-forward / concurrent fetch-push does)
    yields a clean run via the shared helper; a suite command creating a new
    non-excluded branch still fails the run.
    """

    @staticmethod
    def _isolate_pacer(monkeypatch) -> None:
        from test.scripts import run_tests as _rt

        monkeypatch.setattr(
            _rt, "_test_concurrency_slot", lambda: contextlib.nullcontext()
        )

    def test_dev_and_origin_ref_moves_run_clean(self, tmp_path, monkeypatch):
        """AC5: a suite command advancing dev + origin refs mid-run does not
        produce a ``live_repo_mutation``."""
        repo = _repo_with_origin_refs(tmp_path)
        (repo / ".pi").mkdir()
        (repo / ".pi" / "test-config.json").write_text(
            json.dumps({"suiteCommands": ["bash concurrent_moves.sh"]}),
            encoding="utf-8",
        )
        (repo / "concurrent_moves.sh").write_text(
            "#!/bin/sh\n"
            "parent=$(git rev-parse HEAD)\n"
            "tree=$(git rev-parse 'HEAD^{tree}')\n"
            "fresh=$(git commit-tree \"$tree\" -p \"$parent\" -m advance)\n"
            "git update-ref refs/heads/dev \"$fresh\"\n"
            "git update-ref refs/remotes/origin/dev \"$fresh\"\n"
            "git update-ref refs/remotes/origin/feature-x \"$fresh\"\n",
            encoding="utf-8",
        )
        (repo / "concurrent_moves.sh").chmod(0o755)
        monkeypatch.delenv(MARKER_ENV, raising=False)
        self._isolate_pacer(monkeypatch)

        result = guarded_run_all(cwd=repo, use_cache=False)

        assert result["success"] is True, result
        assert "live_repo_mutation" not in result, result

    def test_new_non_excluded_branch_still_fails_run(self, tmp_path, monkeypatch):
        """AC5: a suite command creating a new non-excluded branch still fails
        the run and names the ref."""
        repo = _repo_with_origin_refs(tmp_path, "adversary")
        (repo / ".pi").mkdir()
        (repo / ".pi" / "test-config.json").write_text(
            json.dumps({"suiteCommands": ["bash mutate.sh"]}), encoding="utf-8"
        )
        (repo / "mutate.sh").write_text(
            "#!/bin/sh\ngit branch feature-x\n", encoding="utf-8"
        )
        (repo / "mutate.sh").chmod(0o755)
        monkeypatch.delenv(MARKER_ENV, raising=False)
        self._isolate_pacer(monkeypatch)

        result = guarded_run_all(cwd=repo, use_cache=False)

        assert result["success"] is False
        assert "live_repo_mutation" in result
        assert "feature-x" in result["live_repo_mutation"]


# ---------------------------------------------------------------------------
# WL-0MVPE2BY9001CR9O — the inner guard also covers the MAIN CHECKOUT when a
# direct pytest run is started from a linked worktree
# ---------------------------------------------------------------------------


class TestConftestGuardCoversMainCheckout:
    """A worktree-scoped pytest run that mutates the main checkout must fail.

    The 2026-10-26 incident class: a run started in
    ``<main>/.worklog/worktrees/<wl-…>`` unlinked tracked files in ``<main>``
    and no guard could see it, because both guards snapshotted only their own
    root. The inner plugin now snapshots every reachable checkout.
    """

    def test_worktree_run_deleting_a_main_checkout_file_is_failed_and_named(
        self, tmp_path
    ):
        main = _init_guard_repo(tmp_path, "main")
        worktree = gs.add_worktree(
            main, main / ".worklog" / "worktrees" / "wl-agent", "wl-agent"
        )
        _write_guard_conftest(worktree)
        victim = main / "README.md"
        mutator = tmp_path / "delete_main_file.py"
        mutator.write_text(
            "from pathlib import Path\n" + f"Path({str(victim)!r}).unlink()\n",
            encoding="utf-8",
        )
        (worktree / "test_main_checkout_mutator.py").write_text(
            "import subprocess\n"
            "import sys\n\n"
            "def test_deletes_a_main_checkout_file():\n"
            "    subprocess.run(\n"
            f"        [sys.executable, {str(mutator)!r}],\n"
            "        check=True,\n"
            "    )\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(worktree)

        combined = proc.stdout + proc.stderr
        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined, combined
        # The message names the mutated checkout AND the mutated path.
        assert "README.md" in combined, combined
        assert str(main.resolve()) in combined, combined
        assert "main checkout" in combined, combined
        # The guard is real: the deletion really happened.
        assert not victim.exists()

    def test_worktree_run_leaving_the_main_checkout_alone_stays_green(self, tmp_path):
        """No new false positives: a clean worktree-scoped run stays green."""
        main = _init_guard_repo(tmp_path, "main-clean")
        worktree = gs.add_worktree(
            main, main / ".worklog" / "worktrees" / "wl-agent", "wl-agent"
        )
        _write_guard_conftest(worktree)
        (worktree / "test_noop.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )

        proc = _run_nested_pytest(worktree)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "live-repo mutation" not in combined, combined


# ---------------------------------------------------------------------------
# SA-0MUIJAHXS003M7BG — working-tree churn attributed to a concurrent session
# ---------------------------------------------------------------------------
# The inner plugin inherits the shared ``git_sandbox`` attribution rule: a path
# that was already dirty when the session started and is clean at session end
# was resolved by a concurrent sibling session, so the session stays green and
# the exclusion is printed as an informational note. Damage that starts from a
# clean checkout still fails the session and names the offending test.


def _init_dev_guard_repo(base: Path, name: str = "victim") -> Path:
    """A guardable repo whose default branch is the shared integration ``dev``.

    The concurrency exclusion for ``refs/heads/dev`` (WL-0MV5MYBKJ0033P8U) is
    what makes a *commit* by a concurrent session attributable here: a sibling
    session commits on the shared integration branch, exactly as the 2026-10-19
    incident's commit ``7de44be9`` did.
    """
    repo = gs.init_repo(base / name, default_branch="dev")
    (repo / ".gitignore").write_text(
        "__pycache__/\n*.pyc\n.pytest_cache/\n.worklog/\n", encoding="utf-8"
    )
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    return repo


class TestWorkingTreeAttributionNested:
    """Inner-guard parity for working-tree attribution (AC1/AC2/AC3)."""

    def test_concurrent_commit_of_pre_existing_dirt_keeps_the_session_green(
        self, tmp_path
    ):
        """AC1/AC3: a sibling commit of already-dirty work does not fail the run.

        The path carries `` M`` status when ``pytest_configure`` snapshots and
        is clean at session end. The session must exit 0, must not report a
        mutation, and must print the exclusion note naming the path.
        """
        repo = _init_dev_guard_repo(tmp_path)
        _write_guard_conftest(repo)
        # Pre-existing dirt: the sibling session's uncommitted work.
        (repo / "README.md").write_text("sibling edit\n", encoding="utf-8")
        (repo / "test_sibling_commit.py").write_text(
            "import subprocess\n"
            "from pathlib import Path\n\n"
            "ROOT = Path(__file__).resolve().parent\n\n"
            "def test_sibling_commits_its_own_dirt():\n"
            "    subprocess.run(\n"
            "        ['git', '-C', str(ROOT), '-c', 'user.name=Sibling',\n"
            "         '-c', 'user.email=sibling@example.invalid',\n"
            "         'commit', '-am', 'sibling work'],\n"
            "        check=True,\n"
            "    )\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(repo)

        combined = proc.stdout + proc.stderr
        assert proc.returncode == 0, combined
        assert "live-repo mutation" not in combined, combined
        assert "excluded: concurrently resolved working-tree change" in combined, combined
        assert "README.md" in combined, combined

    def test_creating_a_new_path_still_fails_and_names_the_test(self, tmp_path):
        """AC2: damage that starts from a clean checkout is never attributed."""
        repo = _init_dev_guard_repo(tmp_path, "adversary")
        _write_guard_conftest(repo)
        (repo / "test_creator.py").write_text(
            "from pathlib import Path\n\n"
            "def test_creates_an_untracked_file():\n"
            "    (Path(__file__).resolve().parent / 'artefact.txt').write_text('x')\n",
            encoding="utf-8",
        )

        proc = _run_nested_pytest(repo)

        combined = proc.stdout + proc.stderr
        assert proc.returncode != 0, combined
        assert "live-repo mutation" in combined, combined
        assert "test_creates_an_untracked_file" in combined, combined
        assert "artefact.txt" in combined, combined


# ---------------------------------------------------------------------------
# WL-0MWR1OUF7009FG4I — role-scoped main-checkout verdict (inner-plugin parity)
# ---------------------------------------------------------------------------
# The inner ``live_repo_guard`` plugin must reach the SAME verdict as the outer
# ``guarded_run_all`` for the narrowed main-checkout surface — it inherits the
# shared helper, never a forked rule. A sibling session's mid-run `` M`` /
# ``??`` / ``M `` writes to the main checkout are informational (session stays
# green, note names the path/code/checkout), while a tracked-file DELETION in
# the main checkout still fails the session and names the checkout and path.
#
# Test-first: the narrowing tests were ``xfail(strict=True)`` tracer bullets
# until the implementation sibling WL-0MWR1OXHX001KJC6 removed the markers (the
# wiring sibling WL-0MWR1P1F3008AH3V carries the reporting half). The deletion
# pin was green from the start and is deliberately unmarked.

_MAIN_CHECKOUT_CHURN_CASES = (
    pytest.param(
        "README.md",
        "[ M]",
        "(Path(MAIN) / 'README.md').write_text('sibling edit\\n')\n",
        id="modified-tracked",
    ),
    pytest.param(
        "sibling-new.ts",
        "[??]",
        "(Path(MAIN) / 'sibling-new.ts').write_text('sibling work\\n')\n",
        id="untracked-creation",
    ),
    pytest.param(
        "README.md",
        "[M ]",
        "(Path(MAIN) / 'README.md').write_text('sibling edit\\n')\n"
        "subprocess.run(['git', '-C', str(MAIN), 'add', 'README.md'], check=True)\n",
        id="staged-modification",
    ),
)


def _write_sibling_mutator(worktree: Path, main: Path, body: str) -> None:
    """A nested pytest test that plays the concurrent sibling writing *main*."""
    (worktree / "test_sibling_writes_main.py").write_text(
        "import subprocess\n"
        "from pathlib import Path\n\n"
        f"MAIN = Path({str(main)!r})\n\n"
        "def test_sibling_writes_the_main_checkout():\n"
        + textwrap.indent(body, "    "),
        encoding="utf-8",
    )


@pytest.mark.parametrize("path,code,body", _MAIN_CHECKOUT_CHURN_CASES)
def test_worktree_run_ignores_main_checkout_churn(tmp_path, path, code, body):
    """The inner guard reaches the narrowed (green) verdict and names the path."""
    main, worktree = _main_with_linked_guard_worktree(tmp_path)
    _write_guard_conftest(worktree)
    _write_sibling_mutator(worktree, main, body)

    proc = _run_nested_pytest(worktree)

    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    assert "live-repo mutation" not in combined, combined
    assert gs.EXCLUDED_CHURN_NOTE_PREFIX in combined, combined
    assert path in combined, combined
    assert code in combined, combined
    assert str(main.resolve()) in combined, combined


def test_worktree_run_still_fails_on_staged_main_checkout_deletion(tmp_path):
    """Wipe protection: a `D ` deletion in the main checkout still fails.

    Companion to ``test_worktree_run_deleting_a_main_checkout_file_is_failed_and_named``
    (which pins the unstaged `` D`` shape); the inner plugin must retain every
    tracked-file deletion in the main checkout.
    """
    main, worktree = _main_with_linked_guard_worktree(tmp_path)
    _write_guard_conftest(worktree)
    _write_sibling_mutator(
        worktree,
        main,
        "subprocess.run(['git', '-C', str(MAIN), 'rm', 'README.md'], check=True)\n",
    )

    proc = _run_nested_pytest(worktree)

    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, combined
    assert "live-repo mutation" in combined, combined
    assert "README.md" in combined, combined
    assert str(main.resolve()) in combined, combined
    assert "main checkout" in combined, combined


def test_both_guards_agree_on_narrowed_main_checkout_churn(tmp_path, monkeypatch):
    """AC5 parity: the inner plugin and the outer guard reach the same verdict.

    No forked rule: for the same concurrent-sibling `` M`` shape both must be
    green and name the same path and status code.
    """
    # -- inner plugin: a nested pytest run whose test writes the main checkout.
    inner_main, inner_worktree = _main_with_linked_guard_worktree(tmp_path / "inner")
    _write_guard_conftest(inner_worktree)
    _write_sibling_mutator(
        inner_worktree,
        inner_main,
        "(Path(MAIN) / 'README.md').write_text('sibling edit\\n')\n",
    )
    inner = _run_nested_pytest(inner_worktree)
    inner_text = inner.stdout + inner.stderr

    # -- outer guard: the same sibling shape driven through guarded_run_all.
    outer_main, outer_worktree = _main_with_linked_guard_worktree(tmp_path / "outer")
    mutator = tmp_path / "outer_sibling_write.py"
    mutator.write_text(
        "from pathlib import Path\n"
        f"Path({str(outer_main / 'README.md')!r}).write_text('sibling edit\\n')\n",
        encoding="utf-8",
    )
    monkeypatch.delenv(MARKER_ENV, raising=False)
    outer = guarded_run_all(
        outer_worktree,
        timeout=120,
        suites=("all",),
        commands=[f"{sys.executable} {mutator}"],
        scope="full",
        use_cache=False,
        no_cache=True,
    )

    assert inner.returncode == 0, inner_text
    assert "live-repo mutation" not in inner_text, inner_text
    assert outer["success"] is True, outer.get("live_repo_mutation")
    assert "live_repo_mutation" not in outer

    inner_notes = [
        line
        for line in inner_text.splitlines()
        if gs.EXCLUDED_CHURN_NOTE_PREFIX in line
    ]
    outer_notes = outer.get("live_repo_excluded") or []
    assert any("README.md" in n and "[ M]" in n for n in inner_notes), inner_text
    assert any("README.md" in n and "[ M]" in n for n in outer_notes), outer_notes
    # The informational actor second signal is rendered the same way by both
    # (WL-0MWR1P1F3008AH3V): same verdict, same notes, one shared helper.
    assert any("likely actor:" in n for n in inner_notes), inner_text
    assert any("likely actor:" in n for n in outer_notes), outer_notes


# ---------------------------------------------------------------------------
# WL-0MWR1P1F3008AH3V — the actor second signal reaches the inner plugin, and a
# real mutation names the discoverable owner beside the mutated checkout/path.
# ---------------------------------------------------------------------------


def _write_sibling_actor_state(main: Path, work_item_id: str) -> Path:
    """Write a sibling worktree state file naming *work_item_id* into *main*."""
    sibling = main / ".worklog" / "worktrees" / f"wl-{work_item_id}"
    sibling.mkdir(parents=True, exist_ok=True)
    (sibling / ".implement_state.json").write_text(
        json.dumps(
            {
                "work_item_id": work_item_id,
                "worktree_path": str(sibling),
                "repo_root": str(main),
                "started_at": "2026-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    return sibling


def test_inner_guard_excluded_note_says_unknown_actor(tmp_path):
    """The excluded note carries an explicit `unknown` actor signal."""
    main, worktree = _main_with_linked_guard_worktree(tmp_path)
    _write_guard_conftest(worktree)
    _write_sibling_mutator(
        worktree,
        main,
        "(Path(MAIN) / 'README.md').write_text('sibling edit\\n')\n",
    )

    proc = _run_nested_pytest(worktree)

    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    notes = [
        line
        for line in combined.splitlines()
        if gs.EXCLUDED_CHURN_NOTE_PREFIX in line
    ]
    assert any("likely actor: unknown" in note for note in notes), combined


def test_inner_guard_excluded_note_names_discoverable_actor(tmp_path):
    """A sibling state file names the likely owner in the excluded note."""
    main, worktree = _main_with_linked_guard_worktree(tmp_path)
    _write_sibling_actor_state(main, "WL-SIBLING")
    _write_guard_conftest(worktree)
    _write_sibling_mutator(
        worktree,
        main,
        "(Path(MAIN) / 'README.md').write_text('sibling edit\\n')\n",
    )

    proc = _run_nested_pytest(worktree)

    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    notes = [
        line
        for line in combined.splitlines()
        if gs.EXCLUDED_CHURN_NOTE_PREFIX in line
    ]
    assert any(
        "README.md" in note and "likely actor: work item WL-SIBLING" in note
        for note in notes
    ), combined


def test_inner_guard_mutation_names_discoverable_actor(tmp_path):
    """A real main-checkout deletion fails and names the discoverable owner."""
    main, worktree = _main_with_linked_guard_worktree(tmp_path)
    _write_sibling_actor_state(main, "WL-SIBLING")
    _write_guard_conftest(worktree)
    _write_sibling_mutator(
        worktree,
        main,
        "subprocess.run(['git', '-C', str(MAIN), 'rm', 'README.md'], check=True)\n",
    )

    proc = _run_nested_pytest(worktree)

    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, combined
    assert "live-repo mutation" in combined, combined
    assert "README.md" in combined, combined
    assert str(main.resolve()) in combined, combined
    assert "Concurrent actor evidence: work item WL-SIBLING" in combined, combined


def test_actor_helper_loads_by_file_location():
    """The plugin's file-location loader yields a usable actor helper.

    ``concurrent_actor`` declares a ``@dataclass``; on Python 3.14
    ``dataclasses`` resolves the owning module through ``sys.modules`` while
    the class is built, so the loaded module must be registered before
    ``exec_module``. A silent load failure would strip every note of its actor
    signal, so the loader itself is pinned (WL-0MWR1P1F3008AH3V).
    """
    spec = importlib.util.spec_from_file_location(
        "_live_repo_guard_loader_probe", GUARD_MODULE
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)

    actor = module._load_concurrent_actor()

    assert actor is not None
    assert actor.annotate_excluded_notes(["note"], None) == [
        "note [likely actor: unknown]"
    ]
