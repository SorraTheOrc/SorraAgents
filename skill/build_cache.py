
# <!-- REFACTOR-SA-0MXRY6JMQ003Q1EQ
# smell: simplification
# severity: medium
# description: Return the condition `_entry_complete(entry, key) is not None` directly
# -->

# <!-- REFACTOR-SA-0MXRY6CMW007KO9Q
# smell: unused_import
# severity: critical
# description: Consider f-string instead of string join
# -->

# <!-- REFACTOR-SA-0MXRY6527009GJHA
# smell: unknown
# severity: medium
# description: Use `list` or `list.copy` to create a copy of a list
# -->
"""Content-addressed build-output cache shared across worktrees.

Every worktree of a repository rebuilds its own gitignored
``packages/shared/dist`` at ``implement.py start``, at ``finish`` and again
after a recovery rebase, even when another worktree already produced the
identical output from the identical inputs. This module stores that output
under a key derived purely from the package **inputs**:

* the contents of ``packages/shared/src/**`` (sources),
* the repository lockfile(s) (``package-lock.json`` / ``npm-shrinkwrap.json``
  / ``yarn.lock`` / ``pnpm-lock.yaml``, root and shared package),
* the build configuration (root and shared ``package.json`` plus every
  ``tsconfig*.json`` at the root or under the shared package),
* the toolchain version (``node --version``, ``npm --version`` and, when
  installed, the ``typescript`` package version).

Entries live in the repository's shared namespace
(``<main-checkout>/.worklog/build-cache`` for linked worktrees, falling back
to ``<git-common-dir>/build-cache`` or a checkout-local ``.build-cache``)
— the same shape as :mod:`test_cache` and the pre-push hook's
``mirror_suite_cache``.

Fail-closed contract
--------------------
* A hit is served **only** when the recomputed key matches the entry's key and
  the entry passes full manifest validation (``metadata.json`` present and
  parseable, every recorded file present with the recorded SHA-256, no missing
  or unexpected files). Anything else — missing entry, partial write, corrupt
  file, unresolvable input or unavailable toolchain — returns a miss, and the
  caller builds normally.
* Writers assemble the entry in a private ``.publish.*`` temp directory and
  publish it with a single atomic rename, so a concurrent reader observes
  either no entry or a complete one. Concurrent writers of the same key race
  safely: the first complete entry wins and the others discard their temp
  tree; an incomplete (crash-leftover) entry is moved aside and replaced.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

LOG = logging.getLogger("build_cache")

#: Cache key namespace/version; bumping it invalidates every old entry.
KEY_NAMESPACE = "worklog.shared_build_cache.v1"
#: Number of hex characters kept from the SHA-256 (mirrors ``test_cache``).
KEY_LENGTH = 32
#: Layout/format version recorded in ``metadata.json``.
CACHE_VERSION = 1

#: Shared workspace package whose ``dist`` is the cached build output.
SHARED_PACKAGE_DIR = Path("packages") / "shared"
SHARED_DIST_RELPATH = SHARED_PACKAGE_DIR / "dist"

#: Lockfiles whose content is part of the build inputs (relative to the
#: checkout root). Missing lockfiles are a well-defined "none present" input.
_LOCKFILE_CANDIDATES = (
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "packages/shared/package-lock.json",
    "packages/shared/npm-shrinkwrap.json",
)

#: Environment variables that override ``git``'s notion of the repository;
#: stripped so a worktree's cache namespace is resolved from its own path,
#: never from an ambient hook/test override.
_GIT_OVERRIDE_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_PREFIX",
)


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    for name in _GIT_OVERRIDE_ENV:
        env.pop(name, None)
    return env


def _resolve_git_paths(root: Path) -> tuple[Path, Path] | None:
    """Return ``(git_dir, common_dir)`` for *root* or ``None``.

    A linked worktree has a different ``git_dir`` (``<common>/worktrees/<n>``)
    from its ``common_dir`` (the main checkout's ``.git``); a submodule or a
    normal checkout has them equal.
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-dir", "--git-common-dir"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = proc.stdout.splitlines()
    if len(lines) < 2:
        return None

    def _absolute(value: str) -> Path:
        path = Path(value.strip())
        if not path.is_absolute():
            path = root / path
        try:
            return path.resolve()
        except OSError:
            return path

    return _absolute(lines[0]), _absolute(lines[1])


def cache_dir(worktree_path: str | Path) -> Path:
    """Resolve the repository-shared build-cache directory for a checkout.

    Resolution mirrors :func:`test_cache.cache_dir`:

    1. A linked worktree shares the **main checkout's** namespace:
       ``<main>/.worklog/build-cache`` when the main checkout has
       ``.worklog``, else ``<git-common-dir>/build-cache``. A worktree-local
       ``.worklog`` is deliberately ignored so every worktree shares one
       store.
    2. A main checkout uses ``<repo>/.worklog/build-cache`` when it has
       ``.worklog``, else ``<git-dir>/build-cache``.
    3. A non-git directory falls back to ``<repo>/.build-cache``.
    """
    root = Path(worktree_path).resolve()
    worklog = root / ".worklog"
    git_paths = _resolve_git_paths(root)
    if git_paths is not None:
        git_dir, common_dir = git_paths
        if git_dir != common_dir:
            main_root = common_dir.parent if common_dir.name == ".git" else None
            if main_root is not None and (main_root / ".worklog").is_dir():
                return main_root / ".worklog" / "build-cache"
            return common_dir / "build-cache"
        if worklog.is_dir():
            return worklog / "build-cache"
        return git_dir / "build-cache"
    if worklog.is_dir():
        return worklog / "build-cache"
    return root / ".build-cache"


# ---------------------------------------------------------------------------
# Input hashing
# ---------------------------------------------------------------------------


def _hash_file_into(hasher: hashlib._Hash, path: Path) -> None:
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)


