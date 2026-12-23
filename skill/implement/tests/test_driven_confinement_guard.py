"""``IMPLEMENT_WORKTREE_PATH`` is enforced, not merely documented.

``phase_drive`` injects ``IMPLEMENT_WORKTREE_PATH`` into every driven child
"so the child can verify its worktree root before its first edit", but no code
path read it: confinement was a documented convention, and a driven child that
``cd``-ed to the main checkout (or into a sibling item's worktree) was only
caught by the driver's *after-the-fact* placement scan — by which point the
shared checkout was already dirty for every other session.

This module pins the enforcement (SA-0MX0G26S4001V4VR):

- ``confinement-check [--path PATH]`` is the machine-readable policy query:
  JSON ``{allowed, worktree, cwd, checkout_root, repo_root, submodule_path,
  reason}`` plus a non-zero exit when the resolved path is outside the
  declared worktree (including the main checkout and any sibling worktree of
  the repository). A path inside a declared, populated submodule of the
  declared worktree is allowed when the submodule is declared in the worktree's
  ``.gitmodules`` and its git dir resolves inside the worktree's git dir.
- A single chokepoint in ``_main`` refuses **before any phase runs** — hence
  before the first mutation — every subcommand invoked by a driven child whose
  effective repository root is not its declared worktree.
- An unusable ``IMPLEMENT_WORKTREE_PATH`` (relative, empty, missing,
  not a worktree) fails **closed** with an actionable message.
- Non-driven invocations (env unset) behave exactly as before.
- ``phase_start`` invoked from inside a linked worktree records a
  ``confinement`` verdict alongside the preserved
  ``main_checkout_pre_check: {"verdict": "skipped"}``.

Every fixture is a real git repository via :mod:`shared.git_sandbox`; the
guard itself is always the production code — never re-implemented here.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (str(REPO_ROOT), str(_SKILLS_ROOT)):
    if _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)

from shared import git_sandbox as gs

from skill.implement.scripts import implement

PARENT_BRANCH = "dev"
CHILD_ID = "SA-CONFINE0000001"
SIBLING_ID = "SA-CONFINE0000SIB"
ITEM_ID = "SA-RESUMECONF1"
TITLE = "Confinement test item"

PHASE_FUNCTIONS = {
    "start": "phase_start",
    "finish": "phase_finish",
    "abort": "phase_abort",
    "cleanup": "phase_cleanup",
    "parent": "phase_parent",
    "drive": "phase_drive",
}


# ---------------------------------------------------------------------------
# Fixtures: real repositories and worktrees
# ---------------------------------------------------------------------------


def _init_repo(root: Path) -> None:
    """A throwaway main checkout on ``dev`` with one commit."""
    gs.init_repo(root, default_branch=PARENT_BRANCH)
    (root / "README.md").write_text("base\n", encoding="utf-8")
    gs.commit_all(root, "base")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _init_repo(root)
    return root


@pytest.fixture()
def child_worktree(repo: Path) -> Path:
    """The driven child's own worktree — its ``IMPLEMENT_WORKTREE_PATH``."""
    wt = repo / ".worklog" / "worktrees" / f"wl-{CHILD_ID}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    return gs.add_worktree(repo, wt, f"wl-{CHILD_ID}", base=PARENT_BRANCH)


@pytest.fixture()
def sibling_worktree(repo: Path) -> Path:
    """Another item's linked worktree — a forbidden write surface."""
    wt = repo / ".worklog" / "worktrees" / f"wl-{SIBLING_ID}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    return gs.add_worktree(repo, wt, f"wl-{SIBLING_ID}", base=PARENT_BRANCH)


@pytest.fixture()
def declared(child_worktree: Path) -> str:
    """Export the declared worktree the way ``phase_drive`` does."""
    return str(child_worktree.resolve())


SUBMODULE_REL = "core"


def _init_submodule_origin(path: Path) -> Path:
    """A throwaway local repository used as the ``core`` submodule origin."""
    gs.init_repo(path, default_branch=PARENT_BRANCH)
    scripts = path / "scripts"
    scripts.mkdir()
    (scripts / "runner.ts").write_text("export {};\n", encoding="utf-8")
    gs.commit_all(path, "core base")
    return path


