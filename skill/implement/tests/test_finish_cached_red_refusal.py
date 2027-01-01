"""Regression: cached-red fail-fast on an unchanged finish retry.

Covers parent AC 1 (SA-0MXWIFNKI009T7OP): an explicit ``implement.py finish``
retry on an unchanged tree whose full-suite verdict is already cached **red**
must refuse immediately — zero suite executions, zero build, and a message
naming the override — instead of silently replaying the cached red as if it
were a fresh attempt.

Pinned contract for the implementation child (SA-0MY305LUY004GLJL)
------------------------------------------------------------------
Red-first tests, authored before the behaviour lands. Tests marked
``@pytest.mark.xfail(strict=True)`` pin the desired contract today: remove the
markers when the gate hardening lands — a strict XPASS is the designed
reminder, because the suite must never stay green by accident.

* **Refusal shape.** With a cached red full-suite verdict for the unchanged
  would-be-commit tree, ``phase_finish`` returns ``success=False`` *before*
  the build step and *before* the test gate runs: ``run_build`` and
  ``run_gate_suite`` are never invoked, no ``steps.tests`` attempt is
  recorded, and no commit or push happens.
* **Override hint.** The refusal report names both override spellings:
  ``--force-rerun`` and ``--no-cache``.
* **Override path.** ``phase_finish(..., no_cache=True)`` accepts a bypass
  keyword; the CLI exposes ``--no-cache`` and its transport alias
  ``--force-rerun`` as the **same** argparse option (shared ``dest``), and the
  bypassed finish really executes the suite (the recorded attempt carries
  ``cached=False``).
* **Infrastructure failures are never deterministic reds.** A gate failure
  classified by the shared ``_gate_failure_kind`` seam as infrastructure
  (``slot_contention`` / ``killed`` / ``timeout`` / ``infrastructure``) is
  neither stored nor served as an ordinary deterministic red verdict: a
  second finish on the same unchanged tree re-executes the suite instead of
  serving the cached failure.

Hermetic by construction: temp git repositories (``git_sandbox`` factories)
plus the shared stubbed-finish-boundaries harness from
``test_finish_gate_commit_tree`` — no real worklog, no real main checkout, no
network. Seams reused rather than duplicated: ``_gate_failure_kind`` for
classification and ``test_cache.run_cached`` (which owns the ``force`` /
``no_cache`` bypass semantics).
"""

from __future__ import annotations

import contextlib
import inspect
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

import test_cache
from shared import git_sandbox as gs

from skill.implement.scripts import implement
from skill.implement.tests.test_finish_gate_commit_tree import (
    _stubbed_finish_boundaries,
)

#: Failures classified as infrastructure by the shared seam — never a
#: deterministic red verdict for the tree.
_INFRA_KINDS = frozenset(
    {
        implement.GATE_FAILURE_SLOT_CONTENTION,
        implement.GATE_FAILURE_TIMEOUT,
        implement.GATE_FAILURE_KILLED,
        implement.GATE_FAILURE_INFRASTRUCTURE,
    }
)

#: The cache-bypass spellings the refusal message must name.
_OVERRIDE_FLAGS = ("--force-rerun", "--no-cache")


# ---------------------------------------------------------------------------
# Fixtures: hermetic repos and the observable finish harness
# ---------------------------------------------------------------------------


def _build_red_suite_repo(tmp_path: Path) -> Path:
    """A hermetic *committed* repo whose pytest suite fails.

    Committed and clean, so the would-be-commit tree the finish gate
    fingerprints is exactly ``HEAD^{tree}`` — the tree a cached red verdict
    is seeded against.
    """
    repo = gs.init_repo(tmp_path / "cached-red-repo", default_branch="dev")
    (repo / ".gitignore").write_text(
        "__pycache__/\n.pytest_cache/\n.worklog/\n", encoding="utf-8"
    )
    (repo / "README.md").write_text("# Cached-red fixture\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_red.py").write_text(
        "def test_boom():\n    assert False\n", encoding="utf-8"
    )
    gs.commit_all(repo, "seed red-suite fixture")
    return repo