def _hash_sources(src_dir: Path) -> str | None:
    """Hash every file under ``packages/shared/src`` (path + content).

    Any symlink, non-regular entry or unreadable file makes the inputs
    unresolvable (``None``) so the caller falls back to a real build.
    """
    hasher = hashlib.sha256()
    try:
        for dirpath, dirnames, filenames in os.walk(src_dir, followlinks=False):
            dirnames.sort()
            filenames.sort()
            base = Path(dirpath)
            for dirname in dirnames:
                if (base / dirname).is_symlink():
                    return None
            for name in filenames:
                path = base / name
                if path.is_symlink() or not path.is_file():
                    return None
                rel = path.relative_to(src_dir).as_posix()
                hasher.update(rel.encode("utf-8"))
                hasher.update(b"\0")
                _hash_file_into(hasher, path)
                hasher.update(b"\0")
    except OSError:
        return None
    return hasher.hexdigest()


def _hash_lockfiles(root: Path) -> str | None:
    """Hash the lockfile(s) present in *root* (or a 'none' marker)."""
    hasher = hashlib.sha256()
    found = 0
    try:
        for rel in _LOCKFILE_CANDIDATES:
            path = root / rel
            if not path.exists():
                continue
            if path.is_symlink() or not path.is_file():
                return None
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\0")
            _hash_file_into(hasher, path)
            hasher.update(b"\0")
            found += 1
    except OSError:
        return None
    if not found:
        hasher.update(b"no-lockfile")
    return hasher.hexdigest()


def _hash_build_config(root: Path, shared: Path) -> str | None:
    """Hash the manifests and ``tsconfig*.json`` build configuration."""
    hasher = hashlib.sha256()
    required = (root / "package.json", shared / "package.json")
    for path in required:
        if path.is_symlink() or not path.is_file():
            return None
        try:
            rel = path.relative_to(root).as_posix()
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\0")
            _hash_file_into(hasher, path)
            hasher.update(b"\0")
        except OSError:
            return None

    configs: list[Path] = []
    try:
        configs.extend(sorted(root.glob("tsconfig*.json")))
        for path in sorted(shared.rglob("tsconfig*.json")):
            configs.append(path)
    except OSError:
        return None
    for path in sorted(set(configs), key=lambda p: p.relative_to(root).as_posix()):
        if path.is_symlink() or not path.is_file():
            return None
        try:
            rel = path.relative_to(root).as_posix()
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\0")
            _hash_file_into(hasher, path)
            hasher.update(b"\0")
        except OSError:
            return None
    return hasher.hexdigest()


