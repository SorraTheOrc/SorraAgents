#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MY4WV5Y0002LFQR
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""Regression tests: repo-local paths shared with sibling checkouts are NOT
sibling-held positive evidence (SA-0MY136N8A008ZRZJ).

The scope-evidence abort guard (WL-0MXMR5E3Q002UXD0) treats a touched path
"held by a sibling project" (``_sibling_repo_holds_path``) as positive
out-of-scope evidence — but the probe was a bare filesystem existence check,
so ANY path present in a sibling checkout counted, even when the SAME path
exists in the audited root. Every sibling project checkout carries
``.worklog/config.yaml``, so a legitimate item whose Key Files include
``.worklog/config.yaml`` (the ContextHub 1.6.0 release shape,
WL-0MXRJ5W81008PHXE) was falsely refused with ``Audit scope error`` even
with an explicit ``--code-root`` naming the audited root.

Contract pinned here (ACs of SA-0MY136N8A008ZRZJ):

- AC1: a touched path that EXISTS in the audited root is not sibling-held
  evidence, even when a sibling checkout also contains it (both the
  ``.worklog/config.yaml`` shape and a generic shared relative path);
- AC2: a genuine cross-repo item (touched files absent from the audited
  root, present in a sibling) still aborts, naming the sibling repository;
- AC3: an explicit ``--code-root`` naming the audited root suppresses the
  sibling-held abort for any touched path that exists in that root;
- plus an end-to-end ``cmd_issue`` regression reproducing the ContextHub
  shape (evidence-less merge gate + ``.worklog/config.yaml`` Key File).

All tests run offline against temp directories; the sibling scan root is
patched so the real host projects dir is never touched.
"""  # noqa: EXE001
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.test_audit_runner_launch_context import (
    _fake_pi_met,
    _make_cross_repo_pair,
    _make_minimal_runner,
)
from audit.tests.test_audit_runner_scope_evidence import (
    _readback_aware_runner,
)


class _FakeProc:
    """Minimal subprocess-result stand-in: git succeeds with no output, so
    the touched set falls through to the item's ``## Key Files`` section."""

    returncode = 0
    stdout = ""
    stderr = ""


def _runner():
    """A runner whose git/wl calls succeed but emit nothing — the touched
    set is derived purely from ``## Key Files``."""
    def _run(argv):
        return _FakeProc()
    return _run


def _description(key_files: list[str]) -> str:
    lines = "\n".join(f"- `{path}`" for path in key_files)
    return (
        "## Acceptance Criteria\n"
        "- AC1: the registry is documented.\n"
        "\n"
        "## Key Files\n"
        f"{lines}\n"
    )


def _ctx(root: Path, *, key_files: list[str], code_root: str = "",
         owning_root: Path | None = None) -> SimpleNamespace:
    """A ``_AuditContext`` stand-in for the scope-evidence guard: merge gate
    resolved no evidence (the documented fail-open branch the guard reads),
    no absent shas, and the touched set resolved from Key Files only."""
    return SimpleNamespace(
        issue_id="OSL-1",
        merge_gate_no_evidence=True,
        code_root=code_root,
        owning_root=str(owning_root if owning_root is not None else root),
        runner=_runner(),
        work_item={"id": "OSL-1", "description": _description(key_files)},
        comments=None,
        integration_absent_shas=[],
        scope_touched_total=None,
        scope_touched_absent=[],
    )


def _detect(ctx: SimpleNamespace, projects_root: Path):
    """Run the guard with the sibling scan pinned to *projects_root* so the
    real host projects dir is never consulted."""
    with mock.patch(
        "shared.status_lifecycle.SIBLING_SCAN_ROOT", projects_root
    ):
        return audit_runner._detect_scope_evidence_error(ctx)


def _mark_sibling(root: Path) -> None:
    """Make *root* discoverable by the sibling scan: a root qualifies only
    with a prefix-matching ``.worklog/config.yaml`` (the documented
    candidate population, ``SIBLING_SCAN_ROOT/*/.worklog/config.yaml``)."""
    (root / ".worklog").mkdir(exist_ok=True)
    (root / ".worklog" / "config.yaml").write_text(
        "projectName: X\nprefix: OSL\n", encoding="utf-8"
    )


