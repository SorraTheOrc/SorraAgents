
# <!-- REFACTOR-SA-0MXRY6Z9Q007VKUV
# smell: unknown
# severity: medium
# description: Do not catch blind exception: `BaseException`
# -->

# <!-- REFACTOR-SA-0MXRY6RLO0024X96
# smell: ruff_specific
# severity: medium
# description: Unpacked variable `wt_a` is never used
# -->
"""Content-addressed shared build cache across worktrees (SA-0MXP8JP250008CSV).

Every worktree used to rebuild its own gitignored ``packages/shared/dist`` at
``start``, at ``finish`` and again after a recovery rebase. The build cache
keys the shared-package build output by a hash of the package **inputs**
(sources + lockfile + build config + toolchain version) and publishes the
output under a content-addressed entry shared by every worktree of the
repository (the main checkout's ``.worklog/build-cache``), the same shape as
the test-cache namespace.

What is pinned here
-------------------
* **AC1** — a build for input hash H is stored under key H and reused only
  when the recomputed key equals H; changing sources, the lockfile, the build
  config or the toolchain version changes the key and forces a rebuild.
* **AC2** — fail-closed: a missing, partial, tampered or key-mismatched entry
  causes a build, never a silent reuse; the ``built_tree``/``churn`` reporting
  and the post-rebase/freshness-guard rebuild path are unchanged.
* **AC3** — cross-worktree reuse: a second worktree at the same tree skips the
  build (``skipped: true`` with the recorded reason), restores the cached
  ``dist``, and the finish Timing Report has no ``build`` phase on a hit.
* **AC4** — concurrent writers are safe: entries are built in a private temp
  directory and published atomically, so readers never observe a partial
  entry and concurrent same-key writers never corrupt it.

Hermetic by construction: throwaway temp repositories/worktrees (the real
``git`` worktree resolution is exercised), external boundaries stubbed (the
``npm`` build command writes a fixture ``dist``).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

import build_cache
from shared import git_sandbox as gs
from shared.timing import Timer

from skill.implement.scripts import implement

TOOLCHAIN = "node:v20.11.0|npm:10.2.4|typescript:5.3.0"
_REAL_PROBE_TOOLCHAIN = build_cache._probe_toolchain_versions

_BUILD_PACKAGE_JSON = {
    "name": "@worklog/shared",
    "main": "./dist/index.js",
    "scripts": {"build": "tsc"},
}
_ROOT_PACKAGE_JSON = {
    "name": "fixture-workspace",
    "private": True,
    "workspaces": ["packages/*"],
    "scripts": {
        "build": "npm run build:shared",
        "build:shared": "cd packages/shared && npm run build",
    },
}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_shared_sources(root: Path, *, version: str = "1") -> None:
    """Write the shared-package inputs *root*'s build cache keys on."""
    _write(root / "package.json", json.dumps(_ROOT_PACKAGE_JSON) + "\n")
    _write(root / "tsconfig.json", '{"compilerOptions": {"strict": true}}\n')
    _write(root / "package-lock.json", '{"lockfileVersion": 3}\n')
    _write(root / ".gitignore", "packages/shared/dist/\n")
    _write(
        root / "packages" / "shared" / "package.json",
        json.dumps(_BUILD_PACKAGE_JSON) + "\n",
    )
    _write(
        root / "packages" / "shared" / "tsconfig.json",
        '{"compilerOptions": {"outDir": "dist"}}\n',
    )
    _write(
        root / "packages" / "shared" / "src" / "index.js",
        f"export const VERSION = '{version}';\n",
    )


@pytest.fixture(autouse=True)
def _stable_toolchain():
    """Pin the toolchain probe so the key is deterministic in every test."""
    with patch.object(
        build_cache, "_probe_toolchain_versions", return_value=TOOLCHAIN
    ):
        yield


