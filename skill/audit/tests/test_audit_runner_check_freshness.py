"""Unit tests for the read-only ``check-freshness`` subcommand (SA-0MUOO5W8J001DYTI).

The ship release gates call ``audit_runner.py check-freshness <id> --json`` to
consume the audit runner's persisted content fingerprint without duplicating
the fingerprint logic. These tests exercise the CLI hermetically: the runner
and the underlying freshness gate are mocked, so no live ``wl``/git/model call
is made.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from audit.scripts import audit_runner
from audit.tests.wl_helpers import audit_content_fingerprint_prefix
from shared.git_sandbox import commit_all, init_repo

# Capture the real ahead/divergent guard before the conftest autouse fixture
# neutralises it, so the audit-base-freshness tests can exercise the real
# behaviour against an offline fixture (SA-0MW4ZRLSI005PHL6).
_REAL_DIVERGENCE = audit_runner._launch_checkout_divergence


@pytest.fixture(autouse=True)
def _use_real_divergence_guard():
    """Re-enable the real ahead/divergent guard for this module's tests."""
    with mock.patch.object(
        audit_runner, "_launch_checkout_divergence", _REAL_DIVERGENCE,
    ):
        yield

# An explicit worklog dir short-circuits prefix-to-sibling resolution so the
# mocked runner is the only thing invoked.
_WORKLOG_DIR = "/tmp/wl-check-freshness-nonexistent"


def _completed(stdout: str, returncode: int = 0):
    return mock.Mock(returncode=returncode, stdout=stdout, stderr="")


def _audit_show_payload(raw_output: str | None) -> str:
    audit = None
    if raw_output is not None:
        audit = {"auditedAt": "2026-09-04T10:00:00Z", "rawOutput": raw_output}
    return json.dumps({"success": True, "workItemId": "SA-1", "audit": audit})


def _fingerprint_line(value: str) -> str:
    """Versioned fingerprint metadata line as emitted by the audit runner."""
    return f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}{value}"


def test_check_freshness_subcommand_registered():
    args = audit_runner.build_parser().parse_args(["check-freshness", "SA-1"])
    assert args.command == "check-freshness"
    assert args.issue_id == "SA-1"


def test_check_freshness_reports_content_fresh(capsys):
    raw = f"Ready to close: Yes\n{_fingerprint_line('abc123')}\n"
    runner = lambda cmd: _completed(_audit_show_payload(raw))
    with mock.patch.object(audit_runner, "_default_runner", runner), \
         mock.patch.object(audit_runner, "_check_audit_freshness", return_value=raw):
        rc = audit_runner.cmd_check_freshness("SA-1", worklog_dir=_WORKLOG_DIR)

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["fresh"] is True
    assert out["hasFingerprint"] is True
    assert out["reason"] == "content fingerprint unchanged"
    assert out["auditedAt"] == "2026-09-04T10:00:00Z"


def test_check_freshness_reports_content_changed(capsys):
    raw = f"Ready to close: Yes\n{_fingerprint_line('abc123')}\n"
    runner = lambda cmd: _completed(_audit_show_payload(raw))
    with mock.patch.object(audit_runner, "_default_runner", runner), \
         mock.patch.object(audit_runner, "_check_audit_freshness", return_value=None):
        audit_runner.cmd_check_freshness("SA-1", worklog_dir=_WORKLOG_DIR)

    out = json.loads(capsys.readouterr().out)
    assert out["fresh"] is False
    assert out["hasFingerprint"] is True
    assert out["reason"] == "content changed"


def test_check_freshness_legacy_line_reports_no_fingerprint(capsys):
    """An unversioned legacy line is not a v2 fingerprint: ``hasFingerprint``
    is false and the probe reports the legacy time-gate fallback."""
    raw = "Ready to close: Yes\nAudit content fingerprint: abc123\n"
    runner = lambda cmd: _completed(_audit_show_payload(raw))
    with mock.patch.object(audit_runner, "_default_runner", runner), \
         mock.patch.object(audit_runner, "_check_audit_freshness", return_value=None):
        audit_runner.cmd_check_freshness("SA-1", worklog_dir=_WORKLOG_DIR)

    out = json.loads(capsys.readouterr().out)
    assert out["fresh"] is False
    assert out["hasFingerprint"] is False
    assert out["reason"] == "stale (legacy audit, time gate)"