def _sibling_layout(tmp_path: Path) -> tuple[Path, Path]:
    """Two plain sibling project roots under one scan root. Returns
    ``(audited_root, sibling_root)`` — neither needs to be a git repo: the
    guard's probes are bounded filesystem existence checks."""
    projects = tmp_path / "projects"
    audited = projects / "audited"
    sibling = projects / "sibling"
    audited.mkdir(parents=True)
    sibling.mkdir(parents=True)
    _mark_sibling(audited)
    _mark_sibling(sibling)
    return audited, sibling


class TestRepoLocalSharedPathsAreNotSiblingEvidence:
    """AC1: a path present in the audited root is held HERE — a sibling
    checkout sharing the same relative path is not positive evidence."""

    def test_repo_local_worklog_config_does_not_abort(self, tmp_path):
        """AC1 (the ContextHub shape): Key File ``.worklog/config.yaml``
        exists in the audited root AND in the sibling checkout — the guard
        must return ``None`` instead of the false ``Audit scope error``."""
        audited, sibling = _sibling_layout(tmp_path)
        # Both roots already carry .worklog/config.yaml (the sibling marker)
        # — the exact shape of every real sibling project checkout.

        result = _detect(
            _ctx(audited, key_files=[".worklog/config.yaml"]),
            tmp_path / "projects",
        )
        assert result is None, (
            "a repo-local .worklog/config.yaml present in the audited root "
            f"must not be sibling-held evidence: {result!r}"
        )

    def test_generic_shared_relative_path_does_not_abort(self, tmp_path):
        """AC1 (generic): any relative path present in BOTH the audited root
        and a sibling checkout is not sibling-held evidence."""
        audited, sibling = _sibling_layout(tmp_path)
        for root in (audited, sibling):
            (root / "shared").mkdir()
            (root / "shared" / "common.txt").write_text("x\n", encoding="utf-8")

        result = _detect(
            _ctx(audited, key_files=["shared/common.txt"]),
            tmp_path / "projects",
        )
        assert result is None, (
            "a path present in the audited root must not be sibling-held "
            f"evidence: {result!r}"
        )


class TestGenuineCrossRepoStillAborts:
    """AC2: the guard's stated intent is preserved — positive out-of-scope
    evidence requires the path to be ABSENT from the audited root."""

    def test_sibling_held_absent_path_still_aborts(self, tmp_path):
        """AC2: a touched file absent from the audited root but held by a
        sibling checkout still aborts, naming the sibling repository."""
        audited, sibling = _sibling_layout(tmp_path)
        (sibling / "src").mkdir()
        (sibling / "src" / "only_b.py").write_text("x = 1\n", encoding="utf-8")

        result = _detect(
            _ctx(audited, key_files=["src/only_b.py"]),
            tmp_path / "projects",
        )
        assert result is not None, (
            "a genuine cross-repo touched set (absent from the audited "
            "root, held by a sibling) must still abort"
        )
        assert "Audit scope error" in result
        assert "held by a sibling project" in result
        assert str(sibling) in result, (
            f"the message must name the sibling repository: {result!r}"
        )
        assert "--code-root" in result

    def test_partial_overlap_keeps_absent_paths_as_evidence(self, tmp_path):
        """AC2 boundary: within one touched set, the paths ABSENT from the
        audited root remain sibling-held evidence even when a sibling path
        is also present in the audited root."""
        audited, sibling = _sibling_layout(tmp_path)
        (audited / "shared").mkdir()
        (audited / "shared" / "common.txt").write_text("x\n", encoding="utf-8")
        (sibling / "shared").mkdir()
        (sibling / "shared" / "common.txt").write_text("x\n", encoding="utf-8")
        (sibling / "src").mkdir()
        (sibling / "src" / "only_b.py").write_text("x = 1\n", encoding="utf-8")

        result = _detect(
            _ctx(audited, key_files=["shared/common.txt", "src/only_b.py"]),
            tmp_path / "projects",
        )
        assert result is not None, (
            "the absent sibling-held path must keep aborting"
        )
        assert "src/only_b.py" in result
        # The path present in the audited root is NOT named as evidence.
        assert "shared/common.txt" not in result


