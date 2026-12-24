"""Pre-F3 scope short-circuit in ``_phase_gate`` (WL-0MXMR0YMH0051QMK).

Parent: WL-0MXMGG527008Y8GI (AC3 — "The freshness decision precedes suite
execution; no stale reprint"). Sibling slices of the same plan:

* WL-0MXMR0W88007BG61 — the ``## Audit Scope`` fixture and the recorded-scope
  predicate (:func:`_extract_recorded_audit_scope` / :func:`_same_audit_scope`).
* WL-0MXMR0X9S002BMLC — the scope component inside ``_check_audit_freshness``
  (``current_scope`` / ``stale_reason_out``).
* **This slice** — take the scope decision **before** the green-run/F3 suite
  resolution, so a corrected re-audit (``--code-root B`` over a report recorded
  at A) re-screens inside the same invocation instead of paying ~90 minutes of
  suite evidence that a stale-verdict reprint then discards.

Every fixture is offline and hermetic (``skill/shared/git_sandbox.py``): no live
``wl``, no model call and no suite execution. Assertions exercise the production
code paths (``_stored_audit_scope_precheck`` and ``_phase_gate``) — the ordering
is proved by the mocked suite hook, never by re-implementing the gate here.

Scope boundary (documented, deliberate): the ordering pre-check resolves the
scope only when the run carries an **explicit** code root
(``--code-root`` / ``AUDIT_CODE_ROOT``) — the scope-correction scenario the
parent reports. A run with no explicit code root keeps the pre-existing
item-data-only freshness meaning at the gate (the cross-repo default-scope
work is WL-0MXMGGFT900783BE).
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

import pytest
from audit.scripts import audit_runner
from audit.tests.wl_helpers import (
    audit_content_fingerprint_prefix,
    stateful_wl_side_effect,
)
from shared.git_sandbox import commit_all, fixture_git_env, init_repo

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

_ITEM_ID = "TEST-1"
_ITEM_TITLE = "Pre-F3 scope short-circuit"
_ITEM_DESC = (
    "## Acceptance Criteria\n- AC1: re-screen at the corrected code root\n\n"
    "## Key Files\n- src/feature.py"
)

#: A unique marker embedded in the stored report so a reprint is observable.
_REPORT_SENTINEL = "STORED-A-SCOPED-REPORT-SENTINEL"


def _git_runner(cwd: Path):
    """Real-git runner executing every command inside *cwd*, hermetically."""

    def _run(cmd):
        proc = subprocess.run(
            list(cmd), cwd=str(cwd), check=False, text=True,
            capture_output=True, env=fixture_git_env(),
        )
        return SimpleNamespace(
            returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr,
        )

    return _run


def _scope_block(top_level: str | None) -> str:
    """Render the ``## Audit Scope`` block a real persisted report carries.

    ``None`` renders an empty block — a legacy report that records no scope.
    """
    if top_level is None:
        return ""
    return (
        "\n## Audit Scope\n\n"
        f"Code root: {top_level}\n"
        f"Worklog root: {top_level}\n"
        f"Actually read root: {top_level}\n"
        f"Git top-level: {top_level}\n"
        "Source listing: <empty>\n"
    )


def _stored_report(recorded_scope: str | None, *, fingerprint: str | None = None,
                   verdict: str = "No") -> str:
    """A stored parent report with its content fingerprint and recorded scope."""
    lines = [f"Ready to close: {verdict}", "", _REPORT_SENTINEL]
    if fingerprint:
        lines.extend(["", f"{audit_content_fingerprint_prefix(2)}{fingerprint}"])
    block = _scope_block(recorded_scope)
    return ("\n".join(lines) + block) if block else "\n".join(lines)


def _audit_payload(raw_output: str | None) -> dict:
    return {
        "success": True,
        "audit": (None if raw_output is None else {
            "auditedAt": "2026-12-14T00:00:00.000Z",
            "rawOutput": raw_output,
        }),
    }


@pytest.fixture()
def repos(tmp_path):
    """Two independent git repositories: scope A (worklog owner) and scope B."""
    scope_a = init_repo(tmp_path / "repo-a", sandbox_root=tmp_path)
    scope_b = init_repo(tmp_path / "repo-b", sandbox_root=tmp_path)
    for repo, marker in ((scope_a, "a"), (scope_b, "b")):
        (repo / "file.txt").write_text(f"{marker}\n")
        # The item's Key File must exist in the audited repository so the
        # Phase-2 FILE SCOPE manifest validation passes (it is what proves the
        # resolved scope contains the work item's own files).
        (repo / "src").mkdir()
        (repo / "src" / "feature.py").write_text(f"# {marker}\n")
        commit_all(repo, f"initial {marker}")
    return scope_a, scope_b


def _ctx(owning_root: Path, *, force: bool = False) -> audit_runner._AuditContext:
    """Minimal ``_AuditContext`` whose real-git runner targets *owning_root*."""
    ctx = audit_runner._AuditContext(
        issue_id=_ITEM_ID, persist=False, timeout=None, parent_timeout=None,
        pi_bin="pi", model=None, model_source="local",
        runner=_git_runner(owning_root), json_mode=False, debug_log=None,
        force=force, worklog_dir=None, batch_phase2=False, green_run=None,
        audit_children=False, max_child_audits=None, run_tests=False,
        owning_root=str(owning_root), description=_ITEM_DESC, work_item={},
    )
    ctx.per_audit_project_root = str(owning_root)
    return ctx


def _run_wl_for(stored_report: str | None):
    """``_run_wl`` double: the stored audit plus a plain work-item ``show``."""
    def _run_wl(runner, cmd, worklog_dir=None):
        joined = " ".join(str(c) for c in cmd)
        if "audit-show" in joined:
            return _audit_payload(stored_report)
        if "--children" in joined:
            return {"success": True, "workItem": {
                "id": _ITEM_ID, "title": _ITEM_TITLE,
                "description": _ITEM_DESC, "status": "open", "stage": "",
            }, "children": []}
        return {"success": True, "workItem": {
            "id": _ITEM_ID, "title": _ITEM_TITLE,
            "description": _ITEM_DESC, "status": "open", "stage": "",
            "updatedAt": "2026-12-14T00:00:00.000Z",
        }}
    return _run_wl


# ---------------------------------------------------------------------------
# The read-only pre-check predicate
# ---------------------------------------------------------------------------


class TestStoredAuditScopePrecheck:
    """``_stored_audit_scope_precheck`` is read-only and reuses the slice-1
    reason wording verbatim, so the diagnostic and the freshness gate can
    never drift apart."""

    def _precheck(self, payload, current_scope: Path, *, error: bool = False):
        with mock.patch.object(
            audit_runner, "_run_wl",
            **({"side_effect": RuntimeError("boom")} if error
               else {"return_value": payload}),
        ) as spy:
            reason = audit_runner._stored_audit_scope_precheck(
                _git_runner(current_scope), _ITEM_ID, current_scope,
            )
        return reason, spy.call_count

    def test_matching_scope_has_no_reason(self, repos):
        scope_a, _scope_b = repos
        reason, _calls = self._precheck(
            _audit_payload(_stored_report(str(scope_a))), scope_a,
        )
        assert reason is None

    def test_mismatch_names_both_repositories(self, repos):
        scope_a, scope_b = repos
        reason, _calls = self._precheck(
            _audit_payload(_stored_report(str(scope_a))), scope_b,
        )
        assert reason is not None
        assert reason.startswith(audit_runner.AUDIT_SCOPE_CHANGED_PREFIX)
        assert str(scope_a) in reason
        assert str(scope_b) in reason

    def test_unrecorded_scope_reports_the_not_recorded_reason(self, repos):
        _scope_a, scope_b = repos
        reason, _calls = self._precheck(
            _audit_payload(_stored_report(None)), scope_b,
        )
        assert reason == audit_runner.AUDIT_SCOPE_NOT_RECORDED_REASON

    def test_no_stored_audit_has_no_reason(self, repos):
        _scope_a, scope_b = repos
        reason, _calls = self._precheck(_audit_payload(None), scope_b)
        assert reason is None

    def test_lookup_failure_falls_through_without_a_reason(self, repos):
        """A ``wl`` failure must never fabricate staleness — the freshness
        gate keeps its own (equally read-only) verdict."""
        _scope_a, scope_b = repos
        reason, _calls = self._precheck(None, scope_b, error=True)
        assert reason is None

    def test_exactly_one_wl_audit_show_call(self, repos):
        scope_a, scope_b = repos
        _reason, calls = self._precheck(
            _audit_payload(_stored_report(str(scope_a))), scope_b,
        )
        assert calls == 1


# ---------------------------------------------------------------------------
# The ordering pre-check inside _phase_gate (AC2 — the suite hook is never
# reached on a scope mismatch)
# ---------------------------------------------------------------------------


class TestPhaseGateScopeShortCircuit:
    """``_phase_gate`` takes the scope decision BEFORE the green-run/F3
    resolution: on a mismatch neither the automatic green-run query nor the
    F3 suite execution is invoked, and no stale report is reprinted."""

    def _gate(self, ctx, stored_report, *, code_root: Path | None,
              fresh_report: str | None = None):
        """Run ``_phase_gate`` with the model/suite surfaces mocked.

        Returns ``(return_value, auto_spy, run_tests_spy, freshness_spy)``.
        """
        with (
            mock.patch.object(
                audit_runner, "_verify_launch_context", return_value=None,
            ),
            mock.patch.object(
                audit_runner, "_resolve_owning_project_root",
                return_value=Path(ctx.owning_root),
            ),
            mock.patch.object(
                audit_runner, "TARGET_PROJECT_ROOT", Path(ctx.owning_root),
            ),
            mock.patch.object(audit_runner, "_run_wl",
                              side_effect=_run_wl_for(stored_report)),
            mock.patch.object(
                audit_runner, "_auto_green_run_outcome",
                return_value=(None, None, audit_runner._FULL_SUITE_CACHE_GREEN),
            ) as auto_spy,
            mock.patch.object(audit_runner, "_run_tests_via_test_skill") as run_spy,
            mock.patch.object(
                audit_runner, "_check_audit_freshness", return_value=fresh_report,
            ) as freshness_spy,
        ):
            rc = audit_runner._phase_gate(
                ctx, code_root=str(code_root) if code_root else None,
            )
        return rc, auto_spy, run_spy, freshness_spy

    def test_mismatch_never_reaches_the_suite_resolution(self, repos, capsys):
        """AC2: with the resolved scope already mismatched the automatic
        green-run hook is NEVER invoked — the freshness decision makes no
        test-skill invocation — and the run continues (it re-screens)."""
        scope_a, scope_b = repos
        ctx = _ctx(scope_a)
        rc, auto_spy, run_spy, _fresh = self._gate(
            ctx, _stored_report(str(scope_a)), code_root=scope_b,
        )

        assert rc is None, "a scope mismatch must continue into the pipeline"
        auto_spy.assert_not_called()
        run_spy.assert_not_called()
        out = capsys.readouterr()
        assert "Skipping: audit still fresh" not in out.out

    def test_mismatch_diagnostic_names_both_repositories(self, repos, capsys):
        """AC5: the diagnostic names the stored and the current repository so
        an operator can see why the run re-screened."""
        scope_a, scope_b = repos
        ctx = _ctx(scope_a)
        self._gate(ctx, _stored_report(str(scope_a)), code_root=scope_b)

        err = capsys.readouterr().err
        assert "audit scope changed" in err
        assert str(scope_a) in err
        assert str(scope_b) in err

    def test_unrecorded_scope_also_short_circuits_and_is_explained(
        self, repos, capsys,
    ):
        """AC5/parent AC2: a report that records no scope cannot prove its
        scope — the run short-circuits the suite resolution and says why."""
        scope_a, scope_b = repos
        ctx = _ctx(scope_a)
        rc, auto_spy, run_spy, _fresh = self._gate(
            ctx, _stored_report(None), code_root=scope_b,
        )

        assert rc is None
        auto_spy.assert_not_called()
        run_spy.assert_not_called()
        err = capsys.readouterr().err
        assert audit_runner.AUDIT_SCOPE_NOT_RECORDED_REASON in err
        assert str(scope_b) in err

    def test_matching_scope_keeps_the_existing_path(self, repos):
        """AC3: when the recorded scope matches, the existing path is
        unchanged — the suite hook runs and the freshness gate is handed the
        resolved scope so the content fingerprint decides."""
        _scope_a, scope_b = repos
        ctx = _ctx(scope_b)
        rc, auto_spy, _run_spy, freshness_spy = self._gate(
            ctx, _stored_report(str(scope_b)), code_root=scope_b,
        )

        assert rc is None
        auto_spy.assert_called_once()
        assert freshness_spy.call_args.kwargs["current_scope"] == str(scope_b)

    def test_no_code_root_keeps_the_gate_scope_free(self, repos):
        """Documented boundary: with no explicit code root the gate keeps its
        item-data-only meaning (no ``current_scope``) and the pre-check does
        not fire — WL-0MXMGGFT900783BE owns the cross-repo default scope."""
        scope_a, scope_b = repos
        ctx = _ctx(scope_a)
        rc, auto_spy, _run_spy, freshness_spy = self._gate(
            ctx, _stored_report(str(scope_b)), code_root=None,
        )

        assert rc is None
        auto_spy.assert_called_once()
        assert freshness_spy.call_args.kwargs["current_scope"] is None

    def test_force_bypasses_the_pre_check(self, repos):
        """AC3: ``--force`` is untouched — the pre-check never runs and the
        suite hook keeps its existing behaviour."""
        scope_a, scope_b = repos
        ctx = _ctx(scope_a, force=True)
        rc, auto_spy, _run_spy, freshness_spy = self._gate(
            ctx, _stored_report(str(scope_a)), code_root=scope_b,
        )

        assert rc is None
        auto_spy.assert_called_once()
        assert freshness_spy.call_count == 0, "--force never consults freshness"


# ---------------------------------------------------------------------------
# AC1 — end-to-end: a corrected re-audit re-screens instead of reprinting
# ---------------------------------------------------------------------------


class TestCorrectedReAuditEndToEnd:
    """``cmd_issue`` with ``--code-root B`` over a report recorded at A never
    prints ``Skipping: audit still fresh``, never reprints the stored report
    and reaches the model in the SAME invocation."""

    _TITLE = _ITEM_TITLE
    _DESC = _ITEM_DESC

    def _fingerprint(self) -> str:
        fingerprint = audit_runner._compute_content_fingerprint(
            _git_runner(Path.cwd()), _ITEM_ID,
            work_item={"title": self._TITLE, "description": self._DESC},
            schema=2,
        )
        assert fingerprint is not None
        return fingerprint

    def _make_runner(self, stored_report: str):
        mock_runner = mock.MagicMock()

        def _side_effect(cmd):
            cmd_str = " ".join(str(c) for c in cmd)
            if "rev-parse" in cmd_str:
                return SimpleNamespace(returncode=0, stdout="a" * 40, stderr="")
            if "audit-show" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps(_audit_payload(stored_report)),
                    stderr="",
                )
            if "show" in cmd_str and "--json" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": _ITEM_ID, "title": self._TITLE,
                            "description": self._DESC, "status": "open",
                            "stage": "", "updatedAt": "2026-12-14T00:00:00.000Z",
                        },
                        "children": [],
                    }),
                    stderr="",
                )
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )

        mock_runner.side_effect = stateful_wl_side_effect(_side_effect)
        return mock_runner

    def _issue(self, stored_report: str, code_root: Path):
        captured: list[str] = []
        stderr_lines: list[str] = []
        pi_calls: list[str] = []

        def _capture_print(*args, **kwargs):
            text = " ".join(str(a) for a in args)
            captured.append(text)
            if kwargs.get("file") is sys.stderr:
                stderr_lines.append(text)

        with (
            mock.patch.object(audit_runner, "_resolve_owning_project_root",
                              return_value=code_root),
            mock.patch.object(audit_runner, "TARGET_PROJECT_ROOT", code_root),
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log",
                side_effect=lambda *a, **k: pi_calls.append(a)
                or {"extracted_text": "[]"},
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0},
            ),
            mock.patch.object(
                audit_runner, "_resolve_audited_head", return_value="a" * 40,
            ),
            mock.patch("builtins.print", side_effect=_capture_print),
        ):
            rc = audit_runner.cmd_issue(
                _ITEM_ID, persist=False, force=False,
                runner=self._make_runner(stored_report),
                code_root=str(code_root),
            )
        return rc, captured, stderr_lines, pi_calls

    def test_corrected_code_root_re_screens_without_the_stale_skip(self, repos):
        """AC1: identical item data, stored report recorded at scope A, run at
        code root B — no fresh-skip notice, no reprint, and the model runs."""
        scope_a, scope_b = repos
        stored = _stored_report(
            str(scope_a), fingerprint=self._fingerprint(),
        )
        rc, captured, stderr_lines, pi_calls = self._issue(stored, scope_b)

        stdout = "\n".join(captured)
        assert rc == 0, (
            "cmd_issue failed\n--- stdout ---\n" + stdout
            + "\n--- stderr ---\n" + "\n".join(stderr_lines)
        )
        assert "Skipping: audit still fresh" not in stdout
        assert _REPORT_SENTINEL not in stdout
        assert pi_calls, "a corrected re-audit must re-screen in this invocation"
        assert "audit scope changed" in "\n".join(stderr_lines)

    def test_matching_code_root_still_short_circuits(self, repos):
        """AC3 control: at the recorded scope the fast path is byte-identical —
        the fresh-skip notice is printed and no model call happens."""
        _scope_a, scope_b = repos
        stored = _stored_report(
            str(scope_b), fingerprint=self._fingerprint(),
        )
        rc, captured, _stderr, pi_calls = self._issue(stored, scope_b)

        stdout = "\n".join(captured)
        assert rc == 0
        assert "Skipping: audit still fresh" in stdout
        assert _REPORT_SENTINEL in stdout
        assert pi_calls == []