def test_check_freshness_reports_no_stored_audit(capsys):
    runner = lambda cmd: _completed(_audit_show_payload(None))
    with mock.patch.object(audit_runner, "_default_runner", runner), \
         mock.patch.object(audit_runner, "_check_audit_freshness", return_value=None):
        audit_runner.cmd_check_freshness("SA-1", worklog_dir=_WORKLOG_DIR)

    out = json.loads(capsys.readouterr().out)
    assert out["fresh"] is False
    assert out["hasFingerprint"] is False
    assert out["reason"] == "no stored audit"
    assert out["auditedAt"] is None


# ── Probe-contract pin (SA-0MVTU1WHS002HN1C AC1) ─────────────────────────────
#
# The ship gates have always invoked the read-only probe as
# ``check-freshness <id> --json`` (``queryContentFreshness()`` in
# ``skill/ship/scripts/check-audit-gate.js``), but this subparser accepted only
# ``issue_id``/``--worklog-dir``, so the flag was rejected by argparse and the
# JS side's fail-open ``catch`` silently degraded to the conservative time
# gate. These two tests pin the *accepted argv shape* and the *unchanged
# payload*; the paired JS test pins the exact command string that
# ``queryContentFreshness()`` builds, so the two sides cannot drift apart again.
#
# TRACER BULLET (retired by SA-0MVTU2268007BBYO): both tests were red for the
# right reason (argparse exited 2 with ``unrecognized arguments: --json``) and
# were marked ``xfail(strict=True)`` until the subparser accepted the flag. The
# implementation sibling added it, so the markers are removed and the tests now
# pin the accepted shape and payload permanently.


def test_check_freshness_subcommand_accepts_json_flag():
    """AC1: the probe argv built by the ship gates parses.

    ``args.json`` is the argparse default destination for ``--json``; the
    implementation sibling adds the flag to the ``check-freshness``
    subparser, so the namespace carries it (accepted but unused — the
    subcommand already prints JSON).
    """
    args = audit_runner.build_parser().parse_args(
        ["check-freshness", "SA-1", "--json"]
    )

    assert args.command == "check-freshness"
    assert args.issue_id == "SA-1"
    assert args.json is True


def test_check_freshness_json_flag_leaves_the_payload_unchanged(capsys):
    """AC1: accepting the flag is additive — the probe payload is identical.

    The flag exists only so the documented invocation parses; it must not
    change what the subcommand prints (or silently switch output formats).
    """
    raw = f"Ready to close: Yes\n{_fingerprint_line('abc123')}\n"
    runner = lambda cmd: _completed(_audit_show_payload(raw))

    plain_args = audit_runner.build_parser().parse_args(["check-freshness", "SA-1"])
    with mock.patch.object(audit_runner, "_default_runner", runner), \
         mock.patch.object(audit_runner, "_check_audit_freshness", return_value=raw):
        audit_runner.cmd_check_freshness(plain_args.issue_id, worklog_dir=_WORKLOG_DIR)
    plain = json.loads(capsys.readouterr().out)

    flag_args = audit_runner.build_parser().parse_args(
        ["check-freshness", "SA-1", "--json"]
    )
    with mock.patch.object(audit_runner, "_default_runner", runner), \
         mock.patch.object(audit_runner, "_check_audit_freshness", return_value=raw):
        rc = audit_runner.cmd_check_freshness(flag_args.issue_id, worklog_dir=_WORKLOG_DIR)
    flagged = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert flagged == plain
    assert flagged["fresh"] is True
    assert flagged["hasFingerprint"] is True


def test_check_freshness_fails_open_on_lookup_error(capsys):
    runner = lambda cmd: _completed("boom", returncode=1)
    with mock.patch.object(audit_runner, "_default_runner", runner):
        rc = audit_runner.cmd_check_freshness("SA-1", worklog_dir=_WORKLOG_DIR)

    # Always exits 0: a lookup failure is reported, not raised, so the ship
    # gate can fall back to the conservative time gate.
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["fresh"] is False
    assert "freshness check failed" in out["reason"]