@pytest.fixture()
def submodule_superproject(tmp_path: Path) -> Path:
    """A superproject on ``dev`` declaring ``core`` as a real submodule.

    ``.gitmodules`` records ``core`` and the gitlink is committed, so a linked
    worktree checked out from it carries its own ``.gitmodules``.
    """
    origin = _init_submodule_origin(tmp_path / "core-origin")
    root = tmp_path / "super"
    _init_repo(root)
    gs.run_git(root, ["submodule", "add", str(origin), SUBMODULE_REL], check=True)
    gs.commit_all(root, "declare core submodule")
    return root


@pytest.fixture()
def submodule_worktree(submodule_superproject: Path) -> Path:
    """A linked worktree of the superproject with ``core`` populated."""
    wt = submodule_superproject / ".worklog" / "worktrees" / f"wl-{CHILD_ID}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    tree = gs.add_worktree(
        submodule_superproject, wt, f"wl-{CHILD_ID}", base=PARENT_BRANCH
    )
    gs.run_git(tree, ["submodule", "update", "--init"], check=True)
    return tree


def _init_nested_checkout(path: Path) -> None:
    """A git checkout created in place, independent of any superproject."""
    path.mkdir(parents=True, exist_ok=True)
    gs.run_git(path, ["init", "-q", "-b", PARENT_BRANCH], check=True)
    (path / "file.txt").write_text("nested\n", encoding="utf-8")
    gs.commit_all(path, "nested base")


def _run_cli(argv: list[str], capsys) -> tuple[int, dict]:
    """Run ``implement.main`` and return ``(exit_code, parsed stdout)``."""
    code = implement.main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip() else {}


# ---------------------------------------------------------------------------
# AC1: the confinement-check subcommand
# ---------------------------------------------------------------------------


def test_confinement_check_allows_the_declared_worktree(
    repo: Path, declared: str, monkeypatch, capsys
):
    """Inside its own worktree a driven child is allowed, and the JSON
    contract names every root the caller needs."""
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)
    monkeypatch.chdir(child := Path(declared))

    code, payload = _run_cli(["confinement-check", "--json"], capsys)

    assert code == 0, payload
    assert payload["allowed"] is True
    assert Path(payload["worktree"]) == child.resolve()
    assert Path(payload["cwd"]) == child.resolve()
    assert Path(payload["checkout_root"]) == child.resolve()
    assert Path(payload["repo_root"]) == repo.resolve()
    assert payload["reason"]


def test_confinement_check_allows_a_not_yet_created_path_in_the_worktree(
    declared: str, monkeypatch, capsys
):
    """A pre-edit hook checks paths that do not exist yet (the extension's
    use case): the nearest existing ancestor decides the checkout."""
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)

    code, payload = _run_cli(
        [
            "confinement-check",
            "--path",
            str(Path(declared) / "src" / "brand_new_module.py"),
            "--json",
        ],
        capsys,
    )

    assert code == 0, payload
    assert payload["allowed"] is True


def test_confinement_check_allows_a_declared_submodule_path(
    submodule_superproject: Path,
    submodule_worktree: Path,
    monkeypatch,
    capsys,
):
    """A deliverable inside a declared, populated submodule of the declared
    worktree is allowed — the nearest toplevel is the submodule, not the
    worktree, and the verdict names the enclosing declared submodule path."""
    declared = str(submodule_worktree.resolve())
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)
    path = submodule_worktree / SUBMODULE_REL / "scripts" / "runner.ts"

    code, payload = _run_cli(
        ["confinement-check", "--path", str(path), "--json"], capsys
    )

    assert code == 0, payload
    assert payload["allowed"] is True
    assert Path(payload["worktree"]) == submodule_worktree.resolve()
    assert Path(payload["checkout_root"]) == (submodule_worktree / SUBMODULE_REL).resolve()
    assert Path(payload["repo_root"]) == submodule_superproject.resolve()
    assert payload["submodule_path"] == SUBMODULE_REL
    assert SUBMODULE_REL in payload["reason"]
    assert "declared submodule" in payload["reason"]


