
# <!-- REFACTOR-WL-0MXVZOWYB0034HM0
# smell: simplification
# severity: medium
# description: Use a single `with` statement with multiple contexts instead of nested `with` statements
# -->
"""Cross-repo implement flow: worktree in the delivering checkout or refused.

Red-first contract tests for the implement-side half of
``WL-0MXN4WVSB008M42R`` (parent AC1/AC3). An item tracked in one project's
worklog can be *delivered* in another repository: its ``## Code Root``
declaration names the checkout that holds its Key Files. These tests pin the
three behaviours the fix must provide:

1. **In-repo unchanged** — an item whose Key Files live in the worklog checkout
   keeps its worktree under that checkout and records it as ``repo_root``.
2. **Cross-repo dispatched in the delivering checkout** — ``phase_start``
   creates the worktree under the declared code root, records that root in
   ``.implement_state.json``, places the declared point-of-use file in the
   worktree, ``confinement-check`` allows the delivering worktree, and ``drive``
   exports ``IMPLEMENT_CODE_ROOT`` (alongside the code-root worktree path) to
   the driven child.
3. **Refused with a named reason and no side effects** — an unresolvable
   ``## Code Root`` (a path that is not a git checkout root) and an undeclared
   item whose Key Files are absent from the worklog checkout are both refused
   before any session starts. The refusal carries a machine-readable verdict
   with a named reason and an actionable message naming the item id, the
   declared (or absent) value and the remedy; ``drive`` spawns zero sessions.

Red-first net
-------------

The two refusal cases and the cross-repo cases describe behaviour that does
not exist yet (the implementing child is ``WL-0MXN5KOS4003B0N6``, blocked on
the shared reader ``WL-0MXN5KKOO0022WZR``). Today ``phase_start`` creates the
worktree in the worklog checkout, so the cross-repo assertions fail for that
reason, and no refusal path exists at all. Every such case carries a
``pytest.mark.xfail(strict=True)`` marker naming its single failure reason;
``strict`` turns an unexpectedly passing case into a failure, so the
implementing child removes the marker when it turns the case green. The
in-repo case is green today and is deliberately **not** marked, so it pins the
unchanged behaviour against regressions.

Fixtures are real git repositories under ``tmp_path`` built with the shared
``git_sandbox`` helpers (offline: no network, no real ``pi`` process and no
worklog store). Only process-external boundaries (the worklog store, lifecycle
writes, signal handlers, node_modules scaffolding) are stubbed; the git work and
the confinement classification are the production code. ``_init_repo``,
``_git`` and ``_run_cli`` are reused from ``test_driven_confinement_guard.py``
and the child-spawn/boundary stubs from ``test_drive_child_session.py``.
"""

from __future__ import annotations

import contextlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (str(REPO_ROOT), str(_SKILLS_ROOT)):
    if _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)

from shared import git_sandbox as gs

from skill.implement.scripts import implement
from skill.implement.tests.test_drive_child_session import (
    _child_record,
    _driven_phase,
    _spawned,
)
from skill.implement.tests.test_driven_confinement_guard import (
    _git,
    _init_repo,
    _run_cli,
)

# Synthetic ids (valid ``<PREFIX>-<hash>`` work-item ids).
PARENT_ID = "SA-XREPOPARENT"
ITEM_ID = "SA-XREPOITEM"

# The worked example (parent description): an audit deliverable tracked in a
# foreign worklog, present only in the delivering SorraAgents-shaped checkout.
POINT_OF_USE = "skill/audit/scripts/audit_runner.py"
IN_REPO_KEY_FILE = "skill/implement/tests/in_repo_feature.py"

#: Report keys an implement-side cross-repo refusal verdict may live under.
#: The contract fixes the *shape* (a dict with a non-empty named ``reason``);
#: the implementing child picks the exact key and removes the xfail markers.
_REFUSAL_KEYS = ("cross_repo_refusal", "code_root_refusal")

