"""
Tests for the machine-hygiene pressure analysis and remediation module.

Covers:
- AC1: analyze_pressures() identifies primary pressure sources
- AC2: find_ancestry() resolves parent/session/systemd-unit attribution
- AC3: propose_remediations() emits kill/renice/prune/pace with targets
- AC4: risk assessment (low/medium/high) from ancestry
- AC5: rank_actions() orders by impact-to-risk ratio
- dedupe: propose_remediations()/rank_actions() emit one action per
  (action, target pids, scope) key, keeping the first occurrence
- nice guard: get_nice_value() reads /proc/<pid>/stat field 19 and
  propose_remediations() suppresses no-op renicces (current nice >= 19)
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SKILL_DIR = Path(__file__).resolve().parents[1]


def _load_module(name, filename):
    spec = importlib.util.spec_from_file_location(
        name, _SKILL_DIR / "scripts" / filename
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pa = _load_module("machine_hygiene_pressure_analysis", "pressure_analysis.py")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _write_proc(root: Path, pid: int, *, name, ppid, uid=1000,
                session=99, unit=None, cmdline="", nice=0):
    d = root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "status").write_text(
        f"Name:\t{name}\nPid:\t{pid}\nPPid:\t{ppid}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n",
        encoding="utf-8",
    )
    # pid (comm) state ppid pgrp session tty ... ; fields 7-18 are zero and
    # nice is field 19 (0-based token 16 after the closing paren).
    (d / "stat").write_text(
        f"{pid} ({name}) S {ppid} {ppid} {session} " + "0 " * 12 + f"{nice} 0\n",
        encoding="utf-8",
    )
    if unit:
        (d / "cgroup").write_text(f"0::/system.slice/{unit}\n", encoding="utf-8")
    if cmdline:
        (d / "cmdline").write_text(cmdline.replace(" ", "\x00") + "\x00", encoding="utf-8")


class TestFindAncestry(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _write_proc(self.root, 100, name="bash", ppid=1, uid=1000, session=5)
        _write_proc(self.root, 1, name="systemd", ppid=0, uid=0)
        _write_proc(
            self.root, 123, name="grep", ppid=100, uid=1000, session=5,
            unit="session-5.scope", cmdline="grep -r foo",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_resolves_parent_session_and_unit(self):
        """AC2: parent, session and systemd unit are attributed."""
        info = pa.find_ancestry(123, proc_root=str(self.root))
        self.assertEqual(info["name"], "grep")
        self.assertEqual(info["ppid"], 100)
        self.assertEqual(info["uid"], 1000)
        self.assertEqual(info["session"], 5)
        self.assertEqual(info["systemd_unit"], "session-5.scope")
        self.assertIn("grep", info["cmdline"])

    def test_walks_ancestor_chain(self):
        info = pa.find_ancestry(123, proc_root=str(self.root))
        names = [a["name"] for a in info["ancestors"]]
        self.assertEqual(names, ["bash", "systemd"])

    def test_missing_pid_degrades_gracefully(self):
        info = pa.find_ancestry(999, proc_root=str(self.root))
        self.assertFalse(info["available"])
        self.assertIsNone(info["name"])


class TestGetNiceValue(unittest.TestCase):
    """AC1: get_nice_value() reads /proc/<pid>/stat field 19, else None."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_reads_nice_from_stat_field_19(self):
        _write_proc(self.root, 400, name="node", ppid=1, nice=19)
        self.assertEqual(pa.get_nice_value(400, proc_root=str(self.root)), 19)

    def test_reads_negative_nice(self):
        _write_proc(self.root, 402, name="node", ppid=1, nice=-5)
        self.assertEqual(pa.get_nice_value(402, proc_root=str(self.root)), -5)

    def test_comm_with_spaces_and_parens(self):
        """comm (field 2) may contain spaces/parens; anchor on the last ')'."""
        _write_proc(self.root, 401, name="weird (proc) name", ppid=1, nice=5)
        self.assertEqual(pa.get_nice_value(401, proc_root=str(self.root)), 5)

    def test_missing_pid_degrades_to_none(self):
        self.assertIsNone(pa.get_nice_value(999, proc_root=str(self.root)))

    def test_unparseable_stat_degrades_to_none(self):
        d = self.root / "403"
        d.mkdir()
        (d / "stat").write_text("no closing paren here\n", encoding="utf-8")
        self.assertIsNone(pa.get_nice_value(403, proc_root=str(self.root)))

    def test_truncated_stat_degrades_to_none(self):
        d = self.root / "404"
        d.mkdir()
        (d / "stat").write_text("404 (node) S 1 1 99\n", encoding="utf-8")
        self.assertIsNone(pa.get_nice_value(404, proc_root=str(self.root)))

    @unittest.skipUnless(
        hasattr(os, "getpriority") and Path("/proc/self/stat").exists(),
        "requires procfs and os.getpriority",
    )
    def test_field_19_matches_kernel_priority_for_self(self):
        """The parsed field 19 agrees with the kernel's own answer."""
        expected = os.getpriority(os.PRIO_PROCESS, os.getpid())
        self.assertEqual(pa.get_nice_value(os.getpid()), expected)


