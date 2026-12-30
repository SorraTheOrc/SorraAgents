"""Shared worktree dependency provisioning helpers.

Extracted from ``implement.py`` (SA-0MWQZGZ83001RSO6) so the audit skill can
provision vendored ``node_modules`` trees in its throwaway worktrees.
"""
from __future__ import annotations

import configparser
import logging
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

from shared.expected_dirty import expected_dirty_paths_best_effort

LOG = logging.getLogger("skill.shared.worktree_deps")

#: Evidence line emitted when the prepared worktree declares nothing to
#: materialise (greppable contract, SA-0MX4LV06N007FJYA).
NO_DECLARATION_EVIDENCE = (
    "no expected-dirty declaration — nothing to materialise"
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Directories pruned by the nested ``node_modules`` discovery walk.
#: ``.git`` and ``.worklog`` are large/irrelevant trees; ``node_modules`` is
#: pruned so the walk never descends into a dependency tree's own nested
#: dependencies (OSL-0MUFG3PJA00379CT).
NESTED_NODE_MODULES_PRUNE_DIRS = frozenset({".git", ".worklog", "node_modules"})


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def iter_nested_node_modules(repo_root: str) -> Iterator[tuple[str, str]]:
    """Yield nested ``node_modules`` directories under the main checkout.

    Walks *repo_root* top-down, pruning
    :data:`NESTED_NODE_MODULES_PRUNE_DIRS` (so ``.git``/``.worklog`` trees are
    ignored and a ``node_modules`` directory is never descended into) and never
    following symlinked directories. The repository-root ``node_modules`` is
    excluded — it is owned by the root-node_modules symlink function.

    Args:
        repo_root: Absolute path to the main checkout.

    Yields:
        ``(rel_parent, rel_node_modules)`` POSIX-style paths relative to
        *repo_root*, e.g. ``(".pi/packages/x", ".pi/packages/x/node_modules")``.
    """
    repo = Path(repo_root)
    for dirpath, dirnames, _filenames in os.walk(repo, topdown=True):
        current = Path(dirpath)
        rel_parent = os.path.relpath(current, repo)
        # A nested candidate is a child named node_modules, but not the
        # repository-root one (handled separately).
        is_nested_candidate = rel_parent != "." and "node_modules" in dirnames
        # Prune heavy/irrelevant trees, dependency trees, and symlinked
        # directories (never follow — avoids loops and branch shadowing).
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in NESTED_NODE_MODULES_PRUNE_DIRS
            and not (current / name).is_symlink()
        )
        if not is_nested_candidate:
            continue
        if not (current / "node_modules").is_dir():  # pragma: no cover - defensive
            continue
        yield rel_parent, os.path.join(rel_parent, "node_modules")


def iter_declared_submodule_paths(repo_root: str | None) -> tuple[str, ...]:
    """Return the submodule paths declared by the main checkout's ``.gitmodules``.

    A nested ``node_modules`` inside one of these paths belongs to a *gitlink*,
    which is why the bootstrap ordering matters (SA-0MVTOR53E003IIEQ): a symlink
    created there while the submodule is still unchecked makes
    ``git submodule update --init`` refuse to clone ("destination path already
    exists and is not an empty directory"), and a symlink created *after* the
    init leaves the superproject reporting the submodule as modified unless the
    path is ignored inside the submodule.

    ``.gitmodules`` is read with :mod:`configparser` rather than a ``git``
    subprocess so the callers stay subprocess-free on their hot path (the
    submodule helper must issue exactly one ``git`` command: the update). A
    malformed or unreadable file is logged and treated as "no submodules",
    matching the fail-open contract.

    Nested submodules are covered implicitly: a candidate path *under* a
    declared path matches it as a prefix.

    Args:
        repo_root: Absolute path to the main checkout, or None if unknown.

    Returns:
        Declared submodule paths in declaration order, repository-relative and
        POSIX-normalised (e.g. ``("core",)``); empty when the repository has no
        ``.gitmodules`` or it declares no ``path``.
    """
    if not repo_root:
        return ()
    gitmodules = Path(repo_root) / ".gitmodules"
    if not gitmodules.is_file():
        return ()

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(gitmodules, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError) as exc:
        LOG.warning("Could not read submodule paths from %s: %s", gitmodules, exc)
        return ()

    paths: list[str] = []
    for section in parser.sections():
        if not section.lower().startswith("submodule "):
            continue
        rel = (parser.get(section, "path", fallback="") or "").strip()
        rel = rel.replace("\\", "/").strip("/")
        if rel and rel not in paths:
            paths.append(rel)
    return tuple(paths)