RED_CROSS_REPO_PATH = (
    "red-first: phase_start must create the worktree under the declared "
    "code root (today it lands in the worklog checkout)"
)
RED_CROSS_REPO_STATE = (
    "red-first: .implement_state.json must record the delivering root as "
    "repo_root (today it records the worklog checkout)"
)
RED_CROSS_REPO_CONFINEMENT = (
    "red-first: the cross-repo worktree must be under the delivering checkout "
    "and confinement-check must allow it (today it is created in the worklog "
    "checkout)"
)
RED_CROSS_REPO_POINT_OF_USE = (
    "red-first: the worktree must contain the declared point-of-use file "
    "(today it is created from the worklog checkout, which lacks it)"
)
RED_DRIVE_CODE_ROOT_ENV = (
    "red-first: drive must export IMPLEMENT_CODE_ROOT for the child "
    "(today the child env has no code root)"
)
RED_UNRESOLVABLE_REFUSAL = (
    "red-first: no cross-repo refusal exists — an unresolvable Code Root "
    "declaration is not refused with a named reason and no side effects"
)
RED_UNDECLARED_REFUSAL = (
    "red-first: no cross-repo refusal exists — an undeclared item whose Key "
    "Files are absent from the worklog checkout is not refused"
)
RED_DRIVE_REFUSAL = (
    "red-first: drive does not report a named cross-repo refusal for a "
    "refused child and spawns a session today"
)


# ---------------------------------------------------------------------------
# Real checkout fixtures (reusing the shared git_sandbox helpers)
# ---------------------------------------------------------------------------


@dataclass
class Checkouts:
    """A worklog checkout, a separate delivering checkout and a non-checkout."""

    worklog: Path
    code: Path
    non_git: Path


@pytest.fixture()
def checkouts(tmp_path: Path) -> Checkouts:
    """Two real repositories under ``tmp_path``: worklog and delivering."""
    worklog = tmp_path / "worklog-checkout"
    _init_repo(worklog)
    # The in-repo Key File lives in the worklog checkout.
    in_repo_file = worklog / IN_REPO_KEY_FILE
    in_repo_file.parent.mkdir(parents=True, exist_ok=True)
    in_repo_file.write_text("in-repo\n", encoding="utf-8")
    _git(worklog, "add", "-A")
    _git(worklog, "commit", "-m", "in-repo key file")

    code = tmp_path / "code-checkout"
    _init_repo(code)
    # The point-of-use file exists only in the delivering checkout.
    point = code / POINT_OF_USE
    point.parent.mkdir(parents=True, exist_ok=True)
    point.write_text("deliverable\n", encoding="utf-8")
    _git(code, "add", "-A")
    _git(code, "commit", "-m", "deliverable")

    # An existing directory that is not a git checkout root.
    non_git = tmp_path / "not-a-git-checkout"
    non_git.mkdir()
    return Checkouts(worklog=worklog, code=code, non_git=non_git)


def _in_repo_description() -> str:
    return (
        "# In-repo item\n\n"
        "## Key Files\n\n"
        f"- `{IN_REPO_KEY_FILE}`\n"
    )


def _cross_repo_description(code: Path) -> str:
    return (
        "# Cross-repo item\n\n"
        "## Key Files\n\n"
        f"- `{POINT_OF_USE}`\n\n"
        "## Code Root\n\n"
        f"{code}\n"
    )


def _unresolvable_description(declared: Path) -> str:
    return (
        "# Unresolvable item\n\n"
        "## Key Files\n\n"
        f"- `{POINT_OF_USE}`\n\n"
        "## Code Root\n\n"
        f"{declared}\n"
    )


def _undeclared_description() -> str:
    return (
        "# Undeclared cross-repo item\n\n"
        "## Key Files\n\n"
        f"- `{POINT_OF_USE}`\n"
    )


# ---------------------------------------------------------------------------
# phase_start harness: real git, stubbed process-external boundaries
# ---------------------------------------------------------------------------


def _clean_stash_result() -> dict:
    return {
        "total_stashes": 0,
        "orphaned_stashes": [],
        "matched_stashes": [],
        "has_orphaned": False,
        "warning": None,
    }


