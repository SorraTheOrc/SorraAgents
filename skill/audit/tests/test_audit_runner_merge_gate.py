
# <!-- REFACTOR-SA-0MY4BFNU70074USH
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""Tests for the Phase 1 merge gate (SA-0MT456M27001LRTL).

The gate guarantees, at the very start of audit Phase 1 (before the
code-quality scan, children-stage check, or surface AC assessment), that
the work item being audited is integrated into its owning repository's
``dev`` branch. It resolves the item's integration evidence generically
(owning repo via worklog prefix-to-sibling; commits + ``wl-<id>-*`` branch
from the item itself — never a hardcoded commit or repo), verifies
ancestor/merge status against ``origin/dev``, integrates when missing
(fetch, integrate, build, test, push dev), and fails the audit closed
("Ready to close: No" + needs-producer-review) when integration cannot
complete — never proceeding past Phase 1 with unmerged work.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.wl_helpers import make_stateful_runner
from shared.git_sandbox import (
    commit_all,
    fixture_git_env,
    init_bare_remote,
    init_repo,
    run_git,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_ctx(owning_root: str | None = "OWNING",
              runner=None,
              description: str = "",
              work_item: dict | None = None,
              issue_id: str = "WL-ABC123",
              **over) -> audit_runner._AuditContext:
    """Build a minimal _AuditContext for merge-gate unit tests."""
    if runner is None:
        runner = lambda cmd: SimpleNamespace(
            returncode=0, stdout="", stderr="",
        )
    return audit_runner._AuditContext(
        issue_id=issue_id, persist=False, timeout=None,
        parent_timeout=None, pi_bin="pi", model=None,
        model_source="local", runner=runner, json_mode=False,
        debug_log=None, force=True, worklog_dir=None, batch_phase2=False,
        green_run=None, audit_children=False, max_child_audits=None,
        run_tests=False, owning_root=owning_root, description=description,
        work_item=work_item or {}, **over,
    )


def _git_proc(rc: int, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def _git_runner(cwd: Path):
    """Real-git runner executing every command inside *cwd*.

    The environment is hermetic (``fixture_git_env``): the finish gate exports
    a temporary ``GIT_INDEX_FILE`` for the suite it runs, and a fixture command
    that inherited it would stage into the gate's index — invalidating the gate
    evidence for the tree it tested (SA-0MVWS6G0Z0050PD2).
    """
    def _run(cmd):
        return subprocess.run(list(cmd), cwd=str(cwd), check=False,
                              text=True, capture_output=True,
                              env=fixture_git_env())
    return _run


def _make_real_repo(tmp_path: Path, prefix: str = "WL",
                    issue_id: str = "WL-0MSI4TAT70058921",
                    second_dev_commit: bool = True,
                    feature_branch: bool = True) -> tuple[Path, Path, dict]:
    """Create an owning repo with origin/dev plus a wl-<id> feature branch.

    Layout::

        <tmp>/projects/ctxhub/.worklog/config.yaml   (prefix)
        <tmp>/projects/ctxhub/src/main.py            (marker)
        <tmp>/origin.git/                            (bare remote "origin")

    Branches:
      - ``dev`` — first commit on the default branch, optionally a second
        dev commit, pushed to origin/dev.
      - ``wl-<issue_id>-rename-tab`` — one commit NOT pushed (unmerged).

    Returns ``(worklog_dir, owning_root, shas)`` where ``shas`` maps
    ``dev_default`` / ``dev_head`` / ``feature_head`` / ``feature_parent``.
    """
    projects = tmp_path / "projects"
    owning = projects / "ctxhub"
    (owning / "src").mkdir(parents=True)
    (owning / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (owning / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    wl_dir = owning / ".worklog"
    wl_dir.mkdir(parents=True)
    (wl_dir / "config.yaml").write_text(
        f"projectName: ContextHub\nprefix: {prefix}\n", encoding="utf-8"
    )
    origin = tmp_path / "origin.git"
    origin.mkdir()

    def _git(*args: str, cwd: Path) -> str:
        proc = run_git(cwd, list(args), check=True)
        return proc.stdout.strip()

    shas: dict[str, str] = {}
    init_bare_remote(origin, sandbox_root=tmp_path)
    init_repo(owning, sandbox_root=tmp_path)
    run_git(owning, ["config", "user.email", "t@t.com"], check=True)
    run_git(owning, ["config", "user.name", "T"], check=True)
    run_git(owning, ["remote", "add", "origin", str(origin)], check=True)
    (owning / "src" / "main.py").write_text("print('dev1')\n", encoding="utf-8")
    commit_all(owning, "dev first")
    shas["dev_default"] = _git("rev-parse", "HEAD", cwd=owning)
    if second_dev_commit:
        (owning / "src" / "main.py").write_text(
            "print('dev2')\n", encoding="utf-8"
        )
        commit_all(owning, "dev second: rename tab")
    shas["dev_head"] = _git("rev-parse", "HEAD", cwd=owning)
    run_git(owning, ["push", "origin", "dev"], check=True)

    if feature_branch:
        run_git(owning, ["checkout", "-b", f"wl-{issue_id}-rename-tab",
                         shas["dev_head"]], check=True)
        shas["feature_parent"] = _git("rev-parse", "HEAD", cwd=owning)
        (owning / "src" / "tab.py").write_text(
            "tab = 'Worklog'\n", encoding="utf-8"
        )
        commit_all(owning, "rename podcast tab to Worklog")
        shas["feature_head"] = _git("rev-parse", "HEAD", cwd=owning)
        run_git(owning, ["checkout", "dev"], check=True)
    return wl_dir, owning, shas


def _ctx_with_runner(cwd: Path, issue_id: str,
                     description: str = "",
                     work_item: dict | None = None,
                     owning_root: str | None = None) -> audit_runner._AuditContext:
    """A context whose runner executes real git against *cwd*."""
    return _make_ctx(
        owning_root=owning_root or str(cwd),
        runner=_git_runner(cwd),
        description=description,
        work_item=work_item,
    )


# ---------------------------------------------------------------------------
# _resolve_item_integration_evidence — generic resolution (AC1/AC4)
# ---------------------------------------------------------------------------

class TestResolveItemIntegrationEvidence:
    """The gate resolves the AUDITED item's evidence (commits + branch) from
    the item itself — never a hardcoded commit or repo (AC1/AC4)."""

    def test_feature_branch_resolved_from_owning_repo_refs(self):
        """A branch matching wl-<issue_id>-* in the owning repo is resolved
        with its HEAD sha."""
        ctx = _make_ctx(
            runner=lambda cmd: _git_proc(
                0, "wl-WL-ABC123-rename-tab deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n"
            )
        )
        commits, branch = audit_runner._resolve_item_integration_evidence(ctx)
        assert branch == "wl-WL-ABC123-rename-tab"
        assert "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef" in commits

    def test_garbage_for_each_ref_output_ignored(self):
        """Mocked/garbage git output (e.g. a wl JSON success blob) is never
        treated as a branch or commit — parsing is defensive."""
        ctx = _make_ctx(
            runner=lambda cmd: _git_proc(
                0, '{"success": true}\nnot-a-branch 12345\n'
            )
        )
        commits, branch = audit_runner._resolve_item_integration_evidence(ctx)
        assert commits == []
        assert branch == ""

    def test_commits_resolved_from_description_and_comments(self):
        """Commit shas in the item's description and comments are resolved."""
        ctx = _make_ctx(
            description=(
                "Implemented in commit 4f1f0452abc — see"
                " https://example/18729266def\n"
            ),
            work_item={
                "comments": [
                    {"comment": "push produced c661f3c5aabb onto dev"},
                    {"comment": "no shas here"},
                ]
            },
        )
        commits, branch = audit_runner._resolve_item_integration_evidence(ctx)
        assert "4f1f0452abc" in commits
        assert "18729266def" in commits
        assert "c661f3c5aabb" in commits
        assert len(commits) == 3
        assert branch == ""

    def test_decimal_numbers_not_extracted_as_commit_shas(self):
        """Regression SA-0MTECRNGR000VKLV: decimal literals in test-failure
        prose must not be mined as commit shas.

        The motivating example is a test failure line whose fractional
        digits happen to be hex-compatible, producing phantom candidates
        (``2329094824319696``, ``231051271500847``) that then fail to
        integrate and spuriously block the merge gate.
        """
        ctx = _make_ctx(
            description=(
                "expected 0.23290948243196963 to be less than or equal to"
                " 0.2310512715008475"
            ),
            work_item={"comments": [
                {"comment": "retry after error 0.9876543210deadbeef"},
            ]},
        )
        commits, branch = audit_runner._resolve_item_integration_evidence(ctx)
        assert commits == []
        assert branch == ""

    def test_valid_commit_shas_still_extracted_in_various_formats(self):
        """AC2/AC3: full, short, GitHub-style (``#``) and ``sha=`` shas are
        still extracted after the decimal guard."""
        full = "2c15ebd3cc78f415afca198930339f2138bed218"
        ctx = _make_ctx(
            description=(
                f"full {full} short 2c15ebd #abc1234 sha=cafe0123"
            ),
        )
        commits, branch = audit_runner._resolve_item_integration_evidence(ctx)
        assert full in commits
        assert "2c15ebd" in commits
        assert "abc1234" in commits
        assert "cafe0123" in commits
        assert branch == ""

    def test_sentence_final_commit_sha_still_extracted(self):
        """A sha at the end of a sentence (``see commit <sha>.``) is still
        extracted — the decimal guard must not drop it, since the implement
        skill's canonical comment ends with a period."""
        full = "2c15ebd3cc78f415afca198930339f2138bed218"
        ctx = _make_ctx(
            description=f"Completed work pushed to dev, see commit {full}.",
        )
        commits, _branch = audit_runner._resolve_item_integration_evidence(ctx)
        assert full in commits

    def test_motivating_example_reachable_generically(self):
        """AC4: the WL-0MSI4TAT70058921 rename work is reachable through the
        generic resolution — its feature branch plus its recorded commits —
        with no hardcoded reference in the gate itself."""
        branch = "wl-WL-0MSI4TAT70058921-rename-podcast-editing-tab-to-worklog"
        head = "c661f3c5fedcba9876543210fedcba9876543210"
        ctx = _make_ctx(
            issue_id="WL-0MSI4TAT70058921",
            runner=lambda cmd: _git_proc(0, f"{branch} {head}\n"),
            description="Rename 'Podcast Editing' tab to 'Worklog'",
            work_item={"comments": [
                {"comment": "resolved commit 4f1f0452abc123 cherry-picked"},
            ]},
        )
        commits, resolved_branch = audit_runner._resolve_item_integration_evidence(ctx)
        assert resolved_branch == branch
        assert head in commits
        assert "4f1f0452abc123" in commits


# ---------------------------------------------------------------------------
# _verify_merged_in_dev — ancestor check against origin/dev (AC1)
# ---------------------------------------------------------------------------

class TestVerifyMergedInDev:
    """The verification runs git merge-base --is-ancestor <candidate>
    origin/dev and records command + result as audit evidence (AC1)."""

    def test_merged_when_commit_ancestor_of_origin_dev(self, tmp_path):
        _wl, owning, shas = _make_real_repo(tmp_path)
        ctx = _ctx_with_runner(owning, "WL-X")
        merged, evidence, baseline = audit_runner._verify_merged_in_dev(
            ctx, [shas["dev_head"]], ""
        )
        assert merged is True
        assert baseline is True
        assert "merge-base --is-ancestor" in evidence
        assert "-> yes" in evidence

    def test_not_merged_when_feature_branch_not_in_dev(self, tmp_path):
        _wl, owning, shas = _make_real_repo(tmp_path)
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        ctx = _ctx_with_runner(owning, "WL-0MSI4TAT70058921")
        merged, evidence, baseline = audit_runner._verify_merged_in_dev(
            ctx, [shas["feature_head"]], branch
        )
        assert merged is False
        assert baseline is True
        assert "-> no" in evidence
        assert branch in evidence

    def test_no_baseline_neither_origin_dev_nor_local_dev(self, tmp_path):
        """A repo with no dev ref at all has no integration target — the
        gate must treat it as non-blocking (baseline_ok False).

        The remote, the remote-tracking ref AND the local branch must all be
        dev-free: a plain ``git fetch origin dev`` would otherwise re-create
        ``refs/remotes/origin/dev`` from the remote and the ancestor check
        would pass against the freshly-fetched ref.
        """
        _wl, owning, shas = _make_real_repo(
            tmp_path, second_dev_commit=False, feature_branch=False
        )
        # Remove dev everywhere: local branch (from a temp checkout), the
        # remote branch, and the remote-tracking ref.
        run_git(owning, ["checkout", "-q", "-b", "tmp-no-dev"], check=True)
        run_git(owning, ["branch", "-D", "dev"], check=True)
        run_git(owning, ["push", "-q", "origin", "--delete", "dev"], check=True)
        run_git(owning, ["update-ref", "-d", "refs/remotes/origin/dev"], check=False)
        ctx = _ctx_with_runner(owning, "WL-X")
        merged, evidence, baseline = audit_runner._verify_merged_in_dev(
            ctx, [shas["dev_default"]], ""
        )
        assert merged is False
        assert baseline is False
        assert "No dev baseline" in evidence

    def test_no_candidates_returns_not_verified_without_fetch(self, tmp_path):
        """No commits/branch resolved → cannot verify; recorded as such.
        Uses a repo with no origin remote to prove no fetch was attempted."""
        _wl, owning, _shas = _make_real_repo(tmp_path, feature_branch=False)
        calls: list[list[str]] = []
        def _runner(cmd):
            calls.append(list(cmd))
            return _git_runner(owning)(cmd)
        ctx = _make_ctx(owning_root=str(owning), runner=_runner)
        merged, evidence, baseline = audit_runner._verify_merged_in_dev(
            ctx, [], ""
        )
        assert merged is False
        assert baseline is False
        assert "no commits/branch resolved" in evidence
        assert not any("fetch" in str(c) for c in calls), \
            "fetch must not run when there are no candidates"


# ---------------------------------------------------------------------------
# _phase_merge_gate — gate decision logic
# ---------------------------------------------------------------------------

class TestPhaseMergeGate:
    """Gate outcomes: merged / no-evidence / no-baseline proceed;
    integration success proceeds; integration failure blocks (AC1–AC3)."""

    def test_merged_passes(self):
        ctx = _make_ctx()
        with (
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], "wl-WL-ABC123-x"),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(True, "merge-base ... -> yes", True),
            ),
        ):
            rc = audit_runner._phase_merge_gate(ctx)
        assert rc is None
        assert ctx.merge_gate_merged is True
        assert ctx.merge_gate_blocker == ""

    def test_no_evidence_passes(self):
        ctx = _make_ctx()
        with (
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=([], ""),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(False, "no commits/branch resolved", False),
            ),
        ):
            rc = audit_runner._phase_merge_gate(ctx)
        assert rc is None
        assert ctx.merge_gate_merged is False
        assert ctx.merge_gate_blocker == ""
        assert "no commits/branch resolvable" in ctx.merge_gate_evidence

    def test_no_dev_baseline_passes(self):
        """Evidence exists but the owning repo has no dev at all — not an
        integration trigger (no dev target to be missing from)."""
        ctx = _make_ctx()
        with (
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], ""),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(False, "No dev baseline", False),
            ),
        ):
            rc = audit_runner._phase_merge_gate(ctx)
        assert rc is None
        assert ctx.merge_gate_blocker == ""
        assert "no dev baseline" in ctx.merge_gate_evidence

    def test_integration_success_passes_with_post_merge_note(self):
        ctx = _make_ctx()
        with (
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], "wl-WL-ABC123-x"),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(False, "merge-base ... -> no", True),
            ),
            mock.patch.object(
                audit_runner, "_integrate_into_dev",
                return_value=(True, "cherry-pick ok\npush ok"),
            ),
        ):
            rc = audit_runner._phase_merge_gate(ctx)
        assert rc is None
        assert ctx.merge_gate_merged is True
        assert ctx.merge_gate_blocker == ""
        assert "integration completed" in ctx.merge_gate_evidence

    def test_integration_failure_blocks(self):
        ctx = _make_ctx()
        with (
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], "wl-WL-ABC123-x"),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(False, "merge-base ... -> no", True),
            ),
            mock.patch.object(
                audit_runner, "_integrate_into_dev",
                return_value=(False, "push origin HEAD:refs/heads/dev failed"),
            ),
        ):
            rc = audit_runner._phase_merge_gate(ctx)
        assert rc == 1
        assert ctx.merge_gate_blocker != ""
        assert "integration FAILED" in ctx.merge_gate_blocker
        assert ctx.merge_gate_merged is False

    def test_unexpected_error_with_evidence_blocks(self):
        """An unexpected exception after evidence resolution fails closed —
        the work is unmerged and unintegratable (AC3)."""
        ctx = _make_ctx()
        with mock.patch.object(
            audit_runner, "_resolve_item_integration_evidence",
            return_value=(["deadbeef"], "wl-WL-ABC123-x"),
        ), mock.patch.object(
            audit_runner, "_verify_merged_in_dev",
            side_effect=RuntimeError("git exploded"),
        ):
            rc = audit_runner._phase_merge_gate(ctx)
        assert rc == 1
        assert ctx.merge_gate_blocker != ""
        assert ctx.script_failure is not None


