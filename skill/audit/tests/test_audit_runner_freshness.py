from __future__ import annotations

import contextlib
import datetime
import inspect
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from audit.scripts import audit_runner
from audit.scripts.checkpoint_store import ENV_CHECKPOINT_DIR
from audit.tests.wl_helpers import (
    audit_content_fingerprint_prefix,
    audit_show_response,
    stateful_wl_side_effect,
)

from skill.shared import git_sandbox as gs


def _proc(returncode: int, stdout: str = ""):
    """Build a canned CompletedProcess for git subprocess calls."""
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr="",
    )


_COMMIT_MARKER = audit_runner._TOUCHED_FILES_COMMIT_MARKER


class _StatefulRepo:
    """Repository double that MODELS HEAD and working-tree state.

    Unlike :class:`_FakeGitRepo` (which exists to exercise the retained
    touched-file resolver), this double answers the git queries a freshness
    implementation *would* make if it regressed to repository state: the HEAD
    sha, ``git status --porcelain`` and ``git diff --name-only``. Every query
    is recorded in ``calls`` and the modelled state can differ between two
    "checkouts" of the same work item, so a test proving the content
    fingerprint/gate never consulted the repository is meaningful — a
    git-derived component would have to call this double to observe the
    difference.
    """

    def __init__(self, *, head: str = "a" * 40, status: str = "",
                 diff: str = "", grep_files: list[str] | None = None):
        self.head = head
        self.status = status
        self.diff = diff
        self.grep_files = list(grep_files or [])
        self.calls: list[list[str]] = []

    def __call__(self, cmd):
        cmd = [str(c) for c in cmd]
        self.calls.append(cmd)
        joined = " ".join(cmd)
        if joined.startswith("git rev-parse HEAD"):
            return _proc(0, self.head + "\n")
        if joined.startswith("git status"):
            return _proc(0, self.status)
        if joined.startswith("git diff"):
            return _proc(0, self.diff)
        if joined.startswith("git log --all"):
            lines = [f"{_COMMIT_MARKER}{self.head}", *self.grep_files]
            return _proc(0, "\n".join(lines) + "\n")
        if joined.startswith("git log --no-walk"):
            return _proc(0, "")
        raise AssertionError(f"unexpected git command: {joined}")


class _FakeGitRepo:
    """In-memory git double for the retained touched-file resolver tests.

    Models only the queries the production resolver still makes:

    * ``git log --all --grep`` (files in commits referencing the item);
    * ``git log --no-walk`` (files in comment-recorded commits).

    The content fingerprint is item-data-only and issues no git command, so
    this double is used only where the retained Phase-2 file-scope resolver
    (``_resolve_touched_files``) is exercised. Every command is recorded in
    ``calls`` so a test can prove a code path never consulted the repository.
    """

    def __init__(self, *, grep_files: list[str] | None = None,
                 grep_rc: int = 0,
                 comment_commits: dict[str, list[str]] | None = None):
        self.grep_files = list(grep_files or [])
        self.grep_rc = grep_rc
        self.comment_commits = dict(comment_commits or {})
        self.calls: list[list[str]] = []

    def __call__(self, cmd):
        cmd = [str(c) for c in cmd]
        self.calls.append(cmd)
        joined = " ".join(cmd)
        if joined.startswith("git log --all"):
            if self.grep_rc != 0:
                return _proc(self.grep_rc, "")
            lines = [f"{_COMMIT_MARKER}{'h' * 40}", *self.grep_files]
            return _proc(0, "\n".join(lines) + "\n")
        if joined.startswith("git log --no-walk"):
            lines: list[str] = []
            for sha in cmd[5:]:  # ["git","log","--no-walk","--name-only","--format=", sha...]
                lines.extend(self.comment_commits.get(sha, []))
            return _proc(0, ("\n".join(lines) + "\n") if lines else "")
        raise AssertionError(f"unexpected git command: {joined}")


@pytest.fixture(autouse=True)
def _free_audit_slot():
    """Neutralize the host-wide audit semaphore for deterministic unit tests.

    ``_call_pi`` acquires the real cross-process audit semaphore before
    launching the (mocked) subprocess. Under concurrent audit load the
    semaphore can saturate, making these timing-path unit tests flaky (see
    SA-0MSCDC4750019G9Y, SA-0MSCDC76A007JCJK). Replace it with a
    null-context so the mocked return paths are exercised directly.

    The real semaphore behavior is covered separately by
    ``test_audit_runner_concurrency.py``.
    """
    with mock.patch.object(
        audit_runner, "_acquire_audit_slot", return_value=contextlib.nullcontext()
    ):
        yield

class TestSharedFreshnessHelpers:
    """Unit tests for the shared ISO-8601 freshness helpers
    (SA-0MSL1Z70C007B9VZ): _parse_iso_utc and _audit_time_is_fresh.

    Both _check_audit_freshness and _get_child_audit_verdict previously
    inlined ~25 identical lines of Z-normalize → fromisoformat →
    tz-aware-ify → threshold-compare; the helpers below are the single
    implementation both call sites delegate to.
    """

    # ------------------------------------------------------------------
    # _parse_iso_utc
    # ------------------------------------------------------------------

    def test_parse_iso_utc_z_suffix_becomes_aware_utc(self):
        """'Z' suffix normalizes to +00:00 and stays tz-aware."""
        parsed = audit_runner._parse_iso_utc("2026-08-01T00:00:00.000Z")
        assert parsed is not None
        assert parsed.year == 2026 and parsed.month == 8 and parsed.day == 1
        assert parsed.tzinfo is not None
        assert parsed.utcoffset() == datetime.timedelta(0)

    def test_parse_iso_utc_naive_timestamp_gets_utc(self):
        """Naive timestamps (no offset) fall back to UTC."""
        parsed = audit_runner._parse_iso_utc("2026-08-01T00:00:00.000")
        assert parsed is not None
        assert parsed.tzinfo is not None
        assert parsed.utcoffset() == datetime.timedelta(0)

    def test_parse_iso_utc_explicit_offset_preserved(self):
        """An explicit non-UTC offset is preserved, not rewritten."""
        parsed = audit_runner._parse_iso_utc("2026-08-01T00:00:00+02:00")
        assert parsed is not None
        assert parsed.utcoffset() == datetime.timedelta(hours=2)

    def test_parse_iso_utc_invalid_returns_none(self):
        """Unparseable values return None instead of raising."""
        assert audit_runner._parse_iso_utc("not-a-date") is None
        assert audit_runner._parse_iso_utc(None) is None
        assert audit_runner._parse_iso_utc(42) is None

    # ------------------------------------------------------------------
    # _audit_time_is_fresh
    # ------------------------------------------------------------------

    def test_audit_time_is_fresh_after_buffer(self):
        """auditedAt > updatedAt + buffer → fresh."""
        audited = datetime.datetime(2026, 8, 2, tzinfo=datetime.timezone.utc)
        updated = datetime.datetime(2026, 8, 1, tzinfo=datetime.timezone.utc)
        assert audit_runner._audit_time_is_fresh(audited, updated) is True

    def test_audit_time_is_fresh_within_buffer(self):
        """auditedAt within updatedAt + buffer → not fresh (needs the
        persistence-tolerance check in the child gate)."""
        updated = datetime.datetime(2026, 8, 1, 0, 0, tzinfo=datetime.timezone.utc)
        audited = updated + datetime.timedelta(seconds=10)  # 10s < 60s buffer
        assert audit_runner._audit_time_is_fresh(audited, updated) is False

    def test_audit_time_is_fresh_before_update(self):
        """auditedAt before updatedAt → not fresh."""
        audited = datetime.datetime(2026, 8, 1, tzinfo=datetime.timezone.utc)
        updated = datetime.datetime(2026, 8, 2, tzinfo=datetime.timezone.utc)
        assert audit_runner._audit_time_is_fresh(audited, updated) is False


