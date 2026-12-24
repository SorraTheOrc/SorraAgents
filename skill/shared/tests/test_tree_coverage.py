"""Tests for the shared tree coverage helpers in skill/shared/tree_coverage.py.

Tests cover:
  - Tree fetch with recursive descent
  - Dependency-based ordering (topological sort)
  - Acceptance criteria extraction from markdown descriptions (including
    labelled-block boundaries such as a bare `**Key Files:**` label)
  - Coverage computation (parent vs child ACs)
  - Gap resolution (auto-close unambiguous gaps)
  - Conflict detection (unresolvable gaps)
  - Full coverage review orchestration

Related work item: SA-0MSLRVQIF0040GAM
"""

import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT_FOR_TESTS = REPO_ROOT / "skill"
if str(_SKILLS_ROOT_FOR_TESTS) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT_FOR_TESTS))
import json

import pytest
from shared.tests.ac_table_fixtures import (
    AC_STATUSES,
    PRE_MIGRATION_MODES,
    ac_row,
    default_criteria,
    make_migrated_runner,
    make_pre_migration_runner,
    migrated_payload,
)
from shared.tree_coverage import (
    COVERAGE_COMMENT_MARKER,
    apply_coverage_review,
    compute_coverage,
    extract_acceptance_criteria,
    extract_acs_from_item,
    fetch_acceptance_criteria,
    fetch_descendant_tree,
    is_triage_generated_child,
    jaccard_similarity,
    order_by_dependencies,
    resolve_coverage_gaps,
    run_coverage_review,
)

# =========================================================================
# Test fixtures: FakeRunner
# =========================================================================


class _FakeResult:
    """Minimal stand-in for subprocess.CompletedProcess."""

    def __init__(
        self, stdout: str = "{}", returncode: int = 0, stderr: str = ""
    ):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


class _FakeWlRunner:
    """Runner that dispatches wl commands to registered handlers.

    Usage:
        runner = _FakeWlRunner()
        runner.register("show:SA-01", {...})   # wl show SA-01 --json
        runner.register("show:SA-01:children", [...])  # wl show SA-01 --children --json
        runner.register("dep:list:SA-01", [...])  # wl dep list SA-01 --json
    """

    def __init__(self):
        self._handlers: dict[str, dict | list] = {}

    def register(self, key: str, data: dict | list):
        self._handlers[key] = data

    def __call__(self, cmd):
        # Build a lookup key from the command
        parts = [c for c in cmd if c.startswith("SA-")]
        if not parts:
            return _FakeResult("{}", returncode=1)

        target_id = parts[0]

        # Determine command type and build key
        if "--children" in cmd:
            key = f"show:{target_id}:children"
        elif "--parent" in cmd:
            # Direct-children query used by the production helper.
            key = f"show:{target_id}:children"
        elif "dep" in cmd and "list" in cmd:
            key = f"dep:list:{target_id}"
        elif "show" in cmd:
            key = f"show:{target_id}"
        else:
            return _FakeResult("{}", returncode=1)

        data = self._handlers.get(key)
        if data is None:
            return _FakeResult("{}", returncode=1)

        # Handle dep list responses differently from show responses
        if key.startswith("dep:list:"):
            payload = json.dumps({"success": True, "dependencies": data})
        elif isinstance(data, list):
            payload = json.dumps({"success": True, "children": data})
        else:
            payload = json.dumps({"success": True, "workItem": data})
        return _FakeResult(payload)


# =========================================================================
# 1. Tree fetch
# =========================================================================


class TestFetchDescendantTree:
    """Verify recursive tree fetching."""

    def test_empty_children_returns_single_node(self):
        """A leaf work item returns a tree with only itself."""
        runner = _FakeWlRunner()
        runner.register("show:SA-01:children", [])
        tree = fetch_descendant_tree("SA-01", runner=runner)
        assert "SA-01" in tree
        assert tree["SA-01"]["children"] == []

    def test_single_level_tree(self):
        """A parent with one child returns both nodes."""
        runner = _FakeWlRunner()
        runner.register("show:SA-01:children", [
            {"id": "SA-02", "title": "Child 1"},
        ])
        runner.register("show:SA-02:children", [])
        tree = fetch_descendant_tree("SA-01", runner=runner)
        assert "SA-01" in tree
        assert "SA-02" in tree
        assert tree["SA-01"]["children"] == ["SA-02"]
        assert tree["SA-02"]["children"] == []

    def test_multi_level_tree(self):
        """Grandchildren are fetched recursively."""
        runner = _FakeWlRunner()
        runner.register("show:SA-01:children", [
            {"id": "SA-02", "title": "Child 1"},
            {"id": "SA-03", "title": "Child 2"},
        ])
        runner.register("show:SA-02:children", [
            {"id": "SA-04", "title": "Grandchild 1"},
        ])
        runner.register("show:SA-03:children", [])
        runner.register("show:SA-04:children", [])
        tree = fetch_descendant_tree("SA-01", runner=runner)
        assert set(tree.keys()) == {"SA-01", "SA-02", "SA-03", "SA-04"}
        assert tree["SA-01"]["children"] == ["SA-02", "SA-03"]
        assert tree["SA-02"]["children"] == ["SA-04"]

    def test_cycle_detected_returns_pruned_tree(self):
        """When a cycle is detected, the branch is pruned."""
        runner = _FakeWlRunner()
        runner.register("show:SA-01:children", [
            {"id": "SA-02", "title": "Child"},
        ])
        runner.register("show:SA-02:children", [
            {"id": "SA-01", "title": "Back to parent"},
        ])
        tree = fetch_descendant_tree("SA-01", runner=runner)
        assert "SA-01" in tree
        assert "SA-02" in tree


# =========================================================================
# 2. Dependency ordering
# =========================================================================


class TestOrderByDependencies:
    """Verify topological ordering of children by ``wl dep`` edges."""

    def test_no_dependencies_preserves_order(self):
        """Children without dependencies keep their listed order."""
        runner = _FakeWlRunner()
        runner.register(
            "dep:list:SA-01",
            [],
        )
        children = [
            {"id": "SA-03", "title": "Third"},
            {"id": "SA-01", "title": "First"},
            {"id": "SA-02", "title": "Second"},
        ]
        ordered = order_by_dependencies(children, "SA-01", runner=runner)
        assert [c["id"] for c in ordered] == ["SA-03", "SA-01", "SA-02"]

    def test_dependencies_respected(self):
        """Children are ordered after their prerequisites."""
        runner = _FakeWlRunner()
        runner.register(
            "dep:list:SA-01",
            [
                {"targetId": "SA-02", "prerequisiteId": "SA-01"},
            ],
        )
        children = [
            {"id": "SA-02", "title": "Depends on SA-01"},
            {"id": "SA-01", "title": "Prerequisite"},
        ]
        ordered = order_by_dependencies(children, "SA-01", runner=runner)
        # SA-01 should come before SA-02
        assert ordered[0]["id"] == "SA-01"
        assert ordered[1]["id"] == "SA-02"

    def test_multi_level_dependencies(self):
        """Chain: A -> B -> C respects the full order."""
        runner = _FakeWlRunner()
        runner.register(
            "dep:list:SA-01",
            [
                {"targetId": "SA-02", "prerequisiteId": "SA-01"},
                {"targetId": "SA-03", "prerequisiteId": "SA-02"},
            ],
        )
        children = [
            {"id": "SA-03", "title": "Last"},
            {"id": "SA-01", "title": "First"},
            {"id": "SA-02", "title": "Middle"},
        ]
        ordered = order_by_dependencies(children, "SA-01", runner=runner)
        assert [c["id"] for c in ordered] == ["SA-01", "SA-02", "SA-03"]

    def test_empty_children(self):
        """Empty children list returns empty list."""
        runner = _FakeWlRunner()
        ordered = order_by_dependencies([], "SA-01", runner=runner)
        assert ordered == []

    def test_dep_list_failure_returns_original_order(self):
        """A failed ``wl dep list`` returns children in original order."""
        runner = _FakeWlRunner()
        # No dep list handler → returns []
        children = [
            {"id": "SA-02", "title": "Second"},
            {"id": "SA-01", "title": "First"},
        ]
        ordered = order_by_dependencies(children, "SA-01", runner=runner)
        assert [c["id"] for c in ordered] == ["SA-02", "SA-01"]

    def test_child_outbound_edges_order_children(self):
        """Real ``wl dep list`` outbound edges on children are respected.

        The real worklog shape carries child-to-child edges on the child
        (``outbound``), not the parent, so ordering must read each child.
        """

        def runner(cmd):
            if "dep" in cmd and "list" in cmd:
                target = next(c for c in cmd if c.startswith("SA-"))
                if target == "SA-02":
                    return _FakeResult(
                        json.dumps(
                            {
                                "success": True,
                                "item": "SA-02",
                                "inbound": [],
                                "outbound": [
                                    {"id": "SA-01", "direction": "depends-on"}
                                ],
                            }
                        )
                    )
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "item": target,
                            "inbound": [],
                            "outbound": [],
                        }
                    )
                )
            return _FakeResult("{}", returncode=1)

        children = [
            {"id": "SA-02", "title": "Depends"},
            {"id": "SA-01", "title": "Prerequisite"},
        ]
        ordered = order_by_dependencies(children, "SA-99", runner=runner)
        assert [c["id"] for c in ordered] == ["SA-01", "SA-02"]


# =========================================================================
# 3. AC extraction
# =========================================================================


class TestExtractAcceptanceCriteria:
    """Verify acceptance criteria extraction from markdown descriptions."""

    def test_simple_acs(self):
        """Basic AC list is extracted correctly."""
        desc = """# My feature

## Acceptance Criteria
- AC 1: The system shall do X
- AC 2: The system shall do Y
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["AC 1: The system shall do X", "AC 2: The system shall do Y"]

    def test_case_insensitive_header(self):
        """The section header is matched case-insensitively."""
        desc = """## acceptance criteria
- AC one
- AC two
"""
        acs = extract_acceptance_criteria(desc)
        assert len(acs) == 2
        assert "AC one" in acs

    def test_stops_at_next_heading(self):
        """Extraction stops at the next ``##`` heading."""
        desc = """## Acceptance Criteria
- AC 1
- AC 2

## Constraints
- Constraint 1
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["AC 1", "AC 2"]

    def test_no_ac_section_returns_empty(self):
        """A description without an AC section returns an empty list."""
        desc = "# No acceptance criteria here"
        acs = extract_acceptance_criteria(desc)
        assert acs == []

    def test_prose_mentioning_phrase_before_heading_does_not_hijack(self):
        """Prose mentioning the phrase cannot start the AC section.

        SA-0MWB84J17008N4QF: the audit extractor hijacked a prose line as the
        heading; this shared helper must stay anchored to a real markdown
        heading so the plan and audit pipelines cannot drift.
        """
        desc = """## Problem

some prose mentioning acceptance criteria in passing.

## Acceptance criteria
- AC 1
- AC 2
"""
        assert extract_acceptance_criteria(desc) == ["AC 1", "AC 2"]

    def test_empty_section_returns_empty(self):
        """An AC section with no bullets returns an empty list."""
        desc = """## Acceptance Criteria
Some text but no bullets.
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == []

    def test_plus_bullets_included(self):
        """Both ``-`` and ``+`` bullets are collected."""
        desc = """## Acceptance Criteria
- Bullet one
+ Bullet two
- Bullet three
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["Bullet one", "Bullet two", "Bullet three"]

    def test_numbered_acs_extracted(self):
        """Ordered-list AC entries (``1. ``) are collected in order."""
        desc = """## Acceptance Criteria

1. The parser accepts numbered items
2. The parser strips the number marker
3. Order of appearance is preserved
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "The parser accepts numbered items",
            "The parser strips the number marker",
            "Order of appearance is preserved",
        ]

    def test_paren_numbered_acs_extracted(self):
        """The ``1) `` ordered-list marker variant is accepted."""
        desc = """## Acceptance Criteria
1) First criterion
2) Second criterion
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["First criterion", "Second criterion"]

    def test_bold_led_numbered_acs_keep_text_verbatim(self):
        """Bold-led numbered items keep the text after the marker verbatim."""
        desc = """## Acceptance Criteria

1. **Parser.** Recognises numbered AC entries.
2. **Order.** Preserves document order.
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "**Parser.** Recognises numbered AC entries.",
            "**Order.** Preserves document order.",
        ]

    def test_mixed_bullets_and_numbers_preserve_document_order(self):
        """Bullet and numbered entries interleave in document order, once each."""
        desc = """## Acceptance Criteria
- Bullet first
1. Numbered second
+ Bullet third
2) Numbered fourth
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "Bullet first",
            "Numbered second",
            "Bullet third",
            "Numbered fourth",
        ]

    def test_multi_digit_numbering(self):
        """Multi-digit ordered-list numbers are handled."""
        desc = """## Acceptance Criteria
9. Ninth criterion
10. Tenth criterion
11. Eleventh criterion
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "Ninth criterion",
            "Tenth criterion",
            "Eleventh criterion",
        ]

    def test_numbered_items_outside_ac_section_are_ignored(self):
        """Numbered items outside the AC section are not collected."""
        desc = """# Feature

1. Numbered step in the description

## Acceptance Criteria
1. Only this criterion

## Constraints
1. Not a criterion
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["Only this criterion"]

    def test_bullet_list_behaviour_unchanged(self):
        """Regression: bullet-only sections extract exactly as before."""
        desc = """## Acceptance Criteria
- AC 1: The system shall do X
+ AC 2: The system shall do Y
- AC 3: The system shall do Z
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "AC 1: The system shall do X",
            "AC 2: The system shall do Y",
            "AC 3: The system shall do Z",
        ]

    def test_nested_bullet_under_numbered_item_is_not_an_ac(self):
        """A bullet indented under an ordered-list item is nested detail, not
        a top-level AC."""
        desc = """## Acceptance Criteria
1. First criterion
   - Nested detail for first
2. Second criterion
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["First criterion", "Second criterion"]

    def test_nested_bullet_under_bullet_is_not_an_ac(self):
        """A bullet indented under another bullet is a sub-list, not a
        top-level AC."""
        desc = """## Acceptance Criteria
- First bullet
  - Nested detail
