"""SA-0MXL2DU2X0076MVO: reap orphaned ``audit-exec-*`` worktrees.

A killed or timed-out audit (rc=124 per-audit cap, SIGKILL) never reaches
``_remove_execution_worktree()`` — the teardown runs from ``cmd_issue``'s
``finally`` and from the abort-signal path, neither of which a SIGKILL
executes — so the ``audit-exec-<id>`` directory and its ``git worktree``
registration persist. ``git worktree prune`` cannot help: it only clears
registrations whose directory is gone. Measured 2026-12-12: 18 such orphans,
391 MB, all still registered (discovered-from:SA-0MVEJIRZ60017H4V).

The reaper gives every orphan a bounded second chance at cleanup:

* the owner's pid and creation time are recorded in a sidecar marker
  (``<worktree>.owner.json``) at creation;
* a worktree whose owner is **provably dead** (pid gone, or a zombie) is
  reaped;
* a worktree with **no live owner evidence** (no marker, or an unreadable
  one) is reaped only when **older than** the bounded age
  (``EXECUTION_WORKTREE_MAX_AGE_DEFAULT``);
* a worktree whose owner is **provably alive** is never reaped (AC3) — even
  when old, because an owner pid that still answers ``os.kill(pid, 0)`` is a
  live audit by definition.

The reaper is idempotent and fail-soft: with nothing to reap it reports
nothing and makes no git calls; a per-target failure is logged and recorded
in the report and never raises, so it can never change an audit or release
verdict. It runs at audit start (``_phase_gate``) and the periodic
``scripts/hygiene_check.sh`` reports the count and size of any leftovers.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from audit.scripts import audit_runner
from audit.tests.fixtures.contaminated_launch import (
    build_contaminated_launch_scenario,
)
from shared.git_sandbox import fixture_git_env

# Capture the real helpers before the package-wide autouse fixture neutralises
# them (``skill/audit/tests/conftest.py``), so this module exercises the real
# reaper + worktree lifecycle against a real offline git sandbox.
_REAL_CREATE = audit_runner._create_execution_worktree
_REAL_REMOVE = audit_runner._remove_execution_worktree
_REAL_REAP = audit_runner._reap_orphaned_execution_worktrees


@pytest.fixture(autouse=True)
def _use_real_worktree_helpers():
    """Re-enable the real worktree + reaper helpers for this module."""
    with (
        mock.patch.object(audit_runner, "_create_execution_worktree", _REAL_CREATE),
        mock.patch.object(audit_runner, "_remove_execution_worktree", _REAL_REMOVE),
        mock.patch.object(audit_runner, "_reap_orphaned_execution_worktrees", _REAL_REAP),
    ):
        yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ok(stdout: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


def _recording_runner(calls: list[list[str]]):
    """A runner that records every command and answers success with empty
    output (no registered worktrees, no worktree created)."""
    def runner(cmd):
        calls.append(list(cmd))
        return _ok("")
    return runner


def _real_runner(cwd: Path):
    """A real-git runner executing every command inside *cwd* (hermetic env)."""
    def runner(cmd):
        proc = subprocess.run(
            list(cmd), cwd=str(cwd), check=False, text=True,
            capture_output=True, env=fixture_git_env(),
        )
        return SimpleNamespace(
            returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr,
        )
    return runner


def _dead_pid() -> int:
    """A pid that is provably no longer alive (its process has exited)."""
    proc = subprocess.run(
        [sys.executable, "-c", "import os, sys; sys.stdout.write(str(os.getpid()))"],
        capture_output=True, text=True, check=True,
    )
    pid = int(proc.stdout.strip())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return pid
    raise AssertionError(f"pid {pid} unexpectedly still alive")


def _live_child_pid() -> int:
    """A pid of a process that stays alive until the caller kills it."""
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return child


def _seed_orphan(host: Path, name: str, *,
                 age: float | None = None,
                 marker: dict | None = None) -> Path:
    """Create a plain (possibly unregistered) ``audit-exec-*`` directory.

    *age* (seconds of age) backdates the directory mtime so the bounded-age
    fallback sees it as stale. *marker* writes the sidecar owner marker.
    """
    worktree = Path(host) / ".worklog" / "worktrees" / name
    worktree.mkdir(parents=True, exist_ok=True)
    (worktree / "dead-evidence.log").write_text("x\n", encoding="utf-8")
    if age is not None:
        past = time.time() - age
        os.utime(worktree, (past, past))
    if marker is not None:
        audit_runner._execution_worktree_marker_path(worktree).write_text(
            json.dumps(marker), encoding="utf-8",
        )
    return worktree


def _worktree_listing(runner) -> str:
    return runner(["git", "worktree", "list", "--porcelain"]).stdout


# ---------------------------------------------------------------------------
# 1. Owner marker is recorded at creation and removed at teardown (AC4)
# ---------------------------------------------------------------------------

class TestOwnerMarker:
    def test_creation_records_the_owning_pid_and_time(self, tmp_path):
        """AC4: creation writes ``<worktree>.owner.json`` recording the PID
        and creation time that later liveness checks use."""
        scenario = build_contaminated_launch_scenario(tmp_path / "scenario")
        host = scenario.clean
        worktree, evidence = audit_runner._create_execution_worktree(
            host, _real_runner(host), "WL-MARKER",
        )
        assert worktree is not None, evidence
        marker = audit_runner._execution_worktree_marker_path(worktree)
        assert marker.is_file(), "creation must record an owner marker"
        payload = json.loads(marker.read_text(encoding="utf-8"))
        assert payload["pid"] == os.getpid(), (
            "the marker names the process that created the worktree"
        )
        assert payload["issue_id"] == "WL-MARKER"
        assert isinstance(payload["created_at"], (int, float))

    def test_remove_execution_worktree_removes_the_marker(self, tmp_path):
        """Teardown clears the sidecar marker with the worktree so a reaped
        target never leaves a dangling marker behind."""
        worktree = tmp_path / ".worklog" / "worktrees" / "audit-exec-WL-LEAK"
        worktree.mkdir(parents=True)
        marker = audit_runner._execution_worktree_marker_path(worktree)
        marker.write_text(
            '{"pid": 1, "created_at": 1.0, "issue_id": "WL-LEAK"}',
            encoding="utf-8",
        )
        calls: list[list[str]] = []

        audit_runner._remove_execution_worktree(
            tmp_path, _recording_runner(calls), str(worktree),
            issue_id="WL-LEAK",
        )

        assert not marker.exists()


# ---------------------------------------------------------------------------
# 2. AC1: a killed audit's worktree is reaped and unregistered
# ---------------------------------------------------------------------------

class TestReaperKilledAudit:
    def test_killed_audit_worktree_is_reaped_and_unregistered(self, tmp_path):
        """AC1: after the owner process dies (the rc=124 / SIGKILL shape)
        the reaper removes the directory and clears the ``git worktree``
        registration."""
        scenario = build_contaminated_launch_scenario(tmp_path / "scenario")
        host = scenario.clean
        runner = _real_runner(host)
        issue_id = "WL-KILLED"
        worktree, evidence = audit_runner._create_execution_worktree(
            host, runner, issue_id,
        )
        assert worktree is not None, evidence
        # The creating process is (probably) still alive — simulate the
        # killed-audit shape by overwriting the marker with a dead pid.
        audit_runner._execution_worktree_marker_path(worktree).write_text(
            json.dumps({
                "pid": _dead_pid(),
                "created_at": time.time(),
                "issue_id": issue_id,
            }),
            encoding="utf-8",
        )

        report = audit_runner._reap_orphaned_execution_worktrees(host, runner)

        assert not worktree.exists(), (
            "AC1: no audit-exec-* directory may remain after the reaper"
        )
        assert f"audit-exec-{issue_id}" not in _worktree_listing(runner), (
            "AC1: git worktree list --porcelain must contain no audit-exec-* "
            "entry"
        )
        assert any(
            entry["path"] == str(worktree) and entry["reason"] == "owner_dead"
            for entry in report["reaped"]
        ), report
        assert not audit_runner._execution_worktree_marker_path(worktree).exists()

    def test_zombie_owner_counts_as_dead(self, tmp_path):
        """AC1: a SIGKILLed audit can linger as a zombie when its parent has
        not reaped it yet — it can never run its teardown, so it must not
        keep its worktree alive forever."""
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            deadline = time.time() + 10
            state = None
            while time.time() < deadline:
                state = audit_runner._process_state(child.pid)
                if state in ("Z", "X"):
                    break
                time.sleep(0.05)
            if state not in ("Z", "X"):
                pytest.skip("platform does not expose a zombie state (/proc)")

            host = tmp_path / "host"
            orphan = _seed_orphan(
                host, "audit-exec-WL-ZOMBIE",
                marker={
                    "pid": child.pid,
                    "created_at": time.time(),
                    "issue_id": "WL-ZOMBIE",
                },
            )

            report = audit_runner._reap_orphaned_execution_worktrees(
                host, _recording_runner([]),
            )

            assert [e["path"] for e in report["reaped"]] == [str(orphan)]
            assert report["reaped"][0]["reason"] == "owner_dead"
            assert not orphan.exists()
        finally:
            child.wait()

    def test_unregistered_orphan_directory_is_reaped_too(self, tmp_path):
        """An ``audit-exec-*`` directory that git never registered (or whose
        registration was pruned) is still removed — AC1 demands no directory
        remains, and ``git worktree remove`` cannot touch an unregistered
        path."""
        host = tmp_path / "host"
        orphan = _seed_orphan(
            host, "audit-exec-WL-UNREG",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
            marker={"pid": 999999, "created_at": time.time() - 100000, "issue_id": "WL-UNREG"},
        )
        calls: list[list[str]] = []

        report = audit_runner._reap_orphaned_execution_worktrees(
            host, _recording_runner(calls),
        )

        assert not orphan.exists()
        assert report["reaped"] and report["reaped"][0]["path"] == str(orphan)


# ---------------------------------------------------------------------------
# 3. AC2: idempotent and fail-soft
# ---------------------------------------------------------------------------

class TestReaperIdempotentFailSoft:
    def test_nothing_to_reap_reports_nothing_and_makes_no_git_calls(
        self, tmp_path,
    ):
        """AC2: a clean host produces an empty report and emits no git
        commands — the reaper is invisible until it has a candidate."""
        calls: list[list[str]] = []
        report = audit_runner._reap_orphaned_execution_worktrees(
            tmp_path, _recording_runner(calls),
        )
        assert report == {
            "reaped": [], "skipped": [], "errors": [], "pruned": False,
        }
        assert calls == []

    def test_reaping_twice_is_idempotent(self, tmp_path, capsys):
        """AC2: running the reaper again after a successful reap reports
        nothing further and changes nothing."""
        scenario = build_contaminated_launch_scenario(tmp_path / "scenario")
        host = scenario.clean
        runner = _real_runner(host)
        worktree, evidence = audit_runner._create_execution_worktree(
            host, runner, "WL-REAP2",
        )
        assert worktree is not None, evidence
        audit_runner._execution_worktree_marker_path(worktree).write_text(
            json.dumps({
                "pid": _dead_pid(), "created_at": time.time(),
                "issue_id": "WL-REAP2",
            }),
            encoding="utf-8",
        )

        first = audit_runner._reap_orphaned_execution_worktrees(host, runner)
        assert first["reaped"], first
        capsys.readouterr()  # drain the first run's log

        second = audit_runner._reap_orphaned_execution_worktrees(host, runner)

        assert second["reaped"] == []
        assert second["errors"] == []
        assert capsys.readouterr().err == ""
        assert not any(
            p.name.startswith("audit-exec-")
            for p in (host / ".worklog" / "worktrees").iterdir()
        )

    def test_per_target_remove_failure_is_logged_and_never_raises(
        self, tmp_path, capsys,
    ):
        """AC2/S110: a target the reaper cannot remove becomes a logged
        report error — the reaper itself never raises, so no audit or
        release verdict can be changed by it."""
        host = tmp_path / "host"
        orphan = _seed_orphan(
            host, "audit-exec-WL-CANTREMOVE",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
        )

        with mock.patch.object(
            audit_runner.shutil, "rmtree",
            side_effect=OSError("permission denied"),
        ):
            report = audit_runner._reap_orphaned_execution_worktrees(
                host, _recording_runner([]),
            )

        assert report["reaped"] == []
        assert report["errors"] and report["errors"][0]["path"] == str(orphan)
        assert "permission denied" in report["errors"][0]["error"]
        err = capsys.readouterr().err
        assert "audit-exec-WL-CANTREMOVE" in err
        # Fail-soft: the target survives, still present and untouched.
        assert orphan.exists()

    def test_one_failed_target_does_not_block_other_targets(self, tmp_path, capsys):
        host = tmp_path / "host"
        failing = _seed_orphan(
            host, "audit-exec-WL-FAIL",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
        )
        succeeding = _seed_orphan(
            host, "audit-exec-WL-OK",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
        )

        def flaky_rmtree(path, *args, **kwargs):
            if str(path) == str(failing):
                raise OSError("boom")
            return _real_rmtree(path, *args, **kwargs)

        _real_rmtree = audit_runner.shutil.rmtree
        with mock.patch.object(
            audit_runner.shutil, "rmtree", side_effect=flaky_rmtree,
        ):
            report = audit_runner._reap_orphaned_execution_worktrees(
                host, _recording_runner([]),
            )

        assert [e["path"] for e in report["reaped"]] == [str(succeeding)]
        assert report["errors"][0]["path"] == str(failing)
        assert failing.exists()
        assert not succeeding.exists()


# ---------------------------------------------------------------------------
# 4. AC3: a live audit's worktree is never reaped
# ---------------------------------------------------------------------------

class TestReaperLiveSurvives:
    def test_live_owner_marker_keeps_the_worktree(self, tmp_path):
        """AC3: a worktree whose owner process is alive (here: the test
        process that created it) is untouched by the reaper."""
        scenario = build_contaminated_launch_scenario(tmp_path / "scenario")
        host = scenario.clean
        runner = _real_runner(host)
        worktree, evidence = audit_runner._create_execution_worktree(
            host, runner, "WL-LIVE",
        )
        assert worktree is not None, evidence

        report = audit_runner._reap_orphaned_execution_worktrees(host, runner)

        assert report["reaped"] == []
        assert worktree.exists(), "a live audit's worktree must survive"
        assert "audit-exec-WL-LIVE" in _worktree_listing(runner)
        assert any(
            entry["path"] == str(worktree)
            and entry["reason"] == "owner_alive"
            for entry in report["skipped"]
        ), report

    def test_live_process_is_never_reaped_even_when_old(self, tmp_path):
        """AC3 boundary: an owner pid that still answers liveness is a live
        audit by definition — old age never overrides aliveness."""
        host = tmp_path / "host"
        child = _live_child_pid()
        try:
            orphan = _seed_orphan(
                host, "audit-exec-WL-LIVECHILD",
                age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
                marker={
                    "pid": child.pid,
                    "created_at": time.time() - 200000,
                    "issue_id": "WL-LIVECHILD",
                },
            )
            report = audit_runner._reap_orphaned_execution_worktrees(
                host, _recording_runner([]),
            )
            assert report["reaped"] == []
            assert any(
                entry["path"] == str(orphan)
                and entry["reason"] == "owner_alive"
                for entry in report["skipped"]
            ), report
            assert orphan.exists()
        finally:
            child.kill()
            child.wait()

    def test_own_pid_in_marker_counts_as_alive(self, tmp_path):
        """The marker pid may be the current process (a re-run in the same
        session); it must never be misread as dead."""
        host = tmp_path / "host"
        orphan = _seed_orphan(
            host, "audit-exec-WL-SELF",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
            marker={
                "pid": os.getpid(),
                "created_at": time.time() - 200000,
                "issue_id": "WL-SELF",
            },
        )
        report = audit_runner._reap_orphaned_execution_worktrees(
            host, _recording_runner([]),
        )
        assert report["reaped"] == []
        assert orphan.exists()


# ---------------------------------------------------------------------------
# 5. AC4: staleness is bounded, not guessed
# ---------------------------------------------------------------------------

class TestReaperBoundedStaleness:
    def test_markerless_worktree_is_reaped_only_past_the_age_bound(
        self, tmp_path, capsys,
    ):
        host = tmp_path / "host"
        stale = _seed_orphan(
            host, "audit-exec-WL-OLD",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
        )
        fresh = _seed_orphan(host, "audit-exec-WL-FRESH")

        report = audit_runner._reap_orphaned_execution_worktrees(
            host, _recording_runner([]),
        )

        assert [e["path"] for e in report["reaped"]] == [str(stale)]
        assert report["reaped"][0]["reason"] == "stale_older_than_max_age"
        assert any(
            entry["path"] == str(fresh) and entry["reason"] == "young"
            for entry in report["skipped"]
        ), report
        assert not stale.exists()
        assert fresh.exists(), "a fresh markerless worktree is not a candidate"

    def test_decision_is_logged_naming_the_target(self, tmp_path, capsys):
        """AC4: every reap decision is recorded in a log line naming the
        target and its reason."""
        host = tmp_path / "host"
        _seed_orphan(
            host, "audit-exec-WL-DECISION",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
        )

        audit_runner._reap_orphaned_execution_worktrees(
            host, _recording_runner([]),
        )

        err = capsys.readouterr().err
        assert "audit-exec-WL-DECISION" in err
        assert "reaped" in err
        assert "stale_older_than_max_age" in err

    def test_unreadable_marker_falls_back_to_the_age_bound(self, tmp_path):
        host = tmp_path / "host"
        stale = _seed_orphan(
            host, "audit-exec-WL-GARBAGE",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
        )
        audit_runner._execution_worktree_marker_path(stale).write_text(
            "{not json", encoding="utf-8",
        )

        report = audit_runner._reap_orphaned_execution_worktrees(
            host, _recording_runner([]),
        )

        assert [e["path"] for e in report["reaped"]] == [str(stale)]

    def test_registration_probe_failure_keeps_the_target(self, tmp_path, capsys):
        """Fail-soft: if git cannot answer whether the tree is registered
        the reaper keeps the directory and logs the reason — it never
        deletes a path it cannot classify."""
        host = tmp_path / "host"
        orphan = _seed_orphan(
            host, "audit-exec-WL-NOPROBE",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
        )

        def failing_runner(cmd):
            raise RuntimeError("git worktree list exploded")

        report = audit_runner._reap_orphaned_execution_worktrees(
            host, failing_runner,
        )

        assert report["reaped"] == []
        assert any(
            entry["path"] == str(orphan)
            and entry["reason"] == "registration_unknown"
            for entry in report["skipped"]
        ), report
        assert orphan.exists()


# ---------------------------------------------------------------------------
# 6. AC5: audit start reaps stale entries on the same host
# ---------------------------------------------------------------------------

class TestPhaseGateReapsAtAuditStart:
    """``_phase_gate`` runs the reaper before any worktree work, so orphans
    cannot accumulate across audits."""

    @staticmethod
    def _ctx(tmp_path: Path) -> audit_runner._AuditContext:
        ctx = audit_runner._AuditContext(
            issue_id="WL-REAPGATE", persist=False, timeout=None,
            parent_timeout=None, pi_bin="pi", model=None, model_source="local",
            runner=lambda cmd: _ok(""), json_mode=False, debug_log=None,
            force=True, worklog_dir=None, batch_phase2=False, green_run=None,
            audit_children=False, max_child_audits=None, run_tests=True,
            owning_root=str(tmp_path), description="", work_item={},
        )
        ctx.per_audit_project_root = str(tmp_path)
        return ctx

    def _phase_gate(self, ctx, owning: Path):
        with (
            mock.patch.object(
                audit_runner, "_verify_launch_context", return_value=None,
            ),
            mock.patch.object(
                audit_runner, "_resolve_owning_project_root",
                return_value=owning,
            ),
            mock.patch.object(
                audit_runner, "TARGET_PROJECT_ROOT", owning,
            ),
            mock.patch.object(
                audit_runner, "_launch_checkout_divergence",
                return_value=(False, [], ""),
            ),
            mock.patch.object(
                audit_runner, "_create_execution_worktree",
                return_value=(None, "test: creation mocked"),
            ),
            mock.patch.object(
                audit_runner, "_auto_green_run_outcome",
                return_value=(
                    None, None, audit_runner._FULL_SUITE_CACHE_MISS,
                ),
            ),
            mock.patch.object(audit_runner, "_run_tests_via_test_skill"),
            mock.patch.object(
                audit_runner, "_write_audit_state_file",
                return_value=str(owning / "state.json"),
            ),
            mock.patch.object(
                audit_runner, "_run_wl",
                return_value={"workItem": {"status": "open", "stage": "open"}},
            ),
            mock.patch.object(
                audit_runner, "_check_audit_freshness", return_value=None,
            ),
        ):
            rc = audit_runner._phase_gate(ctx)
        return rc

    def test_stale_orphan_is_reaped_and_recorded_in_evidence(self, tmp_path):
        orphan = _seed_orphan(
            tmp_path, "audit-exec-WL-STALE",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
        )
        ctx = self._ctx(tmp_path)

        self._phase_gate(ctx, tmp_path)

        assert not orphan.exists(), (
            "AC5: audit start must reap stale orphans on the same host"
        )
        assert "Orphaned execution worktree reaper" in ctx.merge_gate_evidence
        assert "audit-exec-WL-STALE" in ctx.merge_gate_evidence
        assert "stale_older_than_max_age" in ctx.merge_gate_evidence

    def test_the_runs_own_issue_is_never_reaped(self, tmp_path):
        """A candidate whose issue id is this very audit's id is excluded —
        the path may belong to a concurrent run or a partially-created
        registration this run will itself replace."""
        own = _seed_orphan(
            tmp_path, "audit-exec-WL-REAPGATE",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
        )
        ctx = self._ctx(tmp_path)

        self._phase_gate(ctx, tmp_path)

        assert own.exists(), "the current audit's own id is excluded"

    def test_live_orphan_survives_phase_gate(self, tmp_path):
        live = _seed_orphan(
            tmp_path, "audit-exec-WL-ALIVEGATE",
            age=audit_runner.EXECUTION_WORKTREE_MAX_AGE_DEFAULT + 3600,
            marker={
                "pid": os.getpid(),
                "created_at": time.time() - 200000,
                "issue_id": "WL-ALIVEGATE",
            },
        )
        ctx = self._ctx(tmp_path)

        self._phase_gate(ctx, tmp_path)

        assert live.exists(), "AC3: a live owner survives even in _phase_gate"


# ---------------------------------------------------------------------------
# 7. AC6: an audit that exits normally leaves no worktree WITHOUT the reaper
# ---------------------------------------------------------------------------

class TestNormalExitTeardown:
    """The reaper is a backstop, never the only cleanup: the normal exit
    path (``cmd_issue``'s finally) must remove the worktree itself, so the
    fix cannot regress into "reaper-only cleanup"."""

    def test_normal_exit_teardown_removes_worktree_registration_and_marker(
        self, tmp_path,
    ):
        scenario = build_contaminated_launch_scenario(tmp_path / "scenario")
        host = scenario.clean
        runner = _real_runner(host)
        issue_id = "WL-CLEANEXIT"
        worktree, evidence = audit_runner._create_execution_worktree(
            host, runner, issue_id,
        )
        assert worktree is not None, evidence
        # The owner is live — the reaper would (correctly) never touch it.
        assert audit_runner._reap_orphaned_execution_worktrees(
            host, runner,
        )["reaped"] == []
        assert worktree.exists()

        # The exact teardown `cmd_issue`'s finally performs on every normal
        # exit (success or failure — the finally block is rc-agnostic).
        audit_runner._remove_execution_worktree(
            audit_runner._execution_worktree_host(None, host),
            runner, str(worktree), issue_id=issue_id,
        )

        assert not worktree.exists()
        assert f"audit-exec-{issue_id}" not in _worktree_listing(runner)
        assert not audit_runner._execution_worktree_marker_path(worktree).exists()

    def test_cmd_issue_finally_owns_the_teardown(self):
        """Structural pin: ``cmd_issue``'s ``finally`` block — which runs on
        every exit path including a failing audit — calls the worktree
        removal. The reaper must never become the only cleanup."""
        src = Path(audit_runner.__file__).read_text(encoding="utf-8")
        tail = src.split("def cmd_issue(", 1)[1]
        finally_idx = tail.find("finally:")
        assert finally_idx != -1, "cmd_issue must have a finally block"
        assert "_remove_execution_worktree(" in tail[finally_idx:], (
            "the finally block must remove the execution worktree itself"
        )
