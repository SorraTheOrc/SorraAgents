"""Tests for the stale-claim reaper on the post-pull sync path (SA-0MXQ494MI000JBS8).

The committed ``.githooks/worklog-post-pull`` runs ``wl sync --if-idle`` from
the main checkout on every checkout/merge/rewrite. After a successful sync it
now runs ``skill/shared/claim_release.py reap`` so the TTL sweep also reaches
the Node sync path, and records one JSON line per run in
``.worklog/logs/claim-reaper.log`` (observability). The hook stays silent on
stderr and fail-open.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from shared.git_sandbox import fixture_git_env

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK = REPO_ROOT / ".githooks" / "worklog-post-pull"


def _env(home: Path, bin_dir: Path, **extra: str) -> dict[str, str]:
    env = fixture_git_env()
    for key in (
        "WORKLOG_SKIP_POST_PULL",
        "WORKLOG_CLAIM_REAPER",
        "WORKLOG_REAPER_TIMEOUT",
    ):
        env.pop(key, None)
    env.update(
        {
            "HOME": str(home),
            "PATH": os.pathsep.join([str(bin_dir), os.environ.get("PATH", "/usr/bin:/bin")]),
        }
    )
    env.update(extra)
    return env


def _stub_wl(bin_dir: Path, calls: Path, *, exit_code: int = 0) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "wl"
    stub.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {shlex.quote(str(calls))}\n"
        f"exit {exit_code}\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)


def _fake_reaper(repo: Path, args_file: Path, *, exit_code: int = 0, sleep: float = 0.0) -> None:
    target = repo / "skill" / "shared" / "claim_release.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "success": True,
        "ttl_hours": 24.0,
        "dry_run": False,
        "scanned": 2,
        "released_count": 1,
        "released": [
            {"id": "SA-TEST000000000001", "previous_assignee": "Implement (D)", "age_hours": 30.0}
        ],
        "skipped": {},
    }
    target.write_text(
        "import json, os, sys, time\n"
        f"open(os.environ['FAKE_REAPER_ARGS'], 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        f"time.sleep({sleep!r})\n"
        f"print({json.dumps(json.dumps(report))})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".githooks").mkdir(parents=True)
    shutil.copy2(HOOK, repo / ".githooks" / "worklog-post-pull")
    (repo / ".worklog").mkdir()
    subprocess.run(
        ["git", "init", "-q", str(repo)],
        check=True,
        env=fixture_git_env(),
    )
    return repo


def _run_hook(repo: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(repo / ".githooks" / "worklog-post-pull")],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _log_entries(repo: Path) -> list[dict]:
    log = repo / ".worklog" / "logs" / "claim-reaper.log"
    assert log.is_file(), "the hook did not write the claim-reaper log"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture()
def harness(tmp_path: Path):
    repo = _make_repo(tmp_path)
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "wl-calls"
    args_file = tmp_path / "reaper-args"
    _stub_wl(bin_dir, calls)
    _fake_reaper(repo, args_file)
    env = _env(tmp_path / "home", bin_dir)
    env["FAKE_REAPER_ARGS"] = str(args_file)
    return repo, bin_dir, calls, args_file, env


def test_reaper_runs_after_successful_sync_and_logs_every_run(harness):
    repo, _bin_dir, calls, args_file, env = harness

    proc = _run_hook(repo, env)

    assert proc.returncode == 0, proc.stderr
    assert proc.stderr.strip() == "", f"a successful sync must stay silent: {proc.stderr!r}"
    assert calls.exists(), "the hook did not run wl sync"
    assert "sync" in calls.read_text(encoding="utf-8")
    assert args_file.exists(), "the reaper did not run after the successful sync"
    reaper_args = json.loads(args_file.read_text(encoding="utf-8").splitlines()[0])
    assert reaper_args[:2] == ["reap", "--worklog-dir"]
    assert "--json" in reaper_args

    entries = _log_entries(repo)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["exit_code"] == 0
    assert entry["at"].endswith("Z")
    assert entry["report"]["released_count"] == 1
    assert entry["report"]["released"][0]["previous_assignee"] == "Implement (D)"


def test_reaper_can_be_disabled(harness):
    repo, _bin_dir, _calls, args_file, env = harness
    env["WORKLOG_CLAIM_REAPER"] = "0"

    proc = _run_hook(repo, env)

    assert proc.returncode == 0, proc.stderr
    assert not args_file.exists(), "WORKLOG_CLAIM_REAPER=0 must skip the reaper"
    assert not (repo / ".worklog" / "logs" / "claim-reaper.log").exists()


def test_reaper_does_not_run_when_sync_fails(harness, tmp_path: Path):
    repo, bin_dir, _calls, args_file, env = harness
    _stub_wl(bin_dir, tmp_path / "failed-calls", exit_code=3)

    proc = _run_hook(repo, env)

    assert proc.returncode == 0, proc.stderr
    assert "sync failed" in proc.stderr
    assert not args_file.exists(), "the reaper must not run after a failed sync"


def test_reaper_failure_is_logged_and_fail_open(harness, tmp_path: Path):
    repo, _bin_dir, _calls, args_file, env = harness
    _fake_reaper(repo, args_file, exit_code=1)
    # Make the output non-JSON to exercise the raw-report fallback.
    (repo / "skill" / "shared" / "claim_release.py").write_text(
        "import os, sys\n"
        "open(os.environ['FAKE_REAPER_ARGS'], 'a').write('x')\n"
        "print('reaper exploded')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )

    proc = _run_hook(repo, env)

    assert proc.returncode == 0, proc.stderr
    assert proc.stderr.strip() == ""
    entries = _log_entries(repo)
    assert len(entries) == 1
    assert entries[0]["exit_code"] == 1
    assert entries[0]["report"] == {"raw": "reaper exploded"}


def test_reaper_timing_out_stays_bounded_and_fail_open(harness, tmp_path: Path):
    repo, _bin_dir, _calls, args_file, env = harness
    _fake_reaper(repo, args_file, sleep=30.0)
    env["WORKLOG_REAPER_TIMEOUT"] = "1"

    started = time.monotonic()
    proc = _run_hook(repo, env)
    elapsed = time.monotonic() - started

    assert proc.returncode == 0, proc.stderr
    assert elapsed < 15, f"the bounded reaper overran: {elapsed:.1f}s"
    entries = _log_entries(repo)
    assert entries[0]["exit_code"] != 0


def test_hook_without_a_reaper_script_stays_silent(tmp_path: Path):
    repo = _make_repo(tmp_path)
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "wl-calls"
    _stub_wl(bin_dir, calls)
    env = _env(tmp_path / "home", bin_dir)

    proc = _run_hook(repo, env)

    assert proc.returncode == 0, proc.stderr
    assert proc.stderr.strip() == ""
    assert calls.exists()
    assert not (repo / ".worklog" / "logs" / "claim-reaper.log").exists()