# ---------------------------------------------------------------------------
# cmd_issue end-to-end: fail-closed on blocked gate (AC3)
# ---------------------------------------------------------------------------

_WL_ITEM = {
    "id": "WL-ABC123",
    "title": "Rename tab",
    "description": "## Acceptance Criteria\n- AC1: tab renamed",
    "status": "open",
    "stage": "plan_complete",
    "updatedAt": "2026-08-01T00:00:00.000Z",
}


def _wl_runner(recorded: list[list[str]]):
    """Stateful wl runner for the cmd_issue merge-gate paths."""
    def _side_effect(cmd):
        recorded.append(list(cmd))
        cmd_str = " ".join(cmd)
        if "show" in cmd_str and "--children" in cmd_str:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "success": True, "workItem": dict(_WL_ITEM),
                    "children": [],
                }),
                stderr="",
            )
        if "show" in cmd_str and "--json" in cmd_str:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True,
                                   "workItem": dict(_WL_ITEM)}),
                stderr="",
            )
        if "update" in cmd_str:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )
        if "audit-show" in cmd_str:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True, "audit": None}),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"success": True}), stderr="",
        )
    return make_stateful_runner(_side_effect)


class TestCmdIssueMergeGateFailClosed:
    """AC2/AC3: when integration cannot complete, the audit fails with
    'Ready to close: No', marks the item needs-producer-review, and never
    runs screening (Phase 1) or Phase 2."""

    def test_blocked_gate_fails_closed(self, capsys):
        recorded: list[list[str]] = []
        runner = _wl_runner(recorded)

        pi_mock = mock.MagicMock()
        with (
            mock.patch.object(
                audit_runner, "_resolve_owning_project_root",
                return_value=audit_runner.TARGET_PROJECT_ROOT,
            ),
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], "wl-WL-ABC123-rename-tab"),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(False, "merge-base ... -> no", True),
            ),
            mock.patch.object(
                audit_runner, "_integrate_into_dev",
                return_value=(False, "push failed: rejected"),
            ),
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", pi_mock,
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0},
            ),
        ):
            rc = audit_runner.cmd_issue(
                "WL-ABC123", persist=False, force=True, runner=runner,
            )

        assert rc == 1
        out = capsys.readouterr().out
        assert "Ready to close: No" in out
        assert "Merge gate" in out
        # Screening must NOT run: zero pi calls on the blocked path.
        pi_mock.assert_not_called()
        # Lifecycle applies the fail-closed transition with the restored
        # needs-producer-review flag.
        updates = [c for c in recorded if "update" in " ".join(c)]
        assert updates, "expected a lifecycle wl update"
        producer_updates = [
            c for c in updates
            if "--needs-producer-review" in c and "yes" in c
        ]
        assert producer_updates, (
            f"blocked gate must flag needs-producer-review, got {updates}"
        )
        open_updates = [
            c for c in updates if "--status" in c and "open" in c
        ]
        assert open_updates, f"blocked gate must demote to open, got {updates}"

    def test_merged_gate_proceeds_and_reports_evidence(self, capsys):
        """AC1: a merged item proceeds through screening and the report
        carries the merge gate evidence (check command + result)."""
        recorded: list[list[str]] = []
        runner = _wl_runner(recorded)
        pass_batch = {
            "extracted_text": json.dumps([
                {"index": 0, "verdict": "met", "evidence": "src/tab.py:1"},
            ]),
        }
        with (
            mock.patch.object(
                audit_runner, "_resolve_owning_project_root",
                return_value=audit_runner.TARGET_PROJECT_ROOT,
            ),
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], "wl-WL-ABC123-rename-tab"),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(True, ("git merge-base --is-ancestor "
                                      "deadbeef origin/dev -> yes"), True),
            ),
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log",
                return_value=pass_batch,
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0},
            ),
        ):
            rc = audit_runner.cmd_issue(
                "WL-ABC123", persist=False, force=True, runner=runner,
            )

        assert rc == 0
        out = capsys.readouterr().out
        assert "Ready to close: Yes" in out
        assert "## Merge Gate Evidence (Phase 1)" in out
        assert "merge-base --is-ancestor" in out