class TestAssessRisk(unittest.TestCase):
    def test_root_owned_is_high(self):
        ancestry = {"available": True, "uid": 0, "ancestors": [], "systemd_unit": None}
        self.assertEqual(pa.assess_risk(ancestry, terminating=True), "high")

    def test_unavailable_terminating_is_high(self):
        self.assertEqual(pa.assess_risk({"available": False}, terminating=True), "high")

    def test_interactive_terminating_is_medium(self):
        ancestry = {
            "available": True, "uid": 1000, "name": "bash",
            "systemd_unit": "session-5.scope", "ancestors": [{"pid": 1, "name": "systemd"}],
        }
        self.assertEqual(pa.assess_risk(ancestry, terminating=True), "medium")

    def test_ordinary_non_terminating_is_low(self):
        ancestry = {
            "available": True, "uid": 1000, "name": "worker",
            "systemd_unit": "ci.service", "ancestors": [{"pid": 1, "name": "systemd"}],
        }
        self.assertEqual(pa.assess_risk(ancestry, terminating=False), "low")

    def test_ordinary_terminating_is_low(self):
        ancestry = {
            "available": True, "uid": 1000, "name": "worker",
            "systemd_unit": "ci.service", "ancestors": [{"pid": 1, "name": "systemd"}],
        }
        self.assertEqual(pa.assess_risk(ancestry, terminating=True), "low")


# ---------------------------------------------------------------------------
# analyze_pressures
# ---------------------------------------------------------------------------

def _stub_ancestry(pid):
    return {
        "pid": pid, "name": "grep", "ppid": 1, "uid": 1000,
        "session": 5, "systemd_unit": "session-5.scope",
        "cmdline": "grep -r foo", "ancestors": [{"pid": 1, "name": "systemd"}],
        "available": True,
    }


def _metrics(**overrides):
    base = {
        "cpu_pressure": {"value": 90.0, "status": "critical", "description": "CPU stall"},
        "memory_usage": {"value": 50.0, "status": "low", "description": "used half"},
        "load_average": {"value": 30.0, "status": "critical", "description": "load high"},
        "rss_breakdown": {
            "value": [
                {"name": "grep", "total_rss_bytes": 2 * 1024 ** 3,
                 "process_count": 1, "pids": [(123, 2 * 1024 ** 3)]},
            ],
            "status": "low",
        },
        "zombie_processes": {"value": 0, "status": "low", "description": "none"},
        "stale_lock_files": {"value": 0, "status": "low", "description": "none"},
    }
    base.update(overrides)
    return base


