"""Tests: config remediation loop (ruff) (T2 — SA-0MST01OIN008MXYT).

Defines the confident-false-positive remediation-loop contract that F2 will
implement (the loop itself ships with this suite, mirroring the T1/F1
test-first pattern): minimal surgical ruff config edits targeted at the
flagged files, local commits (no push), content-fingerprint re-hash AFTER
each commit, a code-quality-only re-run (pipeline never restarted), a
3-iteration cap (env-configurable) with exhaustion annotation, and
uncertain findings never entering the loop.

Coverage per T2 ACs:
  1. Ruff config locating (pyproject.toml [tool.ruff] + ruff.toml) with
     creation of a missing config — both formats.
  2. Remediation edits are minimal and surgical: per-file-ignores targeted
     at the flagged files only; no sweeping rule changes; no `# noqa`; no
     edits to _RUFF_SEVERITY_MAP / _classify_ruff.
  3. Each applied config fix is committed locally (no push) and the content
     fingerprint is recomputed AFTER the commit (working-tree clean).
  4. Re-run after remediation is scoped to the code-quality scan only
     (same scoped changed-file list, fix=False) — the pipeline is NOT
     restarted; remaining findings are re-classified.
  5. The loop is capped at 3 config-fix iterations (default; env-
     configurable); a finding persisting after cap exhaustion remains a
     blocking `genuine` finding annotated "remediation loop exhausted".
  6. Uncertain findings never enter the loop (no config edit, no commit).
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from audit.scripts import audit_runner
from audit.tests.wl_helpers import stateful_wl_side_effect
from code_review.scripts import linter_runner


@pytest.fixture(autouse=True)
def _free_audit_slot():
    """Neutralize the host-wide audit semaphore (same pattern as the other
    audit test modules — SA-0MSCDC4750019G9Y)."""
    with mock.patch.object(
        audit_runner, "_acquire_audit_slot", return_value=contextlib.nullcontext()
    ):
        yield


def _finding(severity: str = "critical", code: str = "F841",
             file: str = "src/bad.py", linter: str = "ruff") -> dict:
    return {
        "severity": severity,
        "file": file,
        "line": 1,
        "message": f"{code} message",
        "linter": linter,
        "code": code,
    }


def _screen_entry(finding: dict, classification: str = "confident-false-positive",
                  remediable: bool = True, justification: str = "misfires") -> dict:
    return {
        "index": 0,
        "finding": finding,
        "classification": classification,
        "justification": justification,
        "remediable": remediable,
        "screen_failed": False,
    }


def _git_runner():
    """Mock runner answering git commands with success + a stable sha."""
    runner = mock.MagicMock()

    def _side(cmd, **kwargs):
        cmd_str = " ".join(cmd)
        if cmd_str.startswith("git log --all"):
            # One commit referencing the item, touching the changed file, so
            # the touched-file fingerprint resolves (SA-0MSPZDALB000S18P).
            return SimpleNamespace(
                returncode=0,
                stdout=f"{audit_runner._TOUCHED_FILES_COMMIT_MARKER}abc1234\nsrc/bad.py\n",
                stderr="",
            )
        if cmd_str.startswith("git rev-parse"):
            return SimpleNamespace(returncode=0, stdout="abc1234\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    runner.side_effect = stateful_wl_side_effect(_side)
    return runner


#: The sibling fix that restores the tracked-work-items block on a refused
#: remediation (SA-0MX36X40C0006637 AC5). These cases are red-first: a strict
#: xfail names the blocking fix item so the tree stays green until it lands, and
#: the fix must remove the markers.
REFUSAL_FIX_ITEM = "SA-0MX36XCJE0088IGL"

#: The actionable refusal ``main_checkout_dev_commit_refusal`` returns when the
#: audit runs from the ``dev`` main checkout. Patched in explicitly so the
#: cases never depend on the ambient checkout (AC5).
REFUSAL_MESSAGE = (
    "Refusing to commit on 'dev' in the main checkout "
    "(/home/rgardler/projects/SorraAgents): the main checkout's dev must "
    "only fast-forward from an already-pushed tip"
)


def _xfail_refused_tracking():
    """Strict xfail for the refused-remediation-tracking contract."""
    return pytest.mark.xfail(
        strict=True,
        reason=(
            f"blocked on {REFUSAL_FIX_ITEM} "
            "(refused remediation must still track CFP chores)"
        ),
    )


def _cfp_chore_item(chore_id: str, key: str, *, status: str = "open") -> dict:
    """An existing CFP tracking chore as ``wl list --json`` reports it."""
    return {
        "id": chore_id,
        "title": f"ruff chore for {key}",
        "description": f"Tracking.\n\n{audit_runner.CFP_CHORE_KEY_PREFIX} {key}",
        "status": status,
        "issueType": "chore",
    }


def _tracking_runner(*, existing: list[dict] | None = None,
                     create_ids: list[str] | None = None):
    """Runner for the tracking block: answers ``wl list``/``wl create`` and
    records every command so ``git add``/``git commit`` can be ruled out."""
    commands: list[list[str]] = []
    created = list(create_ids or ["CHORE-NEW"])
    runner = mock.MagicMock()

    def _side(cmd, **kwargs):
        commands.append(list(cmd))
        joined = " ".join(cmd)
        if " list " in f" {joined} ":
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True,
                                   "workItems": list(existing or [])}),
                stderr="",
            )
        if " create " in f" {joined} ":
            cid = created.pop(0) if len(created) > 1 else created[0]
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True,
                                   "workItem": {"id": cid}}),
                stderr="",
            )
        if joined.startswith("git log --all"):
            return SimpleNamespace(
                returncode=0,
                stdout=f"{audit_runner._TOUCHED_FILES_COMMIT_MARKER}abc1234\nsrc/bad.py\n",
                stderr="",
            )
        if joined.startswith("git rev-parse"):
            return SimpleNamespace(returncode=0, stdout="abc1234\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    runner.side_effect = stateful_wl_side_effect(_side)
    runner.commands = commands
    return runner, commands


def _run_loop(tmp_path, cq_findings, fp_screen_results, runner=None,
              screen_returns=None, cq_returns=None, **kwargs):
    """Invoke _run_remediation_loop with the standard mocks applied."""
    if runner is None:
        runner = _git_runner()
    if screen_returns is None:
        screen_returns = []
    if cq_returns is None:
        cq_returns = {"success": True, "findings": [], "fixes_applied": 0}

    with (
        mock.patch.object(
            audit_runner, "_git_changed_files", return_value=["src/bad.py"]
        ),
        mock.patch(
            "code_review.scripts.code_quality.run_code_quality",
            return_value=cq_returns,
        ),
        mock.patch.object(
            audit_runner, "_screen_ruff_findings", return_value=screen_returns
        ),
    ):
        return audit_runner._run_remediation_loop(
            issue_id="TEST-1",
            cq_findings=cq_findings,
            fp_screen_results=fp_screen_results,
            runner=runner,
            pi_bin="pi",
            resolved_model="m",
            debug_log=None,
            timeout=None,
            ac_fallback_used=mock.Mock(),
            project_root=tmp_path,
            worklog_dir=None,
            work_item={"id": "TEST-1"},
            content_fingerprint="fp-before",
        )


# ===========================================================================
# AC1 — ruff config locating (both formats) + creation
# ===========================================================================

class TestLocateRuffConfig:
    """AC1: pyproject.toml [tool.ruff] and ruff.toml are both located; a
    missing config is created (Q6)."""

    def test_existing_ruff_toml_located(self, tmp_path):
        (tmp_path / "ruff.toml").write_text("# existing\n")
        cfg = linter_runner.locate_ruff_config(tmp_path)
        assert cfg == tmp_path / "ruff.toml"

    def test_pyproject_with_tool_ruff_located(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            "[tool.ruff]\nline-length = 100\n"
        )
        cfg = linter_runner.locate_ruff_config(tmp_path)
        assert cfg == tmp_path / "pyproject.toml"

    def test_pyproject_without_tool_ruff_created_in_place(self, tmp_path):
        """pyproject.toml exists but lacks [tool.ruff] → section created."""
        (tmp_path / "pyproject.toml").write_text(
            "[project]\nname = \"x\"\n"
        )
        cfg = linter_runner.locate_ruff_config(tmp_path)
        assert cfg == tmp_path / "pyproject.toml"
        assert "[tool.ruff]" in cfg.read_text()
        # The rest of pyproject.toml is preserved.
        assert "[project]" in cfg.read_text()

    def test_missing_config_creates_ruff_toml(self, tmp_path):
        cfg = linter_runner.locate_ruff_config(tmp_path)
        assert cfg == tmp_path / "ruff.toml"
        assert cfg.exists()


# ===========================================================================
# AC2 — minimal, surgical remediation edits
# ===========================================================================

class TestApplyRuffRemediation:
    """AC2: edits are surgical per-file-ignores; no sweeping changes, no
    `# noqa`, no severity-map edits."""

    def test_ruff_toml_format(self, tmp_path):
        cfg = tmp_path / "ruff.toml"
        cfg.write_text("# header\n")
        assert linter_runner.apply_ruff_remediation(
            cfg, [_screen_entry(_finding(file="src/bad.py", code="F841"))]
        )
        text = cfg.read_text()
        assert "# header" in text
        assert "[per-file-ignores]" in text
        assert '"src/bad.py" = ["F841"]' in text

    def test_pyproject_format(self, tmp_path):
        cfg = tmp_path / "pyproject.toml"
        cfg.write_text("[tool.ruff]\n")
        assert linter_runner.apply_ruff_remediation(
            cfg, [_screen_entry(_finding(file="src/a.py", code="S101"))]
        )
        text = cfg.read_text()
        assert "[tool.ruff.per-file-ignores]" in text
        assert '"src/a.py" = ["S101"]' in text

    def test_targets_only_flagged_files(self, tmp_path):
        """Only the flagged file+code pairs are ignored — no sweeping
        rule-level changes (no `select`/`ignore`/`extend-select` keys)."""
        cfg = tmp_path / "ruff.toml"
        cfg.write_text("")
        assert linter_runner.apply_ruff_remediation(
            cfg, [
                _screen_entry(_finding(file="src/bad.py", code="F841")),
                _screen_entry(_finding(file="src/other.py", code="E402")),
            ]
        )
        text = cfg.read_text()
        assert '"src/bad.py" = ["F841"]' in text
        assert '"src/other.py" = ["E402"]' in text
        for sweeping in ("select", "extend-select", "ignore =", "exclude"):
            assert sweeping not in text, f"sweeping change detected: {sweeping}"

    def test_no_noqa_and_severity_map_untouched(self, tmp_path):
        before_map = dict(linter_runner._RUFF_SEVERITY_MAP)
        before_classify = linter_runner._classify_ruff("F841")
        cfg = tmp_path / "ruff.toml"
        cfg.write_text("")
        assert linter_runner.apply_ruff_remediation(
            cfg, [_screen_entry(_finding(file="src/bad.py", code="F841"))]
        )
        assert "noqa" not in cfg.read_text().lower()
        # The severity classifier is never touched (T2 AC2).
        assert linter_runner._RUFF_SEVERITY_MAP == before_map
        assert linter_runner._classify_ruff("F841") == before_classify

    def test_merges_into_existing_entries_idempotent(self, tmp_path):
        cfg = tmp_path / "ruff.toml"
        cfg.write_text('[per-file-ignores]\n"src/bad.py" = ["F841"]\n')
        # Same pair → no change (idempotent).
        assert not linter_runner.apply_ruff_remediation(
            cfg, [_screen_entry(_finding(file="src/bad.py", code="F841"))]
        )
        # New code for the same file → merged.
        assert linter_runner.apply_ruff_remediation(
            cfg, [_screen_entry(_finding(file="src/bad.py", code="E402"))]
        )
        assert '"src/bad.py" = ["F841", "E402"]' in cfg.read_text()


# ===========================================================================
# AC4 — per-file-ignores must not contain E902 or machine-absolute paths
# ===========================================================================


class TestRemediationFilter:
    """AC4: apply_ruff_remediation and the remediation loop must never
    produce junk per-file-ignores referencing E902 codes or
    machine-specific absolute paths (SA-0MSXVXVUL0011JKX).

    Pre-fix: E902 / absolute paths reach the remediation loop and get
    written to config → junk.
    Post-fix: they are skipped.
    """

    def test_apply_ruff_remediation_skips_e902_code(self, tmp_path):
        """E902 findings are ignored — per-file-ignores cannot fix IO errors."""
        cfg = tmp_path / "ruff.toml"
        cfg.write_text("")
        entry = _screen_entry(_finding(file="src/bad.py", code="E902"))
        # E902 → skipped → no config change.
        assert not linter_runner.apply_ruff_remediation(cfg, [entry])
        assert cfg.read_text() == ""

    def test_apply_ruff_remediation_skips_absolute_path(self, tmp_path):
        """Machine-absolute paths are skipped — they'd pollute config."""
        cfg = tmp_path / "ruff.toml"
        cfg.write_text("")
        entry = _screen_entry(_finding(
            file="/home/ghost/project/file.py", code="F841",
        ))
        assert not linter_runner.apply_ruff_remediation(cfg, [entry])
        assert cfg.read_text() == ""

    def test_apply_ruff_remediation_accepts_relative_non_e902(self, tmp_path):
        """Normal (relative, non-E902) findings still get entries."""
        cfg = tmp_path / "ruff.toml"
        cfg.write_text("")
        entry = _screen_entry(_finding(file="src/bad.py", code="F841"))
        assert linter_runner.apply_ruff_remediation(cfg, [entry])
        assert '"src/bad.py" = ["F841"]' in cfg.read_text()

    def test_loop_skips_e902_targets_before_config(self, tmp_path):
        """The remediation loop must not call locate_ruff_config / apply
        when all targets are E902 or absolute — avoids creating a junk
        root ruff.toml.

        Pre-fix: locate_ruff_config is called → empty ruff.toml created.
        Post-fix: targets filtered → loop breaks without config."""
        runner = mock.MagicMock()

        def _side(cmd, **kwargs):
            if " ".join(cmd).startswith("git rev-parse"):
                return SimpleNamespace(returncode=0, stdout="abc1234\n",
                                       stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        runner.side_effect = stateful_wl_side_effect(_side)

        # Only E902 findings — should be filtered out.
        e902_targets = [_screen_entry(_finding(
            file="/home/ghost/ruff.toml", code="E902",
        ))]

        with (
            mock.patch.object(audit_runner, "_git_changed_files",
                              return_value=["/home/ghost/ruff.toml"]),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0},
            ),
            mock.patch.object(audit_runner, "_screen_ruff_findings",
                              return_value=e902_targets),
            mock.patch.object(audit_runner, "_commit_config_remediation",
                              return_value="abc123"),
            mock.patch.object(audit_runner, "_compute_content_fingerprint",
                              return_value="fp-after"),
        ):
            results = audit_runner._run_remediation_loop(
                issue_id="TEST-1",
                cq_findings=[{"file": "/home/ghost/ruff.toml", "code": "E902"}],
                fp_screen_results=e902_targets,
                runner=runner, pi_bin="pi", resolved_model="m",
                debug_log=None, timeout=None,
                ac_fallback_used=mock.Mock(),
                project_root=tmp_path, worklog_dir=None,
                work_item={"id": "TEST-1"},
                content_fingerprint="fp-before",
            )

        assert results["iterations"] == 0, (
            "loop must not run when all targets are E902"
        )
        assert results["exhausted"] is False, (
            "loop must not be exhausted when targets are filtered out"
        )
        assert results["commits"] == []
        # No ruff.toml should have been created.
        assert not (tmp_path / "ruff.toml").exists()


    def test_no_tracked_ruff_config_has_machine_absolute_keys(self):
        """AC4 repo-hygiene regression (SA-0MSXVXW9C0032S7G): no tracked
        ruff config (ruff.toml or pyproject.toml [tool.ruff]) may contain
        per-file-ignores keys that are machine-specific absolute paths.

        Pre-fix: ruff.toml shipped legacy keys like
        "/home/rgardler/projects/SorraAgents/skill/....py" (written by the
        remediation loop before the absolute-path skip existed).
        Post-fix: the junk config was deleted; a config re-introduced with
        absolute-path keys fails this guard — the config is portable.
        """
        candidates = [
            (REPO_ROOT / "ruff.toml", "per-file-ignores"),
            (REPO_ROOT / "pyproject.toml", "tool.ruff.per-file-ignores"),
        ]
        cfg_texts = [
            (cfg.read_text(encoding="utf-8"), section)
            for cfg, section in candidates
            if cfg.exists()
        ]
        if not cfg_texts:
            pytest.skip("repo has no tracked ruff config to guard")
        for text, section in cfg_texts:
            in_section = False
            for raw in text.splitlines():
                line = raw.strip()
                if line == f"[{section}]":
                    in_section = True
                    continue
                if in_section and line.startswith("["):
                    break
                if in_section and line and not line.startswith("#"):
                    key = line.partition("=")[0].strip().strip('"').strip("'")
                    assert not Path(key).is_absolute(), (
                        f"junk machine-absolute per-file-ignores key: {key}"
                    )