# ── Audit-base freshness on a contaminated launch checkout (SA-0MW4ZRLSI005PHL6) ──
#
# ``_audit_base_freshness`` (SA-0MT9EK1UU000DT1R) historically flagged only the
# *behind* case (delivered on origin/dev, absent from HEAD). AC2 extends it to
# also flag an *ahead/divergent* main checkout (un-pushed in-flight work). This
# is the freshness-layer assertion; the end-to-end F3-isolation and _phase_gate
# abort coverage lives in ``test_audit_runner_contaminated_launch.py``.


def test_audit_base_freshness_clean_checkout_is_fresh(tmp_path):
    """A checkout at origin/dev contains the delivered commits → fresh."""
    from audit.tests.fixtures.contaminated_launch import (
        build_contaminated_launch_scenario,
    )

    scenario = build_contaminated_launch_scenario(tmp_path / "clean-scenario")
    ctx = _freshness_ctx(scenario.clean)
    fresh, _evidence, missing, _head = audit_runner._audit_base_freshness(
        ctx, scenario.delivered_commits, "",
    )
    assert fresh is True
    assert missing == []


def test_audit_base_freshness_dirty_ahead_checkout_is_stale(tmp_path):
    """An ahead/divergent main checkout is stale even if a caller passes no
    delivered-commit candidates — the un-pushed commit alone disqualifies it."""
    from audit.tests.fixtures.contaminated_launch import (
        build_contaminated_launch_scenario,
    )

    scenario = build_contaminated_launch_scenario(tmp_path / "dirty-scenario")
    ctx = _freshness_ctx(scenario.dirty)
    fresh, evidence, missing, _head = audit_runner._audit_base_freshness(
        ctx, [], "",
    )
    assert fresh is False
    assert scenario.dirty_head in missing
    assert "divergence" in evidence.lower()


def _freshness_ctx(owning_root):
    """Minimal context whose real-git runner targets *owning_root*."""
    import subprocess as _subprocess
    from types import SimpleNamespace as _NS

    from shared.git_sandbox import fixture_git_env

    def _run(cmd):
        proc = _subprocess.run(
            list(cmd), cwd=str(owning_root), check=False, text=True,
            capture_output=True, env=fixture_git_env(),
        )
        return _NS(returncode=proc.returncode, stdout=proc.stdout,
                   stderr=proc.stderr)

    ctx = audit_runner._AuditContext(
        issue_id="WL-CONTAM", persist=False, timeout=None, parent_timeout=None,
        pi_bin="pi", model=None, model_source="local", runner=_run,
        json_mode=False, debug_log=None, force=True, worklog_dir=None,
        batch_phase2=False, green_run=None, audit_children=False,
        max_child_audits=None, run_tests=False, owning_root=str(owning_root),
        description="", work_item={},
    )
    ctx.per_audit_project_root = str(owning_root)
    return ctx


# ── Scope-aware probe (WL-0MXMR0ZK800463B6, parent AC5) ──────────────────────
#
# The probe reaches the same scope-aware verdict as the auditing path: it
# accepts --code-root (plus the AUDIT_CODE_ROOT env fallback), derives the
# auditing path's scope when none is supplied (owning root, launch checkout
# when it is the same repository), reports the scope-mismatch / not-recorded
# reason, and swallows every failure mode into a fresh:false JSON contract.


def _probe_item() -> dict:
    return {
        "id": "SA-1",
        "title": "Scope-aware freshness probe",
        "description": "## Acceptance Criteria\n- AC1: scope participates\n",
        "updatedAt": "2026-12-14T00:00:00.000Z",
    }


def _scope_block(top_level: str | None, *, unavailable: bool = False) -> str:
    """The ``## Audit Scope`` block a persisted report carries."""
    if top_level is None and not unavailable:
        return ""
    recorded = "<unavailable>" if unavailable else top_level
    return (
        "\n## Audit Scope\n\n"
        f"Code root: {recorded}\n"
        f"Worklog root: {recorded}\n"
        f"Actually read root: {recorded}\n"
        f"Git top-level: {recorded}\n"
        "Source listing: <empty>\n"
    )