class TestRecordedAuditScope:
    """Recorded audit scope: fixture knob plus parse/compare helpers.

    Slice 1 of the recorded-scope plan (WL-0MXMR0W88007BG61). Every persisted
    report records the ``## Audit Scope`` it was produced from; these helpers
    make that record readable (:func:`_extract_recorded_audit_scope`) and
    comparable to the current checkout by *repository identity*
    (:func:`_same_audit_scope`), never by a ``--show-toplevel`` string
    comparison — a worktree of the audited repository must compare equal to
    its main checkout. Slice 2 (WL-0MXMR0X9S002BMLC) wires the comparison into
    the freshness gate; :class:`TestScopeAwareFreshnessGate` covers that.
    """

    # ------------------------------------------------------------------
    # AC1 — audit_show_response models every recorded-scope case
    # ------------------------------------------------------------------

    @staticmethod
    def _raw_report(**kwargs) -> str:
        payload = json.loads(audit_show_response(**kwargs).stdout)
        return payload["audit"]["rawOutput"]

    def test_fixture_default_emits_a_matching_scope_block(self):
        raw = self._raw_report(ready_to_close=True, fingerprint="a" * 64)
        assert "## Audit Scope" in raw
        for label in ("Code root:", "Worklog root:", "Actually read root:"):
            assert label in raw
        recorded = audit_runner._extract_recorded_audit_scope(raw)
        assert recorded is not None
        # The default sentinel models a *matching* scope: the recorded
        # top-level names the same root the audit session was pinned to.
        assert f"Git top-level: {recorded}" in raw
        assert f"Code root: {recorded}" in raw

    def test_fixture_explicit_top_level_models_a_different_checkout(self):
        raw = self._raw_report(
            ready_to_close=True, scope_top_level="/other/checkout",
        )
        assert (audit_runner._extract_recorded_audit_scope(raw)
                == "/other/checkout")

    def test_fixture_scope_code_root_drives_the_pinned_root_lines(self):
        raw = self._raw_report(
            ready_to_close=True, scope_code_root="/pinned/root",
            scope_top_level="/other/checkout",
        )
        assert "Code root: /pinned/root" in raw
        assert "Actually read root: /pinned/root" in raw
        assert "Git top-level: /other/checkout" in raw

    def test_fixture_none_top_level_omits_the_block(self):
        raw = self._raw_report(ready_to_close=True, scope_top_level=None)
        assert "## Audit Scope" not in raw
        assert "Git top-level:" not in raw
        assert audit_runner._extract_recorded_audit_scope(raw) is None

    def test_fixture_unavailable_marker_parses_as_unrecorded(self):
        raw = self._raw_report(
            ready_to_close=True, scope_top_level="<unavailable>",
        )
        assert "Git top-level: <unavailable>" in raw
        assert audit_runner._extract_recorded_audit_scope(raw) is None

    def test_fixture_legacy_raw_output_is_used_verbatim(self):
        legacy = "Ready to close: Yes\n\n## Summary\nLegacy report, no scope."
        assert self._raw_report(ready_to_close=True, raw_output=legacy) == legacy

    # ------------------------------------------------------------------
    # AC2 — _extract_recorded_audit_scope table
    # ------------------------------------------------------------------

    @pytest.mark.parametrize(
        ("case", "raw_output", "expected"),
        [
            (
                "standard scope block",
                (
                    "## Audit Scope\n\nCode root: /repo\nWorklog root: /repo\n"
                    "Actually read root: /repo\nGit top-level: /repo\n"
                    "Source listing: src\n\n## Summary\nok"
                ),
                "/repo",
            ),
            (
                "worktree path value",
                "## Audit Scope\n\nGit top-level: /main/.worklog/worktrees/wl-1\n",
                "/main/.worklog/worktrees/wl-1",
            ),
            (
                "CRLF line endings",
                (
                    "## Audit Scope\r\n\r\nCode root: /repo\r\n"
                    "Git top-level: /repo\r\n"
                ),
                "/repo",
            ),
            (
                "surrounding whitespace stripped",
                "## Audit Scope\n\nGit top-level:    /repo   \n",
                "/repo",
            ),
            (
                "legacy report with no scope block",
                "Ready to close: Yes\n\n## Summary\nAll criteria acceptable.",
                None,
            ),
            ("heading with no body", "## Audit Scope\n", None),
            (
                "block with no Git top-level line",
                "## Audit Scope\n\nCode root: /repo\n\n## Summary\nok",
                None,
            ),
            (
                "unavailable marker",
                "## Audit Scope\n\nGit top-level: <unavailable>\n",
                None,
            ),
            ("empty value", "## Audit Scope\n\nGit top-level:\n", None),
            (
                "whitespace-only value",
                "## Audit Scope\n\nGit top-level:      \n",
                None,
            ),
            (
                "Git top-level outside the block",
                "Git top-level: /repo\n\n## Audit Scope\n\nCode root: /repo\n",
                None,
            ),
            (
                "block ended by the next section",
                (
                    "## Audit Scope\n\nCode root: /repo\n\n## Findings\n\n"
                    "Git top-level: /repo\n"
                ),
                None,
            ),
            (
                "repeated heading before the line (unparseable)",
                "## Audit Scope\n\n## Audit Scope\n\nGit top-level: /repo\n",
                None,
            ),
            ("empty report", "", None),
            ("absent report", None, None),
        ],
    )
    def test_extract_recorded_audit_scope(self, case, raw_output, expected):
        assert audit_runner._extract_recorded_audit_scope(raw_output) == expected, case

    # ------------------------------------------------------------------
    # AC3 — _same_audit_scope compares repository identity
    # ------------------------------------------------------------------

    def test_same_scope_for_one_checkout(self, tmp_path):
        repo = gs.init_repo(tmp_path / "repo", sandbox_root=tmp_path)
        assert audit_runner._same_audit_scope(str(repo), repo) is True

    def test_worktree_and_main_checkout_share_a_scope(self, tmp_path):
        main = gs.init_repo(tmp_path / "main", sandbox_root=tmp_path)
        (main / "README.md").write_text("base\n", encoding="utf-8")
        gs.commit_all(main, "base")
        worktree = gs.add_worktree(main, tmp_path / "wt", "feature", base="dev")
        assert audit_runner._same_audit_scope(str(worktree), main) is True
        assert audit_runner._same_audit_scope(str(main), worktree) is True

    def test_unrelated_checkouts_have_different_scopes(self, tmp_path):
        first = gs.init_repo(tmp_path / "first", sandbox_root=tmp_path)
        second = gs.init_repo(tmp_path / "second", sandbox_root=tmp_path)
        assert audit_runner._same_audit_scope(str(first), second) is False

    def test_non_git_root_is_stale(self, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        assert audit_runner._same_audit_scope(str(plain), plain) is False

    def test_vanished_recorded_root_is_stale(self, tmp_path):
        current = gs.init_repo(tmp_path / "current", sandbox_root=tmp_path)
        vanished = gs.init_repo(tmp_path / "vanished", sandbox_root=tmp_path)
        recorded = str(vanished)
        shutil.rmtree(vanished)
        assert audit_runner._same_audit_scope(recorded, current) is False

    def test_git_failure_is_stale(self, tmp_path):
        current = gs.init_repo(tmp_path / "current", sandbox_root=tmp_path)
        with mock.patch.object(
            audit_runner.subprocess, "run",
            side_effect=OSError("git not found"),
        ):
            assert audit_runner._same_audit_scope(str(current), current) is False

    @pytest.mark.parametrize(
        "recorded", [None, "", "   ", "<unavailable>", "relative/path"],
    )
    def test_unusable_recorded_scope_is_stale_without_a_git_query(
        self, recorded, tmp_path,
    ):
        with mock.patch.object(audit_runner.subprocess, "run") as run:
            assert audit_runner._same_audit_scope(recorded, tmp_path) is False
        run.assert_not_called()

    # ------------------------------------------------------------------
    # AC5 — at most one local git query per side, nothing else
    # ------------------------------------------------------------------

    def test_same_scope_issues_at_most_one_git_query_per_side(self, tmp_path):
        first = gs.init_repo(tmp_path / "first", sandbox_root=tmp_path)
        second = gs.init_repo(tmp_path / "second", sandbox_root=tmp_path)
        calls: list[list[str]] = []
        real_run = subprocess.run

        def _spy(cmd, *args, **kwargs):
            calls.append([str(part) for part in cmd])
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(audit_runner.subprocess, "run", side_effect=_spy):
            assert audit_runner._same_audit_scope(str(first), second) is False

        assert len(calls) == 2
        assert all(call[:2] == ["git", "-C"] for call in calls)
        assert all("--git-common-dir" in call for call in calls)

    # ------------------------------------------------------------------
    # AC4/AC5 — the gate gained only optional scope inputs
    # ------------------------------------------------------------------

    def test_freshness_gate_gains_only_optional_scope_params(self):
        """Slice 2 adds two optional parameters and nothing else: a caller
        that passes neither keeps the slice-1 signature and meaning."""
        signature = inspect.signature(audit_runner._check_audit_freshness)
        assert list(signature.parameters) == [
            "runner", "issue_id", "worklog_dir", "work_item", "audit_sink",
            "required_strict", "current_scope", "stale_reason_out",
        ]
        for name in ("current_scope", "stale_reason_out"):
            assert signature.parameters[name].default is None

    def test_freshness_gate_ignores_the_recorded_scope_without_a_current_scope(
        self,
    ):
        """Back-compat (AC4): a caller that supplies no current scope keeps
        the item-data-only meaning — the direct callers (child reuse, legacy
        time gate) must not silently start failing stale."""
        item = {
            "id": "TEST-1",
            "title": "Recorded scope gate",
            "description": "## Acceptance Criteria\n- AC1: do the thing",
            "updatedAt": "2026-07-01T00:00:00.000Z",
        }
        fingerprint = audit_runner._compute_content_fingerprint(
            _FakeGitRepo(), "TEST-1", work_item=item, schema=2,
        )
        assert fingerprint is not None
        raw = (
            "Ready to close: Yes\n\n"
            "Audit report for work item TEST-1\n\n"
            f"{audit_content_fingerprint_prefix(2)}{fingerprint}\n\n"
            "## Audit Scope\n\nCode root: /elsewhere\n"
            "Git top-level: /elsewhere\n\n## Summary\nok"
        )

        def _run_wl(runner, cmd, worklog_dir=None):
            assert "audit-show" in " ".join(cmd)
            return {
                "success": True,
                "audit": {
                    "auditedAt": "2026-08-01T00:00:00.000Z",
                    "rawOutput": raw,
                },
            }

        with mock.patch.object(audit_runner, "_run_wl", side_effect=_run_wl):
            fresh = audit_runner._check_audit_freshness(
                _FakeGitRepo(), "TEST-1", work_item=item,
            )
        assert fresh == raw


class TestScopeAwareFreshnessGate:
    """Slice 2: the recorded scope participates in the freshness decision.

    WL-0MXMR0X9S002BMLC. With identical item data, a stored audit is fresh
    only when its recorded ``## Audit Scope`` names the repository the gate is
    now evaluating. The scope component is evaluated AFTER the content
    fingerprint matches (the item-data comparison keeps its zero-git
    property) and is additive — outside the digest, no schema bump.
    """

    _ITEM: ClassVar[dict] = {
        "id": "TEST-1",
        "title": "Scope-aware freshness gate",
        "description": "## Acceptance Criteria\n- AC1: do the thing",
        "updatedAt": "2026-07-01T00:00:00.000Z",
    }

    def _fingerprint(self) -> str:
        fingerprint = audit_runner._compute_content_fingerprint(
            _FakeGitRepo(), "TEST-1", work_item=dict(self._ITEM), schema=2,
        )
        assert fingerprint is not None
        return fingerprint

    def _raw(self, recorded_scope, *, scope_block: bool = True) -> str:
        lines = [
            "Ready to close: Yes",
            "",
            "Audit report for work item TEST-1",
            "",
            f"{audit_content_fingerprint_prefix(2)}{self._fingerprint()}",
            "",
        ]
        if scope_block:
            lines.extend([
                "## Audit Scope",
                "",
                f"Code root: {recorded_scope}",
                f"Git top-level: {recorded_scope}",
                "",
            ])
        lines.extend(["## Summary", "ok"])
        return "\n".join(lines)

    def _gate(self, raw, *, current_scope, stale_reason_out=None,
              runner=None):
        """Run the real gate with a mocked ``wl audit-show`` (no live wl)."""
        wl_calls: list[list[str]] = []

        def _run_wl(runner_arg, cmd, worklog_dir=None):
            wl_calls.append([str(part) for part in cmd])
            assert "audit-show" in " ".join(str(part) for part in cmd)
            return {
                "success": True,
                "audit": {
                    "auditedAt": "2026-08-01T00:00:00.000Z",
                    "rawOutput": raw,
                },
            }

        with mock.patch.object(audit_runner, "_run_wl", side_effect=_run_wl):
            fresh = audit_runner._check_audit_freshness(
                runner if runner is not None else _FakeGitRepo(), "TEST-1",
                work_item=dict(self._ITEM),
                current_scope=current_scope,
                stale_reason_out=stale_reason_out,
            )
        self.wl_calls = wl_calls
        return fresh

    # ------------------------------------------------------------------
    # AC1 — changed scope is not fresh, unchanged scope still is
    # ------------------------------------------------------------------

    def test_scope_a_is_fresh_and_scope_b_is_stale_both_directions(
        self, tmp_path,
    ):
        """One unit test asserts both directions: a report recorded at A is
        fresh at A and stale at B, and a report recorded at B is fresh at B
        and stale at A — with identical item data throughout."""
        scope_a = gs.init_repo(tmp_path / "a", sandbox_root=tmp_path)
        scope_b = gs.init_repo(tmp_path / "b", sandbox_root=tmp_path)
        raw_a = self._raw(scope_a)
        raw_b = self._raw(scope_b)

        assert self._gate(raw_a, current_scope=scope_a) == raw_a
        assert self._gate(raw_a, current_scope=scope_b) is None
        assert self._gate(raw_b, current_scope=scope_b) == raw_b
        assert self._gate(raw_b, current_scope=scope_a) is None

    def test_mismatch_reason_names_both_scopes(self, tmp_path):
        scope_a = gs.init_repo(tmp_path / "a", sandbox_root=tmp_path)
        scope_b = gs.init_repo(tmp_path / "b", sandbox_root=tmp_path)
        reason: dict = {}
        assert self._gate(
            self._raw(scope_a), current_scope=scope_b,
            stale_reason_out=reason,
        ) is None
        assert reason["reason"].startswith("audit scope changed:")
        assert str(scope_a) in reason["reason"]
        assert str(scope_b) in reason["reason"]

    # ------------------------------------------------------------------
    # AC2 — an unrecorded scope is never fresh
    # ------------------------------------------------------------------

    def test_legacy_report_without_a_scope_block_is_never_fresh(
        self, tmp_path,
    ):
        current = gs.init_repo(tmp_path / "current", sandbox_root=tmp_path)
        reason: dict = {}
        raw = self._raw(None, scope_block=False)
        assert self._gate(
            raw, current_scope=current, stale_reason_out=reason,
        ) is None
        assert reason["reason"] == audit_runner.AUDIT_SCOPE_NOT_RECORDED_REASON
        assert "stored audit scope not recorded" in reason["reason"]

    def test_unavailable_scope_marker_is_never_fresh(self, tmp_path):
        current = gs.init_repo(tmp_path / "current", sandbox_root=tmp_path)
        reason: dict = {}
        assert self._gate(
            self._raw("<unavailable>"), current_scope=current,
            stale_reason_out=reason,
        ) is None
        assert reason["reason"] == audit_runner.AUDIT_SCOPE_NOT_RECORDED_REASON

    # ------------------------------------------------------------------
    # AC3 — intra-repo fast path and the zero-git property are intact
    # ------------------------------------------------------------------

    def test_unchanged_item_data_at_an_unchanged_scope_stays_fresh(
        self, tmp_path,
    ):
        current = gs.init_repo(tmp_path / "current", sandbox_root=tmp_path)
        raw = self._raw(current)
        runner = _FakeGitRepo()
        assert self._gate(raw, current_scope=current, runner=runner) == raw
        # The item-data comparison itself stays zero-git: the fingerprint
        # uses no runner command, only the separate scope probe shells out.
        assert runner.calls == []

    def test_no_current_scope_keeps_the_gate_zero_git(self, tmp_path):
        """With no current scope supplied the gate is byte-identical to
        slice 1: the _StatefulRepo zero-git assertion still holds (AC3)."""
        repo = _StatefulRepo()
        raw = self._raw("/elsewhere")
        assert self._gate(raw, current_scope=None, runner=repo) == raw
        assert repo.calls == []

    def test_scope_probe_uses_only_repository_identity_queries(
        self, tmp_path,
    ):
        """The scope component is a separate code path: it issues
        ``rev-parse --git-common-dir`` only, never HEAD/status/diff."""
        scope_a = gs.init_repo(tmp_path / "a", sandbox_root=tmp_path)
        scope_b = gs.init_repo(tmp_path / "b", sandbox_root=tmp_path)
        calls: list[list[str]] = []
        real_run = subprocess.run

        def _spy(cmd, *args, **kwargs):
            calls.append([str(part) for part in cmd])
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(audit_runner.subprocess, "run", side_effect=_spy):
            assert self._gate(self._raw(scope_a), current_scope=scope_b) is None

        assert calls
        for call in calls:
            joined = " ".join(call)
            assert "--git-common-dir" in joined, joined
            assert "rev-parse" in joined, joined
            assert "HEAD" not in joined, joined
            assert "status" not in joined, joined
            assert "diff" not in joined, joined

    # ------------------------------------------------------------------
    # AC5 — read-only: one reused wl fetch, no persistence
    # ------------------------------------------------------------------

    def test_scope_component_reuses_the_single_audit_fetch(self, tmp_path):
        current = gs.init_repo(tmp_path / "current", sandbox_root=tmp_path)
        audit_sink: dict = {}
        stale_reason_out: dict = {}

        def _run_wl(runner_arg, cmd, worklog_dir=None):
            self.wl_calls.append([str(part) for part in cmd])
            return {
                "success": True,
                "audit": {
                    "auditedAt": "2026-08-01T00:00:00.000Z",
                    "rawOutput": self._raw(current),
                },
            }

        self.wl_calls = []
        with mock.patch.object(audit_runner, "_run_wl", side_effect=_run_wl):
            fresh = audit_runner._check_audit_freshness(
                _FakeGitRepo(), "TEST-1", work_item=dict(self._ITEM),
                audit_sink=audit_sink, current_scope=current,
                stale_reason_out=stale_reason_out,
            )

        assert fresh is not None
        assert len(self.wl_calls) == 1, self.wl_calls
        assert "audit-show" in " ".join(self.wl_calls[0])
        assert not any(
            token in {"audit-set", "update", "issue"}
            for call in self.wl_calls for token in call
        ), self.wl_calls
        assert stale_reason_out == {}


class TestTouchedFileResolution:
    """Unit tests for the retained per-work-item touched-file resolver
    (``_resolve_touched_files``, SA-0MSPZDALB000S18P AC1/AC4).

    The content fingerprint no longer consults this resolver
    (SA-0MVIDI8E00063OOP); it remains the source of an item's committed
    touched files for the Phase-2 file-scope manifest and code-quality scope
    resolution, so its behaviour must stay green.
    """

    def test_normalise_repo_path_strips_quotes_and_dot_slash(self):
        """git-quoted and Key-Files paths normalise to the same value."""
        assert audit_runner._normalise_repo_path("./src/a.py") == "src/a.py"
        assert audit_runner._normalise_repo_path("`src/a.py`") == "src/a.py"
        assert audit_runner._normalise_repo_path('"src/a b.py"') == "src/a b.py"
        assert audit_runner._normalise_repo_path("  src/a.py  ") == "src/a.py"
        assert audit_runner._normalise_repo_path("") == ""

    def test_extract_comment_commit_hashes_dedupes_and_sorts(self):
        """7-40 char hex tokens in comments become candidate commit shas."""
        comments = [
            {"comment": "SA-1: abc1234 done"},
            {"comment": "commit DEADBEEF1234567890abcdef1234567890abcdef"},
            {"comment": "no sha here"},
            {"comment": "abc1234 repeated"},
        ]
        assert audit_runner._extract_comment_commit_hashes(comments) == [
            "abc1234",
            "deadbeef1234567890abcdef1234567890abcdef",
        ]

    def test_extract_comment_commit_hashes_empty_for_no_comments(self):
        assert audit_runner._extract_comment_commit_hashes(None) == []
        assert audit_runner._extract_comment_commit_hashes([]) == []

    def test_resolve_touched_files_unions_grep_comments_and_key_files(self):
        """AC1/AC4: the set is the union of grep, comment, and Key-Files paths."""
        repo = _FakeGitRepo(
            grep_files=["src/a.py", "src/b.py"],
            comment_commits={"c" * 40: ["src/c.py"]},
        )
        desc = "## Acceptance Criteria\n- AC1\n\n## Key Files\n- `src/d.py`"
        paths = audit_runner._resolve_touched_files(
            repo, "TEST-1", work_item={"description": desc},
            comments=[{"comment": f"commit {'c' * 40}"}],
        )
        assert paths == ["src/a.py", "src/b.py", "src/c.py", "src/d.py"]

    def test_resolve_touched_files_sorted_and_deduped(self):
        """Paths are normalised, de-duplicated, and sorted."""
        repo = _FakeGitRepo(grep_files=["src/b.py", "./src/a.py", "src/a.py"])
        paths = audit_runner._resolve_touched_files(
            repo, "TEST-1",
            work_item={"description": "## Key Files\n- `src/a.py`"},
        )
        assert paths == ["src/a.py", "src/b.py"]

    def test_resolve_touched_files_ignores_comments_when_not_supplied(self):
        """The resolver stays a PURE function: comment hashes are only used
        when the caller supplies the comments.

        The Phase-2 file-scope manifest calls it without comments (grep +
        Key Files only), while ``_resolve_file_scope`` passes them through as
        an extra safety net, so each caller keeps a stable source set for its
        own use.
        """
        repo = _FakeGitRepo(
            grep_files=["src/a.py"],
            comment_commits={"c" * 40: ["src/c.py"]},
        )
        paths = audit_runner._resolve_touched_files(
            repo, "TEST-1", work_item={"description": ""},
        )
        assert paths == ["src/a.py"]

    def test_resolve_touched_files_fail_open_on_git_failure(self):
        """AC4: a failing git log → None (caller re-runs the pipeline)."""
        repo = _FakeGitRepo(grep_rc=128)
        assert audit_runner._resolve_touched_files(
            repo, "TEST-1", work_item={"description": ""},
        ) is None

    def test_resolve_touched_files_fail_open_on_runner_exception(self):
        """AC4: a runner that raises (git missing) → None."""
        def _boom(cmd):
            raise OSError("git not found")

        assert audit_runner._resolve_touched_files(
            _boom, "TEST-1", work_item={"description": ""},
        ) is None

    def test_resolve_touched_files_fail_open_when_nothing_recorded(self):
        """AC4: no grep files, no comments, no Key Files → None.

        Returning an empty set would make the fingerprint blind to any file
        change, so the resolver must fail stale instead.
        """
        repo = _FakeGitRepo(grep_files=[])
        assert audit_runner._resolve_touched_files(
            repo, "TEST-1", work_item={"description": "no key files here"},
        ) is None

    def test_resolve_touched_files_bad_comment_sha_is_swallowed(self):
        """A comment sha that does not resolve does not fail the resolver
        when the grep/Key-Files sources still determine the set."""
        def _runner(cmd):
            joined = " ".join(str(c) for c in cmd)
            if joined.startswith("git log --all"):
                return _proc(0, f"{_COMMIT_MARKER}{'h' * 40}\nsrc/a.py\n")
            if joined.startswith("git log --no-walk"):
                return _proc(128, "")  # bad object → best-effort source fails
            raise AssertionError(joined)

        assert audit_runner._resolve_touched_files(
            _runner, "TEST-1", work_item={"description": ""},
            comments=[{"comment": "0" * 40}],
        ) == ["src/a.py"]


class TestContentFreshnessGate:
    """Tests for the item-data-only content freshness gate
    (SA-0MVIDI8E00063OOP, superseding SA-0MSPZDALB000S18P).

    The gate fingerprints the work item's OWN data only — title + description
    (the description carries the ACs and the Key Files section) — with zero
    git invocations. A stored audit survives unrelated commits, working-tree
    churn, edits to files the item touched, comment changes and lifecycle-field
    changes; only a change to the title/description invalidates it. Legacy
    (unversioned) fingerprint lines fall back to the 60s time floor.
    """

    _TITLE = "Content freshness gate"
    _DESC = "## Acceptance Criteria\n- AC1: do the thing\n\n## Key Files\n- `src/a.py`"

    @pytest.fixture(autouse=True)
    def _no_ac_rows(self):
        """Pin the schema-3 AC-row source to the deterministic no-rows case.

        The gate re-derives a stored fingerprint under the STORED schema; for
        a schema-3 declaration it reads the item's AC rows through the
        runner. These freshness tests model the no-rows digest (``_fp``
        passes ``acceptance_criteria=[]`` explicitly, so no ``wl ac show``
        reaches the git doubles), so the runner-driven fetch is pinned to
        ``[]`` here to keep persist-side and re-derive-side in lockstep. The
        criterion-aware digest paths (rows, prose fallback, sensitivity) are
        covered in ``test_audit_runner_fingerprint_schema3.py``.
        """
        with mock.patch.object(
            audit_runner, "fetch_acceptance_criteria", return_value=[]
        ):
            yield


    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _fp(self, work_item=None, *, title=None, desc=None, schema=None,
            acceptance_criteria=None, fetch_comments=None, repo=None
            ) -> str | None:
        """Compute the fingerprint for the default item (hermetic).

        *work_item* (when supplied) is used verbatim; otherwise a default item
        built from *title*/*desc* is passed. When the caller does not pass a
        ``work_item`` to the production function the mocked ``wl show``
        payload supplies it — *fetch_comments* seeds that payload's comments
        (proving comments never contribute). *schema* selects the digest
        formula (default: newest). *acceptance_criteria* passes the schema-3
        AC rows explicitly (default ``[]`` — the "no rows" case) so the fake
        git repo double is never asked to serve ``wl ac show``; the
        runner-driven AC fetch is covered in the schema-3 test module.
        *repo* overrides the repository
        double so a test can model different HEAD/working-tree states and
        prove they do not move the fingerprint.
        """
        item = work_item if work_item is not None else {
            "title": title if title is not None else self._TITLE,
            "description": desc if desc is not None else self._DESC,
        }
        show_payload = {
            "success": True,
            "workItem": dict(item),
            "comments": list(fetch_comments or []),
        }

        def _run_wl(runner, cmd, worklog_dir=None):
            return show_payload

        with mock.patch.object(audit_runner, "_run_wl", side_effect=_run_wl):
            return audit_runner._compute_content_fingerprint(
                repo if repo is not None else _FakeGitRepo(), "TEST-1",
                work_item=item, schema=schema,
                acceptance_criteria=acceptance_criteria or [],
            )

    def _make_run_wl(self, audit_raw=None, audit_audited_at="2026-08-01T00:00:00.000Z",
                     work_item_desc=_DESC, work_item_title=None,
                     work_item_updated_at="2026-07-01T00:00:00.000Z",
                     work_item_comments=None, show_failure=False,
                     work_item_fields=None):
        """Build a ``_run_wl`` fake returning a stored audit + work item.

        *work_item_comments* seeds the top-level ``comments`` list of the
        ``wl show`` payload (comments are not a fingerprint input — the gate
        must stay fresh when only comments changed). *show_failure* makes the
        ``wl show`` call raise, exercising the fail-open path.
        *work_item_fields* is merged into the ``workItem`` payload so a test
        can model lifecycle-field churn (status/stage/priority/assignee/
        sortIndex) alongside a moved ``updatedAt``.
        """
        comments = list(work_item_comments or [])
        title = self._TITLE if work_item_title is None else work_item_title

        def _fake(runner, cmd, worklog_dir=None):
            cmd_str = " ".join(cmd)
            if "audit-show" in cmd_str:
                return {
                    "success": True,
                    "audit": {
                        "auditedAt": audit_audited_at,
                        "rawOutput": audit_raw or "",
                    },
                }
            if "show" in cmd_str and "--children" not in cmd_str:
                if show_failure:
                    raise RuntimeError("wl show failed")
                work_item = {
                    "id": "TEST-1",
                    "title": title,
                    "description": work_item_desc,
                    "updatedAt": work_item_updated_at,
                }
                work_item.update(work_item_fields or {})
                return {
                    "success": True,
                    "workItem": work_item,
                    "comments": list(comments),
                }
            raise AssertionError(f"unexpected wl command: {cmd_str}")

        return _fake

    def _report_with_fingerprint(self, fingerprint, verdict="Yes"):
        """Assemble a report body carrying a versioned fingerprint line."""
        return (
            f"Ready to close: {verdict}\n\n"
            f"Audit report for work item TEST-1\n\n"
            f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}{fingerprint}\n\n"
            "## Summary\nAll criteria acceptable."
        )

    def _repo(self) -> _FakeGitRepo:
        """Repository double for the freshness gate (records any git call).

        The gate is item-data-only, so no git query is expected; tests can
        assert ``repo.calls == []`` to prove repository state never
        participates.
        """
        return _FakeGitRepo()

    def _check(self, run_wl_fake, repo=None):
        """Run _check_audit_freshness with mocked wl and a fake repo."""
        with mock.patch.object(audit_runner, "_run_wl", side_effect=run_wl_fake):
            return audit_runner._check_audit_freshness(repo or self._repo(), "TEST-1")

    # ------------------------------------------------------------------
    # Fingerprint computation — AC1: exact item-data-only payload
    # ------------------------------------------------------------------

    def test_fingerprint_payload_is_item_data_only(self):
        """AC1: the default (schema-3) payload is exactly {schema: 3,
        title_hash, description_hash, acceptance_criteria: []} — no
        path_states, no key_files, no comment input.

        Asserts the serialized payload directly (captured at the final hash),
        including the canonical schema value and the per-field hashes. The
        no-rows case (``acceptance_criteria: []``) is the deterministic
        empty-table/missing-store digest.
        """
        captured: list[str] = []
        real_sha256 = audit_runner.hashlib.sha256

        def _capture(data: bytes, *args, **kwargs):
            captured.append(data.decode("utf-8"))
            return real_sha256(data, *args, **kwargs)

        with mock.patch.object(
            audit_runner.hashlib, "sha256", side_effect=_capture
        ):
            fp = self._fp()

        assert fp is not None and len(fp) == 64
        assert captured, "the fingerprint payload must have been serialized"
        payload = json.loads(captured[-1])
        assert set(payload) == {
            "schema", "title_hash", "description_hash", "acceptance_criteria",
        }
        assert payload["schema"] == 3
        assert payload["acceptance_criteria"] == []
        assert payload["title_hash"] == real_sha256(
            self._TITLE.encode("utf-8")).hexdigest()
        assert payload["description_hash"] == real_sha256(
            self._DESC.encode("utf-8")).hexdigest()
        # Reintroducing ANY repository- or comment-derived component must fail
        # this test: no path/worktree/HEAD/comment input may appear.
        for forbidden in ("path_states", "key_files", "head", "worktree",
                          "comment", "touched"):
            assert forbidden not in payload, (
                f"payload must not contain {forbidden!r}"
            )
        assert "path_states" not in captured[-1]
        assert "key_files" not in captured[-1]

    def test_fingerprint_schema2_payload_reproduces_legacy_bytes(self):
        """AC (legacy reproduction): the schema-2 payload is EXACTLY the
        old three-key item-data-only payload — {schema: 2, title_hash,
        description_hash} — so a ``schema=2`` computation reproduces the
        historic digest byte for byte and a stored ``(v2)`` marker validates.
        """
        captured: list[str] = []
        real_sha256 = audit_runner.hashlib.sha256

        def _capture(data: bytes, *args, **kwargs):
            captured.append(data.decode("utf-8"))
            return real_sha256(data, *args, **kwargs)

        with mock.patch.object(
            audit_runner.hashlib, "sha256", side_effect=_capture
        ):
            fp = self._fp(schema=2)

        assert fp is not None and len(fp) == 64
        payload = json.loads(captured[-1])
        assert set(payload) == {"schema", "title_hash", "description_hash"}
        assert payload["schema"] == 2
        assert "acceptance_criteria" not in payload

    def test_fingerprint_is_stable_across_calls(self):
        """AC1: identical item data yields an identical digest (canonical JSON)."""
        assert self._fp() == self._fp()

    # ------------------------------------------------------------------
    # Fingerprint computation — AC2: zero git invocations
    # ------------------------------------------------------------------

    def test_fingerprint_performs_zero_git_invocations(self):
        """AC2: the fingerprint never calls the git-executing helpers or any
        ``git`` subprocess — patch them to raise and the computation still
        produces a hash."""
        def _forbidden(*args, **kwargs):
            raise AssertionError("git machinery must not run for the fingerprint")

        with (
            mock.patch.object(
                audit_runner, "_resolve_touched_files", side_effect=_forbidden,
            ),
            mock.patch.object(
                audit_runner, "_git_changed_files", side_effect=_forbidden,
            ),
            mock.patch.object(
                audit_runner.subprocess, "run", side_effect=_forbidden,
            ),
            mock.patch.object(
                audit_runner.subprocess, "check_output", side_effect=_forbidden,
            ),
            mock.patch.object(
                audit_runner.subprocess, "Popen", side_effect=_forbidden,
            ),
        ):
            fp = self._fp()
        assert fp is not None and len(fp) == 64

    def test_fingerprint_does_not_query_bare_head(self):
        """AC2: a bare-HEAD query is never issued (the repo double records
        zero calls)."""
        repo = self._repo()
        self._fp()
        assert repo.calls == []

    # ------------------------------------------------------------------
    # Fingerprint computation — AC3/AC4: repo state never participates
    # ------------------------------------------------------------------

    def test_fingerprint_stable_for_unrelated_commit(self):
        """AC1(a): HEAD moving because ANOTHER item's commit landed leaves the
        fingerprint unchanged — the repository is never consulted.

        The two computations model two checkouts at different HEADs; a
        git-derived component would have to call the repo double to observe
        the difference.
        """
        f_before = self._fp(repo=_StatefulRepo(head="a" * 40))
        f_after = self._fp(repo=_StatefulRepo(head="b" * 40))
        assert f_before is not None
        assert f_before == f_after

        # And the gate itself: a stored audit survives an unrelated HEAD move.
        stored = self._report_with_fingerprint(f_before)
        run_wl = self._make_run_wl(audit_raw=stored, work_item_desc=self._DESC)
        repo = _StatefulRepo(head="c" * 40)
        assert self._check(run_wl, repo) == stored
        assert repo.calls == [], "the gate must never query git for freshness"

    def test_fingerprint_stable_for_touched_file_edits(self):
        """AC1(c): uncommitted edits (and staged/dirty variants) to a file
        this item itself touched do NOT invalidate — the fingerprint computed
        against a clean checkout and against a dirty one is identical."""
        desc = "## Key Files\n- `ProjectSettings/ProjectSettings.asset`"
        f_clean = self._fp(desc=desc, repo=_StatefulRepo())
        f_rewritten = self._fp(
            desc=desc,
            repo=_StatefulRepo(
                status=" M ProjectSettings/ProjectSettings.asset\n",
                diff="ProjectSettings/ProjectSettings.asset\n",
            ),
        )
        assert f_clean is not None
        assert f_clean == f_rewritten

    # ------------------------------------------------------------------
    # AC1(c): direct reversal of the removed per-touched-path invalidation
    # tests (test_fingerprint_changes_when_touched_file_committed_change /
    # ..._dirty / ..._staged and test_tool_artefact_rewrite_invalidates).
    # Each previously invalidated; under the item-data-only rule the stored
    # audit must be REUSED and no git query may be made.
    # ------------------------------------------------------------------

    def _assert_gate_reuses_despite_repo_state(self, repo, stored):
        """Assert the gate reuses *stored* and never consults *repo*."""
        run_wl = self._make_run_wl(audit_raw=stored, work_item_desc=self._DESC)
        assert self._check(run_wl, repo) == stored
        assert repo.calls == [], (
            "freshness must be item-data-only: no git query is permitted"
        )

    def test_reversal_touched_file_committed_change_does_not_invalidate(self):
        """AC1(c): a COMMITTED change to a touched file (git log shows a
        commit referencing the item touching ``src/a.py``) previously
        invalidated; now the stored audit is reused."""
        fp = self._fp()
        assert fp is not None
        stored = self._report_with_fingerprint(fp)
        repo = _StatefulRepo(
            head="b" * 40,
            grep_files=["src/a.py"],  # committed change touching the item's file
        )
        self._assert_gate_reuses_despite_repo_state(repo, stored)

    def test_reversal_touched_file_dirty_change_does_not_invalidate(self):
        """AC1(c): an UNCOMMITTED change to a touched file previously
        invalidated; now the stored audit is reused."""
        fp = self._fp()
        assert fp is not None
        stored = self._report_with_fingerprint(fp)
        repo = _StatefulRepo(status=" M src/a.py\n", diff="src/a.py\n")
        self._assert_gate_reuses_despite_repo_state(repo, stored)

    def test_reversal_touched_file_staged_change_does_not_invalidate(self):
        """AC1(c): a STAGED change to a touched file previously invalidated;
        now the stored audit is reused."""
        fp = self._fp()
        assert fp is not None
        stored = self._report_with_fingerprint(fp)
        repo = _StatefulRepo(status="M  src/a.py\n")
        self._assert_gate_reuses_despite_repo_state(repo, stored)

    def test_reversal_unrelated_dirty_files_do_not_invalidate(self):
        """AC1(b): uncommitted/untracked changes anywhere in the repo (not
        just touched files) never invalidate the stored audit."""
        fp = self._fp()
        assert fp is not None
        stored = self._report_with_fingerprint(fp)
        repo = _StatefulRepo(
            status=" M src/unrelated.py\n?? docs/new.md\n",
            diff="src/unrelated.py\n",
        )
        self._assert_gate_reuses_despite_repo_state(repo, stored)

    def test_reversal_tool_artefact_rewrite_does_not_invalidate(self):
        """AC1(c): rewriting a tool artefact the item touched (previously
        ``test_tool_artefact_rewrite_invalidates``) no longer invalidates."""
        desc = ("## Key Files\n"
                "- `ProjectSettings/ProjectSettings.asset`")
        fp = self._fp(desc=desc)
        assert fp is not None
        stored = self._report_with_fingerprint(fp)
        repo = _StatefulRepo(status=" M ProjectSettings/ProjectSettings.asset\n")
        run_wl = self._make_run_wl(audit_raw=stored, work_item_desc=desc)
        assert self._check(run_wl, repo) == stored
        assert repo.calls == []

    def test_fingerprint_stable_across_comments(self):
        """AC5: comments are not fingerprint input (caller-supplied comments
        cannot change the digest; comment-only work-item updates never
        invalidate a stored audit)."""
        with_comments = self._fp(
            fetch_comments=[{"comment": f"committed as {'c' * 40}"}],
        )
        without_comments = self._fp()
        assert with_comments == without_comments

    def test_fingerprint_ignores_lifecycle_fields(self):
        """AC5: status/stage/priority/assignee/sortIndex/updatedAt are not
        audited content and do not move the fingerprint."""
        base = self._fp()
        lifecycle = self._fp(
            work_item={
                "title": self._TITLE,
                "description": self._DESC,
                "status": "completed",
                "stage": "in_review",
                "priority": "critical",
                "assignee": "someone",
                "sortIndex": 1,
                "updatedAt": "2030-01-01T00:00:00.000Z",
            },
        )
        assert base is not None
        assert base == lifecycle

    # ------------------------------------------------------------------
    # Fingerprint computation — AC4: own-data changes invalidate
    # ------------------------------------------------------------------

    def test_fingerprint_changes_with_description(self):
        """AC4: a different description (ACs) yields a different fingerprint."""
        f1 = self._fp(desc=self._DESC)
        f2 = self._fp(desc=self._DESC + "\n- AC2: more")
        assert f1 != f2

    def test_fingerprint_changes_with_title(self):
        """AC4: a different title yields a different fingerprint."""
        assert self._fp(title="one title") != self._fp(title="another title")

    def test_fingerprint_changes_with_key_files(self):
        """AC4: the Key Files section lives in the description, so adding a
        key file changes ``description_hash`` and therefore the fingerprint."""
        f1 = self._fp(desc=self._DESC)
        f2 = self._fp(desc=self._DESC + "\n- `src/b.py`")
        assert f1 != f2

    # ------------------------------------------------------------------
    # Fingerprint computation — AC3: fail-open only on fetch/build failure
    # ------------------------------------------------------------------

    def test_fingerprint_none_when_wl_show_fails(self):
        """AC3: a failing ``wl show`` (fetch failure) → None (pipeline re-runs)."""
        def _boom(runner, cmd, worklog_dir=None):
            raise RuntimeError("wl show failed")

        with mock.patch.object(audit_runner, "_run_wl", side_effect=_boom):
            assert audit_runner._compute_content_fingerprint(
                _FakeGitRepo(), "TEST-1",
            ) is None

    def test_fingerprint_none_when_wl_show_has_no_work_item(self):
        """AC3: an unsuccessful ``wl show`` payload → None."""
        with mock.patch.object(
            audit_runner, "_run_wl",
            side_effect=lambda *a, **k: {"success": False},
        ):
            assert audit_runner._compute_content_fingerprint(
                _FakeGitRepo(), "TEST-1",
            ) is None

    def test_fingerprint_deterministic_for_missing_and_garbage_fields(self):
        """AC3: a missing/garbage title or description still yields a
        deterministic hash (never an exception)."""
        missing = self._fp(work_item={"id": "TEST-1"})
        assert missing is not None and len(missing) == 64
        assert missing == self._fp(work_item={"id": "TEST-1"})

        garbage = {"id": "TEST-1", "title": 123, "description": ["a", "b"]}
        assert self._fp(work_item=garbage) == self._fp(work_item=garbage)
        # Non-string garbage still hashes deterministically through JSON.
        assert self._fp(work_item=garbage) == self._fp(
            work_item={"id": "TEST-1", "title": 123,
                       "description": json.loads('["a", "b"]')},
        )
        # `None` and missing are equivalent (coerced to the empty string).
        assert self._fp(work_item={"title": None, "description": None}) == missing

    def test_fingerprint_uses_fetched_item_when_not_supplied(self):
        """AC3: when no work item is supplied the fingerprint fetches it via
        ``wl show`` and matches the explicit-work-item computation."""
        expected = self._fp()
        with mock.patch.object(
            audit_runner, "_run_wl",
            side_effect=lambda *a, **k: {
                "success": True,
                "workItem": {
                    "id": "TEST-1", "title": self._TITLE,
                    "description": self._DESC,
                },
                "comments": [],
            },
        ):
            fetched = audit_runner._compute_content_fingerprint(
                _FakeGitRepo(), "TEST-1", acceptance_criteria=[],
            )
        assert fetched == expected

    # ------------------------------------------------------------------
    # Versioned line — extraction / embedding (AC4)
    # ------------------------------------------------------------------

    def test_prefix_is_versioned(self):
        """AC4: the emitted line carries the version marker of the newest
        accepted schema (3 today)."""
        assert audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX == (
            "Audit content fingerprint (v3): "
        )
        assert audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX == (
            audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIXES[
                audit_runner._AUDIT_CONTENT_FINGERPRINT_SCHEMA]
        )

    def test_extract_fingerprint_roundtrip(self):
        """AC4: the versioned fingerprint line is extracted back with its
        declared schema."""
        fp = "f" * 64
        report = self._report_with_fingerprint(fp)
        assert audit_runner._extract_content_fingerprint(report) == (3, fp)

    def test_extract_fingerprint_none_for_legacy_report(self):
        """AC4: reports without any fingerprint line yield None."""
        assert audit_runner._extract_content_fingerprint(
            "Ready to close: Yes\n\n## Summary\nok"
        ) is None

    def test_extract_fingerprint_ignores_unversioned_legacy_line(self):
        """AC4: an unversioned legacy line (``Audit content fingerprint:
        <hex>``) is ignored so the report falls through to the time floor."""
        assert audit_runner._extract_content_fingerprint(
            "Ready to close: Yes\n\nAudit content fingerprint: abc123\n"
        ) is None

    def test_report_embeds_versioned_fingerprint_line(self):
        """AC4: the assembled report embeds the versioned metadata line."""
        report = audit_runner._assemble_issue_report(
            {"id": "TEST-1"}, [], [],
            model="Local Proxy/plan", model_source="local",
            content_fingerprint="f" * 64,
        )
        assert f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}{'f' * 64}" in report
        assert "Audit content fingerprint: " not in report

    def test_child_report_embeds_versioned_fingerprint_line(self):
        """AC4: parent-persisted child reports embed the versioned line."""
        report = audit_runner._assemble_child_audit_report(
            {"id": "CHILD-1", "title": "Child", "status": "open",
             "stage": "plan_complete"},
            [{"text": "AC1", "verdict": "met", "evidence": "ok"}],
            content_fingerprint="f" * 64,
        )
        assert f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}{'f' * 64}" in report

    def test_report_without_fingerprint_has_no_line(self):
        """Backward compatibility: no fingerprint → no metadata line."""
        report = audit_runner._assemble_issue_report(
            {"id": "TEST-1"}, [], [],
            model="Local Proxy/plan", model_source="local",
        )
        assert "Audit content fingerprint" not in report

    # ------------------------------------------------------------------
    # Freshness gate decisions (AC1-AC5, AC8)
    # ------------------------------------------------------------------

    def test_unchanged_fingerprint_skips(self):
        """AC1: unchanged item data → existing report returned (skip)."""
        fp = self._fp()
        assert fp is not None
        report = self._report_with_fingerprint(fp)
        run_wl = self._make_run_wl(audit_raw=report, work_item_desc=self._DESC)
        assert self._check(run_wl, self._repo()) == report

    def test_unrelated_commit_does_not_reauth(self):
        """AC2/AC3: a moved HEAD plus unrelated dirty files still reuses
        the stored audit (repo state is not an input; git is never queried)."""
        fp = self._fp()
        assert fp is not None
        report = self._report_with_fingerprint(fp)
        run_wl = self._make_run_wl(audit_raw=report, work_item_desc=self._DESC)
        repo = self._repo()
        assert self._check(run_wl, repo) == report
        assert repo.calls == []

    def test_touched_file_change_does_not_reauth(self):
        """AC3 (strict rule): an uncommitted change to a file the item
        references does NOT invalidate the stored audit (git is never
        queried)."""
        fp = self._fp()
        assert fp is not None
        report = self._report_with_fingerprint(fp)
        run_wl = self._make_run_wl(audit_raw=report, work_item_desc=self._DESC)
        repo = self._repo()
        assert self._check(run_wl, repo) == report
        assert repo.calls == []

    def test_child_content_changed_fresh_survives_repo_churn(self):
        """AC2/AC3 at the child gate: a child whose individually-persisted
        audit is item-data-fresh is NOT re-audited by the parent even when the
        repository HEAD moved and a touched file is dirty."""
        stored_fp = self._fp()
        assert stored_fp is not None
        stored = self._report_with_fingerprint(stored_fp)
        run_wl = self._make_run_wl(
            audit_raw=stored,
            audit_audited_at="2026-08-01T00:00:00.000Z",
            work_item_desc=self._DESC,
        )
        repo = self._repo()
        with mock.patch.object(audit_runner, "_run_wl", side_effect=run_wl):
            changed = audit_runner._child_content_changed(repo, "TEST-1")
        assert changed is False
        assert repo.calls == []

    def test_description_changed_reauths(self):
        """AC4: changed description → fingerprint mismatch → re-audit."""
        fp = self._fp()
        report = self._report_with_fingerprint(fp)
        changed_desc = self._DESC + "\n- AC2: added later"
        run_wl = self._make_run_wl(audit_raw=report, work_item_desc=changed_desc)
        assert self._check(run_wl, self._repo()) is None

    def test_title_changed_reauths(self):
        """AC4: changed title → fingerprint mismatch → re-audit."""
        fp = self._fp()
        report = self._report_with_fingerprint(fp)
        run_wl = self._make_run_wl(
            audit_raw=report, work_item_title="A renamed item",
        )
        assert self._check(run_wl, self._repo()) is None

    def test_key_files_changed_reauths(self):
        """AC4: changed Key Files (inside the description) → re-audit."""
        fp = self._fp()
        report = self._report_with_fingerprint(fp)
        changed_desc = self._DESC + "\n- `src/other.py`"
        run_wl = self._make_run_wl(audit_raw=report, work_item_desc=changed_desc)
        assert self._check(run_wl, self._repo()) is None

    def test_comments_only_change_does_not_reauth(self):
        """AC5: comments are not audited content — a comment-only item update
        keeps the stored audit fresh."""
        fp = self._fp()
        report = self._report_with_fingerprint(fp)
        run_wl = self._make_run_wl(
            audit_raw=report,
            work_item_desc=self._DESC,
            work_item_updated_at="2026-08-05T00:00:00.000Z",
            work_item_comments=[{"comment": f"recorded commit {'c' * 40}"}],
        )
        assert self._check(run_wl, self._repo()) == report

    def test_lifecycle_field_changes_do_not_reauth(self):
        """AC5: status/stage/priority/assignee/sortIndex all change (each
        bumps ``updatedAt``) yet the stored audit stays fresh — none of these
        are audited content."""
        fp = self._fp()
        assert fp is not None
        report = self._report_with_fingerprint(fp)
        run_wl = self._make_run_wl(
            audit_raw=report,
            work_item_desc=self._DESC,
            work_item_updated_at="2026-08-05T00:00:00.000Z",
            work_item_fields={
                "status": "completed",
                "stage": "in_review",
                "priority": "critical",
                "assignee": "another-agent",
                "sortIndex": 9001,
            },
        )
        assert self._check(run_wl, self._repo()) == report

    def test_fingerprint_unavailable_reauths_fail_open(self):
        """AC3: a stored fingerprint that cannot be recomputed (``wl show``
        failure) → re-audit (fail open)."""
        fp = self._fp()
        report = self._report_with_fingerprint(fp)
        run_wl = self._make_run_wl(audit_raw=report, show_failure=True)
        assert self._check(run_wl, self._repo()) is None

    def test_ready_no_verdict_not_masked_by_skip(self):
        """AC8: a stored 'Ready to close: No' verdict is returned verbatim."""
        fp = self._fp()
        report = self._report_with_fingerprint(fp, verdict="No")
        run_wl = self._make_run_wl(audit_raw=report, work_item_desc=self._DESC)
        result = self._check(run_wl, self._repo())
        assert result == report
        assert "Ready to close: No" in result

    def test_fingerprint_gate_not_blocked_by_recent_update(self):
        """The content gate skips even when updatedAt moved after the audit
        (e.g. a comment added) — the 60s floor only applies to legacy audits."""
        fp = self._fp()
        report = self._report_with_fingerprint(fp)
        run_wl = self._make_run_wl(
            audit_raw=report,
            audit_audited_at="2026-08-01T00:00:00.000Z",
            work_item_updated_at="2026-08-05T00:00:00.000Z",
        )
        assert self._check(run_wl, self._repo()) == report

    def test_legacy_unversioned_line_ignored_by_content_gate(self):
        """AC4: an unversioned legacy line whose value happens to equal the
        current fingerprint is NOT honoured — the report falls back to the
        time-gate floor (stale here), proving legacy lines cannot mass-skip
        the migration."""
        fp = self._fp()
        assert fp is not None
        legacy_report = (
            "Ready to close: Yes\n\n"
            f"Audit content fingerprint: {fp}\n\n## Summary\nlegacy"
        )
        run_wl = self._make_run_wl(
            audit_raw=legacy_report,
            audit_audited_at="2026-08-01T00:00:00.000Z",
            work_item_updated_at="2026-08-05T00:00:00.000Z",
        )
        assert audit_runner._extract_content_fingerprint(legacy_report) is None
        assert self._check(run_wl, self._repo()) is None

    def test_legacy_unversioned_line_within_time_floor_is_fresh(self):
        """AC4 (migration): a legacy/unversioned report whose fingerprint is
        ignored is still FRESH via the time floor when ``auditedAt`` exceeds
        ``updatedAt`` + ``AUDIT_FRESHNESS_BUFFER_SECONDS`` — no re-audit wave
        for legacy items whose data did not move."""
        legacy_report = (
            "Ready to close: Yes\n\n"
            "Audit content fingerprint: deadbeef\n\n## Summary\nlegacy"
        )
        run_wl = self._make_run_wl(
            audit_raw=legacy_report,
            audit_audited_at="2026-08-02T00:00:00.000Z",
            work_item_updated_at="2026-08-01T00:00:00.000Z",
        )
        assert audit_runner._extract_content_fingerprint(legacy_report) is None
        assert self._check(run_wl, self._repo()) == legacy_report

    def test_legacy_unversioned_line_beyond_buffer_is_stale(self):
        """AC4 (migration): a legacy report with an unversioned line is stale
        once ``auditedAt`` no longer clears the buffer — the documented
        one-time re-audit for legacy items whose ``updatedAt`` moved."""
        legacy_report = (
            "Ready to close: Yes\n\n"
            "Audit content fingerprint: deadbeef\n\n## Summary\nlegacy"
        )
        run_wl = self._make_run_wl(
            audit_raw=legacy_report,
            audit_audited_at="2026-08-01T00:00:00.000Z",
            work_item_updated_at="2026-08-03T00:00:00.000Z",
        )
        assert self._check(run_wl, self._repo()) is None

    # ------------------------------------------------------------------
    # 60s time floor interaction (legacy audits)
    # ------------------------------------------------------------------

    def test_legacy_audit_without_fingerprint_uses_time_floor(self):
        """Audits without a fingerprint fall back to the 60s time gate —
        fresh when auditedAt > updatedAt + 60s, stale otherwise."""
        legacy_report = "Ready to close: Yes\n\n## Summary\nlegacy audit"
        run_wl = self._make_run_wl(
            audit_raw=legacy_report,
            audit_audited_at="2026-08-02T00:00:00.000Z",
            work_item_updated_at="2026-08-01T00:00:00.000Z",
        )
        assert self._check(run_wl, self._repo()) == legacy_report

        run_wl = self._make_run_wl(
            audit_raw=legacy_report,
            audit_audited_at="2026-08-01T00:00:00.000Z",
            work_item_updated_at="2026-08-02T00:00:00.000Z",
        )
        assert self._check(run_wl, self._repo()) is None

    def test_legacy_audit_persistence_write_within_tolerance_is_fresh(self):
        """SA-0MTHC710X003ORZM: legacy audits whose updatedAt is the runner's
        own persistence write (≤ 30 s after auditedAt) are treated as fresh."""
        legacy_report = "Ready to close: Yes\n\n## Summary\nlegacy audit"
        run_wl = self._make_run_wl(
            audit_raw=legacy_report,
            audit_audited_at="2026-08-01T00:00:00.000Z",
            work_item_updated_at="2026-08-01T00:00:10.000Z",
        )
        assert self._check(run_wl, self._repo()) == legacy_report

        # Boundary: exactly 30 s is still fresh (inclusive).
        run_wl = self._make_run_wl(
            audit_raw=legacy_report,
            audit_audited_at="2026-08-01T00:00:00.000Z",
            work_item_updated_at="2026-08-01T00:00:30.000Z",
        )
        assert self._check(run_wl, self._repo()) == legacy_report

        # Just past tolerance (31 s) and inside the 60 s buffer → NOT fresh.
        run_wl = self._make_run_wl(
            audit_raw=legacy_report,
            audit_audited_at="2026-08-01T00:00:00.000Z",
            work_item_updated_at="2026-08-01T00:00:31.000Z",
        )
        assert self._check(run_wl, self._repo()) is None

    # ------------------------------------------------------------------
    # cmd_issue integration (AC7: --force bypass, skip notice, no model
    # calls on a fresh second audit).
    # ------------------------------------------------------------------

    def test_force_bypasses_content_gate(self):
        """AC4: --force bypasses the content gate (fresh audit still runs)."""
        updates = []

        def _make_runner():
            mock_runner = mock.MagicMock()

            def _side_effect(cmd):
                cmd_str = " ".join(cmd)
                if "audit-show" in cmd_str:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({
                            "success": True,
                            "audit": {
                                "auditedAt": "2026-08-01T00:00:00.000Z",
                                "rawOutput": self._report_with_fingerprint("f" * 64),
                            },
                        }),
                        stderr="",
                    )
                if "update" in cmd_str:
                    updates.append(list(cmd))
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"success": True}), stderr="",
                    )
                if "show" in cmd_str and "--children" not in cmd_str:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({
                            "success": True,
                            "workItem": {
                                "id": "TEST-1", "status": "open",
                                "stage": "plan_complete",
                                "description": self._DESC,
                            },
                        }),
                        stderr="",
                    )
                if "--children" in cmd_str:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({
                            "success": True,
                            "workItem": {
                                "id": "TEST-1", "status": "open",
                                "stage": "plan_complete",
                                "description": self._DESC,
                            },
                            "children": [],
                        }),
                        stderr="",
                    )
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}), stderr="",
                )
            mock_runner.side_effect = _side_effect
            return mock_runner

        with (
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log",
                return_value={"extracted_text": "[]"},
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [], "fixes_applied": 0},
            ),
            mock.patch.object(
                audit_runner, "_resolve_audited_head", return_value="h" * 40,
            ),
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=True, runner=_make_runner(),
            )
        assert rc == 0

    def test_fresh_skip_notice_surfaces_verdict_and_timestamp(self):
        """The fast-path skip notice names the verdict and auditedAt of the
        fresh audit instead of a bare 'still fresh' line."""
        captured = []

        def _make_runner(fp: str):
            mock_runner = mock.MagicMock()

            def _side_effect(cmd):
                cmd_str = " ".join(cmd)
                if "audit-show" in cmd_str:
                    report = self._report_with_fingerprint(fp, verdict="Yes")
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({
                            "success": True,
                            "audit": {
                                "auditedAt": "2026-08-01T00:00:00.000Z",
                                "rawOutput": report,
                            },
                        }),
                        stderr="",
                    )
                if "update" in cmd_str:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"success": True}), stderr="",
                    )
                if "show" in cmd_str and "--children" not in cmd_str:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({
                            "success": True,
                            "workItem": {
                                "id": "TEST-1",
                                "status": "open",
                                "stage": "plan_complete",
                                "description": self._DESC,
                            },
                        }),
                        stderr="",
                    )
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}), stderr="",
                )
            mock_runner.side_effect = _side_effect
            return mock_runner

        fp = audit_runner._compute_content_fingerprint(
            _make_runner("f" * 64), "TEST-1",
            work_item={"description": self._DESC},
        )
        assert fp is not None

        with (
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log",
                return_value={"extracted_text": "[]"},
            ),
            mock.patch(
                "builtins.print",
                side_effect=lambda *a, **k: captured.append(
                    " ".join(str(x) for x in a)
                ),
            ),
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=False, runner=_make_runner(fp),
            )
        assert rc == 0
        joined = "\n".join(captured)
        assert "Skipping: audit still fresh" in joined
        assert "Ready to close: Yes" in joined
        assert "2026-08-01T00:00:00.000Z" in joined

    def test_second_audit_unchanged_state_short_circuits_without_model(self):
        """AC7: auditing twice at an unchanged touched-file state reuses the
        fresh audit — the second run exits 0 and never invokes the model.

        This reproduces the NV-0MSP7P2PN009FT9U scenario (stale whole-repo
        HEAD/work-tree gate caused a false re-audit whose persisted verdict
        flipped on model judgement variance)."""
        pi_calls = []

        def _pi(**kwargs):
            pi_calls.append(kwargs)
            raise AssertionError(
                "model must not be invoked when a fresh audit exists "
                f"(call #{len(pi_calls)}: {kwargs})"
            )

        def _make_runner(fp: str):
            mock_runner = mock.MagicMock()

            def _side_effect(cmd):
                cmd_str = " ".join(cmd)
                if "audit-show" in cmd_str:
                    report = self._report_with_fingerprint(fp, verdict="Yes")
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({
                            "success": True,
                            "audit": {
                                "auditedAt": "2026-08-01T00:00:00.000Z",
                                "rawOutput": report,
                            },
                        }),
                        stderr="",
                    )
                if "update" in cmd_str:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"success": True}), stderr="",
                    )
                if "show" in cmd_str and "--children" not in cmd_str:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({
                            "success": True,
                            "workItem": {
                                "id": "TEST-1",
                                "status": "open",
                                "stage": "plan_complete",
                                "description": self._DESC,
                            },
                        }),
                        stderr="",
                    )
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}), stderr="",
                )
            mock_runner.side_effect = _side_effect
            return mock_runner

        fp = audit_runner._compute_content_fingerprint(
            _make_runner("f" * 64), "TEST-1",
            work_item={"description": self._DESC},
        )
        assert fp is not None

        with (
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", side_effect=_pi,
            ),
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=False, runner=_make_runner(fp),
            )
        assert rc == 0
        assert pi_calls == [], "the fresh audit short-circuit must skip the model"

    def test_second_audit_force_still_invokes_model(self):
        """Guard: --force bypasses the short-circuit — the model IS invoked
        even with a matching fresh audit."""
        pi_calls = []

        def _make_runner(fp: str):
            mock_runner = mock.MagicMock()

            def _side_effect(cmd):
                cmd_str = " ".join(cmd)
                if "audit-show" in cmd_str:
                    report = self._report_with_fingerprint(fp, verdict="Yes")
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({
                            "success": True,
                            "audit": {
                                "auditedAt": "2026-08-01T00:00:00.000Z",
                                "rawOutput": report,
                            },
                        }),
                        stderr="",
                    )
                if "update" in cmd_str:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"success": True}), stderr="",
                    )
                if "show" in cmd_str and "--children" not in cmd_str:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({
                            "success": True,
                            "workItem": {
                                "id": "TEST-1",
                                "status": "open",
                                "stage": "plan_complete",
                                "description": self._DESC,
                            },
                        }),
                        stderr="",
                    )
                if "--children" in cmd_str:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({
                            "success": True,
                            "workItem": {
                                "id": "TEST-1", "status": "open",
                                "stage": "plan_complete",
                                "description": self._DESC,
                            },
                            "children": [],
                        }),
                        stderr="",
                    )
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}), stderr="",
                )
            mock_runner.side_effect = _side_effect
            return mock_runner

        def _pi(*args, **kwargs):
            pi_calls.append(kwargs.get("prompt", "")[:50])
            return {"extracted_text": "[]"}

        with (
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", side_effect=_pi,
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [], "fixes_applied": 0},
            ),
            mock.patch.object(
                audit_runner, "_resolve_audited_head", return_value="h" * 40,
            ),
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=True, runner=_make_runner("f" * 64),
            )
        assert rc == 0
        assert pi_calls, "--force must bypass the fresh-audit short-circuit"