# ---------------------------------------------------------------------------
# _build_merge_gate_failure_report / lifecycle needs-producer-review
# ---------------------------------------------------------------------------

class TestMergeGateFailureReport:
    """The fail-closed report parses as 'Ready to close: No' and carries the
    integration failure evidence."""

    def test_report_shape(self):
        ctx = _make_ctx(
            work_item={"title": "Rename tab", "id": "WL-ABC123"}
        )
        ctx.merge_gate_blocker = (
            "Merge gate: work item changes are NOT merged into the owning "
            "repo's dev and integration FAILED. Evidence:\npush failed"
        )
        report = audit_runner._build_merge_gate_failure_report(ctx)
        assert "Ready to close: No" in report
        assert "## Merge Gate (Phase 1)" in report
        assert "push failed" in report
        # The verdict JSON payload the persister validates.
        assert '"verdict": "no"' in report


class TestLifecycleMergeGateBlocker:
    """The 'no' verdict with a merge-gate blocker flags needsProducerReview
    (restored) and clears the audit claim (AC3)."""

    def test_lifecycle_flags_producer_review(self):
        ctx = _make_ctx()
        ctx.audit_verdict = "no"
        ctx.audit_completed = True
        ctx.merge_gate_blocker = "integration failed"
        calls: list[list[str]] = []

        def _runner(cmd):
            calls.append(list(cmd))
            cmd_str = " ".join(cmd)
            if "show" in cmd_str and "--json" in cmd_str and "audit-show" not in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "WL-ABC123",
                            "status": "open",
                            "stage": "plan_complete",
                        },
                    }),
                    stderr="",
                )
            if "update" in cmd_str:
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}),
                    stderr="",
                )
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )

        ctx.runner = make_stateful_runner(_runner)
        audit_runner._apply_terminal_lifecycle(ctx)
        update_cmds = [c for c in calls if "update" in " ".join(c)]
        assert any(
            "--needs-producer-review" in c and "yes" in c
            and "Map" not in c
            for c in update_cmds
        ), f"expected the restored --needs-producer-review yes, got {update_cmds}"

