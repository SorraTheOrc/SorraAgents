"""Shared tree traversal and AC-coverage helpers for plan/intake skills.

Provides functions for:
  - Fetching the full descendant tree of a work item
  - Ordering siblings by ``wl dep`` edges (topological) then listed order
  - Reading acceptance criteria from the worklog table (``wl ac show``) with a
    documented prose fallback for pre-migration stores
  - Extracting acceptance criteria from work item descriptions (the legacy
    fallback used when the table is unavailable)
  - Computing whether child ACs collectively cover parent ACs
  - Auto-closing unambiguous coverage gaps with tagged coverage stubs
  - Detecting and reporting unresolvable conflicts
  - Applying the review: creating stubs, commenting, and reporting the verdict
    (a pure gate — callers own the stage advance; generated stubs never count
    as planned coverage)

The module is designed to be called from both the plan and intake skills,
allowing them to verify that a parent's acceptance criteria are collectively
covered by its children.

AC-coverage similarity semantics
--------------------------------
Acceptance criteria are extracted **whole**. A hard-wrapped ``- `` bullet's
continuation lines are joined (with a single space, re-joining a word broken
by a trailing hyphen) until the next blank line, the next top-level list
marker, the next ``##`` heading or a bare bold label line
(``**Key Files:**``), so a criterion is never truncated to its first physical
line (SA-0MUG36DQ2008DH3L). A bare bold label ends the section rather than
starting a criterion: the ``**Key Files:**`` convention puts a source-file
list inside the prose AC section, and those paths are formatting, not
requirements (WL-0MXAXO0PW002E4NT).

``jaccard_similarity`` tokenises each criterion as the set of ``\\b\\w+\\b``
matches of its lowercased text: punctuation, markdown markers and inline-code
backticks are therefore stripped, and word order and repetition do not
matter. Similarity is the Jaccard index ``|A ∩ B| / |A ∪ B|``.

Parent and child ACs are always compared as **whole criteria**. A parent AC
is *covered* when its best similarity to any child AC is at least the coverage
threshold (default ``0.4`` in ``compute_coverage``). An uncovered AC whose
best match reaches the lower auto-close floor (``0.2``,
``AUTO_CLOSE_SIMILARITY_THRESHOLD``) has a clear mapping and can be
auto-closed; below that the review stops. Because the comparison uses whole
criteria, a child that restates the complete parent criterion (wrapping is
irrelevant) covers it.

Table-backed identity semantics
--------------------------------
When the worklog ``acceptance_criteria`` table is available, criteria arrive as
rows from :func:`fetch_acceptance_criteria` (``id``, ``text``, ``status``,
``original_text``, ``justification``). While **both** sides of a comparison are
table-backed, ``compute_coverage`` and ``resolve_coverage_gaps`` compare rows by
identity (the stable ``id``, plus verbatim wording carried between items),
**not** by fuzzy similarity: a child row with the parent row's id covers it
regardless of wording, and a merely-similar re-wording is surfaced for review
instead of being silently auto-closed. Jaccard similarity is used only when
either side is prose (``source="prose"``), which includes the pre-migration
fallback and children created from a description (they have no rows yet), so
un-migrated behaviour is unchanged.

Per-criterion status is advisory but informative: a ``met`` parent criterion is
never reported as an uncovered gap, and a ``modified`` criterion is surfaced in
the review result with its ``original_text`` and ``justification``.

Parent-AC coverage marker contract
----------------------------------
A planned child may declare which of its parent's acceptance criteria it covers
with a bold marker line anywhere in its description::

    **Covers parent AC:** 1, 4, 6

Positions are **1-based indices into the parent's reviewed AC order** — the
same order ``run_coverage_review()`` reports as ``parent_acs`` (``wl ac`` table
rows when the store is migrated, prose bullets otherwise). The label is
case-insensitive and accepts an optional plural ``ACs``; tokens are comma or
whitespace separated, may carry an optional ``AC`` prefix (``AC1`` / ``AC 4``),
and may be inclusive ranges with a hyphen or en dash (``1-3`` / ``1–3``).
Marked positions are trusted over prose similarity and pre-seeded as covered
before :func:`compute_coverage`: a fully marker-covered parent yields
``recommendation == "proceed"`` and no generated stubs. Out-of-range or
unparseable tokens are ignored with a ``warnings`` entry while the valid
siblings in the same marker still apply.

Generated coverage stubs are tagged ``coverage-stub``, reported separately as
``stub_children``, excluded from the comparison, and never advance the parent.
:func:`apply_coverage_review` is a pure gate: no path writes a stage (including
``auto_close``, which no longer advances the parent and returns no ``advanced``
key). Callers own the stage advance after a ``proceed``.

Full contract and caller notes: ``docs/dev/ac-coverage-marker-contract.md``.

Related work items: SA-0MSLRVQIF0040GAM, WL-0MXMRFD8G000J3NH
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections import defaultdict, deque
from typing import Any

# Ensure the shared/ package is importable regardless of cwd.
# When invoked as ``python3 tree_coverage.py ...``, __file__ points to
# this file inside ``skills/shared/`` — prepend the parent so
# ``from shared.status_lifecycle`` resolves correctly.
_skill_dir = os.path.dirname(os.path.abspath(__file__))
_parent_dir = os.path.dirname(_skill_dir)  # .../skills/
if _parent_dir not in sys.path:
    sys.path.insert(0, _parent_dir)

from shared.status_lifecycle import resolve_worklog_flags

logger = logging.getLogger("tree_coverage")

#: Similarity floor for auto-closing an uncovered parent AC.
#:
#: ``compute_coverage`` treats a child AC as covering a parent AC at or above
#: the coverage threshold (0.4). An uncovered AC whose best match to any child
#: AC is at least this floor has a *clear mapping* — the child already partially
#: covers it — so the review can close the gap without inventing requirements.
#: Below the floor (including zero overlap) the mapping is unclear and the
#: review stops. Keeping the floor below the coverage threshold is what makes
#: the ``auto_close`` recommendation reachable at all.
AUTO_CLOSE_SIMILARITY_THRESHOLD = 0.2

#: Stable marker embedded in coverage-review comments so re-runs are idempotent.
COVERAGE_COMMENT_MARKER = "[tree-coverage-review]"

#: Tag carried by work items auto-created by the ``triage`` skill
#: (``skill/triage/scripts/check_or_create.py``). A child with this tag is an
#: incident fix re-parented from elsewhere, not a decomposition of its
#: parent's acceptance criteria, so it is excluded from the AC-coverage
#: comparison (AH-0MVWNR4XF007FX5T).
TRIAGE_TAG = "test-failure"

#: Human-readable reason recorded for an excluded triage-generated child.
TRIAGE_EXCLUSION_REASON = (
    "triage-generated (test-failure tag); not a plan decomposition"
)

#: Tag carried by work items auto-created by the AC coverage review
#: (``_create_coverage_child``). A child with this tag is a generated
#: ``Close coverage gap:`` stub, not a planned decomposition of its parent's
#: acceptance criteria: it is excluded from the AC comparison and from
#: "all children terminal" progress accounting (WL-0MXMRF3T60011SVX).
COVERAGE_STUB_TAG = "coverage-stub"

#: Human-readable reason recorded for an excluded coverage-stub child.
COVERAGE_STUB_EXCLUSION_REASON = (
    "generated coverage stub (coverage-stub tag); not planned work"
)

#: Message recorded when coverage depends on generated stubs: they must be
#: planned or replaced before the parent can advance.
COVERAGE_STUB_PENDING_MESSAGE = (
    "generated coverage stubs must be planned or replaced before the "
    "parent can advance"
)

#: Bold label a planned child uses to declare which parent acceptance criteria
#: it covers, e.g. ``**Covers parent AC:** 1, 4, 6``. The label is matched
#: case-insensitively, accepts an optional plural ``ACs`` and an optional colon
#: inside or after the bold span; the captured group is the rest of the line.
_PARENT_AC_MARKER_LABEL_RE = re.compile(
    r"\*\*\s*covers\s+parent\s+acs?\s*:?\s*\*\*\s*:?[ \t]*([^\n]*)",
    re.IGNORECASE,
)

#: Optional ``AC`` prefix on a marker token (``AC1`` / ``AC 1``).
_MARKER_AC_PREFIX_RE = re.compile(r"\bac\s*(?=\d)", re.IGNORECASE)

#: Numeric range token in a marker (``1-3`` or the en-dash ``1–3``).
_MARKER_RANGE_RE = re.compile(r"(\d+)\s*[-–]\s*(\d+)")

#: Source marker for criteria read from the worklog ``acceptance_criteria``
#: table through ``wl ac show <id> --json``.
AC_SOURCE_TABLE = "table"

#: Source marker for criteria parsed from the ``## Acceptance Criteria`` prose
#: section of a work item description. This is the documented legacy fallback
#: for stores that have not run ``wl doctor upgrade``.
AC_SOURCE_PROSE = "prose"

#: Diagnostic used when an ``## Acceptance Criteria`` section exists but no
#: entries could be parsed (fail-closed guard).
AC_SECTION_UNPARSEABLE_MESSAGE = (
    "An 'Acceptance Criteria' section is present but no AC entries "
    "could be parsed (check list formatting: use '- ', '+ ' or "
    "'1. ' markers). Failing closed instead of reporting vacuous "
    "100% coverage."
)

# ---------------------------------------------------------------------------
# Subprocess execution helper (supports custom runners for test injection)
# ---------------------------------------------------------------------------


def _execute_subprocess(
    cmd: list[str],
    input_data: str | None = None,
    runner: Any | None = None,
) -> Any:
    """Execute a subprocess, supporting custom runners for test injection."""
    import subprocess

    if runner is not None:
        if input_data is not None:
            return runner(list(cmd) + [input_data])
        return runner(list(cmd))
    return subprocess.run(cmd, input=input_data, capture_output=True, text=True, check=False)


# ---------------------------------------------------------------------------
# Tree fetch
# ---------------------------------------------------------------------------


def fetch_descendant_tree(
    work_item_id: str,
    runner: Any | None = None,
    _seen: set[str] | None = None,
) -> dict[str, Any]:
    """Fetch the full descendant tree of a work item recursively.

    Returns a dict keyed by work item ID, each value containing:
      - ``id``: the work item ID
      - ``title``: short title
      - ``children``: list of descendant IDs (empty if leaf)

    Cycles are detected via ``_seen``; when a cycle is found the branch is
    pruned and a warning is logged.

    Arguments:
        work_item_id: The root work item ID.
        runner: Optional test runner (see ``_execute_subprocess``).
        _seen: Internal cycle-detection set (do not pass manually).
    """
    _seen = _seen or set()
    if work_item_id in _seen:
        logger.warning("Cycle detected at %s; pruning", work_item_id)
        return {work_item_id: {"id": work_item_id, "title": "", "children": []}}
    _seen.add(work_item_id)

    children_data = _wl_show_children(work_item_id, runner=runner)
    children_ids = [c["id"] for c in children_data] if children_data else []

    tree: dict[str, Any] = {}
    for child_id in children_ids:
        tree.update(fetch_descendant_tree(child_id, runner=runner, _seen=_seen))

    tree[work_item_id] = {
        "id": work_item_id,
        "title": _get_title_from_children(work_item_id, children_data),
        "children": children_ids,
    }
    return tree


def _wl_show_children(
    work_item_id: str,
    runner: Any | None = None,
) -> list[dict]:
    """Return the *direct* children of *work_item_id*.

    Uses ``wl list --parent <id> --json`` (direct children only). The earlier
    ``wl show <id> --children`` form returns the *full descendant set*, which
    would make grandchildren look like siblings; the tree helpers require
    direct children so recursion and coverage walks stay correct.

    ``--include-not-started`` is passed deliberately. ``wl list`` hides a child
    whose ``startOn`` lies in the future unless the flag is given, but a child
    gated by a run-not-before ``startOn`` is still a decomposition of its
    parent's acceptance criteria: excluding it would make the coverage review
    miss its ACs entirely and fail closed on an otherwise fully-covered parent
    (WL-0MXAW6WRD005TSV0).
    """
    cmd = [
        "wl", "list", "--parent", work_item_id,
        "--include-not-started", "--json",
    ]
    cmd[1:1] = resolve_worklog_flags(cmd)
    proc = _execute_subprocess(cmd, runner=runner)
    if proc.returncode != 0:
        logger.warning(
            "wl list children failed target=%s stderr=%s",
            work_item_id, proc.stderr,
        )
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        logger.warning(
            "wl list children invalid JSON target=%s", work_item_id
        )
        return []
    if isinstance(data, dict) and data.get("success") is False:
        logger.warning(
            "wl list children returned error target=%s", work_item_id
        )
        return []
    if not isinstance(data, dict):
        return []
    # Real ``wl list`` shape is ``workItems``; the ``children`` key is kept for
    # backward compatibility with callers that pass ``show --children`` data.
    items = data.get("workItems", data.get("children", []))
    return items if isinstance(items, list) else []


def _get_title_from_children(
    work_item_id: str,
    children_data: list[dict],
) -> str:
    """Extract the title from the first child, or fall back to the parent."""
    if children_data:
        return children_data[0].get("title", "")
    return ""


# ---------------------------------------------------------------------------
# Dependency ordering
# ---------------------------------------------------------------------------


def order_by_dependencies(
    children: list[dict],
    work_item_id: str,
    runner: Any | None = None,
) -> list[dict]:
    """Order child items by ``wl dep`` edges (topological), ties by listed order.

    Children that have dependencies are placed after their prerequisites.
    Siblings with no dependency relationship preserve their listed order.

    Arguments:
        children: List of child dicts from ``wl show --children --json``.
        work_item_id: The parent work item ID (for fetching dep edges).
        runner: Optional test runner.

    Returns:
        A new list of children in dependency-respecting order.
    """
    if not children:
        return []

    # Build dependency map: child_id -> set of prerequisite IDs.
    #
    # Two sources are merged:
    #   1. Parent-level edges (legacy shape) from ``_get_dep_edges`` — kept for
    #      callers/tests that pass synthetic edge dicts (targetId/prerequisiteId).
    #   2. Each child's *own* outbound edges from ``wl dep list <child>`` — the
    #      real worklog shape (``{"item":..., "inbound":[...], "outbound":[...]}``).
    #      Child-to-child edges live on the children, not the parent, so (2) is
    #      what makes real dependency ordering work.
    deps: dict[str, set[str]] = {}
    for edge in _get_dep_edges(work_item_id, runner=runner):
        target = edge.get("targetId") or edge.get("target")
        prereq = edge.get("prerequisiteId") or edge.get("prerequisite")
        if target and prereq:
            deps.setdefault(target, set()).add(prereq)

    for child in children:
        child_id = child.get("id")
        if not child_id:
            continue
        for prereq in _get_child_dependency_ids(child_id, runner=runner):
            deps.setdefault(child_id, set()).add(prereq)

    # Build reverse map: prerequisite_id -> set of child_ids that depend on it
    dependents: dict[str, set[str]] = defaultdict(set)
    for cid, prereqs in deps.items():
        for prereq in prereqs:
            dependents[prereq].add(cid)

    # Topological sort using Kahn's algorithm, preserving insertion order
    child_ids = [c["id"] for c in children]
    child_set = set(child_ids)
    in_degree: dict[str, int] = {cid: 0 for cid in child_ids}

    for cid, prereqs in deps.items():
        if cid in child_set:
            in_degree[cid] = len(prereqs & child_set)

    queue = deque()
    for cid in child_ids:
        if in_degree[cid] == 0:
            queue.append(cid)

    ordered_ids: list[str] = []
    while queue:
        cid = queue.popleft()
        ordered_ids.append(cid)
        # Find all children that depend on this cid
        for dependent in dependents.get(cid, set()):
            if dependent in child_set:
                in_degree[dependent] -= 1
                if in_degree[dependent] == 0:
                    queue.append(dependent)

    # Append any remaining (unresolvable due to cycles) in original order
    remaining = [cid for cid in child_ids if cid not in set(ordered_ids)]
    ordered_ids.extend(remaining)

    # Build ordered list of child dicts
    child_map = {c["id"]: c for c in children}
    return [child_map[cid] for cid in ordered_ids if cid in child_map]


def _get_dep_edges(
    work_item_id: str,
    runner: Any | None = None,
) -> list[dict]:
    """Call ``wl dep list <id> --json`` and return dependency edges."""
    cmd = ["wl", "dep", "list", work_item_id, "--json"]
    cmd[1:1] = resolve_worklog_flags(cmd)
    proc = _execute_subprocess(cmd, runner=runner)
    if proc.returncode != 0:
        logger.warning(
            "wl dep list failed target=%s stderr=%s",
            work_item_id, proc.stderr,
        )
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        logger.warning(
            "wl dep list invalid JSON target=%s", work_item_id
        )
        return []
    if isinstance(data, dict) and data.get("success") is False:
        logger.warning("wl dep list returned error target=%s", work_item_id)
        return []
    if isinstance(data, list):
        return data
    return data.get("dependencies", []) if isinstance(data, dict) else []


def _get_child_dependency_ids(
    child_id: str,
    runner: Any | None = None,
) -> list[str]:
    """Return the IDs of *child_id*'s outbound prerequisites.

    Calls ``wl dep list <child_id> --json`` and reads the real worklog shape::

        {"success": true, "item": "<id>", "inbound": [...], "outbound": [...]}

    Each ``outbound`` entry is a prerequisite the child depends on (its ``id``
    is the prerequisite's work-item ID). The legacy ``dependencies`` array
    shape is also accepted. Returns an empty list on any failure so ordering
    degrades gracefully to listed order.
    """
    cmd = ["wl", "dep", "list", child_id, "--json"]
    cmd[1:1] = resolve_worklog_flags(cmd)
    proc = _execute_subprocess(cmd, runner=runner)
    if proc.returncode != 0:
        logger.warning(
            "wl dep list (child) failed target=%s stderr=%s",
            child_id, proc.stderr,
        )
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        logger.warning("wl dep list (child) invalid JSON target=%s", child_id)
        return []
    if isinstance(data, dict) and data.get("success") is False:
        logger.warning("wl dep list (child) returned error target=%s", child_id)
        return []

    prereqs: list[str] = []

    if isinstance(data, dict) and isinstance(data.get("outbound"), list):
        # Real wl shape: each outbound entry's ``id`` is a prerequisite.
        for edge in data["outbound"]:
            if not isinstance(edge, dict):
                continue
            prereq = (
                edge.get("id")
                or edge.get("targetId")
                or edge.get("prerequisiteId")
            )
            if prereq:
                prereqs.append(prereq)
        return prereqs

    # Legacy array shape: {"targetId": <depending id>, "prerequisiteId": <prereq>}.
    legacy: list = []
    if isinstance(data, dict) and isinstance(data.get("dependencies"), list):
        legacy = data["dependencies"]
    elif isinstance(data, list):
        legacy = data
    for edge in legacy:
        if not isinstance(edge, dict):
            continue
        target = edge.get("targetId") or edge.get("target")
        if target and target != child_id:
            continue
        prereq = edge.get("prerequisiteId") or edge.get("prerequisite")
        if prereq:
            prereqs.append(prereq)
    return prereqs


# ---------------------------------------------------------------------------
# AC extraction
# ---------------------------------------------------------------------------

# Ordered-list AC marker: ``1. text`` or ``1) text`` (any number of digits).
_ORDERED_AC_RE = re.compile(r"^\d+[.)]\s+(.+)$")

# Fenced-code-block delimiter (````` or ``~~~``); the fence's content is not AC text.
_CODE_FENCE_RE = re.compile(r"^(```|~~~)")

# A lone list marker or a thematic break: an entry boundary, never AC text.
_AC_BOUNDARY_RE = re.compile(r"^(?:[-+*]|\d+[.)])$|^(?:[-*_]\s*){3,}$")

# A bare bold label line (``**Key Files:**`` / ``**Risks**:``): a bold span
# alone on the line, no list marker and no trailing prose. It labels the block
# that follows rather than stating a criterion, so it ends AC collection
# (WL-0MXAXO0PW002E4NT). A bold-led bullet (``- **Title.** text``) is unaffected
# because it starts with a marker, and a bold span followed by prose is a
# wrapped continuation line, not a label.
_BARE_BOLD_LABEL_RE = re.compile(r"^\*\*[^*]+\*\*:?\s*$")


def is_triage_generated_child(child: dict) -> bool:
    """Return True when *child* was auto-created by the ``triage`` skill.

    Triage-created children carry the ``test-failure`` tag (see
    ``skill/triage/scripts/check_or_create.py``). They are incident fixes
    re-parented from a failing-test scan, not a decomposition of the parent's
    acceptance criteria, so the AC-coverage review excludes them from the
    parent-vs-child comparison rather than treating their boilerplate ACs
    ("the test passes on latest ``dev``", "all related documentation is
    updated", "full project test suite passes") as uncovered parent
    requirements (AH-0MVWNR4XF007FX5T).

    The marker is the tag, not the ``[test-failure]`` title prefix, and not
    the child's status: a closed child is exempt only when it also carries the
    tag, so closing an uncovered feature child cannot weaken the gate.
    """
    tags = child.get("tags") or []
    if isinstance(tags, str):
        # Defensive: accept a comma-separated string as well as a list.
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    return TRIAGE_TAG in tags


def is_coverage_stub_child(child: dict) -> bool:
    """Return True when *child* was auto-created by the coverage review.

    Mirrors :func:`is_triage_generated_child`: the marker is the
    ``coverage-stub`` tag set by :func:`_create_coverage_child` via
    ``wl create --tags coverage-stub``, never the ``Close coverage gap:``
    title prefix and never the child's status. A comma-separated tags string
    is accepted defensively alongside a list.
    """
    tags = child.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    return COVERAGE_STUB_TAG in tags


def _append_marker_position(
    position: int,
    ac_count: int | None,
    positions: list[int],
    warnings: list[str],
) -> None:
    """Validate and collect one 1-based marker position."""
    if position < 1:
        warnings.append(
            f"parent AC marker position {position} is invalid (must be >= 1)"
        )
        return
    if ac_count is not None and position > ac_count:
        warnings.append(
            f"parent AC marker position {position} is out of range "
            f"(parent has {ac_count} acceptance criteria)"
        )
        return
    positions.append(position)


def parse_parent_ac_markers(
    description: str,
    ac_count: int | None = None,
) -> dict[str, Any]:
    """Parse declared parent-AC coverage from a child description.

    A planned child declares which of its parent's acceptance criteria it
    covers with a bold marker line anywhere in its description::

        **Covers parent AC:** 1, 4, 6

    The label is case-insensitive and tolerates an optional plural ``ACs`` and
    an optional colon inside or after the bold span. Tokens may be comma or
    whitespace separated, carry an optional ``AC`` prefix (``AC1`` / ``AC 4``),
    or be an inclusive numeric range with a hyphen or en dash (``1-3`` /
    ``1–3``, including spaced ``1 - 3``). Positions are **1-based indices into
    the parent's reviewed acceptance-criteria order** — the same order
    ``run_coverage_review()`` reports as ``parent_acs`` (table rows when the
    store is migrated, prose bullets otherwise), so one grammar works for
    both stores. Multiple marker lines are combined and positions are
    de-duplicated into sorted order.

    Out-of-range positions (``< 1`` or, when supplied, greater than
    ``ac_count``), invalid ranges and unparseable tokens are ignored with a
    ``warnings`` entry; valid siblings in the same marker still apply. An
    absent marker yields empty positions and no warnings, leaving the child on
    the historical prose-similarity path.

    Arguments:
        description: The child work item's description text.
        ac_count: Optional number of parent criteria. When supplied, a
            position greater than ``ac_count`` is ignored with a warning
            while valid siblings in the same marker still apply.

    Returns:
        A dict with ``positions`` (de-duplicated, sorted 1-based ints) and
        ``warnings`` (diagnostics for out-of-range or unparseable tokens).
        An absent marker yields empty positions and no warnings.
    """
    positions: list[int] = []
    warnings: list[str] = []
    if not isinstance(description, str) or not description:
        return {"positions": [], "warnings": []}

    for match in _PARENT_AC_MARKER_LABEL_RE.finditer(description):
        value = match.group(1)
        # Drop an optional ``AC`` prefix so ``AC1`` and ``AC 4`` become plain
        # numbers, and collapse spaced ranges (``1 - 3``) before tokenising.
        value = _MARKER_AC_PREFIX_RE.sub("", value)
        value = _MARKER_RANGE_RE.sub(r"\1-\2", value)
        for chunk in value.split(","):
            for raw_token in chunk.split():
                token = raw_token.strip(".;")
                if not token:
                    continue
                range_match = re.fullmatch(r"(\d+)-(\d+)", token)
                if range_match:
                    start, end = (
                        int(range_match.group(1)),
                        int(range_match.group(2)),
                    )
                    if start > end or start < 1:
                        warnings.append(
                            f"invalid parent AC marker range: {raw_token!r}"
                        )
                        continue
                    for position in range(start, end + 1):
                        _append_marker_position(
                            position, ac_count, positions, warnings
                        )
                elif re.fullmatch(r"\d+", token):
                    _append_marker_position(
                        int(token), ac_count, positions, warnings
                    )
                else:
                    warnings.append(
                        f"unparseable parent AC marker token: {raw_token!r}"
                    )

    return {"positions": sorted(set(positions)), "warnings": warnings}


def extract_acceptance_criteria(description: str) -> list[str]:
    """Extract acceptance criteria entries from a work item description.

    Looks for a section header matching ``## Acceptance Criteria`` (case-insensitive)
    and collects list entries until the next section header (``##``) or end of
    content. Both markdown bullets (``- `` / ``+ ``) and ordered-list items
    (``1. `` / ``1) ``) are recognised; bullets and numbers interleave in
    document order of appearance.

    Strips the leading list marker (``- `` / ``+ `` or the trailing ``digits.)``
    plus whitespace) and surrounding whitespace from each entry. Text after an
    ordered-list marker is kept verbatim, so bold-led items such as
    ``1. **Title.** text`` yield ``**Title.** text``; an unwrapped single-line
    entry is returned exactly as written.

    **Continuation joining (hard-wrapped bullets).** Only *top-level* list
    items start an AC: a marker indented deeper than the first AC marker is
    nested detail inside an AC item (a sub-list or explanatory bullet), not an
    AC itself, and its text is never appended to the parent AC. A line with no
    list marker (a wrapped continuation line) that is not blank, not a heading,
    not a table row, and not inside a fenced code block is appended to the
    open AC, so a bullet hard-wrapped over N physical lines yields exactly one
    complete AC. Continuation lines are joined with a single space, except
    where the accumulated text ends with a hyphen attached to the preceding
    word (``high-`` + ``priority``), which is rejoined without a space; a
    hyphen preceded by whitespace (``text -``) keeps the separating space.
    Joined entries have intra-entry whitespace collapsed to single spaces.

    **Entry boundaries.** An AC entry is flushed by the next top-level list
    marker, by a blank line, by a heading, by a table row, by a code fence, by
    a lone list marker or thematic break, or by the end of the section. Text
    after a blank line is therefore never merged into the preceding AC.

    **Labelled blocks.** A bare bold label line (``**Key Files:**`` — a bold
    span alone on the line, with no list marker and no trailing prose) ends the
    AC section: the open entry is flushed and the label's bullet list is not
    collected. The ``**Key Files:**`` convention places a source-file list
    inside the prose AC section, and those file paths are formatting, not
    requirements. The boundary is label-agnostic (``**Risks:**``,
    ``**Open Questions:**`` and any other bare bold label behave the same) and
    conservative: only a bold span that is the whole line counts, so a
    bold-led bullet (``- **Title.** text``) and a bold span followed by prose
    both stay inside their AC. AC collection resumes at a later
    ``## Acceptance Criteria`` heading.

    **Ignored content.** Fenced code-block lines, markdown table rows, and
    lone list markers / thematic breaks are never appended to an AC.

    Arguments:
        description: The work item description text.

    Returns:
        A list of AC strings (empty list if no section found).
    """
    lines = description.split("\n")
    acs: list[str] = []
    in_ac_section = False
    in_code_fence = False
    # Leading-whitespace depth of the first AC marker; any marker indented
    # deeper is nested detail under an AC item, not a top-level AC.
    base_indent: int | None = None
    # Lines accumulated for the AC entry currently being built (its first line
    # plus any wrapped continuation lines).
    pending: list[str] = []

    def _flush() -> None:
        """Close the pending AC entry, if any."""
        if not pending:
            return
        acs.append(_join_ac_continuations(pending))
        pending.clear()

    for line in lines:
        stripped = line.strip()
        # Check for the AC section header
        if re.match(r"^#+\s+Acceptance\s+Criteria", stripped, re.IGNORECASE):
            # A repeated header terminates any open entry and re-enters.
            _flush()
            in_ac_section = True
            in_code_fence = False
            continue
        if not in_ac_section:
            continue
        # Fenced code blocks are not AC text (and end the open entry).
        if _CODE_FENCE_RE.match(stripped):
            _flush()
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue
        # Exit the section if we hit another heading
        if re.match(r"^##\s+", stripped):
            break
        if not stripped:
            # A blank line terminates the current AC entry.
            _flush()
            continue
        if stripped.startswith("|"):
            # Markdown table row: not AC text, and ends the open entry.
            _flush()
            continue
        if _AC_BOUNDARY_RE.match(stripped):
            # A lone list marker or thematic break: ends the open entry and is
            # itself not AC text.
            _flush()
            continue
        if _BARE_BOLD_LABEL_RE.match(stripped):
            # A bare bold label introduces a labelled block (``**Key Files:**``),
            # not a criterion: flush the open entry and leave the section so the
            # label's bullets are never collected. A later repeated AC heading
            # re-enters the section.
            _flush()
            in_ac_section = False
            continue
        if re.match(r"^#+\s", stripped):
            # Deeper heading inside the section: ends the open entry.
            _flush()
            continue
        # Collect AC entries: markdown bullets and ordered-list items
        ac_text = _strip_ac_list_marker(stripped)
        if ac_text:
            indent = len(line) - len(line.lstrip())
            if base_indent is None:
                base_indent = indent
            _flush()
            if indent > base_indent:
                # Deeper-indented marker: nested detail under an AC item.
                # It is not an AC and its text must not join the parent AC.
                continue
            pending.append(ac_text)
            continue
        # Unmarked continuation line: append it to the open AC entry.
        if pending:
            pending.append(stripped)

    _flush()
    return acs


def _join_ac_continuations(parts: list[str]) -> str:
    """Join an AC's first line with its wrapped continuation lines.

    Continuation lines are separated by a single space, except when the text
    accumulated so far ends with a hyphen attached to the preceding word
    (``high-`` + ``priority``), where the parts are rejoined without a space.
    Multi-line entries have intra-entry whitespace collapsed to single spaces;
    a single-line entry is returned unchanged so pre-existing behaviour is
    preserved byte for byte.
    """
    if len(parts) == 1:
        return parts[0]
    joined = parts[0]
    for part in parts[1:]:
        if len(joined) > 1 and joined.endswith("-") and not joined[-2].isspace():
            joined += part
        else:
            joined += " " + part
    return re.sub(r"\s+", " ", joined).strip()


def has_acceptance_criteria_section(description: str) -> bool:
    """Return True when *description* contains an AC section header."""
    return bool(
        re.search(
            r"^#+\s+Acceptance\s+Criteria",
            description,
            re.MULTILINE | re.IGNORECASE,
        )
    )


def _strip_ac_list_marker(stripped: str) -> str:
    """Strip a markdown bullet or ordered-list marker from an AC line.

    Returns the entry text with surrounding whitespace trimmed, or an empty
    string when the line is not a bullet / ordered-list entry.
    """
    for marker in ("- ", "+ "):
        if stripped.startswith(marker):
            return stripped[len(marker):].strip()
    match = _ORDERED_AC_RE.match(stripped)
    if match:
        return match.group(1).strip()
    return ""



def _fetch_item_description(
    work_item_id: str,
    runner: Any | None = None,
    worklog_dir: str | None = None,
) -> str | None:
    """Fetch a work item's description via ``wl show``.

    ``worklog_dir`` pins the store explicitly (highest precedence, mirroring
    ``audit_runner._run_wl``); when omitted the prefix-to-sibling
    ``resolve_worklog_flags`` scan is used.

    Returns the description string, or ``None`` when the fetch fails, the
    payload is not valid JSON, or the item reports an error.
    """
    cmd = ["wl", "show", work_item_id, "--json"]
    if worklog_dir is not None:
        cmd[1:1] = ["--worklog-dir", worklog_dir]
    else:
        cmd[1:1] = resolve_worklog_flags(cmd)
    proc = _execute_subprocess(cmd, runner=runner)
    if proc.returncode != 0:
        logger.warning(
            "wl show failed for AC extraction target=%s", work_item_id
        )
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        logger.warning(
            "wl show invalid JSON for AC extraction target=%s", work_item_id
        )
        return None
    if isinstance(data, dict) and data.get("success") is False:
        logger.warning(
            "wl show returned error for AC extraction target=%s", work_item_id
        )
        return None
    description = data.get("workItem", {}).get("description", "")
    if not isinstance(description, str):
        return None
    return description


def extract_acs_from_item(
    work_item_id: str,
    runner: Any | None = None,
) -> list[str]:
    """Extract AC texts from a work item through the shared AC reader.

    Delegates to :func:`fetch_acceptance_criteria`, so a migrated store is read
    from the ``acceptance_criteria`` table (``wl ac show <id> --json``) and a
    pre-migration store falls back to the description prose. Only the criterion
    text is returned because some callers compare strings; callers that need
    row identity or status use :func:`fetch_acceptance_criteria`, which the
    coverage review does so it can match criteria by id and honour status.
    """
    return [
        row["text"]
        for row in fetch_acceptance_criteria(work_item_id, runner=runner)
        if isinstance(row.get("text"), str)
    ]


def _normalise_ac_table_row(row: dict[str, Any]) -> dict[str, Any]:
    """Map a ``wl ac show`` CLI row onto the reader-level row shape.

    The producer serialises camelCase field names (``originalText``,
    ``modificationJustification``, ``workItemId``); skills read the snake_case
    names documented on :func:`fetch_acceptance_criteria`. Both spellings are
    accepted so a payload that already uses the reader names also works.
    """
    return {
        "id": row.get("id"),
        "text": row.get("text"),
        "position": row.get("position"),
        "status": row.get("status"),
        "original_text": row.get("originalText", row.get("original_text")),
        "justification": row.get(
            "modificationJustification", row.get("justification")
        ),
        "work_item_id": row.get("workItemId", row.get("work_item_id")),
    }


def _parse_ac_table_response(proc: Any) -> list[dict[str, Any]] | None:
    """Parse a ``wl ac show --json`` process into normalised rows.

    Returns ``None`` when the table is unreadable — a non-zero exit, non-JSON
    output, an ``{"success": false}`` payload, or a JSON document with no
    criteria list. Returns an empty list for a readable table with no rows.
    Both accepted JSON shapes are tolerated: an object carrying ``criteria``
    and a bare array of rows.

    Rows whose ``text`` is not a string are dropped: they cannot be compared
    by the coverage helpers, and a payload with no usable row degrades to the
    prose fallback rather than raising.
    """
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict) and data.get("success") is False:
        return None
    if isinstance(data, list):
        rows: Any = data
    elif isinstance(data, dict):
        rows = data.get("criteria")
    else:
        return None
    if not isinstance(rows, list):
        return None
    return [
        _normalise_ac_table_row(row)
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("text"), str)
    ]


def fetch_acceptance_criteria(
    work_item_id: str,
    runner: Any | None = None,
    worklog_dir: str | None = None,
    prose_fallback: bool = True,
) -> list[dict[str, Any]]:
    """Read a work item's acceptance criteria, table first, prose fallback.

    Reads the worklog ``acceptance_criteria`` table through
    ``wl ac show <id> --json`` (with the usual ``resolve_worklog_flags``
    injection) so every criterion arrives as an addressable row:

    ``id``, ``text``, ``position``, ``status``, ``original_text``,
    ``justification``, ``work_item_id`` and ``source``.

    ``status`` is the table's vocabulary (``met``, ``unmet``, ``partial`` or
    ``modified``); a ``modified`` row carries the pre-change wording in
    ``original_text`` and the reason in ``justification``.

    **Prose fallback.** A store that has not run ``wl doctor upgrade`` has no
    ``ac`` command, and an item may have no rows even after migration. When the
    CLI is unavailable (unknown subcommand / non-zero exit), returns non-JSON,
    reports ``{"success": false}``, or returns an empty table, the reader falls
    back to :func:`extract_acceptance_criteria` over the item's description —
    the documented legacy path — and marks every row ``source="prose"`` with
    the table-only fields (``id``, ``status``, ``original_text``,
    ``justification``) set to ``None``.

    The reader is **read-only**: it never writes to the acceptance-criteria
    table (or any other worklog state).

    Arguments:
        work_item_id: The work item whose criteria to read.
        runner: Optional test runner (see ``_execute_subprocess``).
        worklog_dir: Optional explicit ``--worklog-dir`` target. When omitted
            the store is resolved from the item id (the shared
            ``resolve_worklog_flags`` scan).
        prose_fallback: When ``False`` the description-prose fallback is
            skipped and an unreadable/empty table yields ``[]`` — a caller
            that already holds the description (e.g. the audit, which keeps
            its own prose parser) can avoid a duplicate ``wl show``.

    Returns:
        One row per criterion in criterion order, or an empty list when
        neither the table nor the prose section yields criteria.
    """
    cmd = ["wl", "ac", "show", work_item_id, "--json"]
    if worklog_dir is not None:
        cmd[1:1] = ["--worklog-dir", worklog_dir]
    else:
        cmd[1:1] = resolve_worklog_flags(cmd)
    proc = _execute_subprocess(cmd, runner=runner)

    table_rows = _parse_ac_table_response(proc)
    if table_rows:
        for row in table_rows:
            row["source"] = AC_SOURCE_TABLE
        return table_rows

    if not prose_fallback:
        return []

    logger.debug(
        "acceptance-criteria table unavailable target=%s; using prose fallback",
        work_item_id,
    )
    description = _fetch_item_description(
        work_item_id, runner=runner, worklog_dir=worklog_dir,
    )
    if description is None:
        return []
    return [
        {
            "id": None,
            "text": text,
            "position": position,
            "status": None,
            "original_text": None,
            "justification": None,
            "work_item_id": work_item_id,
            "source": AC_SOURCE_PROSE,
        }
        for position, text in enumerate(
            extract_acceptance_criteria(description)
        )
    ]


# ---------------------------------------------------------------------------
# Coverage computation
# ---------------------------------------------------------------------------


def _normalise_criterion(entry: Any) -> dict[str, Any] | None:
    """Coerce one coverage input entry into a criterion row.

    The coverage helpers accept either the legacy plain-string criterion or a
    structured row from :func:`fetch_acceptance_criteria`. A string becomes a
    prose row (``id``/``status`` ``None``); a dict is returned in the reader
    shape so identity and status survive. Any other type is dropped.
    """
    if isinstance(entry, str):
        return {
            "id": None,
            "text": entry,
            "status": None,
            "original_text": None,
            "justification": None,
            "work_item_id": None,
            "source": AC_SOURCE_PROSE,
        }
    if not isinstance(entry, dict):
        return None
    text = entry.get("text")
    row_id = entry.get("id")
    source = entry.get("source")
    if not source:
        source = AC_SOURCE_TABLE if row_id else AC_SOURCE_PROSE
    return {
        "id": row_id,
        "text": text if isinstance(text, str) else "",
        "status": entry.get("status"),
        "original_text": entry.get("original_text"),
        "justification": entry.get("justification"),
        "work_item_id": entry.get("work_item_id"),
        "source": source,
    }


def _normalise_criteria(entries: Any) -> list[dict[str, Any]]:
    """Normalise a criterion list (strings and/or rows) into rows."""
    if not entries:
        return []
    return [
        row
        for row in (_normalise_criterion(entry) for entry in entries)
        if row is not None
    ]


def _side_is_table_backed(rows: list[dict[str, Any]]) -> bool:
    """True when every criterion on a side is a table row with an id.

    An empty side is **not** table-backed: there is nothing to identify and the
    similarity path is a harmless no-op. A prose row has ``id=None``, so a
    mixed or prose side always takes the similarity path.
    """
    return bool(rows) and all(row.get("id") is not None for row in rows)


def _identity_text(text: str) -> str:
    """Normalise wording for verbatim identity (not fuzzy) comparison."""
    return re.sub(r"\s+", " ", text).strip().casefold()


def _criterion_identity_keys(row: dict[str, Any]) -> set[tuple[str, str]]:
    """Identity keys for a criterion row.

    A table row is identified by its stable ``id``. Its current wording — and,
    for a ``modified`` row, the preserved original wording — are also identity
    keys, so a criterion carried verbatim into a child still matches its parent
    without falling back to fuzzy similarity.
    """
    keys: set[tuple[str, str]] = set()
    row_id = row.get("id")
    if row_id:
        keys.add(("id", str(row_id)))
    for value in (row.get("text"), row.get("original_text")):
        if isinstance(value, str) and value.strip():
            keys.add(("text", _identity_text(value)))
    return keys


def _rows_share_identity(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """True when two table rows identify the same criterion."""
    return bool(_criterion_identity_keys(a) & _criterion_identity_keys(b))


def compute_coverage(
    parent_acs: Any,
    child_acs_list: Any,
    similarity_threshold: float = 0.4,
    precovered: dict[int, list[int]] | None = None,
) -> dict[str, Any]:
    """Compute whether child ACs collectively cover parent ACs.

    Accepts either the legacy plain-string criteria or the structured rows
    returned by :func:`fetch_acceptance_criteria` for either side.

    - **Both sides table-backed** — parent and child criteria are compared by
      row identity (stable ``id``, plus verbatim wording), never by fuzzy
      similarity. A child row carrying the parent row's id covers it regardless
      of wording.
    - **Either side prose** — the historical Jaccard comparison over criterion
      text is used unchanged (``similarity_threshold``).

    A parent criterion whose table ``status`` is ``met`` is never reported as an
    uncovered gap: status is advisory, so it can only remove a gap.

    Arguments:
        parent_acs: Parent criteria — strings or table rows.
        child_acs_list: One list of criteria (strings or rows) per child.
        similarity_threshold: Minimum Jaccard similarity to consider a prose AC
            covered (0.0–1.0). Defaults to 0.4.
        precovered: Optional mapping of 0-based parent criterion index to the
            child AC indices already known to cover it (parent-AC markers
            pre-seed these entries before the similarity comparison runs).

    Returns:
        A dict with:
          - ``coverage_map``: dict mapping each parent AC index to the
            list of child AC indices that cover it (may be empty).
          - ``uncovered``: list of parent AC texts with no covering child AC.
          - ``fully_covered``: bool — True if every parent AC is covered.
          - ``coverage_pct``: float — percentage of parent ACs covered.
          - ``met_criteria``: parent rows already ``met`` (never gaps).
          - ``uncovered_indices``: parent indices without a covering child.
    """
    parent_rows = _normalise_criteria(parent_acs)
    if not parent_rows:
        return {
            "coverage_map": {},
            "uncovered": [],
            "fully_covered": True,
            "coverage_pct": 100.0,
            "met_criteria": [],
            "uncovered_indices": [],
        }

    parent_table = _side_is_table_backed(parent_rows)
    precovered = precovered or {}
    coverage_map: dict[int, list[int]] = {}
    uncovered: list[str] = []
    met_criteria: list[dict[str, Any]] = []

    for p_idx, parent_row in enumerate(parent_rows):
        # Marker-declared coverage is trusted over wording, so pre-seed the
        # covering child indices before the similarity comparison runs.
        covered_by: list[int] = list(precovered.get(p_idx, []))

        if parent_table and parent_row.get("status") == "met":
            met_criteria.append(
                {
                    "id": parent_row.get("id"),
                    "text": parent_row["text"],
                    "status": "met",
                    "work_item_id": parent_row.get("work_item_id"),
                }
            )
            coverage_map[p_idx] = covered_by
            continue

        if not covered_by:
            for c_idx, child_acs in enumerate(child_acs_list):
                child_rows = _normalise_criteria(child_acs)
                child_table = _side_is_table_backed(child_rows)
                for child_row in child_rows:
                    if parent_table and child_table:
                        if _rows_share_identity(parent_row, child_row):
                            covered_by.append(c_idx)
                            break
                    else:
                        score = jaccard_similarity(
                            parent_row["text"], child_row["text"]
                        )
                        if score >= similarity_threshold:
                            covered_by.append(c_idx)
                            break

        coverage_map[p_idx] = covered_by
        if not covered_by:
            uncovered.append(parent_row["text"])

    coverage_pct = (
        (len(parent_rows) - len(uncovered)) / len(parent_rows)
    ) * 100

    return {
        "coverage_map": coverage_map,
        "uncovered": uncovered,
        "fully_covered": len(uncovered) == 0,
        "coverage_pct": coverage_pct,
        "met_criteria": met_criteria,
        "uncovered_indices": [
            index
            for index in range(len(parent_rows))
            if not coverage_map.get(index)
        ],
    }


def jaccard_similarity(a: str, b: str) -> float:
    """Compute Jaccard similarity between two strings using word tokens.

    Tokens are the ``\\b\\w+\\b`` matches of the lowercased strings, so
    punctuation and markdown markers are stripped and word order/repetition
    are ignored. Similarity is ``|A ∩ B| / |A ∪ B|``.

    Arguments:
        a: First string.
        b: Second string.

    Returns:
        A float in [0.0, 1.0].
    """
    def _tokens(s: str) -> set[str]:
        return set(re.findall(r"\b\w+\b", s.lower()))

    ta = _tokens(a)
    tb = _tokens(b)

    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0

    intersection = ta & tb
    union = ta | tb
    return len(intersection) / len(union) if union else 0.0


# ---------------------------------------------------------------------------
# Gap resolution
# ---------------------------------------------------------------------------


def resolve_coverage_gaps(
    parent_ac: Any,
    child_acs: Any,
    similarity_threshold: float = 0.85,
) -> dict[str, Any]:
    """Check whether a single parent AC can be auto-closed via a child AC.

    When **both** the parent criterion and every child criterion are table rows
    (``id`` present), the gap is resolved only by row identity (stable ``id``,
    plus verbatim wording). Fuzzy similarity is not consulted, so a re-worded
    criterion is surfaced for a human instead of being silently auto-closed.

    When either side is prose (a plain string, or a row with no ``id``), the
    historical similarity rule applies unchanged: an unambiguous gap is one
    where a child AC is a very close match (at or above ``similarity_threshold``)
    to the uncovered parent AC.

    Arguments:
        parent_ac: The uncovered parent criterion — a string or a table row.
        child_acs: All child criteria (flat list of strings or table rows).
        similarity_threshold: Threshold for the prose "unambiguous" match
            (higher than the general coverage threshold). Defaults to 0.85.

    Returns:
        A dict with:
          - ``resolved``: bool — True if an unambiguous match was found.
          - ``matched_child_ac``: str or None — the matching child criterion.
          - ``matched_child_id``: str or None — the child row id, if any.
          - ``match_score``: float — similarity score (0.0–1.0); ``1.0`` for an
            identity match.
          - ``match_kind``: ``"identity"`` or ``"similarity"``.
          - ``conflict``: bool — True if the gap cannot be resolved.
    """
    parent_row = _normalise_criterion(parent_ac)
    child_rows = _normalise_criteria(child_acs)
    parent_text = parent_row["text"] if parent_row else ""

    if (
        parent_row is not None
        and _side_is_table_backed([parent_row])
        and _side_is_table_backed(child_rows)
    ):
        for child_row in child_rows:
            if _rows_share_identity(parent_row, child_row):
                return {
                    "resolved": True,
                    "matched_child_ac": child_row["text"],
                    "matched_child_id": child_row.get("id"),
                    "match_score": 1.0,
                    "match_kind": "identity",
                    "conflict": False,
                }

        best_score = max(
            (
                jaccard_similarity(parent_text, child_row["text"])
                for child_row in child_rows
            ),
            default=0.0,
        )
        return {
            "resolved": False,
            "matched_child_ac": None,
            "matched_child_id": None,
            "match_score": best_score,
            "match_kind": "identity",
            # Any wording overlap is a conflict worth surfacing, even though it
            # cannot auto-close a table-backed gap.
            "conflict": best_score > 0.0,
        }

    best_score = 0.0
    best_match: str | None = None

    for child_row in child_rows:
        score = jaccard_similarity(parent_text, child_row["text"])
        if score > best_score:
            best_score = score
            best_match = child_row["text"]

    if best_score >= similarity_threshold:
        return {
            "resolved": True,
            "matched_child_ac": best_match,
            "matched_child_id": None,
            "match_score": best_score,
            "match_kind": "similarity",
            "conflict": False,
        }

    return {
        "resolved": False,
        "matched_child_ac": None,
        "matched_child_id": None,
        "match_score": best_score,
        "match_kind": "similarity",
        "conflict": best_score > 0.0,  # partial match = potential conflict
    }


# ---------------------------------------------------------------------------
# Full coverage review (orchestrator)
# ---------------------------------------------------------------------------


def _modified_criteria_entries(
    groups: list[tuple[str, str, list[dict[str, Any]]]],
) -> list[dict[str, Any]]:
    """Collect ``modified`` rows for the review result.

    *groups* is ``(role, work_item_id, rows)``; each ``modified`` row is
    surfaced with its preserved ``original_text`` and the ``justification`` so
    the deviation is visible to the reviewer (per-criterion status is advisory
    and never gates the review).
    """
    entries: list[dict[str, Any]] = []
    for role, work_item_id, rows in groups:
        for row in rows:
            if row.get("status") != "modified":
                continue
            entries.append(
                {
                    "role": role,
                    "work_item_id": work_item_id,
                    "id": row.get("id"),
                    "text": row.get("text"),
                    "original_text": row.get("original_text"),
                    "justification": row.get("justification"),
                }
            )
    return entries


def run_coverage_review(
    work_item_id: str,
    runner: Any | None = None,
) -> dict[str, Any]:
    """Run a full AC coverage review for a work item and its children.

    Orchestrates tree fetch, dependency ordering, AC extraction, coverage
    computation, and gap resolution to produce a comprehensive coverage
    report.

    Arguments:
        work_item_id: The work item to review (parent node).
        runner: Optional test runner.

    Returns:
        A dict with:
          - ``work_item_id``: the reviewed work item
          - ``parent_acs``: parent criterion texts, in reviewed order
          - ``child_summary``: list of dicts with child ID, title, AC count
            and an ``excluded`` flag (triage-generated children are listed
            but not compared)
          - ``excluded_children``: triage-generated children left out of the
            AC comparison (``id``/``title``/``reason``), kept for the audit
            trail
          - ``stub_children``: generated ``coverage-stub`` children, reported
            separately from real children (``id``/``title``/``reason``); they
            are excluded from the AC comparison and never advance the parent
          - ``coverage``: result from ``compute_coverage``
          - ``resolved_gaps``: list of gap resolutions (from ``resolve_coverage_gaps``)
          - ``unresolvable_conflicts``: list of conflict descriptions
          - ``modified_criteria``: every ``modified`` parent/child criterion
            with its ``original_text`` and ``justification``
          - ``marker_coverage``: per-child parent-AC marker mappings
            (``child_id``, 1-based ``positions``, ``warnings``) for the audit
            trail; positions are pre-seeded as covered before comparison
          - ``warnings``: non-fatal diagnostics (e.g. an unparseable AC section)
          - ``recommendation``: one of ``"proceed"``, ``"auto_close"``, or ``"stop"``

    Criteria are read through :func:`fetch_acceptance_criteria`, so a migrated
    store is compared by row identity and an un-migrated one keeps the prose
    similarity behaviour (see :func:`compute_coverage`).

    **Parent-AC coverage markers.** Each evaluated child description is parsed
    with :func:`parse_parent_ac_markers` for the ``**Covers parent AC:**``
    contract: positions are 1-based indices into the ``parent_acs`` order this
    review reports (table rows when migrated, prose bullets otherwise), and
    marked positions are pre-seeded as covered before :func:`compute_coverage`
    regardless of prose similarity. Per-child mappings and marker warnings are
    reported in ``marker_coverage``; warnings are also appended to
    ``warnings`` prefixed with the child id. Generated ``coverage-stub``
    children are excluded from the comparison, reported separately in
    ``stub_children``, and never advance the parent.

    Fails closed: when the parent has an ``## Acceptance Criteria`` section but
    no AC entries could be parsed, the recommendation is ``"stop"`` (with a
    warning) instead of a vacuous ``fully_covered: true``. An absent or empty
    AC section is not a failure and keeps the historical behaviour.
    """
    # Read the parent criteria through the shared reader: table rows when the
    # store is migrated, prose fallback otherwise. The description is only
    # fetched for the fail-closed AC-section check when the criteria came from
    # prose (or none were found), so a migrated store costs one query.
    parent_rows = fetch_acceptance_criteria(work_item_id, runner=runner)
    parent_acs = [row["text"] for row in parent_rows]
    parent_description: str | None = None
    if not parent_rows or any(
        row.get("source") == AC_SOURCE_PROSE for row in parent_rows
    ):
        parent_description = _fetch_item_description(work_item_id, runner=runner)
    ac_section_present = bool(
        parent_description
        and has_acceptance_criteria_section(parent_description)
    )

    # Fail closed: an AC section that exists but yields nothing parseable is
    # an extraction failure, not proof of coverage.
    warnings: list[str] = []
    ac_section_unparseable = ac_section_present and not parent_acs

    modified_criteria = _modified_criteria_entries(
        [("parent", work_item_id, parent_rows)]
    )

    # Fetch children
    children_data = _wl_show_children(work_item_id, runner=runner)
    if not children_data:
        if ac_section_unparseable:
            return _fail_closed_review(
                work_item_id,
                [],
                warnings,
                AC_SECTION_UNPARSEABLE_MESSAGE,
                modified_criteria=modified_criteria,
            )
        return {
            "work_item_id": work_item_id,
            "parent_acs": parent_acs,
            "child_summary": [],
            "excluded_children": [],
            "stub_children": [],
            "coverage": {
                "coverage_map": {},
                "uncovered": [],
                "fully_covered": True,
                "coverage_pct": 100.0,
            },
            "resolved_gaps": [],
            "unresolvable_conflicts": [],
            "modified_criteria": modified_criteria,
            "marker_coverage": [],
            "warnings": warnings,
            "recommendation": "proceed",
        }

    # Order children by dependencies
    ordered_children = order_by_dependencies(children_data, work_item_id, runner=runner)

    # Partition children. Triage-generated children (tagged ``test-failure``)
    # are incident fixes re-parented from elsewhere, not a decomposition of
    # this item's ACs, so they are excluded from the AC-coverage comparison
    # (AH-0MVWNR4XF007FX5T). Only the tag exempts a child, never its status: a
    # closed tag-less feature child still takes part and cannot weaken the
    # gate.
    excluded_children: list[dict] = []
    stub_children_raw: list[dict] = []
    evaluated_children: list[dict] = []
    for child in ordered_children:
        if is_triage_generated_child(child):
            excluded_children.append(child)
        elif is_coverage_stub_child(child):
            stub_children_raw.append(child)
        else:
            evaluated_children.append(child)

    # Extract child ACs (evaluated children only) and build the summary for
    # every direct child, so exempt children stay visible in the audit trail.
    child_acs_flat: list[dict[str, Any]] = []
    child_acs_list: list[list[dict[str, Any]]] = []
    child_summary: list[dict] = []
    marker_coverage: list[dict[str, Any]] = []
    #: 0-based parent index -> child AC indices pre-seeded as covering it.
    precovered: dict[int, list[int]] = {}

    evaluated_ids = {c["id"] for c in evaluated_children}
    for child in ordered_children:
        cid = child["id"]
        if cid in evaluated_ids:
            c_idx = len(child_acs_list)
            c_acs = fetch_acceptance_criteria(cid, runner=runner)
            child_acs_list.append(c_acs)
            child_acs_flat.extend(c_acs)
            modified_criteria.extend(
                _modified_criteria_entries([("child", cid, c_acs)])
            )
            child_description = _fetch_item_description(cid, runner=runner)
            marker_result = parse_parent_ac_markers(
                child_description or "", ac_count=len(parent_rows)
            )
            if marker_result["positions"] or marker_result["warnings"]:
                marker_coverage.append({
                    "child_id": cid,
                    "positions": marker_result["positions"],
                    "warnings": marker_result["warnings"],
                })
                for position in marker_result["positions"]:
                    precovered.setdefault(position - 1, []).append(c_idx)
                for warning in marker_result["warnings"]:
                    warnings.append(f"{cid}: {warning}")
            child_summary.append({
                "id": cid,
                "title": child.get("title", ""),
                "ac_count": len(c_acs),
                "excluded": False,
            })
        else:
            exclusion_reason = (
                COVERAGE_STUB_EXCLUSION_REASON
                if is_coverage_stub_child(child)
                else TRIAGE_EXCLUSION_REASON
            )
            child_summary.append({
                "id": cid,
                "title": child.get("title", ""),
                "ac_count": 0,
                "excluded": True,
                "exclusion_reason": exclusion_reason,
            })

    excluded_summary = [
        {
            "id": child["id"],
            "title": child.get("title", ""),
            "reason": TRIAGE_EXCLUSION_REASON,
        }
        for child in excluded_children
    ]

    stub_summary = [
        {
            "id": child["id"],
            "title": child.get("title", ""),
            "reason": COVERAGE_STUB_EXCLUSION_REASON,
        }
        for child in stub_children_raw
    ]

    if ac_section_unparseable:
        result = _fail_closed_review(
            work_item_id,
            child_summary,
            warnings,
            AC_SECTION_UNPARSEABLE_MESSAGE,
            excluded_children=excluded_summary,
            stub_children=stub_summary,
            modified_criteria=modified_criteria,
            marker_coverage=marker_coverage,
        )
        return result

    # When every direct child is exempt there is no decomposition left to
    # check, so coverage is vacuously complete — the same outcome as a parent
    # with no children. This is what lets a parent whose only children are
    # reparented triage items reach ``plan_complete`` (AC1). A stub-only child
    # set is NOT vacuously complete: generated stubs are not planned work, so
    # the review reports them and stops instead of proceeding.
    if not evaluated_children:
        if stub_summary:
            return {
                "work_item_id": work_item_id,
                "parent_acs": parent_acs,
                "child_summary": child_summary,
                "excluded_children": excluded_summary,
                "stub_children": stub_summary,
                "coverage": compute_coverage(parent_rows, []),
                "resolved_gaps": [],
                "unresolvable_conflicts": [COVERAGE_STUB_PENDING_MESSAGE],
                "modified_criteria": modified_criteria,
                "marker_coverage": marker_coverage,
                "warnings": warnings,
                "recommendation": "stop",
            }
        return {
            "work_item_id": work_item_id,
            "parent_acs": parent_acs,
            "child_summary": child_summary,
            "excluded_children": excluded_summary,
            "stub_children": stub_summary,
            "coverage": {
                "coverage_map": {},
                "uncovered": [],
                "fully_covered": True,
                "coverage_pct": 100.0,
            },
            "resolved_gaps": [],
            "unresolvable_conflicts": [],
            "modified_criteria": modified_criteria,
            "marker_coverage": marker_coverage,
            "warnings": warnings,
            "recommendation": "proceed",
        }

    # Compute coverage. Marker-declared coverage is pre-seeded so a marked
    # parent AC counts as covered independent of the child's wording.
    coverage = compute_coverage(
        parent_rows, child_acs_list, precovered=precovered
    )

    # Resolve gaps. ``compute_coverage`` already treats ``met`` parent criteria
    # as satisfied and id-matched table rows as covered; only the remaining
    # indices need gap resolution.
    resolved_gaps: list[dict] = []
    unresolvable_conflicts: list[str] = []

    for p_idx, parent_row in enumerate(parent_rows):
        if coverage["coverage_map"].get(p_idx):
            continue
        if parent_row.get("status") == "met":
            continue
        parent_ac = parent_row["text"]
        gap_result = resolve_coverage_gaps(
            parent_row,
            child_acs_flat,
            similarity_threshold=AUTO_CLOSE_SIMILARITY_THRESHOLD,
        )
        if gap_result["resolved"]:
            resolved_gaps.append({
                "parent_ac": parent_ac,
                "parent_criterion_id": parent_row.get("id"),
                "matched_child_ac": gap_result["matched_child_ac"],
                "matched_child_id": gap_result.get("matched_child_id"),
                "match_score": gap_result["match_score"],
                "match_kind": gap_result.get("match_kind"),
            })
        elif gap_result["conflict"]:
            unresolvable_conflicts.append(
                f"Partial match (score={gap_result['match_score']:.2f}) but "
                f"not close enough to auto-close: '{parent_ac}'"
            )
        else:
            unresolvable_conflicts.append(
                f"No match found for parent AC: '{parent_ac}'"
            )

    # Determine recommendation. Existing generated stubs do not count as
    # planned coverage: when coverage is incomplete and stubs are present, stop
    # instead of creating duplicate stubs on a re-run (idempotence) or
    # proceeding on generated work alone.
    if coverage["fully_covered"]:
        recommendation = "proceed"
    elif stub_summary:
        unresolvable_conflicts.append(COVERAGE_STUB_PENDING_MESSAGE)
        recommendation = "stop"
    elif resolved_gaps and not unresolvable_conflicts:
        recommendation = "auto_close"
    else:
        recommendation = "stop"

    return {
        "work_item_id": work_item_id,
        "parent_acs": parent_acs,
        "child_summary": child_summary,
        "excluded_children": excluded_summary,
        "stub_children": stub_summary,
        "coverage": coverage,
        "resolved_gaps": resolved_gaps,
        "unresolvable_conflicts": unresolvable_conflicts,
        "modified_criteria": modified_criteria,
        "marker_coverage": marker_coverage,
        "warnings": warnings,
        "recommendation": recommendation,
    }


def _fail_closed_review(
    work_item_id: str,
    child_summary: list[dict],
    warnings: list[str],
    message: str,
    excluded_children: list[dict] | None = None,
    stub_children: list[dict] | None = None,
    modified_criteria: list[dict[str, Any]] | None = None,
    marker_coverage: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a fail-closed coverage-review result.

    Reports ``stop`` with ``fully_covered: False`` and the diagnostic *message*
    (also appended to *warnings* and ``unresolvable_conflicts``), so
    ``apply_coverage_review`` records it and does not advance the stage.
    """
    warnings.append(message)
    return {
        "work_item_id": work_item_id,
        "parent_acs": [],
        "child_summary": child_summary,
        "excluded_children": excluded_children or [],
        "stub_children": stub_children or [],
        "coverage": {
            "coverage_map": {},
            "uncovered": [],
            "fully_covered": False,
            "coverage_pct": 0.0,
        },
        "resolved_gaps": [],
        "unresolvable_conflicts": [message],
        "modified_criteria": modified_criteria or [],
        "marker_coverage": marker_coverage or [],
        "warnings": warnings,
        "recommendation": "stop",
    }


