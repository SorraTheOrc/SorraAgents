
# <!-- REFACTOR-SA-0MY52YMXG004H09O
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""Report-format contract: the persisted report records its ``## Audit Scope``.

AC4 (LP-0MWDDRV5U005GVHM): a report-format test asserting that the audit
report persisted for a work item carries a ``## Audit Scope`` section that
states **both** the resolved code root and the worklog root, so a reader can
tell which repository the evidence came from. The section must be emitted on
**every** persisted report, including runs where no explicit ``--code-root``
was passed (the default owning-project root is still recorded).

The tests drive the public ``cmd_issue`` entry point with ``persist=True`` and
capture the exact report text handed to ``persist_audit()`` — this proves the
section lands in the *persisted* report (not merely in stdout).

The contract is green since the implementation landed
(LP-0MWDDRWX6006YE0Z emitted the section; LP-0MWDDRVQ7005KOHN supplied the
cross-repo ``--code-root`` pump); the xfail markers were removed.

The section also states explicitly when the scope could NOT be verified
(``<unknown worklog root>``, or touched files absent from the audited root) —
see :class:`TestUnresolvedScopeStatement` (WL-0MXMR5V4C005IIDD).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.test_audit_runner_launch_context import (
    _CROSS_REPO_DESCRIPTION,
    _SAME_REPO_DESCRIPTION,
    _fake_pi_met,
    _make_cross_repo_pair,
    _make_minimal_runner,
    _make_same_repo_fixture,
)
from shared.git_sandbox import run_git

#: The contract is green since the ``## Audit Scope`` report line landed
#: (LP-0MWDDRWX6006YE0Z) and the cross-repo code-root pump passed
#: (LP-0MWDDRVQ7005KOHN); the markers were removed.


def _path_mentioned(text: str, path: Path) -> bool:
    """True when *text* names *path* (either as given or resolved).

    The report may render a root exactly as supplied or after ``resolve()``
    (symlink / ``..`` normalisation), so accept either spelling.
    """
    return str(path) in text or str(path.resolve()) in text


def _audit_scope_section(report: str) -> str | None:
    """Return the body of the ``## Audit Scope`` section, or ``None``.

    The section runs from the ``## Audit Scope`` heading to the next ``## ``
    heading (or end of report). The heading match is whitespace-tolerant so a
    trailing space does not make the contract spuriously red.
    """
    lines = report.splitlines()
    for index, line in enumerate(lines):
        if line.strip().lower() == "## audit scope":
            body: list[str] = []
            for following in lines[index + 1:]:
                if following.startswith("## "):
                    break
                body.append(following)
            return "\n".join(body)
    return None


def _persisted_report(
    *, worklog_dir: Path | None, git_root: Path, description: str,
    code_root: str | None, owning_root: Path | None = None,
) -> tuple[int, list[tuple[str, str, dict]]]:
    """Run ``cmd_issue(persist=True)`` and capture ``persist_audit`` calls.

    Returns ``(rc, persist_calls)`` where each persist call is
    ``(issue_id, report, kwargs)``. The report argument is the exact text
    persisted to the worklog.

    *worklog_dir* may be ``None`` to exercise the ``<unknown worklog root>``
    report case (the worklog is then resolved from the item prefix);
    *owning_root* overrides the launch root patched as
    ``TARGET_PROJECT_ROOT`` (defaults to the worklog dir's parent, or
    *git_root* when the worklog is unknown).
    """
    persist_calls: list[tuple[str, str, dict]] = []

    def fake_persist(issue_id, report, **kwargs):
        persist_calls.append((issue_id, report, kwargs))
        return 0

    base = _make_minimal_runner(
        description=description, git_cwd=git_root,
    )
    if owning_root is None:
        owning_root = (
            worklog_dir.parent if worklog_dir is not None else git_root
        )

    def runner(cmd):
        # Post-persist readback: ``wl audit-show OSL-1 --json`` must return a
        # stored audit referencing the item id, or ``cmd_issue`` reports a
        # readback failure and returns non-zero.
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
        return base(cmd)

    cmd_kwargs: dict = {
        "persist": True,
        "force": True,
        "runner": runner,
        "worklog_dir": str(worklog_dir) if worklog_dir is not None else None,
    }
    if code_root is not None:
        cmd_kwargs["code_root"] = code_root

    # The launch/owning root is the worklog owner; the resolved git evidence
    # root may differ when an explicit code root is supplied.
    with (
        mock.patch.object(audit_runner, "TARGET_PROJECT_ROOT", owning_root),
        mock.patch.object(
            audit_runner, "_call_pi_and_maybe_log", side_effect=_fake_pi_met,
        ),
        mock.patch.object(
            audit_runner, "persist_audit", side_effect=fake_persist,
        ),
        mock.patch(
            "code_review.scripts.code_quality.run_code_quality",
            return_value={"success": True, "findings": [], "fixes_applied": 0},
        ),
    ):
        rc = audit_runner.cmd_issue("OSL-1", **cmd_kwargs)
    return rc, persist_calls