# ---------------------------------------------------------------------------
# _audit_base_freshness — stale-audit-base guard (SA-0MT9EK1UU000DT1R)
# ---------------------------------------------------------------------------

class TestAuditBaseFreshness:
    """The guard verifies the local audit base (HEAD) contains the item's
    delivered commits. A stale checkout must never be audited: Phase 1/2
    would run against a tree MISSING the delivered work and report
    misleading 'unmet'/'partial' verdicts (observed on SA-0MSUZAJPC003BS66
    and SA-0MSN2ULOF007JJ35)."""

    def _repo_with_stale_dev(self, tmp_path):
        """Build the incident shape: origin/dev AHEAD of the local HEAD, with
        a delivered commit present only on origin/dev. The feature branch
        (with feature_head) is pushed into origin/dev; local dev is then
        rewound to dev_default so local HEAD lacks the delivered work."""
        _wl, owning, shas = _make_real_repo(tmp_path)
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        run_git(owning, ["push", "-q", "origin", f"{branch}:dev"], check=True)
        run_git(owning, ["checkout", "-q", "dev"], check=True)
        run_git(owning, ["reset", "-q", "--hard", shas["dev_default"]], check=True)
        run_git(owning, ["fetch", "-q", "origin", "dev"], check=True)
        return owning, shas

    def test_fresh_when_local_base_contains_delivered_commits(self, tmp_path):
        """An up-to-date checkout (HEAD contains the delivered commit) is
        fresh and the guard records the per-commit evidence."""
        _wl, owning, shas = _make_real_repo(tmp_path)
        ctx = _ctx_with_runner(owning, "WL-0MSI4TAT70058921")
        fresh, evidence, missing, head = audit_runner._audit_base_freshness(
            ctx, [shas["dev_head"]], "",
        )
        assert fresh is True
        assert missing == []
        assert head == shas["dev_head"]
        assert "audit base contains the delivered commit" in evidence

    def test_stale_when_local_base_lacks_origin_dev_delivered_commit(self, tmp_path):
        """The incident shape: delivered commit on origin/dev but ABSENT from
        the local HEAD -> the audit base is stale."""
        owning, shas = self._repo_with_stale_dev(tmp_path)
        ctx = _ctx_with_runner(owning, "WL-0MSI4TAT70058921")
        fresh, evidence, missing, head = audit_runner._audit_base_freshness(
            ctx, [shas["feature_head"]],
            "wl-WL-0MSI4TAT70058921-rename-tab",
        )
        assert fresh is False
        assert shas["feature_head"] in missing
        assert head == shas["dev_default"]
        assert "origin/dev -> yes" in evidence
        assert "HEAD -> no" in evidence

    def test_missing_commit_not_delivered_is_not_stale(self, tmp_path):
        """A candidate that is NOT on origin/dev (unrelated/context sha) never
        marks the base stale — only delivered commits matter (fail-open)."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        ctx = _ctx_with_runner(owning, "WL-Z")
        fresh, evidence, missing, _head = audit_runner._audit_base_freshness(
            ctx, ["0000000000000000000000000000000000000000"], "",
        )
        assert fresh is True
        assert missing == []
        assert "not part of the delivered state" in evidence

    def test_no_candidates_fail_open(self, tmp_path):
        """No delivered-commit candidates -> nothing to verify -> fresh."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        ctx = _ctx_with_runner(owning, "WL-Z")
        fresh, evidence, missing, _head = audit_runner._audit_base_freshness(
            ctx, [], "",
        )
        assert fresh is True
        assert missing == []
        assert "nothing to verify" in evidence

    def test_pushed_sha_captured_from_integration_is_checked(self, tmp_path):
        """The merge-gate pushed sha (cherry-pick integration creates NEW
        shas) is part of the guard's candidates: a stale base lacking it is
        detected."""
        owning, shas = self._repo_with_stale_dev(tmp_path)
        ctx = _ctx_with_runner(owning, "WL-0MSI4TAT70058921")
        ctx.merge_gate_pushed_sha = shas["feature_head"]
        fresh, _evidence, missing, _head = audit_runner._audit_base_freshness(
            ctx, [], "",
        )
        assert fresh is False
        assert shas["feature_head"] in missing


# ---------------------------------------------------------------------------
# _phase_merge_gate — stale-audit-base guard behaviour (SA-0MT9EK1UU000DT1R)
# ---------------------------------------------------------------------------

class TestPhaseMergeGateStaleBase:
    """The guard aborts the gate (rc=1, merge_gate_stale set) when the local
    audit base lacks the item's delivered work — for BOTH the verified-merged
    and the just-integrated paths. A fresh base proceeds unchanged."""

    def test_merged_but_stale_base_aborts(self):
        ctx = _make_ctx()
        with (
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], "wl-WL-ABC123-x"),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(True, "merge-base ... -> yes", True),
            ),
            mock.patch.object(
                audit_runner, "_audit_base_freshness",
                return_value=(False, "HEAD -> no (STALE)",
                              ["deadbeef"], "abcdef0"),
            ),
        ):
            rc = audit_runner._phase_merge_gate(ctx)
        assert rc == 1
        assert ctx.merge_gate_stale is True
        assert ctx.merge_gate_merged is True
        assert "Audit-base freshness check" in ctx.merge_gate_evidence
        # The stale abort is NOT the (demoting) integration-failure blocker.
        assert ctx.merge_gate_blocker == ""

    def test_integration_success_but_stale_base_aborts(self):
        """After the gate integrates+pushes into origin/dev, a local base
        that still lacks the delivered commit must abort — never audit the
        stale tree."""
        ctx = _make_ctx()
        with (
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], "wl-WL-ABC123-x"),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(False, "merge-base ... -> no", True),
            ),
            mock.patch.object(
                audit_runner, "_integrate_into_dev",
                return_value=(True, "cherry-pick ok\npush ok"),
            ),
            mock.patch.object(
                audit_runner, "_audit_base_freshness",
                return_value=(False, "HEAD -> no (STALE)",
                              ["deadbeef"], "abcdef0"),
            ),
        ):
            rc = audit_runner._phase_merge_gate(ctx)
        assert rc == 1
        assert ctx.merge_gate_stale is True
        assert ctx.merge_gate_merged is True
        assert ctx.merge_gate_blocker == ""

    def test_fresh_base_proceeds_unchanged(self):
        """Regression: a fresh base proceeds with no stale flag and no
        evidence pollution beyond the freshness notes."""
        ctx = _make_ctx()
        with (
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], "wl-WL-ABC123-x"),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(True, "merge-base ... -> yes", True),
            ),
            mock.patch.object(
                audit_runner, "_audit_base_freshness",
                return_value=(True, "HEAD -> yes", [], "deadbeef"),
            ),
        ):
            rc = audit_runner._phase_merge_gate(ctx)
        assert rc is None
        assert ctx.merge_gate_stale is False
        assert ctx.merge_gate_merged is True