def _build_infra_suite_repo(tmp_path: Path) -> Path:
    """A hermetic *committed* repo whose suite command kills itself.

    The pinned ``suiteCommands`` entry is a shell that SIGKILLs itself, so the
    canonical guarded runner reports a negative return code — classified by
    ``_gate_failure_kind`` as ``killed`` (an infrastructure condition, never a
    code failure).
    """
    repo = gs.init_repo(tmp_path / "infra-suite-repo", default_branch="dev")
    (repo / ".gitignore").write_text(
        "__pycache__/\n.pytest_cache/\n.worklog/\n", encoding="utf-8"
    )
    (repo / "README.md").write_text("# Infra-kill fixture\n", encoding="utf-8")
    (repo / ".pi").mkdir()
    (repo / ".pi" / "test-config.json").write_text(
        json.dumps({"suiteCommands": ["sh -c 'kill -KILL $$'"]}), encoding="utf-8"
    )
    gs.commit_all(repo, "seed infra-kill fixture")
    return repo


def _head_tree(repo: Path) -> str:
    """The tree SHA a clean committed worktree stages — ``HEAD^{tree}``."""
    return gs.run_git(repo, ["rev-parse", "HEAD^{tree}"], check=True).stdout.strip()


def _single_full_suite_command(repo: Path) -> str:
    """The one full-suite command the gate resolves for the fixture repo."""
    commands = implement._resolve_full_suite_commands(str(repo))
    assert len(commands) == 1, commands
    return commands[0]


def _seed_cached_red(repo: Path) -> dict:
    """Record a genuine red full-suite verdict keyed on the fixture's tree.

    Mirrors the state an earlier failed finish leaves behind: the tree-bound
    entry exists within the short failed-run TTL, so the next finish is a
    *retry on an unchanged tree with a cached red verdict*.
    """
    tree = _head_tree(repo)
    entry = test_cache.run_cached(
        _single_full_suite_command(repo),
        cwd=str(repo),
        fingerprint=tree,
        force=True,
    )
    assert entry["exit_code"] != 0, entry
    return entry


@contextlib.contextmanager
def _observe_finish_boundaries(repo: Path, tmp_path: Path):
    """Drive ``phase_finish`` with every boundary stubbed *and* observed.

    Nests observers over the shared stubbed-finish-boundaries harness so the
    test asserts on what the real ``phase_finish`` did — the build boundary,
    the gate entry point, commit/push and the work-item status writer — while
    the real decide-and-report logic (and, where not bypassed, the real test
    gate and cache) runs unpatched.

    Yields:
        A ``calls`` dict: ``build`` / ``gate_suite`` / ``commit`` / ``push``
        invocation counts, ``status_updates`` recorded on the work item and
        ``gate_results`` — the raw gate results returned by ``run_gate_suite``.
    """
    calls: dict[str, object] = {
        "build": 0,
        "gate_suite": 0,
        "commit": 0,
        "push": 0,
        "status_updates": [],
        "gate_results": [],
    }
    real_gate_suite = implement.run_gate_suite

    def _build(cwd):
        calls["build"] += 1
        return {"success": True, "stdout": "", "stderr": "", "exit_code": 0, "skipped": True}

    def _gate_suite(cwd, scope="changed", base_ref=None):
        calls["gate_suite"] += 1
        result, summary = real_gate_suite(cwd, scope=scope, base_ref=base_ref)
        calls["gate_results"].append(result)
        return result, summary

    def _commit(*args, **kwargs):
        calls["commit"] += 1
        return True

    def _push(*args, **kwargs):
        calls["push"] += 1
        return True

    def _status_update(work_item_id, status, **kwargs):
        calls["status_updates"].append((work_item_id, status))

    with _stubbed_finish_boundaries(repo, tmp_path):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(implement, "run_build", side_effect=_build))
            stack.enter_context(patch.object(implement, "run_gate_suite", side_effect=_gate_suite))
            stack.enter_context(patch.object(implement, "git_commit", side_effect=_commit))
            stack.enter_context(patch.object(implement, "git_push_to_dev", side_effect=_push))
            stack.enter_context(
                patch.object(
                    implement.StatusLifecycle, "update_status", side_effect=_status_update
                )
            )
            # The shared harness stubs ``query_cached`` green for its own
            # post-push case; the refusal must see the real cache, so restore
            # the real read-only query.
            stack.enter_context(patch.object(implement, "query_cached", test_cache.query_cached))
            yield calls