- Second bullet
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["First bullet", "Second bullet"]

    def test_nested_numbered_item_under_numbered_is_not_an_ac(self):
        """A numbered item indented under another AC is nested detail."""
        desc = """## Acceptance Criteria
1. First
   1. Nested step
2. Second
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["First", "Second"]

    def test_indented_ac_section_still_extracts_top_level(self):
        """ACs indented uniformly (e.g. wrapped in a list) still extract;
        only deeper-indented markers are treated as nested."""
        desc = """## Acceptance Criteria
  - Indented bullet one
  - Indented bullet two
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["Indented bullet one", "Indented bullet two"]

    # ------------------------------------------------------------------
    # Hard-wrapped (multi-line) AC bullets: continuation joining
    # LP-0MVSB0E7W003IMH4
    # ------------------------------------------------------------------

    def test_hard_wrapped_bullet_yields_one_complete_ac(self):
        """A bullet wrapped over N physical lines yields exactly one AC
        containing the whole sentence, with whitespace collapsed."""
        desc = """## Acceptance Criteria
- A ≥24 h post-deploy window is analysed with `proxy-usage-analysis` and reports,
  next to the baselines above: `local_idle_admit` count, local serve share,
  `large_context_bypass` count, remote fallback count.
- Second criterion stays on one line.
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            (
                "A ≥24 h post-deploy window is analysed with `proxy-usage-analysis` "
                "and reports, next to the baselines above: `local_idle_admit` "
                "count, local serve share, `large_context_bypass` count, remote "
                "fallback count."
            ),
            "Second criterion stays on one line.",
        ]

    def test_mixed_wrapped_and_unwrapped_bullets_and_wrapped_ordered_item(self):
        """Wrapped and unwrapped bullets and a wrapped ordered item interleave
        in document order, each wrapping to one complete entry."""
        desc = """## Acceptance Criteria
- Unwrapped bullet
+ Wrapped bullet that continues
  onto a second line
1. Wrapped ordered item that continues
   onto a second line
2) Unwrapped ordered item
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "Unwrapped bullet",
            "Wrapped bullet that continues onto a second line",
            "Wrapped ordered item that continues onto a second line",
            "Unwrapped ordered item",
        ]

    def test_wrapped_bullet_with_nested_sub_list(self):
        """A nested sub-list is excluded as an AC and its text is not
        appended to the parent AC, which stays complete."""
        desc = """## Acceptance Criteria
- Parent criterion wrapped across
  two lines
  - Nested detail that must not join the parent
    - Deeper nested detail that must not join either
  - Another nested detail
- Second criterion
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "Parent criterion wrapped across two lines",
            "Second criterion",
        ]

    def test_hyphen_broken_word_rejoined_without_space(self):
        """A wrapping hyphen attached to the preceding word is rejoined without
        a space; a hyphen preceded by whitespace keeps the space."""
        desc = """## Acceptance Criteria
- Latency for high-
  priority requests is unchanged within noise.
- A spaced dash -
  keeps the separator space.
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "Latency for high-priority requests is unchanged within noise.",
            "A spaced dash - keeps the separator space.",
        ]

    def test_blank_line_terminates_entry(self):
        """An unmarked prose paragraph after a blank line is not merged into
        the preceding AC."""
        desc = """## Acceptance Criteria
- Criterion one wrapped
  over two lines

This prose paragraph must not be merged into the bullet above.

- Criterion two
- Criterion three that also wraps
  onto a second line
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "Criterion one wrapped over two lines",
            "Criterion two",
            "Criterion three that also wraps onto a second line",
        ]

    def test_fenced_code_block_content_not_appended(self):
        """Lines inside a fenced code block are not appended to an AC."""
        desc = """## Acceptance Criteria
- Criterion with a traversal example
```bash
wl next --json
```
- Criterion two
  ```python
  print('nested fence content')
  ```
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["Criterion with a traversal example", "Criterion two"]
        assert not any("wl next" in ac for ac in acs)
        assert not any("nested fence content" in ac for ac in acs)

    def test_table_rows_not_appended(self):
        """Markdown table rows are not appended to an AC entry."""
        desc = """## Acceptance Criteria
- Criterion before the table
| Metric | Target |
|---|---|
| p50 | 100 ms |
- Criterion after the table
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["Criterion before the table", "Criterion after the table"]

    def test_thematic_break_and_lone_marker_not_appended(self):
        """A thematic break or a lone list marker terminates the open entry and
        is not appended to it (anti-over-merge guard)."""
        desc = """## Acceptance Criteria
- Criterion one wraps
  onto a second line
---
- Criterion two
-
- Criterion three
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "Criterion one wraps onto a second line",
            "Criterion two",
            "Criterion three",
        ]

    def test_heading_inside_ac_section_not_appended(self):
        """A deeper heading inside the section flushes but is not appended."""
        desc = """## Acceptance Criteria
- Criterion one
### Notes
- Criterion two
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["Criterion one", "Criterion two"]

    def test_wrapped_entry_whitespace_collapsed(self):
        """Intra-entry whitespace across wrapped lines collapses to single
        spaces."""
        desc = """## Acceptance Criteria
- Criterion   wrapped with   irregular
  spacing   inside
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == ["Criterion wrapped with irregular spacing inside"]

    def test_single_line_entry_text_preserved_verbatim(self):
        """An unwrapped single-line entry keeps its interior spacing exactly as
        before (no whitespace normalisation for single-line ACs)."""
        desc = """## Acceptance Criteria
- AC with  double  interior spaces
1. Numbered with   triple   spaces
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            "AC with  double  interior spaces",
            "Numbered with   triple   spaces",
        ]

    def test_wrapped_ordered_items_real_world_shape(self):
        """Regression for LP-0MVGHXD59008UOUD: five hard-wrapped ordered ACs
        with 3-space continuation indent, blank-line boundaries and one
        hyphen-broken word extract as five complete, untruncated ACs."""
        desc = """## Acceptance Criteria

1. A ≥24 h post-deploy window is analysed with `proxy-usage-analysis` and reports,
   next to the baselines above: `local_idle_admit` count, local serve share,
   `large_context_bypass` count, remote fallback count.
2. Idle-admitted requests' `dispatch_first_byte_ms` percentiles and total prefill
   slot-seconds are reported and compared with non-idle local dispatches at the
   same context bucket.
3. `local_dispatch_denied` does not increase and no mid-stream timeouts
   (`ReadTimeout`, `empty_response`) are attributable to idle-admitted requests.
4. Interactive traffic is not harmed: p50/p90 `dispatch_first_byte_ms` for high-
   priority requests is unchanged within noise.
5. Either the override is confirmed worth enabling by default, or a concrete
   follow-up records the tuning and why.

## Risks / notes

- An idle-admitted 120K prompt can hold a slot for minutes; unrelated prose.
"""
        acs = extract_acceptance_criteria(desc)
        assert len(acs) == 5
        assert acs[0].endswith("remote fallback count.")
        assert "same context bucket." in acs[1]
        assert "`ReadTimeout`, `empty_response`" in acs[2]
        assert "for high-priority requests is unchanged within noise." in acs[3]
        assert acs[4] == (
            "Either the override is confirmed worth enabling by default, or a "
            "concrete follow-up records the tuning and why."
        )
        assert "unrelated prose" not in " ".join(acs)
        assert [len(ac.split()) for ac in acs] == [26, 21, 15, 14, 18]

    def test_wrapped_ac_bullet_reported_shape_extracted_whole(self):
        """Regression SA-0MUG36DQ2008DH3L: the reported bullet shape (bold
        label, inline code, wrapped continuation) yields the whole criterion,
        not its first physical line."""
        desc = """## Acceptance Criteria
- **AC1 — Hermetic git usage:** every test helper that runs real `git` commands
  uses a temporary repository, not the project checkout.
- **AC2 — Deterministic:** the helper returns the same result on every run.
"""
        acs = extract_acceptance_criteria(desc)
        assert acs == [
            (
                "**AC1 — Hermetic git usage:** every test helper that runs "
                "real `git` commands uses a temporary repository, not the "
                "project checkout."
            ),
            "**AC2 — Deterministic:** the helper returns the same result on every run.",
        ]
        # The criterion is strictly longer than its first physical line: a
        # first-line-only extractor would have dropped the continuation.
        first_line = (
            "**AC1 — Hermetic git usage:** every test helper that runs real "
            "`git` commands"
        )
        assert len(acs[0].split()) > len(first_line.split())

    def test_wrapped_and_single_line_ac_text_extract_equivalently(self):
        """AC3: hard-wrapping an AC does not change its extracted text, so
        single-line descriptions keep their pre-existing results."""
        single_line = """## Acceptance Criteria
- The helper uses a temporary repository, not the project checkout.
- The helper returns the same result on every run.
"""
        wrapped = """## Acceptance Criteria
- The helper uses a temporary
  repository, not the project
  checkout.
- The helper returns the same
  result on every run.
"""
        assert extract_acceptance_criteria(wrapped) == extract_acceptance_criteria(
            single_line
        )

    # -- Labelled block boundary (WL-0MXAXO0PW002E4NT) --------------------

    def test_bare_bold_label_terminates_ac_collection(self):
        """A ``**Key Files:**`` block ends the AC section: its file bullets
        are formatting, not criteria (WL-0MXAXO0PW002E4NT)."""
        desc = """## Acceptance Criteria

- [ ] Run-not-before children are visible to the tree walk.
- [ ] A regression test pins the visibility.

**Key Files:**

- `skill/shared/tree_coverage.py`
- `skill/shared/tests/test_tree_coverage.py`

## Impact

Planners stop seeing a fully covered epic stopped.
"""
        assert extract_acceptance_criteria(desc) == [
            "[ ] Run-not-before children are visible to the tree walk.",
            "[ ] A regression test pins the visibility.",
        ]

    def test_bare_bold_label_does_not_merge_into_open_entry(self):
        """The label flushes the open AC instead of being appended to it."""
        desc = """## Acceptance Criteria
- Only criterion
**Key Files:**
- `a/file.py`
"""
        assert extract_acceptance_criteria(desc) == ["Only criterion"]

    def test_bare_bold_label_boundary_is_label_agnostic(self):
        """Any bare bold label, not just ``Key Files``, ends the section."""
        desc = """## Acceptance Criteria
- Only criterion
**Open Questions:**
- Who owns the rollout?
"""
        assert extract_acceptance_criteria(desc) == ["Only criterion"]

    def test_bold_line_with_trailing_text_is_still_a_continuation(self):
        """A bold span with prose after it is not a label line, so it keeps
        joining the open AC (conservative boundary)."""
        desc = """## Acceptance Criteria
- A criterion that wraps
  **and continues** after the bold span.
"""
        assert extract_acceptance_criteria(desc) == [
            "A criterion that wraps **and continues** after the bold span."
        ]

    def test_bold_led_bullets_are_not_fragmented_by_the_boundary(self):
        """A genuine multi-bullet AC list whose items lead with bold text is
        collected whole, not truncated at the first bullet."""
        desc = """## Acceptance Criteria
- **AC1 \u2014 Hermetic git usage:** uses a temporary repository.
- **AC2 \u2014 Deterministic:** returns the same result on every run.
"""
        assert extract_acceptance_criteria(desc) == [
            "**AC1 \u2014 Hermetic git usage:** uses a temporary repository.",
            "**AC2 \u2014 Deterministic:** returns the same result on every run.",
        ]

    def test_repeated_ac_heading_after_bold_label_block_reenters(self):
        """A later repeated ``## Acceptance Criteria`` heading re-enters the
        section after a labelled block (no permanent suppression)."""
        desc = """## Acceptance Criteria
- First criterion
**Key Files:**
- `a/file.py`
## Acceptance Criteria
- Second criterion
"""
        assert extract_acceptance_criteria(desc) == [
            "First criterion",
            "Second criterion",
        ]

    def test_bold_label_before_the_ac_section_does_not_block_extraction(self):
        """A label block outside the AC section is irrelevant: the ACs below
        the later heading are still extracted."""
        desc = """**Key Files:**

- `a/file.py`