class _LifecycleRecorder:
    """Records ``StatusLifecycle.update_status`` calls without touching ``wl``."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def update_status(self, work_item_id: str, status: str = "", **kwargs) -> None:
        self.calls.append(
            {"id": work_item_id, "status": status, **kwargs}
        )


@contextlib.contextmanager
def _start_harness(description: str):
    """Patch ``phase_start``'s process-external boundaries only.

    The worktree creation, base resolution, confinement classification and
    every git command run for real against the temp checkouts. Yields a
    namespace with the recorded lifecycle writes and comments.
    """
    lifecycle = _LifecycleRecorder()
    comments: list[str] = []
    recorded = SimpleNamespace(lifecycle=lifecycle, comments=comments)

    with contextlib.ExitStack() as stack:
        enter = stack.enter_context
        enter(patch.object(implement, "is_code_freeze_active", return_value=False))
        enter(
            patch.object(
                implement,
                "check_orphaned_stashes",
                return_value=_clean_stash_result(),
            )
        )
        enter(patch.object(implement, "wl_dep_blockers", return_value=[]))
        enter(
            patch.object(
                implement,
                "wl_show",
                return_value={
                    "id": ITEM_ID,
                    "title": "Cross-repo worktree item",
                    "description": description,
                    "status": "open",
                    "stage": "intake_complete",
                    "risk": "Medium",
                    "effort": "S",
                },
            )
        )
        enter(
            patch.object(
                implement,
                "_check_and_evaluate_risk_effort",
                return_value={
                    "success": True,
                    "estimates_provided": True,
                    "risk": "Medium",
                    "effort": "S",
                },
            )
        )
        enter(patch.object(implement, "load_implement_extension", return_value=None))
        enter(patch.object(implement, "_parse_expected_dirty", return_value=set()))
        enter(
            patch.object(
                implement,
                "warn_self_referential_upstream",
                return_value={"status": "ok", "defect_count": 0},
            )
        )
        enter(
            patch.object(
                implement,
                "_prepare_node_modules",
                return_value={
                    "link_created": False,
                    "shared_resolution_ok": True,
                    "shared_resolution": {
                        "applicable": False,
                        "ok": True,
                        "resolved_root": None,
                    },
                },
            )
        )
        enter(
            patch.object(
                implement, "_ensure_nested_node_modules_symlinks", return_value=0
            )
        )
        enter(patch.object(implement, "_ensure_submodules", return_value=True))
        enter(patch.object(implement, "_store_signal_globals"))
        enter(patch.object(implement, "_register_signal_handlers"))
        enter(patch.object(implement, "StatusLifecycle", lifecycle))
        enter(
            patch.object(
                implement,
                "wl_add_comment",
                side_effect=lambda _item, text: comments.append(text),
            )
        )
        yield recorded


def _run_start(checkouts: Checkouts, monkeypatch, description: str):
    """Run ``phase_start`` inside the worklog checkout; return (report, rec)."""
    monkeypatch.chdir(checkouts.worklog)
    monkeypatch.delenv("IMPLEMENT_CODE_ROOT", raising=False)
    monkeypatch.delenv(implement.WORKTREE_ENV, raising=False)
    with _start_harness(description) as recorded:
        report = implement.phase_start(ITEM_ID, json_output=True)
    return report, recorded


def _expected_worktree(root: Path) -> Path:
    """The worktree path ``start`` uses for :data:`ITEM_ID`."""
    return (
        root
        / implement.worktree_path_for(
            ITEM_ID, implement.slug_from_title("Cross-repo worktree item")
        )
    ).resolve()


def _read_state(worktree: Path) -> dict:
    state_path = worktree / implement.STATE_FILE_NAME
    assert state_path.is_file(), f"no implement state file at {state_path}"
    return json.loads(state_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Side-effect snapshots (worktrees, branches) for the refusal cases
# ---------------------------------------------------------------------------


def _refs_snapshot(repo: Path) -> dict[str, str]:
    """The checkout's worktree registrations and local branches, verbatim."""
    return {
        "worktrees": gs.run_git(
            repo, ["worktree", "list", "--porcelain"]
        ).stdout,
        "branches": gs.run_git(
            repo, ["branch", "--list", "--format=%(refname:short)"]
        ).stdout,
    }