# ---------------------------------------------------------------------------
# AC5 / AC4 seam: classification reuses ``_gate_failure_kind`` — green today
# ---------------------------------------------------------------------------


def _gate_result(**overrides) -> dict:
    """A minimal gate result dict shaped like ``_finalize_test_result`` output."""
    base = {
        "success": False,
        "failures": [],
        "notices": [],
        "notice_codes": [],
        "exit_code": 1,
        "skipped": False,
        "tooling": "suite",
        "scope": "full",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    "result",
    [
        _gate_result(notice_codes=["slot_busy"]),
        _gate_result(notice_codes=["killed"]),
        _gate_result(notice_codes=["suite_timeout"]),
        _gate_result(exit_code=-9, notice_codes=["killed"]),
    ],
)
def test_infrastructure_results_classify_through_the_shared_seam(result):
    """Infrastructure outcomes are classified by ``_gate_failure_kind``."""
    assert implement._gate_failure_kind(result) in _INFRA_KINDS, result


def test_genuine_test_failure_classifies_as_test_failure():
    """A structured failure is never mistaken for infrastructure."""
    result = _gate_result(failures=["tests/test_red.py::test_boom"], exit_code=1)
    assert implement._gate_failure_kind(result) == implement.GATE_FAILURE_TESTS


def test_seeded_red_verdict_is_served_for_the_unchanged_tree(tmp_path):
    """The harness seeds a real tree-bound red entry that the cache serves.

    Documents the premise of every refusal test below: a red verdict already
    exists for the unchanged tree, and ``run_cached`` serves it without
    executing the suite.
    """
    repo = _build_red_suite_repo(tmp_path)
    _seed_cached_red(repo)
    tree = _head_tree(repo)

    def _explode(command, cwd, timeout):  # pragma: no cover - must not run
        raise AssertionError("cached red verdict was re-executed")

    served = test_cache.run_cached(
        _single_full_suite_command(repo),
        cwd=str(repo),
        fingerprint=tree,
        runner=_explode,
    )
    assert served["cached"] is True, served
    assert served["exit_code"] != 0, served


# ---------------------------------------------------------------------------
# AC1 / AC2 — cached-red finish retry refuses fast, without side effects
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="SA-0MY305LUY004GLJL: cached-red fail-fast refusal not implemented yet",
)
def test_cached_red_finish_retry_refuses_fast_with_override_hint(tmp_path, monkeypatch):
    """Retry on an unchanged tree with a cached red refuses before build/gate.

    Zero suite executions, zero build invocation, and a message naming the
    override flags — never a silent replay of the cached red.
    """
    monkeypatch.delenv("IMPLEMENT_TEST_COMMAND", raising=False)
    repo = _build_red_suite_repo(tmp_path)
    _seed_cached_red(repo)

    with _observe_finish_boundaries(repo, tmp_path) as calls:
        report = implement.phase_finish("SA-TEST", json_output=True, no_refactor=True)

    assert report["success"] is False, report
    assert calls["build"] == 0, "the refusal entered the build path"
    assert calls["gate_suite"] == 0, "the cached red was replayed through the gate"
    assert not (report.get("steps") or {}).get("tests"), report

    text = json.dumps(report)
    for flag in _OVERRIDE_FLAGS:
        assert flag in text, f"refusal message does not name {flag}: {text}"