## Acceptance Criteria
- First criterion
- Second criterion
"""
        assert extract_acceptance_criteria(desc) == [
            "First criterion",
            "Second criterion",
        ]


# =========================================================================
# 4. Coverage computation
# =========================================================================


class TestComputeCoverage:
    """Verify collective coverage computation."""

    def test_fully_covered(self):
        """All parent ACs covered by child ACs."""
        parent_acs = ["Feature A login", "Feature B dashboard"]
        child_acs_list = [
            ["Feature A login implemented"],
            ["Feature B dashboard implemented"],
        ]
        result = compute_coverage(parent_acs, child_acs_list, similarity_threshold=0.4)
        assert result["fully_covered"] is True
        assert result["uncovered"] == []
        assert result["coverage_pct"] == 100.0

    def test_uncovered_parent_ac(self):
        """Uncovered parent ACs are reported."""
        parent_acs = ["Feature A", "Feature B", "Feature C"]
        child_acs_list = [["Feature A implementation"], ["Feature B implementation"]]
        result = compute_coverage(parent_acs, child_acs_list, similarity_threshold=0.4)
        assert result["fully_covered"] is False
        assert "Feature C" in result["uncovered"]
        # 2 out of 3 covered
        assert abs(result["coverage_pct"] - 66.66666666666666) < 0.01

    def test_multiple_children_cover_one_parent(self):
        """Multiple children can each cover a portion of one parent AC."""
        parent_acs = ["Feature handles both X and Y"]
        child_acs_list = [
            ["Handles X part"],
            ["Handles Y part"],
        ]
        result = compute_coverage(parent_acs, child_acs_list, similarity_threshold=0.4)
        assert result["fully_covered"] is False
        assert "Feature handles both X and Y" in result["uncovered"]

    def test_empty_parent_acs_returns_full_coverage(self):
        """A parent with no ACs is considered fully covered."""
        result = compute_coverage([], [["Child AC"]])
        assert result["fully_covered"] is True
        assert result["coverage_pct"] == 100.0

    def test_coverage_map_includes_child_indices(self):
        """The coverage map maps parent AC index to covering child AC indices."""
        parent_acs = ["Parent AC test coverage"]
        child_acs_list = [
            ["Parent AC test match child 1"],
            ["Parent AC test match child 2"],
        ]
        result = compute_coverage(parent_acs, child_acs_list, similarity_threshold=0.4)
        # With matching tokens, children cover the parent
        covering = result["coverage_map"].get(0, [])
        assert 0 in covering or 1 in covering


class TestJaccardSimilarity:
    """Verify word-level Jaccard similarity."""

    def test_identical_strings(self):
        assert jaccard_similarity("hello world", "hello world") == 1.0

    def test_completely_different(self):
        assert jaccard_similarity("hello world", "foo bar") == 0.0

    def test_partial_overlap(self):
        """Shared words increase similarity."""
        score = jaccard_similarity("the quick brown fox", "the quick red fox")
        assert 0.0 < score < 1.0

    def test_empty_strings(self):
        assert jaccard_similarity("", "") == 1.0
        assert jaccard_similarity("hello", "") == 0.0


# =========================================================================
# 5. Gap resolution
# =========================================================================


class TestResolveCoverageGaps:
    """Verify auto-close and conflict detection for coverage gaps."""

    def test_unambiguous_gap_auto_closes(self):
        """A near-identical child AC auto-closes the gap."""
        result = resolve_coverage_gaps(
            "System handles OAuth authentication",
            ["System handles OAuth authentication flow"],
            similarity_threshold=0.75,
        )
        assert result["resolved"] is True
        assert result["conflict"] is False

    def test_no_match_is_conflict(self):
        """A completely unrelated child AC cannot auto-close."""
        result = resolve_coverage_gaps(
            "System shall encrypt data at rest",
            ["User interface shows dashboard"],
            similarity_threshold=0.85,
        )
        assert result["resolved"] is False
        assert result["match_score"] == 0.0
        assert result["conflict"] is False  # No partial match at all

    def test_partial_match_is_conflict(self):
        """A partial match (some words) is a conflict, not a resolve."""
        result = resolve_coverage_gaps(
            "System handles OAuth authentication",
            ["System handles data encryption"],
            similarity_threshold=0.85,
        )
        assert result["resolved"] is False
        # "System" and "handles" are shared → some overlap
        assert result["match_score"] > 0.0
        assert result["conflict"] is True

    def test_partial_word_match_is_conflict(self):
        """A partial word match is a conflict, not a resolve."""
        result = resolve_coverage_gaps(
            "System shall authenticate users via OAuth",
            ["System handles authentication"],
            similarity_threshold=0.85,
        )
        assert result["resolved"] is False
        assert result["conflict"] is True  # 'system' and 'authenticat' overlap


# =========================================================================
# 6. Full coverage review
# =========================================================================


class TestRunCoverageReview:
    """Verify the full coverage review orchestrator."""

    def test_no_children_returns_proceed(self):
        """A parent with no children is considered fully covered."""
        runner = _FakeWlRunner()
        runner.register("show:SA-01:children", [])
        result = run_coverage_review("SA-01", runner=runner)
        assert result["recommendation"] == "proceed"
        assert result["coverage"]["fully_covered"] is True
        assert result["child_summary"] == []

    def test_child_with_matching_acs_proceeds(self):
        """When child ACs match parent ACs, recommendation is proceed."""
        runner = _FakeWlRunner()
        runner.register("show:SA-01:children", [
            {"id": "SA-02", "title": "Child"},
        ])
        runner.register(
            "show:SA-01",
            {
                "id": "SA-01",
                "title": "Parent",
                "description": (
                    "## Acceptance Criteria\n"
                    "- Feature A login implemented\n"
                    "- Feature B logout implemented\n"
                ),
            },
        )
        runner.register(
            "show:SA-02",
            {
                "id": "SA-02",
                "title": "Child",
                "description": (
                    "## Acceptance Criteria\n"
                    "- Feature A login implemented\n"
                    "- Feature B logout implemented\n"
                ),
            },
        )
        runner.register("dep:list:SA-01", [])

        result = run_coverage_review("SA-01", runner=runner)
        assert result["work_item_id"] == "SA-01"
        assert len(result["child_summary"]) == 1
        assert result["child_summary"][0]["id"] == "SA-02"

    def test_missing_coverage_returns_stop(self):
        """When parent ACs are not covered and cannot be auto-closed,
        recommendation is stop."""
        def _custom_runner(cmd):
            if "--parent" in cmd:
                return _FakeResult(
                    json.dumps({
                        "success": True,
                        "children": [
                            {"id": "SA-02", "title": "Child"},
                        ],
                    })
                )
            if "SA-01" in cmd:
                return _FakeResult(
                    json.dumps({
                        "success": True,
                        "workItem": {
                            "description": (
                                "## Acceptance Criteria\n"
                                "- System must encrypt all data\n"
                            ),
                        },
                    })
                )
            if "SA-02" in cmd:
                return _FakeResult(
                    json.dumps({
                        "success": True,
                        "workItem": {
                            "description": (
                                "## Acceptance Criteria\n"
                                "- User can view profile\n"
                            ),
                        },
                    })
                )
            return _FakeResult("{}")

        result = run_coverage_review("SA-01", runner=_custom_runner)
        assert result["recommendation"] == "stop"
        assert len(result["unresolvable_conflicts"]) >= 1

    def test_partial_match_auto_closes(self):
        """An uncovered AC with a clear partial mapping is auto-closeable.

        ``compute_coverage`` leaves the AC uncovered (best match below 0.4) but
        ``resolve_coverage_gaps`` accepts it at the auto-close floor (0.2), so
        the recommendation is ``auto_close`` rather than ``stop``.
        """

        def _custom_runner(cmd):
            if "--parent" in cmd:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "children": [{"id": "SA-02", "title": "Child"}],
                        }
                    )
                )
            if "SA-01" in cmd:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "workItem": {
                                "description": (
                                    "## Acceptance Criteria\n"
                                    "- Support user authentication via OAuth "
                                    "login\n"
                                ),
                            },
                        }
                    )
                )
            if "SA-02" in cmd:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "workItem": {
                                "description": (
                                    "## Acceptance Criteria\n"
                                    "- OAuth support\n"
                                ),
                            },
                        }
                    )
                )
            return _FakeResult("{}")

        result = run_coverage_review("SA-01", runner=_custom_runner)
        assert result["recommendation"] == "auto_close"
        assert result["resolved_gaps"]
        assert result["unresolvable_conflicts"] == []

    def test_child_summary_includes_ac_count(self):
        """Child summary lists each child's AC count."""
        def _custom_runner(cmd):
            if "--parent" in cmd:
                return _FakeResult(
                    json.dumps({
                        "success": True,
                        "children": [
                            {"id": "SA-02", "title": "Child 1"},
                            {"id": "SA-03", "title": "Child 2"},
                        ],
                    })
                )
            if "SA-01" in cmd:
                return _FakeResult(
                    json.dumps({
                        "success": True,
                        "workItem": {
                            "description": "No ACs here.",
                        },
                    })
                )
            if "SA-02" in cmd:
                return _FakeResult(
                    json.dumps({
                        "success": True,
                        "workItem": {
                            "description": (
                                "## Acceptance Criteria\n"
                                "- AC one\n"
                                "- AC two\n"
                            ),
                        },
                    })
                )
            if "SA-03" in cmd:
                return _FakeResult(
                    json.dumps({
                        "success": True,
                        "workItem": {
                            "description": (
                                "## Acceptance Criteria\n"
                                "- AC three\n"
                            ),
                        },
                    })
                )
            return _FakeResult("{}")

        result = run_coverage_review("SA-01", runner=_custom_runner)
        child_ids = {c["id"] for c in result["child_summary"]}
        assert "SA-02" in child_ids
        assert "SA-03" in child_ids
        for child in result["child_summary"]:
            if child["id"] == "SA-02":
                assert child["ac_count"] == 2
            elif child["id"] == "SA-03":
                assert child["ac_count"] == 1

    def test_numbered_and_bulleted_acs_produce_same_recommendation(self):
        """Decision parity: the same ACs written as an ordered list or as
        bullets yield an identical coverage recommendation."""

        def _make_runner(parent_block: str, child_block: str):
            def _runner(cmd):
                if "--parent" in cmd:
                    return _FakeResult(
                        json.dumps(
                            {
                                "success": True,
                                "children": [{"id": "SA-02", "title": "Child"}],
                            }
                        )
                    )
                if "dep" in cmd and "list" in cmd:
                    return _FakeResult(
                        json.dumps({"success": True, "dependencies": []})
                    )
                if "SA-01" in cmd:
                    return _FakeResult(
                        json.dumps(
                            {
                                "success": True,
                                "workItem": {
                                    "description": "## Acceptance Criteria\n"
                                    + parent_block,
                                },
                            }
                        )
                    )
                if "SA-02" in cmd:
                    return _FakeResult(
                        json.dumps(
                            {
                                "success": True,
                                "workItem": {
                                    "description": "## Acceptance Criteria\n"
                                    + child_block,
                                },
                            }
                        )
                    )
                return _FakeResult("{}")

            return _runner

        numbered = run_coverage_review(
            "SA-01",
            runner=_make_runner(
                "1. System must encrypt all data\n",
                "1. User can view profile\n",
            ),
        )
        bulleted = run_coverage_review(
            "SA-01",
            runner=_make_runner(
                "- System must encrypt all data\n",
                "- User can view profile\n",
            ),
        )

        assert numbered["parent_acs"] == bulleted["parent_acs"] == [
            "System must encrypt all data"
        ]
        assert numbered["recommendation"] == bulleted["recommendation"]
        assert numbered["recommendation"] == "stop"

    def test_unparseable_ac_section_fails_closed(self):
        """An AC section whose entries cannot be parsed must not produce a
        vacuous 100% pass: the review stops with an explicit warning."""

        def _custom_runner(cmd):
            if "--parent" in cmd:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "children": [{"id": "SA-02", "title": "Child"}],
                        }
                    )
                )
            if "dep" in cmd and "list" in cmd:
                return _FakeResult(
                    json.dumps({"success": True, "dependencies": []})
                )
            if "SA-01" in cmd:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "workItem": {
                                "description": (
                                    "## Acceptance Criteria\n"
                                    "* star bullet one\n"
                                    "* star bullet two\n"
                                ),
                            },
                        }
                    )
                )
            if "SA-02" in cmd:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "workItem": {
                                "description": (
                                    "## Acceptance Criteria\n"
                                    "- Something else\n"
                                ),
                            },
                        }
                    )
                )
            return _FakeResult("{}")

        result = run_coverage_review("SA-01", runner=_custom_runner)
        assert result["parent_acs"] == []
        assert result["recommendation"] == "stop"
        assert result["coverage"]["fully_covered"] is False
        assert result["warnings"]

    def test_absent_ac_section_is_not_a_failure(self):
        """No AC section at all keeps the existing proceed behaviour (only an
        AC section that exists but cannot be parsed fails closed)."""

        def _custom_runner(cmd):
            if "--parent" in cmd:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "children": [{"id": "SA-02", "title": "Child"}],
                        }
                    )
                )
            if "dep" in cmd and "list" in cmd:
                return _FakeResult(
                    json.dumps({"success": True, "dependencies": []})
                )
            if "SA-01" in cmd:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "workItem": {"description": "No ACs here."},
                        }
                    )
                )
            if "SA-02" in cmd:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "workItem": {
                                "description": (
                                    "## Acceptance Criteria\n"
                                    "- Something\n"
                                ),
                            },
                        }
                    )
                )
            return _FakeResult("{}")

        result = run_coverage_review("SA-01", runner=_custom_runner)
        assert result["recommendation"] == "proceed"
        assert result["warnings"] == []


class TestWrappedAcCoverageRegression:
    """Regression for SA-0MUG36DQ2008DH3L: wrapped AC bullets are compared
    whole, so a child that maps to the full criterion covers it.

    Under the pre-fix first-line-only extraction both sides were truncated to
    fragments, the Jaccard scores fell below the 0.4 coverage threshold, and
    the review reported a false ``stop``. These tests assert the fix: the
    whole criteria are extracted and compared, so coverage is ``proceed``.
    """

    _PARENT_DESCRIPTION = (
        "## Acceptance Criteria\n"
        "- **AC1 — Hermetic git usage:** every test helper that runs real "
        "`git` commands\n"
        "  uses a temporary repository, not the project checkout.\n"
        "- **AC2 — Clean tree:** the helper leaves the working tree untouched\n"
        "  after every run.\n"
    )

    _CHILD_DESCRIPTION = (
        "## Acceptance Criteria\n"
        "- Covers parent criterion AC1: every test helper that\n"
        "  runs real `git` commands uses a temporary repository, not the "
        "project checkout;\n"
        "  hermetic git usage.\n"
        "- Covers parent criterion AC2: the helper\n"
        "  leaves the working tree untouched after every run; clean tree.\n"
    )

    @staticmethod
    def _make_runner(parent_description: str, child_description: str):
        """Serve one parent and one child description to the review."""

        def runner(cmd):
            if "--parent" in cmd:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "workItems": [{"id": "SA-02", "title": "Child"}],
                        }
                    )
                )
            if "dep" in cmd and "list" in cmd:
                return _FakeResult(
                    json.dumps(
                        {"success": True, "inbound": [], "outbound": []}
                    )
                )
            target = next((c for c in cmd if c.startswith("SA-")), None)
            if target == "SA-01":
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "workItem": {"description": parent_description},
                        }
                    )
                )
            if target == "SA-02":
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "workItem": {"description": child_description},
                        }
                    )
                )
            return _FakeResult("{}", returncode=1)

        return runner

    def test_wrapped_parent_acs_covered_by_full_child_mapping(self):
        """A wrapped parent AC and a child bullet restating the full criterion
        yield ``fully_covered: True`` and ``proceed`` (AC2)."""
        result = run_coverage_review(
            "SA-01",
            runner=self._make_runner(
                self._PARENT_DESCRIPTION, self._CHILD_DESCRIPTION
            ),
        )
        assert result["coverage"]["fully_covered"] is True
        assert result["coverage"]["uncovered"] == []
        assert result["coverage"]["coverage_pct"] == 100.0
        assert result["recommendation"] == "proceed"

    def test_first_line_fragments_fall_below_threshold_but_whole_acs_cover(self):
        """AC2: assert the fix, not the bug — the first-line fragments would
        score below the 0.4 coverage threshold, while the whole criteria
        (which the extractor now returns) comfortably clear it."""
        parent_first_line = (
            "**AC1 — Hermetic git usage:** every test helper that runs real "
            "`git` commands"
        )
        child_first_line = "Covers parent criterion AC1: every test helper that"
        assert jaccard_similarity(parent_first_line, child_first_line) < 0.4

        parent_full = (
            "**AC1 — Hermetic git usage:** every test helper that runs real "
            "`git` commands uses a temporary repository, not the project "
            "checkout."
        )
        child_full = (
            "Covers parent criterion AC1: every test helper that runs real "
            "`git` commands uses a temporary repository, not the project "
            "checkout; hermetic git usage."
        )
        assert jaccard_similarity(parent_full, child_full) >= 0.4