class TestPersistedReportAuditScope:
    """AC4 (LP-0MWDDRV5U005GVHM): the persisted report states its audit scope.
    """

    def test_cross_repo_report_records_code_root_and_worklog(self, tmp_path):
        """A cross-repo item audited with an explicit ``--code-root`` persists
        a report whose ``## Audit Scope`` section names both the code root
        (repo B) and the worklog root (repo A) — the two are distinguishable,
        so the section cannot be satisfied by only one of them.
        """
        worklog_a, repo_a, repo_b = _make_cross_repo_pair(tmp_path)
        rc, persist_calls = _persisted_report(
            worklog_dir=worklog_a,
            git_root=repo_b,
            description=_CROSS_REPO_DESCRIPTION,
            code_root=str(repo_b),
        )

        assert rc == 0, "cross-repo audit with --code-root must exit green"
        assert persist_calls, "the run must persist exactly one report"
        _issue_id, report, _kwargs = persist_calls[-1]

        # The section exists and names BOTH roots. ``repo_b`` is the code
        # root; ``repo_a`` can only come from the worklog side, so asserting
        # both proves the section is not code-root-only.
        section = _audit_scope_section(report)
        assert section is not None, (
            "persisted report must contain a '## Audit Scope' section:\n"
            + report
        )
        assert _path_mentioned(section, repo_b), (
            f"Audit Scope must name the code root {repo_b}: {section!r}"
        )
        assert _path_mentioned(section, repo_a), (
            f"Audit Scope must name the worklog root {repo_a}: {section!r}"
        )

        # The cross-repo test keeps no marker: it turned green with the
        # cross-repo --code-root wiring (LP-0MWDDRVQ7005KOHN).
        assert "Ready to close:" in report
        assert "OSL-1" in report

    def test_default_report_records_owning_root_as_scope(self, tmp_path):
        """With **no** explicit code root the section is still emitted — the
        default owning-project root is recorded as the code root (AC4's
        "every persisted report" clause).
        """
        worklog_dir, repo = _make_same_repo_fixture(tmp_path)
        rc, persist_calls = _persisted_report(
            worklog_dir=worklog_dir,
            git_root=repo,
            description=_SAME_REPO_DESCRIPTION,
            code_root=None,
        )

        assert rc == 0, "same-repo audit without --code-root must exit green"
        assert persist_calls, "the run must persist exactly one report"
        _issue_id, report, _kwargs = persist_calls[-1]

        section = _audit_scope_section(report)
        assert section is not None, (
            "persisted report must emit '## Audit Scope' even with no "
            "explicit code root:\n" + report
        )
        assert _path_mentioned(section, repo), (
            f"Audit Scope must record the default owning code root {repo}: "
            f"{section!r}"
        )
        # AC (WL-0MXMR5V4C005IIDD): a fully-scoped run emits NO unresolved-
        # scope statement — the unresolved statement is for the unresolved
        # case only (no report noise for the normal case).
        assert "could not be verified" not in section.lower(), section


# ---------------------------------------------------------------------------
# Unresolved-scope statement (WL-0MXMR5V4C005IIDD, red-first child
# WL-0MXMR5A7I0044DF3; implementation landed here).
#
# The ``## Audit Scope`` section must state, in the reader's own words, when
# the scope could not be verified — including today's consequence-free
# ``Worklog root: <unknown worklog root>`` line and a touched file set that is
# partly absent from the audited root. The statement is additive: the existing
# ``Code root:`` / ``Worklog root:`` lines stay byte-identical.
#
# The red-first ``pytest.xfail`` guards the test child installed were removed
# when the implementation landed, so a regression is RED rather than silently
# xfailed.
# ---------------------------------------------------------------------------