# ---------------------------------------------------------------------------
# cmd_issue — stale audit base aborts loudly; lifecycle untouched
# ---------------------------------------------------------------------------

class TestCmdIssueStaleAuditBase:
    """A stale audit base aborts BEFORE Phase 1 screening with a non-zero
    exit; the item lifecycle is NOT demoted (the item is fine — the checkout
    is stale) and no misleading report/verdict is produced."""

    def test_stale_base_aborts_without_demotion_or_screening(self, capsys):
        recorded: list[list[str]] = []
        runner = _wl_runner(recorded)
        pi_mock = mock.MagicMock()

        with (
            mock.patch.object(
                audit_runner, "_resolve_owning_project_root",
                return_value=audit_runner.TARGET_PROJECT_ROOT,
            ),
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], "wl-WL-ABC123-rename-tab"),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(True, "merge-base ... -> yes", True),
            ),
            mock.patch.object(
                audit_runner, "_audit_base_freshness",
                return_value=(False, "HEAD -> no (STALE)",
                              ["deadbeef"], "abcdef0"),
            ),
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", pi_mock,
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0},
            ),
        ):
            rc = audit_runner.cmd_issue(
                "WL-ABC123", persist=False, force=True, runner=runner,
            )

        assert rc == 1
        err = capsys.readouterr().err
        assert "STALE" in err
        assert "pull origin dev" in err
        # Screening must NOT run: zero pi calls on the stale-abort path.
        pi_mock.assert_not_called()
        # Lifecycle restore runs (finally) but never flags producer review —
        # the merge-gate BLOCKER (integration failure) is the only demoter.
        updates = [c for c in recorded if "update" in " ".join(c)]
        assert updates, "expected a lifecycle restore update"
        assert not any(
            "--needs-producer-review" in c and "yes" in c
            for c in updates
        ), f"stale abort must not flag needs-producer-review, got {updates}"

    def test_stale_base_json_mode_payload(self, capsys):
        recorded: list[list[str]] = []
        runner = _wl_runner(recorded)

        with (
            mock.patch.object(
                audit_runner, "_resolve_owning_project_root",
                return_value=audit_runner.TARGET_PROJECT_ROOT,
            ),
            mock.patch.object(
                audit_runner, "_resolve_item_integration_evidence",
                return_value=(["deadbeef"], "wl-WL-ABC123-rename-tab"),
            ),
            mock.patch.object(
                audit_runner, "_verify_merged_in_dev",
                return_value=(True, "merge-base ... -> yes", True),
            ),
            mock.patch.object(
                audit_runner, "_audit_base_freshness",
                return_value=(False, "HEAD -> no (STALE)",
                              ["deadbeef"], "abcdef0"),
            ),
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", mock.MagicMock(),
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0},
            ),
        ):
            rc = audit_runner.cmd_issue(
                "WL-ABC123", persist=False, force=True, runner=runner,
                json_mode=True,
            )

        assert rc == 1
        out = capsys.readouterr().out
        payload = json.loads(out)
        assert "stale_audit_base" in payload
        assert payload["stale_audit_base"]["merged"] is True
        assert "remediation" in payload["stale_audit_base"]


# ---------------------------------------------------------------------------
# Comment-referenced evidence + foreign-hex filtering (SA-0MTQAF62U0085BEV)
# ---------------------------------------------------------------------------

class TestCommentReferencedEvidence:
    """The merge gate must consume commit citations that live ONLY in
    top-level comments — `wl show --json` returns `comments` at the payload
    top level, NOT under `workItem` — and must ignore hex tokens that are
    not commit objects in the owning repo (upstream pins, URL fragments).

    Regression: audits failed closed because comment-referenced commits were
    never discovered and a foreign hex in prose was treated as a
    cherry-pick candidate (`fatal: bad object`).
    """

    FOREIGN_SHA = "9b0f500f11f345ae106f727a8347f123bfa7fd9b"

    def test_bind_fetched_item_binds_top_level_comments(self):
        """`wl show --children --json` payload: comments at TOP level, not
        under workItem (AC1/AC4)."""
        ctx = _make_ctx()
        audit_runner._bind_fetched_item(ctx, {
            "workItem": {"id": "WL-ABC123", "description": "no shas here"},
            "comments": [{"comment": "pushed c661f3c5aabb onto dev"}],
            "children": [],
        })
        assert ctx.description == "no shas here"
        assert ctx.comments == [{"comment": "pushed c661f3c5aabb onto dev"}]

    def test_comment_only_citation_resolved_from_ctx_comments(self):
        """A commit cited only in top-level comments (no branch, no
        description hex) is resolved (AC1)."""
        ctx = _make_ctx(
            comments=[{"comment": "real fix landed as c661f3c5aabb"}],
        )
        commits, branch = audit_runner._resolve_item_integration_evidence(ctx)
        assert "c661f3c5aabb" in commits
        assert branch == ""

    def test_foreign_hex_filtered_but_real_commit_kept(self, tmp_path):
        """A foreign 40-hex (upstream pin) is NOT an object in the owning
        repo and is dropped; the real comment-referenced commit survives
        (AC2)."""
        _wl, owning, shas = _make_real_repo(tmp_path, feature_branch=False)
        real = shas["dev_head"]
        ctx = _ctx_with_runner(owning, "WL-0MSI4TAT70058921")
        ctx.comments = [{
            "comment": (
                f"pinned upstream ref {self.FOREIGN_SHA}, our fix {real}"
            )
        }]
        commits, _branch = audit_runner._resolve_item_integration_evidence(ctx)
        assert real in commits
        assert self.FOREIGN_SHA not in commits

    def test_comment_only_citation_verifies_merged_in_dev(self, tmp_path):
        """AC1 end-to-end at the evidence level: the comment-only commit is
        resolved and verified as an ancestor of origin/dev (no branch)."""
        _wl, owning, shas = _make_real_repo(tmp_path, feature_branch=False)
        ctx = _ctx_with_runner(owning, "WL-0MSI4TAT70058921")
        ctx.comments = [{"comment": f"landed as {shas['dev_head']}"}]
        commits, branch = audit_runner._resolve_item_integration_evidence(ctx)
        merged, evidence, baseline = audit_runner._verify_merged_in_dev(
            ctx, commits, branch
        )
        assert merged is True
        assert baseline is True
        assert "-> yes" in evidence

    def test_description_referenced_commits_still_resolved(self):
        """AC3 regression: description-referenced commits keep resolving;
        the mock runner asserts every candidate exists."""
        ctx = _make_ctx(
            description="Implemented in commit 4f1f0452abc",
        )
        commits, branch = audit_runner._resolve_item_integration_evidence(ctx)
        assert "4f1f0452abc" in commits
        assert branch == ""


# ---------------------------------------------------------------------------
# Hermetic sandbox invariant (SA-0MUG0WFP8008WN63 — parent AC1)
# ---------------------------------------------------------------------------


