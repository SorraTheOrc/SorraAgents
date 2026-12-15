"""Hybrid smell detection engine combining linter analysis with LLM analysis.

Provides:
  - detect_smells(): Main entry point for hybrid smell detection.
  - detect_smells_with_state(): The same detection plus per-pass state.
  - detect_linter_smells(): Linter-based code smell detection.
  - detect_llm_smells(): LLM-based design/architectural smell detection.
  - load_rules(): Load smell detection rules from config or defaults.
  - classify_smell_severity(): Map raw severity to normalised level.
  - any_detector_ran() / format_detector_status(): Read the per-pass state.

Every detection pass records whether it ran and, when it did not, why.  A
skip is never silent: a scan whose only detector was inert must not report as
a clean scan (PH-0MXHE41L4007F9T7).

Usage:

    from refactor.smell_detection import detect_smells, load_rules

    rules = load_rules(".refactor.json")
    findings = detect_smells(
        files=["src/main.py", "src/utils.py"],
        mode="hybrid",
        rules=rules,
        llm_client=my_llm_client,
    )
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from code_review.scripts.detection import LANGUAGE_LINTERS
from code_review.scripts.linter_runner import (
    classify_finding as _classify_linter_finding,
)
from code_review.scripts.linter_runner import (
    probe_linter,
    run_eslint,
    run_ruff,
)

LOG = logging.getLogger("refactor.smell_detection")

# ---------------------------------------------------------------------------
# Linter runner dispatch and language extension mappings
# ---------------------------------------------------------------------------

# Mapping of linter name to its runner function.
_LINTER_RUNNERS: dict[str, Any] = {
    "ruff": run_ruff,
    "eslint": run_eslint,
}

# File extensions associated with each linter.
_LINTER_LANG_EXTS: dict[str, tuple[str, ...]] = {
    "ruff": (".py",),
    "eslint": (".js", ".jsx", ".ts", ".tsx"),
}

# ---------------------------------------------------------------------------
# Default rules
# ---------------------------------------------------------------------------

DEFAULT_RULES: dict[str, Any] = {
    "linter": {
        "enabled": True,
        "severity_overrides": {},
    },
    "llm": {
        "enabled": True,
        "model": "default",
        "temperature": 0.1,
        "max_tokens": 2000,
    },
    "severity_mapping": {
        "critical": {"priority": "critical", "color": "red"},
        "high": {"priority": "high", "color": "orange"},
        "medium": {"priority": "medium", "color": "yellow"},
        "low": {"priority": "low", "color": "green"},
    },
    "smell_types": [
        "unused_import",
        "unused_variable",
        "unused_function",
        "complex_function",
        "magic_number",
        "duplicate_code",
        "long_method",
        "god_class",
        "feature_envy",
        "inappropriate_intimacy",
        "shotgun_surgery",
    ],
}

# ---------------------------------------------------------------------------
# Finding key constants
# ---------------------------------------------------------------------------

REQUIRED_FINDING_KEYS = {"file", "line", "severity", "message", "source", "smell_type", "code"}
VALID_SEVERITIES = {"critical", "high", "medium", "low"}

# ---------------------------------------------------------------------------
# Detector pass state
# ---------------------------------------------------------------------------

#: Names of the detection passes, in report order.
DETECTOR_LINTER = "linter"
DETECTOR_LLM = "llm"
DETECTOR_ORDER = (DETECTOR_LINTER, DETECTOR_LLM)

#: Why a pass did not run.  The linter codes are the ones owned by the
#: linter-reporting work (SA-0MXAQVQJJ004ZT3J) so both report sections read as
#: one contract; the LLM codes distinguish ``--no-llm`` from "no client
#: configured" from "LLM rules disabled".
SKIP_NO_LLM = "no_llm"
SKIP_NO_CLIENT = "no_client"
SKIP_RULES_DISABLED = "rules_disabled"
SKIP_LINTER_DISABLED = "linter_disabled"
SKIP_LINTER_UNAVAILABLE = "linter_unavailable"
SKIP_NO_MATCHING_FILES = "no_matching_files"
SKIP_CONFIG_MISSING = "config_missing"


def linter_families(linter_name: str) -> list[str]:
    """Return the file families (languages) *linter_name* covers.

    Reuses the ``LANGUAGE_LINTERS`` vocabulary rather than inventing a new
    one; linters it does not model report no families.
    """
    return [
        language
        for language, linters in LANGUAGE_LINTERS.items()
        if linter_name in linters
    ]


def _record_probe(
    linter_report: dict[str, Any] | None,
    *,
    linter: str,
    families: list[str],
    files: int,
    status: str,
    reason: str | None,
    source: str | None = None,
    command: str | None = None,
    phase: str = "detection",
) -> None:
    """Append one probe record (and its skip record) to *linter_report*."""
    if linter_report is None:
        return
    linter_report.setdefault("linters", []).append({
        "linter": linter,
        "families": list(families),
        "files": files,
        "status": status,
        "reason": reason,
        "source": source,
        "command": command,
        "phase": phase,
    })
    if status == "skipped":
        _record_skip(
            linter_report,
            linter=linter,
            families=families,
            files=files,
            reason=reason,
            phase=phase,
        )


def _record_skip(
    linter_report: dict[str, Any] | None,
    *,
    linter: str,
    families: list[str],
    files: int,
    reason: str | None,
    phase: str = "detection",
) -> None:
    """Append one skipped-linter record to *linter_report*."""
    if linter_report is None:
        return
    linter_report.setdefault("skipped", []).append({
        "linter": linter,
        "families": list(families),
        "files": files,
        "reason": reason,
        "phase": phase,
    })


def record_all_linters_skipped(
    linter_report: dict[str, Any] | None,
    files: list[str],
    reason: str,
    phase: str = "detection",
) -> None:
    """Record every known linter as skipped for *reason*.

    Used when the whole linter pass did not run (``linter_disabled`` or no
    files at all) so the report still names each family and its matching
    file count instead of leaving a bare zero-finding scan.
    """
    if linter_report is None:
        return
    for linter_name in _LINTER_RUNNERS:
        exts = _LINTER_LANG_EXTS.get(linter_name, ())
        matching = [f for f in files if f.endswith(exts)]
        _record_skip(
            linter_report,
            linter=linter_name,
            families=linter_families(linter_name),
            files=len(matching),
            reason=reason,
            phase=phase,
        )


def _ran(findings: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the state of a pass that executed, with its finding count."""
    return {"ran": True, "findings": len(findings)}