def _scoped_report(top_level: str | None, *, fingerprint: str | None = None,
                   unavailable: bool = False) -> str:
    lines = ["Ready to close: Yes", ""]
    if fingerprint:
        lines.extend(["", f"{audit_content_fingerprint_prefix(2)}{fingerprint}"])
    block = _scope_block(top_level, unavailable=unavailable)
    return ("\n".join(lines) + block) if block else ("\n".join(lines) + "\n")


def _probe_runner(stored_report: str | None, item: dict | None = None):
    item = item or _probe_item()

    def _run(cmd):
        joined = " ".join(str(c) for c in cmd)
        if "audit-show" in joined:
            audit = None if stored_report is None else {
                "auditedAt": "2026-12-14T00:00:00.000Z",
                "rawOutput": stored_report,
            }
            return _completed(json.dumps({"success": True, "audit": audit}))
        if " ac show " in f" {joined} ":
            return _completed(json.dumps({"success": True, "criteria": []}))
        return _completed(json.dumps({"success": True, "workItem": item}))

    return _run


@pytest.fixture()
def scope_repos(tmp_path):
    """Two independent git repositories: scope A and scope B."""
    scope_a = init_repo(tmp_path / "scope-a", sandbox_root=tmp_path)
    scope_b = init_repo(tmp_path / "scope-b", sandbox_root=tmp_path)
    for repo, marker in ((scope_a, "a"), (scope_b, "b")):
        (repo / "file.txt").write_text(f"{marker}\n")
        commit_all(repo, f"initial {marker}")
    return scope_a, scope_b


def _run_probe(stored_report, *, worklog_dir, code_root=None, runner=None):
    runner = runner or _probe_runner(stored_report)
    with mock.patch.object(audit_runner, "_default_runner", runner):
        return audit_runner.cmd_check_freshness(
            _probe_item()["id"], worklog_dir=worklog_dir, code_root=code_root,
        )


def _matching_fingerprint(item: dict | None = None) -> str:
    item = item or _probe_item()
    fp = audit_runner._compute_content_fingerprint(
        None, item["id"], work_item=item, schema=2,
    )
    assert fp is not None
    return fp