def enclosing_submodule_path(
    rel_path: str, submodule_paths: tuple[str, ...]
) -> str | None:
    """Return the declared submodule path containing *rel_path*, if any.

    Args:
        rel_path: Repository-relative path to test (POSIX or OS separators).
        submodule_paths: Declared submodule paths from
            :func:`iter_declared_submodule_paths`.

    Returns:
        The matching declared submodule path, or ``None`` when *rel_path* is
        outside every submodule.
    """
    rel = rel_path.replace("\\", "/").strip("/")
    for submodule_path in submodule_paths:
        if rel == submodule_path or rel.startswith(submodule_path + "/"):
            return submodule_path
    return None


def first_unpopulated_submodule(
    rel_path: str, submodule_paths: tuple[str, ...], worktree_root: Path
) -> str | None:
    """Return the first gitlink on the path to *rel_path* that has no checkout.

    Every directory git clones a submodule into must be empty when
    ``git submodule update --init`` runs, so a declared submodule path on the
    way to *rel_path* without a ``.git`` entry blocks symlink placement inside it.

    Args:
        rel_path: Repository-relative path to test.
        submodule_paths: Declared submodule paths.
        worktree_root: Absolute path to the worktree root.

    Returns:
        The first unpopulated submodule path on the way to *rel_path*, or
        ``None`` when all enclosing submodules are checked out.
    """
    rel = rel_path.replace("\\", "/").strip("/")
    for submodule_path in submodule_paths:
        sp_rel = submodule_path.replace("\\", "/").strip("/")
        if rel == sp_rel or rel.startswith(sp_rel + "/"):
            submodule_dir = worktree_root / submodule_path
            if not (submodule_dir / ".git").exists():
                return submodule_path
    return None