@pytest.mark.xfail(
    strict=True,
    reason="SA-0MY305LUY004GLJL: cached-red fail-fast refusal not implemented yet",
)
def test_cached_red_refusal_never_mutates_the_item_or_pushes(tmp_path, monkeypatch):
    """The refusal leaves the work item untouched and pushes nothing."""
    monkeypatch.delenv("IMPLEMENT_TEST_COMMAND", raising=False)
    repo = _build_red_suite_repo(tmp_path)
    _seed_cached_red(repo)

    with _observe_finish_boundaries(repo, tmp_path) as calls:
        report = implement.phase_finish("SA-TEST", json_output=True, no_refactor=True)

    assert report["success"] is False, report
    assert calls["status_updates"] == [], calls["status_updates"]
    assert calls["commit"] == 0, "the refusal committed the tree"
    assert calls["push"] == 0, "the refusal pushed to dev"
    assert calls["build"] == 0 and calls["gate_suite"] == 0, calls


# ---------------------------------------------------------------------------
# AC3 — the override bypasses the cached red and re-executes the suite
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="SA-0MY305LUY004GLJL: --no-cache / --force-rerun bypass not implemented yet",
)
def test_no_cache_finish_override_reexecutes_the_suite(tmp_path, monkeypatch):
    """``no_cache=True`` bypasses the cached red and really runs the suite."""
    monkeypatch.delenv("IMPLEMENT_TEST_COMMAND", raising=False)
    repo = _build_red_suite_repo(tmp_path)
    _seed_cached_red(repo)

    parameters = inspect.signature(implement.phase_finish).parameters
    assert "no_cache" in parameters or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values()
    ), "phase_finish must accept a cache-bypass keyword (no_cache)"

    with _observe_finish_boundaries(repo, tmp_path) as calls:
        report = implement.phase_finish(
            "SA-TEST", json_output=True, no_refactor=True, no_cache=True
        )

    assert report["success"] is False, report  # the tree really is red
    assert calls["gate_suite"] == 1, "the bypass skipped the gate"
    attempt = report["steps"]["tests"][0]
    assert attempt["cached"] is False, "the bypass still served the cached red"
    assert attempt["skipped"] is False, attempt
    assert attempt["success"] is False, attempt


@pytest.mark.xfail(
    strict=True,
    reason="SA-0MY305LUY004GLJL: --force-rerun / --no-cache CLI aliases not implemented yet",
)
@pytest.mark.parametrize("flag", ["--no-cache", "--force-rerun"])
def test_override_cli_spellings_share_one_cache_bypass_option(flag):
    """Both override spellings parse to the same bypass flag."""
    args = implement.parse_args(["finish", "SA-TEST", flag])
    assert args.no_cache is True, args


# ---------------------------------------------------------------------------
# AC4 — infrastructure failures are never deterministic red verdicts
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "SA-0MY305LUY004GLJL: infrastructure failures are still stored/served "
        "as ordinary deterministic red verdicts"
    ),
)
def test_infrastructure_failure_is_not_served_as_a_deterministic_red(
    tmp_path, monkeypatch
):
    """An infra-classified red is not served as a deterministic red verdict.

    The pinned suite command kills itself (``killed`` — an infrastructure
    condition), so the first finish records an infrastructure failure for the
    tree. A second finish on the same unchanged tree must re-execute the suite
    rather than serve the stored failure as a deterministic red verdict.
    """
    monkeypatch.delenv("IMPLEMENT_TEST_COMMAND", raising=False)
    repo = _build_infra_suite_repo(tmp_path)

    with _observe_finish_boundaries(repo, tmp_path) as first_calls:
        first = implement.phase_finish("SA-TEST", json_output=True, no_refactor=True)

    assert first["success"] is False, first
    assert first_calls["gate_results"], "the first finish never reached the gate"
    kind = implement._gate_failure_kind(first_calls["gate_results"][0])
    assert kind in _INFRA_KINDS, kind
    first_attempt = first["steps"]["tests"][0]
    assert first_attempt["cached"] is False, first_attempt

    with _observe_finish_boundaries(repo, tmp_path):
        second = implement.phase_finish("SA-TEST", json_output=True, no_refactor=True)

    assert second["success"] is False, second
    attempts = (second.get("steps") or {}).get("tests") or []
    assert attempts, (
        "the second finish never reached the test gate — an infrastructure "
        f"failure was served as a deterministic cached red: {second}"
    )
    assert attempts[0]["cached"] is False, (
        "an infrastructure failure was stored and served as a deterministic "
        f"red verdict: {attempts[0]}"
    )
