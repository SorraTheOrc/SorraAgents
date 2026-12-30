#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MW0V3SJK006SV3F
# smell: formatting
# severity: low
# description: Shebang is present but file is not executable
# -->
# <!-- REFACTOR-SA-0MW0UKRB5004PZNH
# smell: simplification
# severity: medium
# description: Use a single `with` statement with multiple contexts instead of nested `with` statements
# -->
"""Refactor orchestration script.

Runs the refactor pipeline: file discovery → auto-fix → hybrid smell
detection → remediation (create work items and inject REFACTOR comments
for pre-existing smells).

When a work-item ID is provided the pipeline analyses only session changes
(git diff against the parent branch).  When no work-item ID is given the
pipeline does a complete scan of the entire project (every tracked source
file) for lint errors and refactor opportunities.

Usage:
  refactor.py                          # Full-project scan (no work item)
  refactor.py <work-item-id>           # Session-only scan
  refactor.py --dry-run                # Full-project scan, no changes
  refactor.py --json                   # JSON output for agents
  refactor.py --no-llm                 # Linter only
  refactor.py --no-linter              # LLM only
  refactor.py --no-sync                # Skip the initial `wl sync`

The script runs `wl sync` (lock-aware, non-fatal) as its first worklog
operation so analysis and work-item creation see the shared remote state.
Use `--no-sync` for offline/deterministic runs.

Exit codes:
  0 – success (no smells or all handled)
  1 – error during execution
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Add repo root to sys.path for shared utility access
_SKILLS_ROOT = Path(__file__).resolve().parents[2]
_SKILLS_ROOT_STR = str(_SKILLS_ROOT)
if _SKILLS_ROOT_STR in sys.path:
    sys.path.remove(_SKILLS_ROOT_STR)
sys.path.insert(0, _SKILLS_ROOT_STR)

from import_guard import guard_shared_import
from scripts.failure_notice import FailureNotice

try:
    from shared.claim_release import signal_release
    from shared.project_name import resolve_project_name
    from shared.status_lifecycle import StatusLifecycle
    from shared.timing import Timer
    from shared.worklog_sync import sync_worklog
except ModuleNotFoundError as _missing_shared:
    guard_shared_import(_missing_shared.name)

# Ensure repo root is on sys.path
REPO_ROOT = _SKILLS_ROOT.parent
from code_review.scripts.linter_runner import probe_linter
from refactor.comment_injection import inject_refactor_comment
from refactor.path_filters import filter_scannable_paths
from refactor.scripts.config import DEFAULT_CONFIG_PATH
from refactor.session_boundary import (
    get_all_source_files,
    get_changed_files,
    get_untracked_files,
)
from refactor.smell_detection import (
    DETECTOR_LINTER,
    DETECTOR_LLM,
    _find_common_root,
    SKIP_LINTER_DISABLED,
    SKIP_NO_LLM,
    SKIP_NO_MATCHING_FILES,
    any_detector_ran,
    detect_smells_with_state,
    format_detector_status,
    linter_families,
    load_rules,
    record_all_linters_skipped,
)
from refactor.workitem_creation import (
    build_finding_key,
    create_smell_work_items_mapped,
)

LOG = logging.getLogger("refactor.scripts.refactor")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_PARENT_BRANCH = "dev"


# ---------------------------------------------------------------------------
# Linter fix helpers
# ---------------------------------------------------------------------------


def _build_ruff_fix_cmd(files: list[str], command: str | None = None) -> list[str]:
    """Build the ruff check --fix command for the given files.

    Explicitly excludes non-Python extensions to prevent ruff from
    mis-parsing TypeScript/JavaScript as Python (see CG-0MSXL2L0T009CA3I).

    Args:
        files: Files to lint.
        command: Resolved ruff executable (see :func:`_resolved_fix_command`).
            ``None`` keeps the bare ``ruff`` name resolved on ``PATH``.
    """
    return [
        command or "ruff", "check", "--fix", "--extend-exclude",
        "**/*.ts,**/*.tsx,**/*.js,**/*.jsx,**/*.mjs,**/*.cjs",
        "--output-format", "json", "--quiet",
    ] + files


def _build_eslint_fix_cmd(files: list[str], command: str | None = None) -> list[str]:
    """Build the eslint --fix command for the given files.

    Uses the project-pinned binary when the probe resolved one
    (``node_modules/.bin/eslint``); otherwise it falls back to ``npx eslint``
    rather than the bare ``eslint`` command to ensure the project's flat
    config (``eslint.config.js``) is loaded.  The system ``eslint``
    (e.g. v6.x via /usr/bin/eslint) uses the legacy ``.eslintrc.json`` and
    lacks a TypeScript parser, causing unavoidable "Parsing error"
    diagnostics on every .ts/.tsx file.

    Args:
        files: Files to lint.
        command: Resolved executable from the probe result (see
            :func:`_resolved_fix_command`); ``None`` keeps the ``npx eslint``
            form so repositories without a project-local linter are unchanged.
    """
    executable = [command] if command else ["npx", "eslint"]
    return executable + ["--fix", "--format", "json", "--quiet"] + files


def _resolved_fix_command(probe: Any) -> str | None:
    """Return the project-local executable a probe resolved, else ``None``.

    A project-local binary is invoked by its resolved absolute path because
    it is not on ``PATH``.  A ``PATH``-resolved linter returns ``None`` so
    the command builders keep their historical shape (bare ``ruff``,
    ``npx eslint``) for repositories without a project-local linter.

    Args:
        probe: The dict returned by :func:`probe_linter` (legacy test doubles
            without the additive keys simply resolve to ``None``).

    Returns:
        The absolute path of the project-pinned binary, or ``None``.
    """
    if not isinstance(probe, dict) or probe.get("source") != "project-local":
        return None
    command = probe.get("command")
    if isinstance(command, str) and command:
        return command
    return None


def _parse_ruff_fix_output(raw: list[Any]) -> list[dict[str, Any]]:
    """Parse ruff --fix JSON output into standard finding dicts.

    Args:
        raw: Parsed JSON list from ruff --fix output.

    Returns:
        A list of finding dicts.
    """
    findings: list[dict[str, Any]] = []
    for item in raw:
        findings.append({
            "file": str(item.get("filename", "")),
            "line": item.get("location", {}).get("row", 0) if isinstance(
                item.get("location"), dict
            ) else 0,
            "code": str(item.get("code", "")),
            "message": item.get("message", ""),
            "severity": "low",
            "source": "linter",
            "smell_type": "unused_import" if str(item.get("code", "")).startswith("F4") else "formatting",
        })
    return findings


def _parse_eslint_fix_output(raw: list[Any]) -> list[dict[str, Any]]:
    """Parse eslint --fix JSON output into standard finding dicts.

    Args:
        raw: Parsed JSON list from eslint --fix output.

    Returns:
        A list of finding dicts.
    """
    findings: list[dict[str, Any]] = []
    for file_result in raw:
        file_path = file_result.get("filePath", "")
        messages = file_result.get("messages", [])
        if isinstance(messages, list):
            for msg in messages:
                findings.append({
                    "file": file_path,
                    "line": msg.get("line", 0),
                    "code": str(msg.get("ruleId", "")),
                    "message": msg.get("message", ""),
                    "severity": "medium",
                    "source": "linter",
                    "smell_type": "lint",
                })
    return findings


def _record_fix_probe(
    linter_report: dict[str, Any] | None,
    *,
    linter: str,
    files: int,
    status: str,
    reason: str | None,
    probe: dict[str, Any] | None = None,
) -> None:
    """Record one auto-fix probe in the shared ``linters``/``skipped`` sections."""
    if linter_report is None:
        return
    families = linter_families(linter)
    source = probe.get("source") if isinstance(probe, dict) else None
    command = probe.get("command") if isinstance(probe, dict) else None
    linter_report.setdefault("linters", []).append({
        "linter": linter,
        "families": list(families),
        "files": files,
        "status": status,
        "reason": reason,
        "source": source,
        "command": command,
        "phase": "auto_fix",
    })
    if status == "skipped":
        linter_report.setdefault("skipped", []).append({
            "linter": linter,
            "families": list(families),
            "files": files,
            "reason": reason,
            "phase": "auto_fix",
        })


def _run_linter_fix(
    files: list[str],
    linter_name: str,
    cmd_builder: Callable[..., list[str]],
    finding_parser: Callable[[list[Any]], list[dict[str, Any]]],
    linter_report: dict[str, Any] | None = None,
    project_root: str | None = None,
) -> list[dict[str, Any]]:
    """Probe, run, and parse results for a single auto-fix linter.

    Checks whether the linter is available, executes it with ``--fix``,
    and parses the JSON output using the provided parser.  The probe resolves
    a project-pinned binary (``node_modules/.bin/<linter>``) from
    *project_root* before falling back to ``PATH``, and the resolved binary is
    the one executed (SA-0MX93LDD7002TGPO).

    Args:
        files: Files to pass to the linter (already filtered by language).
        linter_name: Name for probing (e.g. ``"ruff"``, ``"eslint"``).
        cmd_builder: Callable that builds the full command list from files.
            Accepts ``(files, command)`` where ``command`` is the resolved
            executable or ``None``; legacy one-argument builders keep working.
        finding_parser: Callable that parses raw JSON output into findings.
        linter_report: Optional additive collector: the pre-detection probe is
            recorded in the same ``linters``/``skipped`` sections with
            ``phase == "auto_fix"`` so it is auditable too.

    Returns:
        A list of fixed finding dicts.
    """
    if not files:
        _record_fix_probe(
            linter_report,
            linter=linter_name,
            files=0,
            status="skipped",
            reason=SKIP_NO_MATCHING_FILES,
        )
        return []

    try:
        linter_probe = probe_linter(linter_name, project_root=project_root)
    except TypeError:
        # Legacy single-argument probe doubles keep working.
        linter_probe = probe_linter(linter_name)
    if not linter_probe.get("available"):
        _record_fix_probe(
            linter_report,
            linter=linter_name,
            files=len(files),
            status="skipped",
            reason="linter_unavailable",
            probe=linter_probe if isinstance(linter_probe, dict) else None,
        )
        return []

    _record_fix_probe(
        linter_report,
        linter=linter_name,
        files=len(files),
        status="ran",
        reason=None,
        probe=linter_probe if isinstance(linter_probe, dict) else None,
    )

    try:
        import subprocess
        command = _resolved_fix_command(linter_probe)
        try:
            cmd = cmd_builder(files, command)
        except TypeError:
            # Legacy single-argument command builders keep working.
            cmd = cmd_builder(files)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)  # noqa: PLW1510

        if proc.returncode in (0, 1):
            output = proc.stdout.strip()
            if output:
                try:
                    raw = json.loads(output)
                    if isinstance(raw, list):
                        return finding_parser(raw)
                except (json.JSONDecodeError, ValueError):
                    pass
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("%s --fix failed: %s", linter_name, exc)

    return []


# ---------------------------------------------------------------------------
# Auto-fix public API
# ---------------------------------------------------------------------------


def auto_fix_files(
    files: list[str],
    dry_run: bool = False,
    linter_report: dict[str, Any] | None = None,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Auto-fix session-introduced smells by running linters with --fix.

    Runs auto-fixable linters (ruff --fix for Python, eslint --fix for JS/TS)
    on the given session files. Fixable issues (unused imports, formatting,
    etc.) are resolved in-place, reducing the number of smells that need work
    item creation.

    Args:
        files: List of file paths to auto-fix.
        dry_run: If True, log actions without making changes.
        linter_report: Optional additive collector for the auto-fix probes
            (see :func:`_run_linter_fix`).
        project_root: Scan root the linters are resolved from.  A
            project-pinned ``node_modules/.bin/<linter>`` found here wins over
            the runner's ``PATH``; ``None`` falls back to the cwd.

    Returns:
        A dict with:
          - ``fixes_applied``: True if any fixes were applied.
          - ``fixed_findings``: List of dicts describing what was fixed.
    """
    result: dict[str, Any] = {
        "fixes_applied": False,
        "fixed_findings": [],
        "linters": [],
        "skipped": [],
    }

    if not files:
        return result

    if dry_run:
        LOG.info("[DRY RUN] Would auto-fix %d files with linter --fix", len(files))
        return result

    fixed_findings: list[dict[str, Any]] = []
    collector = linter_report if linter_report is not None else {
        "linters": [],
        "skipped": [],
    }

    # Group files by type for targeted linting
    python_files = [f for f in files if f.endswith(".py")]
    js_ts_files = [f for f in files if f.endswith((".js", ".jsx", ".ts", ".tsx"))]

    # Ruff --fix for Python files
    fixed_findings.extend(
        _run_linter_fix(
            python_files,
            "ruff",
            _build_ruff_fix_cmd,
            _parse_ruff_fix_output,
            linter_report=collector,
            project_root=project_root,
        )
    )

    # ESLint --fix for JS/TS files
    fixed_findings.extend(
        _run_linter_fix(
            js_ts_files,
            "eslint",
            _build_eslint_fix_cmd,
            _parse_eslint_fix_output,
            linter_report=collector,
            project_root=project_root,
        )
    )

    result["fixes_applied"] = len(fixed_findings) > 0
    result["fixed_findings"] = fixed_findings
    result["linters"] = list(collector.get("linters", []))
    result["skipped"] = list(collector.get("skipped", []))

    if fixed_findings:
        LOG.info(
            "Auto-fix applied %d fixes via linters on %d files",
            len(fixed_findings),
            len(python_files) + len(js_ts_files),
        )

    return result