def _both_snapshots(checkouts: Checkouts) -> dict[str, dict[str, str]]:
    return {
        "worklog": _refs_snapshot(checkouts.worklog),
        "code": _refs_snapshot(checkouts.code),
    }


def _artifact_branches(repo: Path) -> list[str]:
    """Feature branches for :data:`ITEM_ID` present in *repo*."""
    proc = gs.run_git(
        repo, ["branch", "--list", "--format=%(refname:short)"]
    )
    return [
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip().startswith("wl-")
    ]


# ---------------------------------------------------------------------------
# Refusal verdict helpers (tolerant of the exact key until the fix lands)
# ---------------------------------------------------------------------------


def _refusal_verdict(report: dict) -> dict:
    """Return the cross-repo refusal verdict recorded in *report*, if any."""
    for key in _REFUSAL_KEYS:
        value = report.get(key)
        if isinstance(value, dict) and value:
            return dict(value)
    return {}


# ---------------------------------------------------------------------------
# 1. In-repo item unchanged (green today: no xfail marker)
# ---------------------------------------------------------------------------


def test_in_repo_worktree_and_state_are_unchanged(checkouts, monkeypatch):
    """An item whose Key Files live in the worklog checkout keeps today's
    worktree location, state ``repo_root`` and point-of-use content."""
    report, _ = _run_start(checkouts, monkeypatch, _in_repo_description())

    assert report["success"] is True, report
    worktree = Path(report["worktree_path"]).resolve()
    assert worktree == _expected_worktree(checkouts.worklog), report
    assert worktree.is_relative_to(checkouts.worklog.resolve())

    state = _read_state(worktree)
    assert Path(state["repo_root"]).resolve() == checkouts.worklog.resolve(), state
    assert (worktree / IN_REPO_KEY_FILE).is_file()


# ---------------------------------------------------------------------------
# 2. Cross-repo item dispatched in the delivering checkout
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason=RED_CROSS_REPO_PATH)
def test_cross_repo_worktree_is_created_under_the_declared_code_root(
    checkouts, monkeypatch
):
    """The worktree is created under the declared code root, not the worklog
    checkout."""
    report, _ = _run_start(
        checkouts, monkeypatch, _cross_repo_description(checkouts.code)
    )

    assert report["success"] is True, report
    worktree = Path(report["worktree_path"]).resolve()
    assert worktree.is_relative_to(checkouts.code.resolve()), report


@pytest.mark.xfail(strict=True, reason=RED_CROSS_REPO_STATE)
def test_cross_repo_state_records_the_delivering_root(checkouts, monkeypatch):
    """``.implement_state.json`` records the delivering checkout as
    ``repo_root`` so finish acts on the repository that holds the work."""
    report, _ = _run_start(
        checkouts, monkeypatch, _cross_repo_description(checkouts.code)
    )

    assert report["success"] is True, report
    state = _read_state(Path(report["worktree_path"]).resolve())
    assert Path(state["repo_root"]).resolve() == checkouts.code.resolve(), state


@pytest.mark.xfail(strict=True, reason=RED_CROSS_REPO_POINT_OF_USE)
def test_cross_repo_worktree_contains_the_point_of_use_file(
    checkouts, monkeypatch
):
    """The created worktree contains the declared Key File, which exists only
    in the delivering checkout."""
    report, _ = _run_start(
        checkouts, monkeypatch, _cross_repo_description(checkouts.code)
    )

    assert report["success"] is True, report
    worktree = Path(report["worktree_path"]).resolve()
    assert (worktree / POINT_OF_USE).is_file(), (
        f"{POINT_OF_USE} is absent from the worktree at {worktree}"
    )


