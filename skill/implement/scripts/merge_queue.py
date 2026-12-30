#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MXTI5O930014WES
# smell: unused_import
# severity: critical
# description: Local variable `p_status` is assigned to but never used
# -->
# <!-- REFACTOR-SA-0MXTI5FWG002IHMA
# smell: formatting
# severity: low
# description: Shebang is present but file is not executable
# -->
"""Serialised merge-queue lander for the dev-push gate.

SA-0MXP8JZKW001CBSW (operator-approved 2026-12-18): finished branches are
enqueued rather than pushed by their own ``finish``. A serialised lander merges
the queued branches in deterministic order, runs the **full** suite once
against the merged result, and only then lands the merged tree on ``dev``.

Contract (recorded on the work item as the AC1 design note):

* Items keep their current status (``in-progress``) while waiting in the queue
  until the batch verdict is known.
* Green batch: every queued item lands on ``dev`` and reaches ``in_review``
  with the batch gate verdict recorded on the item.
* Red batch: the failing item is identified deterministically (prefix replay /
  bisect over the deterministic batch order) and **only** it is reset to
  ``open``; the remaining items are re-merged, re-gated and land.
* Merged-result correctness: the gated tree hash is asserted equal to the tree
  actually pushed to and recorded on ``dev``; a mismatch fails closed (nothing
  is marked ``in_review``).
* Quality guardrail: the same full-suite commands run, with the same
  assertions, against the merged result. No test is skipped and no refusal is
  weakened. Any precondition that cannot be proven fails closed.

State is a JSON file under ``<repo>/.worklog/merge-queue.json`` guarded by an
exclusive ``flock`` on ``<state>.lock`` so concurrent ``enqueue``/``drain``
calls serialise.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Repository-overriding git variables that must never leak into queue git
# commands (the finish gate exports GIT_INDEX_FILE for its temporary index).
_GIT_OVERRIDE_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)

_GIT_IDENTITY = (
    "-c",
    "user.name=Merge Queue",
    "-c",
    "user.email=merge-queue@example.invalid",
)

LOG = logging.getLogger("skill.implement.merge_queue")


class QueueError(RuntimeError):
    """Any fail-closed merge-queue error."""


class QueueConflictError(QueueError):
    """An item is already queued with a different commit."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in _GIT_OVERRIDE_ENV:
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def _git(
    cwd: str | os.PathLike[str],
    args: list[str],
    *,
    check: bool = False,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *_GIT_IDENTITY, *args],
        cwd=str(cwd),
        env=_git_env(env_extra),
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise QueueError(
            f"git {' '.join(args)} failed ({proc.returncode}) in {cwd}: "
            f"{proc.stderr.strip()}"
        )
    return proc


def default_state_path(repo_root: str | os.PathLike[str]) -> Path:
    return Path(repo_root) / ".worklog" / "merge-queue.json"


def _empty_state() -> dict[str, Any]:
    return {"version": 1, "entries": [], "runs": []}


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QueueError(f"Unreadable merge-queue state {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise QueueError(f"Malformed merge-queue state {path}")
    data.setdefault("version", 1)
    data.setdefault("runs", [])
    return data


def _write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)


@contextlib.contextmanager
def _queue_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _entry_sort_key(entry: dict[str, Any]) -> tuple[float, str]:
    return (float(entry.get("enqueued_at_epoch", 0.0)), str(entry.get("item_id", "")))


def sorted_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministic batch order: arrival time, then item id."""
    return sorted(entries, key=_entry_sort_key)


def enqueue(
    repo_root: str | os.PathLike[str],
    item_id: str,
    branch: str,
    commit: str,
    *,
    worktree_path: str = "",
    metadata: dict[str, Any] | None = None,
    state_path: str | os.PathLike[str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Add a finished branch to the merge queue (idempotent per item+commit).

    Raises:
        QueueError: on missing required fields.
        QueueConflictError: when the item is already queued at another commit.
    """
    if not item_id or not branch or not commit:
        raise QueueError(
            "enqueue requires a non-empty item_id, branch and commit"
        )
    path = Path(state_path) if state_path else default_state_path(repo_root)
    epoch = time.time() if now is None else float(now)
    entry = {
        "item_id": item_id,
        "branch": branch,
        "commit": commit,
        "worktree_path": worktree_path,
        "enqueued_at": _now_iso(),
        "enqueued_at_epoch": epoch,
        "metadata": dict(metadata or {}),
    }
    with _queue_lock(path):
        state = _read_state(path)
        for existing in state["entries"]:
            if existing.get("item_id") != item_id:
                continue
            if existing.get("commit") == commit:
                return {
                    "enqueued": True,
                    "duplicate": True,
                    "entry": dict(existing),
                }
            raise QueueConflictError(
                f"{item_id} is already queued at commit {existing.get('commit')} "
                f"(refusing to enqueue different commit {commit})"
            )
        state["entries"].append(entry)
        _write_state(path, state)
    return {"enqueued": True, "duplicate": False, "entry": entry}