class TestProbeScopeAwareness:
    def test_subparser_accepts_code_root_flag(self):
        args = audit_runner.build_parser().parse_args(
            ["check-freshness", "SA-1", "--code-root", "/repo/a", "--json"]
        )
        assert args.command == "check-freshness"
        assert args.code_root == "/repo/a"

    def test_subparser_help_documents_code_root(self, capsys):
        with pytest.raises(SystemExit):
            audit_runner.build_parser().parse_args(["check-freshness", "--help"])
        assert "--code-root" in capsys.readouterr().out

    def test_matching_derived_scope_is_fresh(self, scope_repos, capsys):
        """No --code-root: the probe derives the owning root, matches the
        recorded scope, and an unchanged item stays fresh (AC1/AC3)."""
        scope_a, _scope_b = scope_repos
        report = _scoped_report(str(scope_a), fingerprint=_matching_fingerprint())
        rc = _run_probe(report, worklog_dir=str(scope_a / ".worklog"))
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["fresh"] is True
        assert out["hasFingerprint"] is True
        assert out["reason"] == "content fingerprint unchanged"

    def test_code_root_mismatch_reports_both_repositories(self, scope_repos, capsys):
        scope_a, scope_b = scope_repos
        report = _scoped_report(str(scope_a), fingerprint=_matching_fingerprint())
        rc = _run_probe(report, worklog_dir=str(scope_a / ".worklog"),
                        code_root=str(scope_b))
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["fresh"] is False
        assert out["reason"].startswith(audit_runner.AUDIT_SCOPE_CHANGED_PREFIX)
        assert str(scope_a) in out["reason"]
        assert str(scope_b) in out["reason"]

    def test_recorded_scope_at_code_root_matches(self, scope_repos, capsys):
        """The other direction: the report recorded B and the probe is pointed
        at B via --code-root, so the scope matches despite owning root A."""
        scope_a, scope_b = scope_repos
        report = _scoped_report(str(scope_b), fingerprint=_matching_fingerprint())
        rc = _run_probe(report, worklog_dir=str(scope_a / ".worklog"),
                        code_root=str(scope_b))
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["fresh"] is True

    def test_unrecorded_scope_is_stale_not_recorded(self, scope_repos, capsys):
        scope_a, _scope_b = scope_repos
        report = _scoped_report(None, fingerprint=_matching_fingerprint())
        rc = _run_probe(report, worklog_dir=str(scope_a / ".worklog"))
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["fresh"] is False
        assert out["reason"] == audit_runner.AUDIT_SCOPE_NOT_RECORDED_REASON

    def test_unavailable_recorded_scope_is_stale_not_recorded(
        self, scope_repos, capsys,
    ):
        scope_a, _scope_b = scope_repos
        report = _scoped_report(None, fingerprint=_matching_fingerprint(),
                                unavailable=True)
        _run_probe(report, worklog_dir=str(scope_a / ".worklog"))
        out = json.loads(capsys.readouterr().out)
        assert out["fresh"] is False
        assert out["reason"] == audit_runner.AUDIT_SCOPE_NOT_RECORDED_REASON

    def test_audit_code_root_env_selects_scope(self, scope_repos, monkeypatch, capsys):
        scope_a, scope_b = scope_repos
        report = _scoped_report(str(scope_a), fingerprint=_matching_fingerprint())
        monkeypatch.setenv("AUDIT_CODE_ROOT", str(scope_b))
        _run_probe(report, worklog_dir=str(scope_a / ".worklog"))
        out = json.loads(capsys.readouterr().out)
        assert out["fresh"] is False
        assert str(scope_a) in out["reason"]
        assert str(scope_b) in out["reason"]

    def test_code_root_flag_wins_over_env(self, scope_repos, monkeypatch, capsys):
        scope_a, scope_b = scope_repos
        report = _scoped_report(str(scope_a), fingerprint=_matching_fingerprint())
        monkeypatch.setenv("AUDIT_CODE_ROOT", str(scope_b))
        _run_probe(report, worklog_dir=str(scope_a / ".worklog"),
                   code_root=str(scope_a))
        out = json.loads(capsys.readouterr().out)
        assert out["fresh"] is True

    def test_vanished_code_root_fails_stale_without_raising(
        self, scope_repos, tmp_path, capsys,
    ):
        scope_a, _scope_b = scope_repos
        vanished = tmp_path / "vanished-root"
        report = _scoped_report(str(scope_a), fingerprint=_matching_fingerprint())
        rc = _run_probe(report, worklog_dir=str(scope_a / ".worklog"),
                        code_root=str(vanished))
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["fresh"] is False
        assert str(scope_a) in out["reason"]
        assert str(vanished) in out["reason"]

    def test_git_failure_is_swallowed_into_fresh_false(self, scope_repos, capsys):
        """An unexpected git failure inside the scope check never escapes:
        the probe prints the JSON contract with fresh:false (AC4)."""
        scope_a, _scope_b = scope_repos
        report = _scoped_report(str(scope_a), fingerprint=_matching_fingerprint())
        with mock.patch.object(audit_runner, "_same_git_repository",
                               side_effect=OSError("git exploded")):
            rc = _run_probe(report, worklog_dir=str(scope_a / ".worklog"),
                            code_root=str(scope_a))
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["fresh"] is False
        assert "freshness check failed" in out["reason"]
        assert set(out) == {"workItemId", "fresh", "hasFingerprint",
                            "auditedAt", "reason"}

    def test_bad_json_is_swallowed_into_fresh_false(self, capsys):
        runner = lambda cmd: _completed("not json at all")
        _run_probe(None, worklog_dir=_WORKLOG_DIR, runner=runner)
        out = json.loads(capsys.readouterr().out)
        assert out["fresh"] is False
        assert "freshness check failed" in out["reason"]

    def test_undeterminable_scope_fails_stale(self, scope_repos, capsys):
        scope_a, _scope_b = scope_repos
        report = _scoped_report(str(scope_a), fingerprint=_matching_fingerprint())
        with mock.patch.object(audit_runner, "_resolve_owning_project_root",
                               return_value=None):
            _run_probe(report, worklog_dir=str(scope_a / ".worklog"))
        out = json.loads(capsys.readouterr().out)
        assert out["fresh"] is False
        assert out["reason"] == audit_runner.AUDIT_SCOPE_UNDETERMINED_REASON