class TestTriageGeneratedChildExemption:
    """Triage-generated children are excluded from AC coverage (AC1-AC3).

    Triage-created children carry the ``test-failure`` tag and are incident
    fixes re-parented from elsewhere, not a decomposition of the parent's
    acceptance criteria. They must not block ``plan_complete`` (AC1), while
    genuine feature children stay coverage-checked (AC2). A closed child is
    exempt only when it also carries the tag, so closing an uncovered feature
    child cannot weaken the gate (AC3 default).
    """

    _PARENT_DESCRIPTION = (
        "## Acceptance Criteria\n"
        "- The gate treats triage children as non-decompositions\n"
        "- Genuine feature children stay coverage-checked\n"
    )
    _TRIAGE_DESCRIPTION = (
        "## Acceptance Criteria\n"
        "1. The test passes when run against the latest dev.\n"
        "2. All related documentation is updated.\n"
        "3. Full project test suite passes.\n"
    )
    _UNRELATED_FEATURE_DESCRIPTION = (
        "## Acceptance Criteria\n"
        "- User can view their profile picture\n"
    )

    @staticmethod
    def _make_runner(children: list[dict], descriptions: dict[str, str]):
        """Serve *children* and per-item *descriptions* to the helper."""

        def runner(cmd):
            target = next((c for c in cmd if c.startswith("SA-")), None)
            if "update" in cmd:
                return _FakeResult(json.dumps({"success": True}))
            if "--parent" in cmd:
                return _FakeResult(
                    json.dumps({"success": True, "workItems": children})
                )
            if "dep" in cmd and "list" in cmd:
                return _FakeResult(
                    json.dumps({"success": True, "inbound": [], "outbound": []})
                )
            if "show" in cmd and target in descriptions:
                return _FakeResult(
                    json.dumps(
                        {
                            "success": True,
                            "workItem": {"description": descriptions[target]},
                        }
                    )
                )
            return _FakeResult("{}", returncode=1)

        return runner

    # -- AC1: triage-only children proceed ---------------------------------

    def test_triage_only_children_proceed(self):
        """A parent whose only children are triage items reaches ``proceed``."""
        children = [
            {
                "id": "SA-02",
                "title": "[test-failure] flaky suite",
                "tags": ["test-failure"],
                "status": "open",
            },
            {
                "id": "SA-03",
                "title": "[test-failure] slow suite",
                "tags": ["test-failure"],
                "status": "open",
            },
        ]
        descriptions = {
            "SA-01": self._PARENT_DESCRIPTION,
            "SA-02": self._TRIAGE_DESCRIPTION,
            "SA-03": self._TRIAGE_DESCRIPTION,
        }
        result = run_coverage_review(
            "SA-01", runner=self._make_runner(children, descriptions)
        )
        assert result["recommendation"] == "proceed"
        assert result["coverage"]["fully_covered"] is True
        assert result["unresolvable_conflicts"] == []
        assert {c["id"] for c in result["excluded_children"]} == {"SA-02", "SA-03"}
        # Excluded children stay visible in the summary but are not compared.
        for entry in result["child_summary"]:
            assert entry["excluded"] is True
            assert entry["ac_count"] == 0

    def test_triage_only_children_proceed_without_advancing_stage(self):
        """A triage-only parent proceeds without a stage write (AC1/AC2)."""
        children = [
            {
                "id": "SA-02",
                "title": "[test-failure] flaky suite",
                "tags": ["test-failure"],
                "status": "open",
            },
        ]
        descriptions = {
            "SA-01": self._PARENT_DESCRIPTION,
            "SA-02": self._TRIAGE_DESCRIPTION,
        }
        result = apply_coverage_review(
            "SA-01",
            runner=self._make_runner(children, descriptions),
        )
        assert result["action"] == "proceed"
        assert "advanced" not in result
        assert result["conflicts"] == []

    # -- AC2: genuine feature children still coverage-checked -------------

    def test_mixed_triage_and_feature_children_evaluate_feature(self):
        """With a triage child present, an unrelated feature child still
        produces ``stop`` (it is genuinely evaluated, not exempted)."""
        children = [
            {
                "id": "SA-02",
                "title": "[test-failure] flaky suite",
                "tags": ["test-failure"],
                "status": "open",
            },
            {
                "id": "SA-04",
                "title": "Feature: implement the gate",
                "tags": [],
                "status": "open",
            },
        ]
        descriptions = {
            "SA-01": self._PARENT_DESCRIPTION,
            "SA-02": self._TRIAGE_DESCRIPTION,
            "SA-04": self._UNRELATED_FEATURE_DESCRIPTION,
        }
        result = run_coverage_review(
            "SA-01", runner=self._make_runner(children, descriptions)
        )
        assert result["recommendation"] == "stop"
        assert result["unresolvable_conflicts"]
        assert {c["id"] for c in result["excluded_children"]} == {"SA-02"}
        feature = next(c for c in result["child_summary"] if c["id"] == "SA-04")
        assert feature["excluded"] is False
        assert feature["ac_count"] == 1

    def test_mixed_triage_and_feature_children_proceed_when_feature_covers(self):
        """A triage child is ignored while a covering feature child keeps the
        review at ``proceed``."""
        children = [
            {
                "id": "SA-02",
                "title": "[test-failure] flaky suite",
                "tags": ["test-failure"],
                "status": "open",
            },
            {
                "id": "SA-04",
                "title": "Feature: implement the gate",
                "tags": [],
                "status": "open",
            },
        ]
        descriptions = {
            "SA-01": self._PARENT_DESCRIPTION,
            "SA-02": self._TRIAGE_DESCRIPTION,
            # Feature child restates the parent ACs, so coverage is complete.
            "SA-04": self._PARENT_DESCRIPTION,
        }
        result = run_coverage_review(
            "SA-01", runner=self._make_runner(children, descriptions)
        )
        assert result["recommendation"] == "proceed"
        assert {c["id"] for c in result["excluded_children"]} == {"SA-02"}

    # -- AC3: closed children ---------------------------------------------

    def test_closed_triage_child_is_exempt(self):
        """A closed child that carries the ``test-failure`` tag is exempt."""
        children = [
            {
                "id": "SA-02",
                "title": "[test-failure] flaky suite",
                "tags": ["test-failure"],
                "status": "completed",
            },
        ]
        descriptions = {
            "SA-01": self._PARENT_DESCRIPTION,
            "SA-02": self._TRIAGE_DESCRIPTION,
        }
        result = run_coverage_review(
            "SA-01", runner=self._make_runner(children, descriptions)
        )
        assert result["recommendation"] == "proceed"
        assert {c["id"] for c in result["excluded_children"]} == {"SA-02"}

    def test_closed_feature_child_still_participates(self):
        """A closed tag-less feature child is still coverage-checked, so
        closing an uncovered feature child cannot weaken the gate (AC3
        documented default)."""
        children = [
            {
                "id": "SA-05",
                "title": "Feature: implement the gate",
                "tags": [],
                "status": "completed",
            },
        ]
        descriptions = {
            "SA-01": self._PARENT_DESCRIPTION,
            "SA-05": self._UNRELATED_FEATURE_DESCRIPTION,
        }
        result = run_coverage_review(
            "SA-01", runner=self._make_runner(children, descriptions)
        )
        assert result["recommendation"] == "stop"
        assert result["excluded_children"] == []
        feature = next(c for c in result["child_summary"] if c["id"] == "SA-05")
        assert feature["excluded"] is False
        assert feature["ac_count"] == 1


class TestIsTriageGeneratedChild:
    """The triage marker is the ``test-failure`` tag, never the title/status."""

    def test_tagged_child_is_triage_generated(self):
        assert is_triage_generated_child({"tags": ["test-failure"]}) is True

    def test_untagged_child_is_not_triage_generated(self):
        assert is_triage_generated_child({"tags": []}) is False
        assert is_triage_generated_child({}) is False

    def test_other_tags_do_not_exempt(self):
        assert is_triage_generated_child({"tags": ["flaky", "frontend"]}) is False

    def test_title_prefix_without_tag_is_not_exempt(self):
        """The ``[test-failure]`` title prefix alone is not the marker."""
        assert (
            is_triage_generated_child(
                {"title": "[test-failure] something", "tags": []}
            )
            is False
        )

    def test_comma_separated_tag_string_is_accepted(self):
        assert is_triage_generated_child({"tags": "flaky,test-failure"}) is True


class TestExtractAcsFromItem:
    """Verify AC extraction via ``wl show`` subprocess."""

    def test_success_returns_acs(self):
        """A successful fetch extracts ACs from the description."""
        runner = _FakeWlRunner()
        runner.register(
            "show:SA-01",
            {
                "id": "SA-01",
                "title": "Test",
                "description": (
                    "## Acceptance Criteria\n"
                    "- First AC\n"
                    "- Second AC\n"
                ),
            },
        )
        acs = extract_acs_from_item("SA-01", runner=runner)
        assert "First AC" in acs
        assert "Second AC" in acs

    def test_failed_fetch_returns_empty(self):
        """A failed fetch returns an empty list."""
        acs = extract_acs_from_item("SA-01", runner=_FakeWlRunner())
        assert acs == []


class TestPreMigrationStoreFallback:
    """Reuse the shared AC-table fixtures (SA-0MWY74267003UVSD).

    A store that has not run ``wl doctor upgrade`` has no AC rows and an
    installed ``wl`` that does not understand ``ac``. The shared reader must
    keep working through the description prose, and the fake runner means no
    test spawns the real CLI.
    """

    @pytest.mark.parametrize("mode", PRE_MIGRATION_MODES)
    def test_prose_fallback_survives_every_pre_migration_mode(self, mode):
        runner = make_pre_migration_runner(
            mode,
            "SA-01",
            "## Acceptance Criteria\n- First AC\n- Second AC\n",
        )

        assert extract_acs_from_item("SA-01", runner=runner) == [
            "First AC",
            "Second AC",
        ]
        # The reader tried the AC table first, then fell back to the
        # description. Every read went through the fixture runner, never a
        # real subprocess.
        assert runner.calls
        assert runner.calls[0][:3] == ["wl", "ac", "show"]
        assert [call for call in runner.calls if call[:2] == ["wl", "show"]]
        assert all(
            call[:2] == ["wl", "show"] or call[:3] == ["wl", "ac", "show"]
            for call in runner.calls
        )


class TestFetchAcceptanceCriteria:
    """The shared AC reader: table first, prose as the documented fallback.

    Contract: SA-0MWY743AP002657H (shared AC reader with prose fallback). The
    reader is read-only and must keep working against a store that has not run
    ``wl doctor upgrade``.
    """

    ITEM = "SA-01"

    def test_table_path_returns_one_structured_row_per_criterion(self):
        runner = make_migrated_runner(self.ITEM)

        rows = fetch_acceptance_criteria(self.ITEM, runner=runner)

        expected = default_criteria(self.ITEM)
        assert [row["text"] for row in rows] == [r["text"] for r in expected]
        assert [row["status"] for row in rows] == list(AC_STATUSES)
        assert [row["position"] for row in rows] == [0, 1, 2, 3]
        assert all(row["id"] for row in rows)
        assert all(row["source"] == "table" for row in rows)

    def test_table_path_preserves_modified_metadata(self):
        runner = make_migrated_runner(self.ITEM)

        modified = [
            row
            for row in fetch_acceptance_criteria(self.ITEM, runner=runner)
            if row["status"] == "modified"
        ]

        assert len(modified) == 1
        assert modified[0]["original_text"]
        assert modified[0]["justification"]
        assert modified[0]["original_text"] != modified[0]["text"]

    def test_reader_queries_the_ac_table_first(self):
        runner = make_migrated_runner(self.ITEM)

        fetch_acceptance_criteria(self.ITEM, runner=runner)

        assert runner.calls[0] == ["wl", "ac", "show", self.ITEM, "--json"]

    def test_reader_is_read_only(self):
        """The reader must never write to the acceptance-criteria table."""
        runner = make_migrated_runner(self.ITEM)

        fetch_acceptance_criteria(self.ITEM, runner=runner)

        write_verbs = {"add", "create", "update", "delete", "close", "comment"}
        for call in runner.calls:
            assert not (write_verbs & set(call)), call
        assert runner.calls == [["wl", "ac", "show", self.ITEM, "--json"]]

    @pytest.mark.parametrize("mode", PRE_MIGRATION_MODES)
    def test_fallback_marks_rows_source_prose(self, mode):
        runner = make_pre_migration_runner(
            mode,
            self.ITEM,
            "## Acceptance Criteria\n- First AC\n- Second AC\n",
        )

        rows = fetch_acceptance_criteria(self.ITEM, runner=runner)

        assert [row["text"] for row in rows] == ["First AC", "Second AC"]
        assert [row["position"] for row in rows] == [0, 1]
        assert all(row["source"] == "prose" for row in rows)
        # No table metadata exists for a prose row.
        assert all(row["id"] is None for row in rows)
        assert all(row["status"] is None for row in rows)
        assert all(row["original_text"] is None for row in rows)
        assert all(row["justification"] is None for row in rows)

    def test_empty_table_falls_back_to_prose(self):
        """A migrated store with no rows for this item is the fallback state."""
        runner = make_migrated_runner(self.ITEM, criteria=[])
        runner.set_description(
            self.ITEM, "## Acceptance Criteria\n- Only prose\n"
        )

        rows = fetch_acceptance_criteria(self.ITEM, runner=runner)

        assert [row["text"] for row in rows] == ["Only prose"]
        assert all(row["source"] == "prose" for row in rows)

    def test_missing_item_returns_empty(self):
        runner = make_migrated_runner(self.ITEM, criteria=[])

        assert fetch_acceptance_criteria(self.ITEM, runner=runner) == []

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param("object", id="object-with-criteria"),
            pytest.param("array", id="bare-array"),
        ],
    )
    def test_json_shape_tolerance(self, payload):
        """Both ``{criteria: [...]}`` and a bare array are accepted."""
        migrated = migrated_payload(self.ITEM)
        raw = migrated if payload == "object" else migrated["criteria"]

        class _RawAcRunner:
            def __call__(self, cmd):
                if "ac" in cmd:
                    return _FakeResult(json.dumps(raw))
                return _FakeResult("{}", returncode=1)

        rows = fetch_acceptance_criteria(self.ITEM, runner=_RawAcRunner())

        assert [row["text"] for row in rows] == [
            r["text"] for r in migrated["criteria"]
        ]
        assert all(row["source"] == "table" for row in rows)

    def test_extract_acs_from_item_delegates_to_the_table(self):
        """The string-returning helper reads table rows, not stale prose."""
        runner = make_migrated_runner(self.ITEM)
        runner.set_description(
            self.ITEM, "## Acceptance Criteria\n- Stale prose AC\n"
        )

        acs = extract_acs_from_item(self.ITEM, runner=runner)

        assert acs == [r["text"] for r in default_criteria(self.ITEM)]
        assert "Stale prose AC" not in acs


