#!/usr/bin/env python3
"""Shared ownership-resolution helper for code-driven work-item creation.

Single source of truth for deciding **which repository's worklog store** owns
a work item that a skill creates on the agent's behalf (triage,
agent-log-review, refactor, audit). The rule is the parent work-item's
ownership rule: a work item belongs in the repository whose code its
acceptance criteria will change, never blindly in the cwd store.

Resolution order for :func:`resolve_creation_target` (highest first):

1. ``parent_id`` — a child created under ``--parent`` inherits the parent
   item's repository (its prefix is resolved through the shared
   prefix-to-sibling scan in :mod:`shared.status_lifecycle`).
2. ``repo_root`` — an explicit repository root with an initialised
   ``.worklog`` store.
3. ``owning_path`` — the git top-level containing the owning path, when that
   repository has an initialised ``.worklog`` store.
4. ``prefix`` — the shared prefix-to-sibling scan.
5. cwd-chain safe fallback: the current repository's initialised store
   (``status_lifecycle``'s detection), always marked ``resolved=False`` with
   a warning.

A worktree's committed ``.worklog/`` (``config.yaml`` only, never
initialised) is never an owner: a path inside an implement worktree falls
through to the main checkout's initialised store. Unresolved ownership is
never silent — the fallback target is returned with ``resolved=False`` and a
``WARNING`` is logged, so a creation site can never silently write into a
foreign repository's store.
"""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from shared import status_lifecycle

LOG = logging.getLogger(__name__)

#: Git environment variables that redirect repository discovery. Cleared for
#: the ownership probe so an ambient ``GIT_DIR`` cannot resolve the owning
#: repository to something other than the path being inspected.
_GIT_OVERRIDE_ENV_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


@dataclass(frozen=True)
class WorklogOwner:
    """Resolved owner of a work item: a repository and its worklog store.

    ``resolved`` is ``True`` only when ownership was positively determined.
    A safe fallback is always ``resolved=False`` with a non-empty ``reason``
    and ``worklog_dir`` pointing at the current repository's store (or
    ``None`` when no initialised store exists anywhere on the cwd chain).
    """

    repo_root: Path
    worklog_dir: Path | None
    resolved: bool
    reason: str


def _nearest_existing(path: Path) -> Path:
    """Return the nearest existing directory at or above *path*."""
    probe = path.expanduser()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if probe.exists() and not probe.is_dir():
        probe = probe.parent
    return probe