def _skipped(reason: str) -> dict[str, Any]:
    """Return the state of a pass that did not execute, with its reason."""
    return {"ran": False, "reason": reason}


def any_detector_ran(detectors: dict[str, dict[str, Any]]) -> bool:
    """Return whether at least one pass executed for the scanned files.

    Args:
        detectors: The per-pass state returned by
            :func:`detect_smells_with_state`.

    Returns:
        ``True`` when any recorded pass ran, ``False`` otherwise (including an
        empty mapping, which cannot evidence a clean scan).
    """
    return any(state.get("ran") for state in detectors.values())


def format_detector_status(detectors: dict[str, dict[str, Any]]) -> str:
    """Render the per-pass state as one human-readable line.

    Args:
        detectors: The per-pass state returned by
            :func:`detect_smells_with_state`.

    Returns:
        A line such as
        ``0 of 2 detectors ran: linter — linter_unavailable; llm — no_client``,
        or ``1 of 2 detectors ran: linter — ran (0 findings); llm — no_client``.
    """
    names = [name for name in DETECTOR_ORDER if name in detectors]
    names.extend(name for name in detectors if name not in names)
    ran = sum(1 for name in names if detectors[name].get("ran"))
    details: list[str] = []
    for name in names:
        state = detectors[name]
        if state.get("ran"):
            details.append(f"{name} — ran ({state.get('findings', 0)} findings)")
        else:
            details.append(f"{name} — {state.get('reason', 'unknown')}")
    return (
        f"{ran} of {len(names)} detectors ran: " + "; ".join(details)
        if details
        else "0 of 0 detectors ran"
    )

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def load_rules(config_path: str | None = None) -> dict[str, Any]:
    """Load smell detection rules from a config file or return defaults.

    If *config_path* points to a valid JSON file, the file is loaded and
    merged with ``DEFAULT_RULES`` (file values take precedence).  If the
    file does not exist or contains invalid JSON, default rules are returned.

    Args:
        config_path: Optional path to a ``.refactor.json`` config file.
                     If ``None``, default rules are returned.

    Returns:
        A dict of rules configuration (always contains at least the keys
        from ``DEFAULT_RULES``).
    """
    rules: dict[str, Any] = {}
    try:
        rules = dict(DEFAULT_RULES)
    except Exception:  # noqa: BLE001
        rules = {}

    if config_path is not None:
        try:
            path = Path(config_path)
            if path.is_file():
                with open(path) as f:
                    custom = json.load(f)
                if isinstance(custom, dict):
                    rules = _deep_merge(rules, custom)
        except (json.JSONDecodeError, OSError) as exc:
            LOG.warning("Failed to load rules from %s: %s", config_path, exc)

    return rules