def test_confinement_check_allows_a_not_yet_created_submodule_path(
    submodule_worktree: Path, monkeypatch, capsys
):
    """A pre-edit check for a new file inside the declared submodule resolves
    through the populated submodule checkout and is allowed."""
    declared = str(submodule_worktree.resolve())
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)
    path = submodule_worktree / SUBMODULE_REL / "scripts" / "brand_new.ts"

    code, payload = _run_cli(
        ["confinement-check", "--path", str(path), "--json"], capsys
    )

    assert code == 0, payload
    assert payload["allowed"] is True
    assert payload["submodule_path"] == SUBMODULE_REL
    assert "declared submodule" in payload["reason"]


def test_confinement_check_refuses_an_undeclared_nested_checkout(
    child_worktree: Path, declared: str, monkeypatch, capsys
):
    """A nested checkout that merely lives inside the worktree and is not
    declared in ``.gitmodules`` is not silently allowed."""
    nested = child_worktree / "nested"
    _init_nested_checkout(nested)
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)

    code, payload = _run_cli(
        ["confinement-check", "--path", str(nested / "file.txt"), "--json"],
        capsys,
    )

    assert code == 1, payload
    assert payload["allowed"] is False
    assert Path(payload["checkout_root"]) == nested.resolve()
    assert payload["submodule_path"] is None
    assert "outside the declared worktree" in payload["reason"]


def test_confinement_check_refuses_a_declared_submodule_missing_from_gitmodules(
    submodule_worktree: Path, monkeypatch, capsys
):
    """The allowance is anchored on ``.gitmodules``: a populated submodule
    checkout whose declaration is gone is refused (fail closed)."""
    declared = str(submodule_worktree.resolve())
    (submodule_worktree / ".gitmodules").unlink()
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)
    path = submodule_worktree / SUBMODULE_REL / "scripts" / "runner.ts"

    code, payload = _run_cli(
        ["confinement-check", "--path", str(path), "--json"], capsys
    )

    assert code == 1, payload
    assert payload["allowed"] is False
    assert payload["submodule_path"] is None
    assert "outside the declared worktree" in payload["reason"]


def test_confinement_check_refuses_a_declared_path_that_is_not_a_submodule_checkout(
    submodule_superproject: Path, tmp_path: Path, monkeypatch, capsys
):
    """A directory at a declared submodule path holding an independent git
    checkout (not the worktree's submodule git dir) refuses (fail closed)."""
    wt = tmp_path / "independent-worktree"
    gs.add_worktree(
        submodule_superproject, wt, "wl-independent", base=PARENT_BRANCH
    )
    core = wt / SUBMODULE_REL
    _init_nested_checkout(core)
    scripts = core / "scripts"
    scripts.mkdir()
    (scripts / "runner.ts").write_text("export {};\n", encoding="utf-8")
    gs.commit_all(core, "fake core")
    monkeypatch.setenv(implement.WORKTREE_ENV, str(wt.resolve()))

    code, payload = _run_cli(
        [
            "confinement-check",
            "--path",
            str(core / "scripts" / "runner.ts"),
            "--json",
        ],
        capsys,
    )

    assert code == 1, payload
    assert payload["allowed"] is False
    assert payload["submodule_path"] == SUBMODULE_REL
    assert "outside the declared worktree" in payload["reason"]


def test_confinement_check_refuses_a_submodule_in_the_main_checkout_without_mislabelling(
    submodule_superproject: Path,
    submodule_worktree: Path,
    monkeypatch,
    capsys,
):
    """The main checkout's own submodule is refused, and the refusal must not
    call the nested submodule 'the main checkout'."""
    gs.run_git(
        submodule_superproject,
        ["submodule", "update", "--init"],
        check=True,
    )
    monkeypatch.setenv(implement.WORKTREE_ENV, str(submodule_worktree.resolve()))
    path = submodule_superproject / SUBMODULE_REL / "scripts" / "runner.ts"

    code, payload = _run_cli(
        ["confinement-check", "--path", str(path), "--json"], capsys
    )

    assert code == 1, payload
    assert payload["allowed"] is False
    assert Path(payload["checkout_root"]) == (
        submodule_superproject / SUBMODULE_REL
    ).resolve()
    assert "main checkout" not in payload["reason"]
    assert "outside the declared worktree" in payload["reason"]