#: The stable phrase the unresolved-scope statement must carry (the child
#: contract: "an explicit 'scope could not be verified' statement").
_UNRESOLVED_PHRASE = "could not be verified"

#: A docs/admin item whose Key File exists in the owning repo plus one that
#: does not exist anywhere: the touched set is partly absent from the audited
#: root, so the scope is UNRESOLVED while the run still fails open.
_PARTLY_ABSENT_DESCRIPTION = (
    "## Acceptance Criteria\n"
    "- AC1: the registry is documented.\n"
    "\n"
    "## Key Files\n"
    "- `admin/registry.txt`\n"
    "- `docs/missing-guide.md`\n"
)

#: A docs/admin item whose only Key File exists nowhere: the touched set is
#: wholly absent from the audited root AND the cross-repo fixture's owning
#: repo holds no merge-gate evidence for the item, so BOTH unresolved reasons
#: apply while the run still fails open (no positive out-of-scope evidence).
_NO_EVIDENCE_DESCRIPTION = (
    "## Acceptance Criteria\n"
    "- AC1: the registry is documented.\n"
    "\n"
    "## Key Files\n"
    "- `docs/only-missing.md`\n"
)


class TestUnresolvedScopeStatement:
    """The persisted ``## Audit Scope`` section distinguishes the unresolved
    case with an explicit, reader-visible statement."""

    def test_unknown_worklog_root_emits_unresolved_statement(self, tmp_path):
        """``<unknown worklog root>`` is an explicitly unresolved scope: the
        persisted section says the scope could not be verified and names the
        worklog root as the reason, instead of printing the placeholder with
        no consequence attached.
        """
        _worklog_dir, repo = _make_same_repo_fixture(tmp_path)
        with mock.patch(
            "shared.status_lifecycle.SIBLING_SCAN_ROOT",
            tmp_path / "projects",
        ):
            rc, persist_calls = _persisted_report(
                worklog_dir=None,
                owning_root=repo,
                git_root=repo,
                description=_SAME_REPO_DESCRIPTION,
                code_root=None,
            )

        assert rc == 0, "an unknown worklog root must not abort the audit"
        assert persist_calls, "the run must persist exactly one report"
        _issue_id, report, _kwargs = persist_calls[-1]

        section = _audit_scope_section(report)
        assert section is not None, (
            "persisted report must contain a '## Audit Scope' section:\n"
            + report
        )
        # The placeholder line is retained (additive contract) ...
        assert "<unknown worklog root>" in section, section
        # ... and carries an explicit consequence naming the reason.
        assert _UNRESOLVED_PHRASE in section.lower(), section
        assert "worklog" in section.lower(), (
            "the unresolved statement must name the worklog-root reason: "
            f"{section!r}"
        )

    def test_partly_absent_touched_files_emit_unresolved_statement(
        self, tmp_path,
    ):
        """A touched-file set that is partly absent from the audited root is
        an unresolved scope: the run fails open (rc 0) but the persisted
        section states the scope could not be verified and names the absent
        files as the reason.
        """
        worklog_a, repo_a, _repo_b = _make_cross_repo_pair(tmp_path)
        with mock.patch(
            "shared.status_lifecycle.SIBLING_SCAN_ROOT",
            tmp_path / "projects",
        ):
            rc, persist_calls = _persisted_report(
                worklog_dir=worklog_a,
                git_root=repo_a,
                description=_PARTLY_ABSENT_DESCRIPTION,
                code_root=None,
            )

        assert rc == 0, (
            "an unresolvable touched path is no evidence either way — the "
            "documented fail-open must be preserved"
        )
        assert persist_calls, "the run must persist exactly one report"
        _issue_id, report, _kwargs = persist_calls[-1]

        section = _audit_scope_section(report)
        assert section is not None, (
            "persisted report must contain a '## Audit Scope' section:\n"
            + report
        )
        assert _UNRESOLVED_PHRASE in section.lower(), section
        assert "absent" in section.lower(), (
            "the unresolved statement must name the absent-touched-files "
            f"reason: {section!r}"
        )

    def test_no_merge_gate_evidence_emits_unresolved_statement(
        self, tmp_path,
    ):
        """No resolvable merge-gate evidence plus no touched file present in
        the audited root is an unresolved scope: the persisted section states
        so and names the merge-gate reason.
        """
        worklog_a, repo_a, _repo_b = _make_cross_repo_pair(tmp_path)
        with mock.patch(
            "shared.status_lifecycle.SIBLING_SCAN_ROOT",
            tmp_path / "projects",
        ):
            rc, persist_calls = _persisted_report(
                worklog_dir=worklog_a,
                git_root=repo_a,
                description=_NO_EVIDENCE_DESCRIPTION,
                code_root=None,
            )

        assert rc == 0, "no positive out-of-scope evidence must fail open"
        assert persist_calls, "the run must persist exactly one report"
        _issue_id, report, _kwargs = persist_calls[-1]

        section = _audit_scope_section(report)
        assert section is not None, (
            "persisted report must contain a '## Audit Scope' section:\n"
            + report
        )
        assert _UNRESOLVED_PHRASE in section.lower(), section
        assert "merge gate" in section.lower(), (
            "the unresolved statement must name the merge-gate reason: "
            f"{section!r}"
        )

    def test_unresolved_statement_is_additive_after_scope_lines(
        self, tmp_path,
    ):
        """The existing scope lines stay byte-identical and in order; the
        unresolved statement is appended as its own trailing line (additive
        only — report-hash/parity contracts are undisturbed).
        """
        worklog_a, repo_a, _repo_b = _make_cross_repo_pair(tmp_path)
        with mock.patch(
            "shared.status_lifecycle.SIBLING_SCAN_ROOT",
            tmp_path / "projects",
        ):
            rc, persist_calls = _persisted_report(
                worklog_dir=worklog_a,
                git_root=repo_a,
                description=_PARTLY_ABSENT_DESCRIPTION,
                code_root=None,
            )

        assert rc == 0
        assert persist_calls, "the run must persist exactly one report"
        _issue_id, report, _kwargs = persist_calls[-1]

        section = _audit_scope_section(report)
        assert section is not None, report
        lines = [line for line in section.splitlines() if line.strip()]
        prefixes = [
            "Code root: ",
            "Worklog root: ",
            "Actually read root: ",
            "Git top-level: ",
            "Source listing: ",
            "Scope verification: ",
        ]
        assert len(lines) == len(prefixes), (
            "the unresolved statement must add exactly one line after the "
            f"existing scope lines: {lines!r}"
        )
        for line, prefix in zip(lines, prefixes):
            assert line.startswith(prefix), (
                f"scope line order/content changed: expected {prefix!r} at "
                f"{line!r} ({lines!r})"
            )
        assert _UNRESOLVED_PHRASE in lines[-1].lower(), lines[-1]

    def test_statement_bounds_named_absent_paths(self):
        """The absent-path list is bounded and deterministic: at most
        ``_UNRESOLVED_SCOPE_MAX_PATHS`` paths are named, the remainder is
        counted, and a fully-evidenced run emits no statement at all.
        """
        absent = [f"docs/missing-{index}.md" for index in range(7)]
        ctx = SimpleNamespace(
            issue_id="OSL-1",
            merge_gate_no_evidence=True,
            scope_touched_total=7,
            scope_touched_absent=absent,
        )
        statement = audit_runner._unresolved_scope_statement(
            ctx, worklog_root_known=True,
        )

        assert statement is not None, "an absent touched set is unresolved"
        for path in absent[:audit_runner._UNRESOLVED_SCOPE_MAX_PATHS]:
            assert path in statement, statement
        for path in absent[audit_runner._UNRESOLVED_SCOPE_MAX_PATHS:]:
            assert path not in statement, statement
        assert "(+2 more)" in statement, statement

        resolved_ctx = SimpleNamespace(
            issue_id="OSL-1",
            merge_gate_no_evidence=False,
            scope_touched_total=1,
            scope_touched_absent=[],
        )
        assert audit_runner._unresolved_scope_statement(
            resolved_ctx, worklog_root_known=True,
        ) is None, "a fully-evidenced run must emit no unresolved statement"


