"""Red-first contract tests for the shared work-item ownership resolver.

These tests pin the behaviour of ``skill/shared/work_item_ownership.py``, the
single ownership-resolution helper for code-driven work-item creation sites
(parent item ``SA-0MXBVZNLJ006BRIG`` AC4). They are written **before** the
helper exists (the helper is the blocked child ``SA-0MXBZU0DF0081UEJ``) and
define the contract it must satisfy:

``WorklogOwner``
    A frozen dataclass with fields ``repo_root: Path``,
    ``worklog_dir: Path | None``, ``resolved: bool`` and ``reason: str``.
    ``worklog_dir`` is the owning repository's ``.worklog`` **store**
    directory (never a worktree's uninitialised committed copy). ``resolved``
    is ``True`` only when ownership was positively determined; a fallback
    result is always ``resolved=False`` with a non-empty ``reason``.

``resolve_owner_for_repo_root(repo_root) -> WorklogOwner``
    Resolves ``<repo_root>/.worklog`` when it is initialised (an
    ``initialized`` marker file or ``worklog.db``): returns the repository root
    and store with ``resolved=True``. An uninitialised or non-existent store is
    *not* an owner: the result falls back safely to the current repository's
    store with ``resolved=False``.

``resolve_owner_for_path(path) -> WorklogOwner``
    Resolves the owning repository from *path* by finding the git top-level
    that contains it (walking up from the nearest existing ancestor for a
    not-yet-created path) and then resolving that repository's initialised
    ``.worklog`` store. A path outside any git repository, or inside a
    repository with no initialised store, falls back safely.

``resolve_creation_target(*, parent_id=None, repo_root=None, owning_path=None, prefix=None) -> WorklogOwner``
    Precedence, highest first:
      1. ``parent_id`` — a child created under ``--parent`` inherits the
         parent item's repository: the parent work-item id prefix is resolved
         through the shared prefix-to-sibling scan in ``status_lifecycle``.
      2. ``repo_root`` — :func:`resolve_owner_for_repo_root`.
      3. ``owning_path`` — :func:`resolve_owner_for_path`.
      4. ``prefix`` — the shared prefix-to-sibling scan.
      5. cwd-chain safe fallback (``status_lifecycle``'s initialised
         ``.worklog`` detection from the current working directory), marked
         ``resolved=False``.

    The safe fallback always returns the **current** repository's store and
    never silently returns a foreign repository's store. Unresolved results
    emit a ``WARNING`` log record.

``pytestmark`` below applies ``xfail(strict=True)`` as a live red-first net:
the tests are expected to fail until the helper lands, and ``strict`` turns an
unexpectedly passing case into a failure, so the helper child must remove the
marker together with the ``work_item_ownership`` implementation.

Every fixture is a throwaway git repository under ``tmp_path`` built with the
shared ``git_sandbox`` helpers, with sibling stores laid out under a temporary
scan root that patches ``status_lifecycle.SIBLING_SCAN_ROOT``: no network and
no real sibling repositories. The helper is imported lazily inside each test
so the red-first checkpoint is a clean per-test ``ImportError``, not a
module-level collection crash.
"""

from __future__ import annotations

import dataclasses
import logging
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

from shared import git_sandbox as gs  # noqa: E402

RED_FIRST_REASON = (
    "red-first: skill/shared/work_item_ownership.py is not implemented until "
    "SA-0MXBZU0DF0081UEJ lands; remove this marker with the implementation"
)

# Live red-first net: every case is expected to fail until the helper lands.
# ``strict`` turns an unexpectedly passing case into a failure, so the helper
# child must delete this marker when it implements the module.
pytestmark = pytest.mark.xfail(strict=True, reason=RED_FIRST_REASON)


def _ownership():
    """Import the resolver lazily so its absence is a clean per-test ImportError."""
    from shared import work_item_ownership

    return work_item_ownership


def _make_project(root: Path, prefix: str, *, initialised: bool = True) -> Path:
    """A throwaway git repository with a ``.worklog`` store carrying *prefix*."""
    repo = gs.init_repo(root)
    worklog = repo / ".worklog"
    worklog.mkdir()
    (worklog / "config.yaml").write_text(
        f"projectName: {prefix} Project\nprefix: {prefix}\n",
        encoding="utf-8",
    )
    if initialised:
        (worklog / "initialized").write_text("", encoding="utf-8")
    return repo


def _nested_file(repo: Path, *parts: str) -> Path:
    """Create and return a file nested inside *repo*."""
    path = repo.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# fixture\n", encoding="utf-8")
    return path


@pytest.fixture()
def scan_root(tmp_path: Path) -> Path:
    root = tmp_path / "projects"
    root.mkdir()
    return root


@pytest.fixture()
def current_repo(scan_root: Path) -> Path:
    """The repository the process runs from (the safe fallback target)."""
    return _make_project(scan_root / "current-project", "CUR")


@pytest.fixture()
def sibling_repo(scan_root: Path) -> Path:
    """A sibling repository that owns work filed against its prefix."""
    return _make_project(scan_root / "sibling-project", "SIB")