class TestAnalyzePressures(unittest.TestCase):
    def test_identifies_warning_and_critical_metrics(self):
        """AC1: elevated metrics become pressures."""
        pressures = pa.analyze_pressures(_metrics(), ancestry_fn=_stub_ancestry)
        metrics = {p["metric"] for p in pressures}
        self.assertIn("cpu_pressure", metrics)
        self.assertIn("load_average", metrics)
        self.assertNotIn("memory_usage", metrics)  # low → not a pressure

    def test_attaches_contributors_with_ancestry(self):
        pressures = pa.analyze_pressures(_metrics(), ancestry_fn=_stub_ancestry)
        cpu = next(p for p in pressures if p["metric"] == "cpu_pressure")
        self.assertEqual(cpu["contributors"][0]["name"], "grep")
        self.assertEqual(cpu["contributors"][0]["ancestry"]["session"], 5)

    def test_no_pressures_when_all_low(self):
        metrics = {k: {"value": 0, "status": "low", "description": ""}
                   for k in pa._PRESSURE_METRICS}
        metrics["rss_breakdown"] = {"value": []}
        self.assertEqual(pa.analyze_pressures(metrics, ancestry_fn=_stub_ancestry), [])


# ---------------------------------------------------------------------------
# propose_remediations
# ---------------------------------------------------------------------------

class TestProposeRemediations(unittest.TestCase):
    def test_runaway_ephemeral_tool_proposes_kill(self):
        """AC3: runaway ephemeral tool → kill with target + impact."""
        actions = pa.propose_remediations(
            pa.analyze_pressures(_metrics(), ancestry_fn=_stub_ancestry)
        )
        kills = [a for a in actions if a["action"] == "kill"]
        self.assertTrue(kills)
        kill = kills[0]
        self.assertEqual(kill["target"]["pids"], [123])
        self.assertEqual(kill["risk"], "medium")  # interactive session
        self.assertTrue(kill["expected_impact"])

    def test_cpu_critical_proposes_pace(self):
        actions = pa.propose_remediations(
            pa.analyze_pressures(_metrics(), ancestry_fn=_stub_ancestry)
        )
        self.assertTrue(any(a["action"] == "pace" for a in actions))

    def test_zombies_propose_prune(self):
        metrics = _metrics(zombie_processes={"value": 7, "status": "critical"})
        actions = pa.propose_remediations(
            pa.analyze_pressures(metrics, ancestry_fn=_stub_ancestry)
        )
        self.assertTrue(any(a["action"] == "prune" for a in actions))

    def test_stale_locks_propose_prune(self):
        metrics = _metrics(stale_lock_files={"value": 3, "status": "low"})
        actions = pa.propose_remediations_from_metrics(metrics)
        self.assertTrue(any(
            a["action"] == "prune" and a["target"].get("scope") == "stale-lock-files"
            for a in actions
        ))

    def test_large_non_ephemeral_under_memory_pressure_proposes_renice(self):
        metrics = _metrics(
            memory_usage={"value": 97.0, "status": "critical"},
            rss_breakdown={"value": [
                {"name": "node", "total_rss_bytes": 3 * 1024 ** 3,
                 "process_count": 1, "pids": [(55, 3 * 1024 ** 3)]},
            ]},
        )
        actions = pa.propose_remediations(
            pa.analyze_pressures(metrics, ancestry_fn=_stub_ancestry)
        )
        self.assertTrue(any(a["action"] == "renice" for a in actions))

    def test_multi_agent_profile_has_no_critical_pressures(self):
        """AC6: recalibrated metrics produce no spurious critical pressures."""
        metrics = {
            "load_average": {"value": 8.0, "status": "low", "description": "load"},
            "cpu_pressure": {"value": 11.58, "status": "low", "description": "cpu"},
            "memory_pressure": {"value": 0.0, "status": "low", "description": "mem"},
            "io_pressure": {"value": 0.03, "status": "low", "description": "io"},
            "memory_usage": {"value": 35.0, "status": "low", "description": "mem"},
            "swap_usage": {"value": 69.0, "status": "low", "description": "swap"},
            "runnable_processes": {"value": 18, "status": "low", "description": "run"},
            "process_count": {"value": 560, "status": "low", "description": "procs"},
            "thread_count": {"value": 2250, "status": "low", "description": "threads"},
            "zombie_processes": {"value": 0, "status": "low", "description": "none"},
            "stale_lock_files": {"value": 0, "status": "low", "description": "none"},
            "rss_breakdown": {"value": []},
        }
        pressures = pa.analyze_pressures(metrics, ancestry_fn=_stub_ancestry)
        self.assertEqual(pressures, [])
        actions = pa.propose_remediations_from_metrics(metrics, pressures)
        self.assertFalse(any(
            a["target"].get("scope") == "stale-lock-files" for a in actions
        ))
        self.assertFalse(any(a["action"] == "prune" for a in actions))

    def test_kernel_locks_are_excluded_upstream_of_prune(self):
        """AC6: zero *genuinely* stale locks means no stale-lock prune."""
        # metrics._detect_stale_devices filters kernel-owned ALSA locks, so the
        # stale_lock_files count is 0 on a healthy host.
        metrics = _metrics(
            stale_lock_files={
                "value": 0, "status": "low",
                "description": "Stale lock files in /var/lock: 0",
            }
        )
        actions = pa.propose_remediations_from_metrics(metrics)
        self.assertFalse(any(
            a["target"].get("scope") == "stale-lock-files" for a in actions
        ))