class TestExplicitCodeRootSuppressesSiblingHeld:
    """AC3: an explicit ``--code-root`` naming the audited root suppresses
    the sibling-held abort for paths that exist in that root."""

    def test_code_root_present_path_suppresses_abort(self, tmp_path):
        """AC3: the touched path exists in the code root (and a sibling) but
        NOT in the worklog-owning root — with ``--code-root`` naming the
        code root the guard must return ``None``."""
        projects = tmp_path / "projects"
        worklog_root = projects / "worklog-owner"
        code_root = projects / "code"
        sibling = projects / "sibling"
        for root in (worklog_root, code_root, sibling):
            root.mkdir(parents=True)
            _mark_sibling(root)
        for root in (code_root, sibling):
            (root / "shared").mkdir()
            (root / "shared" / "common.txt").write_text("x\n", encoding="utf-8")

        key_files = ["shared/common.txt"]
        # Control: without the code root the owning root lacks the path and
        # the sibling holds it — the guard fires (the pre-fix false abort
        # shape when the audit is really scoped to the code root).
        without = _detect(
            _ctx(worklog_root, key_files=key_files), projects
        )
        assert without is not None, without
        assert "Audit scope error" in without

        # With --code-root naming the root that HOLDS the path, the
        # sibling-held abort is suppressed.
        with_root = _detect(
            _ctx(
                worklog_root, key_files=key_files, code_root=str(code_root),
            ),
            projects,
        )
        assert with_root is None, (
            "an explicit --code-root naming the audited root must suppress "
            f"the sibling-held abort for present paths: {with_root!r}"
        )


class TestContextHubShapeEndToEnd:
    """End-to-end regression of the ContextHub 1.6.0 release shape:
    evidence-less merge gate + ``.worklog/config.yaml`` Key File present in
    the audited root and every sibling checkout."""

    def test_worklog_config_key_file_audits_normally(self, tmp_path):
        worklog_a, repo_a, repo_b = _make_cross_repo_pair(tmp_path)
        # Every sibling project checkout carries .worklog/config.yaml —
        # make repo B share the path with the audited root A.
        (repo_b / ".worklog").mkdir()
        (repo_b / ".worklog" / "config.yaml").write_text(
            "projectName: CODE\nprefix: OTHER\n", encoding="utf-8"
        )

        description = _description([".worklog/config.yaml"])
        runner = _readback_aware_runner(
            _make_minimal_runner(description=description, git_cwd=repo_a)
        )
        pi_mock = mock.MagicMock(side_effect=_fake_pi_met)
        persisted: list[str] = []

        def fake_persist(issue_id, report, **kwargs):
            persisted.append(report)
            return 0

        with (
            mock.patch(
                "shared.status_lifecycle.SIBLING_SCAN_ROOT",
                tmp_path / "projects",
            ),
            mock.patch.object(audit_runner, "TARGET_PROJECT_ROOT", repo_a),
            mock.patch.object(audit_runner, "_call_pi_and_maybe_log", pi_mock),
            mock.patch.object(
                audit_runner, "persist_audit", side_effect=fake_persist
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0},
            ),
        ):
            rc = audit_runner.cmd_issue(
                "OSL-1",
                persist=True,
                force=True,
                runner=runner,
                worklog_dir=str(worklog_a),
            )

        assert rc == 0, (
            "a repo-local .worklog/config.yaml Key File present in the "
            "audited root must audit normally, not abort"
        )
        assert pi_mock.call_count > 0, (
            "the audit must reach Phase 1 with the fixed guard"
        )
        assert persisted, "the run must persist its report"
        assert "Audit scope error" not in "".join(persisted)