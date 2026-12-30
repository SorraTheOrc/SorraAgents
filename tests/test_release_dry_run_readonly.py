"""Behavioural tests for the ship release dry-run's non-mutation contract.

Covers SA-0MY1K5BQ50086T39 AC3: a dry-run run must not mutate the live
worklog, main checkout or branches. Exercises the real production
``merge-dev-to-main.sh --dry-run`` in a throwaway git sandbox with a bare
``origin`` and a clean fixture repository.

The pre-release dry-run wrapper path is covered in
``tests/unit/test-run-release-doc-gate.mjs`` and
``skill/ship/tests/test_doc_gate.mjs`` (doc-gate dry-run makes no worklog,
commit or push calls).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from shared.git_sandbox import fixture_git_env, run_git

REPO_ROOT = Path(__file__).resolve().parents[1]
for candidate in (REPO_ROOT, Path(__file__).resolve().parents[2]):
    if (candidate / "skill" / "ship" / "scripts" / "release" / "merge-dev-to-main.sh").exists():
        REPO_ROOT = candidate
        break
RELEASE_DIR = REPO_ROOT / "skill" / "ship" / "scripts" / "release"
RELEASE_SCRIPT = RELEASE_DIR / "merge-dev-to-main.sh"

_FAKE_GH = """#!/usr/bin/env sh
echo "gh should not run in dry-run" >&2
exit 1
"""


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    proc = run_git(cwd, args)
    return proc


def _identity(cwd: Path) -> None:
    _git("config", "user.email", "t@example.com", cwd=cwd).check_returncode()
    _git("config", "user.name", "Test Author", cwd=cwd).check_returncode()


def _build_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Create a clean fixture repo clone with main + dev on a bare origin."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    repo = tmp_path / "repo"
    bin_dir = tmp_path / "bin"

    _git("init", "-q", "--bare", str(origin), cwd=tmp_path).check_returncode()
    _git("--git-dir", str(origin), "symbolic-ref", "HEAD", "refs/heads/main", cwd=tmp_path) \
        .check_returncode()
    seed.mkdir()
    _git("init", "-q", str(seed), cwd=tmp_path).check_returncode()
    _identity(seed)
    (seed / "base.txt").write_text("base\n", encoding="utf-8")
    _git("add", "base.txt", cwd=seed).check_returncode()
    _git("commit", "-m", "base", cwd=seed).check_returncode()
    _git("branch", "-M", "main", cwd=seed).check_returncode()
    _git("checkout", "-q", "-b", "dev", cwd=seed).check_returncode()
    (seed / "dev.txt").write_text("dev\n", encoding="utf-8")
    _git("add", "dev.txt", cwd=seed).check_returncode()
    _git("commit", "-m", "dev work", cwd=seed).check_returncode()
    _git("remote", "add", "origin", str(origin), cwd=seed).check_returncode()
    _git("push", "-q", "origin", "main", "dev", cwd=seed).check_returncode()

    _git("clone", "-q", str(origin), str(repo), cwd=tmp_path).check_returncode()
    _identity(repo)
    _git("checkout", "-q", "-b", "dev", "--track", "origin/dev", cwd=repo).check_returncode()
    (repo / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    _git("add", ".gitignore", cwd=repo).check_returncode()
    _git("commit", "-m", "gitignore", cwd=repo).check_returncode()
    _git("push", "-q", "origin", "dev", cwd=repo).check_returncode()

    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(_FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    return repo, bin_dir


def _copy_release_helpers(destination: Path) -> None:
    destination.mkdir(exist_ok=True)
    for name in ("merge-dev-to-main.sh", "worklog-ref-gate.sh", "bump-version.js"):
        source = RELEASE_DIR / name
        assert source.exists(), f"missing release helper: {source}"
        target = destination / name
        target.write_bytes(source.read_bytes())
        if name.endswith(".sh"):
            target.chmod(0o755)
    (destination / "package.json").write_text('{"type": "module"}\n', encoding="utf-8")


def _state(repo: Path) -> dict[str, object]:
    return {
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD", cwd=repo).stdout.strip(),
        "head": _git("rev-parse", "HEAD", cwd=repo).stdout.strip(),
        "branches": [b for b in _git("branch", "--format=%(refname:short)", cwd=repo).stdout.split()],
        "tags": [t for t in _git("tag", "-l", cwd=repo).stdout.split()],
        "local_refs": _git("show-ref", "--heads", cwd=repo).stdout.strip(),
        "remote_tracking": _git(
            "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes", cwd=repo
        ).stdout.strip(),
        "status": _git("status", "--porcelain", cwd=repo).stdout.strip(),
    }


def test_dry_run_leaves_checkout_branches_refs_and_tags_untouched(tmp_path: Path) -> None:
    repo, bin_dir = _build_repo(tmp_path)
    _copy_release_helpers(tmp_path / "release")

    before = _state(repo)
    assert before["branch"] == "dev"
    assert not any(b.startswith("release/") for b in before["branches"])

    result = subprocess.run(
        ["bash", str(tmp_path / "release" / "merge-dev-to-main.sh"), "--dry-run", "--bump", "minor"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env={
            **fixture_git_env(),
            "PATH": str(bin_dir) + ":" + __import__("os").environ.get("PATH", ""),
        },
        check=False,
    )
    output = result.stdout + "\n" + result.stderr
    assert result.returncode == 0, output
    assert "Dry-run" in result.stdout, output
    assert "would merge origin/dev" in result.stdout, output

    after = _state(repo)
    assert after["branch"] == before["branch"], "dry-run must not checkout another branch"
    assert after["head"] == before["head"], "dry-run must not create a merge commit or bump"
    assert after["branches"] == before["branches"], (
        f"dry-run must not create/delete branches: {before['branches']} -> {after['branches']}"
    )
    assert after["local_refs"] == before["local_refs"]
    assert after["remote_tracking"] == before["remote_tracking"]
    assert after["tags"] == before["tags"]
    assert after["status"] == before["status"], f"dry-run dirtied the tree: {after['status']}"
    assert not (repo / ".worklog" / "code-freeze.json").exists()
