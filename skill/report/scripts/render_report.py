#!/usr/bin/env python3
"""
render_report.py — Canonical end-of-session report renderer.

Produces a standardized, scannable markdown report at the end of a skill
session.  The report is produced by calling the public functions defined
below; the CLI entry-point (``--json`` mode) reads ``wl show <id> --json``
output when invoked directly.

Usage
-----
    # As a library (preferred):
    from render_report import render_report, render_report_from_workitem
    report = render_report(
        skill_name="implement",
        work_item_id="SA-0MSJ082OY003IQ8S",
        title="Standardize skill session end-of-session reporting",
        headline="Implemented the report helper and wired it into all skills.",
        acceptance_criteria=[
            ("1", "Report helper exists", "file present", "met"),
            ("2", "All skills wired", "grep verified", "met"),
        ],
        metadata={
            "Type": "🔷 feature",
            "Priority": "⭐ high",
            "Status": "🔄 in-progress",
            "Stage": "🛠️ in_progress",
            "Risk": "⚠️ medium",
            "Effort": "🐕 M",
            "Children": "👥 4",
            "Audit": "✅ passed",
        },
        producer_actions="Review the wiring grep output.",
        notes="Icons sourced from ContextHub.",
        next_action="ship",
        use_cases=[
            "As a producer, I want to see use cases at a glance.",
            "As an agent, I want a documented way to pass use cases.",
        ],
    )
    print(report)

    # CLI mode: read a work-item JSON blob from stdin or a file, render
    # a minimal report from the work-item fields.
    $ echo '{"id":"SA-0XXX","title":"Foo"}' | python3 render_report.py --json

ContextHub Icon Mappings
-------------------------
Icon values are sourced from the ContextHub canonical set
(../ContextHub/src/icons.ts + docs/icons-design.md).  See the
``render_metadata()`` function for the mapping table.

Public API
----------
"""

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

# Ensure ``skill/`` is on sys.path so shared modules are importable
# regardless of whether this script is run from cwd, worktree, or as module.
_SKILLS_ROOT = Path(__file__).resolve().parents[2]
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

try:
    from shared.status_lifecycle import (
        worklog_dir_flag,  # type: ignore[import-not-found]
    )
except ImportError:
    def worklog_dir_flag(*_a, **_kw):  # type: ignore[no-redef]
        return []

try:
    from shared.claim_release import (
        release_session_claim,  # type: ignore[import-not-found]
    )
except ImportError:
    def release_session_claim(*_a, **_kw):  # type: ignore[no-redef]
        return {"released": False, "reason": "unavailable"}

try:
    # Table-first AC reader with the documented prose fallback
    # (SA-0MWY743AP002657H). Used by the advisory work-item AC section.
    from shared.tree_coverage import (
        fetch_acceptance_criteria,  # type: ignore[import-not-found]
    )
except ImportError:
    def fetch_acceptance_criteria(*_a, **_kw):  # type: ignore[no-redef]
        return []

try:
    from shared.herdr_pane import (
        derive_status,  # type: ignore[import-not-found]
        icons_enabled,  # type: ignore[import-not-found]
        update_pane_title,  # type: ignore[import-not-found]
    )
    from shared.herdr_pane import (
        normalise_producer_actions as _shared_normalise_producer_actions,
    )
except ImportError:
    def derive_status(*_a, **_kw):  # type: ignore[no-redef]
        return "done"

    def icons_enabled(*_a, **_kw):  # type: ignore[no-redef]
        return True

    def update_pane_title(*_a, **_kw):  # type: ignore[no-redef]
        return {"updated": False}

    def _shared_normalise_producer_actions(value, default="None needed"):
        # type: ignore[no-redef]
        return default if not value or not str(value).strip() else str(value)

# ─── ANSI colour helpers ─────────────────────────────────────────────────

# Terminal colour codes — emitted only into a colour-capable sink so that
# plain-text sinks (pipes, files, redirected output, TERM=dumb) receive no
# escape bytes at all (AC3, SA-0MVYEZ3V3004AQXN).
_ANSI_GREEN = "\033[32m"  # green foreground
_ANSI_RED = "\033[31m"    # red foreground
_ANSI_RESET = "\033[0m"   # reset all attributes


def colour_enabled(env: Mapping | None = None, stream=None) -> bool:
    """Whether ANSI colour should be emitted into *stream*.

    Colour is best-effort: escape sequences must never leak into a sink that
    cannot render them, because raw ``\033[32m`` bytes read as garbled text
    there. No explicit override is honoured here — that is the caller's
    ``colour=`` argument (highest precedence). Precedence, highest first:

    1. ``NO_COLOR`` (any non-empty value) — the
       `no-color.org <https://no-color.org>`_ opt-out always wins, even over
       an explicit ``FORCE_COLOR``.
    2. ``FORCE_COLOR`` — a truthy value (``"0"``/``"false"``/``"no"``/
       empty are not) opts a non-TTY sink into colour, for tests and CI.
    3. ``TERM=dumb`` — no colour.
    4. ``stream.isatty()`` — colour only when the sink is a terminal.

    Parameters
    ----------
    env : Mapping or None
        Environment mapping; defaults to ``os.environ``.
    stream : file-like or None
        Target stream; defaults to ``sys.stdout``.
    """
    env_map = os.environ if env is None else env

    if str(env_map.get("NO_COLOR", "")).strip():
        return False

    force = str(env_map.get("FORCE_COLOR", "")).strip().lower()
    if force and force not in ("0", "false", "no", "off"):
        return True

    if str(env_map.get("TERM", "")).strip().lower() == "dumb":
        return False

    target = sys.stdout if stream is None else stream
    try:
        return bool(target.isatty())
    except Exception:  # noqa: BLE001 - an exotic sink must not break a report
        return False