# =========================================================================
# 7. Integration: coverage_map structure
# =========================================================================


class TestCoverageMapStructure:
    """Verify the internal structure of coverage_map."""

    def test_coverage_map_keys_are_parent_indices(self):
        """Coverage map keys are integer indices of parent ACs."""
        parent_acs = ["A", "B", "C"]
        child_acs_list = [
            ["A match"],
            ["B match", "C match"],
        ]
        result = compute_coverage(parent_acs, child_acs_list, similarity_threshold=0.0)
        assert set(result["coverage_map"].keys()) == {0, 1, 2}

    def test_coverage_map_values_are_list_of_child_indices(self):
        """Coverage map values are lists of child indices that cover the parent."""
        parent_acs = ["Parent"]
        child_acs_list = [
            ["No match"],
            ["Close match"],
        ]
        result = compute_coverage(parent_acs, child_acs_list, similarity_threshold=0.0)
        for child_idx in result["coverage_map"].get(0, []):
            assert isinstance(child_idx, int)


# =========================================================================
# 8. Table-aware coverage comparison (SA-0MWY744IX003ZU2L)
# =========================================================================

PARENT_ID = "SA-01"
CHILD_ID = "SA-02"


class _TableReviewRunner:
    """Serve a migrated parent/child pair to the coverage review.

    ``wl ac show`` answers from the registered rows, ``wl list --parent`` from
    the registered children and ``wl dep list`` with no edges. This is the
    minimal surface ``run_coverage_review`` touches, so the test exercises the
    production reader/review path without a real store.
    """

    def __init__(
        self,
        parent_rows: list[dict],
        child_rows: list[dict],
        *,
        children: list[dict] | None = None,
    ):
        self._criteria = {PARENT_ID: parent_rows, CHILD_ID: child_rows}
        self._children = (
            children
            if children is not None
            else [{"id": CHILD_ID, "title": "Child"}]
        )

    def __call__(self, cmd):
        tokens = [str(token) for token in cmd]
        if "ac" in tokens:
            target = next((t for t in tokens if t.startswith("SA-")), None)
            return _FakeResult(
                json.dumps(
                    {"success": True, "criteria": self._criteria.get(target, [])}
                )
            )
        if "list" in tokens and "--parent" in tokens:
            return _FakeResult(
                json.dumps({"success": True, "workItems": self._children})
            )
        if "dep" in tokens and "list" in tokens:
            return _FakeResult(
                json.dumps({"success": True, "dependencies": []})
            )
        return _FakeResult("{}", returncode=1)


def _parent_row(text, position, *, row_id, status="unmet", **kwargs):
    return ac_row(
        text,
        position,
        status=status,
        work_item_id=PARENT_ID,
        row_id=row_id,
        **kwargs,
    )


def _child_row(text, position, *, row_id, status="unmet", **kwargs):
    return ac_row(
        text,
        position,
        status=status,
        work_item_id=CHILD_ID,
        row_id=row_id,
        **kwargs,
    )


class TestTableAwareCoverageComparison:
    """Table rows compare by identity; prose keeps similarity (AC1-AC4)."""

    def test_id_match_covers_regardless_of_text_similarity(self):
        """A child row with the parent row's id covers it, whatever it says."""
        parent = [_parent_row("Encrypt data at rest in the vault", 0, row_id="SA-A0001")]
        child = [[_child_row("Completely unrelated wording", 0, row_id="SA-A0001")]]

        result = compute_coverage(parent, child)

        assert result["fully_covered"] is True
        assert result["uncovered"] == []
        assert result["coverage_map"] == {0: [0]}

    def test_table_rows_without_a_shared_id_do_not_use_similarity(self):
        """Both sides migrated and ids differ: a near-identical wording is a
        gap, not a silent similarity match."""
        parent = [
            _parent_row("System must encrypt all data at rest", 0, row_id="SA-A0001")
        ]
        child = [
            [
                _child_row(
                    "System must encrypt all data at rest in storage",
                    0,
                    row_id="SA-A0009",
                )
            ]
        ]

        result = compute_coverage(parent, child)

        assert result["fully_covered"] is False
        assert result["uncovered"] == ["System must encrypt all data at rest"]

    def test_prose_parent_uses_similarity_unchanged(self):
        """A prose parent side keeps the historical Jaccard comparison."""
        child = [
            [
                _child_row(
                    "System must encrypt all data at rest in storage",
                    0,
                    row_id="SA-A0009",
                )
            ]
        ]

        result = compute_coverage(
            ["System must encrypt all data at rest"],
            child,
            similarity_threshold=0.4,
        )

        assert result["fully_covered"] is True
        assert result["coverage_map"] == {0: [0]}

    def test_prose_child_uses_similarity_unchanged(self):
        """A prose child side keeps the historical Jaccard comparison."""
        parent = [
            _parent_row("System must encrypt all data at rest", 0, row_id="SA-A0001")
        ]

        result = compute_coverage(
            parent,
            [["System must encrypt all data at rest in storage"]],
            similarity_threshold=0.4,
        )

        assert result["fully_covered"] is True

    def test_met_criterion_is_never_an_uncovered_gap(self):
        """A ``met`` parent criterion is satisfied without a child match."""
        parent = [
            _parent_row("The build is green", 0, row_id="SA-A0001", status="met"),
        ]

        result = compute_coverage(parent, [["Nothing related at all"]])

        assert result["fully_covered"] is True
        assert result["uncovered"] == []
        assert result["met_criteria"][0]["id"] == "SA-A0001"

    def test_review_matches_table_rows_by_id(self):
        """The orchestrator reads row ids and reaches ``proceed``."""
        parent_rows = [
            _parent_row("Parent criterion alpha", 0, row_id="SA-A0001"),
            _parent_row("Parent criterion beta", 1, row_id="SA-A0002"),
        ]
        child_rows = [
            _child_row("Alpha delivered by the child", 0, row_id="SA-A0001"),
            _child_row("Beta delivered by the child", 1, row_id="SA-A0002"),
        ]

        result = run_coverage_review(
            PARENT_ID, runner=_TableReviewRunner(parent_rows, child_rows)
        )

        assert result["recommendation"] == "proceed"
        assert result["coverage"]["fully_covered"] is True
        assert result["parent_acs"] == [
            "Parent criterion alpha",
            "Parent criterion beta",
        ]
        assert result["child_summary"][0]["ac_count"] == 2

    def test_review_met_only_parent_proceeds_with_no_child_match(self):
        """A ``met`` criterion is not even resolved as a gap in the review."""
        parent_rows = [
            _parent_row("Parent criterion alpha", 0, row_id="SA-A0001", status="met")
        ]
        child_rows = [_child_row("Unrelated child work", 0, row_id="SA-A0009")]

        result = run_coverage_review(
            PARENT_ID, runner=_TableReviewRunner(parent_rows, child_rows)
        )

        assert result["recommendation"] == "proceed"
        assert result["resolved_gaps"] == []
        assert result["unresolvable_conflicts"] == []

    def test_review_surfaces_modified_criteria_with_original_and_justification(self):
        """A ``modified`` criterion is reported with its preserved metadata."""
        original = "The documentation is updated"
        justification = "The migration notes section is now required"
        parent_rows = [
            _parent_row("Parent criterion alpha", 0, row_id="SA-A0001"),
            _parent_row(
                "The documentation is updated with migration notes",
                1,
                row_id="SA-A0002",
                status="modified",
                original_text=original,
                justification=justification,
            ),
        ]
        child_rows = [
            _child_row("Alpha delivered", 0, row_id="SA-A0001"),
            _child_row("Docs delivered", 1, row_id="SA-A0002"),
        ]

        result = run_coverage_review(
            PARENT_ID, runner=_TableReviewRunner(parent_rows, child_rows)
        )

        assert result["recommendation"] == "proceed"
        modified = result["modified_criteria"]
        assert len(modified) == 1
        assert modified[0]["id"] == "SA-A0002"
        assert modified[0]["original_text"] == original
        assert modified[0]["justification"] == justification
        assert modified[0]["role"] == "parent"

    def test_review_falls_back_to_similarity_for_prose_child(self):
        """A child with no AC rows is prose (auto-created coverage child)."""
        parent_rows = [
            _parent_row(
                "Feature A login implemented", 0, row_id="SA-A0001"
            )
        ]

        class _ProseChildRunner(_TableReviewRunner):
            def __call__(self, cmd):
                tokens = [str(token) for token in cmd]
                if "ac" in tokens and CHILD_ID in tokens:
                    return _FakeResult(
                        json.dumps({"success": True, "criteria": []})
                    )
                if "show" in tokens and CHILD_ID in tokens:
                    return _FakeResult(
                        json.dumps(
                            {
                                "success": True,
                                "workItem": {
                                    "description": (
                                        "## Acceptance Criteria\n"
                                        "- Feature A login implemented\n"
                                    )
                                },
                            }
                        )
                    )
                return super().__call__(cmd)

        result = run_coverage_review(
            PARENT_ID, runner=_ProseChildRunner(parent_rows, [])
        )

        assert result["recommendation"] == "proceed"
        assert result["coverage"]["fully_covered"] is True


class TestTableAwareGapResolution:
    """``resolve_coverage_gaps`` matches by identity for table rows (AC1-2)."""

    def test_identity_match_resolves_a_table_gap(self):
        parent = _parent_row("Parent criterion alpha", 0, row_id="SA-A0001")
        children = [_child_row("Reworded but the same row", 0, row_id="SA-A0001")]

        result = resolve_coverage_gaps(parent, children)

        assert result["resolved"] is True
        assert result["match_kind"] == "identity"
        assert result["matched_child_id"] == "SA-A0001"
        assert result["conflict"] is False

    def test_similar_table_rows_do_not_auto_close_without_identity(self):
        parent = _parent_row("System must encrypt all data at rest", 0, row_id="SA-A0001")
        children = [
            _child_row(
                "System must encrypt all data at rest in storage",
                0,
                row_id="SA-A0009",
            )
        ]

        result = resolve_coverage_gaps(parent, children)

        assert result["resolved"] is False
        assert result["match_kind"] == "identity"
        # Similar wording is a conflict to review, not a silent auto-close.
        assert result["conflict"] is True

    def test_prose_similarity_still_resolves(self):
        result = resolve_coverage_gaps(
            "System handles OAuth authentication",
            ["System handles OAuth authentication flow"],
            similarity_threshold=0.75,
        )

        assert result["resolved"] is True
        assert result["match_kind"] == "similarity"


def _is_not_started(child: dict) -> bool:
    """True when *child* carries a ``startOn`` that lies in the future.

    Mirrors the real ``wl list`` default, which hides a child whose
    ``startOn`` is still in the future unless ``--include-not-started`` is
    passed (WL-0MXAW6WRD005TSV0).
    """
    raw = child.get("startOn")
    if not raw:
        return False
    try:
        when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    return when > datetime.now(timezone.utc)


class _RunNotBeforeRunner:
    """Serve a run-not-before tree while mimicking ``wl list``'s filter.

    ``wl list --parent`` excludes a child whose ``startOn`` lies in the future
    unless ``--include-not-started`` is supplied. This runner reproduces that
    filter so the regression tests fail when the production command omits the
    flag, and records every command so the flag itself can be asserted.

    Criteria are served as prose (``wl ac show`` returns an empty table, so the
    documented ``wl show`` fallback is exercised) because the comparison only
    needs the historical similarity path here.
    """

    def __init__(
        self,
        children_by_parent: dict[str, list[dict]],
        descriptions: dict[str, str],
    ):
        self._children = children_by_parent
        self._descriptions = descriptions
        #: Every command received, in call order (flag-injected form).
        self.calls: list[list[str]] = []
        self.created: list[str] = []
        self.advanced = False

    def __call__(self, cmd):
        tokens = [str(token) for token in cmd]
        self.calls.append(tokens)
        target = next((t for t in tokens if t.startswith("SA-")), None)

        if "ac" in tokens:
            # Migrated store, no AC rows for this item: prose fallback.
            return _FakeResult(json.dumps({"success": True, "criteria": []}))
        if "list" in tokens and "--parent" in tokens:
            include = "--include-not-started" in tokens
            children = self._children.get(target, [])
            visible = [
                child
                for child in children
                if include or not _is_not_started(child)
            ]
            return _FakeResult(
                json.dumps({"success": True, "workItems": visible})
            )
        if "dep" in tokens and "list" in tokens:
            return _FakeResult(
                json.dumps({"success": True, "inbound": [], "outbound": []})
            )
        if "create" in tokens:
            self.created.append(target or "<unknown>")
            return _FakeResult(
                json.dumps({"success": True, "workItem": {"id": "SA-NEW"}})
            )
        if "update" in tokens:
            self.advanced = True
            return _FakeResult(json.dumps({"success": True}))
        if "show" in tokens and target in self._descriptions:
            return _FakeResult(
                json.dumps(
                    {
                        "success": True,
                        "workItem": {
                            "id": target,
                            "description": self._descriptions[target],
                        },
                    }
                )
            )
        return _FakeResult("{}", returncode=1)