# ---------------------------------------------------------------------------
# Scope-evidence false positive on prose hex tokens (SA-0MXYX5J1B000YE9E)
#
# ``_COMMIT_SHA_RE`` matches any 7-40 char hex token, so a comment carrying
# herdr session-ID digits (``herdr-1797806003-1060279-15052``) or an intake
# autoplan decision-hash marker
# (``intake-autoplan-decision:f80f95773a1fdf29``) used to populate
# ``ctx.integration_absent_shas`` and abort the audit with a bogus
# "wrong repository" scope error. Those tokens are not commit references;
# the scope guard must ignore them while genuine cross-repo evidence keeps
# failing closed.
# ---------------------------------------------------------------------------

#: Non-commit prose tokens that match ``_COMMIT_SHA_RE``: decimal segments of
#: a herdr session ID and an intake autoplan decision-hash marker.
_PROSE_HEX_COMMENT = (
    "Session ID: herdr-1797806003-1060279-15052 - "
    "/home/x/sessions/log.jsonl\n"
    "intake-autoplan-decision:f80f95773a1fdf29"
)

#: A docs/admin item whose Key File exists in the owning repo (the negative
#: control: no positive out-of-scope evidence besides the comment hex).
_IN_REPO_KEY_FILE_DESCRIPTION = (
    "## Acceptance Criteria\n"
    "- AC1: the registry is documented.\n"
    "\n"
    "## Key Files\n"
    "- `admin/registry.txt`\n"
)