# ---------------------------------------------------------------------------
# Apply step (mutation) — used by the plan/intake final review
# ---------------------------------------------------------------------------


def _run_wl_json(
    command: list[str],
    runner: Any | None = None,
) -> dict[str, Any] | None:
    """Run a ``wl`` command and return parsed JSON, or ``None`` on failure."""
    cmd = list(command)
    cmd[1:1] = resolve_worklog_flags(cmd)
    proc = _execute_subprocess(cmd, runner=runner)
    if proc.returncode != 0:
        logger.warning(
            "wl command failed cmd=%s stderr=%s", " ".join(cmd), proc.stderr
        )
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        logger.warning("wl command returned invalid JSON cmd=%s", " ".join(cmd))
        return None
    if isinstance(data, dict) and data.get("success") is False:
        logger.warning("wl command returned error cmd=%s", " ".join(cmd))
        return None
    return data


def _comment_bodies(work_item_id: str, runner: Any | None = None) -> list[str]:
    """Return the bodies of *work_item_id*'s comments (best effort)."""
    data = _run_wl_json(
        ["wl", "comment", "list", work_item_id, "--json"], runner=runner
    )
    if not data:
        return []
    comments = data.get("comments", data) if isinstance(data, dict) else data
    bodies: list[str] = []
    for comment in comments or []:
        if isinstance(comment, dict):
            body = (
                comment.get("comment")
                or comment.get("body")
                or comment.get("text")
                or ""
            )
        elif isinstance(comment, str):
            body = comment
        else:
            body = ""
        if body:
            bodies.append(body)
    return bodies