class TestRunNotBeforeChildrenVisibility:
    """The tree walk must see children gated by a future ``startOn``.

    ``wl list`` hides a not-yet-started child by default, so the coverage
    review used to miss a run-not-before child entirely and fail closed on an
    otherwise fully-covered parent (WL-0MXAW6WRD005TSV0).
    """

    _PARENT_DESCRIPTION = (
        "## Acceptance Criteria\n"
        "- Feature A implemented\n"
        "- Feature B implemented\n"
    )
    # The gated child restates the parent's ACs verbatim, so it covers them.
    _GATED_DESCRIPTION = (
        "## Acceptance Criteria\n"
        "- Feature A implemented\n"
        "- Feature B implemented\n"
    )
    _UNRELATED_DESCRIPTION = (
        "## Acceptance Criteria\n"
        "- Unrelated telemetry work\n"
    )

    @staticmethod
    def _gated_child() -> dict:
        """A child whose ``startOn`` is far in the future (run-not-before)."""
        return {
            "id": "SA-02",
            "title": "Gated measurement",
            "startOn": "2999-12-31T23:59:59Z",
        }

    @staticmethod
    def _unrelated_child() -> dict:
        return {"id": "SA-03", "title": "Unrelated work"}

    def _runner(self) -> _RunNotBeforeRunner:
        return _RunNotBeforeRunner(
            {
                "SA-01": [self._gated_child(), self._unrelated_child()],
            },
            {
                "SA-01": self._PARENT_DESCRIPTION,
                "SA-02": self._GATED_DESCRIPTION,
                "SA-03": self._UNRELATED_DESCRIPTION,
            },
        )

    # -- AC1: the list command opts not-started children in --------------

    def test_wl_list_parent_includes_not_started_flag(self):
        """``_wl_show_children`` must ask ``wl list`` to include gated children."""
        runner = self._runner()

        fetch_descendant_tree("SA-01", runner=runner)

        list_calls = [
            call
            for call in runner.calls
            if "list" in call and "--parent" in call
        ]
        assert list_calls, "expected at least one wl list --parent call"
        assert all(
            "--include-not-started" in call for call in list_calls
        ), f"missing --include-not-started in {list_calls!r}"

    # -- AC2: the gated child is visible and counts toward coverage ------

    def test_future_starton_child_appears_and_counts_toward_coverage(self):
        """A future-``startOn`` child is listed and its ACs cover the parent."""
        result = run_coverage_review("SA-01", runner=self._runner())

        summary = {entry["id"]: entry for entry in result["child_summary"]}
        assert "SA-02" in summary
        assert summary["SA-02"]["excluded"] is False
        assert summary["SA-02"]["ac_count"] == 2
        # Child index 0 is the gated child, and it covers both parent ACs.
        assert result["coverage"]["fully_covered"] is True
        assert result["coverage"]["coverage_map"] == {0: [0], 1: [0]}

    # -- AC3: the run-not-before coverer yields ``proceed`` --------------

    def test_run_not_before_only_coverer_recommends_proceed(self):
        """Coverage complete thanks to the gated child ⇒ ``proceed``, not ``stop``."""
        result = run_coverage_review("SA-01", runner=self._runner())

        assert result["recommendation"] == "proceed"

    # -- AC4: no duplicate child is created for the covered AC -----------

    def test_apply_review_creates_no_duplicate_for_gated_coverage(self):
        """``apply_coverage_review`` creates no child when the gated child covers."""
        runner = self._runner()

        result = apply_coverage_review("SA-01", runner=runner)

        assert result["action"] == "proceed"
        assert result["created_children"] == []
        assert runner.created == []
        assert "advanced" not in result
        assert runner.advanced is False


# =========================================================================
# 8b. The coverage review is a pure gate (verdict only, no stage write)
# =========================================================================


class TestCoverageReviewIsAPureGate:
    """AC1/AC2/AC3: the review reports its verdict and never writes the stage.

    ``apply_coverage_review`` used to take ``target_stage`` and advance the item
    on ``proceed``/``auto_close``, which let a plan reach ``plan_complete``
    before its children, estimates and plan comment existed. It is a
    verdict-only gate now: the plan/intake skills advance the stage themselves
    as their last work-item mutation.
    """

    _COVERING_PARENT = (
        "## Acceptance Criteria\n"
        "- Support user authentication via OAuth login\n"
    )
    _GAP_PARENT = (
        "## Acceptance Criteria\n"
        "- Support user authentication via OAuth login\n"
    )
    _STOP_PARENT = "## Acceptance Criteria\n- System must encrypt all data at rest\n"
    _UNRELATED_CHILD = "## Acceptance Criteria\n- User can view profile\n"

    def _runner(
        self, parent_description: str, child_description: str
    ) -> "_ProseRunner":
        return _ProseRunner(
            {"SA-01": parent_description, "SA-02": child_description},
            children={"SA-01": [{"id": "SA-02", "title": "Child"}]},
        )

    def test_proceed_records_the_verdict_without_a_stage_write(self):
        runner = self._runner(self._COVERING_PARENT, self._COVERING_PARENT)

        result = apply_coverage_review("SA-01", runner=runner)

        assert result["action"] == "proceed"
        assert result["review"]["recommendation"] == "proceed"
        assert "advanced" not in result
        assert runner.advanced is False

    def test_auto_close_records_the_verdict_without_a_stage_write(self):
        runner = self._runner(
            self._GAP_PARENT, "## Acceptance Criteria\n- OAuth support\n"
        )

        result = apply_coverage_review("SA-01", runner=runner)

        assert result["action"] == "auto_close"
        assert len(result["created_children"]) == 1
        assert "advanced" not in result
        assert runner.advanced is False
        assert any(
            COVERAGE_COMMENT_MARKER in body and "auto-closed" in body
            for body in runner.comments
        )

    def test_stop_records_the_verdict_without_a_stage_write(self):
        runner = self._runner(self._STOP_PARENT, self._UNRELATED_CHILD)

        result = apply_coverage_review("SA-01", runner=runner)

        assert result["action"] == "stop"
        assert result["created_children"] == []
        assert "advanced" not in result
        assert runner.advanced is False
        assert any(
            COVERAGE_COMMENT_MARKER in body and "stopped" in body
            for body in runner.comments
        )

    def test_target_stage_argument_is_removed_from_the_contract(self):
        runner = self._runner(self._COVERING_PARENT, self._COVERING_PARENT)

        with pytest.raises(TypeError):
            apply_coverage_review(
                "SA-01", target_stage="plan_complete", runner=runner
            )


# =========================================================================
# 9. Labelled block (`**Key Files:**`) inside the AC section
# =========================================================================


#: AC section of WL-0MXAW6WRD005TSV0, verbatim from the worklog store. Its
#: ``**Key Files:**`` block sits *inside* the AC section (the bold label is
#: not a heading), which made the extractor return both file paths as
#: criteria 7 and 8 (WL-0MXAXO0PW002E4NT).
_WL_0MXAW6WRD005TSV0_DESCRIPTION = """## Acceptance Criteria

- [ ] `_wl_show_children` includes not-yet-started children (`--include-not-started`), so a child gated by a future `startOn` is visible to the tree walk.
- [ ] A regression test pins that a child whose `startOn` lies in the future is returned by `fetch_descendant_tree` / appears in `run_coverage_review`'s `child_summary` and counts toward coverage.
- [ ] A regression test pins that a parent whose only covering child is run-not-before reports `recommendation: "proceed"` (not `stop`) when its ACs are otherwise covered.
- [ ] `apply_coverage_review` does not create a duplicate covering child for an AC already covered by a gated child.
- [ ] `python3 skill/shared/tree_coverage.py run-coverage-review WL-0MXANPQKI002I9EY` reports 100% coverage / `proceed` after the fix.
- [ ] Changed-scope test gate green.

**Key Files:**

- `skill/shared/tree_coverage.py`
- `skill/shared/tests/test_tree_coverage.py`

## Impact

Planners stop being told a fully-covered epic has uncovered criteria, and the
coverage review stops creating duplicate children for criteria a
run-not-before child already covers.
"""


class _ProseRunner:
    """Serve item descriptions over prose while an empty AC table is reported.

    Accepts any work-item id (the regression fixture uses a ``WL-`` id, the
    review fixtures use ``SA-`` ids), so it is not tied to one project prefix.
    Pass ``criteria`` to serve migrated-store AC rows as well; the description
    is still served so marker readers can read it.
    """

    def __init__(
        self,
        descriptions: dict[str, str],
        children: dict[str, list[dict]] | None = None,
        criteria: dict[str, list[dict]] | None = None,
    ):
        self._descriptions = descriptions
        self._children = children or {}
        self._criteria = criteria
        #: Titles of every ``wl create`` call, in call order.
        self.created: list[str] = []
        #: Every ``wl create`` command, in call order.
        self.create_commands: list[list[str]] = []
        #: Comment bodies added, in call order.
        self.comments: list[str] = []
        #: Every ``wl update`` command, in call order.
        self.updates: list[list[str]] = []
        self.advanced = False

    @staticmethod
    def _target(tokens: list[str]) -> str | None:
        return next(
            (t for t in tokens if re.match(r"^[A-Z]{2,5}-[A-Z0-9]+$", t)),
            None,
        )

    def __call__(self, cmd):
        tokens = [str(token) for token in cmd]
        target = self._target(tokens)

        if "ac" in tokens:
            # Without ``criteria`` this is the migrated store with no AC rows,
            # so the prose fallback is exercised.
            rows = (
                self._criteria.get(target, [])
                if self._criteria is not None
                else []
            )
            return _FakeResult(json.dumps({"success": True, "criteria": rows}))
        if "list" in tokens and "--parent" in tokens:
            return _FakeResult(
                json.dumps(
                    {
                        "success": True,
                        "workItems": self._children.get(target, []),
                    }
                )
            )
        if "dep" in tokens and "list" in tokens:
            return _FakeResult(
                json.dumps({"success": True, "inbound": [], "outbound": []})
            )
        if "create" in tokens:
            title = ""
            if "--title" in tokens:
                title = tokens[tokens.index("--title") + 1]
            self.created.append(title)
            self.create_commands.append(tokens)
            new_id = f"SA-NEW{len(self.create_commands)}"
            return _FakeResult(
                json.dumps({"success": True, "workItem": {"id": new_id}})
            )
        if "update" in tokens:
            self.advanced = True
            self.updates.append(tokens)
            return _FakeResult(json.dumps({"success": True}))
        if "comment" in tokens:
            if "add" in tokens and "--comment" in tokens:
                self.comments.append(tokens[tokens.index("--comment") + 1])
            return _FakeResult(json.dumps({"success": True}))
        if "show" in tokens and target in self._descriptions:
            return _FakeResult(
                json.dumps(
                    {
                        "success": True,
                        "workItem": {
                            "id": target,
                            "description": self._descriptions[target],
                        },
                    }
                )
            )
        return _FakeResult("{}", returncode=1)


class TestKeyFilesBlockProseReader:
    """AC2: the prose reader returns only the real criteria of a Key Files item.

    The fixture is the verbatim AC section of WL-0MXAW6WRD005TSV0, whose
    ``**Key Files:**`` block previously contributed two file-path rows.
    """

    def _rows(self):
        runner = _ProseRunner(
            {"WL-0MXAW6WRD005TSV0": _WL_0MXAW6WRD005TSV0_DESCRIPTION}
        )
        return fetch_acceptance_criteria("WL-0MXAW6WRD005TSV0", runner=runner)

    def test_returns_exactly_the_six_real_criteria(self):
        rows = self._rows()
        assert len(rows) == 6
        assert [row["position"] for row in rows] == [0, 1, 2, 3, 4, 5]

    def test_no_file_path_rows(self):
        """No row is one of the Key Files bullets — the paths stay in the block."""
        file_paths = {
            "`skill/shared/tree_coverage.py`",
            "`skill/shared/tests/test_tree_coverage.py`",
        }
        for row in self._rows():
            text = row["text"]
            bare = text.removeprefix("[ ] ")
            assert bare not in file_paths

    def test_every_row_is_prose_sourced(self):
        assert {row["source"] for row in self._rows()} == {"prose"}

    def test_last_real_criterion_is_uncontaminated_by_the_label(self):
        assert self._rows()[-1]["text"] == "[ ] Changed-scope test gate green."


class TestKeyFilesBlockCoverageReview:
    """AC3: coverage and gap closure ignore a labelled block's file bullets.

    Before the fix the parent looked like it had three criteria — the real one
    plus two file paths. The file paths matched the child's documentation AC at
    0.2–0.4 similarity: below the coverage floor (0.4) but above the
    auto-close floor (0.2), so ``apply_coverage_review`` invented
    ``Close coverage gap: `skill/shared/tree_coverage.py` `` children.
    """

    _PARENT_DESCRIPTION = (
        "## Acceptance Criteria\n"
        "\n"
        "- Coverage review includes run-not-before children\n"
        "\n"
        "**Key Files:**\n"
        "\n"
        "- `skill/shared/tree_coverage.py`\n"
        "- `skill/shared/tests/test_tree_coverage.py`\n"
        "\n"
        "## Impact\n"
        "\n"
        "Planners stop seeing phantom gaps.\n"
    )
    _CHILD_DESCRIPTION = (
        "## Acceptance Criteria\n"
        "\n"
        "- Coverage review includes run-not-before children\n"
        "- Update the tree_coverage shared helper docs\n"
        "- Update the test_tree_coverage shared helper docs\n"
    )

    def _runner(self) -> _ProseRunner:
        return _ProseRunner(
            {
                "SA-01": self._PARENT_DESCRIPTION,
                "SA-02": self._CHILD_DESCRIPTION,
            },
            children={"SA-01": [{"id": "SA-02", "title": "Gated coverage"}]},
        )

    def test_coverage_pct_computed_over_real_criteria_only(self):
        result = run_coverage_review("SA-01", runner=self._runner())

        assert result["parent_acs"] == [
            "Coverage review includes run-not-before children"
        ]
        assert result["coverage"]["coverage_pct"] == 100.0
        assert result["coverage"]["fully_covered"] is True
        assert result["recommendation"] == "proceed"

    def test_apply_creates_no_file_path_titled_child(self):
        runner = self._runner()

        result = apply_coverage_review("SA-01", runner=runner)

        assert result["action"] == "proceed"
        assert result["created_children"] == []
        assert runner.created == []
        assert "advanced" not in result
        assert runner.advanced is False
        assert not any(title.startswith("Close coverage gap:") for title in runner.created)
        assert not any("tree_coverage.py" in title for title in runner.created)


# =========================================================================
# 10. Parent-AC marker contract, Eight-stub replay and coverage-stub accounting
# =========================================================================

def _ac_section(acs: list[str]) -> str:
    """Render *acs* as a prose ``## Acceptance Criteria`` section."""
    return "## Acceptance Criteria\n" + "\n".join(f"- {ac}" for ac in acs) + "\n"


