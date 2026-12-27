
# <!-- REFACTOR-SA-0MY5CTVLW000OCFV
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_SKILLS_ROOT = Path(__file__).resolve().parents[2]
_SKILLS_ROOT_STR = str(_SKILLS_ROOT)
if _SKILLS_ROOT_STR in sys.path:
    sys.path.remove(_SKILLS_ROOT_STR)
sys.path.insert(0, _SKILLS_ROOT_STR)

from cleanup.scripts import lib

# SA-0MX9P7BTP005IHM6: the v0.3.0 release tail pruned the local `dev`
# integration branch along with 125 merged feature branches. `dev` is the
# integration branch and must never be pruned, alongside the default
# branches (`main`/`master`/`develop`). The currently checked-out branch is
# additionally skipped at runtime (see `main()`).
PROTECTED_BRANCHES = {"main", "master", "develop", "dev"}


def parse_branch_list(output: str) -> list[str]:
    return [line.strip() for line in output.splitlines() if line.strip()]


def parse_branches(values: list[str] | None) -> list[str]:
    branches: list[str] = []
    if not values:
        return branches
    for value in values:
        for item in value.split(","):
            item = item.strip()
            if item:
                branches.append(item)
    return branches


def load_branches_from_file(path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:  # noqa: BLE001
        return []
    if isinstance(payload, list):
        return [str(item).strip() for item in payload if str(item).strip()]
    if isinstance(payload, dict):
        for key in ("branches", "delete_branches"):
            if isinstance(payload.get(key), list):
                return [
                    str(item).strip()
                    for item in payload[key]
                    if str(item).strip()
                ]
    return []


def is_merged(runner: lib.CommandRunner, branch: str, default_ref: str) -> bool:
    proc = runner.run(["git", "merge-base", "--is-ancestor", branch, default_ref])
    return proc.returncode == 0


def get_current_branch(runner: lib.CommandRunner) -> str:
    proc = runner.run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    return proc.stdout.strip()


def branch_exists(runner: lib.CommandRunner, branch: str) -> bool:
    proc = runner.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
    return proc.returncode == 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prune local branches merged into the default branch."
    )
    lib.add_common_args(parser)
    parser.add_argument("--default", help="Override default branch name")
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Fetch and prune remote tracking branches before scanning",
    )
    parser.add_argument(
        "--branches",
        action="append",
        help="Branches to delete (comma-separated or repeatable)",
    )
    parser.add_argument(
        "--branches-file",
        help="Path to JSON file containing branches to delete",
    )
    args = parser.parse_args(argv)

    lib.configure_logging(args.verbose)
    runner = lib.CommandRunner()

    if not lib.ensure_tool_available("git"):
        lib.exit_with_error("git is required")

    if args.fetch:
        lib.run_command(
            ["git", "fetch", "origin", "--prune"],
            dry_run=args.dry_run,
            destructive=False,
            runner=runner,
        )

    default_branch = lib.parse_default_branch(runner, args.default)
    default_ref = lib.get_default_ref(runner, default_branch)
    current_branch = get_current_branch(runner)

    branches = parse_branches(args.branches)
    if args.branches_file:
        branches.extend(load_branches_from_file(args.branches_file))
    unique_branches = list(dict.fromkeys(branches))

    if not unique_branches:
        report = {
            "operation": "prune_local_branches",
            "default_branch": default_branch,
            "dry_run": args.dry_run,
            "warning": "no branches provided",
            "actions": [],
            "summary": {},
        }
        lib.write_report(report, args.report, print_output=not args.quiet)
        return 0

    actions: list[dict[str, Any]] = []
    for branch in unique_branches:
        if not branch_exists(runner, branch):
            actions.append({"branch": branch, "action": "skip", "result": "missing"})
            continue
        if branch in PROTECTED_BRANCHES:
            actions.append({"branch": branch, "action": "skip", "result": "protected"})
            continue
        if branch == current_branch:
            actions.append({"branch": branch, "action": "skip", "result": "current"})
            continue
        merged = is_merged(runner, branch, default_ref)
        if not merged:
            actions.append({"branch": branch, "action": "skip", "result": "not_merged"})
            continue
        if not lib.confirm_action(
            f"Delete local branch '{branch}'?", args.yes, args.dry_run
        ):
            actions.append({"branch": branch, "action": "skip", "result": "declined"})
            continue
        proc = lib.run_command(
            ["git", "branch", "-d", branch],
            dry_run=args.dry_run,
            destructive=True,
            runner=runner,
        )
        actions.append(
            {
                "branch": branch,
                "action": "delete",
                "result": "deleted" if proc.returncode == 0 else "failed",
                "stderr": proc.stderr.strip(),
            }
        )

    report = {
        "operation": "prune_local_branches",
        "default_branch": default_branch,
        "dry_run": args.dry_run,
        "actions": actions,
        "summary": lib.render_summary(actions),
    }
    lib.write_report(report, args.report, print_output=not args.quiet)
    return 0


if __name__ == "__main__":
    raise SystemExit(lib.run_main(main, "prune_local_branches.py"))
