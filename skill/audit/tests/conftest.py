"""Shared fixtures for the audit skill test suite.

The pre-flight full-suite cache gate (SA-0MSQ72BVV0011SRU) makes
``cmd_issue`` exit non-zero before any Phase 1 pi call when the per-repo
test cache holds no green full-suite run at HEAD and no ``--run-tests`` /
``--green-run`` opt-out was given. Audit flow tests that do not exercise
the gate would otherwise hit the REAL per-repo cache, making them
environment-dependent (green only when a suite run happens to be cached at
the test run's git state).

The autouse fixture below patches ``query_cached`` to serve a green entry
by default so flow tests proceed deterministically; tests that exercise
cache behavior (the gate matrix, auto-verification diagnostics) override
it with their own ``mock.patch.object(audit_runner, "query_cached", ...)``
— the inner patch wins while active.
"""
from __future__ import annotations

# Bootstrap: add skills root to sys.path for top-level package imports
import sys
from pathlib import Path

_AUDIT_TEST_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_AUDIT_TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(_AUDIT_TEST_ROOT))

from unittest import mock

import pytest
from audit.scripts import audit_runner

_GREEN_CACHE_ENTRY = {
    "stdout": "5 passed in 0.03s",
    "stderr": "",
    "exit_code": 0,
    "completed_at": 1000.0,
    "command": "pytest -q -r a --disable-warnings",
    "git_state": "fingerprint",
    "cached": True,
}


@pytest.fixture(autouse=True)
def _default_green_full_suite_cache():
    """Serve a green full-suite cache entry by default (see module docstring)."""
    with mock.patch.object(
        audit_runner, "query_cached", return_value=_GREEN_CACHE_ENTRY
    ):
        yield


@pytest.fixture(autouse=True)
def _isolated_pi_session_dir(tmp_path_factory):
    """Redirect ``PI_CODING_AGENT_SESSION_DIR`` to an isolated temp dir.

    ``audit_runner.main()`` prunes stale ``audit-*`` sessions after every
    ``issue``/``project`` run (SA-0MSNYWMJJ002CIJ7). Tests that call
    ``main()`` (or ``cmd_issue``/``cmd_project``) would otherwise scan —
    and potentially delete from — the operator's real
    ``~/.pi/agent/sessions/`` store. Pointing the env var at a per-run
    temp directory keeps the suite hermetic; tests that exercise session-dir
    resolution override the env var directly with their own patch.
    """
    isolated = tmp_path_factory.mktemp("pi-sessions")
    with mock.patch.dict(
        audit_runner.os.environ,
        {audit_runner.ENV_PI_SESSION_DIR: str(isolated)},
        clear=False,
    ):
        yield isolated


@pytest.fixture(autouse=True)
def _default_separate_process_child_audits():
    """Pin the separate-process child-audit path for pre-gate tests.

    The child-audit execution mode is config-gated (SA-0MT2XRGEU0009QRE):
    ``AUDIT_CHILD_IN_MAIN_SLOT`` env var / ``--child-in-main-slot`` CLI
    flag, default ``true`` (in-main-slot mode — child Phase-1 AC screens
    and Phase-2 child deep analysis run in the main LLM slot with no new
    pi subprocess session per child). The pre-existing audit tests were
    written against the separate-process path (a pi subprocess per child)
    and assert that behavior (e.g. one pi call per pending child), so the
    suite pins the env var to ``false`` here; the new in-main-slot mode is
    covered by dedicated tests (test_audit_runner_child_in_main_slot.py)
    that pass ``child_in_main_slot=True`` / set the env var explicitly.
    """
    with mock.patch.dict(
        audit_runner.os.environ,
        {audit_runner.AUDIT_CHILD_IN_MAIN_SLOT_ENV: "false"},
        clear=False,
    ):
        yield