class TestParseParentAcMarkers:
    """Unit pins for ``parse_parent_ac_markers(description, ac_count=None)``.

    Contract: the reader returns ``{"positions": [...], "warnings": [...]}``.
    Positions are 1-based indices into the parent's reviewed AC order (table
    rows when migrated, prose bullets otherwise), de-duplicated and sorted.
    ``ac_count`` is the optional upper bound used to reject out-of-range
    positions with a warning while keeping valid siblings in the same marker.
    """

    def test_single_position(self):
        from shared.tree_coverage import parse_parent_ac_markers

        result = parse_parent_ac_markers("**Covers parent AC:** 4")

        assert result["positions"] == [4]
        assert result["warnings"] == []

    def test_multiple_positions(self):
        from shared.tree_coverage import parse_parent_ac_markers

        result = parse_parent_ac_markers("**Covers parent AC:** 1, 4, 6")

        assert result["positions"] == [1, 4, 6]
        assert result["warnings"] == []

    def test_space_separated_tokens(self):
        from shared.tree_coverage import parse_parent_ac_markers

        result = parse_parent_ac_markers("**Covers parent AC:** 1 4 6")

        assert result["positions"] == [1, 4, 6]

    def test_hyphen_numeric_range(self):
        from shared.tree_coverage import parse_parent_ac_markers

        result = parse_parent_ac_markers("**Covers parent AC:** 1-3, 6")

        assert result["positions"] == [1, 2, 3, 6]
        assert result["warnings"] == []

    def test_en_dash_numeric_range_with_plural_label(self):
        from shared.tree_coverage import parse_parent_ac_markers

        result = parse_parent_ac_markers("**Covers parent ACs:** 1–3, 6")

        assert result["positions"] == [1, 2, 3, 6]
        assert result["warnings"] == []

    def test_ac_prefixed_tokens(self):
        from shared.tree_coverage import parse_parent_ac_markers

        result = parse_parent_ac_markers("**Covers parent AC:** AC1, AC 4")

        assert result["positions"] == [1, 4]
        assert result["warnings"] == []

    def test_case_insensitive_label_with_optional_plural(self):
        from shared.tree_coverage import parse_parent_ac_markers

        for label in (
            "**covers parent ac:** 2",
            "**COVERS PARENT ACS:** 2",
        ):
            result = parse_parent_ac_markers(label)
            assert result["positions"] == [2], label
            assert result["warnings"] == [], label

    def test_marker_line_anywhere_in_description(self):
        from shared.tree_coverage import parse_parent_ac_markers

        description = (
            "# Child title\n\nSome prose first.\n\n"
            "**Covers parent AC:** 3\n\nMore prose after.\n"
        )

        result = parse_parent_ac_markers(description)

        assert result["positions"] == [3]

    def test_out_of_range_position_warns_and_valid_siblings_still_apply(self):
        from shared.tree_coverage import parse_parent_ac_markers

        result = parse_parent_ac_markers(
            "**Covers parent AC:** 1, 9, 3", ac_count=3
        )

        assert result["positions"] == [1, 3]
        assert result["warnings"]
        assert any("9" in warning for warning in result["warnings"])

    def test_unparseable_token_warns_and_valid_siblings_still_apply(self):
        from shared.tree_coverage import parse_parent_ac_markers

        result = parse_parent_ac_markers(
            "**Covers parent AC:** 1, banana, 3", ac_count=3
        )

        assert result["positions"] == [1, 3]
        assert result["warnings"]
        assert any("banana" in warning for warning in result["warnings"])

    def test_absent_marker_returns_no_positions_and_no_warnings(self):
        from shared.tree_coverage import parse_parent_ac_markers

        result = parse_parent_ac_markers(
            "## Acceptance Criteria\n- A child criterion\n"
        )

        assert result["positions"] == []
        assert result["warnings"] == []


class TestMarkerCoverageIntegration:
    """Markers pre-seed coverage so a marker-covered parent creates no stubs."""

    def test_marker_covered_parent_proceeds_and_creates_no_stub_children(self):
        parent_acs = ["Parent criterion alpha", "Parent criterion beta"]
        children = [
            {"id": "SA-C1", "title": "Feature one"},
            {"id": "SA-C2", "title": "Feature two"},
        ]
        descriptions = {
            "SA-P1": _ac_section(parent_acs),
            "SA-C1": (
                "**Covers parent AC:** 1\n\n"
                + _ac_section(["Completely unrelated child work one"])
            ),
            "SA-C2": (
                "**Covers parent AC:** 2\n\n"
                + _ac_section(["Completely unrelated child work two"])
            ),
        }

        review_runner = _ProseRunner(
            descriptions, children={"SA-P1": children}
        )
        review = run_coverage_review("SA-P1", runner=review_runner)
        assert review["recommendation"] == "proceed"

        apply_runner = _ProseRunner(
            descriptions, children={"SA-P1": children}
        )
        result = apply_coverage_review("SA-P1", runner=apply_runner)
        assert result["action"] == "proceed"
        assert result["created_children"] == []
        assert apply_runner.created == []

    def test_review_surfaces_marker_coverage_mapping(self):
        parent_acs = ["Parent criterion alpha", "Parent criterion beta"]
        children = [
            {"id": "SA-C1", "title": "Feature one"},
            {"id": "SA-C2", "title": "Feature two"},
        ]
        descriptions = {
            "SA-P1": _ac_section(parent_acs),
            "SA-C1": (
                "**Covers parent AC:** 1\n\n"
                + _ac_section(["Unrelated child work one"])
            ),
            "SA-C2": (
                "**Covers parent AC:** 2\n\n"
                + _ac_section(["Unrelated child work two"])
            ),
        }

        review = run_coverage_review(
            "SA-P1",
            runner=_ProseRunner(descriptions, children={"SA-P1": children}),
        )

        mapping = {
            entry["child_id"]: entry["positions"]
            for entry in review["marker_coverage"]
        }
        assert mapping == {"SA-C1": [1], "SA-C2": [2]}
        assert review["warnings"] == []

    def test_marker_warnings_surface_in_review(self):
        parent_acs = ["Parent criterion alpha"]
        children = [{"id": "SA-C1", "title": "Feature one"}]
        descriptions = {
            "SA-P1": _ac_section(parent_acs),
            "SA-C1": (
                "**Covers parent AC:** 1, 9\n\n"
                + _ac_section(["Unrelated child work"])
            ),
        }

        review = run_coverage_review(
            "SA-P1",
            runner=_ProseRunner(descriptions, children={"SA-P1": children}),
        )

        assert review["recommendation"] == "proceed"
        assert any("9" in warning for warning in review["warnings"])
        assert review["marker_coverage"][0]["positions"] == [1]


#: Live parent ACs of WL-0MXM21EC800532WG, verbatim from the worklog store.
#: The live item has eight ACs (matching the eight deleted ``Close coverage
#: gap:`` stubs this fixture replays); the plan prose's "seven" is a miscount.
_WL_0MXM21EC800532WG_PARENT_ID = "WL-0MXM21EC800532WG"
_WL_0MXM21EC800532WG_PARENT_ACS = [
    "**Lease held for a live audit.** While an admitted audit's dispatched pane is live, herdr keeps that audit's proxy lease fresh (renew inside the proxy TTL). Verified by a test that advances a fake clock past the lease TTL with a live pane and asserts a renew (not a lapse) and that the proxy stub still reports the budget saturated.",
    "**No second audit admitted while one is live.** With `cap=1`, a second audit candidate in any project is refused as `audit-budget-saturated` for as long as the first audit pane is live — including after more than two lease TTLs of wall-clock time. Verified by a regression test that reproduces the reported symptom (fake clock across TTLs, multiple projects, live panes) and fails before the fix.",
    "**Terminal paths release promptly.** A completed, aborted, pane-closed or crashed audit releases its lease (or lets it expire) and never blocks the budget afterwards; the existing pane-close and claim-pipeline release paths keep working. Verified by tests for each terminal path.",
    "**Renewal failure never kills a running audit.** An unreachable/failing proxy at renew time is recorded as evidence and leaves the audit running, while new admissions still fail closed with a named reason. Verified by tests for `unreachable`/`timeout`/`404` renew outcomes.",
    "**Local evidence reflects live audits.** The host dispatch ledger's reported live audit count includes a long-running audit whose pane is live (pane-aware counting and/or heartbeat refresh) and drops it once the pane closes, so the `audit-budget-divergence` evidence no longer reports `live: 0` for running audits. Verified by unit tests on the counting helper.",
    "**Decision-log traceability.** Every renew, lapse and renewal failure is recorded under a named reason token in the downtime decision log, so an operator can explain a dispatch tick from the log alone.",
    "**Validation.** The reproduction/regression tests from AC2 pass, and the changed-scope test gate plus the full project suite pass with the change.",
    "**Documentation.** `docs/dev/downtime-dispatcher.md` (audit-lease section) documents lease renewal across the audit's lifetime, the renewal cadence, the proxy TTL relationship and the failure modes; `CONFIG.md` is updated if a new knob is introduced. All related documentation is updated.",
]

#: The six live feature children of WL-0MXM21EC800532WG, with their verbatim
#: titles/ACs from the worklog store and the parent markers that declare their
#: parent-AC coverage (the marker writer is the linked SorraAgents follow-up).
_WL_0MXM21EC800532WG_CHILDREN = [
    {
        "id": "WL-0MXMH5GFK0072VBX",
        "title": "Red regression tests: audit lease lapses while an audit runs",
        "marker": "2, 7",
        "acs": [
            "A regression test in `packages/herdr/src/downtime-worker.audit-lease-renewal.test.ts` drives one dispatch tick per simulated hour across >2 TTLs with `cap=1`, a live audit pane in project A and an audit candidate in project B, and asserts the B candidate is refused with reason `audit-budget-saturated`; the assertion is on the refusal, not on an incidental error.",
            "The test is proven RED on the pre-fix tree for the documented reason, and that evidence is recorded as a comment on the parent item (expected-versus-actual of the failing assertion; no `--force`-style skips).",
            "The fake clock is injected (`now`/clock seam threaded through the tick and the proxy stub) — no test sleeps on real time, and the whole file runs in under a second.",
            "The proxy stub models the shipped contract: `POST …/audit/lease` grants `cap=1` with `expires_at = acquired_at + 3600 s`, `GET …/audit/availability` derives `live`/`available` from the stub's own lease registry, and `POST …/audit/lease/renew` extends an existing session only.",
            "Unit-test skeletons are authored for the renewal-decision outcome matrix (renew / skip / escalate, plus `unreachable`, `timeout` and `404` failure arms) and for the pane-aware live-audit count; each skeleton is skipped with an explicit `TODO(<feature item id>)` until its implementation item lands, and the skip is removed by that item.",
            "Running the changed-scope gate for this item passes (the new file's failures are the intended RED assertions, tracked as `it.fails`/`test.fails` only where the implementation item is still open).",
        ],
    },
    {
        "id": "WL-0MXMH5P790053EKZ",
        "title": "Renewal decision helper and named reason tokens",
        "marker": "4, 6",
        "acs": [
            "`decideAuditLeaseRenewal({ itemId, paneId, severity, now, lastRenewAt, leaseExpiresAt, renewCount, ttlMs, livePaneIds })` returns exactly one of `renew` (with the item-derived session id `herdr-audit-<itemId>` and the next-due timestamp), `skip` (with reason `pane-not-live`, `not-due` or `no-lease`) or `escalate` (with reason `renewal-bound-exceeded`), and never throws on partial input.",
            "Renewal is due when the served `expiresAt` is within one third of the TTL of expiry, or — when no expiry is served — when `now >= lastRenewAt + interval` with a default interval of 10 minutes and a floor of 60 s.",
            "A pane that is absent from the caller's trusted `livePaneIds` is NEVER renewed (`pane-not-live`), and an UNKNOWN pane projection (`undefined`) is treated as not-live (fail closed) — the helper can never keep a closed audit's lease alive.",
            "An escalation is evidence-only: once a renewal count/time bound is exceeded the arm is `escalate`, and the helper never expresses a release — releasing a genuinely-held lease is not representable in its return type.",
            "The names `audit-lease-renewed`, `audit-lease-renew-failed`, `audit-lease-renewal-bounded` and `audit-lease-lapse-observed` exist in `downtime-log-budget.ts` as exported constants alongside the existing `AUDIT_BUDGET_*` tokens, are accepted by the decision-log event type, and are covered by unit tests asserting the exact strings.",
            "Unit tests cover the full outcome matrix including `unreachable`/`timeout`/`http-404` mapping of renew outcomes to failure evidence (the mapping is a helper in the same module, not in the caller).",
        ],
    },
    {
        "id": "WL-0MXMH5WB10025E19",
        "title": "Renew live audit leases from the pane sweep",
        "marker": "1, 2",
        "acs": [
            "A renewal pass runs on the dispatcher's existing pane-maintenance cadence (fire-and-forget, cadence-bounded, never on the pre-dispatch await path) and, for every host-ledger `kind: \"audit\"` entry whose `paneId` is in the trusted live-pane projection, calls `AuditLeaseClient.renew('herdr-audit-<itemId>')` when the decision helper says `renew`.",
            "With the fake clock advancing past one and two proxy TTLs and a live pane, the F1 regression test turns from RED to GREEN: a renew is observed before each expiry, the stub still reports the budget saturated, and the project-B candidate stays refused as `audit-budget-saturated`.",
            "A failed renew (`unreachable` / `timeout` / `http-404`) is recorded as evidence under `audit-lease-renew-failed` (with the failure arm as `detail`) and the audit is left running — no release, no pane action, no dispatch outcome change; a `404` (lost/expired lease) additionally emits `audit-lease-lapse-observed` and marks the local renewal state lost, so the next pass re-acquires rather than silently believing the lease is held, and the lapse is explainable from the decision log alone (parent AC6).",
            "Each successful renew appends one `audit-lease-renewed` decision-log entry (rate-limited by the existing decision-log min interval so a quiet hour is not flooded) and refreshes the ledger entry's `heartbeatAt`, so the 2 h stale reap cannot drop a live multi-hour audit from the ledger.",
            "An audit whose renewal count exceeds the bound emits `audit-lease-renewal-bounded` once per episode and keeps renewing (fail closed: a live audit's lease is never released), so a wedged-but-alive pane is operator-visible without re-creating the concurrency bug.",
            "Renewal stops with the pane: after the pane is closed or the claim pipeline aborts, no further renew is issued for that item on any later pass, and the existing release path is the only call that touches the lease (asserted by a test that closes the pane and ticks twice more).",
            "The changed-scope gate for this item passes, including the existing `downtime-worker.dispatch-audit-lease.test.ts` acquire/release cover.",
        ],
    },
    {
        "id": "WL-0MXMH6G3N008JNCU",
        "title": "Pane-aware live audit evidence in the divergence log",
        "marker": "5",
        "acs": [
            "`readAuditLocalEvidence` accepts an optional trusted live-pane projection and, when it is present, counts `kind: \"audit\"` entries by pane liveness (`reduceLedgerCounts`) instead of freshness alone.",
            "When the pane projection is UNKNOWN (a failed `herdr pane list`), the read falls back to the freshness count — matching the tri-state contract used by `readHostBudgetStatus` — and the returned evidence records which rule produced the figure (e.g. a `source: \"pane-aware\" | \"freshness\"` field) so the log entry is self-describing.",
            "With a multi-hour live audit entry (heartbeat older than 2 h but a live pane, plus the heartbeat refresh from F3) the reported `live` count is `>= 1` and `detectAuditDivergence` no longer emits a divergence for the observed `proxy {live:1,cap:1,available:false}` / `local {live:0}` shape.",
            "Once the pane closes (pane gone, entry released or stale) the count drops back to `0` — asserted in the same unit test, so the change cannot masquerade as a permanent hold.",
            "Unit tests cover the counting helper's three input shapes (pane-aware with live pane, pane-aware with unknown panes, entry whose pane is absent) and the divergent/agreeing evidence pair; the `audit-budget-divergence` event shape is unchanged for consumers that already parse it apart from the added `source` field.",
            "The `readAuditLocalEvidence` caller in `index.ts` (`getActiveAudit`) threads the SAME `hostBudgetLivePanes(...)` projection the admission path uses, with no extra pane-list subprocess on the refusing path.",
        ],
    },
    {
        "id": "WL-0MXMH6LZG0060SFY",
        "title": "Terminal paths stop renewal then release the lease",
        "marker": "3",
        "acs": [
            "Table-driven tests cover the four terminal paths — audit completes (pane exits), claim-pipeline abort (`downtime-worker.dispatch-claims.ts` rollback), pane close (reaper `releaseAuditLease`), and process crash (no renewal at all) — and each asserts the lease is released or expires within one TTL and the budget is available again afterwards.",
            "Ordering is pinned: on a pane close or claim abort the renewal pass issued in the same tick cannot re-renew the session — a test closes the pane and runs two further renewal passes with an unchanged clock and asserts no renew call is made.",
            "The existing pane-close release (`pane-close-reaper.ts`) and claim-pipeline release keep passing unchanged; no release path is removed, reordered ahead of its log record, or made conditional on the new renewal state.",
            "A crash leaves no renewal behind: the pass is in-process only (no persisted timer/daemon), so restarting herdr performs no renew for a lease whose pane is gone; asserted by a test that re-creates the pass with a stale ledger entry and an empty live-pane projection.",
            "An audit whose pane is live but whose claim was abandoned is not renewed indefinitely: the trusted live-pane projection wins (it is the same source `sweepClosedPanes` uses), so a pane the reaper closes stops being renewed on the next pass.",
            "The changed-scope gate passes, including `pane-close-reaper` and `downtime-worker.dispatch-audit-lease` cover.",
        ],
    },
    {
        "id": "WL-0MXMH6RVU003YZY6",
        "title": "Document audit lease renewal lifetime and failure modes",
        "marker": "8",
        "acs": [
            "The audit-lease section of `docs/dev/downtime-dispatcher.md` documents: acquire-on-admission, renewal by the pane sweep, the default 10-minute cadence with its floor/ceiling and the served-`expiresAt` rule, the relationship to the shipped 1 h proxy TTL, and that renewal stops when the pane stops being live.",
            "The same section documents the failure modes table (`unreachable`, `timeout`, `404` lost lease → re-acquire, `audit-lease-renewal-bounded` escalation) and states explicitly that renewal never releases a lease and a failed renew never stops a running audit.",
            "The decision-log evidence tokens (`audit-lease-renewed`, `audit-lease-renew-failed`, `audit-lease-renewal-bounded`, `audit-lease-lapse-observed`) are listed with what each proves, next to the existing `audit-budget-divergence` token, and the doc's file-reference table names the new renewal module and its exports.",
            "The stale claim that a leaked lease is bounded by the proxy's own expiry is removed or corrected everywhere it appears (`docs/dev/downtime-dispatcher.md`, code comments in `index.ts`), replaced by the real backstops.",
            "The local live-audit evidence description reflects the pane-aware count with its freshness fallback and provenance field.",
            "`CONFIG.md` documents any new knob introduced by F3 (renew interval override and its bounds); if no knob ships, the doc says the cadence is a constant, and the item records that decision.",
            "A docs lint/link check and the changed-scope gate pass.",
        ],
    },
]