@pytest.fixture()
def plain_dir(tmp_path: Path) -> Path:
    """A directory outside any git repository."""
    root = tmp_path / "plain"
    (root / "nested").mkdir(parents=True)
    (root / "nested" / "notes.txt").write_text("not a repo\n", encoding="utf-8")
    return root


@pytest.fixture(autouse=True)
def _isolated_environment(
    monkeypatch: pytest.MonkeyPatch,
    scan_root: Path,
    current_repo: Path,
) -> None:
    """Patch the sibling scan root and cwd to the temporary layout.

    Repository-override variables are dropped so no ambient ``GIT_DIR`` can
    redirect the resolver's git top-level probe away from the fixtures.
    """
    from shared import status_lifecycle

    for name in gs.REPOSITORY_OVERRIDE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(status_lifecycle, "SIBLING_SCAN_ROOT", scan_root)
    monkeypatch.chdir(current_repo)


def _assert_owner_is_repo(owner, repo: Path) -> None:
    """The result positively names *repo*'s initialised ``.worklog`` store."""
    assert owner.resolved is True
    assert Path(owner.repo_root).resolve() == repo.resolve()
    assert Path(owner.worklog_dir).resolve() == (repo / ".worklog").resolve()
    assert isinstance(owner.reason, str) and owner.reason


def _assert_safe_fallback(owner, current_repo: Path) -> None:
    """An unresolved owner falls back to the current repository, flagged."""
    assert owner.resolved is False
    assert Path(owner.repo_root).resolve() == current_repo.resolve()
    assert (
        Path(owner.worklog_dir).resolve()
        == (current_repo / ".worklog").resolve()
    )
    assert isinstance(owner.reason, str) and owner.reason


# ---------------------------------------------------------------------------
# Result type contract
# ---------------------------------------------------------------------------