def ensure_worktree_local_exclude_entry(
    work_tree_dir: Path, entry: str
) -> bool:
    """Cover *entry* in *work_tree_dir*'s **own** git exclude file.

    A ``.gitignore`` pattern written as ``node_modules/`` (trailing slash)
    matches a directory but **not** a symlink, so a nested ``node_modules``
    symlink inside a submodule surfaces as an untracked entry there and the
    superproject then reports ``M <submodule>`` — a worktree that looks dirty
    for no reason (SA-0MVTOR53E003IIEQ). Adding the bare name to the internal
    exclude file hides it without touching a tracked ``.gitignore``.

    Only ever call this with a **submodule** checkout: its exclude file is
    work-tree-local (``<main>/.git/worktrees/<wt>/modules/<name>/info/exclude``
    in a linked worktree). The superproject's ``info/exclude`` is the shared
    main-checkout file and must never be written from a worktree.

    Idempotent: an existing entry is left untouched.

    Args:
        work_tree_dir: Root of the checkout whose exclude file to update.
        entry: The exclude entry to add (e.g. ``"node_modules"``).

    Returns:
        True when the entry is present afterwards, False on failure (logged at
        ``WARNING``; never fatal).
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-path", "info/exclude"],
            cwd=str(work_tree_dir),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        LOG.warning(
            "Could not locate the exclude file for %s: %s", work_tree_dir, exc
        )
        return False
    if result.returncode != 0:
        LOG.warning(
            "Could not locate the exclude file for %s (rc=%d): %s",
            work_tree_dir,
            result.returncode,
            result.stderr.strip(),
        )
        return False

    raw_path = result.stdout.strip()
    if not raw_path:
        return False
    exclude_path = Path(raw_path)
    if not exclude_path.is_absolute():
        exclude_path = (work_tree_dir / exclude_path).resolve()

    try:
        existing = (
            exclude_path.read_text(encoding="utf-8")
            if exclude_path.is_file()
            else ""
        )
    except OSError as exc:
        LOG.warning("Could not read %s: %s", exclude_path, exc)
        return False
    if entry in {line.strip() for line in existing.splitlines()}:
        return True

    try:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        with exclude_path.open("a", encoding="utf-8") as handle:
            if existing and not existing.endswith("\n"):
                handle.write("\n")
            handle.write(f"{entry}\n")
    except OSError as exc:
        LOG.warning("Could not update %s: %s", exclude_path, exc)
        return False

    LOG.info(
        "Excluded %r in %s so the nested symlink keeps the worktree clean.",
        entry,
        exclude_path,
    )
    return True


def ensure_nested_node_modules_symlinks(
    worktree_path: str, repo_root: str | None
) -> int:
    """Auto-symlink the main checkout's *nested* ``node_modules`` into a worktree.

    Companion to the root ``node_modules`` symlink function. On checkouts whose
    dependencies live in a nested/workspace package (for example a pi package
    under ``.pi/packages/<pkg>/node_modules``) the worktree would otherwise have
    no dependencies at all, so tools run from the worktree fail with
    ``Cannot find module``.

    For every nested ``node_modules`` directory discovered in the main checkout
    (:func:`iter_nested_node_modules`) this creates
    ``<worktree>/<rel>/node_modules`` as a symlink to
    ``<main-checkout>/<rel>/node_modules`` when ALL of these conditions hold:

    - the worktree has no entry at that path (dir or symlink) — never
      overwrite; AND
    - the parent directory ``<worktree>/<rel>`` already exists — never
      fabricate a package directory the branch removed (avoids shadowing
      branch state); AND
    - when the parent lies inside a declared submodule
      (:func:`iter_declared_submodule_paths`), that submodule is **checked
      out** (its work tree has a ``.git``). A symlink inside an uninitialised
      gitlink blocks ``git submodule update --init`` on the next start — the
      bootstrap-ordering defect of SA-0MVTOR53E003IIEQ.

    A link created inside a checked-out submodule is covered by that
    submodule's own exclude file (:func:`ensure_worktree_local_exclude_entry`)
    so the superproject does not report the parent as modified.

    Best-effort only: a per-candidate failure is logged at ``WARNING`` and does
    not abort; remaining candidates are still processed. Symlinks only — the
    helper never copies, installs, or invokes a package manager.

    Args:
        worktree_path: Absolute path to the worktree directory.
        repo_root: Absolute path to the main checkout, or None if unknown.

    Returns:
        Number of nested ``node_modules`` symlinks created.
    """
    if not repo_root:
        LOG.info("No repo root known; skipping nested node_modules symlinks.")
        return 0

    wt_root = Path(worktree_path)
    repo = Path(repo_root)
    submodule_paths = iter_declared_submodule_paths(repo_root)
    created = 0

    for rel_parent, rel_nm in iter_nested_node_modules(repo_root):
        wt_nm = wt_root / rel_nm
        wt_parent = wt_root / rel_parent
        enclosing_submodule = enclosing_submodule_path(rel_parent, submodule_paths)
        unpopulated = first_unpopulated_submodule(rel_parent, submodule_paths, wt_root)
        if os.path.lexists(wt_nm):
            if enclosing_submodule is not None and unpopulated is None:
                # Resume path: the link is already there, but an earlier run
                # (or the pre-fix ordering) may not have covered it — otherwise
                # the superproject reports `M <sub>` and the tree looks dirty.
                ensure_worktree_local_exclude_entry(wt_parent, wt_nm.name)
            LOG.info(
                "Worktree already has %s; skipping nested node_modules symlink.",
                wt_nm,
            )
            continue
        if not wt_parent.is_dir():
            LOG.info(
                "Worktree has no %s; skipping nested node_modules symlink "
                "(would fabricate a package directory).",
                wt_parent,
            )
            continue
        if unpopulated is not None:
            LOG.info(
                "Skipping nested node_modules symlink at %s: submodule %s is not "
                "checked out in the worktree, and a symlink inside the empty "
                "gitlink would block `git submodule update --init`.",
                wt_nm,
                unpopulated,
            )
            continue
        main_nm = repo / rel_nm
        try:
            os.symlink(str(main_nm), str(wt_nm), target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            LOG.warning(
                "Failed to symlink nested node_modules %s -> %s: %s",
                wt_nm,
                main_nm,
                exc,
            )
            continue
        LOG.info("Symlinked %s -> %s", wt_nm, main_nm)
        created += 1
        if enclosing_submodule is not None:
            ensure_worktree_local_exclude_entry(wt_parent, wt_nm.name)

    if created:
        LOG.info("Created %d nested node_modules symlink(s).", created)
    return created


def materialise_expected_dirty_paths(
    worktree_root: str | Path, host_root: str | Path
) -> list[str]:
    """Link the declared ``ignoreDirtyPaths`` into a prepared worktree.

    Declaration-driven companion to
    :func:`ensure_nested_node_modules_symlinks` (SA-0MX4LV06N007FJYA, epic
    SA-0MX4KM3UH009QG5N): the declaration is read from the **worktree being
    prepared** (it carries the audited commit's
    ``.pi/skills_extensions/implement/extension.json``), never from the host
    checkout, so a stale host declaration cannot mask a changed one.

    For each declared path, when the host checkout has a **directory** at that
    path, ``<worktree>/<path>`` is created as a symlink to
    ``<host>/<path>``. A pre-existing symlink whose target has moved (or is
    dangling) is reconciled; a pre-existing real file/directory at the target
    is **never** overwritten. Symlinks only — nothing is copied, installed or
    package-managed.

    Best-effort and never raises: every outcome is one greppable evidence line
    (callers append these to their evidence log):

    - ``declared path linked: <path>``
    - ``declared path skipped: <path> (<reason>)`` — ``absent in host``,
      ``not a directory in host``, ``target already exists``,
      ``already linked``, ``invalid declaration entry``
    - ``declared path materialisation failed: <path> (<err>)``
    - ``no expected-dirty declaration — nothing to materialise`` when the
      declaration is absent or malformed (a malformed declaration is warned by
      :func:`shared.expected_dirty.expected_dirty_paths_best_effort`, not fatal).

    Args:
        worktree_root: Absolute path to the worktree being prepared. The
            declaration is read from here.
        host_root: Absolute path to the host (main) checkout supplying the
            materialised directories.

    Returns:
        One evidence line per declared path (or the single no-declaration
        line), in declaration order.
    """
    worktree = Path(worktree_root)
    host = Path(host_root)

    declared = expected_dirty_paths_best_effort(worktree)
    if not declared:
        return [NO_DECLARATION_EVIDENCE]

    evidence: list[str] = []
    for rel in declared:
        try:
            # Refuse absolute or escaping entries — a declaration must never
            # widen beyond the repository tree.
            rel_norm = rel.strip().replace("\\", "/").strip("/")
            if not rel_norm or rel_norm.startswith("..") or "/../" in f"/{rel_norm}/":
                evidence.append(
                    f"declared path skipped: {rel} (invalid declaration entry)"
                )
                continue
            host_src = host / rel_norm
            wt_target = worktree / rel_norm
            if not os.path.lexists(host_src):
                evidence.append(
                    f"declared path skipped: {rel_norm} (absent in host)"
                )
                continue
            if not host_src.is_dir():
                evidence.append(
                    f"declared path skipped: {rel_norm} (not a directory in host)"
                )
                continue
            if os.path.lexists(wt_target):
                if wt_target.is_symlink():
                    try:
                        same = os.path.realpath(wt_target) == os.path.realpath(
                            host_src
                        )
                    except OSError:
                        same = False
                    if same:
                        evidence.append(
                            f"declared path skipped: {rel_norm} (already linked)"
                        )
                        continue
                    # Reconcile: the link's target moved or dangles.
                    os.unlink(wt_target)
                else:
                    evidence.append(
                        f"declared path skipped: {rel_norm} (target already exists)"
                    )
                    continue
            os.symlink(str(host_src), str(wt_target), target_is_directory=True)
            evidence.append(f"declared path linked: {rel_norm}")
        except (OSError, NotImplementedError) as exc:
            evidence.append(
                f"declared path materialisation failed: {rel} ({exc})"
            )
    return evidence
