#!/usr/bin/env python3
"""Refuse commits on ``dev`` in the **main checkout** (SA-0MWM8XZNI0028SRU).

The published-tip invariant that :func:`implement._resolve_start_base` relies
on assumes the main checkout's ``dev`` is only ever advanced by a
**fast-forward** from an already-pushed tip. A commit made *directly on
``dev`` in the main checkout* — by an ad-hoc agent session or by one of the
skill commit helpers — poisons the shared ref: ``implement.py start`` then
refuses every new worktree with "local dev is not a known pushed tip" until
the foreign commits are reconciled.

This module is the **single predicate** shared by the Python commit helpers:

* ``skill/audit/scripts/audit_runner.py::_commit_config_remediation``
* ``skill/code-review/scripts/linter_runner.py::_commit_changes``
* ``skill/code_review/scripts/linter_runner.py::_commit_changes``

and mirrors the policy implemented (independently, in POSIX ``sh`` so the hook
has no Python dependency) by ``.githooks/pre-commit``. Both read the same
operator-override environment variable, :data:`OVERRIDE_ENV`, so there is one
policy with two enforcement points (a skill helper and the git hook).

Policy
------
Refuse only when **both** hold:

1. the checkout *is* the **main checkout** — ``git rev-parse --git-dir`` and
   ``--git-common-dir`` resolve to the same directory. A linked worktree has a
   distinct git-dir (``<main>/.git/worktrees/<name>``), so worktree commits are
   always allowed; and
2. the current branch is ``dev`` — a detached ``HEAD`` (mid-rebase, a
   verification checkout) is never ``dev`` and is allowed.

Any git error (not a repository, failed ``rev-parse``, unavailable git) fails
**open**: the guard must never block legitimate work because it cannot
determine the state.

Operator override: ``ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1`` is the deliberate
escape hatch for a hot-fix the operator intends to land straight on ``dev``.

Stdlib-only on purpose, so any skill can import it without pulling in a
dependency graph.
"""  # noqa: EXE001

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

LOG = logging.getLogger("skill.shared.main_checkout_guard")

#: The deliberate operator override for a hot-fix committed straight onto
#: ``dev`` in the main checkout. Matches ``.githooks/pre-commit`` verbatim.
OVERRIDE_ENV = "ALLOW_MAIN_CHECKOUT_DEV_COMMIT"

#: The protected integration branch.
PROTECTED_BRANCH = "dev"

#: Values of :data:`OVERRIDE_ENV` that count as an operator opt-in.
_TRUTHY = {"1", "true", "yes", "on"}


def _run_git(
    repo_root: str | os.PathLike[str], args: Sequence[str]
) -> subprocess.CompletedProcess[str]:
    """Run one read-only ``git`` command, capturing output.

    Failures are returned (never raised): the caller treats a non-zero return
    code as "cannot determine" and fails open.
    """
    try:
        return subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        # A missing git / refused exec / timeout: report a failure result.
        LOG.debug("main_checkout_guard: git %s failed: %s", args, exc)
        return subprocess.CompletedProcess(args=list(args), returncode=1, stdout="", stderr=str(exc))


def _is_main_checkout(repo_root: str | os.PathLike[str]) -> bool:
    """True when *repo_root* is the main checkout (not a linked worktree)."""
    git_dir = _run_git(repo_root, ["rev-parse", "--git-dir"])
    common_dir = _run_git(repo_root, ["rev-parse", "--git-common-dir"])
    if git_dir.returncode != 0 or common_dir.returncode != 0:
        return False
    try:
        base = Path(repo_root).resolve()
        gd = (base / git_dir.stdout.strip()).resolve()
        cd = (base / common_dir.stdout.strip()).resolve()
    except OSError:  # pragma: no cover - path resolution is best-effort
        return False
    return gd == cd


def current_branch(repo_root: str | os.PathLike[str]) -> str | None:
    """The current branch name, or ``None`` on a detached ``HEAD`` / error."""
    result = _run_git(repo_root, ["symbolic-ref", "--short", "-q", "HEAD"])
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def override_requested(env: Mapping[str, str] | None = None) -> bool:
    """True when the operator override environment variable is set truthily."""
    source = os.environ if env is None else env
    return source.get(OVERRIDE_ENV, "").strip().lower() in _TRUTHY


def main_checkout_dev_commit_refusal(
    repo_root: str | os.PathLike[str],
    *,
    branch: str | None = None,
    env: Mapping[str, str] | None = None,
    parent_branch: str = PROTECTED_BRANCH,
) -> str | None:
    """Return an actionable refusal message, or ``None`` when the commit is allowed.

    Args:
        repo_root: The checkout the commit would land in.
        branch: The branch being committed to; resolved from *repo_root* when
            omitted (``None`` means a detached ``HEAD`` and is always allowed).
        env: Environment mapping used for the override check (defaults to
            :data:`os.environ`).
        parent_branch: The protected integration branch (default ``dev``).

    Returns:
        A refusal message when *repo_root* is the main checkout on
        *parent_branch* and the override is not set; otherwise ``None``.
    """
    if override_requested(env):
        if _is_main_checkout(repo_root) and (branch or current_branch(repo_root)) == parent_branch:
            LOG.info(
                "%s set: allowing a commit on %s in the main checkout",
                OVERRIDE_ENV,
                parent_branch,
            )
        return None
    resolved_branch = branch if branch is not None else current_branch(repo_root)
    if resolved_branch != parent_branch:
        return None
    if not _is_main_checkout(repo_root):
        return None
    return (
        f"Refusing to commit on '{parent_branch}' in the main checkout "
        f"({repo_root}): the main checkout's {parent_branch} must only "
        f"fast-forward from an already-pushed tip (the published-tip "
        f"invariant). Make the change in a worktree created by "
        f"`implement.py start`, or — for a deliberate operator hot-fix — "
        f"re-run with {OVERRIDE_ENV}=1. To reconcile already-unpushed "
        f"{parent_branch} commits, run scripts/reconcile-unpushed-dev.sh."
    )
