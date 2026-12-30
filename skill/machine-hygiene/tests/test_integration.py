"""
Integration tests for the machine-hygiene skill.

Exercises the full workflow end-to-end against synthetic host metrics and
temporary /proc-like fixtures.

Covers:
- AC1: full workflow metrics → analysis → proposal → gate → execution → after
- AC2: temporary fixtures for high CPU pressure, memory pressure, zombies
- AC5: modules import without side effects and public functions are documented
"""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SKILL_DIR = Path(__file__).resolve().parents[1]


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(
        name, _SKILL_DIR / "scripts" / filename
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


evaluate = _load("machine_hygiene_evaluate", "evaluate.py")
pa = _load("machine_hygiene_pressure_analysis", "pressure_analysis.py")
tables = _load("machine_hygiene_tables", "tables.py")
actions = _load("machine_hygiene_actions", "actions.py")
metrics = _load("machine_hygiene_metrics", "metrics.py")


def _load_fixture():
    spec = importlib.util.spec_from_file_location(
        "machine_hygiene_pinned_proc_fixture",
        _SKILL_DIR / "tests" / "pinned_proc_fixture.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["machine_hygiene_pinned_proc_fixture"] = module
    spec.loader.exec_module(module)
    return module


pinned_fixture = _load_fixture()


def _safe_ancestry(pid):
    return {"pid": pid, "name": "grep", "ppid": 1, "uid": 1000, "session": 5,
            "systemd_unit": "session-5.scope", "ancestors": [], "available": True}


def _base_metrics():
    return {
        "load_average": {"value": 5.0, "status": "low", "description": "load"},
        "cpu_pressure": {"value": 10.0, "status": "low", "description": "cpu"},
        "memory_pressure": {"value": 10.0, "status": "low", "description": "mem"},
        "io_pressure": {"value": 10.0, "status": "low", "description": "io"},
        "memory_usage": {"value": 40.0, "status": "low", "description": "mem"},
        "swap_usage": {"value": 0.0, "status": "low", "description": "swap"},
        "process_count": {"value": 100, "status": "low", "description": "procs"},
        "thread_count": {"value": 200, "status": "low", "description": "threads"},
        "rss_top10": {"value": 0, "status": "low", "description": "rss"},
        "rss_breakdown": {"value": [], "status": "low"},
        "runnable_processes": {"value": 4, "status": "low", "description": "run"},
        "zombie_processes": {"value": 0, "status": "low", "description": "none"},
        "stale_lock_files": {"value": 0, "status": "low", "description": "none"},
    }


class TestHighCpuPressureScenario(unittest.TestCase):
    def _metrics(self):
        m = _base_metrics()
        m["cpu_pressure"] = {"value": 92.0, "status": "critical", "description": "cpu"}
        m["load_average"] = {"value": 30.0, "status": "critical", "description": "load"}
        m["runnable_processes"] = {"value": 40, "status": "warning", "description": "run"}
        m["rss_breakdown"] = {"value": [
            {"name": "grep", "total_rss_bytes": 4 * 1024 ** 3,
             "process_count": 1, "pids": [(123, 4 * 1024 ** 3)]},
        ], "status": "low"}
        return m

    def test_full_workflow(self):
        """AC1: end-to-end flow reaches action execution and after table."""
        result = evaluate.run_workflow(
            metrics_fn=self._metrics,
            ancestry_fn=_safe_ancestry,
            auto_approve=True,
            dry_run=True,
        )
        self.assertTrue(any(p["metric"] == "cpu_pressure" for p in result["pressures"]))
        self.assertTrue(result["actions"])
        self.assertIn("Before", result["before_table"])
        self.assertIn("After", result["after_table"])
        self.assertTrue(result["outcome"]["dry_run"])

    def test_runaway_grep_kill_is_proposed(self):
        result = evaluate.run_workflow(
            metrics_fn=self._metrics,
            ancestry_fn=_safe_ancestry,
            auto_approve=True,
            dry_run=True,
        )
        self.assertTrue(any(a["action"] == "kill" for a in result["actions"]))


class TestMemoryPressureScenario(unittest.TestCase):
    def _metrics(self):
        m = _base_metrics()
        m["memory_usage"] = {"value": 97.0, "status": "critical", "description": "mem"}
        m["swap_usage"] = {"value": 80.0, "status": "critical", "description": "swap"}
        m["rss_breakdown"] = {"value": [
            {"name": "node", "total_rss_bytes": 5 * 1024 ** 3,
             "process_count": 1, "pids": [(55, 5 * 1024 ** 3)]},
        ], "status": "low"}
        return m

    def test_renice_proposed_for_large_non_ephemeral(self):
        result = evaluate.run_workflow(
            metrics_fn=self._metrics,
            ancestry_fn=_safe_ancestry,
            auto_approve=True,
            dry_run=True,
        )
        self.assertTrue(any(a["action"] == "renice" for a in result["actions"]))


class TestZombieScenario(unittest.TestCase):
    def _metrics(self):
        m = _base_metrics()
        m["zombie_processes"] = {"value": 25, "status": "critical", "description": "z"}
        return m

    def test_prune_proposed_for_zombies(self):
        result = evaluate.run_workflow(
            metrics_fn=self._metrics,
            ancestry_fn=_safe_ancestry,
            auto_approve=True,
            dry_run=True,
        )
        self.assertTrue(any(a["action"] == "prune" for a in result["actions"]))


class TestMultiAgentHostScenario(unittest.TestCase):
    """AC2/AC6: a 16-core multi-agent host profile is green after recalibration.

    The profile reproduces the 2025-10-21 evidence: 560 processes, 2250
    threads, 69 % swap, 35 % memory use, no PSI memory stalls, no zombies and
    no genuinely stale locks. Every status is computed through the real
    config, so a future threshold regression fails this test.
    """

    CORES = 16

    def _status(self, cfg_key, value):
        thresholds = metrics._multiplier_thresholds(
            metrics.load_config()[cfg_key], self.CORES
        )
        return metrics.classify_metric(value, thresholds)["status"]

    def _profile(self):
        cfg = metrics.load_config()
        profile = _base_metrics()
        profile["process_count"] = {
            "value": 560, "status": self._status("process_count", 560),
            "description": "Total processes",
        }
        profile["thread_count"] = {
            "value": 2250, "status": self._status("thread_count", 2250),
            "description": "Total threads",
        }
        profile["swap_usage"] = {
            "value": 69.0,
            "status": metrics._classify_swap_usage(69.0, 35.0, 0.0, cfg)["status"],
            "description": "Swap 69 %, memory 35 %, no PSI memory stalls",
        }
        profile["memory_usage"] = {
            "value": 35.0, "status": "low", "description": "mem"
        }
        profile["runnable_processes"] = {
            "value": 18, "status": "low", "description": "run"
        }
        profile["stale_lock_files"] = {
            "value": 0, "status": "low", "description": "none"
        }
        return profile

    def test_profile_has_no_critical_or_warning_rows(self):
        before = tables.render_before_table(self._profile())
        self.assertNotIn("🔴", before)
        self.assertNotIn("CRIT", before)
        self.assertNotIn("critical", before)
        self.assertNotIn("🟡", before)

    def test_profile_produces_no_pressures_or_stale_lock_prune(self):
        profile = self._profile()
        pressures = pa.analyze_pressures(profile, ancestry_fn=_safe_ancestry)
        self.assertEqual(pressures, [])
        actions = pa.propose_remediations_from_metrics(profile, pressures)
        self.assertFalse(any(
            a["target"].get("scope") == "stale-lock-files" for a in actions
        ))

    def test_workflow_is_clean_for_multi_agent_profile(self):
        result = evaluate.run_workflow(
            metrics_fn=self._profile,
            ancestry_fn=_safe_ancestry,
            auto_approve=True,
            dry_run=True,
        )
        self.assertEqual(result["pressures"], [])
        self.assertFalse(any(
            a["target"].get("scope") == "stale-lock-files"
            for a in result["actions"]
        ))


class TestTemporaryProcFixtures(unittest.TestCase):
    """AC2: temporary /proc-like fixture data."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, pid, name, ppid, uid=1000, session=7, state="S"):
        d = self.root / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "status").write_text(
            f"Name:\t{name}\nPPid:\t{ppid}\nUid:\t{uid}\nState:\t{state}\n",
            encoding="utf-8",
        )
        (d / "stat").write_text(
            f"{pid} ({name}) {state} {ppid} {ppid} {session} 0 0 0 0 0 0 0 0 0 0 0 0 0\n",
            encoding="utf-8",
        )
        (d / "cgroup").write_text("0::/user.slice/session-7.scope\n", encoding="utf-8")

    def test_ancestry_from_fixture(self):
        self._write(1, "systemd", 0, uid=0)
        self._write(200, "grep", 1)
        info = pa.find_ancestry(200, proc_root=str(self.root))
        self.assertEqual(info["name"], "grep")
        self.assertEqual(info["session"], 7)
        self.assertEqual(info["systemd_unit"], "session-7.scope")


class TestSingleRenderPerRun(unittest.TestCase):
    """AC4/AC5: findings tables are printed exactly once per run.

    Drives the orchestrator the way the CLI does — the gate output arrives
    through ``output_fn`` and the final report is rendered afterwards — so the
    duplicate-render regression (3x proposed actions, 2x before) fails here.
    """

    def _metrics(self):
        m = _base_metrics()
        m["memory_usage"] = {"value": 97.0, "status": "critical", "description": "m"}
        m["swap_usage"] = {"value": 80.0, "status": "warning", "description": "s"}
        m["rss_breakdown"] = {"value": [
            {"name": "node", "total_rss_bytes": 3200 * 1024 ** 2,
             "process_count": 1, "pids": [(55, 3200 * 1024 ** 2)]},
            {"name": "pi", "total_rss_bytes": 2400 * 1024 ** 2,
             "process_count": 1, "pids": [(56, 2400 * 1024 ** 2)]},
            {"name": "chrome-headless", "total_rss_bytes": 1600 * 1024 ** 2,
             "process_count": 1, "pids": [(57, 1600 * 1024 ** 2)]},
        ], "status": "low"}
        return m

    def _run_cli_like(self, **kwargs):
        output: list[str] = []
        result = evaluate.run_workflow(
            metrics_fn=self._metrics,
            ancestry_fn=_safe_ancestry,
            output_fn=output.append,
            dry_run=True,
            **kwargs,
        )
        output.append(evaluate.render_human(result))
        return result, "\n".join(output)

    def test_interactive_run_renders_each_findings_table_once(self):
        """AC4: gate output plus final report show each table once."""
        result, output = self._run_cli_like(input_fn=lambda _: "all")
        self.assertEqual(len(result["actions"]), 3)
        self.assertEqual(output.count("## Proposed actions"), 1)
        self.assertEqual(output.count("## Before"), 1)
        self.assertEqual(output.count("| # | Action"), 1)

    def test_auto_approve_run_renders_each_findings_table_once(self):
        """AC5: the ``--yes`` path still shows each table exactly once."""
        result, output = self._run_cli_like(auto_approve=True)
        self.assertEqual(output.count("## Proposed actions"), 1)
        self.assertEqual(output.count("## Before"), 1)
        self.assertEqual(result["outcome"]["approved_count"], 3)

    def test_dry_run_previews_every_action_without_executing(self):
        """AC5: ``--dry-run`` still previews and never executes."""
        result = evaluate.run_workflow(
            metrics_fn=self._metrics,
            ancestry_fn=_safe_ancestry,
            auto_approve=True,
            dry_run=True,
        )
        self.assertEqual(result["outcome"]["executed"], [])
        self.assertTrue(result["outcome"]["dry_run"])
        self.assertEqual(
            result["outcome"]["approved_count"], len(result["actions"])
        )

    def test_json_payload_shape_is_unchanged(self):
        """AC5: the ``--json`` payload keeps its documented shape."""
        with mock.patch.object(
            evaluate._metrics, "collect_metrics", self._metrics
        ), mock.patch.object(evaluate._pa, "find_ancestry", _safe_ancestry):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = evaluate.main(["--json", "--yes", "--dry-run"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(
            list(payload),
            ["before", "pressures", "actions", "approved_count",
             "declined_count", "results", "after"],
        )
        self.assertEqual(len(payload["actions"]), 3)
        self.assertEqual(payload["approved_count"], 3)


class TestPinnedCoreOrphanIntegration(unittest.TestCase):
    """SA-0MXN40F7J003MAMF: pinned-core orphan fixture → evaluate → gated kill."""

    UPTIME = 100000.0

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        self.root = self.work / "proc"
        pinned_fixture.write_green_aggregates(self.root, uptime=self.UPTIME)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, pid, response):
        deleted = self.work / "deleted-scripts" / "content-repro.ts"
        assert not deleted.exists(), f"fixture path must be absent: {deleted}"
        pinned_fixture.write_process(
            self.root, pid, name="vite-node", ppid=1, cpu_pct=97.0,
            elapsed_minutes=12.0, uptime=self.UPTIME,
            cmdline=f"vite-node {deleted}", uid=1000,
        )
        return evaluate.run_workflow(
            metrics_fn=lambda: metrics.collect_metrics(proc_root=str(self.root)),
            ancestry_fn=lambda p: pa.find_ancestry(p, proc_root=str(self.root)),
            input_fn=lambda prompt: response,
            output_fn=lambda text: None,
            auto_approve=False,
            dry_run=True,
        )

    def _kill_for(self, result, pid):
        return [
            a for a in result["actions"]
            if a.get("action") == "kill"
            and pid in ((a.get("target") or {}).get("pids") or [])
        ]

    def test_orphan_fixture_proposes_gated_kill(self):
        """AC3: a declined pinned-core kill is proposed with evidence, not run."""
        pid = 4321
        result = self._run(pid, response="none")
        kills = self._kill_for(result, pid)
        self.assertEqual(len(kills), 1, result["actions"])
        evidence = kills[0].get("ancestry") or {}
        self.assertTrue(evidence.get("available"), evidence)
        self.assertEqual(evidence.get("ppid"), 1)
        self.assertEqual(result["outcome"]["approved_count"], 0)
        self.assertEqual(result["outcome"]["executed"], [])
        self.assertTrue(any(
            a.get("action") == "kill" for a in result["declined"]
        ))

    def test_approved_pinned_core_kill_is_only_dry_run(self):
        """AC3: even approved, dry-run never executes the kill."""
        pid = 4322
        with mock.patch("os.getuid", return_value=1000):
            result = self._run(pid, response="all")
        self.assertEqual(
            result["outcome"]["approved_count"], len(result["actions"])
        )
        self.assertEqual(result["outcome"]["executed"], [])
        self.assertTrue(any(
            r.get("action") == "kill" and r.get("status") == "dry-run"
            and r.get("pid") == pid
            for r in result["outcome"]["dry_run"]
        ), result["outcome"]["dry_run"])


class TestImportSideEffects(unittest.TestCase):
    """AC5: modules import without side effects; public functions documented."""

    def test_modules_import_quietly(self):
        for filename in ("metrics.py", "pressure_analysis.py", "tables.py",
                         "actions.py", "evaluate.py", "config.py"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                _load(f"reimport_{filename.replace('.', '_')}", filename)
            self.assertEqual(buf.getvalue(), "", f"{filename} printed on import")

    def test_public_functions_have_docstrings(self):
        modules = [metrics, pa, tables, actions, evaluate]
        missing = []
        for module in modules:
            for name, obj in vars(module).items():
                if name.startswith("_"):
                    continue
                if callable(obj) and getattr(obj, "__module__", None) == module.__name__ and not (obj.__doc__ or "").strip():
                    missing.append(f"{module.__name__}.{name}")
        self.assertEqual(missing, [], f"public functions missing docstrings: {missing}")

    def test_modules_have_docstrings(self):
        for module in (metrics, pa, tables, actions, evaluate):
            self.assertTrue((module.__doc__ or "").strip(), module.__name__)


if __name__ == "__main__":
    unittest.main()