#: Key File reachable from the owning repo only through a symlink into the
#: sibling code repo (path resolves outside the audited root).
_SYMLINKED_KEY_FILE_DESCRIPTION = (
    "## Acceptance Criteria\n"
    "- AC1: the shared helper behaves as specified.\n"
    "\n"
    "## Key Files\n"
    "- `skill/shared/helper.py`\n"
)

#: One Key File exists in the owning repo (so the older cross-repo detector
#: does not fire) while another is held only by the sibling project.
_SIBLING_HELD_KEY_FILE_DESCRIPTION = (
    "## Acceptance Criteria\n"
    "- AC1: the feature and registry are documented.\n"
    "\n"
    "## Key Files\n"
    "- `admin/registry.txt`\n"
    "- `src/codeb/feature.py`\n"
)


def _run_scope_probe_on_pair(
    worklog_a: Path, repo_a: Path, repo_b: Path, *,
    description: str, comments: list[dict], link_skill: bool = False,
    code_root: str | None = None,
) -> tuple[int, int, list[str]]:
    """Drive ``cmd_issue(persist=True)`` with comment-bearing wl payload.

    Returns ``(rc, pi_calls, persisted_reports)``. *comments* are injected at
    the TOP level of the ``wl show --children --json`` payload, as ``wl``
    returns them. With *link_skill* the item's ``skill/shared/helper.py`` Key
    File is reachable from ``repo_a`` only through a symlink into ``repo_b``.
    """
    if link_skill:
        target = repo_b / "skill" / "shared"
        target.mkdir(parents=True)
        (target / "helper.py").write_text("HELPER = 1\n", encoding="utf-8")
        (repo_a / "skill").mkdir()
        (repo_a / "skill" / "shared").symlink_to(target)

    base = _make_minimal_runner(description=description, git_cwd=repo_a)

    def runner(cmd):
        cmd_str = " ".join(cmd)
        if "--children" in cmd_str:
            proc = base(cmd)
            payload = json.loads(proc.stdout)
            payload["comments"] = comments
            return SimpleNamespace(
                returncode=0, stdout=json.dumps(payload), stderr="",
            )
        if "audit-show" in cmd_str:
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
        return base(cmd)

    pi_mock = mock.MagicMock(side_effect=_fake_pi_met)
    persisted: list[str] = []

    def fake_persist(issue_id, report, **kwargs):
        persisted.append(report)
        return 0

    with (
        mock.patch(
            "shared.status_lifecycle.SIBLING_SCAN_ROOT", repo_a.parent,
        ),
        mock.patch.object(audit_runner, "TARGET_PROJECT_ROOT", repo_a),
        mock.patch.object(audit_runner, "_call_pi_and_maybe_log", pi_mock),
        mock.patch.object(
            audit_runner, "persist_audit", side_effect=fake_persist,
        ),
        mock.patch(
            "code_review.scripts.code_quality.run_code_quality",
            return_value={"success": True, "findings": [], "fixes_applied": 0},
        ),
    ):
        cmd_kwargs: dict = {}
        if code_root is not None:
            cmd_kwargs["code_root"] = code_root
        rc = audit_runner.cmd_issue(
            "OSL-1", persist=True, force=True, runner=runner,
            worklog_dir=str(worklog_a), **cmd_kwargs,
        )
    return rc, pi_mock.call_count, persisted