def test_confinement_check_refuses_the_main_checkout(
    repo: Path, declared: str, monkeypatch, capsys
):
    """The main checkout is outside the declared worktree: non-zero + JSON."""
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)
    monkeypatch.chdir(repo)

    code, payload = _run_cli(
        ["confinement-check", "--path", str(repo / "README.md"), "--json"], capsys
    )

    assert code == 1, payload
    assert payload["allowed"] is False
    assert Path(payload["checkout_root"]) == repo.resolve()
    assert Path(payload["worktree"]) == Path(declared).resolve()
    assert "main checkout" in payload["reason"]
    assert str(Path(declared).resolve()) in payload["reason"]


def test_confinement_check_refuses_a_sibling_worktree(
    repo: Path, declared: str, sibling_worktree: Path, monkeypatch, capsys
):
    """A sibling item's worktree belongs to its own session — refused."""
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)
    monkeypatch.chdir(repo)

    code, payload = _run_cli(
        ["confinement-check", "--path", str(sibling_worktree), "--json"], capsys
    )

    assert code == 1, payload
    assert payload["allowed"] is False
    assert Path(payload["checkout_root"]) == sibling_worktree.resolve()
    assert "outside the declared worktree" in payload["reason"]


@pytest.mark.parametrize(
    "make_value",
    [
        pytest.param(lambda ctx: "relative/worktree", id="relative"),
        pytest.param(lambda ctx: "", id="empty"),
        pytest.param(lambda ctx: "   ", id="whitespace"),
        pytest.param(
            lambda ctx: str((ctx["tmp"] / "does-not-exist").resolve()),
            id="missing",
        ),
        pytest.param(
            lambda ctx: str((ctx["tmp"] / "plain-dir").resolve()),
            id="not-a-worktree",
        ),
    ],
)
def test_confinement_check_fails_closed_on_an_unusable_env_value(
    repo: Path, declared: str, tmp_path: Path, monkeypatch, capsys, make_value
):
    """AC4: malformed / relative / unresolvable values are refused loudly."""
    (tmp_path / "plain-dir").mkdir(parents=True, exist_ok=True)
    value = make_value({"tmp": tmp_path})
    monkeypatch.setenv(implement.WORKTREE_ENV, value)
    monkeypatch.chdir(Path(declared))

    code, payload = _run_cli(["confinement-check", "--json"], capsys)

    assert code == 1, payload
    assert payload["allowed"] is False
    assert payload["reason"], "an unusable value must never be silently ignored"
    assert implement.WORKTREE_ENV in payload["reason"]


def test_confinement_check_is_allowed_for_a_non_driven_session(
    repo: Path, monkeypatch, capsys
):
    """AC3: without the marker the policy does not apply (env unset)."""
    monkeypatch.delenv(implement.WORKTREE_ENV, raising=False)
    monkeypatch.chdir(repo)

    code, payload = _run_cli(["confinement-check", "--json"], capsys)

    assert code == 0, payload
    assert payload["allowed"] is True
    assert "not a driven session" in payload["reason"]


# ---------------------------------------------------------------------------
# AC2: the single chokepoint, ahead of every phase (i.e. every mutation)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", sorted(PHASE_FUNCTIONS))
def test_chokepoint_refuses_before_any_phase_runs(
    repo: Path, declared: str, monkeypatch, capsys, action
):
    """A driven child standing in the main checkout is refused for **every**
    subcommand, before the phase (the first mutation) is entered."""
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)
    monkeypatch.chdir(repo)
    phase_name = PHASE_FUNCTIONS[action]
    phase = MagicMock(return_value={"success": True})
    lifecycle = MagicMock()

    with (
        patch.object(implement, phase_name, phase),
        patch.object(implement, "StatusLifecycle", lifecycle),
        patch.object(implement, "wl_add_comment") as comment,
    ):
        code, payload = _run_cli([action, CHILD_ID, "--json"], capsys)

    assert code == 1, payload
    phase.assert_not_called()
    lifecycle.update_status.assert_not_called()
    comment.assert_not_called()
    assert payload["success"] is False
    assert payload["confinement"]["allowed"] is False
    refusal = payload["message"]
    # The message names the declared worktree, the offending root and the
    # recovery rule.
    assert declared in refusal
    assert str(repo.resolve()) in refusal
    assert "main checkout" in refusal
    assert "Recovery" in refusal