def _add_comment_if_absent(
    work_item_id: str,
    body: str,
    runner: Any | None = None,
) -> bool:
    """Add *body* as a comment unless an identical review comment exists.

    Idempotence guard: re-running the apply step must not duplicate comments.
    Returns True when a comment was added.
    """
    if body in _comment_bodies(work_item_id, runner=runner):
        return False
    _run_wl_json(
        [
            "wl", "comment", "add", work_item_id,
            "--comment", body,
            "--author", "plan-intake-coverage",
            "--json",
        ],
        runner=runner,
    )
    return True


def _create_coverage_child(
    parent_id: str,
    parent_ac: str,
    runner: Any | None = None,
) -> str | None:
    """Create a child work item whose AC directly covers *parent_ac*.

    The child restates the uncovered parent AC verbatim, so it is a direct
    mapping rather than an invented requirement. It carries the
    ``coverage-stub`` tag so later reviews and progress accounting treat it as
    generated work, never a planned decomposition. Returns the new child ID,
    or ``None`` on failure.
    """
    title = _coverage_child_title(parent_ac)
    description = (
        "Auto-created by the plan/intake AC coverage review to close an "
        "uncovered parent acceptance criterion.\n\n"
        "## Acceptance Criteria\n"
        f"- {parent_ac}\n"
    )
    data = _run_wl_json(
        [
            "wl", "create",
            "--title", title,
            "--description", description,
            "--parent", parent_id,
            "--issue-type", "task",
            "--priority", "medium",
            "--tags", COVERAGE_STUB_TAG,
            "--json",
        ],
        runner=runner,
    )
    if not data:
        return None
    item = data.get("workItem", data)
    return item.get("id") if isinstance(item, dict) else None