def _probe_toolchain_versions(worktree_path: str) -> str | None:
    """Return a stable toolchain fingerprint, or ``None`` when unresolvable.

    Probes ``node --version`` and ``npm --version`` (both required) and adds
    the installed ``typescript`` package version when present. Any probe
    failure returns ``None`` — the cache is disabled rather than keyed on an
    unproven toolchain (fail-closed).
    """
    parts: list[str] = []
    for binary, args in (("node", ["--version"]), ("npm", ["--version"])):
        try:
            proc = subprocess.run(
                [binary, *args],
                cwd=worktree_path,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
                env=_git_env(),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        version = proc.stdout.strip()
        if proc.returncode != 0 or not version:
            return None
        parts.append(f"{binary}:{version}")
    root = Path(worktree_path)
    for candidate in (
        root / SHARED_PACKAGE_DIR / "node_modules" / "typescript" / "package.json",
        root / "node_modules" / "typescript" / "package.json",
    ):
        try:
            if candidate.is_file():
                data = json.loads(candidate.read_text(encoding="utf-8"))
                version = data.get("version") if isinstance(data, dict) else None
                if isinstance(version, str) and version:
                    parts.append(f"typescript:{version}")
                    break
        except (OSError, ValueError):
            continue
    return "|".join(parts)


def compute_input_hash(worktree_path: str) -> dict[str, Any] | None:
    """Compute the content-addressed build key for *worktree_path*.

    Returns ``{"key", "components"}`` where ``components`` records each group
    digest, or ``None`` when the inputs cannot be fully resolved (no shared
    package/src tree, missing manifests, unreadable source/config/lockfile,
    or an unavailable toolchain). A ``None`` result means "do not use the
    cache" — the caller builds normally (fail-closed).
    """
    root = Path(worktree_path).resolve()
    shared = root / SHARED_PACKAGE_DIR
    src_dir = shared / "src"
    if shared.is_symlink() or not shared.is_dir():
        return None
    if src_dir.is_symlink() or not src_dir.is_dir():
        return None
    toolchain = _probe_toolchain_versions(str(root))
    if not toolchain:
        return None
    sources = _hash_sources(src_dir)
    lockfiles = _hash_lockfiles(root)
    build_config = _hash_build_config(root, shared)
    if sources is None or lockfiles is None or build_config is None:
        return None
    raw = "\0".join(
        (KEY_NAMESPACE, sources, lockfiles, build_config, toolchain)
    )
    key = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:KEY_LENGTH]
    return {
        "key": key,
        "components": {
            "sources": sources,
            "lockfiles": lockfiles,
            "build_config": build_config,
            "toolchain": hashlib.sha256(toolchain.encode("utf-8")).hexdigest(),
        },
    }


# ---------------------------------------------------------------------------
# Entry validation, atomic publish, restore
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    _hash_file_into(hasher, path)
    return hasher.hexdigest()


def _manifest(dist: Path) -> dict[str, str] | None:
    """Return ``{relpath: sha256}`` for *dist*, or ``None`` if not cacheable."""
    files: dict[str, str] = {}
    try:
        for dirpath, dirnames, filenames in os.walk(dist, followlinks=False):
            dirnames.sort()
            filenames.sort()
            base = Path(dirpath)
            for dirname in dirnames:
                if (base / dirname).is_symlink():
                    return None
            for name in filenames:
                path = base / name
                if path.is_symlink() or not path.is_file():
                    return None
                files[path.relative_to(dist).as_posix()] = _sha256_file(path)
    except OSError:
        return None
    return files


def _entry_complete(entry: Path, key: str) -> dict[str, Any] | None:
    """Validate *entry* fully; return its metadata only when complete."""
    if entry.is_symlink() or not entry.is_dir():
        return None
    meta_path = entry / "metadata.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    if meta.get("version") != CACHE_VERSION or meta.get("key") != key:
        return None
    recorded = meta.get("files")
    if not isinstance(recorded, dict) or not recorded:
        return None
    dist = entry / "dist"
    if dist.is_symlink() or not dist.is_dir():
        return None
    try:
        actual: dict[str, Path] = {}
        for dirpath, dirnames, filenames in os.walk(dist, followlinks=False):
            dirnames.sort()
            filenames.sort()
            base = Path(dirpath)
            for dirname in dirnames:
                if (base / dirname).is_symlink():
                    return None
            for name in filenames:
                path = base / name
                if path.is_symlink() or not path.is_file():
                    return None
                actual[path.relative_to(dist).as_posix()] = path
    except OSError:
        return None
    if set(actual) != set(recorded):
        return None
    for rel, path in actual.items():
        expected = recorded.get(rel)
        if not isinstance(expected, str):
            return None
        try:
            if _sha256_file(path) != expected:
                return None
        except OSError:
            return None
    return meta


def entry_path(worktree_path: str | Path, key: str) -> Path:
    """The cache entry directory for *key* in *worktree_path*'s namespace."""
    return cache_dir(worktree_path) / key


def lookup(worktree_path: str | Path, key: str) -> dict[str, Any] | None:
    """Return validated metadata for *key*, or ``None`` (fail-closed miss)."""
    if not key:
        return None
    return _entry_complete(cache_dir(worktree_path) / key, key)


def _publish(
    tmp: Path, entry: Path, key: str, cache_root: Path
) -> bool:
    """Atomically publish *tmp* as *entry* (concurrent-writer safe)."""
    for _attempt in range(2):
        try:
            os.rename(tmp, entry)
            return True
        except OSError:
            if not entry.exists():
                return False
            if _entry_complete(entry, key) is not None:
                # A concurrent writer published the identical content-addressed
                # entry first: that is a successful publish.
                return True
            trash = cache_root / f".trash.{key}.{os.getpid()}.{uuid.uuid4().hex}"
            try:
                os.rename(entry, trash)
            except OSError:
                if _entry_complete(entry, key) is not None:
                    return True
                return False
            shutil.rmtree(trash, ignore_errors=True)
    return False