class TestReplayWL0MXM21EC800532WG:
    """Fixture replay of WL-0MXM21EC800532WG (the eight-stub reproduction).

    The live parent has eight ACs; all six feature children carry a marker
    covering them (union = 1..8). With markers trusted the review returns
    ``proceed`` and creates no stub children — the pre-fix review created
    eight ``Close coverage gap:`` stubs for those same criteria.
    """

    @staticmethod
    def _children() -> list[dict]:
        return [
            {
                "id": child["id"],
                "title": child["title"],
                "status": "completed",
            }
            for child in _WL_0MXM21EC800532WG_CHILDREN
        ]

    @staticmethod
    def _descriptions() -> dict[str, str]:
        descriptions = {
            _WL_0MXM21EC800532WG_PARENT_ID: _ac_section(
                _WL_0MXM21EC800532WG_PARENT_ACS
            )
        }
        for child in _WL_0MXM21EC800532WG_CHILDREN:
            descriptions[child["id"]] = (
                f"**Covers parent AC:** {child['marker']}\n\n"
                + _ac_section(child["acs"])
            )
        return descriptions

    @staticmethod
    def _unmarked_descriptions() -> dict[str, str]:
        """The live capture today: descriptions verbatim, no marker line.

        The marker *writer* is the linked SorraAgents follow-up
        (SA-0MXO84YZW002WS4M), so the live children do not declare coverage
        yet. Re-running the review on that state must stay inert — no stub
        children, no stage write — so the eight-stub outcome cannot recur
        even before the writer lands.
        """
        descriptions = {
            _WL_0MXM21EC800532WG_PARENT_ID: _ac_section(
                _WL_0MXM21EC800532WG_PARENT_ACS
            )
        }
        for child in _WL_0MXM21EC800532WG_CHILDREN:
            descriptions[child["id"]] = _ac_section(child["acs"])
        return descriptions

    @staticmethod
    def _criteria() -> dict[str, list[dict]]:
        criteria = {
            _WL_0MXM21EC800532WG_PARENT_ID: [
                ac_row(
                    text,
                    position,
                    work_item_id=_WL_0MXM21EC800532WG_PARENT_ID,
                    row_id=f"WL-AP{position:02d}",
                )
                for position, text in enumerate(
                    _WL_0MXM21EC800532WG_PARENT_ACS
                )
            ]
        }
        for child_index, child in enumerate(
            _WL_0MXM21EC800532WG_CHILDREN
        ):
            criteria[child["id"]] = [
                ac_row(
                    text,
                    position,
                    work_item_id=child["id"],
                    row_id=f"WL-AC{child_index}{position:02d}",
                )
                for position, text in enumerate(child["acs"])
            ]
        return criteria

    def test_prose_replay_proceeds_and_creates_no_stub_children(self):
        """The eight-stub reproduction becomes a no-op under markers."""
        parent = _WL_0MXM21EC800532WG_PARENT_ID
        runner = _ProseRunner(
            self._descriptions(), children={parent: self._children()}
        )

        review = run_coverage_review(parent, runner=runner)
        assert review["recommendation"] == "proceed"

        apply_runner = _ProseRunner(
            self._descriptions(), children={parent: self._children()}
        )
        result = apply_coverage_review(parent, runner=apply_runner)
        assert result["created_children"] == []
        assert apply_runner.created == []

    def test_migrated_table_replay_proceeds_and_creates_no_stub_children(self):
        """The same fixture works when parent/child rows come from the table."""
        parent = _WL_0MXM21EC800532WG_PARENT_ID
        runner = _ProseRunner(
            self._descriptions(),
            children={parent: self._children()},
            criteria=self._criteria(),
        )

        review = run_coverage_review(parent, runner=runner)
        assert review["recommendation"] == "proceed"
        assert review["parent_acs"] == _WL_0MXM21EC800532WG_PARENT_ACS

        apply_runner = _ProseRunner(
            self._descriptions(),
            children={parent: self._children()},
            criteria=self._criteria(),
        )
        result = apply_coverage_review(parent, runner=apply_runner)
        assert result["created_children"] == []
        assert apply_runner.created == []

    def test_unmarked_live_capture_creates_no_children_and_never_advances(self):
        """A marker-less live re-run is inert (no stubs, no stage write).

        The live parent's six feature children carry no marker yet, so the
        review cannot proceed; it must stop rather than regenerate the eight
        ``Close coverage gap:`` stubs the pre-fix review created.
        """
        parent = _WL_0MXM21EC800532WG_PARENT_ID
        review_runner = _ProseRunner(
            self._unmarked_descriptions(),
            children={parent: self._children()},
            criteria=self._criteria(),
        )

        review = run_coverage_review(parent, runner=review_runner)
        assert review["recommendation"] == "stop"
        assert review["marker_coverage"] == []
        assert review["stub_children"] == []
        assert len(review["parent_acs"]) == len(
            _WL_0MXM21EC800532WG_PARENT_ACS
        )

        apply_runner = _ProseRunner(
            self._unmarked_descriptions(),
            children={parent: self._children()},
            criteria=self._criteria(),
        )
        result = apply_coverage_review(parent, runner=apply_runner)
        assert result["action"] == "stop"
        assert result["created_children"] == []
        assert apply_runner.created == []
        assert apply_runner.advanced is False
        assert apply_runner.updates == []


class TestCoverageStubAccounting:
    """Generated coverage stubs are tagged, reported separately, and inert."""

    def test_is_coverage_stub_child_mirrors_the_triage_predicate(self):
        from shared.tree_coverage import is_coverage_stub_child

        assert is_coverage_stub_child({"tags": ["coverage-stub"]}) is True
        assert (
            is_coverage_stub_child({"tags": "bug, coverage-stub"}) is True
        )
        assert (
            is_coverage_stub_child(
                {"tags": ["coverage-stub"], "status": "completed"}
            )
            is True
        )
        assert is_coverage_stub_child({"tags": []}) is False
        assert is_coverage_stub_child({}) is False
        assert (
            is_coverage_stub_child(
                {"title": "Close coverage gap: X", "tags": []}
            )
            is False
        )

    def test_stub_only_closure_tags_stubs_reports_them_and_does_not_advance(self):
        parent_desc = _ac_section(
            ["Support user authentication via OAuth login"]
        )
        child_desc = _ac_section(["OAuth support"])
        runner = _ProseRunner(
            {"SA-01": parent_desc, "SA-02": child_desc},
            children={
                "SA-01": [
                    {"id": "SA-02", "title": "Child", "status": "open"}
                ]
            },
        )

        result = apply_coverage_review("SA-01", runner=runner)

        assert result["action"] == "auto_close"
        created = result["created_children"]
        assert created
        create_cmd = next(
            cmd for cmd in runner.create_commands if "create" in cmd
        )
        assert "--tags" in create_cmd
        tags = create_cmd[create_cmd.index("--tags") + 1]
        assert "coverage-stub" in [tag.strip() for tag in tags.split(",")]
        stub_children = result["review"]["stub_children"]
        assert {entry["id"] for entry in stub_children} == set(created)
        # Pure-gate contract: the review issues no stage update. The plan's
        # "advanced is False" is pinned through the runner's observed stage
        # write rather than a result key (SA-0MXN5Y46N007SN78 removed the key).
        assert runner.advanced is False
        assert runner.updates == []
        # The comment states the generated stubs must be planned or replaced
        # before the parent can advance, and names them separately.
        assert any(
            "must be planned or replaced" in body and created[0] in body
            for body in runner.comments
        )

    def test_stub_only_child_set_is_reported_and_never_vacuously_proceeds(self):
        parent_desc = _ac_section(
            ["Support user authentication via OAuth login"]
        )
        stub_child = {
            "id": "SA-STUB",
            "title": "Close coverage gap: Support user authentication",
            "tags": ["coverage-stub"],
            "status": "completed",
        }
        descriptions = {
            "SA-01": parent_desc,
            "SA-STUB": _ac_section(["OAuth support"]),
        }

        review_runner = _ProseRunner(
            descriptions, children={"SA-01": [stub_child]}
        )
        review = run_coverage_review("SA-01", runner=review_runner)
        assert review["recommendation"] != "proceed"
        assert {entry["id"] for entry in review["stub_children"]} == {
            "SA-STUB"
        }

        apply_runner = _ProseRunner(
            descriptions, children={"SA-01": [stub_child]}
        )
        result = apply_coverage_review("SA-01", runner=apply_runner)
        assert result["action"] != "proceed"
        assert apply_runner.advanced is False
        assert apply_runner.updates == []
        # A re-run on a stub-only parent creates no duplicate stubs.
        assert apply_runner.created == []
        assert any(
            "must be planned or replaced" in body
            and "SA-STUB" in body
            for body in apply_runner.comments
        )

    def test_real_child_coverage_proceeds_while_stubs_are_reported(self):
        """Stubs are named separately but real children still decide coverage."""
        parent_desc = _ac_section([
            "Support user authentication via OAuth login"
        ])
        children = [
            {
                "id": "SA-02",
                "title": "Real feature child",
                "tags": [],
                "status": "open",
            },
            {
                "id": "SA-STUB",
                "title": "Close coverage gap: auth",
                "tags": ["coverage-stub"],
                "status": "open",
            },
        ]
        descriptions = {
            "SA-01": parent_desc,
            "SA-02": parent_desc,
            "SA-STUB": _ac_section(["OAuth support"]),
        }
        review = run_coverage_review(
            "SA-01",
            runner=_ProseRunner(descriptions, children={"SA-01": children}),
        )
        assert review["recommendation"] == "proceed"
        assert {entry["id"] for entry in review["stub_children"]} == {
            "SA-STUB"
        }
        assert {entry["id"] for entry in review["excluded_children"]} == set()

    def test_existing_stub_blocks_duplicate_auto_close(self):
        """Re-running with a real partial child and an existing stub stops."""
        parent_desc = _ac_section([
            "Support user authentication via OAuth login"
        ])
        child_desc = _ac_section(["OAuth support"])
        children = [
            {"id": "SA-02", "title": "Child", "status": "open"},
            {
                "id": "SA-STUB",
                "title": "Close coverage gap: auth",
                "tags": ["coverage-stub"],
                "status": "open",
            },
        ]
        descriptions = {
            "SA-01": parent_desc,
            "SA-02": child_desc,
            "SA-STUB": parent_desc,
        }
        runner = _ProseRunner(descriptions, children={"SA-01": children})
        result = apply_coverage_review("SA-01", runner=runner)
        assert result["action"] == "stop"
        assert result["created_children"] == []
        assert runner.created == []
        assert {entry["id"] for entry in result["review"]["stub_children"]} == {
            "SA-STUB"
        }
