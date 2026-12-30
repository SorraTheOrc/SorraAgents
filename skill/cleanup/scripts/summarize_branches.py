
# <!-- REFACTOR-SA-0MY5CTXW9007YYXH
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

_SKILLS_ROOT = Path(__file__).resolve().parents[2]
_SKILLS_ROOT_STR = str(_SKILLS_ROOT)
if _SKILLS_ROOT_STR in sys.path:
    sys.path.remove(_SKILLS_ROOT_STR)
sys.path.insert(0, _SKILLS_ROOT_STR)

from cleanup.scripts import lib

# `dev` is protected like the default branches: the v0.3.0 release tail
# pruned the local integration branch because it was missing from this set
# (SA-0MX9P7BTP005IHM6). `worklog/` is a prefix guard (trailing slash).
PROTECTED = {"main", "master", "develop", "dev", "worklog/"}


def list_local_branches(runner: lib.CommandRunner) -> list[str]:
    proc = runner.run(
        ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/"]
    )
    return [b.strip() for b in proc.stdout.splitlines() if b.strip()]


def has_remote(runner: lib.CommandRunner, branch: str) -> bool:
    return (
        runner.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"]
        ).returncode
        == 0
    )


def last_commit(runner: lib.CommandRunner, branch: str) -> dict[str, Any]:
    proc = runner.run(["git", "log", "-1", "--format=%H%x09%ci", branch])
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    sha, date = proc.stdout.strip().split("\t", 1)
    return {"sha": sha, "date": date}


def merged_into_default(
    runner: lib.CommandRunner, branch: str, default_ref: str
) -> bool:
    return (
        runner.run(
            ["git", "merge-base", "--is-ancestor", branch, default_ref]
        ).returncode
        == 0
    )


def parse_work_item(branch: str) -> tuple[str, str]:
    """Parse a work item token from branch name.

    Returns (token, work_item_id). The token is the matched token (e.g. WL-123
    or SA-0MLPU8H3B1LWK3B3). The work_item_id is the same token when the
    suffix is numeric (WL-123) or an alphanumeric hash (SA-0MLPU8H3B1LWK3B3),
    else empty.
    """
    m = re.search(
        r"([A-Z]{2,3}-[0-9][A-Z0-9]{10,}|[A-Za-z]+-[0-9]+)", branch
    )
    if m:
        token = m.group(1)
        suffix = token.rsplit("-", 1)[-1]
        if suffix.isdigit() or re.fullmatch(r"[0-9][A-Z0-9]{10,}", suffix):
            return token, token
        return token, ""
    return "", ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Summarize local and remote branches with metadata"
    )
    lib.add_common_args(parser)
    parser.add_argument("--default", help="Override default branch name")
    args = parser.parse_args(argv)

    lib.configure_logging(args.verbose)
    runner = lib.CommandRunner()

    default_branch = lib.parse_default_branch(runner, args.default)
    default_ref = lib.get_default_ref(runner, default_branch)

    branches = list_local_branches(runner)
    pr_report = None
    open_prs: list[dict[str, Any]] = []
    warning = ""
    if lib.ensure_tool_available("gh"):
        pr_report = runner.run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "open",
                "--base",
                default_branch,
                "--json",
                "number,title,headRefName,url,author",
            ]
        )
        if pr_report.returncode == 0:
            open_prs = lib.parse_json_payload(pr_report.stdout) or []
    else:
        warning = "gh not available; cannot list PRs"

    open_pr_by_head = {
        pr.get("headRefName"): pr for pr in open_prs if pr.get("headRefName")
    }
    open_pr_heads = set(open_pr_by_head.keys())

    data = []
    for b in branches:
        entry = {"branch": b}
        entry["protected"] = any(
            b.startswith(p) if p.endswith("/") else b == p
            for p in PROTECTED
        )
        entry["has_remote"] = has_remote(runner, b)
        entry["last_commit"] = last_commit(runner, b)
        entry["merged_into_default"] = merged_into_default(runner, b, default_ref)
        token, wid = parse_work_item(b)
        entry["work_item_token"] = token
        entry["work_item_id"] = wid
        entry["open_pr"] = b in open_pr_heads
        entry["open_pr_info"] = open_pr_by_head.get(b)
        data.append(entry)

    report = {
        "operation": "summarize_branches",
        "default_branch": default_branch,
        "warning": warning,
        "open_prs": open_prs,
        "branches": data,
    }
    lib.write_report(report, args.report, print_output=not args.quiet)
    return 0


if __name__ == "__main__":
    raise SystemExit(lib.run_main(main, "summarize_branches.py"))
