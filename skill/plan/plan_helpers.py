#!/usr/bin/env python3
"""Shared autoplan decision logic — canonical copy bundled with the plan skill.

Centralizes the effort/risk threshold decision logic that was previously
duplicated and needed deduplication.

This is the canonical source of truth for the autoplan decision module.
The legacy wrapper at ``command/plan_helpers.py`` delegates here for
backward compatibility.

Both PlanAll and this module are invoked to decide whether a work item
should be planned or can skip directly to implementation.

The module provides:
  - Pure functions for decision logic (testable without mocking)
  - A high-level ``make_autoplan_decision()`` orchestrator
  - ``run_effort_and_risk()`` wrapper for the effort-and-risk skill
  - ``append_autoplan_decision_comment()`` for idempotent comment posting
  - ``should_request_plan_approval()`` for the plan skill's step-4 approval gate
  - ``validate_key_files_format()`` for syntactic validation of ``**Key Files:**``
  - ``validate_key_files_in_description()`` for validating key files within
    a full work item description
  - ``check_code_root_declaration()`` for the ``## Code Root`` gate that runs
    before an item is marked ``plan_complete`` (WL-0MXN5KT25005APPB)
  - CLI entry points ``plan-if-needed``, ``check-effort-risk`` and
    ``plan-approval-gate``
"""  # noqa: EXE001

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Add repo root to sys.path for shared utility access (parity with
# orchestrate_estimate.py). This lets the module run from any cwd — including
# the installed skills dir (~/.pi/agent/skills is a symlink into the repo).
_SKILLS_ROOT = Path(__file__).resolve().parents[1]
_SKILLS_ROOT_STR = str(_SKILLS_ROOT)
if _SKILLS_ROOT_STR in sys.path:
    sys.path.remove(_SKILLS_ROOT_STR)
sys.path.insert(0, _SKILLS_ROOT_STR)

from shared.code_root_declaration import (
    carry_forward_code_root_declaration,
    validate_code_root_declaration,
)
from shared.status_lifecycle import resolve_worklog_flags

logger = logging.getLogger("plan_helpers")

# Default thresholds for auto-plan decision
# If effort t-shirt is in this set AND risk level is in the risk set,
# skip /plan and proceed directly to implement.
# Effort values are normalised to the full-label spelling via
# normalise_effort_label() before comparison, so both the abbreviated wl
# vocabulary (XS/S/M/L/XL) and the full labels written by the
# effort-and-risk skill ("Extra Small" …) match (SA-0MV85VT250096CTY).
DEFAULT_AUTOPLAN_EFFORT_SKIP: frozenset[str] = frozenset({"Extra Small", "Small"})
DEFAULT_AUTOPLAN_RISK_SKIP: frozenset[str] = frozenset({"Low"})

# Thresholds for the plan-approval gate (plan skill step 4)
# Approval is requested ONLY when the work item is BOTH the largest
# (effort t-shirt "Extra Large", the top of the scale) AND the highest risk
# (High or Severe, the top of the wl risk scale) — an AND gate
# (SA-0MUYG0HE6001YTEM). Every other effort/risk combination proceeds
# straight to the automated review stages without an approval pause.
# Absent or unrecognised effort/risk values default conservatively to
# requesting approval (SA-0MUIUTJJS008W06Y).
# Effort values are normalised to the full-label spelling before comparison
# (see DEFAULT_AUTOPLAN_EFFORT_SKIP note — same abbreviation parity).
PLAN_APPROVAL_EFFORT: frozenset[str] = frozenset({"Extra Large"})
PLAN_APPROVAL_RISK: frozenset[str] = frozenset({"High", "Severe"})


# ---------------------------------------------------------------------------
# Effort label normalisation
# ---------------------------------------------------------------------------

# Canonical effort t-shirt labels (full spelling). Both the abbreviated wl
# vocabulary (XS/S/M/L/XL — per WorkItemEffortLevel and the ``wl update
# --effort`` help text) and the full labels written by the effort-and-risk
# skill (commit c04ecb5b changed it to expand abbreviations) exist in the
# store because ``wl`` does not validate the value at runtime. Threshold
# evaluation sites must therefore accept both spellings.
_EFFORT_LABEL_TO_CANONICAL: dict[str, str] = {
    "XS": "Extra Small",
    "S": "Small",
    "M": "Medium",
    "L": "Large",
    "XL": "Extra Large",
    "Extra Small": "Extra Small",
    "Small": "Small",
    "Medium": "Medium",
    "Large": "Large",
    "Extra Large": "Extra Large",
}

# Canonical vocabulary values accepted by the threshold gates. A value that is
# present but outside these sets is treated conservatively as "unrecognised"
# (see ``should_request_plan_approval``) so a future vocabulary addition never
# silently skips a human checkpoint (SA-0MUIUTJJS008W06Y).
_KNOWN_EFFORT_LABELS: frozenset[str] = frozenset(_EFFORT_LABEL_TO_CANONICAL.values())
_KNOWN_RISK_LEVELS: frozenset[str] = frozenset({"Low", "Medium", "High", "Severe"})


def normalise_effort_label(value: str | None) -> str:
    """Normalise an effort t-shirt label to its canonical full-label spelling.

    Maps both the abbreviated wl vocabulary (``XS``/``S``/``M``/``L``/``XL``)
    and the full labels (``Extra Small``/``Small``/``Medium``/``Large``/
    ``Extra Large``) to a single canonical form (the full label), so threshold
    comparisons against the full-label sets are correct regardless of which
    spelling a work item carries (SA-0MV85VT250096CTY).

    Blank/None values become ``""``; unknown spellings pass through stripped
    and verbatim (callers degrade gracefully instead of crashing or silently
    mis-mapping a future label).
    """
    if not value:
        return ""
    stripped = value.strip()
    return _EFFORT_LABEL_TO_CANONICAL.get(stripped, stripped)


# ---------------------------------------------------------------------------
# Child-derived effort/risk inputs (SA-0MW0LPXXY0002CQ0)
# ---------------------------------------------------------------------------

# Representative hours per stored child effort label, used to derive an epic's
# effort from its children. Values are midpoints of the effort-and-risk
# t-shirt thresholds
# (``skill/effort-and-risk/references/t-shirt_sizes.json``): XS 0-4,
# S 4-24, M 24-80, L 80-240, XL 240+. XL is unbounded, so its lower bound is
# used conservatively. These inputs are ONLY used when a child carries a
# stored effort label; without one the estimate is treated as unknown rather
# than a zero payload (the defect this module previously had).
_EFFORT_LABEL_TO_HOURS: dict[str, float] = {
    "Extra Small": 2.0,
    "Small": 14.0,
    "Medium": 52.0,
    "Large": 160.0,
    "Extra Large": 240.0,
}

# Conservative probability/impact pair per stored risk label, feeding the
# orchestrator's risk aggregation from a work item's children (and itself).
# The products land in the intended ``level_from_score`` bands:
# Low <= 5, Medium <= 12, High <= 19, Critical > 19 (wl's ``Severe``).
_RISK_LABEL_TO_PI: dict[str, tuple[float, float]] = {
    "Low": (1.0, 1.0),
    "Medium": (2.0, 3.0),
    "High": (4.0, 4.0),
    "Severe": (5.0, 4.0),
}

# Neutral (Medium) probability/impact used when no risk label is available.
# Using Medium instead of Low prevents an unknown risk from being stamped as
# a confident ``Low`` (the skip-threshold input).
_DEFAULT_UNKNOWN_RISK_PI: tuple[float, float] = _RISK_LABEL_TO_PI["Medium"]


# ---------------------------------------------------------------------------
# Key Files validation helpers
# ---------------------------------------------------------------------------


def _parse_key_files_section(text: str) -> list[str]:
    """Extract file paths from the ``**Key Files:**`` section of a work item description.

    Looks for a line starting with ``**Key Files:**``, then collects bullet
    items (lines starting with ``- ``) that follow. From each bullet, extracts
    the file path by looking for content between backticks, or falling back to
    the first whitespace-delimited token after the ``- `` marker.

    Returns a list of extracted file paths (empty if no section found).
    """
    lines = text.split("\n")
    paths: list[str] = []
    in_section = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("**Key Files:**"):
            in_section = True
            continue
        if in_section:
            # Stop at the next heading or blank-line break before another section
            if stripped.startswith("**") and stripped != "**":
                break
            # Stop at Markdown ATX headings (1–6 '#' chars followed by whitespace),
            # e.g. `# Title`, `## Title`, `###### Title` (CommonMark ATX spec).
            if stripped and stripped[0] == "#":
                # Count the leading '#' run; a heading requires 1–6 hashes
                # followed by whitespace (or the line ends there).
                hash_run = len(stripped) - len(stripped.lstrip("#"))
                if 1 <= hash_run <= 6 and (
                    len(stripped) == hash_run or stripped[hash_run] in (" ", "\t")
                ):
                    break
            if stripped.startswith("- "):
                bullet = stripped[2:].strip()
                # Try to extract path from backticks first
                path = _extract_path_from_bullet(bullet)
                if path:
                    paths.append(path)
    return paths


def _extract_path_from_bullet(bullet: str) -> str | None:
    """Extract a file path from a bullet item.

    Looks for content between backticks; if none found, takes the first
    whitespace-delimited token (before ``---`` or ``—`` if present).
    Returns None if no path-like content is found (e.g. the bullet is a
    free-text note rather than a path reference).
    """
    # Try backtick content first
    if "`" in bullet:
        # Find content between backticks
        start = bullet.find("`")
        end = bullet.find("`", start + 1)
        if end != -1:
            return bullet[start + 1:end].strip()

    # Fallback: first token before a separator or end
    for sep in [" — ", " -- ", " - "]:
        if sep in bullet:
            token = bullet.split(sep)[0].strip()
            if token and not token.startswith("#"):
                return token

    # Take first word
    first = bullet.split()[0] if bullet.split() else None
    if first and not first.startswith("#"):  # noqa: SIM102
        # Heuristic: real file paths typically contain "/" or ".". If the
        # extracted token looks like a sentence fragment (no / or .), skip
        # it to avoid false positives from free-text bullets like
        # "- This is just a note".
        if "/" in first or "." in first:
            return first
    return None


def _is_valid_file_path(path: str) -> tuple[bool, str | None]:
    """Check whether a file path is syntactically valid.

    Returns (True, None) if valid, or (False, reason) if invalid.

    Valid paths must:
    - Contain at least one ``/`` (directory separator)
    - Have a file extension (a ``.`` followed by characters after the last ``/``)
    """
    if "/" not in path:
        return False, f"Path '{path}' is missing a directory separator ('/')"

    # Get the filename part (after last /)
    filename = path.rsplit("/", 1)[-1]
    if "." not in filename or filename.endswith("."):
        return False, f"Path '{path}' is missing a file extension"

    return True, None


def validate_key_files_format(text: str) -> list[str]:
    """Validate the ``**Key Files:**`` section in a work item description for syntactic correctness.

    Checks:
    - Each file path contains at least one ``/`` (directory separator)
    - Each file path has a file extension
    - The section is not empty (if present)

    Returns a list of issue descriptions (empty list if all valid).
    """
    issues: list[str] = []
    paths = _parse_key_files_section(text)

    if not paths:
        # Check whether the section header exists at all
        if "**Key Files:**" in text:
            issues.append("**Key Files:** section is present but contains no valid file paths")
        return issues

    for path in paths:
        valid, reason = _is_valid_file_path(path)
        if not valid:
            issues.append(reason)

    return issues


def validate_key_files_in_description(description: str) -> list[str]:
    """Higher-level wrapper that validates ``**Key Files:**`` within a full work item description.

    Delegates to ``validate_key_files_format()`` for the actual validation.

    Returns a list of issue descriptions (empty if all valid or no section).
    """
    return validate_key_files_format(description)


# ---------------------------------------------------------------------------
# Subprocess execution helper (supports custom runners for test injection)
# ---------------------------------------------------------------------------


def _execute_subprocess(
    cmd: list[str],
    input_data: str | None = None,
    runner: Callable[..., Any] | None = None,
) -> Any:
    """Execute a subprocess, supporting custom runners for test injection.

    When ``runner`` is provided, the payload is appended as a trailing
    command-line argument (the convention used by FakeRunner).
    When ``runner`` is None, the payload is supplied via stdin (the
    convention used by the CLI and production subprocess calls).

    Returns an object with ``returncode``, ``stdout``, and ``stderr``
    attributes (compatible with both ``subprocess.CompletedProcess``
    and the ``Result`` dataclass).
    """
    if runner is not None:
        if input_data is not None:
            return runner(list(cmd) + [input_data])
        return runner(list(cmd))
    return subprocess.run(cmd, input=input_data, capture_output=True, text=True)  # noqa: PLW1510


# ---------------------------------------------------------------------------
# Helpers: calling wl via subprocess
# ---------------------------------------------------------------------------


def _wl_comment_list(
    work_item_id: str,
    runner: Callable[..., Any] | None = None,
) -> list[dict]:
    """Call ``wl comment list <id> --json`` and return the comment list."""
    cmd = ["wl", "comment", "list", work_item_id, "--json"]
    cmd[1:1] = resolve_worklog_flags(cmd)
    proc = _execute_subprocess(cmd, runner=runner)
    if proc.returncode != 0:
        logger.warning("wl comment list failed target=%s stderr=%s", work_item_id, proc.stderr)
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        logger.warning("wl comment list invalid JSON target=%s", work_item_id)
        return []
    if isinstance(data, dict) and data.get("success") is False:
        logger.warning("wl comment list returned error target=%s", work_item_id)
        return []
    return data.get("comments", []) if isinstance(data, dict) else []


def _wl_comment_add(
    work_item_id: str,
    comment: str,
    author: str = "auto-plan",
    runner: Callable[..., Any] | None = None,
) -> dict:
    """Call ``wl comment add <id> --author <a> --comment <c> --json``."""
    cmd = [
        "wl",
        "comment",
        "add",
        work_item_id,
        "--author",
        author,
        "--comment",
        comment,
        "--json",
    ]
    cmd[1:1] = resolve_worklog_flags(cmd)
    proc = _execute_subprocess(cmd, runner=runner)
    if proc.returncode != 0:
        logger.warning(
            "wl comment add failed target=%s rc=%s stderr=%s",
            work_item_id, proc.returncode, proc.stderr,
        )
        return {}
    try:
        return json.loads(proc.stdout) or {}
    except json.JSONDecodeError:
        return {}


# ---------------------------------------------------------------------------
# Complexity tier resolution
# ---------------------------------------------------------------------------


def resolve_complexity_tier(item: dict, config: dict) -> str:
    """Resolve the complexity tier (low, medium, high) for a work item.

    Mapping:
    - Low: Effort XS or S AND risk Low
    - Medium: Effort M OR risk Medium
    - High: Effort L or XL OR risk High or Severe

    Effort is normalised via ``normalise_effort_label()`` so both the
    abbreviated wl spelling (``XL``) and the full label (``Extra Large``)
    resolve to the same tier; config thresholds accept both spellings too.
    ``Severe`` is ranked above ``High`` in the risk scale
    (SA-0MUIUTJJS008W06Y).

    Thresholds are configurable via config["complexity_tier"].
    Defaults to 'low' when both effort and risk are absent, otherwise
    defaults to 'medium' if mapping cannot be determined.
    """
    effort = item.get("effort")
    risk = item.get("risk")

    # When both effort and risk are absent, default to low tier
    if not effort and not risk:
        return "low"

    # Load thresholds from config
    tier_cfg = config.get("complexity_tier", {})
    low_cfg = tier_cfg.get("low", {})
    high_cfg = tier_cfg.get("high", {})

    low_max_effort = low_cfg.get("max_effort", "Small")
    low_max_risk = low_cfg.get("max_risk", "Low")
    high_min_effort = high_cfg.get("min_effort", "Large")
    high_min_risk = high_cfg.get("min_risk", "High")

    # T-shirt size order for comparison (Severe is the top of the wl risk
    # scale, above High)
    effort_order = {"Extra Small": 0, "Small": 1, "Medium": 2, "Large": 3, "Extra Large": 4}
    risk_order = {"Low": 0, "Medium": 1, "High": 2, "Severe": 3}

    item_effort_val = effort_order.get(normalise_effort_label(effort))
    item_risk_val = risk_order.get(risk)

    # Fallback for missing values: treat as Medium (safe middle ground)
    if item_effort_val is None:
        item_effort_val = effort_order["Medium"]
    if item_risk_val is None:
        item_risk_val = risk_order["Medium"]

    # High tier check (OR)
    if item_effort_val >= effort_order.get(normalise_effort_label(high_min_effort), 3) or \
       item_risk_val >= risk_order.get(high_min_risk, 2):
        return "high"

    # Low tier check (AND)
    if item_effort_val <= effort_order.get(normalise_effort_label(low_max_effort), 1) and \
       item_risk_val <= risk_order.get(low_max_risk, 0):
        return "low"

    return "medium"


# ---------------------------------------------------------------------------
# Plan-approval gate (plan skill step 4)
# ---------------------------------------------------------------------------


def should_request_plan_approval(work_item: dict) -> tuple[bool, str]:
    """Decide whether the plan skill should ask the user to approve a feature plan.

    Returns ``(request_approval, reason)``:
    - ``request_approval``: True only when the work item is BOTH the largest
      (effort t-shirt "Extra Large", the top of the scale) AND the highest
      risk (High/Severe, the top of the wl risk scale) — an AND gate. Every
      other effort/risk combination proceeds without an approval pause.
    - ``reason``: a human-readable clause explaining what triggered the gate,
      used to tell the user why a human checkpoint is required. Empty string
      when approval is not needed.

    Missing effort and/or risk values default conservatively to requesting
    approval (mirroring ``resolve_complexity_tier``'s Medium default), and a
    value that is present but unrecognised (outside the canonical ``wl``
    vocabulary) likewise defaults conservatively to requesting approval, so a
    human checkpoint is never silently skipped (SA-0MUIUTJJS008W06Y).

    Effort is normalised via ``normalise_effort_label()`` so both the
    abbreviated wl spelling (``XL``) and the full label (``Extra Large``)
    trigger the gate (SA-0MV85VT250096CTY).

    Arguments:
        work_item: The work item dict (from ``wl show --json``) with
            ``effort`` (t-shirt size) and ``risk`` (level) fields.
    """
    effort_raw = (work_item.get("effort") or "").strip()
    effort = normalise_effort_label(effort_raw)
    risk = (work_item.get("risk") or "").strip()

    # Missing values default conservatively to requesting approval.
    if not effort and not risk:
        return True, "its effort and risk are not set (defaulting to requesting approval)"
    if not effort:
        return True, f"its effort is not set and its risk is {risk}"
    if not risk:
        return True, f"its effort is {effort} and its risk is not set"

    # Present-but-unrecognised values also default conservatively to approval:
    # an unknown value could be a future, potentially higher, level, so the
    # checkpoint must never be silently skipped (SA-0MUIUTJJS008W06Y).
    if effort not in _KNOWN_EFFORT_LABELS:
        return True, f"its effort {effort_raw!r} is not a recognised t-shirt size"
    if risk not in _KNOWN_RISK_LEVELS:
        return True, f"its risk {risk!r} is not a recognised risk level"

    if effort in PLAN_APPROVAL_EFFORT and risk in PLAN_APPROVAL_RISK:
        return True, f"its effort is {effort} scale and its risk is {risk}"
    return False, ""


# ---------------------------------------------------------------------------
# Idempotence check
# ---------------------------------------------------------------------------


def is_effort_risk_computed(work_item: dict, comments: list[dict]) -> bool:
    """Check whether effort and risk have already been computed for a work item.

    Returns True if:
    - Both effort and risk fields are non-empty, OR
    - Any comment contains the ``autoplan-decision-hash:`` marker.

    Arguments:
        work_item: The work item dict (from ``wl show --json``).
        comments: The comment list (from ``wl comment list --json``).
    """
    effort = (work_item.get("effort") or "").strip()
    risk = (work_item.get("risk") or "").strip()
    if effort and risk:
        return True
    for comment in comments:
        comment_text = comment.get("comment") or ""
        if "autoplan-decision-hash:" in comment_text:
            return True
    return False


# ---------------------------------------------------------------------------
# Effort-and-risk skill invocation
# ---------------------------------------------------------------------------


def _flatten_children(children: list[dict] | None) -> list[dict]:
    """Return every descendant child, depth-first (nested runs flattened)."""
    out: list[dict] = []
    for child in children or []:
        if not isinstance(child, dict):
            continue
        out.append(child)
        out.extend(_flatten_children(child.get("children")))
    return out


def _wl_show_with_children(
    work_item_id: str,
    runner: Callable[..., Any] | None = None,
) -> tuple[dict, list[dict]]:
    """Fetch a work item and its children via ``wl show <id> --children --json``.

    Returns ``(work_item, children)``; both are empty when the fetch fails (an
    unreadable item is treated as unknown, never as a zero estimate).
    """
    cmd = ["wl", "show", work_item_id, "--children", "--json"]
    cmd[1:1] = resolve_worklog_flags(cmd)
    proc = _execute_subprocess(cmd, runner=runner)
    if proc.returncode != 0:
        logger.warning(
            "wl show --children failed target=%s stderr=%s",
            work_item_id, proc.stderr,
        )
        return {}, []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        logger.warning("wl show --children invalid JSON target=%s", work_item_id)
        return {}, []
    if not isinstance(data, dict) or data.get("success") is False:
        logger.warning("wl show --children returned error target=%s", work_item_id)
        return {}, []
    work_item = data.get("workItem") or {}
    children = _flatten_children(data.get("children"))
    return work_item, children


def derive_effort_risk_payload(
    work_item: dict,
    children: list[dict] | None,
    target_id: str | None = None,
) -> dict | None:
    """Derive an effort-and-risk orchestrator payload from a work item + children.

    Child work items that carry a stored ``effort`` t-shirt label contribute a
    non-zero WBS row (hours derived from the effort-and-risk thresholds); child
    and item ``risk`` labels contribute probability/impact pairs.

    Returns ``None`` when there are **no real effort inputs** (no child carries
    an effort label). Callers MUST treat ``None`` as *unknown* — fall back to
    full planning and leave the work item's ``effort``/``risk`` untouched —
    rather than posting the zeroed placeholder that made every autoplan run
    report ``Extra Small``/``Low`` (SA-0MW0LPXXY0002CQ0).
    """
    flat_children = _flatten_children(children)
    items: list[dict] = []
    risk_children: list[dict] = []

    for child in flat_children:
        label = normalise_effort_label(child.get("effort"))
        hours = _EFFORT_LABEL_TO_HOURS.get(label)
        if hours is not None:
            items.append({
                "id": child.get("id", ""),
                "title": child.get("title", ""),
                "o": round(hours * 0.75, 2),
                "m": round(hours, 2),
                "p": round(hours * 1.5, 2),
            })
        risk_label = (child.get("risk") or "").strip()
        pi = _RISK_LABEL_TO_PI.get(risk_label)
        if pi is not None:
            risk_children.append({
                "id": child.get("id", ""),
                "title": child.get("title", ""),
                "probability": pi[0],
                "impact": pi[1],
            })

    if not items:
        return None

    assumptions = ["Effort derived from the work item's child t-shirt estimates"]
    item_risk_label = (work_item.get("risk") or "").strip()
    parent_pi = _RISK_LABEL_TO_PI.get(item_risk_label)
    if parent_pi is None:
        parent_pi = _DEFAULT_UNKNOWN_RISK_PI
        if not risk_children:
            assumptions.append(
                "Risk defaulted to Medium: no risk estimate on the item "
                "or its children"
            )

    return {
        "issue_id": target_id or work_item.get("id", ""),
        "items": items,
        "parent": {"probability": parent_pi[0], "impact": parent_pi[1]},
        "children": risk_children,
        "certainty": 100,
        "assumptions": assumptions,
        "unknowns": [],
    }


def _resolve_orchestrate_script(module_file: Path | None = None) -> Path | None:
    """Locate the effort-and-risk orchestrator across installed/source layouts.

    Two layouts must resolve (WL-0MXPDWR3A0043QAH):

    * **Source repo**: ``<repo>/skill/plan/plan_helpers.py`` with the
      orchestrator at ``<repo>/skill/effort-and-risk/scripts/…`` — the
      historical ``parents[2]/skill/…`` candidate.
    * **Installed skills**: ``~/.pi/agent/skills/plan/plan_helpers.py`` with
      the orchestrator at ``~/.pi/agent/skills/effort-and-risk/scripts/…``
      (plural ``skills/``) — the sibling ``parents[1]/effort-and-risk/…``
      candidate. The historical single candidate only resolved in the source
      layout, so the orchestrator never ran from the installed location.

    Returns the first candidate that exists, or ``None`` when neither
    resolves (callers must degrade gracefully, never crash).
    """
    module_path = Path(module_file) if module_file is not None else Path(__file__).resolve()
    parents = module_path.parents
    candidates: list[Path] = []
    if len(parents) >= 3:
        candidates.append(
            parents[2] / "skill" / "effort-and-risk" / "scripts" / "orchestrate_estimate.py"
        )
    if len(parents) >= 2:
        candidates.append(
            parents[1] / "effort-and-risk" / "scripts" / "orchestrate_estimate.py"
        )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _stored_effort_risk_estimate(work_item: dict) -> dict | None:
    """Synthesise an orchestrator-shaped result from the item's own stored labels.

    A childless leaf item carries no child t-shirt inputs, so
    ``derive_effort_risk_payload`` returns ``None`` — yet the item itself may
    already carry valid stored ``effort``/``risk`` labels (written by the
    effort-and-risk skill or the plan skill's documented step-8 manual
    override). Those labels are a valid estimate and satisfy the step-8.1
    guard (WL-0MXPDWR3A0043QAH). BOTH labels are required; anything missing
    or outside the known vocabulary returns ``None`` so the unknown/fallback
    behaviour is preserved (SA-0MW0LPXXY0002CQ0 — never a zeroed estimate).

    The risk score follows the orchestrator's probability×impact product and
    lands in the same ``level_from_score`` bands as ``_RISK_LABEL_TO_PI``
    (Low <= 5, Medium <= 12, High <= 19, Critical > 19).
    """
    tshirt = normalise_effort_label(work_item.get("effort"))
    if tshirt not in _KNOWN_EFFORT_LABELS:
        return None
    risk_label = (work_item.get("risk") or "").strip()
    pi = _RISK_LABEL_TO_PI.get(risk_label)
    if pi is None:
        return None
    return {
        "effort": {"tshirt": tshirt},
        "risk": {"level": risk_label, "score": round(pi[0] * pi[1])},
    }


def run_effort_and_risk(
    target_id: str,
    runner: Callable[..., Any] | None = None,
) -> dict | None:
    """Run the effort-and-risk orchestration skill for a work item.

    The payload is **derived from the work item and its children** (see
    ``derive_effort_risk_payload``); the historical hard-coded zero payload is
    gone. When no real child effort inputs exist, the item's OWN stored
    ``effort``/``risk`` labels are used instead (a leaf item planned directly,
    with estimates written via the documented step-8 override); only when
    neither exists is the result ``None`` — no zeroed estimate is written and
    the caller falls back to full planning (SA-0MW0LPXXY0002CQ0).

    When ``runner`` is provided, the payload is appended as a trailing CLI
    argument (the convention used by FakeRunner in tests). When
    ``runner`` is None, the payload is supplied via stdin (production use).

    Returns None on failure (non-zero exit, invalid JSON, or error key in
    result), when no real inputs exist, or when the orchestrator script
    cannot be resolved in either layout.
    """
    work_item, children = _wl_show_with_children(target_id, runner=runner)
    payload_dict = derive_effort_risk_payload(work_item, children, target_id=target_id)
    if payload_dict is None:
        stored = _stored_effort_risk_estimate(work_item)
        if stored is not None:
            logger.info(
                "plan_helpers.effort_risk.stored_labels target=%s tshirt=%s risk=%s — "
                "leaf item with stored estimates; orchestrator skipped",
                target_id,
                stored["effort"]["tshirt"],
                stored["risk"]["level"],
            )
            return stored
        logger.info(
            "plan_helpers.effort_risk.no_inputs target=%s — unknown, skipping "
            "orchestrator (full planning fallback)",
            target_id,
        )
        return None

    orchestrate_script = _resolve_orchestrate_script()
    if orchestrate_script is None:
        logger.warning(
            "plan_helpers.effort_risk.script_not_found target=%s — "
            "orchestrate_estimate.py not resolvable from the source or "
            "installed skill layouts",
            target_id,
        )
        return None
    payload = json.dumps(payload_dict)

    cmd = ["python3", str(orchestrate_script)]
    logger.info("plan_helpers.effort_risk.start target=%s", target_id)

    try:
        proc = _execute_subprocess(cmd, input_data=payload, runner=runner)
    except OSError as exc:
        logger.warning("plan_helpers.effort_risk.os_error target=%s exc=%s", target_id, exc)
        return None

    if proc.returncode != 0:
        logger.warning(
            "plan_helpers.effort_risk.failed target=%s rc=%s stderr=%s",
            target_id, proc.returncode, proc.stderr[:500],
        )
        return None

    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        logger.warning("plan_helpers.effort_risk.parse_error target=%s exc=%s", target_id, exc)
        return None

    if not isinstance(result, dict):
        logger.warning("plan_helpers.effort_risk.unexpected_type target=%s type=%s", target_id, type(result).__name__)
        return None

    if "error" in result:
        logger.warning("plan_helpers.effort_risk.error target=%s error=%s", target_id, result["error"][:200])
        return None

    logger.info(
        "plan_helpers.effort_risk.complete target=%s tshirt=%s risk=%s",
        target_id,
        result.get("effort", {}).get("tshirt", "unknown"),
        result.get("risk", {}).get("level", "unknown"),
    )
    return result


# ---------------------------------------------------------------------------
# Auto-plan decision comment posting (idempotent)
# ---------------------------------------------------------------------------


def append_autoplan_decision_comment(
    work_item_id: str,
    tshirt: str,
    risk_level: str,
    risk_score: float,
    do_plan: bool,
    author: str = "auto-plan",
    runner: Callable[..., Any] | None = None,
) -> None:
    """Post (or skip posting) an auto-plan decision comment, idempotently.

    Builds a deterministic hash marker from the decision values. If a comment
    with the same hash already exists, no new comment is posted.

    When ``runner`` is provided, uses it for all subprocess calls (test
    compatibility). When ``runner`` is None, uses direct subprocess calls
    (production/CLI use).
    """
    marker_key = f"autoplan-decision:{tshirt}:{risk_level}:{risk_score}"
    marker_hash = hashlib.sha256(marker_key.encode("utf-8")).hexdigest()[:16]
    marker = f"autoplan-decision-hash:{marker_hash}"

    # Check for existing comment with this marker
    comment_list = _wl_comment_list(work_item_id, runner=runner)
    for existing in comment_list:
        if marker in (existing.get("comment") or ""):
            logger.debug(
                "plan_helpers.comment_exists target=%s marker=%s",
                work_item_id, marker,
            )
            return

    decision = (
        "run /plan (effort or risk above threshold)"
        if do_plan
        else "proceed to implement (effort and risk below threshold)"
    )
    comment_parts = [
        "# Auto-Plan Decision",
        marker,
        "",
        f"Effort: {tshirt}",
        f"Risk: {risk_level} (score: {risk_score})",
        f"Decision: {decision}",
    ]
    comment = "\n".join(comment_parts)
    _wl_comment_add(work_item_id, comment, author=author, runner=runner)


# ---------------------------------------------------------------------------
# Top-level decision orchestrator
# ---------------------------------------------------------------------------


def make_autoplan_decision(
    target_id: str,
    config: dict,
    effort_skip: frozenset[str] | None = None,
    risk_skip: frozenset[str] | None = None,
    precomputed_item: dict | None = None,
    precomputed_comments: list[dict] | None = None,
    runner: Callable[..., Any] | None = None,
) -> tuple[bool, str, dict | None]:
    """Make an autoplan decision for a work item.

    Returns (do_plan, updated_stage, effort_risk):
    - do_plan: True if /plan should be invoked, False to skip
    - updated_stage: the effective stage after autoplan
        ("intake_complete" if skipping, "plan_complete" if planning)
    - effort_risk: dict with "effort" (tshirt) and "risk" (level) keys,
        or None if effort/risk could not be determined

    When the work item cannot be fetched (``wl show`` fails or the id is not
    found), returns ``(True, "error", {"error": <message>})`` WITHOUT invoking
    the effort-and-risk orchestration — the helper never writes to a work item
    it could not read (a failed fetch must not overwrite genuine effort/risk
    with the zeroed autoplan placeholder).

    When ``precomputed_item`` and ``precomputed_comments`` are provided, the
    function uses those instead of fetching the work item from the worklog.
    This allows callers to supply already-fetched data and avoid
    redundant wl calls. An empty ``precomputed_item`` (``{}``) is treated as a
    failed fetch and returns the error result above.

    When ``runner`` is provided, uses it for all subprocess calls (enables
    test injection via FakeRunner). When ``runner`` is None, uses
    direct subprocess calls (production/CLI use).
    """
    effort_skip = effort_skip or DEFAULT_AUTOPLAN_EFFORT_SKIP
    risk_skip = risk_skip or DEFAULT_AUTOPLAN_RISK_SKIP
    effort_risk: dict | None = None

    # Fetch work item data if not precomputed
    if precomputed_item is not None:
        item = precomputed_item
        comments = precomputed_comments or []
    else:
        item = _wl_show(target_id, runner=runner)
        comments = _wl_comment_list(target_id, runner=runner)

    # Fail fast when the work item could not be fetched: an empty item means
    # ``wl show`` failed or the id was not found. Proceeding here would invoke
    # run_effort_and_risk() with a zeroed placeholder payload that OVERWRITES
    # the real item's effort/risk fields and posts a bogus comment (the item
    # is found by prefix-resolved worklog in the orchestration, which succeeds
    # even when this lookup failed). Never write to an item we could not read.
    if not item:
        logger.error(
            "plan_helpers.fetch_failed target=%s — refusing to run effort-and-risk",
            target_id,
        )
        return True, "error", {
            "error": (
                f"could not fetch work item {target_id}: "
                "wl show failed or item not found; no changes were made"
            ),
        }

    # Idempotence check: skip re-computation if already computed
    if is_effort_risk_computed(item, comments):
        effort = normalise_effort_label(item.get("effort"))
        risk = (item.get("risk") or "").strip()
        effort_risk = {"effort": effort, "risk": risk}
        do_plan = not (effort in effort_skip and risk in risk_skip)

        if do_plan:
            stage = item.get("stage", "unknown")
            if stage == "plan_complete":
                return False, "plan_complete", effort_risk
            return True, "plan_complete", effort_risk

        return False, "intake_complete", effort_risk

    # Run effort-and-risk skill
    do_plan: bool = True
    er_result = run_effort_and_risk(target_id, runner=runner)

    if er_result is None:
        # Unknown: no real estimator inputs (or the estimator failed). Never
        # write effort/risk and never post a zeroed decision comment — that is
        # exactly the behaviour that silently skipped planning for epics
        # (SA-0MW0LPXXY0002CQ0). Fall back to full planning and leave the
        # existing fields untouched; with no ``autoplan-decision-hash`` marker,
        # a later run can still compute a genuine estimate.
        existing_effort = normalise_effort_label(item.get("effort"))
        existing_risk = (item.get("risk") or "").strip()
        logger.info(
            "plan_helpers.effort_risk_unknown_defaults_to_plan target=%s "
            "effort=%r risk=%r",
            target_id, existing_effort, existing_risk,
        )
        return True, "plan_complete", {"effort": existing_effort, "risk": existing_risk}

    tshirt = normalise_effort_label(er_result.get("effort", {}).get("tshirt", ""))
    risk_level = er_result.get("risk", {}).get("level", "")
    risk_score = er_result.get("risk", {}).get("score", 0)
    do_plan = not (tshirt in effort_skip and risk_level in risk_skip)
    logger.info(
        "plan_helpers.autoplan.result target=%s tshirt=%s risk=%s do_plan=%s",
        target_id, tshirt, risk_level, do_plan,
    )

    effort_risk = {"effort": tshirt, "risk": risk_level}

    # Post the decision comment idempotently
    append_autoplan_decision_comment(target_id, tshirt, risk_level, risk_score, do_plan, runner=runner)

    if do_plan:
        return True, "plan_complete", effort_risk

    logger.info("plan_helpers.autoplan.skip_plan target=%s", target_id)
    return False, "intake_complete", effort_risk


# ---------------------------------------------------------------------------
# Work item fetch via subprocess
# ---------------------------------------------------------------------------


def _wl_show(
    work_item_id: str,
    runner: Callable[..., Any] | None = None,
) -> dict:
    """Call ``wl show <id> --json`` and return the workItem dict.

    Returns an empty dict on failure (callers must treat an empty result as
    "could not read the item" and fail fast rather than write to it).
    """
    cmd = ["wl", "show", work_item_id, "--json"]
    cmd[1:1] = resolve_worklog_flags(cmd)
    proc = _execute_subprocess(cmd, runner=runner)
    if proc.returncode != 0:
        logger.warning("wl show failed target=%s stderr=%s", work_item_id, proc.stderr)
        return {}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        logger.warning("wl show invalid JSON target=%s", work_item_id)
        return {}
    if isinstance(data, dict) and data.get("success") is False:
        logger.warning("wl show returned error target=%s", work_item_id)
        return {}
    return data.get("workItem", {}) if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# CLI entry points
# ---------------------------------------------------------------------------


def plan_if_needed(
    target_id: str,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """CLI entry point for ``plan-if-needed``.

    Returns a JSON-serializable dict with keys:
      - target_id
      - decision ("skip" | "plan" | "error")
      - effort (t-shirt size, e.g. "Small"; empty when not determinable)
      - risk (risk level, e.g. "Low"; empty when not determinable)
      - error (present only when the work item could not be fetched)

    ``effort``/``risk`` report the work item's actual values (never the stage
    or the boolean decision). When the fetch fails, ``decision`` is
    "error" and no write was made to the work item.
    """
    do_plan, stage, effort_risk = make_autoplan_decision(
        target_id, config={}, runner=runner
    )
    if stage == "error" or (effort_risk and "error" in effort_risk):
        return {
            "target_id": target_id,
            "decision": "error",
            "effort": "",
            "risk": "",
            "error": (effort_risk or {}).get(
                "error", f"could not fetch work item {target_id}"
            ),
        }
    return {
        "target_id": target_id,
        "decision": "plan" if do_plan else "skip",
        "effort": (effort_risk or {}).get("effort", ""),
        "risk": (effort_risk or {}).get("risk", ""),
    }


def check_code_root_declaration(
    target_id: str,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Validate a work item's ``## Code Root`` declaration (the plan gate).

    Runs before the item is marked ``plan_complete``: the delivery repository
    intake declared must still exist and be a git working-tree root. An unusable
    declaration is reported as ``open_question`` — a named rejection the planner
    turns into an Open Question, never a silent drop. An item that declares no
    checkout (the in-repo case) proceeds with nothing to validate.

    Extraction and validation are delegated to the shared modules; this module
    holds no parser of its own (WL-0MXN5KT25005APPB AC3).

    Returns a JSON-serializable dict with keys ``success``, ``target_id`` and
    the validation verdict (``declared``, ``valid``, ``action``, ``code_root``,
    ``reason``, ``error``). ``success`` is False only when the item could not be
    read — an unreadable item is never reported as a passing gate.
    """
    item = _wl_show(target_id, runner=runner)
    if not item:
        return {
            "success": False,
            "target_id": target_id,
            "action": "error",
            "error": f"could not read work item {target_id}",
        }
    verdict = validate_code_root_declaration(str(item.get("description") or ""))
    return {"success": True, "target_id": target_id, **verdict}


def carry_code_root_declaration(
    target_id: str,
    rewritten: str,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Carry the ``## Code Root`` declaration into a rewritten description.

    A plan rewrite that drops the section would leave a cross-repo item
    undispatchable, so the declaration is restored (``carried_forward``) and the
    result written back. A rewrite that declares a *different* checkout is a
    decision, not a merge: it is reported as ``conflict`` and the stored
    description is left untouched for the planner to raise as an Open Question.

    Returns a JSON-serializable dict with ``success``, ``target_id`` and the
    carry-forward result (``changed``, ``action``, ``declared``,
    ``other_declared``, ``description``).
    """
    item = _wl_show(target_id, runner=runner)
    if not item:
        return {
            "success": False,
            "target_id": target_id,
            "action": "error",
            "error": f"could not read work item {target_id}",
        }
    result = carry_forward_code_root_declaration(
        str(item.get("description") or ""), rewritten
    )
    if result["changed"]:
        cmd = ["wl", "update", target_id, "-d", result["description"], "--json"]
        cmd[1:1] = resolve_worklog_flags(cmd)
        proc = _execute_subprocess(cmd, runner=runner)
        if proc.returncode != 0:
            return {
                **result,
                "success": False,
                "target_id": target_id,
                "action": "error",
                "error": f"wl update failed: {(proc.stderr or '').strip()}",
            }
    return {"success": True, "target_id": target_id, **result}


def _wl_reclaim(
    work_item_id: str,
    runner: Callable[..., Any] | None = None,
) -> dict | None:
    """Idempotent re-claim before approval-gate evaluation (SA-0MTFTFUIH000UWM9).

    Ensures the item is ``in_progress`` before any plan mutations. When the
    item is already ``in_progress`` this is a no-op (via ``wl show``); when
    ``open`` (e.g. a prior run released for approval and resumed in-session),
    it re-claims via ``wl update --status in_progress``. Best-effort — a
    failed show/update is logged and the gate proceeds; callers that require
    a hard claim should use ``StatusLifecycle.require_claimed`` instead.
    """
    try:
        from shared.status_lifecycle import StatusLifecycle

        # Plan helpers' runners use the FakeRunner convention (payload as trailing
        # arg / cmd list), while StatusLifecycle helpers expect the shared
        # Runner signature — adapt with a shim when a runner is supplied.
        if runner is not None:
            def _shim(cmd: list[str]):
                return _execute_subprocess(cmd, runner=runner)
            return StatusLifecycle.ensure_claimed(work_item_id, runner=_shim)
        return StatusLifecycle.ensure_claimed(work_item_id)
    except Exception as exc:  # noqa: BLE001  # best-effort reclaim
        logger.debug("plan_helpers.reclaim_best_effort target=%s exc=%s", work_item_id, exc)
        return None


def plan_approval_gate(
    target_id: str,
    runner: Callable[..., Any] | None = None,
    *,
    reclaim_if_open: bool = False,
) -> dict[str, Any]:
    """CLI helper for the plan skill's step-4 approval gate.

    Fetches the work item (via ``wl show`` or the provided runner) and
    returns a JSON-serializable dict with keys:
      - target_id
      - request_approval (bool): whether the plan skill should ask the user
        to approve the proposed feature plan
      - reason (str): human-readable explanation of the gate decision
        (empty when approval is not needed)

    When ``reclaim_if_open`` is True (SA-0MTFTFUIH000UWM9), the gate first
    ensures the item is ``in_progress`` via an idempotent re-claim so a
    resumed approval run never mutates while ``open`` (the 2026-08-30 gap
    that caused duplicate dispatch of AH-0MTFPDKDU006QUDC).
    """
    if reclaim_if_open:
        _wl_reclaim(target_id, runner=runner)
    item = _wl_show(target_id, runner=runner)
    request_approval, reason = should_request_plan_approval(item)
    return {
        "target_id": target_id,
        "request_approval": request_approval,
        "reason": reason,
    }


def check_effort_risk(target_id: str) -> dict[str, Any]:
    """CLI entry point for ``check-effort-risk``.

    Returns the effort/risk estimate for the item: either derived from its
    children via the orchestrator, or — for a childless leaf item — the
    item's own stored ``effort``/``risk`` labels. Does NOT make a plan
    decision.

    Returns a JSON-serializable dict with the effort/risk values,
    or an error dict when no estimate exists.
    """
    result = run_effort_and_risk(target_id)
    if result is None:
        return {"target_id": target_id, "error": "effort-and-risk script failed"}
    effort = result.get("effort", {})
    risk = result.get("risk", {})
    return {
        "target_id": target_id,
        "effort": {"tshirt": effort.get("tshirt", "")},
        "risk": {"level": risk.get("level", ""), "score": risk.get("score", 0)},
    }


def main() -> None:
    """CLI entry point with argparse subcommands."""
    parser = argparse.ArgumentParser(
        description="Shared autoplan decision module",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # plan-if-needed subcommand
    plan_parser = subparsers.add_parser(
        "plan-if-needed",
        help="Check if a work item needs planning based on effort/risk thresholds",
    )
    plan_parser.add_argument("target_id", help="Work item ID to check")

    # check-effort-risk subcommand
    check_parser = subparsers.add_parser(
        "check-effort-risk",
        help="Run effort-and-risk skill for a work item and return the result",
    )
    check_parser.add_argument("target_id", help="Work item ID to check")

    # plan-approval-gate subcommand
    gate_parser = subparsers.add_parser(
        "plan-approval-gate",
        help="Check whether the plan skill should ask the user to approve the feature plan",
    )
    gate_parser.add_argument("target_id", help="Work item ID to check")
    gate_parser.add_argument(
        "--reclaim-if-open",
        action="store_true",
        default=False,
        help="Idempotently re-claim in_progress before evaluating (SA-0MTFTFUIH000UWM9)",
    )

    # code-root subcommand — the pre-plan_complete declaration gate
    # (WL-0MXN5KT25005APPB)
    code_root_parser = subparsers.add_parser(
        "code-root",
        help=(
            "Validate the work item's ## Code Root declaration before marking "
            "it plan_complete"
        ),
    )
    code_root_parser.add_argument("target_id", help="Work item ID to check")

    # carry-code-root subcommand — keep the declaration across a rewrite
    carry_parser = subparsers.add_parser(
        "carry-code-root",
        help=(
            "Carry the work item's ## Code Root declaration into a rewritten "
            "description"
        ),
    )
    carry_parser.add_argument("target_id", help="Work item ID to update")
    carry_parser.add_argument(
        "--description-file",
        "-d",
        required=True,
        help="Path to the rewritten description",
    )

    args = parser.parse_args()

    if args.command == "plan-if-needed":
        result = plan_if_needed(args.target_id)
        print(json.dumps(result, indent=2))
    elif args.command == "check-effort-risk":
        result = check_effort_risk(args.target_id)
        print(json.dumps(result, indent=2))
    elif args.command == "plan-approval-gate":
        result = plan_approval_gate(args.target_id, reclaim_if_open=args.reclaim_if_open)
        print(json.dumps(result, indent=2))
    elif args.command == "code-root":
        result = check_code_root_declaration(args.target_id)
        print(json.dumps(result, indent=2))
    elif args.command == "carry-code-root":
        rewritten = Path(args.description_file).read_text(encoding="utf-8")
        result = carry_code_root_declaration(args.target_id, rewritten)
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
