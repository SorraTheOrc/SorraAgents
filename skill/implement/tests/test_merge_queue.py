
# <!-- REFACTOR-SA-0MXTI5WG60077J80
# smell: ruff_specific
# severity: medium
# description: Unpacked variable `remote` is never used
# -->
"""Serialised merge-queue lander (SA-0MXP8JZKW001CBSW).

Pins the approved contract:

* AC1 — the design note records the operator approval and contract change
  (documented in ``docs/dev/merge-queue.md`` and on the work item).
* AC2 — a green batch lands every queued item and marks each ``in_review``
  with the batch gate verdict recorded on the item; one full-suite gate run
  covers the whole batch.
* AC3 — a red batch identifies the failing item deterministically and resets
  only it; the remaining items are re-merged, re-gated and land.
* AC4 — merged-result correctness: the gated tree hash equals the tree that
  lands on ``dev``; a mismatch fails closed (nothing marked ``in_review``).
* AC5 — gate runs per landed item drop from ~1 to ~1 per batch on a >=10-item
  sample (``test_measurement_...``).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

from shared import git_sandbox as gs

from skill.implement.scripts import implement, merge_queue


def _git(repo: Path, *args: str) -> str:
    proc = gs.run_git(repo, list(args))
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"
    return proc.stdout.strip()


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Hermetic repo with a bare ``origin`` whose ``dev`` starts at one commit."""
    remote = gs.init_bare_remote(tmp_path / "remote.git", sandbox_root=tmp_path)
    repo = gs.init_repo(tmp_path / "repo", default_branch="dev", sandbox_root=tmp_path)
    (repo / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    gs.commit_all(repo, "base commit")
    gs.add_remote(repo, "origin", str(remote))
    _git(repo, "push", "-u", "origin", "dev")
    return repo, remote


def _add_branch(repo: Path, branch: str, filename: str, content: str) -> str:
    """Create a branch off ``dev`` with one commit adding *filename*."""
    _git(repo, "checkout", "-q", "-b", branch, "dev")
    (repo / filename).write_text(content, encoding="utf-8")
    sha = gs.commit_all(repo, f"{branch}: add {filename}")
    _git(repo, "checkout", "-q", "dev")
    return sha


def _green_gate(calls: list[dict]) -> object:
    def _gate(merged: str, tree: str) -> dict:
        calls.append({"merged": merged, "tree": tree})
        return {"success": True, "reason": "green"}

    return _gate


class _RecordingCallbacks:
    def __init__(self) -> None:
        self.landed: list[tuple[str, dict]] = []
        self.reset: list[tuple[str, dict]] = []

    def mark(self, item_id: str, record: dict) -> None:
        self.landed.append((item_id, dict(record)))

    def reset_item(self, item_id: str, record: dict) -> None:
        self.reset.append((item_id, dict(record)))


# ── AC1 / queue invariants ────────────────────────────────────────────────


def test_enqueue_is_deterministic_idempotent_and_conflict_safe(tmp_path: Path):
    repo, _ = _make_repo(tmp_path)
    c1 = _add_branch(repo, "b1", "one.txt", "1\n")
    c2 = _add_branch(repo, "b2", "two.txt", "2\n")

    merge_queue.enqueue(repo, "ITEM-B", "b2", c2, now=200)
    merge_queue.enqueue(repo, "ITEM-A", "b1", c1, now=100)
    # idempotent per item+commit
    again = merge_queue.enqueue(repo, "ITEM-A", "b1", c1, now=999)
    assert again["duplicate"] is True
    # conflicting commit for the same item is refused
    with pytest.raises(merge_queue.QueueConflictError):
        merge_queue.enqueue(repo, "ITEM-A", "b1", c2, now=300)

    entries = merge_queue.list_entries(repo)
    assert [e["item_id"] for e in entries] == ["ITEM-A", "ITEM-B"]


def test_finish_merge_queue_mode_skips_per_item_full_gate(monkeypatch):
    monkeypatch.setenv(implement.ENV_MERGE_QUEUE, "1")
    assert implement._merge_queue_mode() is True
    assert (
        implement._prelock_full_suite_skip_reason("dev", {"tree": "t"})
        == "merge_queue_deferred"
    )
    assert implement._prelock_full_suite_expected("dev", "/tmp") is False
    monkeypatch.delenv(implement.ENV_MERGE_QUEUE)
    assert implement._merge_queue_mode() is False
    assert implement._prelock_full_suite_skip_reason("dev", {"tree": "t"}) is None


# ── AC2: green batch lands every item with the verdict ────────────────────


def test_green_batch_lands_every_item_with_batch_verdict(tmp_path: Path):
    repo, _ = _make_repo(tmp_path)
    items = []
    for index in range(3):
        branch = f"wl-item-{index}"
        sha = _add_branch(repo, branch, f"f{index}.txt", f"{index}\n")
        merge_queue.enqueue(
            repo, f"ITEM-{index}", branch, sha, now=100 + index
        )
        items.append(f"ITEM-{index}")

    gate_calls: list[dict] = []
    cb = _RecordingCallbacks()
    result = merge_queue.drain(
        repo,
        gate=_green_gate(gate_calls),
        mark_in_review=cb.mark,
        reset_item=cb.reset_item,
    )

    assert result["success"] is True
    assert result["gate_runs"] == 1, "one full-suite gate run per batch"
    assert len(gate_calls) == 1
    assert [entry["item_id"] for entry in result["landed"]] == items
    assert cb.reset == []
    assert [item_id for item_id, _ in cb.landed] == items
    for item_id, record in cb.landed:
        assert record["verdict"] == "green"
        assert record["gated_tree"] == record["landed_tree"]
        assert record["gated_tree"] == gate_calls[0]["tree"]
        assert record["gate_runs"] == 1
        assert record["items"] == items
    assert merge_queue.list_entries(repo) == []


# ── AC3: red batch identifies only the failing item ───────────────────────


def test_red_batch_resets_only_failing_item_and_rest_land(tmp_path: Path):
    repo, _remote = _make_repo(tmp_path)
    items = []
    for index in range(4):
        branch = f"wl-item-{index}"
        content = f"{index}\n"
        if index == 2:
            content = "poison\n"
        sha = _add_branch(repo, branch, f"f{index}.txt", content)
        merge_queue.enqueue(repo, f"ITEM-{index}", branch, sha, now=100 + index)
        items.append(f"ITEM-{index}")

    gate_calls: list[dict] = []

    def gate(merged: str, tree: str) -> dict:
        gate_calls.append({"merged": merged, "tree": tree})
        merged_path = Path(merged)
        if (merged_path / "f2.txt").exists():
            return {"success": False, "reason": "red"}
        return {"success": True, "reason": "green"}

    cb = _RecordingCallbacks()
    result = merge_queue.drain(
        repo,
        gate=gate,
        mark_in_review=cb.mark,
        reset_item=cb.reset_item,
    )

    assert result["success"] is True
    assert [item for item, _ in cb.reset] == ["ITEM-2"]
    assert [item for item, _ in cb.landed] == ["ITEM-0", "ITEM-1", "ITEM-3"]
    assert result["reset"] == [{"item_id": "ITEM-2", "reason": "red"}]
    # The remaining items still landed on dev.
    landed_tree = _git(repo, "rev-parse", "origin/dev^{tree}")
    assert result["landed_tree"] == landed_tree
    # The failing item's file is not on dev; the rest are.
    for index in (0, 1, 3):
        assert _git(repo, "show", f"origin/dev:f{index}.txt") == f"{index}"
    assert gs.run_git(repo, ["cat-file", "-e", "origin/dev:f2.txt"]).returncode != 0
    assert merge_queue.list_entries(repo) == []
    # Gate ran at least once for the red batch, probes for attribution, and
    # once for the recovered green batch.
    assert result["gate_runs"] == len(gate_calls)
    assert result["gate_runs"] >= 3


# ── AC4: gated tree equals landed tree, fail closed on mismatch ───────────


def test_gated_tree_equals_tree_that_lands_on_dev(tmp_path: Path):
    repo, _ = _make_repo(tmp_path)
    for index in range(2):
        branch = f"wl-item-{index}"
        sha = _add_branch(repo, branch, f"f{index}.txt", f"{index}\n")
        merge_queue.enqueue(repo, f"ITEM-{index}", branch, sha, now=100 + index)

    cb = _RecordingCallbacks()
    result = merge_queue.drain(
        repo,
        gate=_green_gate([]),
        mark_in_review=cb.mark,
        reset_item=cb.reset_item,
    )
    assert result["success"] is True
    remote_tree = _git(repo, "rev-parse", "origin/dev^{tree}")
    assert result["gated_tree"] == remote_tree
    assert result["landed_tree"] == remote_tree


def test_tree_mismatch_fails_closed_and_marks_no_item(tmp_path: Path):
    repo, _ = _make_repo(tmp_path)
    sha = _add_branch(repo, "wl-item-0", "f0.txt", "0\n")
    merge_queue.enqueue(repo, "ITEM-0", "wl-item-0", sha, now=100)

    cb = _RecordingCallbacks()
    result = merge_queue.drain(
        repo,
        gate=_green_gate([]),
        verify_landed=lambda root, base: {
            "success": True,
            "tree": "0" * 40,
            "commit": "1" * 40,
        },
        mark_in_review=cb.mark,
        reset_item=cb.reset_item,
    )
    assert result["success"] is False
    assert result["reason"] == "tree_mismatch"
    assert cb.landed == []
    assert len(merge_queue.list_entries(repo)) == 1
    assert result["entries_remaining"] == 1


# ── AC5: measured gate-run reduction on a >=10-item sample ────────────────


def test_measurement_gate_runs_per_landed_item_on_twelve_item_sample(
    tmp_path: Path,
):
    repo, _ = _make_repo(tmp_path)
    sample = 12
    for index in range(sample):
        branch = f"wl-item-{index:02d}"
        sha = _add_branch(repo, branch, f"f{index:02d}.txt", f"{index}\n")
        merge_queue.enqueue(
            repo, f"ITEM-{index:02d}", branch, sha, now=100 + index
        )

    gate_calls: list[dict] = []
    cb = _RecordingCallbacks()
    result = merge_queue.drain(
        repo,
        gate=_green_gate(gate_calls),
        mark_in_review=cb.mark,
        reset_item=cb.reset_item,
    )

    assert result["success"] is True
    assert len(result["landed"]) == sample
    assert result["gate_runs"] == 1
    summary = merge_queue.summarise_runs(
        merge_queue._read_state(merge_queue.default_state_path(repo))["runs"]
    )
    assert summary["tests_landed"] == sample
    assert summary["gate_runs"] == 1
    per_item = summary["gate_runs_per_landed_item"]
    assert per_item is not None
    assert per_item <= 0.1, "approx 1 gate per batch, not per item"


def test_design_note_records_operator_approval_and_contract():
    doc = (REPO_ROOT / "docs" / "dev" / "merge-queue.md").read_text(
        encoding="utf-8"
    )
    assert "SA-0MXP8JZKW001CBSW" in doc
    assert "APPROVED" in doc
    for contract_point in (
        "Status while queued",
        "Green batch",
        "Red batch",
        "Merged-result correctness",
        "Quality guardrail",
    ):
        assert contract_point in doc


def test_default_reset_uses_status_lifecycle_release(monkeypatch):
    """Default reset writes open through StatusLifecycle (no explicit claim)."""
    calls: list[tuple] = []
    import shared.status_lifecycle as sl

    monkeypatch.setattr(
        sl.StatusLifecycle,
        "update_status",
        staticmethod(lambda *a, **k: calls.append((a, k))),
    )
    monkeypatch.setattr(sl, "run_wl", lambda *a, **k: {"success": True})
    merge_queue._default_reset_item(
        "ITEM-0", {"batch_id": "b", "reason": "red", "gate_runs": 1}
    )
    assert calls and calls[0][0] == ("ITEM-0", "open")


# ── Deferred-test batch remediation regressions (SA-0MY1K58OI0007OPT) ─────


def test_merged_batch_worktree_materialises_node_modules(tmp_path: Path):
    """Defect 1: the merged temp worktree must resolve project dependencies."""
    repo, _remote = _make_repo(tmp_path)
    bin_dir = repo / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    vitest = bin_dir / "vitest"
    vitest.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    vitest.chmod(0o755)
    sha = _add_branch(repo, "wl-item-0", "f0.txt", "0\n")
    merge_queue.enqueue(repo, "ITEM-0", "wl-item-0", sha, now=100)

    observed: dict[str, bool] = {}

    def gate(merged: str, tree: str) -> dict:
        observed["node_modules"] = (Path(merged) / "node_modules").is_dir()
        observed["vitest"] = (
            Path(merged) / "node_modules" / ".bin" / "vitest"
        ).exists()
        return {"success": True, "reason": "green"}

    cb = _RecordingCallbacks()
    result = merge_queue.drain(
        repo, gate=gate, mark_in_review=cb.mark, reset_item=cb.reset_item
    )
    assert result["success"] is True
    assert observed == {"node_modules": True, "vitest": True}


def test_default_callbacks_invoke_valid_wl_commands(monkeypatch):
    """Defect 2: both lander callbacks must pass ``wl`` and ``--json``."""
    import shared.status_lifecycle as sl

    monkeypatch.setattr(
        sl.StatusLifecycle,
        "update_status",
        staticmethod(lambda *a, **k: None),
    )
    commands: list[list[str]] = []

    def fake_run_wl(cmd, *a, **k):
        commands.append(list(cmd))
        return {"success": True}

    monkeypatch.setattr(sl, "run_wl", fake_run_wl)
    record = {
        "batch_id": "b",
        "gated_tree": "t",
        "landed_tree": "t",
        "gate_runs": 1,
        "items": ["ITEM-0"],
        "reason": "green",
    }
    merge_queue._default_mark_in_review("ITEM-0", record)
    merge_queue._default_reset_item("ITEM-0", record)
    assert len(commands) == 2
    for cmd in commands:
        assert cmd[0] == "wl"
        assert cmd[1:3] == ["comment", "add"]
        assert "--json" in cmd


def test_resolve_prelock_verdict_skips_full_suite_in_merge_queue_mode(
    monkeypatch, tmp_path: Path
):
    """Defect 3: finish in queue mode must not run a full suite per item."""
    monkeypatch.setenv(implement.ENV_MERGE_QUEUE, "1")

    def fail_run_tests(*args, **kwargs):
        raise AssertionError("full suite must be deferred to the batch lander")

    monkeypatch.setattr(implement, "run_tests", fail_run_tests)
    entry = implement.resolve_prelock_full_suite_verdict(
        str(tmp_path), {"tree": "abc123"}
    )
    assert entry["attempted"] is False
    assert entry["skipped_reason"] == "merge_queue_deferred"


def test_full_suite_gate_binds_verdict_to_gated_tree(monkeypatch, tmp_path: Path):
    """Defect 3: the lander's gate verdict is cached tree-keyed for reuse."""
    captured: dict[str, list[str]] = {}

    class _Proc:
        returncode = 0
        stdout = '{"success": true}\n'
        stderr = ""

    def fake_run(cmd, *args, **kwargs):
        captured["cmd"] = list(cmd)
        return _Proc()

    monkeypatch.setattr(merge_queue.subprocess, "run", fake_run)
    tree = "a" * 40
    result = merge_queue.run_full_suite_gate(str(tmp_path), tree)
    assert result["success"] is True
    cmd = captured["cmd"]
    assert cmd[cmd.index("--scope") + 1] == "full"
    assert cmd[cmd.index("--fingerprint") + 1] == tree


def test_drain_default_gate_receives_gated_tree(tmp_path: Path, monkeypatch):
    """End-to-end deferred batch: one gate run, bound to the gated tree."""
    repo, _remote = _make_repo(tmp_path)
    for index in range(2):
        branch = f"wl-item-{index}"
        sha = _add_branch(repo, branch, f"f{index}.txt", f"{index}\n")
        merge_queue.enqueue(repo, f"ITEM-{index}", branch, sha, now=100 + index)

    gate_calls: list[tuple[str, str]] = []

    def fake_gate(merged: str, tree: str) -> dict:
        gate_calls.append((merged, tree))
        return {"success": True, "reason": "green"}

    monkeypatch.setattr(merge_queue, "run_full_suite_gate", fake_gate)
    cb = _RecordingCallbacks()
    result = merge_queue.drain(repo, mark_in_review=cb.mark, reset_item=cb.reset_item)
    assert result["success"] is True
    assert result["gate_runs"] == 1
    assert len(gate_calls) == 1
    assert gate_calls[0][1] == result["gated_tree"]
    assert [item for item, _ in cb.landed] == ["ITEM-0", "ITEM-1"]


def test_default_push_obeys_branch_policy_from_ephemeral_batch_branch(
    tmp_path: Path,
):
    """Defect 4: the lander's push passes branch policy without env bypass."""
    repo, _remote = _make_repo(tmp_path)
    sha = _add_branch(repo, "wl-item-0", "f0.txt", "0\n")
    merge_queue.enqueue(repo, "ITEM-0", "wl-item-0", sha, now=100)

    hooks = tmp_path / "policy-hooks"
    hooks.mkdir()
    marker = tmp_path / "branch-policy-marker"
    hook = hooks / "pre-push"
    hook.write_text(
        "#!/bin/sh\n"
        "branch=\"$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)\"\n"
        "case \"$branch\" in\n"
        "  main|master|HEAD) echo \"blocked branch $branch\" >&2; exit 1 ;;\n"
        "esac\n"
        f"printf '%s' \"$branch\" > {marker}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    _git(repo, "config", "core.hooksPath", str(hooks))

    cb = _RecordingCallbacks()
    result = merge_queue.drain(
        repo, gate=_green_gate([]), mark_in_review=cb.mark, reset_item=cb.reset_item
    )
    assert result["success"] is True
    assert [item for item, _ in cb.landed] == ["ITEM-0"]
    assert marker.exists()
    assert marker.read_text(encoding="utf-8") not in {"", "HEAD", "main", "master"}
    assert _git(repo, "rev-parse", "origin/dev^{tree}") == result["landed_tree"]
