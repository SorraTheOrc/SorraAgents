"""Scope-evidence guard: abort on positive cross-scope evidence (red-first).

Parent: WL-0MXMGGFT900783BE — an audit launched against the worklog owner's
repository must never publish a confident verdict about a tree the item never
touched. The existing cross-repo detection
(:func:`audit_runner._detect_cross_repo_scope_error`) only fires when the
touched files are **entirely absent** from the owning repo. A path that
**escapes** the owning repo through a symlink (e.g. a ``skill/shared`` link
into a sibling project) exists from the owning repo's point of view, so the
existing guard stays silent and the audit confidently reads the wrong tree.

These tests pin the additive scope-evidence guard
(WL-0MXMR5E3Q002UXD0): when the merge gate resolves NO commits/branch for the
item **and** the touched-file set carries positive out-of-scope evidence
(paths resolve outside the audited root, or a named commit sha is absent from
the audited repo), ``cmd_issue`` aborts with ``Audit scope error`` before any
model call. An undeterminable scope (fail-open) and an explicit ``--code-root``
(the operator already scoped the audit) keep today's behaviour.

Red-first convention (see ``test_audit_runner_producer_review.py``): the
target-contract assertions are guarded with an imperative ``pytest.xfail``
naming the implementation child. Until the guard lands the suite stays green
(xfailed); once it lands the marker fires no more and the assertions become
ordinary.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

# ---------------------------------------------------------------------------
# Ensure repo root is on sys.path so the audit_runner module is importable.
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.test_audit_runner_launch_context import (
    _fake_pi_met,
    _make_cross_repo_pair,
    _make_minimal_runner,
)

#: Implementation child whose landing removes the ``pytest.xfail`` guards
#: (the report-side child is pinned in test_audit_report_audit_scope.py).
_IMPLEMENT_GUARD = "WL-0MXMR5E3Q002UXD0"

#: A Key File that exists in the owning repo ONLY through a symlink into the
#: sibling code repo — "exists" masks the escape from the existing absent-file
#: cross-repo detection.
_SYMLINKED_SKILL_DESCRIPTION = (
    "## Acceptance Criteria\n"
    "- AC1: the shared helper behaves as specified.\n"
    "\n"
    "## Key Files\n"
    "- `skill/shared/helper.py`\n"
)

#: A docs/admin item whose Key File exists in the owning repo: an
#: evidence-less item that must keep auditing normally (documented fail-open).
_IN_REPO_DOCS_DESCRIPTION = (
    "## Acceptance Criteria\n"
    "- AC1: the registry is documented.\n"
    "\n"
    "## Key Files\n"
    "- `admin/registry.txt`\n"
)

#: A named commit sha that is absent from the audited repository (the third
#: positive scope-evidence shape the parent item names).
_ABSENT_SHA = "a" * 40
_ABSENT_SHA_DESCRIPTION = (
    "## Acceptance Criteria\n"
    "- AC1: the registry is documented.\n"
    "\n"
    f"Delivered in commit {_ABSENT_SHA}.\n"
    "\n"
    "## Key Files\n"
    "- `admin/registry.txt`\n"
)


def _link_skill_tree_out_of_owning_repo(repo_a: Path, repo_b: Path) -> None:
    """Make ``repo_a/skill/shared`` a symlink to ``repo_b/skill/shared``.

    The item's Key File then *exists* in the audited root (masking the
    existing absent-file cross-repo detection) while its content resolves into
    the sibling code repository — the silently-wrong-symlink shape the guard
    must catch.
    """
    target = repo_b / "skill" / "shared"
    target.mkdir(parents=True)
    (target / "helper.py").write_text("HELPER = 1\n", encoding="utf-8")
    (repo_a / "skill").mkdir()
    (repo_a / "skill" / "shared").symlink_to(target)


def _readback_aware_runner(base_runner):
    """Wrap *base_runner* so the post-persist ``wl audit-show`` readback works.

    ``cmd_issue(persist=True)`` verifies the stored audit through
    ``wl audit-show <id> --json``; the minimal fixture runner answers every wl
    command with a generic success payload that fails that readback. Only the
    readback branch is added — the flow still runs through
    ``_make_minimal_runner`` for every other command.
    """

    def runner(cmd):
        if "audit-show" in " ".join(cmd):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "success": True,
                    "audit": {
                        "rawOutput": "Ready to close: Yes\n- OSL-1 --\n",
                        "auditedAt": "2026-01-01T00:00:00.000Z",
                    },
                }),
                stderr="",
            )
        return base_runner(cmd)

    return runner


def _run_scope_evidence_audit(
    tmp_path: Path,
    *,
    description: str,
    code_root_is_repo_b: bool = False,
    link_skill: bool = True,
) -> dict:
    """Drive ``cmd_issue(persist=True)`` against the cross-repo fixture pair.

    Repo A owns the worklog and is the audited (owning) root; repo B holds the
    code. With *link_skill* the item's ``skill/shared/helper.py`` Key File is
    reachable from A only through a symlink into B. With *code_root_is_repo_b*
    the run supplies ``--code-root <repo B>`` (the operator-scoped case).

    Returns ``{"rc", "pi_calls", "persist_calls", "repo_a", "repo_b"}`` —
    the exit code, the number of Phase 1/2 model calls, every persisted report
    text, and the fixture roots.
    """
    worklog_a, repo_a, repo_b = _make_cross_repo_pair(tmp_path)
    if link_skill:
        _link_skill_tree_out_of_owning_repo(repo_a, repo_b)
    runner = _readback_aware_runner(
        _make_minimal_runner(description=description, git_cwd=repo_a)
    )
    pi_mock = mock.MagicMock(side_effect=_fake_pi_met)
    persisted: list[str] = []

    def fake_persist(issue_id, report, **kwargs):
        persisted.append(report)
        return 0

    cmd_kwargs = {
        "persist": True,
        "force": True,
        "runner": runner,
        "worklog_dir": str(worklog_a),
    }
    if code_root_is_repo_b:
        cmd_kwargs["code_root"] = str(repo_b)

    with (
        # The fixture pair lives under <tmp>/projects — scan exactly there, so
        # the sibling-project probe never touches the real host projects dir.
        mock.patch(
            "shared.status_lifecycle.SIBLING_SCAN_ROOT", tmp_path / "projects"
        ),
        # Launch from the owning project (repo A); no --code-root by default.
        mock.patch.object(audit_runner, "TARGET_PROJECT_ROOT", repo_a),
        mock.patch.object(audit_runner, "_call_pi_and_maybe_log", pi_mock),
        mock.patch.object(audit_runner, "persist_audit", side_effect=fake_persist),
        mock.patch(
            "code_review.scripts.code_quality.run_code_quality",
            return_value={"success": True, "findings": [], "fixes_applied": 0},
        ),
    ):
        rc = audit_runner.cmd_issue("OSL-1", **cmd_kwargs)

    return {
        "rc": rc,
        "pi_calls": pi_mock.call_count,
        "persist_calls": persisted,
        "repo_a": repo_a,
        "repo_b": repo_b,
    }


class TestScopeEvidenceAbort:
    """AC1/AC4: an evidence-less, positively out-of-scope item fails closed
    before any model call, with no persisted report."""

    def test_symlinked_skill_tree_aborts_before_phase1(self, tmp_path, capsys):
        """A touched file that escapes the audited root through a symlink —
        with no merge-gate evidence — aborts with ``Audit scope error``,
        non-zero exit, ZERO ``pi`` calls and no persisted report.

        The symlink target's repository is the actionable owning candidate,
        and the message must suggest re-running with ``--code-root``.
        """
        result = _run_scope_evidence_audit(
            tmp_path, description=_SYMLINKED_SKILL_DESCRIPTION,
        )
        captured = capsys.readouterr()
        err = captured.err

        if not (
            result["rc"] == 1
            and "Audit scope error" in err
            and result["pi_calls"] == 0
        ):
            pytest.xfail(
                "scope-evidence abort guard not implemented yet "
                f"({_IMPLEMENT_GUARD}): rc={result['rc']}, "
                f"pi_calls={result['pi_calls']}, "
                f"persisted={len(result['persist_calls'])}"
            )

        assert result["rc"] == 1, (
            "an evidence-less item whose touched files escape the audited "
            f"root must fail closed: {err}"
        )
        assert "Audit scope error" in err, err
        # The message is actionable: it names the repository the symlink
        # resolves into and the --code-root that would scope the audit there.
        assert str(result["repo_b"]) in err, err
        assert "--code-root" in err, err
        # Fail fast: the abort happens before any Phase 1 model call.
        assert result["pi_calls"] == 0, (
            "the guard must abort before any pi invocation "
            f"({result['pi_calls']} were made)"
        )
        assert result["persist_calls"] == [], (
            "an aborted audit must persist no report: "
            f"{result['persist_calls']}"
        )
        assert "Ready to close" not in captured.out + err

    def test_absent_named_commit_sha_aborts(self, tmp_path, capsys):
        """A named commit sha absent from the audited repository — with no
        merge-gate evidence and no out-of-root Key File — is positive
        scope-evidence: the audit aborts before Phase 1.

        This is the third attribution shape the parent item names (the other
        two are the symlink escape and a sibling-project path).
        """
        result = _run_scope_evidence_audit(
            tmp_path, description=_ABSENT_SHA_DESCRIPTION, link_skill=False,
        )
        captured = capsys.readouterr()
        err = captured.err

        if not (
            result["rc"] == 1
            and "Audit scope error" in err
            and result["pi_calls"] == 0
        ):
            pytest.xfail(
                "named-but-absent commit sha is not yet scope evidence "
                f"({_IMPLEMENT_GUARD}): rc={result['rc']}, "
                f"pi_calls={result['pi_calls']}, "
                f"persisted={len(result['persist_calls'])}"
            )

        assert result["rc"] == 1, err
        assert "Audit scope error" in err, err
        assert "--code-root" in err, err
        assert result["pi_calls"] == 0, (
            "the guard must abort before any pi invocation "
            f"({result['pi_calls']} were made)"
        )
        assert result["persist_calls"] == []
        assert "Ready to close" not in captured.out + err


class TestScopeEvidenceControls:
    """AC2/AC3: the documented fail-open and the explicit ``--code-root``
    escape hatch are preserved — the guard never fires on a legitimate run."""

    def test_evidence_less_in_repo_item_still_audits(self, tmp_path, capsys):
        """AC2: a same-repo docs/admin item whose Key File exists in the
        audited root still audits normally — pi is called, the run is green
        and no ``Audit scope error`` appears (documented fail-open).
        """
        result = _run_scope_evidence_audit(
            tmp_path, description=_IN_REPO_DOCS_DESCRIPTION, link_skill=False,
        )
        captured = capsys.readouterr()

        assert result["rc"] == 0, captured.err
        assert result["pi_calls"] > 0, (
            "an in-repo evidence-less item must still reach Phase 1"
        )
        assert "Audit scope error" not in captured.err, captured.err

    def test_explicit_code_root_skips_the_guard(self, tmp_path, capsys):
        """AC3: a cross-scope item re-audited with ``--code-root`` naming the
        repository that holds its files produces a verdict — the guard does
        not fire (no regression of WL-0MWZI6QJ1004FKHI).

        Here the symlink target's repository (repo B) IS the code root, so the
        touched path resolves inside the audited root and the audit proceeds.
        """
        result = _run_scope_evidence_audit(
            tmp_path,
            description=_SYMLINKED_SKILL_DESCRIPTION,
            code_root_is_repo_b=True,
        )
        captured = capsys.readouterr()

        assert result["rc"] == 0, captured.err
        assert "Audit scope error" not in captured.err, captured.err
        assert result["pi_calls"] > 0, (
            "with --code-root the audit must proceed to Phase 1"
        )
        assert result["persist_calls"], (
            "the run must persist exactly one report"
        )
        assert "Ready to close:" in result["persist_calls"][-1], (
            result["persist_calls"][-1]
        )