def _git_toplevel(path: Path) -> Path | None:
    """Return the git work-tree root containing *path*, or ``None``.

    Walks up to the nearest existing ancestor first so a not-yet-created file
    or directory still resolves its owning repository.
    """
    probe = _nearest_existing(path)
    env = os.environ.copy()
    for name in _GIT_OVERRIDE_ENV_VARS:
        env.pop(name, None)
    try:
        proc = subprocess.run(
            ["git", "-C", str(probe), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    top = (proc.stdout or "").strip()
    return Path(top) if top else None


def _initialised_owner(repo_root: Path, reason: str) -> WorklogOwner | None:
    """Return a resolved owner when *repo_root* has an initialised store."""
    store = repo_root / ".worklog"
    if not status_lifecycle._is_initialized_worklog(store):
        return None
    return WorklogOwner(
        repo_root=repo_root,
        worklog_dir=store,
        resolved=True,
        reason=reason,
    )


def _owner_for_prefix(prefix: str) -> WorklogOwner | None:
    """Resolve *prefix* through the shared prefix-to-sibling scan."""
    worklog_dir = status_lifecycle._find_worklog_dir_by_prefix(prefix)
    if worklog_dir is None:
        return None
    if not status_lifecycle._is_initialized_worklog(worklog_dir):
        return None
    return WorklogOwner(
        repo_root=worklog_dir.parent,
        worklog_dir=worklog_dir,
        resolved=True,
        reason=f"work-item prefix {prefix} resolved to {worklog_dir}",
    )


def _safe_fallback(reason: str) -> WorklogOwner:
    """Return the current repository's store, flagged unresolved, and warn.

    Never returns a foreign repository's store: the fallback is always the
    initialised ``.worklog`` found on the current cwd chain.
    """
    worklog_dir = status_lifecycle._detect_worklog_dir()
    if worklog_dir is not None:
        owner = WorklogOwner(
            repo_root=worklog_dir.parent,
            worklog_dir=worklog_dir,
            resolved=False,
            reason=reason,
        )
    else:
        owner = WorklogOwner(
            repo_root=Path.cwd(),
            worklog_dir=None,
            resolved=False,
            reason=f"{reason}; no initialised .worklog on the cwd chain",
        )
    LOG.warning(
        "Work-item ownership unresolved (%s); using safe fallback store %s",
        owner.reason,
        owner.worklog_dir if owner.worklog_dir is not None else "<none>",
    )
    return owner


def resolve_owner_for_repo_root(repo_root: str | os.PathLike[str]) -> WorklogOwner:
    """Resolve the owner for an explicit repository root.

    Returns a resolved owner when ``<repo_root>/.worklog`` is initialised;
    an uninitialised or non-existent store is not an owner and falls back
    safely to the current repository's store (``resolved=False``, warned).
    """
    root = Path(repo_root)
    owner = _initialised_owner(
        root, f"initialised .worklog store at {root / '.worklog'}"
    )
    if owner is not None:
        return owner
    return _safe_fallback(f"repository {root} has no initialised .worklog store")


def resolve_owner_for_path(path: str | os.PathLike[str]) -> WorklogOwner:
    """Resolve the owning repository from an owning *path*.

    Finds the git top-level containing *path* (walking up from the nearest
    existing ancestor for a not-yet-created path) and resolves that
    repository's initialised ``.worklog`` store. A path outside any git
    repository, or inside a repository with no initialised store, falls back
    safely to the current repository's store (``resolved=False``, warned).
    """
    target = Path(path)
    top = _git_toplevel(target)
    if top is None:
        return _safe_fallback(f"path {target} is not inside a git repository")
    owner = _initialised_owner(
        top, f"git top-level {top} for {target} owns an initialised store"
    )
    if owner is not None:
        return owner
    return _safe_fallback(
        f"repository {top} for path {target} has no initialised .worklog store"
    )


def resolve_creation_target(
    *,
    parent_id: str | None = None,
    repo_root: str | os.PathLike[str] | None = None,
    owning_path: str | os.PathLike[str] | None = None,
    prefix: str | None = None,
) -> WorklogOwner:
    """Resolve the worklog store that owns a newly created work item.

    Precedence, highest first:

    1. ``parent_id`` — child creation under ``--parent`` inherits the parent
       item's repository via the shared prefix-to-sibling scan.
    2. ``repo_root`` — :func:`resolve_owner_for_repo_root`.
    3. ``owning_path`` — :func:`resolve_owner_for_path`.
    4. ``prefix`` — the shared prefix-to-sibling scan.
    5. cwd-chain safe fallback, marked ``resolved=False`` and warned.

    Each supplied evidence source is tried in order; unresolved evidence
    falls through to the next source, and if none resolves, the safe fallback
    returns the **current** repository's store — never a foreign store.
    """
    reasons: list[str] = []

    if parent_id:
        parent_prefix = status_lifecycle._extract_work_item_prefix(
            [str(parent_id)]
        )
        if parent_prefix:
            owner = _owner_for_prefix(parent_prefix)
            if owner is not None:
                return owner
            reasons.append(
                f"parent {parent_id} prefix {parent_prefix} did not resolve"
            )
        else:
            reasons.append(f"parent id {parent_id} has no work-item prefix")

    if repo_root is not None:
        root = Path(repo_root)
        owner = _initialised_owner(
            root, f"initialised .worklog store at {root / '.worklog'}"
        )
        if owner is not None:
            return owner
        reasons.append(f"repository {root} has no initialised .worklog store")

    if owning_path is not None:
        target = Path(owning_path)
        top = _git_toplevel(target)
        if top is None:
            reasons.append(
                f"owning path {target} is not inside a git repository"
            )
        else:
            owner = _initialised_owner(
                top,
                f"git top-level {top} for {target} owns an initialised store",
            )
            if owner is not None:
                return owner
            reasons.append(
                f"repository {top} for owning path {target} has no "
                "initialised .worklog store"
            )

    if prefix:
        owner = _owner_for_prefix(prefix)
        if owner is not None:
            return owner
        reasons.append(f"prefix {prefix} did not match a sibling repository")

    reason = (
        "; ".join(reasons)
        if reasons
        else "no ownership evidence supplied"
    )
    return _safe_fallback(reason)