# ---------------------------------------------------------------------------
# Refactor Pipeline
# ---------------------------------------------------------------------------


def detect_session_files(
    parent_branch: str,
    full_project: bool = False,
    config: Any = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Detect files to analyse in the current run.

    Args:
        parent_branch: The parent branch to diff against (used when
            ``full_project`` is ``False``).
        full_project: If ``True`` the entire project is scanned instead
            of only session changes.  In this mode ``changed`` and
            ``untracked`` are empty and ``all_files`` contains every
            source file found by :func:`get_all_source_files`.
        config: Optional configuration supplying ``exclude``/``include``
            path filters (``.refactor.json``).
        repo_root: Repository root used for ``.gitignore`` resolution.
            Defaults to the project root of this checkout.

    Returns:
        A dict with ``changed``, ``untracked``, and ``all_files`` lists.
        External paths (defaults, config excludes, gitignored) are removed
        from all three, so downstream counts and work items never include
        code that does not belong to the project.
    """
    root = repo_root if repo_root is not None else REPO_ROOT

    if full_project:
        all_files = filter_scannable_paths(
            get_all_source_files(),
            repo_root=root,
            config=config,
            require_source_extension=True,
        )
        return {
            "changed": [],
            "untracked": [],
            "all_files": all_files,
        }

    changed = get_changed_files(parent_branch=parent_branch)
    untracked = get_untracked_files()

    # Apply the same scan-scope filter to session paths so external code is
    # never analysed (and never produces work items or REFACTOR comments).
    # Non-source changes are kept: session scans report every touched file.
    # One filter call keeps the gitignore check a single batched git call.
    kept = set(
        filter_scannable_paths(
            [entry["file"] for entry in changed] + list(untracked),
            repo_root=root,
            config=config,
            require_source_extension=False,
        )
    )
    changed = [entry for entry in changed if entry["file"] in kept]
    untracked = [path for path in untracked if path in kept]

    all_files: list[str] = []
    for entry in changed:
        all_files.append(entry["file"])
    all_files.extend(untracked)

    return {
        "changed": changed,
        "untracked": untracked,
        "all_files": all_files,
    }


def _skipped_detectors(
    linter_reason: str, llm_reason: str
) -> dict[str, dict[str, Any]]:
    """Return per-pass state for a run in which neither pass executed.

    Args:
        linter_reason: Why the linter pass did not run.
        llm_reason: Why the LLM pass did not run.

    Returns:
        A ``detectors`` mapping in the report's shape.
    """
    return {
        DETECTOR_LINTER: {"ran": False, "reason": linter_reason},
        DETECTOR_LLM: {"ran": False, "reason": llm_reason},
    }


def run_smell_detection(
    files: list[str],
    config: dict[str, Any] | None,
    no_linter: bool = False,
    no_llm: bool = False,
    detectors: dict[str, Any] | None = None,
    linter_report: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Run hybrid smell detection on a list of files.

    Args:
        files: List of file paths to analyze.
        config: Optional configuration dict.
        no_linter: If True, skip linter detection.
        no_llm: If True, skip LLM detection.
        detectors: Optional out-parameter.  When a dict is passed it is filled
            with the state of each detection pass (``linter`` and ``llm``,
            each ``ran`` or carrying a ``reason`` code), so the caller can
            report which detectors executed.  The return value is unchanged
            for callers that pass no dict.
        linter_report: Optional additive out-parameter receiving probed and
            skipped linter records (``linters`` / ``skipped``).

    Returns:
        A list of smell finding dicts.
    """
    if not files:
        record_all_linters_skipped(
            linter_report, [], SKIP_NO_MATCHING_FILES
        )
        if detectors is not None:
            detectors.update(
                _skipped_detectors(SKIP_NO_MATCHING_FILES, SKIP_NO_MATCHING_FILES)
            )
        return []

    mode = "hybrid"
    if no_linter and not no_llm:
        mode = "llm"
    elif no_llm and not no_linter:
        mode = "linter"
    elif no_linter and no_llm:
        LOG.warning("Both linter and LLM disabled; no detection will run")
        record_all_linters_skipped(linter_report, files, SKIP_LINTER_DISABLED)
        if detectors is not None:
            detectors.update(
                _skipped_detectors(SKIP_LINTER_DISABLED, SKIP_NO_LLM)
            )
        return []

    rules = config or load_rules()

    # No LLM client exists in the framework, so the pass is reported as
    # skipped rather than silently dropped (PH-0MXHE41L4007F9T7).
    smells, pass_state = detect_smells_with_state(
        files=files,
        mode=mode,
        rules=rules,
        llm_client=None,
        linter_report=linter_report,
    )
    if detectors is not None:
        detectors.update(pass_state)
    return smells


def remediate_pre_existing(
    smells: list[dict[str, Any]],
    work_item_id: str | None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Create work items and inject REFACTOR comments for pre-existing smells.

    Args:
        smells: List of smell finding dicts identified as pre-existing.
        work_item_id: Optional work item ID for context (for logging).
        dry_run: If True, log actions without executing.

    Returns:
        A dict with ``work_items_created`` list and ``comments_injected`` count.
    """
    result: dict[str, Any] = {
        "work_items_created": [],
        "comments_injected": 0,
        "comment_errors": 0,
    }

    if not smells:
        return result

    if dry_run:
        LOG.info(
            "[DRY RUN] Would create %d work items and inject %d comments",
            len(smells),
            len(smells),
        )
        return result

    # Create work items for pre-existing smells. Same-identity findings are
    # grouped into one item, so the identity→item mapping (not a positional
    # index) is what lets each smell's REFACTOR comment link to its item
    # (SA-0MWE1E4GQ004E1JG AC4).
    created_map = create_smell_work_items_mapped(smells)
    result["work_items_created"] = [
        work_item_id
        for work_item_id in created_map.values()
        if work_item_id
    ]

    # Inject REFACTOR comments for successfully created work items
    for smell in smells:
        file_path = smell.get("file", "")
        if not file_path:
            continue

        smell_work_item_id = created_map.get(build_finding_key(smell))

        if not smell_work_item_id:
            LOG.warning(
                "No work item ID for smell %s in %s; skipping comment",
                smell.get("smell_type", "unknown"),
                file_path,
            )
            result["comment_errors"] += 1
            continue

        success = inject_refactor_comment(file_path, smell, smell_work_item_id)
        if success:
            result["comments_injected"] += 1
        else:
            LOG.warning(
                "Failed to inject comment for %s in %s",
                smell.get("smell_type", "unknown"),
                file_path,
            )
            result["comment_errors"] += 1

    return result


def _finalize_linter_report(
    report: dict[str, Any],
    linter_report: dict[str, Any],
) -> None:
    """Attach the report's ``linters``/``skipped`` sections and counters.

    The summary counters describe the detection pass (the auto-fix probes are
    listed in ``linters`` with ``phase == "auto_fix"`` for auditability but do
    not double-count a linter).
    """
    linters = list(linter_report.get("linters", []))
    skipped = list(linter_report.get("skipped", []))
    report["linters"] = linters
    report["skipped"] = skipped
    report["summary"]["linters_ran"] = len({
        entry["linter"]
        for entry in linters
        if entry.get("phase", "detection") == "detection"
        and entry.get("status") == "ran"
    })
    report["summary"]["linters_skipped"] = len({
        entry["linter"]
        for entry in skipped
        if entry.get("phase", "detection") == "detection"
    })


def refactor_pipeline(
    parent_branch: str = DEFAULT_PARENT_BRANCH,
    config: dict[str, Any] | None = None,
    no_linter: bool = False,
    no_llm: bool = False,
    dry_run: bool = False,
    full_project: bool = False,
) -> dict[str, Any]:
    """Run the full refactor pipeline.

    Args:
        parent_branch: Parent branch for git diff.
        config: Optional configuration dict.
        no_linter: Skip linter detection.
        no_llm: Skip LLM detection.
        dry_run: Show what would be changed without making changes.
        full_project: If ``True`` the entire project is scanned instead
            of only session changes.

    Returns:
        A dict with the full refactor report.
    """
    report: dict[str, Any] = {
        "success": True,
        "session_files": {"changed": [], "untracked": [], "all_files": []},
        "auto_fix": {
            "fixes_applied": False,
            "fixed_findings": [],
        },
        "smells_detected": [],
        "detectors": {},
        "linters": [],
        "skipped": [],
        "pre_existing_smells": [],
        "session_introduced_smells": [],
        "remediation": {
            "work_items_created": [],
            "comments_injected": 0,
            "comment_errors": 0,
        },
        "summary": {
            "files_analyzed": 0,
            "auto_fixed": 0,
            "total_smells": 0,
            "session_introduced": 0,
            "pre_existing": 0,
            "work_items_created": 0,
            "comments_injected": 0,
            "linters_ran": 0,
            "linters_skipped": 0,
        },
    }
    linter_report: dict[str, Any] = {"linters": [], "skipped": []}

    with Timer("refactor_pipeline") as _pipeline_timer:
        # Step 1: Detect files (session changes or full project)
        with Timer("step_1_detect_session_files"):
            session = detect_session_files(
                parent_branch,
                full_project=full_project,
                config=config,
            )
        report["session_files"] = session

        if not session["all_files"]:
            report["summary"]["files_analyzed"] = 0
            report["detectors"] = _skipped_detectors(
                SKIP_NO_MATCHING_FILES, SKIP_NO_MATCHING_FILES
            )
            record_all_linters_skipped(
                linter_report, [], SKIP_NO_MATCHING_FILES
            )
            _finalize_linter_report(report, linter_report)
            LOG.info("No files to analyse; nothing to analyze")
            report["timing"] = _pipeline_timer.to_dict()
            return report

        if full_project:
            LOG.info(
                "Full-project scan: %d source files",
                len(session["all_files"]),
            )
        else:
            LOG.info(
                "Session files: %d changed, %d untracked",
                len(session["changed"]),
                len(session["untracked"]),
            )
        report["summary"]["files_analyzed"] = len(session["all_files"])

        # Step 2: Auto-fix session-introduced smells (before detection)
        # Run linters with --fix to resolve auto-fixable issues in-place.
        # This handles simple, mechanical issues (unused imports, formatting)
        # before the detection phase, so only non-auto-fixable smells remain.
        with Timer("step_2_auto_fix_files"):
            auto_fix_result = auto_fix_files(
                files=session["all_files"],
                dry_run=dry_run,
                project_root=_find_common_root(session["all_files"]),
            )
        report["auto_fix"] = auto_fix_result
        for section in ("linters", "skipped"):
            linter_report.setdefault(section, []).extend(
                auto_fix_result.get(section, []) or []
            )
        report["summary"]["auto_fixed"] = len(auto_fix_result["fixed_findings"])

        if auto_fix_result["fixes_applied"]:
            LOG.info(
                "Auto-fixed %d issues before smell detection",
                len(auto_fix_result["fixed_findings"]),
            )

        # Step 3: Run smell detection (on auto-fixed files)
        detectors: dict[str, Any] = {}
        with Timer("step_3_smell_detection"):
            smells = run_smell_detection(
                files=session["all_files"],
                config=config,
                no_linter=no_linter,
                no_llm=no_llm,
                detectors=detectors,
                linter_report=linter_report,
            )
        report["detectors"] = detectors
        _finalize_linter_report(report, linter_report)
        report["smells_detected"] = smells
        report["summary"]["total_smells"] = len(smells)

        if not smells:
            report["timing"] = _pipeline_timer.to_dict()
            if any_detector_ran(detectors):
                LOG.info("No code smells detected after auto-fix")
            else:
                # A scan whose every detector was inert is not a clean scan.
                LOG.warning(
                    "No detector executed, so this zero-smell result is not "
                    "evidence of a clean scan: %s",
                    format_detector_status(detectors),
                )
            return report

        # Step 4: Classify smells
        # After auto-fix, any remaining smells are non-auto-fixable and treated
        # as pre-existing (e.g., design/architectural smells from LLM analysis,
        # or linter issues that cannot be auto-fixed).
        report["pre_existing_smells"] = smells
        report["summary"]["pre_existing"] = len(smells)

        # Step 5: Remediate pre-existing smells
        with Timer("step_5_remediate_pre_existing"):
            remediation = remediate_pre_existing(
                smells=smells,
                work_item_id=None,
                dry_run=dry_run,
            )
        report["remediation"] = remediation
        report["summary"]["work_items_created"] = len(remediation["work_items_created"])
        report["summary"]["comments_injected"] = remediation["comments_injected"]

        LOG.info(
            "Refactor complete: %d auto-fixed, %d smells, %d work items, %d comments injected",
            len(auto_fix_result["fixed_findings"]),
            len(smells),
            len(remediation["work_items_created"]),
            remediation["comments_injected"],
        )

        report["timing"] = _pipeline_timer.to_dict()
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Refactor skill: detect and remediate code smells.  "
            "With a work-item ID only session changes are analysed; "
            "without it the entire project is scanned."
        ),
    )
    parser.add_argument(
        "work_item_id",
        nargs="?",
        default=None,
        help=(
            "Work item ID for context.  When omitted the entire "
            "project is scanned for lint errors and code smells."
        ),
    )
    parser.add_argument(
        "--parent-branch",
        default=DEFAULT_PARENT_BRANCH,
        help=f"Parent branch for git diff (default: {DEFAULT_PARENT_BRANCH})",
    )
    parser.add_argument(
        "--no-linter",
        action="store_true",
        help="Skip linter-based detection",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="Skip LLM-based detection",
    )
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help=(
            "Skip the initial `wl sync` (offline/deterministic runs and "
            "tests). By default the worklog is synced first, non-fatally."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be changed without making changes",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results in JSON format",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to custom .refactor.json config file",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Main entry point for the refactor orchestration."""
    try:
        return _main(argv)
    except Exception as exc:  # noqa: BLE001
        notice = FailureNotice(
            script_name="refactor.py",
            reason=f"Unhandled exception: {exc}",
            stderr_context=traceback.format_exc(),
        )
        print(notice.wrap(
            f"An unexpected error occurred: {exc}"
        ))
        return 1


def _build_pipeline_runner(args: argparse.Namespace) -> Callable[[], dict[str, Any]]:
    """Build and return a callable that runs the refactor pipeline.

    When a ``work_item_id`` is provided (and ``--dry-run`` is not set),
    wraps the pipeline execution in a ``StatusLifecycle`` context manager
    so work item status is managed automatically (``in_progress`` on entry,
    restored on failure).  The pipeline operates on session changes only
    (git diff against the parent branch).

    When no ``work_item_id`` is given the pipeline switches to **full-
    project** mode: every source file in the repository is scanned for
    lint errors and code smells.

    Args:
        args: The parsed CLI arguments.

    Returns:
        A callable that runs the pipeline and returns the report dict.
    """
    config = _load_config(args.config)
    full_project = args.work_item_id is None

    def _run() -> dict[str, Any]:
        return refactor_pipeline(
            parent_branch=args.parent_branch,
            config=config,
            no_linter=args.no_linter,
            no_llm=args.no_llm,
            dry_run=args.dry_run,
            full_project=full_project,
        )

    if args.work_item_id and not args.dry_run:
        def _wrapped() -> dict[str, Any]:
            # restore_on_exit: this is a read-only analysis skill — the item's
            # status is restored to its pre-run value on exit (never advanced
            # to `completed`, which wl only allows for in_review/done stages).
            #
            # signal_release is the session-end backstop for an interrupted
            # run: a read-only analysis that is killed never reaches the
            # lifecycle exit, so without it the item's claim (including the
            # workflow pre-claim the run did not set itself) survives the
            # session (SA-0MW0F91KN004J06U).
            with (
                signal_release(args.work_item_id, reason="refactor-signal"),
                StatusLifecycle(args.work_item_id, restore_on_exit=True),
            ):
                return _run()
        return _wrapped

    return _run


def _run_with_sync(
    pipeline_runner: Callable[[], dict[str, Any]],
    no_sync: bool = False,
    sync_fn: Callable[..., dict[str, Any]] | None = None,
    work_item_id: str | None = None,
) -> dict[str, Any]:
    """Run ``wl sync`` first, then the refactor pipeline.

    The sync is the first worklog operation so the pipeline's reads and
    work-item creation see the shared remote state (WL-0MUAD8U24001ZK5K AC1).
    It is non-fatal: a failed or skipped sync never prevents the pipeline
    from running (AC4).

    Args:
        pipeline_runner: Callable that runs the refactor pipeline.
        no_sync: Forwarded to the sync helper (``--no-sync`` escape hatch).
        sync_fn: Optional sync callable for tests; defaults to
            :func:`shared.worklog_sync.sync_worklog`.
        work_item_id: Optional work-item id whose owning store should be
            synced (prefix resolution for cross-repo items).

    Returns:
        The pipeline report dict.
    """
    sync = sync_fn or sync_worklog
    sync(no_sync=no_sync, work_item_id=work_item_id)
    return pipeline_runner()


def _load_config(config_path: str | None) -> dict[str, Any] | None:
    """Load the refactor configuration.

    When *config_path* is omitted, ``.refactor.json`` in the project root is
    used if it exists, so a project's declared ``exclude``/``include`` path
    filters apply without passing ``--config`` explicitly.  The file is
    deep-merged with the default smell rules, which keeps the detection
    configuration identical to a run without a config file.

    Args:
        config_path: Optional path to a .refactor.json config file.

    Returns:
        The merged config dict, or None if no config file was found.
    """
    path = Path(config_path) if config_path else REPO_ROOT / DEFAULT_CONFIG_PATH
    if not path.is_file():
        return None
    try:
        return load_rules(str(path))
    except (json.JSONDecodeError, OSError) as exc:
        LOG.warning("Failed to load config %s: %s", path, exc)
        return None


def _main(argv: list[str] | None = None) -> int:
    """Main entry point for the refactor orchestration."""
    args = parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    # Build and run the pipeline (with StatusLifecycle if work_item_id given).
    # `wl sync` runs first (non-fatal), before any worklog read/comment/create.
    pipeline_runner = _build_pipeline_runner(args)
    report = _run_with_sync(
        pipeline_runner, no_sync=args.no_sync, work_item_id=args.work_item_id
    )

    # Output section (unchanged):
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        summary = report["summary"]
        project_name = resolve_project_name()
        print(f"=== {project_name} Refactor Report ===")
        print(f"Files analyzed: {summary['files_analyzed']}")
        detectors = report.get("detectors")
        if detectors is None:
            print("Detectors:      not reported")
        else:
            print(f"Detectors:      {format_detector_status(detectors)}")
        linters = report.get("linters", [])
        skipped = report.get("skipped", [])
        print(
            f"Linters ran:    {summary.get('linters_ran', 0)} "
            f"(skipped {summary.get('linters_skipped', 0)})"
        )
        if linters:
            print("\nLinters probed:")
            for entry in linters:
                status = entry.get("status", "?")
                reason = entry.get("reason")
                families = ", ".join(entry.get("families", [])) or "none"
                detail = f"{status} ({reason})" if reason else status
                source = entry.get("source")
                source_note = f", source: {source}" if source else ""
                print(
                    f"  - {entry.get('linter', '?')}: {detail}; "
                    f"families: {families}; "
                    f"files: {entry.get('files', 0)}{source_note}"
                )
        else:
            print("\nLinters probed: none")
        if skipped:
            print("\nSkipped:")
            for entry in skipped:
                families = ", ".join(entry.get("families", [])) or "none"
                print(
                    f"  - {entry.get('linter', '?')} ({families}): "
                    f"{entry.get('files', 0)} file(s) not linted — "
                    f"{entry.get('reason', 'unknown')}"
                )
        else:
            print("\nSkipped: none")
        print(f"Auto-fixed:     {summary['auto_fixed']}")
        print(f"Remaining smells: {summary['total_smells']}")
        print(f"Pre-existing:   {summary['pre_existing']}")
        print(f"Work items:     {summary['work_items_created']}")
        print(f"Comments:       {summary['comments_injected']}")
        if report.get("auto_fix", {}).get("fixed_findings"):
            print("\nAuto-fixes applied:")
            for fix in report["auto_fix"]["fixed_findings"]:
                file_path = fix.get("file", "?")
                code = fix.get("code", "?")
                message = fix.get("message", "?")
                print(f"  [{code}] {message} in {file_path}")
        if report["smells_detected"]:
            print("\nRemaining smells (non-auto-fixable):")
            for smell in report["smells_detected"]:
                file_path = smell.get("file", "?")
                smell_type = smell.get("smell_type", "?")
                severity = smell.get("severity", "?")
                print(f"  [{severity}] {smell_type} in {file_path}")

    return 0 if report["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