class TestRealRepoHelpersAreHermetic:
    """Every real-git fixture helper in this module must be sandbox-hermetic.

    Regression guard for parent AC1: a leaked repository-overriding
    environment variable (``GIT_DIR``) must not redirect the repo factory
    away from its ``tmp_path`` sandbox, and the created repository must
    resolve inside ``tmp_path``.
    """

    def test_leaked_git_dir_cannot_redirect_make_real_repo(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        victim = init_repo(tmp_path / "victim")
        (victim / "real.txt").write_text("real", encoding="utf-8")
        commit_all(victim, "victim base")
        before = run_git(
            victim, ["rev-list", "--all", "--count"], check=True
        ).stdout.strip()

        monkeypatch.setenv("GIT_DIR", str(victim / ".git"))
        try:
            _wl, owning, _shas = _make_real_repo(tmp_path / "made")
        finally:
            monkeypatch.delenv("GIT_DIR", raising=False)

        # The leaked GIT_DIR must not have touched the victim repository.
        assert run_git(
            victim, ["rev-list", "--all", "--count"], check=True
        ).stdout.strip() == before
        # ...and the fixture repository must resolve inside the tmp_path sandbox.
        toplevel = run_git(
            owning, ["rev-parse", "--show-toplevel"], check=True
        ).stdout.strip()
        assert Path(toplevel).resolve() == owning.resolve()


# ---------------------------------------------------------------------------
# _has_build_script — conditional build detection (AC1/AC2/AC4)
# ---------------------------------------------------------------------------


class TestHasBuildScript:
    """Verify _has_build_script correctly detects build scripts in
    package.json (AC1/AC4 — consistent with implement skill pattern)."""

    def test_no_package_json_returns_false(self, tmp_path: Path) -> None:
        assert audit_runner._has_build_script(str(tmp_path)) is False

    def test_empty_package_json_returns_false(self, tmp_path: Path) -> None:
        (tmp_path / "package.json").write_text("{}", encoding="utf-8")
        assert audit_runner._has_build_script(str(tmp_path)) is False

    def test_package_json_with_no_scripts_returns_false(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "package.json").write_text(
            json.dumps({"name": "test"}), encoding="utf-8"
        )
        assert audit_runner._has_build_script(str(tmp_path)) is False

    def test_package_json_with_scripts_but_no_build_returns_false(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "package.json").write_text(
            json.dumps({"scripts": {"lint": "eslint ."}}), encoding="utf-8"
        )
        assert audit_runner._has_build_script(str(tmp_path)) is False

    def test_package_json_with_build_script_returns_true(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "package.json").write_text(
            json.dumps({"scripts": {"build": "tsc"}}), encoding="utf-8"
        )
        assert audit_runner._has_build_script(str(tmp_path)) is True

    def test_malformed_package_json_returns_false(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "package.json").write_text("{not json", encoding="utf-8")
        assert audit_runner._has_build_script(str(tmp_path)) is False

    def test_scripts_not_a_dict_returns_false(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "package.json").write_text(
            json.dumps({"scripts": "not-a-dict"}), encoding="utf-8"
        )
        assert audit_runner._has_build_script(str(tmp_path)) is False

    def test_empty_build_script_returns_false(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "package.json").write_text(
            json.dumps({"scripts": {"build": ""}}), encoding="utf-8"
        )
        assert audit_runner._has_build_script(str(tmp_path)) is False


# ---------------------------------------------------------------------------
# _integrate_into_dev — no-build-script case (AC1/AC2)
# ---------------------------------------------------------------------------


class TestIntegrateNoBuildScript:
    """Docs-only repos pass Phase 1: build step skipped, integration
    succeeds (AC1); repos with a build script still run it (AC2)."""

    @staticmethod
    def _recording_runner(cwd: Path):
        """Real-git runner that records every command it executes."""
        calls: list[list[str]] = []
        git_run = _git_runner(cwd)

        def _run(cmd):
            calls.append([str(c) for c in cmd])
            return git_run(cmd)

        return calls, _run

    @staticmethod
    def _add_package_json_to_dev(owning: Path, content: dict) -> None:
        """Commit *content* as package.json on dev and push it."""
        (owning / "package.json").write_text(
            json.dumps(content), encoding="utf-8"
        )
        run_git(owning, ["add", "package.json"], check=True)
        run_git(owning, ["commit", "-m", "add package.json"], check=True)
        run_git(owning, ["push", "origin", "dev"], check=True)

    def test_no_package_json_skips_build_and_integrates(self, tmp_path):
        """No package.json at all → build skipped, integration succeeds
        (AC1: docs-only repos pass Phase 1)."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        calls, runner = self._recording_runner(owning)
        ctx = _make_ctx(owning_root=str(owning), runner=runner)
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        with mock.patch(
            "test.scripts.run_tests.run_suite",
            return_value={"success": True, "returncode": 0},
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        assert ok is True
        assert "No build script" in evidence
        assert not any("npm run build" in " ".join(c) for c in calls)

    def test_package_json_without_build_script_skips_build(self, tmp_path):
        """package.json present but no scripts.build → build skipped and
        integration succeeds (AC1: Python-only / docs-only repos)."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        self._add_package_json_to_dev(owning, {"scripts": {"lint": "flake8 ."}})
        calls, runner = self._recording_runner(owning)
        ctx = _make_ctx(owning_root=str(owning), runner=runner)
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        with mock.patch(
            "test.scripts.run_tests.run_suite",
            return_value={"success": True, "returncode": 0},
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        assert ok is True
        assert "No build script" in evidence
        assert not any("npm run build" in " ".join(c) for c in calls)

    def test_present_build_script_runs_and_passes(self, tmp_path):
        """package.json WITH a build script → build runs (AC2, AC4).

        The script is ``true`` so the build exits 0: this proves the build
        step is *invoked* (not skipped) when a build script exists, while
        keeping the integration green."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        self._add_package_json_to_dev(owning, {"scripts": {"build": "true"}})
        calls, runner = self._recording_runner(owning)
        ctx = _make_ctx(owning_root=str(owning), runner=runner)
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        with mock.patch(
            "test.scripts.run_tests.run_suite",
            return_value={"success": True, "returncode": 0},
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        assert ok is True
        assert "npm run build -> rc=0" in evidence
        assert any("npm run build" in " ".join(c) for c in calls)

    def test_failing_build_script_blocks_integration(self, tmp_path):
        """package.json WITH a failing build script → build fails and the
        merge gate blocks (AC2: build repos still fail on error)."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        self._add_package_json_to_dev(owning, {"scripts": {"build": "false"}})
        calls, runner = self._recording_runner(owning)
        ctx = _make_ctx(owning_root=str(owning), runner=runner)
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        assert ok is False
        assert "Integration failed: build failed" in evidence
        assert any("npm run build" in " ".join(c) for c in calls)


# ---------------------------------------------------------------------------
# _integrate_into_dev — integration-worktree submodule population
# (SA-0MW7Z6WRO00242Z3)
# ---------------------------------------------------------------------------


def _make_submodule_repo(tmp_path: Path, *,
                         build_requires_submodule: bool = True,
                         issue_id: str = "WL-0MSI4TAT70058921",
                         ) -> tuple[Path, str]:
    """Owning repo whose ``dev`` tracks a local-path submodule.

    Layout (all under *tmp_path*, hermetically isolated)::

        submodule-src/        local-path submodule source (``core.py``)
        projects/ctxhub/      owning repo; ``dev`` tracks ``core/`` gitlink
        origin.git/           bare remote "origin" with ``dev`` pushed

    ``dev`` carries a ``package.json`` whose build script only succeeds when
    the tracked submodule is populated (``test -f core/core.py``), so a fresh
    ``git worktree add`` with an empty ``core/`` makes the build fail exactly
    as in the 2026-11-08 tce-the-rising incident. With
    *build_requires_submodule* false the build script is ``true``.

    Returns ``(owning_root, feature_branch)``; the branch holds one unmerged
    commit ready for ``_integrate_into_dev``.
    """
    sub_src = init_repo(tmp_path / "submodule-src", sandbox_root=tmp_path)
    (sub_src / "core.py").write_text(
        "# submodule core\nVALUE = 1\n", encoding="utf-8"
    )
    commit_all(sub_src, "submodule: initial core")

    owning = tmp_path / "projects" / "ctxhub"
    (owning / "src").mkdir(parents=True)
    (owning / "src" / "main.py").write_text("print('dev1')\n", encoding="utf-8")
    (owning / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    (owning / ".worklog").mkdir(parents=True, exist_ok=True)

    origin = tmp_path / "origin.git"
    init_bare_remote(origin, sandbox_root=tmp_path)
    init_repo(owning, sandbox_root=tmp_path)
    run_git(owning, ["remote", "add", "origin", str(origin)], check=True)

    # Track the local-path submodule. ``protocol.file.allow=always`` mirrors
    # the production helper: git >= 2.38 blocks the ``file`` transport by
    # default, which would break every local-path submodule fixture.
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "submodule", "add",
         str(sub_src), "core"],
        cwd=str(owning), check=True, capture_output=True, text=True,
        env=fixture_git_env(),
    )
    build = "test -f core/core.py" if build_requires_submodule else "true"
    (owning / "package.json").write_text(
        json.dumps({"name": "ctxhub", "scripts": {"build": build}}),
        encoding="utf-8",
    )
    commit_all(owning, "dev: track submodule + build script")
    run_git(owning, ["push", "origin", "dev"], check=True)

    branch = f"wl-{issue_id}-add-tab"
    run_git(owning, ["checkout", "-b", branch], check=True)
    (owning / "src" / "tab.py").write_text(
        "tab = 'Worklog'\n", encoding="utf-8"
    )
    commit_all(owning, "rename podcast tab to Worklog")
    run_git(owning, ["checkout", "dev"], check=True)
    return owning, branch


_GREEN_SUITE = {"success": True, "returncode": 0}


class TestIntegrateInitialisesSubmodules:
    """The merge-gate integration worktree populates tracked submodules before
    the build (SA-0MW7Z6WRO00242Z3).

    A ``git worktree add`` never populates a tracked gitlink, so a repo that
    vendors a submodule builds against an empty directory and reports a
    false-negative build failure. These tests exercise the real
    ``_integrate_into_dev`` against an offline, local-path submodule fixture.
    """

    def test_integration_worktree_populates_submodule_before_build(
        self, tmp_path: Path,
    ) -> None:
        """AC1/AC2 regression: the build (``test -f core/core.py``) only
        succeeds when the integration worktree's submodule is populated.

        Red before the fix (empty ``core/`` → build exits non-zero →
        integration blocked) and green after it.
        """
        owning, branch = _make_submodule_repo(tmp_path)
        ctx = _make_ctx(
            owning_root=str(owning), runner=_git_runner(owning),
        )
        with mock.patch(
            "test.scripts.run_tests.run_suite",
            return_value=_GREEN_SUITE,
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        assert ok is True, evidence
        assert "submodules initialised in integration worktree" in evidence
        # The build ran and passed only because core/core.py was populated.
        assert "npm run build -> rc=0" in evidence

    def test_no_submodule_repo_is_unaffected(self, tmp_path: Path) -> None:
        """AC3 fail-open: a repo without ``.gitmodules`` is unaffected — the
        integration worktree still initialises (a no-op) and integrates."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        ctx = _make_ctx(owning_root=str(owning), runner=_git_runner(owning))
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        with mock.patch(
            "test.scripts.run_tests.run_suite",
            return_value=_GREEN_SUITE,
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        assert ok is True, evidence
        assert "submodules initialised in integration worktree" in evidence
        assert "No build script" in evidence

    def test_submodule_init_failure_is_fail_open(self, tmp_path: Path) -> None:
        """AC3 fail-open: a failed submodule init logs a warning but never
        aborts the audit — integration still succeeds."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        ctx = _make_ctx(owning_root=str(owning), runner=_git_runner(owning))
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        with (
            mock.patch.object(
                audit_runner, "_ensure_worktree_submodules",
                return_value=False,
            ),
            mock.patch(
                "test.scripts.run_tests.run_suite",
                return_value=_GREEN_SUITE,
            ),
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        assert ok is True, evidence
        assert "submodule initialisation skipped/failed (best-effort)" in evidence


class TestEnsureWorktreeSubmodules:
    """Unit behaviour of the shared submodule-population helper."""

    def test_no_gitmodules_returns_true(self, tmp_path: Path) -> None:
        """No ``.gitmodules`` → no-op, and the helper reports success."""
        assert audit_runner._ensure_worktree_submodules(tmp_path) is True

    def test_submodule_init_failure_returns_false(
        self, tmp_path: Path,
    ) -> None:
        """A non-zero ``git submodule update`` result returns ``False``
        (never raises) so the caller stays fail-open."""
        (tmp_path / ".gitmodules").write_text(
            '[submodule "vendored"]\n\tpath = vendored\n'
            "\turl = /nonexistent/submodule\n",
            encoding="utf-8",
        )
        failed = SimpleNamespace(returncode=1, stdout="", stderr="")
        with mock.patch.object(
            audit_runner.subprocess, "run", return_value=failed,
        ):
            assert audit_runner._ensure_worktree_submodules(tmp_path) is False

    def test_submodule_init_success_returns_true(
        self, tmp_path: Path,
    ) -> None:
        """A zero ``git submodule update`` result returns ``True``."""
        (tmp_path / ".gitmodules").write_text(
            '[submodule "vendored"]\n\tpath = vendored\n'
            "\turl = /nonexistent/submodule\n",
            encoding="utf-8",
        )
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(
            audit_runner.subprocess, "run", return_value=ok,
        ):
            assert audit_runner._ensure_worktree_submodules(tmp_path) is True


class TestIntegrationWorktreeSubmoduleNodeModules:
    """RISE-0MX5MG7A7007FILH: the merge-gate worktree gets the same submodule
    ``node_modules`` links as the execution worktree, from the owning repo."""

    def test_integration_worktree_links_submodule_node_modules(
        self, tmp_path: Path,
    ) -> None:
        _wl, owning, _shas = _make_real_repo(tmp_path)
        ctx = _make_ctx(owning_root=str(owning), runner=_git_runner(owning))
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        calls: list[tuple[Path, Path]] = []

        def fake_link(worktree_path: Path, host_root: Path) -> list[str]:
            calls.append((worktree_path, host_root))
            return [
                "submodule node_modules symlinked into worktree: core/node_modules"
            ]

        with (
            mock.patch.object(
                audit_runner, "_link_submodule_node_modules",
                side_effect=fake_link,
            ),
            mock.patch(
                "test.scripts.run_tests.run_suite",
                return_value=_GREEN_SUITE,
            ),
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)

        assert ok is True, evidence
        assert calls, evidence
        worktree_path, host_root = calls[0]
        assert worktree_path == owning / ".worklog" / "worktrees" / (
            f"audit-merge-{ctx.issue_id}"
        )
        assert host_root == owning
        assert "submodule node_modules symlinked into worktree" in evidence


class TestProvisionWorktreeDependencies:
    """SA-0MWQZGZ83001RSO6: audit worktrees get the root *and* vendored
    ``node_modules`` trees, so a vendored-package suite resolves the same
    dependency graph as the populated checkout."""

    def test_vendored_node_modules_is_symlinked(self, tmp_path: Path) -> None:
        host = tmp_path / "host"
        (host / "node_modules").mkdir(parents=True)
        vendored = host / ".pi" / "packages" / "pkg-a" / "node_modules"
        vendored.mkdir(parents=True)
        worktree = tmp_path / "worktree"
        (worktree / ".pi" / "packages" / "pkg-a").mkdir(parents=True)

        evidence = audit_runner._provision_worktree_dependencies(
            worktree, host,
        )

        link = worktree / ".pi" / "packages" / "pkg-a" / "node_modules"
        assert link.is_symlink()
        assert link.resolve() == vendored.resolve()
        assert any("node_modules symlinked" in line for line in evidence)
        assert any("vendored node_modules" in line for line in evidence)

    def test_root_node_modules_is_still_symlinked(self, tmp_path: Path) -> None:
        host = tmp_path / "host"
        (host / "node_modules").mkdir(parents=True)
        (host / "node_modules" / "marker").write_text("x\n")
        worktree = tmp_path / "worktree"
        worktree.mkdir()

        evidence = audit_runner._provision_worktree_dependencies(
            worktree, host,
        )

        assert (worktree / "node_modules" / "marker").exists()
        assert any("node_modules symlinked" in line for line in evidence)

    def test_is_idempotent(self, tmp_path: Path) -> None:
        host = tmp_path / "host"
        (host / "node_modules").mkdir(parents=True)
        (host / ".pi" / "packages" / "pkg-a" / "node_modules").mkdir(
            parents=True
        )
        worktree = tmp_path / "worktree"
        (worktree / ".pi" / "packages" / "pkg-a").mkdir(parents=True)

        audit_runner._provision_worktree_dependencies(worktree, host)
        # A second call must not fail on the already-present links.
        evidence = audit_runner._provision_worktree_dependencies(worktree, host)
        assert (worktree / "node_modules").is_symlink()
        assert (
            worktree / ".pi" / "packages" / "pkg-a" / "node_modules"
        ).is_symlink()
        assert not any("vendored node_modules" in line for line in evidence)


# ---------------------------------------------------------------------------
# _integrate_into_dev — declaration-driven materialisation of expected-dirty
# paths (SA-0MX4LVB230070OVN — test-first child of epic SA-0MX4KM3UH009QG5N)
#
# The integration worktree carries the audited commit's ``ignoreDirtyPaths``
# declaration (it is checked out of ``origin/dev``), so the shared helper
# ``shared.worktree_deps.materialise_expected_dirty_paths`` must materialise
# the declared bootstrap paths from the owning repo at the same ordering
# point as the execution worktree — after submodule initialisation, before
# the root ``node_modules`` symlink — appending every evidence line to the
# merge-gate ``evidence`` list (epic AC7, parent AC3 fail-open).
#
# The wiring sibling SA-0MX4LVKHZ007EPNW added the call to
# ``_integrate_into_dev``; these tests were introduced as
# ``xfail(strict=True)`` tracer bullets and are now live (markers removed).
# The execution-worktree counterpart lives in
# ``test_audit_runner_execution_worktree_host.py`` (wiring sibling
# SA-0MX4LVFSZ000G2B9).
#
# The integration worktree is removed in the function's ``finally`` block, so
# these tests extend the module's ``evidence`` assertions: the helper's
# evidence lines are generated from real filesystem operations during the
# run, so each asserted line proves the materialiser ran at that point.
# ---------------------------------------------------------------------------

def _commit_declaration_to_dev(owning: Path, paths: list[str]) -> None:
    """Commit the ``ignoreDirtyPaths`` declaration to ``dev`` and push it.

    The integration worktree is checked out of ``origin/dev``, so the
    declaration must live on dev — exactly as the audited commit carries it
    (the shared helper reads the declaration from the worktree being
    prepared, never the host).
    """
    directory = owning / ".pi" / "skills_extensions" / "implement"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "extension.json").write_text(
        json.dumps({"ignoreDirtyPaths": paths}), encoding="utf-8",
    )
    run_git(
        owning,
        ["add", ".pi/skills_extensions/implement/extension.json"],
        check=True,
    )
    run_git(owning, ["commit", "-m", "dev: declare expected-dirty paths"],
            check=True)
    run_git(owning, ["push", "origin", "dev"], check=True)


class TestIntegrateMaterialisesDeclaredPaths:
    """The merge-gate integration worktree materialises the audited commit's
    declared ``ignoreDirtyPaths`` from the owning repo (epic AC7; parent AC3
    fail-open)."""

    def test_integration_worktree_materialises_declared_paths(
        self, tmp_path: Path,
    ) -> None:
        """AC1/AC2: the declared path is materialised at the same ordering
        point as the execution worktree and its evidence line is appended to
        the merge-gate ``evidence`` list."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        _commit_declaration_to_dev(owning, [".llm-wiki"])
        # Host-side sources (untracked working-tree state is fine — the
        # helper only needs the host directories to exist).
        (owning / ".llm-wiki").mkdir()
        (owning / ".llm-wiki" / "page.md").write_text("wiki\n")
        (owning / "node_modules").mkdir()
        (owning / "node_modules" / "marker").write_text("x\n")
        ctx = _make_ctx(owning_root=str(owning), runner=_git_runner(owning))
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        with mock.patch(
            "test.scripts.run_tests.run_suite",
            return_value=_GREEN_SUITE,
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        assert ok is True, evidence
        lines = evidence.splitlines()
        # Assert membership first so the pre-wiring failure is a clean
        # assertion (red for the right reason).
        assert "submodules initialised in integration worktree" in lines
        assert "declared path linked: .llm-wiki" in lines, lines
        assert "node_modules symlinked into worktree" in lines, lines
        idx_submodules = lines.index(
            "submodules initialised in integration worktree"
        )
        idx_linked = lines.index("declared path linked: .llm-wiki")
        idx_root_node_modules = lines.index(
            "node_modules symlinked into worktree"
        )
        assert idx_submodules < idx_linked < idx_root_node_modules, (
            f"expected submodule init < materialisation < root "
            f"node_modules symlink, got {lines}"
        )

    def test_missing_host_source_is_fail_open(self, tmp_path: Path) -> None:
        """AC3 (parent AC3): a declared path absent from the host is skipped
        with evidence and never aborts the merge."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        _commit_declaration_to_dev(owning, [".llm-wiki"])
        # Deliberately NO ``.llm-wiki`` in the owning (host) working tree.
        ctx = _make_ctx(owning_root=str(owning), runner=_git_runner(owning))
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        with mock.patch(
            "test.scripts.run_tests.run_suite",
            return_value=_GREEN_SUITE,
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        assert ok is True, evidence
        assert "declared path skipped: .llm-wiki (absent in host)" in evidence

    def test_repo_without_declaration_still_integrates(
        self, tmp_path: Path,
    ) -> None:
        """AC3: a repo without the declaration is a no-op that still surfaces
        the helper's ``nothing to materialise`` evidence line."""
        from shared.worktree_deps import NO_DECLARATION_EVIDENCE

        _wl, owning, _shas = _make_real_repo(tmp_path)
        ctx = _make_ctx(owning_root=str(owning), runner=_git_runner(owning))
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        with mock.patch(
            "test.scripts.run_tests.run_suite",
            return_value=_GREEN_SUITE,
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        assert ok is True, evidence
        assert NO_DECLARATION_EVIDENCE in evidence, evidence

    def test_helper_failure_never_aborts_the_merge(self, tmp_path: Path) -> None:
        """AC4: a materialisation failure records evidence and never aborts
        the merge-gate integration."""
        _wl, owning, _shas = _make_real_repo(tmp_path)
        ctx = _make_ctx(owning_root=str(owning), runner=_git_runner(owning))
        branch = "wl-WL-0MSI4TAT70058921-rename-tab"
        worktree_path = (
            owning / ".worklog" / "worktrees"
            / f"audit-merge-{ctx.issue_id}"
        )
        with (
            mock.patch.object(
                audit_runner, "materialise_expected_dirty_paths",
                side_effect=RuntimeError("symlink refused"),
            ) as helper,
            mock.patch(
                "test.scripts.run_tests.run_suite",
                return_value=_GREEN_SUITE,
            ),
        ):
            ok, evidence = audit_runner._integrate_into_dev(ctx, [], branch)
        helper.assert_called_once_with(worktree_path, owning)
        assert ok is True, evidence
        assert "symlink refused" in evidence