@pytest.fixture(autouse=True)
def _default_resolvable_ownership(tmp_path_factory):
    """Resolve undeterminable ownership to the launch project root, and
    isolate the sibling prefix scan so stale sibling worklogs cannot hijack
    synthetic test ids (SA-0MUIMLPLH006TKY1).

    The undeterminable-ownership abort (SA-0MSLLGDW00098UCC) makes
    ``cmd_issue`` exit non-zero when the owning project root cannot be
    determined (no --worklog-dir, unknown item prefix, no sibling match).
    Flow tests that don't exercise ownership resolution (they audit the
    synthetic id "TEST-1" without a worklog or a patched sibling scan)
    would otherwise abort for reasons unrelated to what they test. This
    autouse fixture resolves unknown prefixes to ``TARGET_PROJECT_ROOT``
    — the launch cwd's project root — preserving the legacy fail-open
    behavior for those flows.

    It additionally redirects ``SIBLING_SCAN_ROOT`` to an empty isolated
    directory. The default scan root is ``REPO_ROOT.parent``; a stale
    ``TEST``-prefixed sibling worklog left behind on the host (e.g.
    ``/tmp/wlfields-test``) therefore matched the synthetic ``TEST-1`` id
    and made the launch-context guard reject the item — an
    environment-dependent failure (incident: SA-0MUIMLPLH006TKY1). An empty
    scan root guarantees flow tests never resolve host artifacts.

    Tests that DO exercise ownership resolution (the launch-context suite)
    override the scan root and/or resolver with their own ``mock.patch``
    — the inner patch wins while active.
    """
    real_resolve = audit_runner._resolve_owning_project_root

    def _resolvable(issue_id, worklog_dir=None):
        root = real_resolve(issue_id, worklog_dir=worklog_dir)
        if root is not None:
            return root
        return audit_runner.TARGET_PROJECT_ROOT

    isolated_scan_root = tmp_path_factory.mktemp("isolated-sibling-scan")
    with (
        mock.patch(
            "shared.status_lifecycle.SIBLING_SCAN_ROOT", isolated_scan_root
        ),
        mock.patch.object(
            audit_runner, "_resolve_owning_project_root", side_effect=_resolvable
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _neutralise_execution_worktree_git():
    """Keep flow tests hermetic against the AC1/AC2 git helpers.

    SA-0MW4ZRLSI005PHL6 adds two git-heavy steps to ``_phase_gate``: it
    resolves a fresh origin/dev **execution worktree** and runs an
    **ahead/divergent** guard against the audited checkout. Flow tests that
    audit a synthetic id resolve their owning root to the live framework
    checkout (see ``_default_resolvable_ownership`` above) and use the
    default real-git runner, so those steps would create/remove real
    worktrees in the live repository — and, inside the ``implement.py
    finish`` gate, inherit its exported ``GIT_INDEX_FILE`` (SA-0MVWQ4FZ4003S0GE).

    Neutralise the three helpers here so every flow test stays hermetic and
    deterministic. The dedicated ``test_audit_runner_contaminated_launch.py``
    (and the two audit-base-freshness tests in
    ``test_audit_runner_check_freshness.py``) re-enable the real functions via
    their own module-scoped autouse fixture to exercise the real behaviour
    against an offline ``git_sandbox`` fixture.
    """
    with (
        mock.patch.object(
            audit_runner, "_create_execution_worktree",
            return_value=(None, "test: execution worktree disabled"),
        ),
        mock.patch.object(
            audit_runner, "_remove_execution_worktree", return_value=None,
        ),
        mock.patch.object(
            audit_runner, "_launch_checkout_divergence",
            return_value=(False, [], ""),
        ),
        # SA-0MXL2DU2X0076MVO: the orphan reaper scans
        # ``<host>/.worklog/worktrees`` — for a flow test that resolves the
        # live framework checkout as its owning root that is the REAL
        # worktree root, so a real reaper would mutate the host repository
        # mid-suite. Neutralise it to an empty report; the dedicated
        # ``test_audit_runner_exec_worktree_reaper.py`` re-enables the real
        # function against an offline git sandbox.
        mock.patch.object(
            audit_runner, "_reap_orphaned_execution_worktrees",
            return_value={
                "reaped": [], "skipped": [], "errors": [], "pruned": False,
            },
        ),
    ):
        yield


@pytest.fixture(scope="session")
def schema3_fingerprint_fixture():
    """The recorded schema-3 fingerprint payload as one shared object.

    Session-scoped so every schema-3 digest test and the cross-repo parity
    test assert against one recorded payload (title, description, ordered AC
    rows with non-ASCII text, expected canonical JSON and sha256). The
    fixture is a read-only data contract: no test mutates it; a test that
    needs a perturbed payload deep-copies it first.
    """
    from audit.tests.wl_helpers import load_schema3_fixture

    return load_schema3_fixture()


@pytest.fixture(scope="session")
def context_hub_availability():
    """ContextHub's TypeScript fingerprint tooling, discovered once.

    Delegates to ``audit.tests.wl_helpers.discover_context_hub``, which never
    raises: a missing repository or tooling yields ``available is False``.
    The cross-repo parity test (SA-0MX1UR45P0052NAN) skips only on that, so a
    present implementation always makes the comparison run and fail loudly on
    a digest mismatch rather than skipping.
    """
    from audit.tests.wl_helpers import discover_context_hub

    return discover_context_hub()