@pytest.mark.parametrize("action", sorted(PHASE_FUNCTIONS))
def test_chokepoint_admits_a_conforming_driven_child(
    child_worktree: Path, declared: str, monkeypatch, action
):
    """Inside its own worktree the chokepoint is a pass-through."""
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)
    monkeypatch.chdir(child_worktree)
    phase_name = PHASE_FUNCTIONS[action]
    phase = MagicMock(return_value={"success": True})

    with patch.object(implement, phase_name, phase):
        code = implement.main([action, CHILD_ID, "--json"])

    assert code == 0
    phase.assert_called_once()


def test_chokepoint_refuses_a_sibling_worktree(
    repo: Path, declared: str, sibling_worktree: Path, monkeypatch, capsys
):
    """``cd``-ing into another item's worktree is the same violation."""
    monkeypatch.setenv(implement.WORKTREE_ENV, declared)
    monkeypatch.chdir(sibling_worktree)
    phase = MagicMock(return_value={"success": True})

    with patch.object(implement, "phase_start", phase):
        code, payload = _run_cli(["start", CHILD_ID, "--json"], capsys)

    assert code == 1, payload
    phase.assert_not_called()
    assert str(sibling_worktree.resolve()) in payload["message"]


def test_non_driven_invocation_behaves_exactly_as_before(
    repo: Path, monkeypatch, capsys
):
    """AC3: env unset ⇒ no confinement gate at all, even from the main
    checkout (the historical behaviour)."""
    monkeypatch.delenv(implement.WORKTREE_ENV, raising=False)
    monkeypatch.chdir(repo)
    phase = MagicMock(return_value={"success": True})

    with patch.object(implement, "phase_start", phase):
        code = implement.main(["start", CHILD_ID, "--json"])

    assert code == 0
    phase.assert_called_once()


# ---------------------------------------------------------------------------
# AC4: phase_start records the verdict when resumed from a linked worktree
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    gs.run_git(repo, args, check=True)


def _expected_rel_wt() -> str:
    return implement.worktree_path_for(ITEM_ID, implement.slug_from_title(TITLE))


def _make_canonical_worktree(repo: Path) -> Path:
    wt = repo / _expected_rel_wt()
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(
        repo,
        "worktree",
        "add",
        "-b",
        implement.branch_name_for(ITEM_ID, implement.slug_from_title(TITLE)),
        str(wt),
        "HEAD",
    )
    return wt


def _empty_stash_result() -> dict:
    return {
        "total_stashes": 0,
        "orphaned_stashes": [],
        "matched_stashes": [],
        "has_orphaned": False,
        "warning": None,
    }