def _coverage_child_title(parent_ac: str) -> str:
    """Return the ``Close coverage gap:`` title for a generated stub child."""
    title = f"Close coverage gap: {parent_ac}"
    if len(title) > 120:
        title = title[:117] + "..."
    return title


def _stub_children_note(review: dict[str, Any]) -> str:
    """Render generated coverage stubs separately from real children."""
    entries = review.get("stub_children") or []
    rendered = [
        f"\n- {entry.get('id')}: {entry.get('title') or 'generated coverage stub'}"
        for entry in entries
        if entry.get("id")
    ]
    if not rendered:
        return ""
    return "\nGenerated coverage stubs (not planned work):" + "".join(rendered)


def _modified_criteria_note(review: dict[str, Any]) -> str:
    """Render ``modified`` criteria for the review comment.

    Returns an empty string when there are none, so the comment body for an
    all-prose (un-migrated) review is byte-identical to before.
    """
    entries = review.get("modified_criteria") or []
    if not entries:
        return ""
    rendered: list[str] = []
    for entry in entries:
        label = entry.get("work_item_id") or ""
        if entry.get("id"):
            label = f"{label} {entry['id']}".strip()
        rendered.append(
            f"\n- {label}: '{entry.get('text')}' "
            f"(original: '{entry.get('original_text')}'; "
            f"justification: {entry.get('justification')})"
        )
    return "\nModified criteria:" + "".join(rendered)