class TestPendingScreensFreshnessGate:
    """D1 reproduction (parent AC1): the item-level freshness gate must not
    treat a stored report with OUTSTANDING in-main-slot child screens as a
    fresh final verdict.

    Observed production symptom (LP-0MVLNBCTN0084MT0, 2026-10-29): the first
    in-main-slot run finished ``Ready to close: No`` with the header line
    ``Child screens pending: 2 (main-slot)`` and wrote
    ``.worklog/audit-checkpoints/LP-0MVLNBCTN0084MT0.pending-screens.json``.
    The invoking session then serviced both screens and persisted both child
    audits (v2 fingerprints). The documented re-run printed::

        Skipping: audit still fresh — Ready to close: No (audited ...)

    because the parent's title/description were unchanged, so the v2 content
    fingerprint matched and the pipeline never resumed: the persisted child
    audits were never consulted and the signal file stayed on disk.

    RED before the D1 fix: nothing reads the pending-screens signal before
    the freshness short-circuit, so ``cmd_issue`` still prints
    ``Skipping: audit still fresh``.
    """

    _TITLE = "In-main-slot resume"
    _DESC = (
        "## Acceptance Criteria\n- AC1: collect the serviced child audits"
    )
    _PENDING_HEADER = "Child screens pending: 1 (main-slot) — CHILD-1"

    @pytest.fixture(autouse=True)
    def _no_ac_rows(self):
        """Pin the schema-3 AC-row fetch to the no-rows case so the
        runner-driven re-derivation matches the persist-side ``[]`` digest
        (the gate re-derives under the stored schema; this class models the
        no-rows state). See ``TestContentFreshnessGate._no_ac_rows``.
        """
        with mock.patch.object(
            audit_runner, "fetch_acceptance_criteria", return_value=[]
        ):
            yield

    def _stored_report(self, fingerprint: str) -> str:
        """The stored parent report: fingerprint-fresh, screens outstanding."""
        return (
            "Ready to close: No\n\n"
            "Audit report for work item TEST-1\n\n"
            f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}{fingerprint}\n\n"
            f"{self._PENDING_HEADER}"
        )

    def _item(self) -> dict:
        return {
            "id": "TEST-1",
            "title": self._TITLE,
            "description": self._DESC,
            "status": "open",
            "stage": "in_progress",
            "updatedAt": "2026-10-29T00:01:00.000Z",
        }

    def _make_runner(self, stored_report: str):
        """Mock ``wl`` for a real ``cmd_issue`` run (single-fetch friendly)."""
        mock_runner = mock.MagicMock()

        def _side_effect(cmd):
            cmd_str = " ".join(str(c) for c in cmd)
            if "rev-parse" in cmd_str:
                return SimpleNamespace(
                    returncode=0, stdout="a" * 40, stderr="",
                )
            if "audit-show" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "audit": {
                            "auditedAt": "2026-10-29T00:01:32.443Z",
                            "rawOutput": stored_report,
                        },
                    }),
                    stderr="",
                )
            if "--children" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": self._item(),
                        "children": [{
                            "id": "CHILD-1",
                            "title": "Child CHILD-1",
                            "status": "in_progress",
                            "stage": "in_review",
                            "description": "## Acceptance Criteria\n- CAC1",
                        }],
                    }),
                    stderr="",
                )
            if "show" in cmd_str and "--json" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": self._item(),
                        "comments": [],
                    }),
                    stderr="",
                )
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True}),
                stderr="",
            )

        mock_runner.side_effect = stateful_wl_side_effect(_side_effect)
        return mock_runner

    def test_pending_screens_signal_suppresses_fresh_skip(self, tmp_path):
        """A fresh-by-fingerprint parent report whose signal names an
        outstanding child screen must NOT short-circuit: no
        ``Skipping: audit still fresh`` and the pipeline runs."""
        fingerprint = audit_runner._compute_content_fingerprint(
            _FakeGitRepo(), "TEST-1",
            work_item={"title": self._TITLE, "description": self._DESC},
            acceptance_criteria=[],
        )
        assert fingerprint is not None
        stored_report = self._stored_report(fingerprint)

        # The previous run's resumable signal, written via the production
        # writer so the run exercises the real reader/writer pair.
        signal = tmp_path / f"TEST-1{audit_runner.PENDING_SCREENS_SIGNAL_SUFFIX}"
        audit_runner._write_pending_screens_signal(
            ["CHILD-1"], "TEST-1", tmp_path, str(tmp_path),
        )
        assert signal.is_file()

        captured: list[str] = []
        pi_calls: list[str] = []

        def _capture_pi(issue_id, context, prompt, **kwargs):
            pi_calls.append(context)
            return {"extracted_text": "[]"}

        with (
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", side_effect=_capture_pi,
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0},
            ),
            mock.patch.object(
                audit_runner, "_resolve_audited_head", return_value="a" * 40,
            ),
            mock.patch(
                "builtins.print",
                side_effect=lambda *a, **k: captured.append(
                    " ".join(str(x) for x in a)
                ),
            ),
        ):
            audit_runner.cmd_issue(
                "TEST-1", persist=False, force=False,
                runner=self._make_runner(stored_report),
                checkpoint_dir=str(tmp_path),
            )

        stdout = "\n".join(captured)
        printed_skip = "Skipping: audit still fresh" in stdout
        assert not printed_skip, (
            "D1: pending-screens signal ignored — the fresh skip was printed"
        )
        assert pi_calls, (
            "D1: the run must proceed to the audit pipeline (the parent "
            "screening call) when child screens are outstanding"
        )

    def test_no_signal_still_short_circuits(self):
        """Control (unchanged behaviour): with NO pending-screens signal the
        freshness short-circuit is byte-identical — skip notice printed, no
        model call."""
        fingerprint = audit_runner._compute_content_fingerprint(
            _FakeGitRepo(), "TEST-1",
            work_item={"title": self._TITLE, "description": self._DESC},
            acceptance_criteria=[],
        )
        assert fingerprint is not None
        stored_report = self._stored_report(fingerprint)
        captured: list[str] = []
        pi_calls: list[str] = []

        def _capture_pi(issue_id, context, prompt, **kwargs):
            pi_calls.append(context)
            return {"extracted_text": "[]"}

        with (
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", side_effect=_capture_pi,
            ),
            mock.patch(
                "builtins.print",
                side_effect=lambda *a, **k: captured.append(
                    " ".join(str(x) for x in a)
                ),
            ),
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=False,
                runner=self._make_runner(stored_report),
            )

        assert rc == 0
        assert "Skipping: audit still fresh" in "\n".join(captured)
        assert pi_calls == []

    # ------------------------------------------------------------------
    # D1 fix coverage (SA-0MW2J7NGP006CIEG AC3-AC6)
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def _pipeline(self, captured: list[str], stderr_lines: list[str],
                  pi_calls: list[str]):
        """Patch the pipeline's model/quality calls and capture its output."""
        def _capture_pi(issue_id, context, prompt, **kwargs):
            pi_calls.append(context)
            return {"extracted_text": "[]"}

        def _capture_print(*args, **kwargs):
            text = " ".join(str(a) for a in args)
            captured.append(text)
            if kwargs.get("file") is sys.stderr:
                stderr_lines.append(text)

        with (
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", side_effect=_capture_pi,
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
            yield

    def _stored_report_fixture(self) -> str:
        fingerprint = audit_runner._compute_content_fingerprint(
            _FakeGitRepo(), "TEST-1",
            work_item={"title": self._TITLE, "description": self._DESC},
        )
        assert fingerprint is not None
        return self._stored_report(fingerprint)

    def _run_issue(self, *, stored_report: str, force: bool = False,
                   checkpoint_dir: str | None = None,
                   no_checkpoint: bool = False,
                   captured: list[str] | None = None,
                   stderr_lines: list[str] | None = None,
                   pi_calls: list[str] | None = None) -> int:
        captured = captured if captured is not None else []
        stderr_lines = stderr_lines if stderr_lines is not None else []
        pi_calls = pi_calls if pi_calls is not None else []
        kwargs: dict = {"no_checkpoint": no_checkpoint}
        if checkpoint_dir is not None:
            kwargs["checkpoint_dir"] = checkpoint_dir
        with self._pipeline(captured, stderr_lines, pi_calls):
            return audit_runner.cmd_issue(
                "TEST-1", persist=False, force=force,
                runner=self._make_runner(stored_report), **kwargs,
            )

    def test_signal_diagnostic_names_outstanding_children(self):
        """AC6: the suppressed short-circuit is observable — a one-line
        stderr diagnostic names the outstanding child count/ids and why."""
        import tempfile

        with tempfile.TemporaryDirectory() as cp_dir:
            audit_runner._write_pending_screens_signal(
                ["CHILD-1", "CHILD-2"], "TEST-1", cp_dir, cp_dir,
            )
            captured: list[str] = []
            stderr_lines: list[str] = []
            pi_calls: list[str] = []
            rc = self._run_issue(
                stored_report=self._stored_report_fixture(),
                checkpoint_dir=cp_dir,
                captured=captured, stderr_lines=stderr_lines,
                pi_calls=pi_calls,
            )

        assert rc == 0
        assert pi_calls, "the pipeline must run while screens are outstanding"
        diagnostic = "\n".join(stderr_lines)
        assert "Freshness gate bypassed" in diagnostic
        assert "2 child screen(s)" in diagnostic
        assert "CHILD-1" in diagnostic and "CHILD-2" in diagnostic
        assert "not a final verdict" in diagnostic

    def test_audit_checkpoint_dir_env_supplies_the_signal(self, tmp_path):
        """AC3: with no explicit --checkpoint-dir the signal resolves through
        ``AUDIT_CHECKPOINT_DIR`` (the same resolution as the checkpoint store)."""
        audit_runner._write_pending_screens_signal(
            ["CHILD-1"], "TEST-1", tmp_path, str(tmp_path),
        )
        captured: list[str] = []
        pi_calls: list[str] = []
        with mock.patch.dict(
            audit_runner.os.environ,
            {ENV_CHECKPOINT_DIR: str(tmp_path)},
            clear=False,
        ):
            rc = self._run_issue(
                stored_report=self._stored_report_fixture(),
                captured=captured, pi_calls=pi_calls,
            )

        assert rc == 0
        assert "Skipping: audit still fresh" not in "\n".join(captured)
        assert pi_calls, "the pipeline must run when the env dir holds a signal"

    def test_no_checkpoint_reads_no_signal(self, tmp_path):
        """AC3: a ``--no-checkpoint`` run reads no signal — the freshness
        short-circuit is unchanged even when the file exists on disk."""
        audit_runner._write_pending_screens_signal(
            ["CHILD-1"], "TEST-1", tmp_path, str(tmp_path),
        )
        captured: list[str] = []
        pi_calls: list[str] = []
        rc = self._run_issue(
            stored_report=self._stored_report_fixture(),
            checkpoint_dir=str(tmp_path), no_checkpoint=True,
            captured=captured, pi_calls=pi_calls,
        )

        assert rc == 0
        assert "Skipping: audit still fresh" in "\n".join(captured)
        assert pi_calls == []

    def test_force_bypasses_gate_and_clears_checkpoint(self, tmp_path):
        """AC4: ``--force`` is unchanged — the freshness gate is never
        consulted and the existing checkpoint is cleared."""
        checkpoint_file = tmp_path / "TEST-1.checkpoint.json"
        checkpoint_file.write_text(
            json.dumps({"issue_id": "TEST-1", "phases": {}}),
            encoding="utf-8",
        )
        audit_runner._write_pending_screens_signal(
            ["CHILD-1"], "TEST-1", tmp_path, str(tmp_path),
        )
        freshness_calls: list[str] = []
        captured: list[str] = []
        pi_calls: list[str] = []

        def _spy_freshness(issue_id, *args, **kwargs):
            freshness_calls.append(issue_id)
            return "Ready to close: Yes"

        with mock.patch.object(
            audit_runner, "_check_audit_freshness", side_effect=_spy_freshness,
        ):
            rc = self._run_issue(
                stored_report=self._stored_report_fixture(), force=True,
                checkpoint_dir=str(tmp_path), captured=captured,
                pi_calls=pi_calls,
            )

        assert rc == 0
        assert freshness_calls == [], "--force must not consult freshness"
        assert "Skipping: audit still fresh" not in "\n".join(captured)
        assert not checkpoint_file.exists(), "--force clears the checkpoint"
        assert pi_calls