def _git_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Main checkout + two linked worktrees at the same tree.

    Returns ``(main, worktree_a, worktree_b)``. The main checkout carries
    ``.worklog`` so the linked worktrees resolve the shared
    ``.worklog/build-cache`` namespace, mirroring production.
    """
    main = tmp_path / "main"
    main.mkdir()
    _write_shared_sources(main)
    gs.init_repo(main, sandbox_root=tmp_path)
    gs.commit_all(main, "initial fixture")
    (main / ".worklog").mkdir(exist_ok=True)
    wt_a = gs.add_worktree(main, tmp_path / "wt-a", "wl-wt-a")
    wt_b = gs.add_worktree(main, tmp_path / "wt-b", "wl-wt-b")
    return main, wt_a, wt_b


def _fake_build(dist_content: str = "exports.V = 1;\n"):
    """A ``run_cmd`` replacement that 'builds' by writing ``dist/index.js``."""
    calls: list[tuple[list[str], str | None]] = []

    def _run_cmd(cmd, cwd=None, **_kwargs):
        calls.append((list(cmd), str(cwd) if cwd else None))
        dist = Path(cwd) / "packages" / "shared" / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "index.js").write_text(dist_content, encoding="utf-8")
        return MagicMock(returncode=0, stdout="built", stderr="")

    return _run_cmd, calls


def _key_for(root: Path) -> str:
    computed = build_cache.compute_input_hash(str(root))
    assert computed is not None, "fixture inputs must be hashable"
    return computed["key"]


def _entry_dir(root: Path, key: str) -> Path:
    return build_cache.cache_dir(str(root)) / key


# ---------------------------------------------------------------------------
# AC1 — content-addressed key over sources/lockfile/build config/toolchain
# ---------------------------------------------------------------------------


def test_input_hash_is_stable_and_sensitive_to_every_input(tmp_path):
    root = tmp_path / "repo"
    _write_shared_sources(root)
    base = _key_for(root)
    assert _key_for(root) == base, "identical inputs must recompute the same key"

    mutations = {
        "sources": (
            root / "packages" / "shared" / "src" / "index.js",
            "export const VERSION = '2';\n",
        ),
        "lockfile": (
            root / "package-lock.json",
            '{"lockfileVersion": 3, "changed": true}\n',
        ),
        "build_config": (
            root / "packages" / "shared" / "tsconfig.json",
            '{"compilerOptions": {"outDir": "dist", "declaration": true}}\n',
        ),
    }
    for name, (path, changed) in mutations.items():
        original = path.read_text(encoding="utf-8")
        path.write_text(changed, encoding="utf-8")
        try:
            assert _key_for(root) != base, f"a {name} change must change the key"
        finally:
            path.write_text(original, encoding="utf-8")
        assert _key_for(root) == base

    # Toolchain version is part of the key too.
    with patch.object(
        build_cache, "_probe_toolchain_versions", return_value="node:v22.0.0|npm:10.2.4"
    ):
        assert _key_for(root) != base


def test_unresolvable_toolchain_disables_cache_fail_closed(tmp_path):
    main, wt_a, wt_b = _git_fixture(tmp_path)
    with patch.object(build_cache, "_probe_toolchain_versions", return_value=None):
        run_cmd, calls = _fake_build()
        with patch.object(implement, "run_cmd", side_effect=run_cmd):
            first = implement.run_build(str(wt_a))
            second = implement.run_build(str(wt_b))
    assert first["success"] is True and first["skipped"] is False
    assert second["success"] is True and second["skipped"] is False
    assert len(calls) == 2, "no cache may be used without a proven toolchain"
    assert not (main / ".worklog" / "build-cache").exists()


def test_probe_toolchain_versions_is_fail_closed_when_node_missing(tmp_path):
    real_probe = _REAL_PROBE_TOOLCHAIN
    with patch.object(
        build_cache.subprocess,
        "run",
        side_effect=FileNotFoundError(2, "node missing"),
    ):
        assert real_probe(str(tmp_path)) is None


# ---------------------------------------------------------------------------
# AC1/AC3 — store on build, cross-worktree reuse skips the build
# ---------------------------------------------------------------------------


def test_second_worktree_reuses_cached_build_and_skips_it(tmp_path):
    _main, wt_a, wt_b = _git_fixture(tmp_path)
    run_cmd, calls = _fake_build("exports.V = 'cached';\n")

    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        first = implement.run_build(str(wt_a))
        key = first["cache_key"]
        assert first["success"] is True
        assert first["skipped"] is False
        assert len(calls) == 1

        entry = _entry_dir(wt_a, key)
        assert entry.is_dir(), "the build must be stored under its input hash"
        meta = json.loads((entry / "metadata.json").read_text(encoding="utf-8"))
        assert meta["key"] == key
        assert build_cache.lookup(str(wt_a), key) is not None

        second = implement.run_build(str(wt_b))

    assert second["success"] is True
    assert second["skipped"] is True
    assert second["reason"] == "build_cache_hit"
    assert second["cache_key"] == key
    assert len(calls) == 1, "the second worktree must not invoke npm build"
    restored = wt_b / "packages" / "shared" / "dist" / "index.js"
    assert restored.read_text(encoding="utf-8") == "exports.V = 'cached';\n"


def test_worktree_and_main_share_one_build_cache_namespace(tmp_path):
    main, wt_a, wt_b = _git_fixture(tmp_path)
    assert build_cache.cache_dir(str(wt_a)) == main / ".worklog" / "build-cache"
    assert build_cache.cache_dir(str(wt_b)) == main / ".worklog" / "build-cache"
    assert build_cache.cache_dir(str(main)) == main / ".worklog" / "build-cache"


@pytest.mark.parametrize(
    ("target", "change"),
    [
        ("packages/shared/src/index.js", "export const VERSION = 'changed';\n"),
        ("package-lock.json", '{"lockfileVersion": 3, "update": 1}\n'),
        ("packages/shared/tsconfig.json", '{"compilerOptions": {"outDir": "out"}}\n'),
    ],
)
def test_input_change_on_second_worktree_forces_a_rebuild(tmp_path, target, change):
    _main, wt_a, wt_b = _git_fixture(tmp_path)
    run_cmd, calls = _fake_build()

    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        first = implement.run_build(str(wt_a))
        assert first["skipped"] is False
        old_key = first["cache_key"]

        (wt_b / target).parent.mkdir(parents=True, exist_ok=True)
        (wt_b / target).write_text(change, encoding="utf-8")
        rebuilt = implement.run_build(str(wt_b))

    assert rebuilt["success"] is True
    assert rebuilt["skipped"] is False, "a changed input must never reuse the old entry"
    assert rebuilt["cache_key"] != old_key
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# AC2 — fail-closed on missing/partial/corrupt entries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "damage",
    [
        "missing_metadata",
        "missing_dist_file",
        "tampered_dist_file",
        "key_mismatch",
        "extra_file",
    ],
)
def test_partial_or_corrupt_entry_falls_back_to_a_build(tmp_path, damage):
    _main, wt_a, wt_b = _git_fixture(tmp_path)
    run_cmd, calls = _fake_build()

    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        first = implement.run_build(str(wt_a))
        key = first["cache_key"]
        entry = _entry_dir(wt_a, key)

        if damage == "missing_metadata":
            (entry / "metadata.json").unlink()
        elif damage == "missing_dist_file":
            (entry / "dist" / "index.js").unlink()
        elif damage == "tampered_dist_file":
            (entry / "dist" / "index.js").write_text("corrupt", encoding="utf-8")
        elif damage == "key_mismatch":
            meta = json.loads((entry / "metadata.json").read_text(encoding="utf-8"))
            meta["key"] = "0" * len(key)
            (entry / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        elif damage == "extra_file":
            (entry / "dist" / "stray.js").write_text("stray", encoding="utf-8")

        assert build_cache.lookup(str(wt_a), key) is None
        second = implement.run_build(str(wt_b))

    assert second["success"] is True
    assert second["skipped"] is False, f"{damage} must not serve a silent reuse"
    assert len(calls) == 2, f"{damage} must fall back to a real build"


def test_missing_entry_on_second_worktree_builds(tmp_path):
    _main, _wt_a, wt_b = _git_fixture(tmp_path)
    run_cmd, calls = _fake_build()
    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        result = implement.run_build(str(wt_b))
    assert result["success"] is True
    assert result["skipped"] is False
    assert len(calls) == 1


def test_rebuild_and_freshness_guard_keep_built_tree_and_churn_reporting(tmp_path):
    """AC2: a cache-hit rebuild still records built_tree/churn; the guard fires."""
    main, wt_a, _wt_b = _git_fixture(tmp_path)
    run_cmd, _calls = _fake_build()
    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        first = implement.run_build(str(wt_a))
    assert first["skipped"] is False

    head_tree = gs.run_git(wt_a, ["rev-parse", "HEAD^{tree}"], check=True).stdout.strip()
    implement._clear_finish_progress()
    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        entry = implement._rebuild_tree_for_push(
            str(wt_a), "SA-TEST", reason="post_rebase"
        )

    assert entry["success"] is True
    assert entry["skipped"] is True, "the cached build serves the post-rebase rebuild"
    assert entry["built_tree"] == head_tree
    assert entry["churn"]["success"] is True
    assert "excluded_from_commit" in entry["churn"]
    assert implement._finish_progress_global["built_tree"] == head_tree

    # The freshness guard still fires when HEAD^{tree} moves after the rebuild.
    _write(wt_a / "packages" / "shared" / "src" / "new-file.js", "export const N = 1;\n")
    gs.commit_all(wt_a, "move the tree")
    new_tree = gs.run_git(wt_a, ["rev-parse", "HEAD^{tree}"], check=True).stdout.strip()
    assert new_tree != head_tree
    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        guard_entry = implement._ensure_built_tree_current(str(wt_a), "SA-TEST")
    assert guard_entry is not None
    assert guard_entry["reason"] == "freshness_guard"
    assert guard_entry["built_tree"] == new_tree
    assert main.joinpath(".worklog").is_dir()


# ---------------------------------------------------------------------------
# AC3 — start-time shared build reuses the cache; timing report omits build
# ---------------------------------------------------------------------------


def test_start_shared_build_restores_cached_dist_without_running_build(tmp_path):
    _main, wt_a, wt_b = _git_fixture(tmp_path)
    resolution = {
        "applicable": True,
        "ok": True,
        "package": "@worklog/shared",
        "expected_root": str(wt_a / "packages" / "shared"),
        "resolved_root": str(wt_a / "packages" / "shared"),
        "stale_dist": None,
    }

    def _ok_build(_command, build_cwd):
        dist = Path(build_cwd) / "packages" / "shared" / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "index.js").write_text("exports.V = 'start';\n", encoding="utf-8")
        return MagicMock(returncode=0, stdout="built", stderr="")

    with patch.object(
        implement, "_run_shared_build", side_effect=_ok_build
    ) as run_build_mock:
        first = implement._ensure_shared_build(str(wt_a), None, resolution)
        assert first["action"] == "built"
        assert run_build_mock.call_count == 1

        resolution_b = dict(resolution)
        resolution_b["expected_root"] = str(wt_b / "packages" / "shared")
        resolution_b["resolved_root"] = str(wt_b / "packages" / "shared")
        second = implement._ensure_shared_build(str(wt_b), None, resolution_b)

    assert second["action"] == "cache_hit"
    assert second["success"] is True
    assert second["skipped"] is True
    assert second["reason"] == "build_cache_hit"
    assert run_build_mock.call_count == 1, "start must not run npm build on a hit"
    assert (
        wt_b / "packages" / "shared" / "dist" / "index.js"
    ).read_text(encoding="utf-8") == "exports.V = 'start';\n"


def test_timing_report_omits_build_phase_on_a_cache_hit(tmp_path):
    _main, wt_a, wt_b = _git_fixture(tmp_path)
    run_cmd, _calls = _fake_build()
    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        implement.run_build(str(wt_a))

        with Timer("implement") as root, Timer("phase_finish"):
            hit = implement.run_build(str(wt_b))
        hit_report = root.render()

    assert hit["skipped"] is True
    assert hit_report.count("phase_finish") == 1
    step_names = [line.split()[0] for line in hit_report.splitlines() if line.strip()]
    assert "build" not in step_names, hit_report

    # Mutate the inputs so a real build runs and its phase is timed.
    (wt_a / "packages" / "shared" / "src" / "index.js").write_text(
        "export const VERSION = 'force';\n", encoding="utf-8"
    )
    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        with Timer("implement") as root3, Timer("phase_finish"):
            miss = implement.run_build(str(wt_a))
        miss_report = root3.render()
    assert miss["skipped"] is False
    assert "build" in [
        line.strip().split()[0]
        for line in miss_report.splitlines()
        if line.strip()
    ], miss_report


# ---------------------------------------------------------------------------
# AC4 — concurrent writers and atomic publish
# ---------------------------------------------------------------------------


def test_concurrent_writers_never_corrupt_the_entry(tmp_path):
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    writers = []
    for index in range(4):
        wt = tmp_path / f"wt-{index}"
        _write_shared_sources(wt, version=f"v{index}")
        dist = wt / "packages" / "shared" / "dist"
        dist.mkdir(parents=True)
        _write(dist / "index.js", f"exports.V = {index};\n")
        writers.append(wt)

    key = "deadbeef" * 4
    barrier = threading.Barrier(len(writers))
    errors: list[BaseException] = []

    real_copytree = build_cache.shutil.copytree

    def _slow_copytree(*args, **kwargs):
        result = real_copytree(*args, **kwargs)
        import time

        time.sleep(0.02)
        return result

    def _writer(wt: Path) -> None:
        try:
            barrier.wait()
            build_cache.store(str(wt), key)
        except BaseException as exc:  # noqa: BLE001 - worker fault captured for main-thread re-assertion  # pragma: no cover - inspected below
            errors.append(exc)

    observed_partial = []
    stop = threading.Event()

    def _reader() -> None:
        while not stop.is_set():
            meta = build_cache.lookup(str(writers[0]), key)
            if meta is not None and meta.get("key") != key:
                observed_partial.append(meta)

    with (
        patch.object(build_cache, "cache_dir", return_value=cache_root),
        patch.object(build_cache.shutil, "copytree", side_effect=_slow_copytree),
    ):
        threads = [threading.Thread(target=_writer, args=(wt,)) for wt in writers]
        reader = threading.Thread(target=_reader)
        reader.start()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        stop.set()
        reader.join()

        assert not errors, errors
        assert not observed_partial, observed_partial
        meta = build_cache.lookup(str(writers[0]), key)
        assert meta is not None, "the published entry must be complete and valid"
        entry = cache_root / key
        # A concurrent writer's entry is published atomically (no temp debris
        # left in the live path, no mixed files from different writers).
        assert not list(cache_root.glob(".publish.*"))
        assert not list(cache_root.glob(".trash.*"))
        files = meta["files"]
        assert set(files) == {"index.js"}
        content = (entry / "dist" / "index.js").read_text(encoding="utf-8")
        assert content in {f"exports.V = {i};\n" for i in range(len(writers))}


def test_store_replaces_an_incomplete_preexisting_entry(tmp_path):
    cache_root = tmp_path / "cache"
    wt = tmp_path / "wt"
    _write_shared_sources(wt)
    dist = wt / "packages" / "shared" / "dist"
    dist.mkdir(parents=True)
    _write(dist / "index.js", "exports.FRESH = true;\n")

    key = "cafebabe" * 4
    entry = cache_root / key
    # Simulate a crashed/partial prior writer: no metadata, half a dist file.
    _write(entry / "dist" / "index.js", "stale partial")
    (entry / "dist" / "index.js").write_text("stale partial", encoding="utf-8")

    with patch.object(build_cache, "cache_dir", return_value=cache_root):
        stored = build_cache.store(str(wt), key)
        assert stored is not None
        meta = build_cache.lookup(str(wt), key)
    assert meta is not None, "the incomplete entry must be replaced by a complete one"
    assert (entry / "dist" / "index.js").read_text(encoding="utf-8") == (
        "exports.FRESH = true;\n"
    )


# ---------------------------------------------------------------------------
# SA-0MXSN3CJA005IX8K — restore stamps mtimes; post-restore freshness re-check
# ---------------------------------------------------------------------------
#
# ``shutil.copytree`` in ``build_cache.restore`` preserves the cache entry's
# original mtimes (copy2 semantics). On a worktree checked out after the
# entry was published the restored ``dist`` is therefore older than the
# sources and the mtime-based shared-dist freshness preflight
# (``tests/global-setup.ts``) rejects a perfectly usable build. These tests
# pin: (1) restore stamps every restored file and directory with the restore
# time, (2) a cache entry older than the checkout yields a dist the
# freshness check accepts after restore, (3) a cache hit whose restored dist
# is still stale (clock skew) falls through to the real build (fail-closed),
# and (4) a genuinely stale non-cached dist still fails the freshness check.

_OLD_EPOCH = 1_600_000_000.0  # 2020 — older than any checkout in this suite


def _age_tree(path: Path, when: float) -> None:
    """Set the mtime of every file and directory under *path* to *when*."""
    for dirpath, _dirnames, filenames in os.walk(path, topdown=False):
        for name in filenames:
            os.utime(Path(dirpath) / name, (when, when))
        os.utime(dirpath, (when, when))
    os.utime(path, (when, when))


def _resolution_for(wt: Path) -> dict:
    shared = wt / "packages" / "shared"
    return {
        "applicable": True,
        "ok": True,
        "package": "@worklog/shared",
        "expected_root": str(shared),
        "resolved_root": str(shared),
        "stale_dist": None,
    }


def test_restore_stamps_every_restored_file_and_directory(tmp_path):
    """AC1: restore stamps the whole restored subtree with the restore time."""
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    source = tmp_path / "source"
    _write_shared_sources(source)
    dist = source / "packages" / "shared" / "dist"
    _write(dist / "nested" / "deep.js", "exports.D = 1;\n")
    _write(dist / "index.js", "exports.V = 1;\n")

    key = "f00dcafe" * 4
    with patch.object(build_cache, "cache_dir", return_value=cache_root):
        assert build_cache.store(str(source), key) is not None
        entry = cache_root / key
        # Simulate an entry published long before the target worktree.
        _age_tree(entry, _OLD_EPOCH)

        target = tmp_path / "target"
        (target / "packages" / "shared").mkdir(parents=True)
        before_restore = time.time()
        assert build_cache.restore(str(target), key) is True
        restored = target / "packages" / "shared" / "dist"
        for path in [restored, *restored.rglob("*")]:
            assert path.stat().st_mtime >= before_restore - 1, (
                f"{path} kept a stale mtime after restore"
            )


def test_cache_entry_older_than_checkout_yields_fresh_dist_after_restore(tmp_path):
    """AC1/AC3: the freshness preflight accepts a cache-hit restore even when
    the entry predates the worktree checkout."""
    _main, wt_a, wt_b = _git_fixture(tmp_path)
    run_cmd, _calls = _fake_build("exports.V = 'stale-entry';\n")

    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        first = implement.run_build(str(wt_a))
    key = first["cache_key"]
    # The entry's dist files predate anything in the fresh worktree.
    _age_tree(_entry_dir(wt_a, key), _OLD_EPOCH)

    shared_b = wt_b / "packages" / "shared"
    assert implement._shared_dist_freshness(shared_b)["reason"] == "missing_dist"

    def _forbidden_build(*_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("a fresh cache hit must not run the build")

    with patch.object(implement, "_run_shared_build", side_effect=_forbidden_build) as run_mock:
        result = implement._ensure_shared_build(str(wt_b), None, _resolution_for(wt_b))

    assert result["action"] == "cache_hit", result
    assert result["success"] is True
    assert result["reason"] == "build_cache_hit"
    assert run_mock.call_count == 0
    freshness = implement._shared_dist_freshness(shared_b)
    assert freshness["fresh"] is True, (
        f"the restored dist must pass the freshness preflight: {freshness}"
    )
    restored_file = shared_b / "dist" / "index.js"
    assert restored_file.read_text(encoding="utf-8") == "exports.V = 'stale-entry';\n"


def test_cache_hit_falls_through_when_restored_dist_is_still_stale(tmp_path):
    """AC2: a restore that leaves the dist stale (clock skew — sources with
    future mtimes) falls through to the real build, never a false cache_hit."""
    _main, wt_a, wt_b = _git_fixture(tmp_path)
    run_cmd, _calls = _fake_build("exports.V = 'rebuilt';\n")

    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        first = implement.run_build(str(wt_a))
    assert first["skipped"] is False

    # Clock skew: the worktree's sources claim a future mtime, so even a
    # restore-time-stamped dist remains older than the sources.
    future = time.time() + 10 * 365 * 24 * 3600
    os.utime(wt_b / "packages" / "shared" / "src" / "index.js", (future, future))

    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        result = implement._ensure_shared_build(str(wt_b), None, _resolution_for(wt_b))

    assert result["action"] == "built", (
        f"a still-stale restored dist must fail closed to a real build: {result}"
    )
    assert result["cache_key"] == first["cache_key"]
    assert result["dist_mtime"] is not None
    rebuilt = wt_b / "packages" / "shared" / "dist" / "index.js"
    assert rebuilt.read_text(encoding="utf-8") == "exports.V = 'rebuilt';\n"


def test_genuinely_stale_non_cached_dist_still_fails_freshness(tmp_path):
    """AC3: the freshness check is not weakened — a real stale dist is stale."""
    _main, wt_a, _wt_b = _git_fixture(tmp_path)
    shared = wt_a / "packages" / "shared"
    _write(shared / "dist" / "index.js", "exports.V = 'old';\n")
    _age_tree(shared / "dist", _OLD_EPOCH)

    freshness = implement._shared_dist_freshness(shared)
    assert freshness["fresh"] is False
    assert freshness["reason"] == "stale_dist"


# ---------------------------------------------------------------------------
# SA-0MXSY3NEF0089L2S — a shared-dist cache hit must not skip a compound build
# ---------------------------------------------------------------------------


def _compound_root_package_json() -> dict:
    """A root build script that emits more than the shared package dist
    (ContextHub shape: shared + root CLI dist + generated version)."""
    return {
        **_ROOT_PACKAGE_JSON,
        "scripts": {
            **_ROOT_PACKAGE_JSON["scripts"],
            "build": (
                "npm run build:shared && tsc && node scripts/gen-version.cjs"
            ),
        },
    }


def test_compound_root_build_still_runs_on_shared_cache_hit(tmp_path):
    """AC1/AC2: a shared-dist cache hit may only skip a shared-only build.

    ContextHub's root ``build`` also produces the root ``dist/`` (``cli.js``)
    and other artefacts; skipping it on a hit leaves a fresh worktree
    unbuilt and the CLI tests fail (SA-0MXSY3NEF0089L2S).
    """
    _main, wt_a, wt_b = _git_fixture(tmp_path)
    for wt in (wt_a, wt_b):
        _write(
            wt / "package.json",
            json.dumps(_compound_root_package_json()) + "\n",
        )
    calls: list[list[str]] = []

    def _compound_build(cmd, cwd=None, **_kwargs):
        calls.append(list(cmd))
        shared_dist = Path(cwd) / "packages" / "shared" / "dist"
        shared_dist.mkdir(parents=True, exist_ok=True)
        (shared_dist / "index.js").write_text(
            "exports.V = 'compound';\n", encoding="utf-8"
        )
        root_dist = Path(cwd) / "dist"
        root_dist.mkdir(parents=True, exist_ok=True)
        (root_dist / "cli.js").write_text(
            "console.log('cli');\n", encoding="utf-8"
        )
        return MagicMock(returncode=0, stdout="built", stderr="")

    with patch.object(implement, "run_cmd", side_effect=_compound_build):
        first = implement.run_build(str(wt_a))
        assert first["skipped"] is False
        key = first["cache_key"]
        assert build_cache.lookup(str(wt_a), key) is not None, (
            "the first build must publish the shared-dist cache entry"
        )

        second = implement.run_build(str(wt_b))

    assert second["skipped"] is False, (
        "a compound root build must not be skipped on a shared-dist cache hit"
    )
    assert second.get("reason") != "build_cache_hit"
    assert second["success"] is True
    assert len(calls) == 2, "the root build must run in the second worktree"
    assert (wt_b / "dist" / "cli.js").is_file(), (
        "the compound build's root dist/cli.js must exist in the fresh worktree"
    )


def test_shared_only_root_build_keeps_cache_hit_skip(tmp_path):
    """AC2: the shared-only fixture (root build = `npm run build:shared`) still
    skips the build on a cache hit."""
    _main, wt_a, wt_b = _git_fixture(tmp_path)
    run_cmd, calls = _fake_build()

    with patch.object(implement, "run_cmd", side_effect=run_cmd):
        first = implement.run_build(str(wt_a))
        second = implement.run_build(str(wt_b))

    assert first["skipped"] is False
    assert second["skipped"] is True
    assert second["reason"] == "build_cache_hit"
    assert len(calls) == 1
