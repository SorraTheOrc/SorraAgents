"""Hermetic tests for the ``.githooks/pre-commit`` main-checkout guard.

SA-0MWM8XZNI0028SRU. The hook refuses a commit on ``dev`` in the **main
checkout** so an ad-hoc agent commit can never poison the published-tip
invariant that ``implement.py start`` depends on. This suite proves the
narrow contract:

- it **fires** in the main checkout on ``dev``;
- it does **not** fire in a linked worktree (different git-dir);
- it does **not** fire on a feature branch in the main checkout;
- it does **not** fire on a detached HEAD (mid-rebase / a ``wl sync`` commit);
- it **allows** an unborn branch (a fresh project's initial commit);
- the deliberate ``ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1`` override allows it.

It also covers the two companion scripts:

- ``scripts/install_pi.sh`` wires the hook idempotently (static regression);
- ``scripts/reconcile-unpushed-dev.sh`` lists ``origin/dev..dev`` with the
  owning work items and pushes (default) / resets (opt-in).

Everything runs against throw-away repositories built with
``skill.shared.git_sandbox``; the live checkout and network are never touched.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import git_sandbox as gs

HOOK_SRC = REPO_ROOT / ".githooks" / "pre-commit"
INSTALL_PI = REPO_ROOT / "scripts" / "install_pi.sh"
RECONCILE = REPO_ROOT / "scripts" / "reconcile-unpushed-dev.sh"
OVERRIDE_ENV = "ALLOW_MAIN_CHECKOUT_DEV_COMMIT"


# ── helpers ────────────────────────────────────────────────────────────────

def _config_identity(repo: Path) -> None:
    gs.run_git(repo, ["config", "user.name", "Guard Test"], check=True)
    gs.run_git(repo, ["config", "user.email", "guard-test@example.invalid"], check=True)


def _install_hook(repo: Path) -> None:
    hooks = repo / ".githooks"
    hooks.mkdir(parents=True, exist_ok=True)
    dst = hooks / "pre-commit"
    shutil.copyfile(HOOK_SRC, dst)
    dst.chmod(0o755)
    gs.run_git(repo, ["config", "core.hooksPath", ".githooks"], check=True)


def _git(repo: Path, args: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    base = gs.fixture_git_env()
    if env:
        base.update(env)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=base,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _write(repo: Path, name: str, content: str) -> None:
    (repo / name).write_text(content, encoding="utf-8")
    gs.run_git(repo, ["add", name], check=True)


def _repo_on_dev(tmp_path: Path) -> Path:
    repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
    _config_identity(repo)
    _install_hook(repo)
    _write(repo, "README.md", "seed\n")
    gs.run_git(repo, ["commit", "-q", "-m", "seed"], check=True)
    return repo


def _commit(repo: Path, name: str, content: str, msg: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    _write(repo, name, content)
    return _git(repo, ["commit", "-q", "-m", msg], env=env)


# ── hook fires in the main checkout on dev ─────────────────────────────────

def test_hook_fires_on_dev_in_the_main_checkout(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)

    proc = _commit(repo, "change.txt", "x\n", "ad-hoc change")

    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "Refusing to commit on 'dev' in the main checkout" in proc.stderr
    # The commit was never created: HEAD is still `seed`.
    log = gs.run_git(repo, ["log", "--format=%s"], check=True).stdout.split()
    assert "ad-hoc" not in log, log


def test_hook_does_not_fire_on_a_feature_branch(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)
    gs.run_git(repo, ["checkout", "-q", "-b", "feature"], check=True)

    proc = _commit(repo, "change.txt", "x\n", "feature change")

    assert proc.returncode == 0, proc.stderr


def test_hook_does_not_fire_in_a_linked_worktree(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)
    worktree = gs.add_worktree(repo, tmp_path / "wt", "wl-feature", base="dev")
    _config_identity(worktree)

    proc = _commit(worktree, "change.txt", "x\n", "worktree change")

    assert proc.returncode == 0, proc.stderr


def test_hook_does_not_fire_on_a_detached_head(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)
    # A detached worktree is exactly how `wl sync` commits on refs/worklog/data.
    worktree = tmp_path / "detached"
    gs.run_git(repo, ["worktree", "add", "--detach", str(worktree), "HEAD"], check=True)
    _config_identity(worktree)

    proc = _commit(worktree, "change.txt", "x\n", "detached change")

    assert proc.returncode == 0, proc.stderr


def test_hook_allows_an_unborn_branch_initial_commit(tmp_path: Path) -> None:
    repo = gs.init_repo(tmp_path / "fresh", default_branch="dev")
    _config_identity(repo)
    _install_hook(repo)

    proc = _commit(repo, "first.txt", "1\n", "initial commit")

    assert proc.returncode == 0, proc.stderr


def test_operator_override_allows_a_dev_commit(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)

    proc = _commit(
        repo, "hotfix.txt", "h\n", "hotfix", env={OVERRIDE_ENV: "1"}
    )

    assert proc.returncode == 0, proc.stderr


# ── install wiring ─────────────────────────────────────────────────────────

def test_hook_is_executable_and_has_a_version_marker() -> None:
    assert HOOK_SRC.is_file()
    assert HOOK_SRC.stat().st_mode & 0o111, "pre-commit hook must be executable"
    marker = next(
        line
        for line in HOOK_SRC.read_text(encoding="utf-8").splitlines()
        if line.startswith("# worklog:pre-commit-hook:")
    )
    assert marker == "# worklog:pre-commit-hook:v1"


def test_install_pi_wires_the_pre_commit_hook_idempotently() -> None:
    text = INSTALL_PI.read_text(encoding="utf-8")
    # The source and destination are referenced; the idempotent marker compare
    # is present (same contract as the pre-push hook wiring).
    assert ".githooks/pre-commit" in text
    assert "worklog:pre-commit-hook:" in text
    assert "PRECOMMIT_SRC" in text and "PRECOMMIT_DST" in text


# ── reconcile helper ───────────────────────────────────────────────────────

def _repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    remote = gs.init_bare_remote(tmp_path / "origin.git")
    repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
    _config_identity(repo)
    _write(repo, "README.md", "seed\n")
    gs.run_git(repo, ["commit", "-q", "-m", "seed"], check=True)
    gs.add_remote(repo, "origin", str(remote))
    gs.run_git(repo, ["push", "-q", "origin", "dev"], check=True)
    return repo, remote


def _run_reconcile(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = gs.fixture_git_env()
    return subprocess.run(
        ["bash", str(RECONCILE), *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_reconcile_lists_unpushed_commits_with_owning_work_items(
    tmp_path: Path,
) -> None:
    repo, _remote = _repo_with_origin(tmp_path)
    _write(repo, "fix.txt", "f\n")
    gs.run_git(
        repo,
        ["commit", "-q", "-m", "fix: thing (SA-0MABCDEFG0012345)"],
        check=True,
    )

    proc = _run_reconcile(repo, "--list", "--json")

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["unpushed_count"] == 1
    assert payload["commits"][0]["work_items"] == ["SA-0MABCDEFG0012345"]


def test_reconcile_push_is_the_default_action(tmp_path: Path) -> None:
    repo, remote = _repo_with_origin(tmp_path)
    _write(repo, "fix.txt", "f\n")
    gs.run_git(repo, ["commit", "-q", "-m", "fix: thing"], check=True)
    before = gs.run_git(remote, ["rev-parse", "dev"], check=True).stdout.strip()

    proc = _run_reconcile(repo, "--push", "--yes")

    assert proc.returncode == 0, proc.stderr
    after = gs.run_git(remote, ["rev-parse", "dev"], check=True).stdout.strip()
    assert after != before, "origin/dev should have advanced"
    # A follow-up listing is empty.
    listing = _run_reconcile(repo, "--list", "--json")
    assert json.loads(listing.stdout)["unpushed_count"] == 0


def test_reconcile_reset_discards_unpushed_commits(tmp_path: Path) -> None:
    repo, _remote = _repo_with_origin(tmp_path)
    _write(repo, "fix.txt", "f\n")
    gs.run_git(repo, ["commit", "-q", "-m", "fix: thing"], check=True)
    origin_tip = gs.run_git(repo, ["rev-parse", "origin/dev"], check=True).stdout.strip()

    proc = _run_reconcile(repo, "--reset", "--yes")

    assert proc.returncode == 0, proc.stderr
    assert gs.run_git(repo, ["rev-parse", "dev"], check=True).stdout.strip() == origin_tip


def test_reconcile_reset_without_yes_refuses_on_non_interactive_stdin(
    tmp_path: Path,
) -> None:
    repo, _remote = _repo_with_origin(tmp_path)
    _write(repo, "fix.txt", "f\n")
    gs.run_git(repo, ["commit", "-q", "-m", "fix: thing"], check=True)
    unpushed_tip = gs.run_git(repo, ["rev-parse", "dev"], check=True).stdout.strip()

    proc = _run_reconcile(repo, "--reset")

    assert proc.returncode != 0, proc.stdout + proc.stderr
    # Nothing was discarded.
    assert gs.run_git(repo, ["rev-parse", "dev"], check=True).stdout.strip() == unpushed_tip