def store(worktree_path: str | Path, key: str) -> Path | None:
    """Publish the worktree's ``packages/shared/dist`` under *key*.

    Builds the entry in a private ``.publish.*`` temp directory and publishes
    it atomically. Returns the published entry path on success, or ``None``
    when there is nothing cacheable or publishing fails (best-effort — never
    fails a build).
    """
    if not key:
        return None
    root = Path(worktree_path).resolve()
    source = root / SHARED_DIST_RELPATH
    if source.is_symlink() or not source.is_dir():
        return None
    try:
        cache_root = cache_dir(str(root))
        cache_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        LOG.warning("build cache: cannot create cache root (%s)", exc)
        return None
    entry = cache_root / key
    tmp = cache_root / f".publish.{key}.{os.getpid()}.{uuid.uuid4().hex}"
    try:
        shutil.copytree(source, tmp / "dist", symlinks=True)
        files = _manifest(tmp / "dist")
        if not files:
            LOG.info("build cache: empty or uncacheable dist at %s", source)
            return None
        meta = {
            "version": CACHE_VERSION,
            "key": key,
            "created_at": time.time(),
            "files": files,
        }
        (tmp / "metadata.json").write_text(
            json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8"
        )
        if not _publish(tmp, entry, key, cache_root):
            LOG.warning("build cache: could not publish entry %s", entry)
            return None
        return entry
    except OSError as exc:
        LOG.warning("build cache: cannot store entry %s (%s)", key, exc)
        return None
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def _stamp_tree_mtime(root: Path, when: float | None = None) -> None:
    """Stamp every file and directory under *root* with *when* (default: now).

    ``shutil.copytree`` uses copy2 semantics and preserves the source's
    original mtimes. When the source is a build-cache entry published before
    the current worktree was checked out, the restored ``dist`` would be older
    than the worktree's sources and mtime-based freshness checks (ContextHub's
    ``tests/global-setup.ts`` shared-dist preflight) would reject a usable
    build. Stamping the restored subtree with the restore time keeps those
    checks meaningful; it is safe because entry integrity is validated by the
    content manifest, never by mtime. Any ``OSError`` propagates so the
    caller's restore fails closed to a real build.
    """
    stamp = time.time() if when is None else float(when)
    for dirpath, _dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames:
            os.utime(Path(dirpath) / name, (stamp, stamp))
        os.utime(dirpath, (stamp, stamp))


def restore(worktree_path: str | Path, key: str) -> bool:
    """Restore a validated cache entry into the worktree's ``dist``.

    Returns ``True`` only when the entry validated and its ``dist`` tree was
    copied into place. Any error leaves the caller to build normally
    (fail-closed); the previous ``dist`` is put back if the swap fails.

    Restored files and directories are stamped with the restore time: plain
    ``copytree`` (copy2) would preserve the cache entry's original mtimes, so
    a worktree checked out after the entry was published would receive a
    ``dist`` older than its sources — tripping the mtime-based shared-dist
    freshness preflight (ContextHub ``tests/global-setup.ts``) on a usable
    build (SA-0MXSN3CJA005IX8K).
    """
    root = Path(worktree_path).resolve()
    cache_root = cache_dir(str(root))
    entry = cache_root / key
    if _entry_complete(entry, key) is None:
        return False
    target = root / SHARED_DIST_RELPATH
    parent = target.parent
    if parent.is_symlink() or not parent.is_dir():
        return False
    tmp = parent / f".dist.restore.{os.getpid()}.{uuid.uuid4().hex}"
    backup: Path | None = None
    try:
        shutil.copytree(entry / "dist", tmp)
        # Stamp the restored subtree with the restore time so an entry older
        # than this worktree's checkout does not look stale to the mtime-based
        # shared-dist freshness preflight (SA-0MXSN3CJA005IX8K).
        _stamp_tree_mtime(tmp)
        if target.exists() or target.is_symlink():
            backup = parent / f".dist.backup.{os.getpid()}.{uuid.uuid4().hex}"
            os.rename(target, backup)
        os.rename(tmp, target)
    except OSError as exc:
        LOG.warning("build cache: restore of %s failed (%s)", key, exc)
        if backup is not None and not (target.exists() or target.is_symlink()):
            try:
                os.rename(backup, target)
            except OSError:
                pass
        return False
    finally:
        if tmp.exists() or tmp.is_symlink():
            shutil.rmtree(tmp, ignore_errors=True)
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)
    return True