# ===========================================================================
# AC3/AC4/AC5/AC6 — the remediation loop
# ===========================================================================

class TestRemediationLoop:
    """The loop: commit + re-hash, CQ-only re-run, cap + exhaustion,
    uncertain findings never entering the loop."""

    def test_loop_commits_and_rehashes_fingerprint_after_commit(self, tmp_path):
        """AC3: each config fix is committed locally; the content fingerprint
        is recomputed AFTER the commit (working-tree clean)."""
        finding = _finding()
        fp_results = [_screen_entry(finding)]
        order: list[str] = []

        def _fp(runner, issue_id, **kw):
            order.append("fp")
            return f"fp-{order.count('fp')}"

        def _commit(runner, config_path, project_root, issue_id):
            order.append("commit")
            return f"sha-{order.count('commit')}"

        with (
            mock.patch.object(audit_runner, "_git_changed_files",
                              return_value=["src/bad.py"]),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0},
            ),
            mock.patch.object(audit_runner, "_screen_ruff_findings",
                              return_value=[]),
            mock.patch.object(audit_runner, "_compute_content_fingerprint",
                              side_effect=_fp),
            mock.patch.object(audit_runner, "_commit_config_remediation",
                              side_effect=_commit),
        ):
            results = audit_runner._run_remediation_loop(
                "TEST-1", [finding], fp_results, _git_runner(), "pi", "m",
                None, None, mock.Mock(), tmp_path, None, {"id": "TEST-1"},
                "fp-before",
            )
        # Commit happened BEFORE the fingerprint recompute (working tree
        # clean at re-hash time).
        assert order == ["commit", "fp"]
        assert results["iterations"] == 1
        assert len(results["commits"]) == 1
        assert results["commits"][0]["sha"] == "sha-1"
        assert results["commits"][0]["fingerprint_after"] == "fp-1"
        assert results["exhausted"] is False
        # The config file was created + edited in the project root.
        assert (tmp_path / "ruff.toml").exists()

    def test_commit_message_references_work_item(self, tmp_path):
        """F2 AC3: the local config-fix commit message references the work
        item id (and is not pushed)."""
        config = tmp_path / "ruff.toml"
        config.write_text("[per-file-ignores]\n", encoding="utf-8")
        commands: list[list[str]] = []

        def _runner(cmd):
            commands.append(list(cmd))
            if cmd[0] == "git" and cmd[1] == "commit":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[:3] == ["git", "rev-parse", "--short"]:
                return SimpleNamespace(returncode=0, stdout="deadbeef\n",
                                       stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        sha = audit_runner._commit_config_remediation(
            _runner, config, tmp_path, issue_id="SA-0MST01OX4007Z17C")
        assert sha == "deadbeef"
        commit_cmds = [c for c in commands if c[1:3] == ["commit", "-m"]]
        assert len(commit_cmds) == 1
        assert "SA-0MST01OX4007Z17C" in commit_cmds[0][3]
        assert all(c[1] != "push" for c in commands if c[0] == "git")
        # apply_ruff_remediation was NOT called — the commit just stages
        # whatever is tracked (the test verifies commit-message + no push).

    def test_loop_reruns_scoped_code_quality_only(self, tmp_path):
        """AC4: the re-run is scoped to the code-quality scan only — same
        changed-file list, fix=False, exactly once per iteration. The
        pipeline is never restarted (only the scan is re-invoked)."""
        finding = _finding()
        fp_results = [_screen_entry(finding)]
        with (
            mock.patch.object(audit_runner, "_git_changed_files",
                              return_value=["src/bad.py"]) as git_changed,
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality"
            ) as cq,
            mock.patch.object(audit_runner, "_screen_ruff_findings",
                              return_value=[]),
            mock.patch.object(audit_runner, "_compute_content_fingerprint",
                              return_value="fp-1"),
            mock.patch.object(audit_runner, "_commit_config_remediation",
                              return_value="sha-1"),
        ):
            results = audit_runner._run_remediation_loop(
                "TEST-1", [finding], fp_results, _git_runner(), "pi", "m",
                None, None, mock.Mock(), tmp_path, None, {"id": "TEST-1"},
                "fp-before",
            )
        assert results["iterations"] == 1
        cq.assert_called_once()
        _, cq_kwargs = cq.call_args
        assert cq_kwargs.get("fix") is False
        assert cq_kwargs.get("files") == ["src/bad.py"]
        assert cq_kwargs.get("project_root") == tmp_path
        git_changed.assert_called_once()

    def test_loop_caps_at_max_and_annotates_exhaustion(self, tmp_path):
        """AC5: capped at 3 iterations (default); a persisting finding after
        cap exhaustion becomes blocking 'genuine' with the annotation."""
        finding = _finding()
        fp_results = [_screen_entry(finding)]
        with (
            mock.patch.object(audit_runner, "_git_changed_files",
                              return_value=["src/bad.py"]),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [finding],
                              "fixes_applied": 0},
            ),
            # The finding persists across every iteration.
            mock.patch.object(audit_runner, "_screen_ruff_findings",
                              return_value=fp_results),
            mock.patch.object(audit_runner, "_compute_content_fingerprint",
                              side_effect=lambda *a, **k: "fp-x"),
            mock.patch.object(audit_runner, "_commit_config_remediation",
                              return_value="sha-x"),
            # Each iteration "applies" a config change (real apply would
            # return False on the 2nd pass — the cap is about the loop).
            mock.patch.object(linter_runner, "apply_ruff_remediation",
                              return_value=True),
        ):
            results = audit_runner._run_remediation_loop(
                "TEST-1", [finding], fp_results, _git_runner(), "pi", "m",
                None, None, mock.Mock(), tmp_path, None, {"id": "TEST-1"},
                "fp-before",
            )
        assert results["iterations"] == 3
        assert results["max_iterations"] == 3
        assert len(results["commits"]) == 3
        assert results["exhausted"] is True
        entry = results["fp_screen_results"][0]
        assert entry["classification"] == "genuine"
        assert entry["remediable"] is False
        assert entry["remediation_exhausted"] is True
        assert "remediation loop exhausted" in entry["justification"]

    def test_loop_env_configurable_cap(self, tmp_path):
        """AC5: the cap is env-configurable (AUDIT_REMEDIATION_MAX_ITERATIONS)."""
        finding = _finding()
        fp_results = [_screen_entry(finding)]
        with (
            mock.patch.dict(
                audit_runner.os.environ,
                {"AUDIT_REMEDIATION_MAX_ITERATIONS": "5"},
            ),
            mock.patch.object(audit_runner, "_git_changed_files",
                              return_value=["src/bad.py"]),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [finding],
                              "fixes_applied": 0},
            ),
            mock.patch.object(audit_runner, "_screen_ruff_findings",
                              return_value=fp_results),
            mock.patch.object(audit_runner, "_compute_content_fingerprint",
                              return_value="fp-x"),
            mock.patch.object(audit_runner, "_commit_config_remediation",
                              return_value="sha-x"),
            mock.patch.object(linter_runner, "apply_ruff_remediation",
                              return_value=True),
        ):
            results = audit_runner._run_remediation_loop(
                "TEST-1", [finding], fp_results, _git_runner(), "pi", "m",
                None, None, mock.Mock(), tmp_path, None, {"id": "TEST-1"},
                "fp-before",
            )
        assert results["max_iterations"] == 5
        assert results["iterations"] == 5

    def test_loop_uncertain_never_enters(self, tmp_path):
        """AC6: uncertain findings never enter the loop — no config edit,
        no commit, no scan re-run."""
        uncertain = _screen_entry(_finding(), classification="uncertain",
                                  remediable=False,
                                  justification="cannot tell")
        results = _run_loop(tmp_path, [_finding()], [uncertain])
        assert results["iterations"] == 0
        assert results["commits"] == []
        assert results["exhausted"] is False
        # No config file was created in the project root.
        assert not (tmp_path / "ruff.toml").exists()
        assert not (tmp_path / "pyproject.toml").exists()

    def test_loop_stops_when_finding_resolved(self, tmp_path):
        """After a successful edit the re-scan reports nothing → the loop
        stops (iterations=1, no exhaustion)."""
        finding = _finding()
        results = _run_loop(tmp_path, [finding], [_screen_entry(finding)])
        assert results["iterations"] == 1
        assert results["exhausted"] is False
        assert results["cq_findings"] == []
        assert results["fp_screen_results"] == []
        assert results["fingerprint_after"] is not None

    def test_loop_no_remediable_no_config_created(self, tmp_path):
        """A screen with zero remediable entries (mixed genuine + uncertain)
        never touches the filesystem."""
        genuine = _screen_entry(_finding(code="F401"),
                                classification="genuine", remediable=False,
                                justification="real defect")
        uncertain = _screen_entry(_finding(code="E402"),
                                  classification="uncertain", remediable=False)
        results = _run_loop(tmp_path, [_finding(code="F401"), _finding(code="E402")],
                            [genuine, uncertain])
        assert results["iterations"] == 0
        assert not (tmp_path / "ruff.toml").exists()

    @_xfail_refused_tracking()
    def test_refusal_skips_config_edit_and_commit_but_keeps_chore_tracking(
        self, tmp_path, capsys,
    ):
        """AC4: a refused remediation skips only the config-edit/commit path.

        No ``apply_ruff_remediation`` / ``_commit_config_remediation`` call and
        no ``git add``/``git commit`` command; the actionable refusal is
        recorded in ``remediation_refused`` and printed to stderr. Crucially,
        the tracked-work-items block still runs — the existing chore is reused
        and stamped on the entry — which is what makes this case RED today.
        """
        finding = _finding(severity="medium")
        entry = _screen_entry(finding)
        key = audit_runner._fp_finding_key(finding)
        runner, commands = _tracking_runner(
            existing=[_cfp_chore_item("CHORE-9", key)],
        )
        with (
            mock.patch.object(
                audit_runner, "main_checkout_dev_commit_refusal",
                return_value=REFUSAL_MESSAGE,
            ),
            mock.patch.object(
                linter_runner, "apply_ruff_remediation",
            ) as apply_mock,
            mock.patch.object(
                audit_runner, "_commit_config_remediation",
            ) as commit_mock,
        ):
            results = _run_loop(tmp_path, [finding], [entry], runner=runner)
        # Only the config-edit / commit path is skipped.
        apply_mock.assert_not_called()
        commit_mock.assert_not_called()
        git_mutations = [
            c for c in commands
            if c[:1] == ["git"] and len(c) > 1
            and c[1] in {"add", "commit", "push"}
        ]
        assert git_mutations == []
        assert results["iterations"] == 0
        assert results["remediation_refused"] == REFUSAL_MESSAGE
        err = capsys.readouterr().err
        assert "audit remediation skipped:" in err
        assert REFUSAL_MESSAGE in err
        # Tracking still ran: the existing chore is reused (not re-created).
        assert entry["tracked_chore_id"] == "CHORE-9"
        assert results["chores_reused"] == [{"id": "CHORE-9", "key": key}]
        assert results["chores_created"] == 0

    @_xfail_refused_tracking()
    def test_refusal_flags_producer_once_for_untracked_cfp(self, tmp_path):
        """AC3 at loop level: a refused remediation of an untracked medium/low
        CFP still creates exactly one tracking chore (no duplicate)."""
        finding = _finding(severity="medium")
        entry = _screen_entry(finding)
        runner, commands = _tracking_runner(existing=[])
        with mock.patch.object(
            audit_runner, "main_checkout_dev_commit_refusal",
            return_value=REFUSAL_MESSAGE,
        ):
            results = _run_loop(tmp_path, [finding], [entry], runner=runner)
        assert results["chores_created"] == 1
        assert len(results["chore_items"]) == 1
        cfp_creates = [
            c for c in commands
            if " create " in f" {' '.join(c)} "
            and audit_runner.CFP_CHORE_KEY_PREFIX in " ".join(c)
        ]
        assert len(cfp_creates) == 1

    def test_cmd_issue_wires_remediation_loop_after_screen(self, capsys):
        """The loop is invoked from the pipeline for a remediable CFP finding
        (after the screen, before the blocking decision). The loop itself is
        mocked here so no real config file is written into the checkout; the
        assertion is that the pipeline CALLS it with the screened findings."""
        captured = {}

        def _neutral_loop(**kwargs):
            captured["cq_findings"] = kwargs.get("cq_findings")
            captured["fp_screen_results"] = kwargs.get("fp_screen_results")
            # Simulate a post-remediation re-hash (F2 AC3 propagation): the
            # re-hash runs over the audit's shared prefetched rows
            # (SA-0MX1UQUII001SXTX) and yields the same item-data digest —
            # config commits never change the hashed payload. The report
            # must embed the re-hashed value, which the persist-time
            # recompute reproduces.
            rehashed = audit_runner._compute_content_fingerprint(
                None, "TEST-1",
                work_item=kwargs.get("work_item"),
                acceptance_criteria=kwargs.get("acceptance_criteria"),
            )
            return {
                "iterations": 1,
                "max_iterations": 3,
                "exhausted": False,
                "commits": [],
                "fingerprint_before": kwargs.get("content_fingerprint"),
                "fingerprint_after": rehashed,
                "cq_findings": kwargs.get("cq_findings"),
                "fp_screen_results": kwargs.get("fp_screen_results"),
            }

        finding = _finding(severity="critical", code="F401")
        runner = mock.MagicMock()

        def _side(cmd, **kw):
            cmd_str = " ".join(cmd)
            if "show" in cmd_str and "--children" not in cmd_str and "--json" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {"id": "TEST-1", "status": "open"},
                    }),
                    stderr="",
                )
            if "update" in cmd_str:
                return SimpleNamespace(returncode=0, stdout=json.dumps({"success": True}), stderr="")
            if "--children" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "TEST-1",
                            "description": "## Acceptance Criteria\n- AC1: thing",
                            "status": "in_progress",
                        },
                        "children": [],
                    }),
                    stderr="",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        runner.side_effect = stateful_wl_side_effect(_side)

        def _fake_pi(issue_id, context, prompt, **kwargs):
            if context == audit_runner.FP_SCREEN_CONTEXT:
                return {"extracted_text": json.dumps([
                    {"index": 0, "classification": "confident-false-positive",
                     "justification": "misfires"},
                ])}
            return {"extracted_text": json.dumps([
                {"index": 0, "verdict": "met", "evidence": "file.py:1"},
            ])}

        with (
            mock.patch.object(audit_runner, "_call_pi_and_maybe_log",
                              side_effect=_fake_pi),
            # The audit runs on a clean checkout (the item's work is
            # committed), so the code-quality scope resolves from the git
            # changed-file list. Supply one changed file — the pipeline must
            # NOT fall back to a whole-repo scan (SA-0MUI5ZYO6002W3KD) — and
            # the findings flow into the screen + remediation loop.
            mock.patch.object(audit_runner, "_git_changed_files",
                              return_value=["src/bad.py"]),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [finding],
                              "fixes_applied": 0},
            ),
            mock.patch.object(audit_runner, "_run_remediation_loop",
                              side_effect=_neutral_loop),
            mock.patch(
                "code_review.scripts.create_quality_epics."
                "create_epics_for_findings",
                return_value={"epic_id": None},
            ),
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=True, runner=runner,
            )
        assert rc == 0
        # The loop received the screened (CFP) findings from the pipeline.
        assert captured["fp_screen_results"][0]["classification"] == \
            "confident-false-positive"
        assert captured["cq_findings"] == [finding]
        # The re-hashed fingerprint is what the report embeds: the persist-
        # time recompute (same rows, same item data) reproduces the loop's
        # re-hash — config commits never change the hashed payload — so the
        # freshness gate stays stable after remediation. The digests here
        # are computed from the mocked item (empty-row prose fallback).
        report = capsys.readouterr().out
        expected = audit_runner._compute_content_fingerprint(
            None, "TEST-1",
            work_item={
                "id": "TEST-1",
                "description": "## Acceptance Criteria\n- AC1: thing",
                "status": "in_progress",
            },
            acceptance_criteria=[],
        )
        assert expected is not None
        assert (
            f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}{expected}"
            in report
        )