@pytest.mark.xfail(strict=True, reason=RED_CROSS_REPO_CONFINEMENT)
def test_cross_repo_confinement_check_allows_the_delivering_worktree(
    checkouts, monkeypatch, capsys
):
    """The worktree ``phase_start`` creates for a cross-repo item is under the
    delivering checkout and ``confinement-check`` allows it."""
    report, _ = _run_start(
        checkouts, monkeypatch, _cross_repo_description(checkouts.code)
    )
    assert report["success"] is True, report
    worktree = Path(report["worktree_path"]).resolve()
    assert worktree.is_relative_to(checkouts.code.resolve()), report

    # Flush the phase_start JSON output before invoking the CLI query.
    capsys.readouterr()
    monkeypatch.setenv(implement.WORKTREE_ENV, str(worktree))
    code, payload = _run_cli(
        ["confinement-check", "--path", str(worktree), "--json"], capsys
    )

    assert code == 0, payload
    assert payload["allowed"] is True, payload
    assert Path(payload["worktree"]).resolve() == worktree


@pytest.mark.xfail(strict=True, reason=RED_DRIVE_CODE_ROOT_ENV)
def test_drive_exports_the_code_root_to_the_driven_child(
    checkouts, monkeypatch
):
    """``phase_drive`` exports the resolved code root (and the code-root
    worktree path) into the child session environment."""
    child_worktree = _expected_worktree(checkouts.code)
    # The driver resolves and injects both itself; nothing is inherited.
    monkeypatch.delenv(implement.WORKTREE_ENV, raising=False)
    monkeypatch.delenv(implement.DRIVE_RECURSION_ENV, raising=False)
    monkeypatch.delenv("IMPLEMENT_CODE_ROOT", raising=False)

    captured: dict = {}

    def _fake_spawner(child_id, worktree_path, timeout, env, verbose=False):
        captured["env"] = dict(env)
        captured["worktree_path"] = worktree_path
        return _spawned()

    parent_reports = [
        {
            "success": True,
            "next_child": ITEM_ID,
            "worktree_path": str(child_worktree),
        },
        {
            "success": True,
            "parent_advanced": True,
            "message": "advanced",
            "children_processed": [],
        },
    ]

    item = {
        "id": ITEM_ID,
        "title": "Cross-repo worktree item",
        "description": _cross_repo_description(checkouts.code),
        "status": "open",
        "stage": "intake_complete",
    }
    with _driven_phase([_child_record(ITEM_ID)]):
        with (
            patch.object(implement, "wl_show", return_value=item),
            patch.object(implement, "wl_dep_blockers", return_value=[]),
        ):
            report = implement.phase_drive(
                PARENT_ID,
                parent_runner=lambda *a, **k: parent_reports.pop(0),
                spawn_session=_fake_spawner,
            )

    assert report["sessions_spawned"] == 1, report
    env = captured["env"]
    assert Path(env[implement.WORKTREE_ENV]).resolve().is_relative_to(
        checkouts.code.resolve()
    ), env.get(implement.WORKTREE_ENV)
    assert "IMPLEMENT_CODE_ROOT" in env, (
        "the driven child environment carries no IMPLEMENT_CODE_ROOT: "
        f"{sorted(k for k in env if k.startswith('IMPLEMENT_'))}"
    )
    assert Path(env["IMPLEMENT_CODE_ROOT"]).resolve() == checkouts.code.resolve()


# ---------------------------------------------------------------------------
# 3. Refusals: named reason, actionable message, no side effects
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason=RED_UNRESOLVABLE_REFUSAL)
def test_unresolvable_code_root_is_refused_with_a_named_reason(
    checkouts, monkeypatch
):
    """A ``## Code Root`` naming a path that is not a git checkout root is
    refused with a machine-readable verdict and an actionable message."""
    declared = str(checkouts.non_git)
    report, _ = _run_start(
        checkouts, monkeypatch, _unresolvable_description(checkouts.non_git)
    )

    assert report["success"] is False, report
    verdict = _refusal_verdict(report)
    assert verdict, (
        "no cross-repo refusal verdict in the start report: "
        f"{sorted(report)}"
    )
    assert verdict.get("reason") == "not_a_git_root", verdict
    message = str(report.get("message") or "")
    assert ITEM_ID in message, message
    assert declared in message, message
    assert any(
        token in message for token in ("--code-root", "Code Root", "remedy")
    ), message