@contextlib.contextmanager
def _patch_start_externals():
    """Patch ``phase_start``'s external boundaries, never the git/root logic.

    ``_get_repo_root``, ``_is_worktree``, ``_current_checkout_is_linked_worktree``
    and ``_confinement_verdict`` stay real: the report's roots must come from
    the actual fixture repository.
    """
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(implement, "is_code_freeze_active", return_value=False)
        )
        stack.enter_context(patch.object(implement, "git_status", return_value="## dev\n"))
        stack.enter_context(
            patch.object(implement, "git_has_dirty_files", return_value=False)
        )
        stack.enter_context(
            patch.object(
                implement, "check_orphaned_stashes", return_value=_empty_stash_result()
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "wl_show",
                return_value={"id": ITEM_ID, "title": TITLE, "risk": "Low", "effort": "S"},
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "_check_and_evaluate_risk_effort",
                return_value={
                    "success": True,
                    "estimates_provided": True,
                    "risk": "Low",
                    "effort": "S",
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "_sync_parent_branch_locked",
                return_value={"method": "skipped", "success": True},
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "warn_self_referential_upstream",
                return_value={"status": "ok", "defect_count": 0},
            )
        )
        stack.enter_context(patch.object(implement, "git_worktree_add"))
        stack.enter_context(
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
        stack.enter_context(
            patch.object(implement, "_ensure_nested_node_modules_symlinks", return_value=0)
        )
        stack.enter_context(patch.object(implement, "_ensure_submodules", return_value=True))
        stack.enter_context(patch.object(implement, "_store_signal_globals"))
        stack.enter_context(patch.object(implement, "_register_signal_handlers"))
        stack.enter_context(patch.object(implement, "write_state"))
        stack.enter_context(patch.object(implement, "wl_add_comment"))
        stack.enter_context(patch.object(implement, "StatusLifecycle", MagicMock()))
        stack.enter_context(patch.object(implement, "_parse_expected_dirty", return_value=set()))
        stack.enter_context(patch.object(implement, "load_implement_extension", return_value=None))
        yield


def test_phase_start_records_a_confinement_verdict_inside_a_linked_worktree(
    repo: Path, monkeypatch
):
    """AC4: the linked-worktree skip now carries a verdict, and the historical
    report keys are preserved for existing consumers."""
    wt = _make_canonical_worktree(repo)
    monkeypatch.setenv(implement.WORKTREE_ENV, str(wt.resolve()))
    monkeypatch.chdir(wt)

    with _patch_start_externals():
        report = implement.phase_start(ITEM_ID, json_output=True)

    assert report["success"] is True, report
    confinement = report["confinement"]
    assert confinement["allowed"] is True
    assert Path(confinement["declared_root"]) == wt.resolve()
    assert Path(confinement["actual_root"]) == wt.resolve()
    # Existing keys survive unchanged.
    assert report["main_checkout_pre_check"] == {
        "verdict": "skipped",
        "reason": "inside a linked worktree",
    }
    assert report["dirty_decision"]["reason"] == "inside a linked worktree"


def test_phase_start_records_a_disallowed_verdict_for_a_foreign_declaration(
    repo: Path, sibling_worktree: Path, monkeypatch
):
    """A declaration naming a *sibling* worktree is recorded as not allowed.

    ``phase_start`` never refuses on this record (the chokepoint in ``_main``
    does, before the phase runs); it reports the mismatch so the caller and
    the JSON report can see it.
    """
    wt = _make_canonical_worktree(repo)
    monkeypatch.setenv(implement.WORKTREE_ENV, str(sibling_worktree.resolve()))
    monkeypatch.chdir(wt)

    with _patch_start_externals():
        report = implement.phase_start(ITEM_ID, json_output=True)

    confinement = report["confinement"]
    assert confinement["allowed"] is False
    assert Path(confinement["declared_root"]) == sibling_worktree.resolve()
    assert Path(confinement["actual_root"]) == wt.resolve()
    assert confinement["reason"]


# ---------------------------------------------------------------------------
# Suite determinism: the ambient declaration never reaches the tests
# ---------------------------------------------------------------------------


def test_the_suite_does_not_inherit_a_driven_declaration():
    """The repo-root conftest strips an ambient declaration for every test.

    Without that sanitisation a suite run inside a driven child session would
    measure *who ran the suite* instead of the code under test: this
    repository's root ``tests/`` drive ``implement.main`` against throwaway
    fixture repositories, and the chokepoint would refuse them.
    """
    assert implement.WORKTREE_ENV not in os.environ


# ---------------------------------------------------------------------------
# AC7: the documents say it is enforced
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "doc",
    ["skill/implement/SKILL.md", "docs/dev/worktree-isolation.md"],
)
def test_docs_state_the_variable_is_enforced(doc: str):
    """Both documents must name the enforcement and the new subcommand."""
    text = (REPO_ROOT / doc).read_text(encoding="utf-8")
    assert "IMPLEMENT_WORKTREE_PATH" in text
    assert "confinement-check" in text
    lowered = text.lower()
    assert "enforced" in lowered