def _marker_coverage_note(review: dict[str, Any]) -> str:
    """Render marker-declared coverage for the review comment.

    Returns an empty string when no child declared a marker, so prose-only
    comment bodies stay unchanged.
    """
    entries = review.get("marker_coverage") or []
    rendered: list[str] = []
    for entry in entries:
        positions = entry.get("positions") or []
        if not positions:
            continue
        joined = ", ".join(str(position) for position in positions)
        rendered.append(f"\n- {entry.get('child_id')}: parent AC {joined}")
    if not rendered:
        return ""
    return "\nMarker coverage:" + "".join(rendered)


def apply_coverage_review(
    work_item_id: str,
    runner: Any | None = None,
) -> dict[str, Any]:
    """Apply the AC coverage review: record the verdict, mutate no stage.

    Deterministic implementation of the plan/intake skills' "final AC coverage
    review" step. It is a **pure gate**: every verdict path records its outcome
    in the returned dict and the coverage comment and performs **no stage
    write**, so the calling skill advances the stage itself as the session's
    last work-item mutation (after its children, estimates and plan comment
    exist).

      - ``proceed``    — coverage is complete; nothing is mutated.
      - ``auto_close`` — unambiguous gaps are closed by creating a child whose
        AC restates the uncovered parent AC (tagged ``coverage-stub``); a
        comment records the closure and states the generated stubs must be
        planned or replaced before the parent can advance. Because the review
        is a pure gate there is no stage write on this path either: the parent
        is left at its current stage (``auto_close`` does not advance).
      - ``stop``       — unresolvable conflicts (including a child set that is
        only or partly generated coverage stubs) are recorded in a comment; the
        item is left untouched.

    **Caller contract (behaviour change).** No path writes a stage: callers own
    the stage advance, and may advance only after a ``proceed`` (never on
    ``auto_close`` until the generated stubs have been planned or replaced).
    The returned dict has ``action``, ``created_children``, ``conflicts`` and
    the raw ``review``; there is **no ``advanced`` key** — the earlier
    ``advanced: False`` outcome for ``auto_close`` is observed as the parent's
    stage being unchanged (no ``wl update``), not as a result field.

    Idempotent: re-running does not create duplicate children or comments, and
    a fully covered tree reports ``proceed``. ``modified`` criteria found in the
    review are appended to the coverage comment (original text and
    justification), so a re-worded criterion is visible alongside the outcome.

    Arguments:
        work_item_id: The reviewed work item (parent node).
        runner: Optional test runner.

    Returns:
        A dict with ``action`` (``proceed``/``auto_close``/``stop``),
        ``created_children`` (IDs), ``conflicts``, and the raw ``review``. The
        verdict is reported, never applied: there is no stage write and no
        ``advanced`` key.
    """
    review = run_coverage_review(work_item_id, runner=runner)
    recommendation = review["recommendation"]

    if recommendation == "proceed":
        return {
            "work_item_id": work_item_id,
            "action": "proceed",
            "created_children": [],
            "conflicts": [],
            "review": review,
        }

    if recommendation == "auto_close":
        created_children: list[str] = []
        for gap in review["resolved_gaps"]:
            child_id = _create_coverage_child(
                work_item_id, gap["parent_ac"], runner=runner
            )
            if child_id:
                created_children.append(child_id)
                review.setdefault("stub_children", []).append({
                    "id": child_id,
                    "title": _coverage_child_title(gap["parent_ac"]),
                    "reason": COVERAGE_STUB_EXCLUSION_REASON,
                })
        gaps = "; ".join(f"'{g['parent_ac']}'" for g in review["resolved_gaps"])
        body = (
            f"{COVERAGE_COMMENT_MARKER} AC coverage review auto-closed "
            f"{len(created_children)} gap(s) with generated coverage stubs: "
            f"{gaps}. Generated coverage stubs must be planned or replaced "
            "before the parent can advance."
        )
        body += _modified_criteria_note(review)
        body += _marker_coverage_note(review)
        body += _stub_children_note(review)
        _add_comment_if_absent(work_item_id, body, runner=runner)
        return {
            "work_item_id": work_item_id,
            "action": "auto_close",
            "created_children": created_children,
            "conflicts": [],
            "review": review,
        }

    conflicts = review["unresolvable_conflicts"]
    body = (
        f"{COVERAGE_COMMENT_MARKER} AC coverage review stopped: "
        f"{len(conflicts)} unresolved conflict(s): " + "; ".join(conflicts)
    )
    body += _modified_criteria_note(review)
    body += _marker_coverage_note(review)
    body += _stub_children_note(review)
    _add_comment_if_absent(work_item_id, body, runner=runner)
    return {
        "work_item_id": work_item_id,
        "action": "stop",
        "created_children": [],
        "conflicts": conflicts,
        "review": review,
    }


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """CLI entry point for tree_coverage.py.

    Usage:
        python3 tree_coverage.py run-coverage-review <work-item-id>
    """
    import argparse

    parser = argparse.ArgumentParser(
        description="Tree coverage helpers for plan/intake skills."
    )
    subparsers = parser.add_subparsers(dest="command")

    review_parser = subparsers.add_parser(
        "run-coverage-review",
        help="Run a full AC coverage review for a work item.",
    )
    review_parser.add_argument("work_item_id", help="The parent work item ID.")

    args = parser.parse_args()

    if args.command == "run-coverage-review":
        result = run_coverage_review(args.work_item_id)
        print(json.dumps(result, indent=2))
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