def test_worklog_owner_is_a_frozen_result_with_the_planned_fields() -> None:
    """``WorklogOwner`` is a frozen dataclass carrying the four result fields."""
    ownership = _ownership()
    assert dataclasses.is_dataclass(ownership.WorklogOwner)
    field_names = {f.name for f in dataclasses.fields(ownership.WorklogOwner)}
    assert field_names == {"repo_root", "worklog_dir", "resolved", "reason"}

    owner = ownership.WorklogOwner(
        repo_root=Path("/tmp/repo"),
        worklog_dir=Path("/tmp/repo/.worklog"),
        resolved=True,
        reason="fixture",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        owner.resolved = False


# ---------------------------------------------------------------------------
# Same-repository resolution (repo root and owning path)
# ---------------------------------------------------------------------------


def test_resolves_owner_for_repo_root(current_repo: Path) -> None:
    """An explicit repo root with an initialised store resolves to itself."""
    ownership = _ownership()

    owner = ownership.resolve_owner_for_repo_root(current_repo)

    _assert_owner_is_repo(owner, current_repo)


def test_resolves_owner_for_owning_path_via_git_top_level(
    current_repo: Path, sibling_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An owning path resolves its git top-level store even from another cwd."""
    ownership = _ownership()
    monkeypatch.chdir(sibling_repo)
    nested = _nested_file(current_repo, "skill", "module.py")

    owner = ownership.resolve_owner_for_path(nested)

    _assert_owner_is_repo(owner, current_repo)


def test_resolves_owner_for_not_yet_created_path(
    current_repo: Path, sibling_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path that does not exist yet resolves from its nearest existing ancestor."""
    ownership = _ownership()
    monkeypatch.chdir(sibling_repo)
    future_path = current_repo / "new-dir" / "new-file.py"

    owner = ownership.resolve_owner_for_path(future_path)

    _assert_owner_is_repo(owner, current_repo)


# ---------------------------------------------------------------------------
# Sibling-repository resolution (owning path, repo root and prefix)
# ---------------------------------------------------------------------------


def test_resolves_sibling_owner_from_owning_path(
    current_repo: Path, sibling_repo: Path
) -> None:
    """A path inside a sibling repository resolves to the sibling's store."""
    ownership = _ownership()
    nested = _nested_file(sibling_repo, "src", "bug.py")

    owner = ownership.resolve_owner_for_path(nested)

    _assert_owner_is_repo(owner, sibling_repo)
    assert Path(owner.worklog_dir).resolve() != (
        current_repo / ".worklog"
    ).resolve()


def test_resolves_sibling_owner_from_repo_root(sibling_repo: Path) -> None:
    """A sibling repository root resolves to the sibling's store."""
    ownership = _ownership()

    owner = ownership.resolve_owner_for_repo_root(sibling_repo)

    _assert_owner_is_repo(owner, sibling_repo)


def test_creation_target_resolves_prefix_to_sibling_store(
    sibling_repo: Path, current_repo: Path
) -> None:
    """An owning prefix resolves to the matching sibling repository's store."""
    ownership = _ownership()

    owner = ownership.resolve_creation_target(prefix="SIB")

    _assert_owner_is_repo(owner, sibling_repo)
    assert Path(owner.worklog_dir).resolve() != (
        current_repo / ".worklog"
    ).resolve()


# ---------------------------------------------------------------------------
# Creation-target precedence
# ---------------------------------------------------------------------------


def test_creation_target_prefers_repo_root_over_owning_path_and_prefix(
    current_repo: Path, sibling_repo: Path
) -> None:
    """An explicit repo root outranks an owning path and a sibling prefix."""
    ownership = _ownership()
    sibling_file = _nested_file(sibling_repo, "src", "file.py")

    owner = ownership.resolve_creation_target(
        repo_root=current_repo,
        owning_path=sibling_file,
        prefix="SIB",
    )

    _assert_owner_is_repo(owner, current_repo)


def test_creation_target_prefers_owning_path_over_prefix(
    current_repo: Path, sibling_repo: Path
) -> None:
    """An owning path outranks a conflicting owning prefix."""
    ownership = _ownership()
    sibling_file = _nested_file(sibling_repo, "src", "file.py")

    owner = ownership.resolve_creation_target(
        owning_path=sibling_file,
        prefix="CUR",
    )

    _assert_owner_is_repo(owner, sibling_repo)
    assert Path(owner.worklog_dir).resolve() != (
        current_repo / ".worklog"
    ).resolve()


# ---------------------------------------------------------------------------
# Parent inheritance (child creation under ``--parent``)
# ---------------------------------------------------------------------------


def test_creation_target_parent_id_inherits_parent_store(
    current_repo: Path, sibling_repo: Path
) -> None:
    """A ``--parent`` id outranks explicit repo root, path and prefix."""
    ownership = _ownership()
    current_file = _nested_file(current_repo, "src", "child.py")

    owner = ownership.resolve_creation_target(
        parent_id="SIB-0MABCDEFG00123456",
        repo_root=current_repo,
        owning_path=current_file,
        prefix="CUR",
    )

    _assert_owner_is_repo(owner, sibling_repo)
    assert Path(owner.worklog_dir).resolve() != (
        current_repo / ".worklog"
    ).resolve()


def test_creation_target_parent_id_in_current_repo(
    current_repo: Path, sibling_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parent id whose prefix belongs to the current repo resolves its store."""
    ownership = _ownership()
    monkeypatch.chdir(sibling_repo)

    owner = ownership.resolve_creation_target(
        parent_id="CUR-0MABCDEFG00123456"
    )

    _assert_owner_is_repo(owner, current_repo)


# ---------------------------------------------------------------------------
# Safe fallback: never silently a foreign store
# ---------------------------------------------------------------------------


def test_unresolved_owning_path_falls_back_to_current_store(
    current_repo: Path, plain_dir: Path
) -> None:
    """A path outside any repository falls back to the current store, flagged."""
    ownership = _ownership()

    owner = ownership.resolve_owner_for_path(plain_dir / "nested" / "notes.txt")

    _assert_safe_fallback(owner, current_repo)


def test_uninitialised_repo_root_is_not_an_owner(
    current_repo: Path, tmp_path: Path
) -> None:
    """A repo root whose ``.worklog`` is uninitialised is not a resolved owner."""
    ownership = _ownership()
    uninitialised = _make_project(
        tmp_path / "uninitialised-project", "UNI", initialised=False
    )

    owner = ownership.resolve_owner_for_repo_root(uninitialised)

    _assert_safe_fallback(owner, current_repo)
    assert Path(owner.worklog_dir).resolve() != (
        uninitialised / ".worklog"
    ).resolve()


def test_creation_target_unknown_prefix_falls_back_to_current_store(
    current_repo: Path,
) -> None:
    """An unmatched owning prefix falls back to the current store, flagged."""
    ownership = _ownership()

    owner = ownership.resolve_creation_target(prefix="ZZZ")

    _assert_safe_fallback(owner, current_repo)


def test_creation_target_unknown_parent_prefix_falls_back(
    current_repo: Path,
) -> None:
    """An unmatched parent id prefix falls back to the current store, flagged."""
    ownership = _ownership()

    owner = ownership.resolve_creation_target(
        parent_id="ZZZ-0MABCDEFG00123456"
    )

    _assert_safe_fallback(owner, current_repo)


def test_creation_target_without_ownership_inputs_falls_back_unresolved(
    current_repo: Path,
) -> None:
    """No ownership evidence falls back to the cwd store with ``resolved=False``."""
    ownership = _ownership()

    owner = ownership.resolve_creation_target()

    _assert_safe_fallback(owner, current_repo)


def test_unresolved_resolution_logs_a_warning(
    current_repo: Path,
    plain_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unresolved ownership lookup emits a warning log record."""
    ownership = _ownership()
    caplog.set_level(logging.WARNING)

    owner = ownership.resolve_owner_for_path(plain_dir / "nested" / "notes.txt")

    assert owner.resolved is False
    assert any(record.levelno >= logging.WARNING for record in caplog.records)