def list_entries(
    repo_root: str | os.PathLike[str],
    *,
    state_path: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    path = Path(state_path) if state_path else default_state_path(repo_root)
    with _queue_lock(path):
        return sorted_entries(_read_state(path)["entries"])


def _resolve_base(repo_root: Path, base_ref: str) -> str:
    for candidate in (base_ref, "origin/dev", "dev"):
        proc = _git(
            repo_root, ["rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"]
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    raise QueueError(
        f"Cannot resolve queue base ref {base_ref!r} (tried {base_ref}, "
        "origin/dev, dev)"
    )


def _materialise_worktree_dependencies(
    worktree_path: Path, repo_root: Path
) -> None:
    """Provision gitignored dependency dirs for the detached batch worktree.

    A detached temporary worktree holds no gitignored ``node_modules`` (nor a
    workspace shared ``dist``), so the full-suite gate would die with
    ``vitest: not found`` before running a single test. Reuse the implement
    skill's link-farm / shared-build provisioning, best-effort like ``start``
    (a provisioning failure leaves the gate to fail on the real cause).
    """
    try:
        try:
            from . import implement as _impl
        except ImportError:
            import implement as _impl
        prepared = _impl._prepare_node_modules(str(worktree_path), str(repo_root))
        _impl._ensure_nested_node_modules_symlinks(str(worktree_path), str(repo_root))
        resolution = prepared.get("shared_resolution") or {}
        if resolution.get("applicable"):
            _impl._ensure_shared_build(str(worktree_path), str(repo_root), resolution)
    except Exception as exc:  # noqa: BLE001 - provisioning is best-effort
        LOG.warning(
            "Could not materialise dependencies in merge-queue worktree %s: %s",
            worktree_path,
            exc,
        )


class _MergedWorktree:
    """A detached temporary worktree holding the merged batch result."""

    def __init__(self, repo_root: Path, base_commit: str) -> None:
        self.repo_root = repo_root
        self._tmp_root = tempfile.mkdtemp(prefix="merge-queue-")
        self.path = Path(self._tmp_root) / "tree"
        self.cleanup_ok = False
        proc = _git(
            repo_root,
            ["worktree", "add", "--detach", str(self.path), base_commit],
        )
        if proc.returncode != 0:
            self._remove_tmp()
            raise QueueError(
                f"Could not create merge-queue worktree: {proc.stderr.strip()}"
            )
        _materialise_worktree_dependencies(self.path, repo_root)

    def merge(self, commit: str, label: str) -> bool:
        proc = _git(
            self.path,
            [
                "merge",
                "--no-ff",
                "--no-edit",
                "-m",
                f"merge-queue: {label} ({commit[:12]})",
                commit,
            ],
        )
        if proc.returncode != 0:
            _git(self.path, ["merge", "--abort"])
            return False
        return True

    def commit(self) -> str:
        return _git(self.path, ["rev-parse", "HEAD"], check=True).stdout.strip()

    def tree(self) -> str:
        return (
            _git(self.path, ["rev-parse", "HEAD^{tree}"], check=True)
            .stdout.strip()
        )

    def _remove_tmp(self) -> None:
        # Best-effort cleanup of the temporary directory.
        import shutil

        shutil.rmtree(self._tmp_root, ignore_errors=True)

    def cleanup(self) -> None:
        _git(self.repo_root, ["worktree", "remove", "--force", str(self.path)])
        _git(self.repo_root, ["worktree", "prune"])
        self._remove_tmp()
        self.cleanup_ok = True


def _build_batch(
    repo_root: Path, base_commit: str, entries: list[dict[str, Any]]
) -> tuple[_MergedWorktree | None, int | None]:
    """Merge *entries* in order onto *base_commit*.

    Returns ``(worktree, None)`` on success or ``(None, conflict_index)`` when
    the entry at *conflict_index* cannot be merged.
    """
    worktree = _MergedWorktree(repo_root, base_commit)
    for index, entry in enumerate(entries):
        if not worktree.merge(str(entry["commit"]), str(entry["item_id"])):
            worktree.cleanup()
            return None, index
    return worktree, None


# ── Default production callbacks ──────────────────────────────────────────


def run_full_suite_gate(
    merged_path: str | os.PathLike[str], tree: str | None = None
) -> dict[str, Any]:
    """Default gate: run the full suite once against the merged worktree.

    Delegates to ``skill/test/scripts/run_tests.py --scope full --json`` with
    ``--project-root`` set to the merged worktree and ``--fingerprint <tree>``
    so the verdict is stored in the tree-keyed cache namespace; the pre-push
    hook's ``--gate-commit`` run then serves that verdict instead of running
    the full suite a second time inside the push.
    """
    script = Path(__file__).resolve().parents[2] / "test" / "scripts" / "run_tests.py"
    cmd = [
        sys.executable,
        str(script),
        "--project-root",
        str(merged_path),
        "--scope",
        "full",
        "--json",
    ]
    if tree:
        cmd += ["--fingerprint", str(tree)]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    payload: dict[str, Any] = {}
    for line in reversed(proc.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                payload = {}
            break
    success = proc.returncode == 0 and bool(payload.get("success", True))
    return {
        "success": success,
        "exit_code": proc.returncode,
        "reason": "green" if success else str(payload.get("reason") or "red"),
        "failures": payload.get("failures") or [],
        "output_tail": (proc.stdout + proc.stderr)[-2000:],
    }


def _default_push(merged_path: str | os.PathLike[str], commit: str) -> dict[str, Any]:
    """Push the gated batch commit to ``dev`` obeying branch policy.

    The merged worktree is a detached HEAD; the pre-push branch-policy gate
    blocks a detached-HEAD push (``abbrev-ref HEAD`` is ``HEAD``). Attach an
    ephemeral non-protected branch for the push, then detach and delete it so
    the temp worktree cleanup leaves no branch behind. No branch-policy bypass
    is used. Worklog sync is skipped explicitly because the push originates in
    the throwaway batch worktree, not a worktree of a tracked item.
    """
    branch = f"merge-queue-landing-{commit[:12]}-{os.getpid()}"
    checkout = _git(merged_path, ["checkout", "-q", "-B", branch, commit])
    if checkout.returncode != 0:
        return {
            "success": False,
            "stderr": checkout.stderr.strip(),
            "stdout": checkout.stdout.strip(),
        }
    try:
        proc = _git(
            merged_path,
            ["push", "origin", f"{branch}:refs/heads/dev"],
            env_extra={"WORKLOG_SKIP_PRE_PUSH": "1"},
        )
    finally:
        _git(merged_path, ["checkout", "-q", "--detach", commit])
        _git(merged_path, ["branch", "-D", branch])
    return {
        "success": proc.returncode == 0,
        "stderr": proc.stderr.strip(),
        "stdout": proc.stdout.strip(),
    }


def _default_verify_landed(repo_root: Path, base_ref: str) -> dict[str, Any]:
    """Fetch the remote dev tip and report its tree hash (fail closed)."""
    remote = base_ref.split("/", 1)[0] if "/" in base_ref else "origin"
    branch = base_ref.split("/", 1)[1] if "/" in base_ref else base_ref
    fetch = _git(repo_root, ["fetch", remote, branch])
    if fetch.returncode != 0:
        return {"success": False, "reason": "fetch_failed", "stderr": fetch.stderr.strip()}
    ref = f"refs/remotes/{remote}/{branch}" if remote != "." else branch
    tree = _git(repo_root, ["rev-parse", "--verify", f"{ref}^{{tree}}"])
    commit = _git(repo_root, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    if tree.returncode != 0 or commit.returncode != 0:
        return {"success": False, "reason": "resolve_failed"}
    return {
        "success": True,
        "tree": tree.stdout.strip(),
        "commit": commit.stdout.strip(),
    }


def _default_mark_in_review(item_id: str, record: dict[str, Any]) -> None:
    from shared.status_lifecycle import StatusLifecycle, run_wl

    StatusLifecycle.update_status(item_id, "completed", stage="in_review")
    run_wl(
        [
            "wl",
            "comment",
            "add",
            item_id,
            "--author",
            "merge-queue",
            "--comment",
            (
                "Merge queue: batch gate GREEN — item landed on dev and "
                "reached in_review.\n"
                f"- Batch: {record.get('batch_id')}\n"
                f"- Gated tree: {record.get('gated_tree')}\n"
                f"- Landed tree: {record.get('landed_tree')}\n"
                f"- Gate runs in batch: {record.get('gate_runs')}\n"
                f"- Items in batch: {', '.join(record.get('items') or [])}"
            ),
            "--json",
        ]
    )


def _default_reset_item(item_id: str, record: dict[str, Any]) -> None:
    from shared.status_lifecycle import StatusLifecycle, run_wl

    StatusLifecycle.update_status(item_id, "open")
    run_wl(
        [
            "wl",
            "comment",
            "add",
            item_id,
            "--author",
            "merge-queue",
            "--comment",
            (
                "Merge queue: batch gate RED — this item was identified as the "
                "failing entry and reset to open; the remaining queued items "
                "still land.\n"
                f"- Batch: {record.get('batch_id')}\n"
                f"- Reason: {record.get('reason')}\n"
                f"- Gate runs in batch: {record.get('gate_runs')}"
            ),
            "--json",
        ]
    )


# ── Drain (serialised lander) ──────────────────────────────────────────────


def _record_run(
    repo_root: Path,
    state_path: Path,
    run_record: dict[str, Any],
) -> None:
    with _queue_lock(state_path):
        state = _read_state(state_path)
        state["runs"].append(run_record)
        _write_state(state_path, state)


def drain(
    repo_root: str | os.PathLike[str],
    *,
    gate: Callable[[str, str], dict[str, Any]] | None = None,
    push: Callable[[str, str], dict[str, Any]] | None = None,
    verify_landed: Callable[[Path, str], dict[str, Any]] | None = None,
    mark_in_review: Callable[[str, dict[str, Any]], None] | None = None,
    reset_item: Callable[[str, dict[str, Any]], None] | None = None,
    base_ref: str = "origin/dev",
    state_path: str | os.PathLike[str] | None = None,
    max_batch: int | None = None,
) -> dict[str, Any]:
    """Serialised lander: gate one merged batch and land it.

    The batch is the deterministic FIFO prefix of queued entries (bounded by
    *max_batch* when given). One full-suite gate run covers the whole batch on
    the green path. On a red merged result the failing item is identified by
    deterministic prefix replay/bisect, only it is reset, and the remaining
    entries are re-merged, re-gated and landed.
    """
    root = Path(repo_root).resolve()
    path = Path(state_path) if state_path else default_state_path(root)
    gate_fn = gate or (lambda merged, tree: run_full_suite_gate(merged, tree))
    push_fn = push or _default_push
    verify_fn = verify_landed or _default_verify_landed
    mark_fn = mark_in_review or _default_mark_in_review
    reset_fn = reset_item or _default_reset_item

    batch_id = uuid.uuid4().hex[:12]
    result: dict[str, Any] = {
        "success": True,
        "batch_id": batch_id,
        "landed": [],
        "reset": [],
        "gate_runs": 0,
        "batches": 0,
        "events": [],
    }

    with _queue_lock(path):
        state = _read_state(path)
        all_entries = sorted_entries(list(state["entries"]))
        if max_batch is not None:
            remaining = all_entries[: max(0, int(max_batch))]
            tail = all_entries[max_batch:]
        else:
            remaining = list(all_entries)
            tail = []
        if not remaining:
            state["runs"].append(
                {
                    "batch_id": batch_id,
                    "landed": 0,
                    "reset": 0,
                    "gate_runs": 0,
                    "empty": True,
                    "recorded_at": _now_iso(),
                }
            )
            _write_state(path, state)
            result["empty"] = True
            return result

        base_commit = _resolve_base(root, base_ref)
        gate_runs = 0

        def _persist(entries: list[dict[str, Any]]) -> None:
            state["entries"] = entries + tail
            _write_state(path, state)

        while remaining:
            batch_entries = list(remaining)
            worktree, conflict_index = _build_batch(root, base_commit, batch_entries)
            if worktree is None:
                assert conflict_index is not None
                failing = batch_entries[conflict_index]
                record = {
                    "batch_id": batch_id,
                    "reason": "merge_conflict",
                    "gate_runs": gate_runs,
                    "items": [e["item_id"] for e in batch_entries],
                }
                reset_fn(str(failing["item_id"]), record)
                remaining = [
                    e for e in remaining if e["item_id"] != failing["item_id"]
                ]
                result["reset"].append(
                    {"item_id": failing["item_id"], "reason": "merge_conflict"}
                )
                result["events"].append(
                    {
                        "event": "reset",
                        "item_id": failing["item_id"],
                        "reason": "merge_conflict",
                    }
                )
                _persist(remaining)
                continue

            try:
                gated_tree = worktree.tree()
                gated_commit = worktree.commit()
                verdict = gate_fn(str(worktree.path), gated_tree)
                gate_runs += 1
                result["gate_runs"] = gate_runs
                result["batches"] += 1

                if verdict.get("success"):
                    push_result = push_fn(str(worktree.path), gated_commit)
                    if not push_result.get("success"):
                        result["success"] = False
                        result["reason"] = "push_failed"
                        result["push"] = push_result
                        result["entries_remaining"] = len(remaining) + len(tail)
                        state["runs"].append(
                            {
                                "batch_id": batch_id,
                                "landed": 0,
                                "reset": len(result["reset"]),
                                "gate_runs": gate_runs,
                                "reason": "push_failed",
                                "recorded_at": _now_iso(),
                            }
                        )
                        _write_state(path, state)
                        return result

                    landed = verify_fn(root, base_ref)
                    if not landed.get("success"):
                        result["success"] = False
                        result["reason"] = "landed_tree_unverifiable"
                        result["landed_verification"] = landed
                        result["entries_remaining"] = len(remaining) + len(tail)
                        _write_state(path, state)
                        return result
                    landed_tree = str(landed.get("tree") or "")
                    result["gated_tree"] = gated_tree
                    result["landed_tree"] = landed_tree
                    result["landed_commit"] = landed.get("commit")
                    if landed_tree != gated_tree:
                        # AC4: merged-result correctness fails closed — nothing
                        # is marked in_review.
                        result["success"] = False
                        result["reason"] = "tree_mismatch"
                        result["entries_remaining"] = len(remaining) + len(tail)
                        state["runs"].append(
                            {
                                "batch_id": batch_id,
                                "landed": 0,
                                "reset": len(result["reset"]),
                                "gate_runs": gate_runs,
                                "gated_tree": gated_tree,
                                "landed_tree": landed_tree,
                                "reason": "tree_mismatch",
                                "recorded_at": _now_iso(),
                            }
                        )
                        _write_state(path, state)
                        return result

                    item_ids = [str(e["item_id"]) for e in batch_entries]
                    record = {
                        "batch_id": batch_id,
                        "verdict": "green",
                        "gated_tree": gated_tree,
                        "landed_tree": landed_tree,
                        "gate_runs": gate_runs,
                        "items": item_ids,
                        "reason": verdict.get("reason", "green"),
                    }
                    for entry in batch_entries:
                        mark_fn(str(entry["item_id"]), record)
                        result["landed"].append(
                            {
                                "item_id": entry["item_id"],
                                "commit": entry["commit"],
                                "gated_tree": gated_tree,
                                "landed_tree": landed_tree,
                            }
                        )
                        result["events"].append(
                            {"event": "landed", "item_id": entry["item_id"]}
                        )
                    landed_ids = set(item_ids)
                    remaining = [
                        e for e in remaining if e["item_id"] not in landed_ids
                    ]
                    _persist(remaining)
                    break

                # ── Red merged result: identify the failing entry ─────────
                failing_index, probe_runs = _identify_failing_entry(
                    root,
                    base_commit,
                    batch_entries,
                    gate_fn,
                )
                gate_runs += probe_runs
                result["gate_runs"] = gate_runs
                failing = batch_entries[failing_index]
                record = {
                    "batch_id": batch_id,
                    "reason": str(verdict.get("reason") or "red"),
                    "gate_runs": gate_runs,
                    "items": [e["item_id"] for e in batch_entries],
                }
                reset_fn(str(failing["item_id"]), record)
                result["reset"].append(
                    {
                        "item_id": failing["item_id"],
                        "reason": str(verdict.get("reason") or "red"),
                    }
                )
                result["events"].append(
                    {
                        "event": "reset",
                        "item_id": failing["item_id"],
                        "reason": str(verdict.get("reason") or "red"),
                    }
                )
                remaining = [
                    e for e in remaining if e["item_id"] != failing["item_id"]
                ]
                _persist(remaining)
            finally:
                worktree.cleanup()

    result["entries_remaining"] = len(
        list_entries(root, state_path=path)
    )
    _record_run(
        root,
        path,
        {
            "batch_id": batch_id,
            "landed": len(result["landed"]),
            "reset": len(result["reset"]),
            "gate_runs": result["gate_runs"],
            "batches": result["batches"],
            "recorded_at": _now_iso(),
        },
    )
    return result


def _identify_failing_entry(
    repo_root: Path,
    base_commit: str,
    batch_entries: list[dict[str, Any]],
    gate_fn: Callable[[str, str], dict[str, Any]],
) -> tuple[int, int]:
    """Return ``(failing_index, probe_gate_runs)`` (deterministic replay).

    The full batch is known red. Prefixes are replayed in deterministic order:
    a single entry is tested first, then a binary search over prefix lengths
    identifies the first prefix whose merged result is red (or conflicts). The
    entry added at that step is the failing item.
    """
    if len(batch_entries) == 1:
        return 0, 0

    counter = {"gate_runs": 0}

    def probe(k: int) -> tuple[str, int]:
        worktree, conflict_index = _build_batch(
            repo_root, base_commit, batch_entries[:k]
        )
        if worktree is None:
            return "conflict", int(conflict_index or 0)
        try:
            tree = worktree.tree()
            verdict = gate_fn(str(worktree.path), tree)
            counter["gate_runs"] += 1
            return ("green" if verdict.get("success") else "red"), -1
        finally:
            worktree.cleanup()

    status, _ = probe(1)
    if status == "conflict":
        return 0, counter["gate_runs"]
    if status == "red":
        return 0, counter["gate_runs"]

    lo = 1  # prefix length lo is green
    hi = len(batch_entries)  # prefix length hi is red (observed full batch)
    answer = hi - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        status, conflict_index = probe(mid)
        if status == "green":
            lo = mid
        elif status == "conflict":
            return conflict_index, counter["gate_runs"]
        else:
            hi = mid
            answer = hi - 1
    return answer, counter["gate_runs"]


def summarise_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate queue run history into the AC5 measurement summary."""
    landed = sum(int(r.get("landed") or 0) for r in runs)
    gate_runs = sum(int(r.get("gate_runs") or 0) for r in runs)
    batches = sum(1 for r in runs if not r.get("empty") and int(r.get("landed") or 0) > 0)
    return {
        "runs": len(runs),
        "batches": batches,
        "tests_landed": landed,
        "gate_runs": gate_runs,
        "gate_runs_per_landed_item": (gate_runs / landed) if landed else None,
    }


# ── CLI ────────────────────────────────────────────────────────────────────


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Serialised merge-queue lander for the dev-push gate."
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root (default: detected from cwd)",
    )
    parser.add_argument("--state-path", default=None, help="Queue state file")
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_enq = sub.add_parser("enqueue", help="Enqueue a finished branch")
    p_enq.add_argument("item_id")
    p_enq.add_argument("--branch", required=True)
    p_enq.add_argument("--commit", required=True)
    p_enq.add_argument("--worktree-path", default="")

    sub.add_parser("list", help="List queued entries")

    p_drain = sub.add_parser("drain", help="Gate and land the queued batch")
    p_drain.add_argument("--base-ref", default="origin/dev")
    p_drain.add_argument("--max-batch", type=int, default=None)

    sub.add_parser("status", help="Show queue status and metrics")

    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root or os.getcwd())
    state_path = args.state_path

    try:
        if args.cmd == "enqueue":
            out = enqueue(
                repo_root,
                args.item_id,
                args.branch,
                args.commit,
                worktree_path=args.worktree_path,
                state_path=state_path,
            )
            _emit(out, args.json)
            return 0
        if args.cmd == "list":
            entries = list_entries(repo_root, state_path=state_path)
            _emit({"entries": entries, "count": len(entries)}, args.json)
            return 0
        if args.cmd == "drain":
            out = drain(
                repo_root,
                base_ref=args.base_ref,
                state_path=state_path,
                max_batch=args.max_batch,
            )
            _emit(out, args.json)
            return 0 if out.get("success") else 1
        if args.cmd == "status":
            path = (
                Path(state_path)
                if state_path
                else default_state_path(repo_root)
            )
            with _queue_lock(path):
                state = _read_state(path)
            entries = sorted_entries(state["entries"])
            _emit(
                {
                    "entries": entries,
                    "count": len(entries),
                    "summary": summarise_runs(state.get("runs") or []),
                },
                args.json,
            )
            return 0
    except QueueError as exc:
        _emit({"success": False, "message": str(exc)}, args.json)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