def _run_scope_probe(
    tmp_path: Path, *, description: str, comments: list[dict],
    link_skill: bool = False,
) -> tuple[int, int, list[str], Path, Path]:
    """Create the cross-repo fixture pair and run the scope probe on it."""
    worklog_a, repo_a, repo_b = _make_cross_repo_pair(tmp_path)
    rc, pi_calls, persisted = _run_scope_probe_on_pair(
        worklog_a, repo_a, repo_b,
        description=description, comments=comments, link_skill=link_skill,
    )
    return rc, pi_calls, persisted, repo_a, repo_b


class TestProseHexTokensDoNotAbortScope:
    """AC1 (SA-0MXYX5J1B000YE9E): non-commit hex tokens in item prose are
    never inferred as wrong-repository scope evidence."""

    def test_session_id_digits_and_decision_hash_do_not_abort(
        self, tmp_path, capsys,
    ):
        """A comment carrying a herdr session ID and an intake autoplan
        decision hash must not trip the scope-evidence abort."""
        rc, pi_calls, persisted, _repo_a, _repo_b = _run_scope_probe(
            tmp_path,
            description=_IN_REPO_KEY_FILE_DESCRIPTION,
            comments=[{"comment": _PROSE_HEX_COMMENT}],
        )
        err = capsys.readouterr().err

        assert rc == 0, (
            "session-ID digits and an intake decision hash must not abort "
            f"the audit as a wrong repository: {err}"
        )
        assert "Audit scope error" not in err, err
        assert pi_calls > 0, "the audit must proceed to Phase 1"
        assert persisted, "the audit must persist a report"


class TestGenuineCrossRepoScopeEvidenceStillAborts:
    """AC2 (SA-0MXYX5J1B000YE9E): narrowing the absent-sha signal must not
    weaken the scope-evidence guard for genuine cross-repo evidence."""

    def test_touched_path_resolving_outside_root_still_aborts(
        self, tmp_path, capsys,
    ):
        """A touched path that resolves outside the audited root (symlink
        into the sibling repo) still fails closed before Phase 1."""
        rc, pi_calls, persisted, _repo_a, _repo_b = _run_scope_probe(
            tmp_path,
            description=_SYMLINKED_KEY_FILE_DESCRIPTION,
            comments=[],
            link_skill=True,
        )
        err = capsys.readouterr().err

        assert rc == 1, err
        assert "Audit scope error" in err, err
        assert pi_calls == 0, "the guard must abort before any pi call"
        assert persisted == []

    def test_touched_path_held_by_sibling_project_still_aborts(
        self, tmp_path, capsys,
    ):
        """A touched path held by a sibling project still fails closed even
        when another touched file exists in the audited root."""
        worklog_a, repo_a, repo_b = _make_cross_repo_pair(tmp_path)
        # Register repo_b as a sibling project candidate in the scan root.
        (repo_b / ".worklog").mkdir()
        (repo_b / ".worklog" / "config.yaml").write_text(
            "projectName: Code\nprefix: OSL\n", encoding="utf-8",
        )
        rc, pi_calls, persisted = _run_scope_probe_on_pair(
            worklog_a, repo_a, repo_b,
            description=_SIBLING_HELD_KEY_FILE_DESCRIPTION,
            comments=[],
        )
        err = capsys.readouterr().err

        assert rc == 1, err
        assert "Audit scope error" in err, err
        assert "held by a sibling project" in err, err
        assert pi_calls == 0, "the guard must abort before any pi call"
        assert persisted == []

    def test_named_commit_from_other_repository_still_aborts(
        self, tmp_path, capsys,
    ):
        """A standalone commit sha that belongs to another repository (the
        sibling repo's real HEAD commit) still aborts the audit."""
        worklog_a, repo_a, repo_b = _make_cross_repo_pair(tmp_path)
        other_repo_sha = run_git(
            repo_b, ["rev-parse", "HEAD"], check=True,
        ).stdout.strip()
        rc, pi_calls, persisted = _run_scope_probe_on_pair(
            worklog_a, repo_a, repo_b,
            description=_IN_REPO_KEY_FILE_DESCRIPTION,
            comments=[{"comment": f"Delivered in commit {other_repo_sha}."}],
        )
        err = capsys.readouterr().err

        assert rc == 1, err
        assert "Audit scope error" in err, err
        assert other_repo_sha in err, err
        assert pi_calls == 0, "the guard must abort before any pi call"
        assert persisted == []