def detect_smells(
    files: list[str],
    mode: str = "hybrid",
    rules: dict[str, Any] | None = None,
    llm_client: Any = None,
    linter_report: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Detect code smells in the given files.

    Args:
        files: List of file paths to analyze.
        mode: Detection mode — ``"linter"``, ``"llm"``, or ``"hybrid"``
              (default).
        rules: Optional rules configuration. If ``None``, defaults are loaded
               via :func:`load_rules`.
        llm_client: Optional LLM client for LLM-based detection.  Must have
                    an ``analyze()`` method that accepts file paths and
                    returns a list of finding dicts.
        linter_report: Optional additive out-parameter filled with
                       ``linters`` (probe records) and ``skipped`` (skip
                       records naming families, file count and reason).  The
                       return value is unchanged.

    Returns:
        A list of finding dicts, each with keys:
        ``file``, ``line``, ``severity``, ``message``, ``source``,
        ``smell_type``, ``code``.

    Raises:
        ValueError: If *mode* is not one of ``"linter"``, ``"llm"``,
                    ``"hybrid"``.
    """
    findings, _detectors = detect_smells_with_state(
        files=files,
        mode=mode,
        rules=rules,
        llm_client=llm_client,
        linter_report=linter_report,
    )
    return findings


def detect_smells_with_state(
    files: list[str],
    mode: str = "hybrid",
    rules: dict[str, Any] | None = None,
    llm_client: Any = None,
    linter_report: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Detect code smells and report the state of every detection pass.

    The additive counterpart of :func:`detect_smells`, which keeps its plain
    ``list[dict]`` contract for existing callers.  Each pass is recorded as
    ``{"ran": True, "findings": <count>}`` or
    ``{"ran": False, "reason": <code>}``; a pass is never dropped silently.

    Args:
        files: List of file paths to analyze.
        mode: Detection mode — ``"linter"``, ``"llm"``, or ``"hybrid"``
              (default).  ``"linter"`` means the LLM pass was skipped by
              request (``--no-llm``).
        rules: Optional rules configuration. If ``None``, defaults are loaded
               via :func:`load_rules`.
        llm_client: Optional LLM client for LLM-based detection.
        linter_report: Optional additive collector for probed/skipped linter
                       records (see :func:`detect_smells`).

    Returns:
        A ``(findings, detectors)`` pair: the same findings
        :func:`detect_smells` returns, plus a mapping of pass name
        (``"linter"``, ``"llm"``) to its recorded state.

    Raises:
        ValueError: If *mode* is not one of ``"linter"``, ``"llm"``,
                    ``"hybrid"``.
    """
    if mode not in ("linter", "llm", "hybrid"):
        raise ValueError(
            f"Invalid mode: '{mode}'. Expected 'linter', 'llm', or 'hybrid'."
        )

    if rules is None:
        rules = load_rules()

    all_findings: list[dict[str, Any]] = []
    detectors: dict[str, dict[str, Any]] = {}

    if mode in ("linter", "hybrid"):
        linter_enabled = rules.get("linter", {}).get("enabled", True)
        if linter_enabled:
            linter_findings, linter_state = detect_linter_smells_with_state(
                files=files,
                rules=rules,
                linter_report=linter_report,
            )
            all_findings.extend(linter_findings)
            detectors[DETECTOR_LINTER] = linter_state
        else:
            record_all_linters_skipped(
                linter_report, files, SKIP_LINTER_DISABLED
            )
            detectors[DETECTOR_LINTER] = _skipped(SKIP_LINTER_DISABLED)
    else:
        # The mode excludes the linter pass: `--no-linter` reached us here.
        record_all_linters_skipped(linter_report, files, SKIP_LINTER_DISABLED)
        detectors[DETECTOR_LINTER] = _skipped(SKIP_LINTER_DISABLED)

    if mode in ("llm", "hybrid"):
        llm_enabled = rules.get("llm", {}).get("enabled", True)
        if not llm_enabled:
            detectors[DETECTOR_LLM] = _skipped(SKIP_RULES_DISABLED)
        elif llm_client is None or not hasattr(llm_client, "analyze"):
            detectors[DETECTOR_LLM] = _skipped(SKIP_NO_CLIENT)
        else:
            llm_findings = detect_llm_smells(
                files=files,
                llm_client=llm_client,
                rules=rules,
            )
            all_findings.extend(llm_findings)
            detectors[DETECTOR_LLM] = _ran(llm_findings)
    else:
        # The mode excludes the LLM pass: `--no-llm` reached us here.
        detectors[DETECTOR_LLM] = _skipped(SKIP_NO_LLM)

    # Deduplicate by (file, line, code)
    deduplicated = _deduplicate_findings(all_findings)

    return deduplicated, detectors


def _process_linter_findings(
    linter_name: str,
    findings: list[dict[str, Any]],
    session_file_set: set[str],
) -> list[dict[str, Any]]:
    """Filter linter findings to the session file set and normalize them.

    Args:
        linter_name: The linter name (e.g. ``"ruff"``, ``"eslint"``).
        findings: Raw findings from the linter runner.
        session_file_set: Set of absolute paths for the session's files.

    Returns:
        A list of normalized finding dicts with keys ``file``, ``line``,
        ``severity``, ``message``, ``source``, ``smell_type``, ``code``.
    """
    result: list[dict[str, Any]] = []
    for finding in findings:
        finding_file = finding.get("file", "")
        if os.path.abspath(finding_file) not in session_file_set:
            continue
        result.append({
            "file": finding_file,
            "line": finding.get("line", 0),
            "severity": finding.get("severity", "medium"),
            "message": finding.get("message", ""),
            "source": "linter",
            "smell_type": _linter_code_to_smell_type(
                linter_name, finding.get("code", ""),
            ),
            "code": finding.get("code", ""),
        })
    return result


def _run_single_linter(
    linter_name: str,
    existing_files: list[str],
    project_root: str,
    session_file_set: set[str],
    linter_report: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Probe, run, and normalize findings for a single linter.

    Checks whether the linter is available and whether any of the
    existing files match the linter's language, then runs the linter
    and returns normalized findings filtered to the session file set.

    For ruff, explicitly excludes non-Python extensions to prevent
    false-positive lint findings — ruff mis-parses TypeScript/JavaScript
    as Python (see CG-0MSXL2L0T009CA3I: 627 false positives on .ts).

    Args:
        linter_name: The linter name (e.g. ``"ruff"``, ``"eslint"``).
        existing_files: List of existing file paths to consider.
        project_root: Common project root for the linter run.
        session_file_set: Set of absolute paths for the session's files.
        linter_report: Optional additive collector.  When supplied it is
            filled with one probe record per linter (``linter``, ``families``,
            ``files``, ``status``, ``reason``, ``source``, ``command``) and,
            for every skipped linter, a skip record naming the reason.

    Returns:
        A ``(findings, skip_reason)`` pair.  ``skip_reason`` is ``None`` when
        the linter executed, otherwise the code explaining why it did not
        (``SKIP_NO_MATCHING_FILES``, ``SKIP_LINTER_UNAVAILABLE`` or the
        runner's own ``skip.reason`` such as ``config_missing``).
    """
    exts = _LINTER_LANG_EXTS.get(linter_name, ())
    families = linter_families(linter_name)
    lang_files = [f for f in existing_files if f.endswith(exts)]
    if not lang_files:
        _record_probe(
            linter_report,
            linter=linter_name,
            families=families,
            files=0,
            status="skipped",
            reason=SKIP_NO_MATCHING_FILES,
        )
        return [], SKIP_NO_MATCHING_FILES

    # Probe linter availability (resolving a project-local binary from the
    # scan root as well as PATH — SA-0MXAQVN96002M843).
    try:
        linter_probe = probe_linter(linter_name, project_root=project_root)
    except TypeError:
        # Legacy single-argument probe doubles keep working.
        linter_probe = probe_linter(linter_name)
    source = linter_probe.get("source")
    command = linter_probe.get("command")
    if not linter_probe.get("available"):
        _record_probe(
            linter_report,
            linter=linter_name,
            families=families,
            files=len(lang_files),
            status="skipped",
            reason=SKIP_LINTER_UNAVAILABLE,
            source=source,
            command=command,
        )
        return [], SKIP_LINTER_UNAVAILABLE

    # Run the linter
    runner = _LINTER_RUNNERS.get(linter_name)
    if runner is None:
        _record_probe(
            linter_report,
            linter=linter_name,
            families=families,
            files=len(lang_files),
            status="skipped",
            reason=SKIP_LINTER_UNAVAILABLE,
            source=source,
            command=command,
        )
        return [], SKIP_LINTER_UNAVAILABLE
    result = runner(project_root)

    skip = result.get("skip") if isinstance(result, dict) else None
    skip_reason = (
        str(skip.get("reason")) if isinstance(skip, dict) and skip.get("reason")
        else None
    )
    _record_probe(
        linter_report,
        linter=linter_name,
        families=families,
        files=len(lang_files),
        status="skipped" if skip_reason else "ran",
        reason=skip_reason,
        source=source,
        command=command,
    )

    # Filter and normalize findings
    return (
        _process_linter_findings(
            linter_name,
            result.get("findings", []) if isinstance(result, dict) else [],
            session_file_set,
        ),
        skip_reason,
    )


def detect_linter_smells(
    files: list[str],
    rules: dict[str, Any] | None = None,
    linter_output: dict[str, str] | None = None,
    linter_report: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Detect code smells using linter analysis.

    If *linter_output* is provided, it is parsed directly instead of
    running linters.  This is used primarily for testing.

    Args:
        files: List of file paths to analyze.
        rules: Optional rules configuration (unused in current impl).
        linter_output: Optional pre-collected linter output keyed by linter
                       name (e.g. ``{"ruff": "...json..."}``).
        linter_report: Optional additive collector filled with probed and
                       skipped linter records (see :func:`detect_smells`).

    Returns:
        A list of finding dicts.
    """
    findings, _state = detect_linter_smells_with_state(
        files=files,
        rules=rules,
        linter_output=linter_output,
        linter_report=linter_report,
    )
    return findings


def detect_linter_smells_with_state(
    files: list[str],
    rules: dict[str, Any] | None = None,
    linter_output: dict[str, str] | None = None,
    linter_report: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Linter detection plus the state of the linter pass.

    Args:
        files: List of file paths to analyze.
        rules: Optional rules configuration (unused in current impl).
        linter_output: Optional pre-collected linter output keyed by linter
                       name, used instead of running the linters.
        linter_report: Optional additive collector filled with probed and
                       skipped linter records.

    Returns:
        A ``(findings, state)`` pair.  ``state`` is ``{"ran": True,
        "findings": <count>}`` when at least one linter executed, otherwise
        ``{"ran": False, "reason": <code>}`` where the code is
        ``SKIP_NO_MATCHING_FILES`` (no scanned file belongs to a language any
        linter covers) or ``SKIP_LINTER_UNAVAILABLE`` (a covered language was
        present but no linter executed).  Project-local linter resolution is
        owned by SA-0MX93LDD7002TGPO; this records what the existing probe
        already decides.
    """
    if not files:
        record_all_linters_skipped(
            linter_report, [], SKIP_NO_MATCHING_FILES
        )
        return [], _skipped(SKIP_NO_MATCHING_FILES)

    findings: list[dict[str, Any]] = []

    if linter_output is not None:
        # Parse pre-collected linter output (bypass file existence check
        # since caller is providing mock/custom output for testing)
        for linter_name, raw_output in linter_output.items():
            parsed = _parse_linter_output(linter_name, raw_output)
            findings.extend(parsed)
        deduplicated = _deduplicate_findings(findings)
        return deduplicated, _ran(deduplicated)

    # Filter only existing files for actual linter runs
    existing_files = [f for f in files if os.path.isfile(f)]
    if not existing_files:
        record_all_linters_skipped(
            linter_report, files, SKIP_NO_MATCHING_FILES
        )
        return [], _skipped(SKIP_NO_MATCHING_FILES)

    # Build a set of normalized session file paths for filtering
    # ruff and eslint may report findings for files outside the
    # current session's scope; we only keep findings that match
    # files the caller explicitly asked about.
    session_file_set = set(os.path.abspath(f) for f in files)  # noqa: C401

    # Run actual linters on the project
    project_root = _find_common_root(existing_files)
    if project_root is None:
        record_all_linters_skipped(
            linter_report, files, SKIP_NO_MATCHING_FILES
        )
        return [], _skipped(SKIP_NO_MATCHING_FILES)

    executed = False
    skip_reasons: list[str] = []
    for linter_name in ("ruff", "eslint"):
        linter_findings, skip_reason = _run_single_linter(
            linter_name,
            existing_files,
            project_root,
            session_file_set,
            linter_report=linter_report,
        )
        findings.extend(linter_findings)
        if skip_reason is None:
            executed = True
        else:
            skip_reasons.append(skip_reason)

    # Deduplicate within linter findings
    deduplicated = _deduplicate_findings(findings)
    if executed:
        return deduplicated, _ran(deduplicated)
    # No linter covered a scanned language unless one was merely unavailable.
    if skip_reasons and all(
        reason == SKIP_NO_MATCHING_FILES for reason in skip_reasons
    ):
        return deduplicated, _skipped(SKIP_NO_MATCHING_FILES)
    return deduplicated, _skipped(SKIP_LINTER_UNAVAILABLE)


def detect_llm_smells(
    files: list[str],
    llm_client: Any,
    rules: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Detect code smells using LLM analysis.

    The *llm_client* must have an ``analyze()`` method that can be called
    with file-related context and returns a list of finding dicts with at
    least ``file``, ``line``, ``severity``, ``message``, ``smell_type``,
    and ``code`` keys.

    Args:
        files: List of file paths to analyze.
        llm_client: An LLM client with an ``analyze()`` method.
        rules: Optional rules configuration.

    Returns:
        A list of finding dicts.
    """
    if not files:
        return []

    # Filter only existing files
    existing_files = [f for f in files if os.path.isfile(f)]
    if not existing_files:
        return []

    if not hasattr(llm_client, "analyze"):
        LOG.warning("LLM client missing 'analyze' method")
        return []

    findings: list[dict[str, Any]] = []

    try:
        result = llm_client.analyze(files=existing_files, rules=rules)
        if isinstance(result, list):
            for item in result:
                if not isinstance(item, dict):
                    continue
                # Ensure all required keys are present
                finding = {
                    "file": str(item.get("file", existing_files[0] if existing_files else "")),
                    "line": int(item.get("line", 0)),
                    "severity": str(item.get("severity", "medium")),
                    "message": str(item.get("message", "")),
                    "source": "llm",
                    "smell_type": str(item.get("smell_type", "unknown")),
                    "code": str(item.get("code", "")),
                }
                findings.append(finding)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("LLM smell detection failed: %s", exc)

    return _deduplicate_findings(findings)


def classify_smell_severity(source: str, raw_severity: str) -> str:
    """Classify a raw severity value to a normalised level.

    Args:
        source: The source type (``"ruff"``, ``"eslint"``, ``"llm"``, etc.).
        raw_severity: The raw severity value.

    Returns:
        One of ``"critical"``, ``"high"``, ``"medium"``, ``"low"``.
    """
    if source in ("ruff", "eslint", "shellcheck", "markdownlint", "dotnet-format"):
        return _classify_linter_finding(source, raw_severity)

    # LLM or unknown source: preserve known severity, default to medium
    if raw_severity in VALID_SEVERITIES:
        return raw_severity
    return "medium"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _deep_merge(base: dict, override: dict) -> dict:
    """Deep-merge *override* into *base* and return a new dict."""
    result = {}
    for key, base_val in base.items():
        if key in override:
            override_val = override[key]
            if isinstance(base_val, dict) and isinstance(override_val, dict):
                result[key] = _deep_merge(base_val, override_val)
            else:
                result[key] = override_val
        else:
            result[key] = base_val
    # Add keys from override that are not in base
    for key in override:  # noqa: PLC0206
        if key not in result:
            result[key] = override[key]
    return result


def _deduplicate_findings(
    findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Remove duplicate findings based on (file, line, code)."""
    seen: set[tuple[str, int, str]] = set()
    unique: list[dict[str, Any]] = []
    for f in findings:
        key = (f.get("file", ""), f.get("line", 0), f.get("code", ""))
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique


def _find_common_root(files: list[str]) -> str | None:
    """Find the common parent directory for a list of file paths."""
    if not files:
        return None
    try:
        paths = [os.path.dirname(os.path.abspath(f)) for f in files]
        if not paths:
            return None
        common = os.path.commonpath(paths)
        return common if common else None
    except (ValueError, OSError):
        return None


def _parse_linter_output(
    linter_name: str,
    raw_output: str,
) -> list[dict[str, Any]]:
    """Parse a linter's JSON output into finding dicts.

    Args:
        linter_name: The name of the linter (``"ruff"``, ``"eslint"``).
        raw_output: The raw JSON output string from the linter.

    Returns:
        A list of finding dicts.
    """
    findings: list[dict[str, Any]] = []
    if not raw_output or not raw_output.strip():
        return findings

    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError:
        return findings

    if linter_name == "ruff" and isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            loc = item.get("location", {}) or {}
            code = str(item.get("code", ""))
            findings.append({
                "file": str(item.get("filename", "")),
                "line": loc.get("row", 0) if isinstance(loc, dict) else 0,
                "severity": classify_smell_severity("ruff", code),
                "message": item.get("message", ""),
                "source": "linter",
                "smell_type": _linter_code_to_smell_type("ruff", code),
                "code": code,
            })
    elif linter_name == "eslint" and isinstance(data, list):
        for file_result in data:
            if not isinstance(file_result, dict):
                continue
            file_path = file_result.get("filePath", "")
            messages = file_result.get("messages", [])
            if isinstance(messages, list):
                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    code = str(msg.get("ruleId", ""))
                    sev = msg.get("severity", 1)
                    findings.append({
                        "file": file_path,
                        "line": msg.get("line", 0),
                        "severity": classify_smell_severity("eslint", sev),
                        "message": msg.get("message", ""),
                        "source": "linter",
                        "smell_type": _linter_code_to_smell_type("eslint", code),
                        "code": code,
                    })

    return findings


def _linter_code_to_smell_type(linter: str, code: str) -> str:
    """Map a linter rule code to a generalised smell type.

    Args:
        linter: The linter name (``"ruff"``, ``"eslint"``).
        code: The linter rule code (e.g. ``"F401"``, ``"E302"``).

    Returns:
        A smell type string (e.g. ``"unused_import"``, ``"formatting"``).
    """
    if linter == "ruff":
        # Ruff rule code prefix to smell type mapping
        prefix = ""
        for ch in code:
            if ch.isalpha():
                prefix += ch
            else:
                break

        mapping: dict[str, str] = {
            "F": "unused_import",      # Pyflakes (F401=unused import, F841=unused var)
            "E": "formatting",          # pycodestyle errors
            "W": "formatting",          # pycodestyle warnings
            "D": "documentation",       # pydocstyle
            "N": "naming",             # pep8-naming
            "C": "complexity",          # mccabe complexity
            "UP": "modernization",      # pyupgrade
            "ANN": "annotation",        # flake8-annotations
            "S": "security",            # flake8-bandit
            "B": "bug_risk",            # flake8-bugbear
            "SIM": "simplification",    # flake8-simplify
            "T20": "debug_code",        # flake8-print/debugger
            "PL": "pylint",             # Pylint rules
            "PLW": "bug_risk",          # Pylint warnings (e.g. PLW1510: subprocess.run without check)
            "PLE": "bug_risk",          # Pylint errors
            "PLR": "simplification",    # Pylint refactor suggestions
            "DTZ": "security",          # flake8-datetimez (datetime without tzinfo)
            "RUF": "ruff_specific",     # Ruff-specific rules
        }
        if prefix in mapping:
            return mapping[prefix]
        if len(prefix) >= 1 and prefix[0] in {"F", "E", "W"}:
            return mapping.get(prefix[0], "unknown")
        return "unknown"

    if linter == "eslint":
        return "lint"
    return "unknown"