# ===========================================================================
# Report surfacing (T2 AC4 evidence in report + JSON)
# ===========================================================================

class TestRemediationReport:
    """Remediation loop outcomes surface in the audit report + JSON."""

    def test_report_includes_remediation_section(self):
        findings = [_finding()]
        remediation = {
            "iterations": 2,
            "max_iterations": 3,
            "exhausted": False,
            "commits": [
                {"sha": "aaa111", "file": "ruff.toml",
                 "change": "src/a.py -> E501, F401",
                 "fingerprint_after": "fp-1"},
                {"sha": "bbb222", "file": "ruff.toml",
                 "change": "src/b.py -> E402",
                 "fingerprint_after": "fp-2"},
            ],
            "fingerprint_before": "fp-before",
            "fingerprint_after": "fp-2",
            "cq_findings": [],
            "fp_screen_results": [],
        }
        report = audit_runner._assemble_issue_report(
            {"id": "TEST-1"}, [], [],
            code_quality_findings=findings,
            remediation_results=remediation,
            model="test-model",
        )
        assert "#### Remediation loop" in report
        assert "Config-fix iterations: 2 / 3" in report
        assert "aaa111" in report and "bbb222" in report
        assert "src/a.py -> E501, F401" in report
        assert "src/b.py -> E402" in report
        assert "fingerprint re-hashed after commit" in report

    def test_report_annotates_cap_exhaustion(self):
        remediation = {
            "iterations": 3,
            "max_iterations": 3,
            "exhausted": True,
            "commits": [],
            "fingerprint_before": "fp-before",
            "fingerprint_after": "fp-3",
        }
        report = audit_runner._assemble_issue_report(
            {"id": "TEST-1"}, [], [],
            code_quality_findings=[],
            remediation_results=remediation,
            model="test-model",
        )
        assert "#### Remediation loop" in report
        assert "Cap exhausted" in report
        assert "remediation loop exhausted" in report

    def test_json_includes_remediation(self):
        remediation = {
            "iterations": 1,
            "max_iterations": 3,
            "exhausted": False,
            "commits": [{"sha": "abc123", "file": "ruff.toml",
                         "fingerprint_after": "fp-1"}],
            "fingerprint_before": "fp-before",
            "fingerprint_after": "fp-1",
        }
        payload = audit_runner._build_issue_json(
            {"id": "TEST-1"}, [], [],
            code_quality_findings=[],
            remediation_results=remediation,
        )
        rem = payload["code_quality"]["remediation"]
        assert rem["iterations"] == 1
        assert rem["commits"][0]["sha"] == "abc123"
        assert rem["exhausted"] is False