def _green(text: str, enabled: bool | None = None) -> str:
    """Wrap *text* in green ANSI escape codes when colour is enabled."""
    if enabled is None:
        enabled = colour_enabled()
    return f"{_ANSI_GREEN}{text}{_ANSI_RESET}" if enabled else text


def _red(text: str, enabled: bool | None = None) -> str:
    """Wrap *text* in red ANSI escape codes when colour is enabled."""
    if enabled is None:
        enabled = colour_enabled()
    return f"{_ANSI_RED}{text}{_ANSI_RESET}" if enabled else text


# ─── Icon mappings (sourced from ContextHub) ───────────────────────────

# See: ../ContextHub/src/icons.ts
PRIORITY_ICONS = {
    "critical": "\U0001F6A8",   # 🚨
    "high":     "\U00002B50",    # ⭐
    "medium":   "\U0001F4CB",   # 📋
    "low":      "\U0001F422",   # 🐢
}
PRIORITY_FALLBACK = {
    "critical": "[CRIT]",
    "high":     "[HIGH]",
    "medium":   "[MED]",
    "low":      "[LOW]",
}

STATUS_ICONS = {
    "open":          "\U0001F513",   # 🔓
    "in-progress":   "\U0001F504",   # 🔄
    "completed":     "\u2714\ufe0f",  # ✔️
    "blocked":       "\u26d4",       # ⛔
    "deleted":       "\U0001f5d1\ufe0f",  # 🗑️
    "input_needed":  "\U0001f4ac",   # 💬
}
STATUS_FALLBACK = {
    "open":          "[OPEN]",
    "in-progress":   "[INPR]",
    "completed":     "[DONE]",
    "blocked":       "[BLKD]",
    "deleted":       "[DEL]",
    "input_needed":  "[HELP]",
}

STAGE_ICONS = {
    "idea":            "\U0001f4a1",          # 💡
    "intake_complete": "\U0001f4e5",          # 📥
    "plan_complete":   "\U0001f4cb",          # 📋
    "in_progress":     "\U0001f6e0\ufe0f",    # 🛠️
    "in_review":       "\U0001f50d",          # 🔍
    "done":            "\U0001f3c1",          # 🏁
}
STAGE_FALLBACK = {
    "idea":            "[IDEA]",
    "intake_complete": "[INTAKE]",
    "plan_complete":   "[PLAN]",
    "in_progress":     "[PROG]",
    "in_review":       "[REVIEW]",
    "done":            "[DONE]",
}

RISK_ICONS = {
    "low":    "\U0001f331",  # 🌱
    "medium": "\u26a0\ufe0f", # ⚠️
    "high":   "\U0001f525",  # 🔥
    "severe": "\U0001f6a8",  # 🚨
}
RISK_FALLBACK = {
    "low":    "[LOW]",
    "medium": "[MED]",
    "high":   "[HIGH]",
    "severe": "[SEV]",
}

EFFORT_ICONS = {
    "xs":        "\U0001f41c",  # 🐜
    "s":         "\U0001f407",  # 🐇
    "m":         "\U0001f415",  # 🐕
    "l":         "\U0001f418",  # 🐘
    "xl":        "\U0001f40b",  # 🐋
    "extra small": "\U0001f41c",
    "small":       "\U0001f407",
    "medium":      "\U0001f415",
    "large":       "\U0001f418",
    "extra large": "\U0001f40b",
    "xlarge":      "\U0001f40b",
}
EFFORT_FALLBACK = {
    "xs":        "[XS]",
    "s":         "[S]",
    "m":         "[M]",
    "l":         "[L]",
    "xl":        "[XL]",
    "extra small": "[XS]",
    "small":       "[S]",
    "medium":      "[M]",
    "large":       "[L]",
    "extra large": "[XL]",
    "xlarge":      "[XL]",
}

AUDIT_ICONS = {
    "yes":     "\u2705",   # ✅
    "no":      "\u274c",   # ❌
    "unknown": "\u2754",   # ❔
}
AUDIT_FALLBACK = {
    "yes":     "[YES]",
    "no":      "[NO]",
    "unknown": "[UNKN]",
}

# ─── Icon lookup helpers ───────────────────────────────────────────────

def _icon(lookup_table, fallback_table, key, default_emoji=""):
    """Return (emoji, label) for a given key."""
    k = (key or "").lower().strip()
    icon = lookup_table.get(k, default_emoji)
    if icon:
        return icon, k
    return default_emoji, k or ""


def _fallback(lookup_table, key, default="[?]", label=""):
    """Return the bracketed-text fallback."""
    k = (key or "").lower().strip()
    return lookup_table.get(k, default), k or label or default


# ─── Metadata rendering ────────────────────────────────────────────────

#: First line of a legacy ``workItem.audit.text`` that states the verdict.
_READY_TO_CLOSE_RE = re.compile(
    r"^\s*Ready to close:\s*(yes|no)\b", re.IGNORECASE,
)
#: Legacy ``workItem.audit.status`` values that imply a passing verdict.
_LEGACY_PASS_STATUSES = {"complete", "completed", "passed", "pass"}
#: Legacy ``workItem.audit.status`` values that imply a failing verdict.
_LEGACY_FAIL_STATUSES = {"failed", "fail"}