# ---------------------------------------------------------------------------
# propose_remediations — nice guard
# ---------------------------------------------------------------------------

def _memory_metrics(contributors):
    """Metrics with critical memory usage and *contributors* as RSS breakdown.

    ``contributors`` is a sequence of ``(name, pids, total_rss_bytes)``.
    """
    return {
        "memory_usage": {"value": 97.0, "status": "critical", "description": "mem"},
        "rss_breakdown": {
            "value": [
                {"name": name, "total_rss_bytes": rss,
                 "process_count": len(pids),
                 "pids": [(pid, rss) for pid in pids]}
                for name, pids, rss in contributors
            ],
            "status": "low",
        },
    }


def _proc_nice(root):
    """Build a ``get_nice_value`` stand-in that reads the fixture *root*."""
    real = pa.get_nice_value
    return lambda pid: real(pid, proc_root=str(root))


class TestReniceNiceGuard(unittest.TestCase):
    """AC2/AC3: no-op renicces are suppressed; emitted ones carry nice."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _renice_actions(self, contributors):
        pressures = pa.analyze_pressures(
            _memory_metrics(contributors), ancestry_fn=_stub_ancestry
        )
        with mock.patch.object(pa, "get_nice_value", _proc_nice(self.root)):
            actions = pa.propose_remediations(pressures)
        return [a for a in actions if a["action"] == "renice"]

    def test_tc1_process_at_max_nice_suppresses_renice(self):
        """TC1: a target already at nice 19 gets no renice action."""
        _write_proc(self.root, 51, name="node", ppid=1, nice=19)
        self.assertEqual(
            self._renice_actions([("node", [51], 4 * 1024 ** 3)]), []
        )

    def test_tc2_process_at_nice_zero_proposes_renice_with_nice(self):
        """TC2: a target at nice 0 is reniced, and the nice value is shown."""
        _write_proc(self.root, 52, name="node", ppid=1, nice=0)
        renames = self._renice_actions([("node", [52], 3 * 1024 ** 3)])
        self.assertEqual(len(renames), 1)
        self.assertEqual(renames[0]["target"]["nice"], 0)
        self.assertIn("current nice 0", renames[0]["reason"])
        self.assertIn("node consumes", renames[0]["reason"])

    def test_tc3_multi_pid_all_at_max_nice_suppresses_renice(self):
        """TC3: min(nice) >= 19 across every target PID suppresses."""
        _write_proc(self.root, 61, name="node", ppid=1, nice=19)
        _write_proc(self.root, 62, name="node", ppid=1, nice=19)
        self.assertEqual(
            self._renice_actions([("node", [61, 62], 5 * 1024 ** 3)]), []
        )

    def test_tc4_multi_pid_mixed_nice_proposes_with_min_nice(self):
        """TC4: min(nice) < 19 proposes, reporting the minimum."""
        _write_proc(self.root, 71, name="node", ppid=1, nice=7)
        _write_proc(self.root, 72, name="node", ppid=1, nice=19)
        renames = self._renice_actions([("node", [71, 72], 5 * 1024 ** 3)])
        self.assertEqual(len(renames), 1)
        self.assertEqual(renames[0]["target"]["nice"], 7)
        self.assertIn("current nice 7", renames[0]["reason"])

    def test_unreadable_pid_is_excluded_from_the_minimum(self):
        """Unreadable PIDs are ignored: a readable nice 19 still suppresses."""
        _write_proc(self.root, 81, name="node", ppid=1, nice=19)
        self.assertEqual(
            self._renice_actions([("node", [81, 9999], 4 * 1024 ** 3)]), []
        )

    def test_fully_unreadable_target_is_still_proposed(self):
        """No readable nice value → behave as before (propose the renice)."""
        renames = self._renice_actions([("node", [9999], 4 * 1024 ** 3)])
        self.assertEqual(len(renames), 1)
        self.assertNotIn("nice", renames[0]["target"])
        self.assertNotIn("current nice", renames[0]["reason"])

    def test_kill_of_ephemeral_tool_is_unaffected_by_nice(self):
        """The nice guard only gates renice; runaway kills still fire."""
        _write_proc(self.root, 91, name="grep", ppid=1, nice=19)
        pressures = pa.analyze_pressures(
            _memory_metrics([("grep", [91], 2 * 1024 ** 3)]),
            ancestry_fn=_stub_ancestry,
        )
        with mock.patch.object(pa, "get_nice_value", _proc_nice(self.root)):
            actions = pa.propose_remediations(pressures)
        self.assertTrue(any(a["action"] == "kill" for a in actions))
        self.assertFalse(any(a["action"] == "renice" for a in actions))


# ---------------------------------------------------------------------------
# rank_actions
# ---------------------------------------------------------------------------

class TestRankActions(unittest.TestCase):
    def test_ranks_by_impact_to_risk_ratio(self):
        """AC5: higher impact/risk ratio ranks first."""
        high_ratio = pa._action("kill", {"pids": [1]}, "r", "i", "high", "low")
        low_ratio = pa._action("prune", {"pids": [2]}, "r", "i", "low", "high")
        ranked = pa.rank_actions([low_ratio, high_ratio])
        self.assertEqual(ranked[0]["action"], "kill")
        self.assertEqual(ranked[1]["action"], "prune")

    def test_rank_is_deterministic_for_ties(self):
        a = pa._action("renice", {"pids": [2]}, "r", "i", "medium", "medium")
        b = pa._action("kill", {"pids": [1]}, "r", "i", "medium", "medium")
        ranked = pa.rank_actions([a, b])
        self.assertEqual([x["action"] for x in ranked], ["kill", "renice"])


# ---------------------------------------------------------------------------
# Action dedupe
# ---------------------------------------------------------------------------

def _two_memory_metrics_three_contributors():
    """AC1 fixture: memory_usage + swap_usage, three RSS contributors.

    ``analyze_pressures()`` attaches the same contributor list to every
    elevated pressure, so the pressures x contributors loop proposes the same
    ``renice`` once per elevated memory metric.
    """
    return {
        "memory_usage": {"value": 97.0, "status": "critical", "description": "mem"},
        "swap_usage": {"value": 80.0, "status": "warning", "description": "swap"},
        "rss_breakdown": {"value": [
            {"name": name, "total_rss_bytes": rss, "process_count": 1,
             "pids": [(pid, rss)]}
            for name, pid, rss in (
                ("node", 55, 3 * 1024 ** 3),
                ("pi", 56, 2 * 1024 ** 3),
                ("chrome-headless", 57, 1024 ** 3),
            )
        ], "status": "low"},
    }


def _dedupe_keys(actions):
    return [
        (a["action"], frozenset(a["target"].get("pids") or []),
         a["target"].get("scope"))
        for a in actions
    ]


class TestProposeRemediationsDedupe(unittest.TestCase):
    def test_two_elevated_memory_metrics_emit_one_renice_per_target(self):
        """AC1: duplicates collapse to exactly one action per dedupe key."""
        pressures = pa.analyze_pressures(
            _two_memory_metrics_three_contributors(), ancestry_fn=_stub_ancestry
        )
        actions = pa.propose_remediations(pressures)
        renames = [a for a in actions if a["action"] == "renice"]
        self.assertEqual(len(renames), 3)
        self.assertEqual(
            [a["target"]["name"] for a in renames],
            ["node", "pi", "chrome-headless"],
        )
        keys = _dedupe_keys(actions)
        self.assertEqual(len(keys), len(set(keys)))

    def test_dedupe_actions_is_keep_first(self):
        """AC2: the surviving action is the first emitted duplicate."""
        first = pa._action("renice", {"name": "node", "pids": [55]},
                           "r1", "i1", "medium", "low")
        duplicate = pa._action("renice", {"name": "node", "pids": [55]},
                               "r2", "i2", "medium", "high")
        other = pa._action("kill", {"name": "grep", "pids": [9]},
                           "r3", "i3", "high", "low")
        deduped = pa.dedupe_actions([first, other, duplicate])
        self.assertEqual(len(deduped), 2)
        self.assertIs(deduped[0], first)
        self.assertIs(deduped[1], other)
        self.assertEqual(deduped[0]["reason"], "r1")
        self.assertEqual(deduped[0]["risk"], "low")

    def test_dedupe_key_distinguishes_pid_sets_and_scopes(self):
        """Distinct targets are never merged; pid order does not matter."""
        one_pid = pa._action("renice", {"name": "node", "pids": [55]},
                             "r", "i", "medium", "low")
        two_pids = pa._action("renice", {"name": "node", "pids": [55, 56]},
                              "r", "i", "medium", "low")
        two_pids_reordered = pa._action(
            "renice", {"name": "node", "pids": [56, 55]}, "r", "i",
            "medium", "low"
        )
        pace = pa._action("pace", {"scope": "concurrent-sessions"},
                          "r", "i", "medium", "low")
        prune = pa._action("pace", {"scope": "stale-lock-files"},
                           "r", "i", "medium", "low")
        deduped = pa.dedupe_actions(
            [one_pid, two_pids, two_pids_reordered, pace, prune]
        )
        self.assertEqual([id(a) for a in deduped],
                         [id(one_pid), id(two_pids), id(pace), id(prune)])


class TestRankActionsDedupe(unittest.TestCase):
    def test_rank_actions_dedupes_keep_first(self):
        """AC3: a caller handing duplicates to rank_actions gets none back."""
        first = pa._action("renice", {"name": "node", "pids": [55]},
                           "r1", "i1", "medium", "low")
        duplicate = pa._action("renice", {"name": "node", "pids": [55]},
                               "r2", "i2", "medium", "high")
        ranked = pa.rank_actions([first, duplicate])
        self.assertEqual(len(ranked), 1)
        self.assertIs(ranked[0], first)

    def test_rank_actions_of_proposals_has_no_duplicates(self):
        """AC3: dedupe happens before ranking."""
        pressures = pa.analyze_pressures(
            _two_memory_metrics_three_contributors(), ancestry_fn=_stub_ancestry
        )
        ranked = pa.rank_actions(pa.propose_remediations(pressures))
        keys = _dedupe_keys(ranked)
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len(ranked), 3)


if __name__ == "__main__":
    unittest.main()