class TestRemediationRescanScope:
    """SA-0MUI5ZYO6002W3KD AC5 — the remediation re-scan resolves its file
    scope through the same helper as the Phase 1 scan, so an already-merged
    item (empty git changed-file list) never triggers a whole-repo re-scan.
    """

    def _run(self, tmp_path, *, git_changed, touched, cq_returns=None):
        finding = _finding()
        fp_results = [_screen_entry(finding)]
        (tmp_path / "src").mkdir(exist_ok=True)
        (tmp_path / "src" / "bad.py").write_text("x = 1\n", encoding="utf-8")
        runner = _git_runner()
        with (
            mock.patch.object(audit_runner, "_git_changed_files",
                              return_value=git_changed),
            mock.patch.object(audit_runner, "_resolve_touched_files",
                              return_value=touched),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value=cq_returns
                or {"success": True, "findings": [], "fixes_applied": 0},
            ) as cq,
            mock.patch.object(audit_runner, "_screen_ruff_findings",
                              return_value=[]),
            mock.patch.object(audit_runner, "_compute_content_fingerprint",
                              return_value="fp-1"),
            mock.patch.object(audit_runner, "_commit_config_remediation",
                              return_value="sha-1"),
        ):
            results = audit_runner._run_remediation_loop(
                "TEST-1", [finding], fp_results, runner, "pi", "m",
                None, None, mock.Mock(), tmp_path, None, {"id": "TEST-1"},
                "fp-before",
            )
        return results, cq

    def test_rescan_scopes_to_committed_touched_files_when_diff_empty(
        self, tmp_path,
    ):
        """AC1/AC5: with an empty changed-file list the re-scan lints the
        item's committed touched files — never ``files=None``."""
        results, cq = self._run(
            tmp_path, git_changed=[], touched=["src/bad.py"],
        )
        assert results["iterations"] == 1
        cq.assert_called_once()
        assert cq.call_args.kwargs.get("files") == ["src/bad.py"]
        assert cq.call_args.kwargs.get("fix") is False

    def test_rescan_is_skipped_when_the_scope_is_empty(self, tmp_path):
        """AC2/AC5: an empty effective scope skips the re-scan (keeping the
        prior findings) instead of widening to the whole repository."""
        prior = [_finding()]
        results, cq = self._run(
            tmp_path, git_changed=[], touched=None,
            cq_returns={"success": True, "findings": [], "fixes_applied": 0},
        )
        cq.assert_not_called()
        assert results["iterations"] == 1
        assert results["cq_findings"] == prior, (
            "prior findings must survive a skipped re-scan"
        )