def _coerce_bool(value) -> bool:
    """Coerce a ``readyToClose`` value to a bool (tolerates string forms)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1"}
    if isinstance(value, (int, float)):
        return value != 0
    return bool(value)


def _legacy_audit_verdict(audit: Mapping) -> str | None:
    """Derive a verdict from the legacy ``workItem.audit`` mirror.

    The explicit ``Ready to close: Yes|No`` line in ``audit.text`` (when
    present) is authoritative; otherwise a ``status`` of ``Complete``
    (or similar) is treated as a pass. Returns ``None`` when undecidable.
    """
    text = audit.get("text")
    if isinstance(text, str):
        stripped = text.strip()
        if stripped:
            first_line = stripped.splitlines()[0]
            match = _READY_TO_CLOSE_RE.match(first_line)
            if match:
                return "yes" if match.group(1).lower() == "yes" else "no"
    status = audit.get("status")
    if isinstance(status, str):
        normalised = status.strip().lower()
        if normalised in _LEGACY_PASS_STATUSES:
            return "yes"
        if normalised in _LEGACY_FAIL_STATUSES:
            return "no"
    return None


def _audit_verdict(work_item: dict, audit_result: Mapping | None) -> str:
    """Normalise the audit verdict to ``yes`` / ``no`` / ``unknown``.

    Precedence:
      1. the structured top-level ``auditResult.readyToClose`` (authoritative);
      2. a legacy boolean ``workItem.auditResult`` (simple dict callers);
      3. the legacy ``workItem.audit`` mirror (``status`` / ``Ready to close:``
         line);
      4. ``unknown`` (rendered as ``not run``).
    """
    if isinstance(audit_result, Mapping) and "readyToClose" in audit_result:
        return "yes" if _coerce_bool(audit_result.get("readyToClose")) else "no"
    legacy_boolean = work_item.get("auditResult")
    if isinstance(legacy_boolean, bool):
        return "yes" if legacy_boolean else "no"
    audit = work_item.get("audit")
    if isinstance(audit, Mapping):
        verdict = _legacy_audit_verdict(audit)
        if verdict is not None:
            return verdict
    return "unknown"


def render_metadata(
    work_item: dict,
    children: list | None = None,
    audit_result: Mapping | None = None,
) -> dict:
    """Populate the Meta-Data block from a ``wl show --json`` dict.

    Args:
        work_item: The ``workItem`` object from the ``wl show --json`` payload.
        children: The payload's ``children`` array (for the child count).
        audit_result: The payload's **top-level** ``auditResult`` object
            (``readyToClose``); ``None`` when absent or unaudited. Legacy
            callers that pass only *work_item* keep working via the
            ``workItem.auditResult`` / ``workItem.audit`` fallbacks.

    Returns a dict keyed by field name with ``<icon> <value>`` strings.
    """
    metadata = {}

    # Type
    issue_type = work_item.get("issueType", "task")
    type_icon = "\U0001f537"  # 🔷 blue diamond (generic)
    metadata["Type"] = f"{type_icon} {issue_type}"

    # Priority
    p_icon, p_label = _icon(PRIORITY_ICONS, PRIORITY_FALLBACK,
                             work_item.get("priority"))
    metadata["Priority"] = f"{p_icon} {p_label}"

    # Status
    s_icon, s_label = _icon(STATUS_ICONS, STATUS_FALLBACK,
                             work_item.get("status"))
    metadata["Status"] = f"{s_icon} {s_label}"

    # Stage
    st_icon, st_label = _icon(STAGE_ICONS, STAGE_FALLBACK,
                               work_item.get("stage"))
    metadata["Stage"] = f"{st_icon} {st_label}"

    # Risk
    r_icon, r_label = _icon(RISK_ICONS, RISK_FALLBACK,
                             work_item.get("risk"))
    metadata["Risk"] = f"{r_icon} {r_label}" if r_icon else f"❓ {r_label or 'unknown'}"

    # Effort
    e_icon, e_label = _icon(EFFORT_ICONS, EFFORT_FALLBACK,
                             work_item.get("effort"))
    metadata["Effort"] = f"{e_icon} {e_label}" if e_icon else f"❓ {e_label or 'unknown'}"

    # Children
    child_count = len(children) if children else 0
    children_icon = "\U0001f465"  # 👥
    metadata["Children"] = f"{children_icon} {child_count}"

    # Audit
    a_key = _audit_verdict(work_item, audit_result)
    a_icon = AUDIT_ICONS.get(a_key, "")
    a_label = {"yes": "passed", "no": "failed", "unknown": "not run"}[a_key]
    metadata["Audit"] = f"{a_icon} {a_label}"

    return metadata


# ─── Session status derivation ─────────────────────────────────────────

def _derive_session_status(acceptance_criteria):
    """Derive the session status from AC verdicts.

    Returns ``"completed"`` when all ACs are met (or the list is empty);
    ``"incomplete"`` when any AC has a verdict other than ``"met"``.
    """
    for row in acceptance_criteria or []:
        # rows are (ac#, description, metric, verdict)
        if len(row) >= 4 and row[3] != "met":
            return "incomplete"
    return "completed"


def _effective_status(skill_name, acceptance_criteria, audit_verdict=None):
    """Derive the report status, gating **audit** sessions on the audit verdict.

    Every skill's status comes from the session's own acceptance criteria (all
    ``met`` ⇒ ``completed``). For the audit skill the Conclusion must also
    agree with the work item's audit verdict (SA-0MWIIOMY10054VJI): a failed or
    missing audit can never render ``✅ Ready to ship``, because a readiness
    claim implies the audit passed.

    Returns ``(status, audit_reason)``:

    * *status* — ``"completed"`` or ``"incomplete"`` (drives both the header and
      the Conclusion, so the two can never disagree);
    * *audit_reason* — ``None`` when the audit gate did not force the
      incomplete verdict, otherwise ``"no"`` (failed audit) or ``"unknown"``
      (no persisted audit). It names the reason line the Conclusion renders.

    The audit gate **fails closed**: an unrecognised or missing verdict is
    treated as ``unknown`` and blocks the success claim. Non-audit skills never
    consult the audit verdict, so their output is unchanged.
    """
    session_status = _derive_session_status(acceptance_criteria)
    if str(skill_name or "").strip().lower() != "audit":
        return session_status, None
    verdict = (
        audit_verdict if audit_verdict in ("yes", "no", "unknown") else "unknown"
    )
    if verdict == "yes":
        return session_status, None
    return "incomplete", verdict


# ─── Report rendering ──────────────────────────────────────────────────

#: Level-2 ``## Impact`` heading (the description-level convention required
#: before ``in_review``). Only an exact level-2 heading matches: a level-3
#: ``### Impact`` (e.g. in a triage template) or a different heading such as
#: ``## Impactful changes`` is never extracted.
_IMPACT_HEADING_RE = re.compile(r"^##\s+Impact\b", re.IGNORECASE)
#: Any markdown heading — ends the extracted section body.
_ANY_HEADING_RE = re.compile(r"^#{1,6}\s")


def extract_impact_section(description) -> str:
    """Extract the work item's ``## Impact`` section body from *description*.

    The section runs from the level-2 ``## Impact`` heading to the next
    heading of any level (or the end of the description). Returns the stripped
    body text, or ``""`` when the description is missing, carries no level-2
    ``## Impact`` heading, or the section is empty. Fail-open: any non-string
    input yields ``""`` without raising, so the report still renders.
    """
    if not isinstance(description, str) or not description.strip():
        return ""
    lines = description.split("\n")
    start = None
    for index, line in enumerate(lines):
        if _IMPACT_HEADING_RE.match(line.strip()):
            start = index + 1
            break
    if start is None:
        return ""
    body = []
    for line in lines[start:]:
        if _ANY_HEADING_RE.match(line.strip()):
            break
        body.append(line)
    return "\n".join(body).strip()


#: The rendered ``## Producer Actions`` placeholder when nothing is required.
NONE_NEEDED = "None needed"


#: Placeholder rendered for a criterion row that carries no status — e.g. a
#: prose-fallback row from an un-migrated store. The renderer never infers a
#: status from the criterion text.
UNKNOWN_AC_STATUS = "\u2014"


def _ac_cell(value) -> str:
    """Render one AC-table cell: collapse whitespace and escape pipes."""
    text = " ".join(str("" if value is None else value).split())
    return text.replace("|", "\\|")


def _normalise_work_item_ac_row(row, index: int) -> dict | None:
    """Coerce one work-item AC row into the renderer's advisory row shape.

    Accepts the reader row shape from
    :func:`shared.tree_coverage.fetch_acceptance_criteria` (``text``,
    ``position``, ``status``, ``original_text``, ``justification``), the raw
    ``wl ac show`` CLI row shape (camelCase ``originalText`` /
    ``modificationJustification``), a prose-fallback round-trip of either, or a
    legacy ``(ac#, description, metric, verdict)`` tuple. Rows with no usable
    text are dropped.

    The supplied ``status`` is carried verbatim (only trimmed and
    lower-cased); it is **never** recomputed from the criterion text, so a
    ``met`` row stays ``met`` and a prose row (no status) renders
    :data:`UNKNOWN_AC_STATUS`.
    """
    text = original_text = justification = status = position = None
    if isinstance(row, (list, tuple)):
        if len(row) < 4:
            return None
        text, status = row[1], row[3]
    elif isinstance(row, Mapping):
        text = row.get("text")
        status = row.get("status")
        position = row.get("position")
        original_text = row.get("original_text", row.get("originalText"))
        justification = row.get(
            "justification", row.get("modificationJustification")
        )
    else:
        return None

    text = "" if text is None else str(text).strip()
    if not text:
        return None

    if isinstance(position, int) and position >= 0:
        ac_number = str(position + 1)
    else:
        ac_number = str(index + 1)

    status_text = "" if status is None else str(status).strip().lower()
    return {
        "ac": ac_number,
        "text": text,
        "status": status_text or UNKNOWN_AC_STATUS,
        "original_text": None if original_text is None else str(original_text),
        "justification": None if justification is None else str(justification),
    }


def normalise_work_item_acceptance_criteria(rows) -> list[dict]:
    """Normalise work-item AC table rows for the advisory report section.

    Returns one dict per usable row (``ac``, ``text``, ``status``,
    ``original_text``, ``justification``) in the order supplied; ``[]`` when
    no rows were supplied, so an un-migrated caller's report is byte-identical
    to the historical output (SA-0MWY748UW002KTPK).
    """
    return [
        normalised
        for normalised in (
            _normalise_work_item_ac_row(row, index)
            for index, row in enumerate(rows or [])
        )
        if normalised is not None
    ]


def render_work_item_acceptance_criteria(rows) -> list[str]:
    """Render the advisory work-item AC section (``[]`` when no rows).

    The table carries the worklog ``acceptance_criteria`` table's per-criterion
    ``status`` verbatim (``met``/``unmet``/``partial``/``modified``). Status is
    **advisory** (ContextHub decision Q3): the section never feeds the session
    AC table, the pane status or the Conclusion, so it cannot gate closure.
    ``modified`` rows additionally list the preserved original wording and the
    justification, mirroring the audit report's advisory presentation
    (SA-0MWY747SX001YBR6).
    """
    normalised = normalise_work_item_acceptance_criteria(rows)
    if not normalised:
        return []

    lines = [
        "## Work-Item Acceptance Criteria",
        "",
        (
            "Per-criterion status from the worklog acceptance-criteria "
            "table. Status is advisory in this phase (ContextHub decision "
            "Q3): it never gates closure, and a `met` row is reported "
            "verbatim rather than inferred from the criterion text."
        ),
        "",
        "| AC# | Description | Status |",
        "|-----|-------------|--------|",
    ]
    for row in normalised:
        lines.append(
            f"|{row['ac']}|{_ac_cell(row['text'])}|"
            f"{_ac_cell(row['status'])}|"
        )
    lines.append("")

    modified = [row for row in normalised if row["status"] == "modified"]
    if modified:
        lines.extend([
            "### Modified criteria (advisory)",
            "",
            (
                "These criteria were re-worded from their original form. "
                "The original wording and the reason are shown verbatim; "
                "the advisory status never gates closure."
            ),
            "",
        ])
        for row in modified:
            lines.append(f"- **{row['text']}**")
            if row["original_text"]:
                lines.append(f"  - Original: {row['original_text']}")
            if row["justification"]:
                lines.append(f"  - Justification: {row['justification']}")
        lines.append("")
    return lines


def normalise_producer_actions(producer_actions):
    """Collapse routine workflow progression to ``None needed``.

    ``## Producer Actions`` carries only actions the producer must take to
    complete the **current** stage (answer an open question, decide, approve,
    supply access, perform a manual step). Routine progression — "run
    /skill:<next>", "proceed to <next stage>", "review the brief, then …" —
    is conveyed by the standalone ready/not-ready verdict line in the
    Conclusion, so echoing it here would falsely imply the producer is
    blocking (SA-0MVNQ3RLW006XEFW).

    Classification is delegated to the single shared classifier
    (:func:`shared.herdr_pane.normalise_producer_actions`) so the renderer and
    the pane-status derivation can never disagree. Genuine blocking actions are
    returned verbatim (prefer false negatives over hiding a real action).

    When routine text is discarded, exactly one diagnostic naming that text is
    written to stderr so the author sees the rewrite.
    """
    normalised = _shared_normalise_producer_actions(producer_actions)
    original = "" if producer_actions is None else str(producer_actions)
    if original.strip() and normalised != original:
        print(
            "render_report: discarded routine producer action "
            f"(workflow progression is not a producer action): "
            f"{original.strip()}",
            file=sys.stderr,
        )
    return normalised


def render_report(
    skill_name: str,
    work_item_id: str,
    title: str,
    headline: str,
    acceptance_criteria: list,
    metadata: dict,
    producer_actions=None,
    notes=None,
    next_action: str = "review",
    use_cases=None,
    colour: bool | None = None,
    audit_verdict: str | None = None,
    work_item_acceptance_criteria=None,
    user_facing_changes=None,
) -> str:
    """Render the full canonical end-of-session report.

    Parameters
    ----------
    skill_name : str
        Name of the skill that produced the report (e.g. "implement").
    work_item_id : str
        The Worklog work-item ID (e.g. "SA-0MSJ082OY003IQ8S").
    title : str
        Work-item title.
    headline : str
        1–3 sentence summary of what was done.
    acceptance_criteria : list of (str, str, str, str)
        Tuples of (ac#, description, metric, verdict).
    metadata : dict
        Pre-computed metadata mapping (from ``render_metadata()``).
    producer_actions : str or None
        Actions for the producer, limited to what they must do to complete
        the current stage. Defaults to "None needed"; routine workflow
        progression is normalised away (see :func:`normalise_producer_actions`).
    notes : str or None
        Freeform agent commentary.
    next_action : str
        Retained for backward compatibility only; it is **not** rendered.
        The Conclusion opens with a standalone verdict line (``✅ Ready to
        ship`` when every AC is met, ``🚫 Not ready to ship`` otherwise).
    use_cases : list of str or None
        Optional list of use-case strings (e.g. from the work-item
        description).  When provided, a ``## Use Cases`` section is
        inserted between the title line and the headline.  Each string
        is rendered as a bulleted ``- <text>`` line.  When ``None`` or
        empty the section is omitted entirely (no empty heading).
    colour : bool or None
        Force ANSI colour on (``True``) or off (``False``) for the
        Conclusion verdict line.  ``None`` (the default) auto-detects via
        :func:`colour_enabled`, so a pipe/file/plain-text sink receives no
        escape bytes and the verdict stays readable (AC3,
        SA-0MVYEZ3V3004AQXN).
    audit_verdict : str or None
        The resolved audit verdict (``"yes"``/``"no"``/``"unknown"``), used
        to gate the Conclusion for the **audit** skill
        (SA-0MWIIOMY10054VJI). Ignored for every other skill. ``None`` (or any
        unrecognised value) fails closed as ``"unknown"`` for an audit report.
        ``render_report_from_workitem`` resolves it from the work item's
        ``auditResult``/``audit`` fields; direct callers of ``render_report``
        for an audit session must supply it.
    work_item_acceptance_criteria : list or None
        Optional worklog acceptance-criteria **table rows** (``id``, ``text``,
        ``status``, ``original_text``, ``justification``) for the advisory
        ``## Work-Item Acceptance Criteria`` section
        (SA-0MWY748UW002KTPK). Status is rendered verbatim and is advisory:
        it never affects the session AC table, the pane status or the
        Conclusion. ``None``/empty omits the section entirely.
    user_facing_changes : str or None
        Optional text describing what the end user will see (and why) after
        the work, rendered in a ``## User Facing Changes`` section between the
        headline and ``## Acceptance Criteria``
        (SA-0MXHXDBQL009914F). Advisory only: it never affects the session AC
        table, the pane status or the Conclusion. ``None``/blank omits the
        section entirely (no empty heading).

    Returns
    -------
    str
        The rendered markdown report.
    """
    lines = []

    # Derive the report status from AC verdicts, gating audit sessions on the
    # audit verdict so the Conclusion can never claim readiness when the audit
    # failed or is missing (SA-0MWIIOMY10054VJI).
    status, audit_reason = _effective_status(
        skill_name, acceptance_criteria, audit_verdict,
    )

    # Routine workflow progression is not a producer action
    # (SA-0MVNQ3RLW006XEFW): normalise before it reaches the report body.
    producer_actions = normalise_producer_actions(producer_actions)

    # Header
    lines.append(f"# {status.title()} {skill_name}")
    lines.append("")
    lines.append(f"**{title}** ({work_item_id})")
    lines.append("")

    # Use Cases (optional — between title and headline)
    if use_cases:
        lines.append("## Use Cases")
        lines.append("")
        for uc in use_cases:
            lines.append(f"- {uc}")
        lines.append("")

    # Headline
    if headline:
        lines.append(headline)
        lines.append("")

    # User Facing Changes (optional — between headline and AC table)
    user_facing_text = (
        "" if user_facing_changes is None
        else str(user_facing_changes).strip()
    )
    if user_facing_text:
        lines.append("## User Facing Changes")
        lines.append("")
        lines.append(user_facing_text)
        lines.append("")

    # Acceptance Criteria
    lines.append("## Acceptance Criteria")
    lines.append("")
    lines.append("| AC# | Description | Metric | Verdict |")
    lines.append("|-----|-------------|--------|---------|")
    if not acceptance_criteria:
        lines.append("| \u2014 | No acceptance criteria supplied | \u2014 | \u2014 |")
    else:
        for ac_num, desc, metric, verdict in acceptance_criteria:
            lines.append(f"|{ac_num}|{desc}|{metric}|{verdict}|")
    lines.append("")

    # Work-Item Acceptance Criteria (optional — advisory table rows)
    lines.extend(
        render_work_item_acceptance_criteria(work_item_acceptance_criteria)
    )

    # Meta-Data
    lines.append("## Meta-Data")
    lines.append("")
    for key in ["Type", "Priority", "Status", "Stage", "Risk", "Effort",
                "Children", "Audit"]:
        value = metadata.get(key, f"❓ {key.lower()}")
        lines.append(f"- **{key}:** {value}")
    lines.append("")

    # Producer Actions
    lines.append("## Producer Actions")
    lines.append("")
    if not producer_actions or not producer_actions.strip():
        lines.append(NONE_NEEDED)
    else:
        lines.append(producer_actions)
    lines.append("")

    # Notes
    lines.append("## Notes")
    lines.append("")
    if notes and notes.strip():
        lines.append(notes)
    else:
        lines.append("None")
    lines.append("")

    # Conclusion
    lines.append("## Conclusion")
    lines.append("")
    use_colour = colour_enabled() if colour is None else bool(colour)
    if status == "completed":
        lines.append(_green("✅ Ready to ship", use_colour))
        lines.append(
            f"This completes the {skill_name} process for "
            f"{work_item_id} ({title})."
        )
    else:
        lines.append(_red("🚫 Not ready to ship", use_colour))
        if audit_reason == "no":
            lines.append(
                f"Audit verdict: Ready to close: No — see "
                f"`wl audit-show {work_item_id} --json`."
            )
        elif audit_reason == "unknown":
            lines.append(
                f"Audit verdict: not run — no persisted audit for "
                f"{work_item_id}."
            )
        else:
            lines.append(
                f"{skill_name.title()} session for {work_item_id} ({title}) "
                f"is incomplete."
            )
    lines.append("")
    lines.append("</end_session>")

    return "\n".join(lines)


def render_report_from_workitem(
    work_item: dict,
    skill_name: str,
    headline: str,
    acceptance_criteria: list,
    producer_actions=None,
    notes=None,
    next_action: str = "review",
    children: list | None = None,
    audit_result: Mapping | None = None,
    use_cases=None,
    colour: bool | None = None,
    work_item_acceptance_criteria=None,
    user_facing_changes=None,
) -> str:
    """Convenience wrapper: read metadata from a work-item dict and render.

    ``audit_result`` is the structured top-level ``auditResult`` from the
    ``wl show --json`` envelope; it takes precedence over legacy fields. The
    audit verdict is resolved here (from data already fetched) and forwarded to
    :func:`render_report` so an audit report's Conclusion agrees with its
    Meta-Data ``Audit:`` line (SA-0MWIIOMY10054VJI).

    ``work_item_acceptance_criteria`` is forwarded to :func:`render_report`
    for the advisory work-item AC section (SA-0MWY748UW002KTPK).

    ``user_facing_changes`` is forwarded to :func:`render_report`
    (SA-0MXHXDBQL009914F). When it is ``None`` the renderer falls back to the
    work item's level-2 ``## Impact`` section from its description; when
    neither exists the section is omitted.
    """
    if user_facing_changes is None:
        user_facing_changes = extract_impact_section(
            work_item.get("description")
        )
    metadata = render_metadata(
        work_item, children=children, audit_result=audit_result,
    )
    # Resolve the audit verdict from data already fetched — no extra ``wl``
    # calls — so the Conclusion agrees with the Meta-Data ``Audit:`` line
    # (SA-0MWIIOMY10054VJI).
    audit_verdict = _audit_verdict(work_item, audit_result)
    return render_report(
        skill_name=skill_name,
        work_item_id=work_item.get("id", "unknown"),
        title=work_item.get("title", "Untitled"),
        headline=headline,
        acceptance_criteria=acceptance_criteria,
        metadata=metadata,
        producer_actions=producer_actions,
        notes=notes,
        next_action=next_action,
        use_cases=use_cases,
        colour=colour,
        audit_verdict=audit_verdict,
        work_item_acceptance_criteria=work_item_acceptance_criteria,
        user_facing_changes=user_facing_changes,
    )


def apply_pane_status(
    acceptance_criteria,
    producer_actions=None,
    notes=None,
    *,
    no_icons: bool = False,
) -> dict:
    """Derive the session status and update the herdr pane title.

    Called at the end of the report render so the operator's pane grid shows
    a status prefix (``✅``/``⚠️``/``🚫`` or ``Done``/``Note``/``Attention``).
    ``derive_status`` routes the producer actions through the shared
    routine-next-step classifier (:func:`shared.herdr_pane.derive_status`), so
    a routine next step yields ``done`` rather than ``note`` without this
    function re-deriving (or re-diagnosing) the normalisation.
    Fail-open: never raises and never breaks a report.
    """
    try:
        status = derive_status(acceptance_criteria, producer_actions, notes)
        return update_pane_title(
            status, use_icons=icons_enabled(no_icons),
        )
    except Exception:  # noqa: BLE001 - pane updates must never break a report
        return {"updated": False}


def render_from_wl(
    skill_name: str,
    work_item_id: str,
    headline: str,
    acceptance_criteria: list,
    producer_actions=None,
    notes=None,
    next_action: str = "review",
    use_cases=None,
    colour: bool | None = None,
    include_ac_table: bool = False,
    user_facing_changes=None,
) -> str:
    """Fetch work-item data via ``wl show`` and render a report.

    ``include_ac_table`` also reads the work item's acceptance-criteria table
    rows through the shared reader
    (:func:`shared.tree_coverage.fetch_acceptance_criteria`, which falls back
    to the description prose for an un-migrated store) and renders them in
    the advisory ``## Work-Item Acceptance Criteria`` section
    (SA-0MWY748UW002KTPK). The read is fail-open: a reader failure renders no
    section (with a stderr diagnostic) and never breaks the report.

    ``user_facing_changes`` is forwarded to
    :func:`render_report_from_workitem`; when omitted the fetched work item's
    ``## Impact`` description section supplies the
    ``## User Facing Changes`` section (SA-0MXHXDBQL009914F).
    """
    cmd = ["wl", "show", work_item_id, "--json", "--children"]
    try:
        wl_flags = worklog_dir_flag()
    except (RuntimeError, OSError):
        wl_flags = []
    if wl_flags:
        cmd[1:1] = wl_flags
    result = subprocess.run(
        cmd,
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        print(f"ERROR: wl show failed: {result.stderr}", file=sys.stderr)
        sys.exit(1)
    data = json.loads(result.stdout)
    work_item = data.get("workItem", {})
    children = data.get("children", [])
    work_item_acs = (
        _read_work_item_acceptance_criteria(work_item_id)
        if include_ac_table else None
    )
    return render_report_from_workitem(
        work_item=work_item,
        skill_name=skill_name,
        headline=headline,
        acceptance_criteria=acceptance_criteria,
        producer_actions=producer_actions,
        notes=notes,
        next_action=next_action,
        children=children,
        audit_result=data.get("auditResult"),
        use_cases=use_cases,
        colour=colour,
        work_item_acceptance_criteria=work_item_acs,
        user_facing_changes=user_facing_changes,
    )


def _read_work_item_acceptance_criteria(work_item_id) -> list:
    """Best-effort advisory AC-table read; never breaks a report.

    Delegates to the shared table-first reader so the prose fallback for an
    un-migrated store is the reader's, not this renderer's. Returns ``[]`` on
    any failure (with one stderr diagnostic), which omits the advisory section
    and keeps the historical output intact.
    """
    if not work_item_id:
        return []
    try:
        return list(fetch_acceptance_criteria(str(work_item_id)) or [])
    except Exception as exc:  # noqa: BLE001 - the report must always render
        print(
            "render_report: could not read the acceptance-criteria table for "
            f"{work_item_id} ({exc}); the advisory work-item AC section is "
            "omitted.",
            file=sys.stderr,
        )
        return []


# ─── CLI entry-point ───────────────────────────────────────────────────

def _parse_ac_args(ac_values: list[str] | None) -> list[tuple[str, str, str, str]]:
    """Parse repeated ``--ac`` values into ``(ac#, desc, metric, verdict)`` tuples.

    Each ``--ac`` is ``"<description>|<metric>|met"``; AC numbers are 1..N in
    order supplied. ``verdict`` is normalised to lower-case.
    """
    rows: list[tuple[str, str, str, str]] = []
    for idx, raw in enumerate(ac_values or [], start=1):
        parts = raw.split("|", 2)
        if len(parts) != 3:
            # Gracefully degrade: treat the whole string as description.
            desc = raw.strip()
            rows.append((str(idx), desc, "\u2014", "unmet"))
            continue
        desc, metric, verdict = (p.strip() for p in parts)
        verdict = verdict.lower().strip()
        if verdict not in ("met", "unmet"):
            verdict = "unmet"
        rows.append((str(idx), desc, metric, verdict))
    return rows


def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="Render a canonical end-of-session report.",
    )
    parser.add_argument(
        "work_item_id_pos",
        nargs="?",
        help="Work-item ID (positional, preferred).",
    )
    parser.add_argument(
        "--json",
        help="Read work-item JSON from stdin and render a minimal report.",
        action="store_true",
    )
    parser.add_argument(
        "--work-item-id",
        dest="work_item_id",
        help="Work-item ID (flag form, alias for positional).",
    )
    parser.add_argument(
        "--skill-name",
        default="skill",
        help="Name of the calling skill.",
    )
    parser.add_argument(
        "--headline",
        default="",
        help="1\u20133 sentence headline summary.",
    )
    parser.add_argument(
        "--ac",
        action="append",
        dest="ac",
        default=None,
        help="AC row as \"<description>|<metric>|met|unmet\" (repeatable).",
    )
    parser.add_argument(
        "--producer-actions",
        default=None,
        help=(
            "Actions the producer must take to complete the CURRENT stage "
            "(blocking only). Omit for 'None needed' — routine workflow "
            "progression is discarded."
        ),
    )
    parser.add_argument(
        "--notes",
        default=None,
        help="Freeform context/caveats/assumptions.",
    )
    parser.add_argument(
        "--next-action",
        default="review",
        help=(
            "Deprecated: retained for backward compatibility; the value is "
            "no longer rendered (the Conclusion shows a standalone ready/"
            "not-ready verdict line)."
        ),
    )
    parser.add_argument(
        "--no-icons",
        action="store_true",
        help="Use bracketed-text fallbacks instead of emoji icons.",
    )
    colour_group = parser.add_mutually_exclusive_group()
    colour_group.add_argument(
        "--colour",
        "--color",
        dest="colour",
        action="store_true",
        default=None,
        help=(
            "Force ANSI colour in the Conclusion verdict line even when stdout "
            "is not a terminal."
        ),
    )
    colour_group.add_argument(
        "--no-colour",
        "--no-color",
        dest="colour",
        action="store_false",
        help="Never emit ANSI escapes (plain-text output).",
    )
    parser.add_argument(
        "--use-case",
        action="append",
        dest="use_cases",
        default=None,
        help="Use-case string (repeatable). Rendered as a bulleted list under ## Use Cases.",
    )
    parser.add_argument(
        "--ac-table",
        action="store_true",
        dest="ac_table",
        help=(
            "Also render the work item's acceptance-criteria TABLE rows "
            "(id, text, status, original_text, justification) as the "
            "advisory '## Work-Item Acceptance Criteria' section. Status is "
            "rendered verbatim and never gates the Conclusion; an "
            "un-migrated store renders the description-prose rows with no "
            "status."
        ),
    )
    parser.add_argument(
        "--user-facing-changes",
        default=None,
        help=(
            "What the end user will see (and why) after the work, rendered "
            "as the advisory '## User Facing Changes' section between the "
            "headline and the AC table. Omit to fall back to the work "
            "item's '## Impact' description section; when neither exists "
            "the section is omitted entirely."
        ),
    )
    parser.add_argument(
        "--no-release-claim",
        action="store_true",
        help=(
            "Do not release the session's work-item claim. The end-of-session "
            "report is every skill's final step and doubles as the claim-release "
            "backstop (every non-empty claim is released; the "
            "needsProducerReview flag is never cleared)."
        ),
    )
    args = parser.parse_args()

    if args.json:
        data = json.load(sys.stdin)
        # ``data`` may be a ``{workItem: {...}, auditResult: {...}}`` envelope
        # or the bare work item itself.
        if isinstance(data, dict) and "workItem" in data:
            work_item = data.get("workItem") or {}
            audit_result = data.get("auditResult")
        elif isinstance(data, dict):
            work_item = data
            audit_result = None
        else:
            work_item = {}
            audit_result = None
        ac_rows = _parse_ac_args(args.ac)
        work_item_acs = (
            _read_work_item_acceptance_criteria(
                work_item.get("id") if isinstance(work_item, dict) else None
            )
            if args.ac_table else None
        )
        report = render_report_from_workitem(
            work_item=work_item if isinstance(work_item, dict) else {},
            skill_name=args.skill_name,
            headline=args.headline,
            acceptance_criteria=ac_rows,
            producer_actions=args.producer_actions,
            notes=args.notes,
            next_action=args.next_action,
            audit_result=audit_result,
            colour=args.colour,
            work_item_acceptance_criteria=work_item_acs,
            user_facing_changes=args.user_facing_changes,
        )
        apply_pane_status(
            ac_rows, args.producer_actions, args.notes, no_icons=args.no_icons,
        )
        print(report)
        return

    work_item_id = args.work_item_id or args.work_item_id_pos
    if not work_item_id:
        parser.error("work-item ID is required (positional <id> or --work-item-id)")
    ac_rows = _parse_ac_args(args.ac)
    report = render_from_wl(
        skill_name=args.skill_name,
        work_item_id=work_item_id,
        headline=args.headline,
        acceptance_criteria=ac_rows,
        producer_actions=args.producer_actions,
        notes=args.notes,
        next_action=args.next_action,
        use_cases=args.use_cases,
        colour=args.colour,
        include_ac_table=args.ac_table,
        user_facing_changes=args.user_facing_changes,
    )
    apply_pane_status(
        ac_rows, args.producer_actions, args.notes, no_icons=args.no_icons,
    )
    print(report)

    # Session-end claim-release backstop (SA-0MW0F91KN004J06U). The canonical
    # report is every skill's final step, so a session that never reached a
    # terminal lifecycle transition still releases its claim here. Best-effort:
    # a release failure must never break the report. Every non-empty claim is
    # released (including the producer identity Map); the needsProducerReview
    # flag is never cleared, and a configured session identity guards against
    # clearing a live sibling's claim.
    if not args.no_release_claim:
        try:
            release = release_session_claim(
                work_item_id, reason="end-of-session-report", author=args.skill_name
            )
        except Exception as exc:  # noqa: BLE001 - the report must always render
            release = {"released": False, "reason": "error", "error": str(exc)}
        if release.get("released"):
            print(
                f"\nRelease: claim on {work_item_id} released "
                f"(was {release.get('previous_assignee')!r})."
            )


if __name__ == "__main__":
    main()