@pytest.mark.xfail(strict=True, reason=RED_UNRESOLVABLE_REFUSAL)
def test_unresolvable_code_root_refusal_leaves_no_side_effects(
    checkouts, monkeypatch
):
    """The refusal creates no worktree, no branch and leaves no claim."""
    before = _both_snapshots(checkouts)

    report, recorded = _run_start(
        checkouts, monkeypatch, _unresolvable_description(checkouts.non_git)
    )

    assert report["success"] is False, report
    assert _refusal_verdict(report), report
    assert _both_snapshots(checkouts) == before
    assert _artifact_branches(checkouts.worklog) == []
    assert _artifact_branches(checkouts.code) == []
    statuses = [call["status"] for call in recorded.lifecycle.calls]
    assert not statuses or statuses[-1] == "open", recorded.lifecycle.calls


@pytest.mark.xfail(strict=True, reason=RED_UNDECLARED_REFUSAL)
def test_undeclared_cross_repo_item_is_refused_naming_the_missing_key_files(
    checkouts, monkeypatch
):
    """With no ``## Code Root`` and Key Files absent from the worklog
    checkout, the start is refused and the reason names the missing files."""
    report, recorded = _run_start(checkouts, monkeypatch, _undeclared_description())

    assert report["success"] is False, report
    verdict = _refusal_verdict(report)
    assert verdict, (
        "no cross-repo refusal verdict in the start report: "
        f"{sorted(report)}"
    )
    assert str(verdict.get("reason") or "").strip(), verdict
    message = str(report.get("message") or "")
    assert ITEM_ID in message, message
    assert POINT_OF_USE in message, (
        f"the refusal message must name the missing Key File: {message}"
    )
    assert any(
        token in message for token in ("--code-root", "Code Root", "remedy")
    ), message
    statuses = [call["status"] for call in recorded.lifecycle.calls]
    assert not statuses or statuses[-1] == "open", recorded.lifecycle.calls


@pytest.mark.xfail(strict=True, reason=RED_DRIVE_REFUSAL)
def test_drive_spawns_no_session_for_a_refused_child(checkouts, monkeypatch):
    """``phase_drive`` spawns zero session and reports the named refusal for
    an undeclared cross-repo child rather than treating it as a generic
    failure."""
    monkeypatch.chdir(checkouts.worklog)
    monkeypatch.delenv("IMPLEMENT_CODE_ROOT", raising=False)
    monkeypatch.delenv(implement.WORKTREE_ENV, raising=False)

    spawned: list[str] = []

    def _fake_spawner(child_id, worktree_path, timeout, env, verbose=False):
        spawned.append(child_id)
        return _spawned()

    item = {
        "id": ITEM_ID,
        "title": "Cross-repo worktree item",
        "description": _undeclared_description(),
        "status": "open",
        "stage": "intake_complete",
        "risk": "Medium",
        "effort": "S",
    }

    def _runner(action, wid, no_refactor=False, verbose=False):
        # Mimic phase_parent invoking start for the next child: route the
        # child's start report back to the drive loop.
        report = implement.phase_start(ITEM_ID, json_output=True)
        if report.get("success"):
            report["next_child"] = ITEM_ID
        return report

    with _start_harness(_undeclared_description()):
        with (
            patch.object(implement, "wl_show", return_value=item),
            patch.object(
                implement,
                "wl_show_children",
                return_value=[_child_record(ITEM_ID)],
            ),
            patch.object(implement, "_discover_worktree", return_value=""),
            patch.object(implement, "wl_dep_blockers", return_value=[]),
        ):
            report = implement.phase_drive(
                PARENT_ID,
                max_child_sessions=1,
                parent_runner=_runner,
                spawn_session=_fake_spawner,
            )

    assert report["sessions_spawned"] == 0, report
    assert spawned == []
    verdict = _refusal_verdict(report)
    assert verdict, (
        "drive must report the named cross-repo refusal: "
        f"{sorted(report)} / {report.get('message')}"
    )
    assert str(verdict.get("reason") or "").strip(), verdict
