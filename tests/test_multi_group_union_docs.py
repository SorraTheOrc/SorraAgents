"""Doc-contract tests for the multi-group changed-scope union.

SA-0MVEJIHIG003WTH9 (slice SA-0MWGB4EAZ0057EU2): the changed-scope gate now
selects the **union of every** test group whose ``paths`` match a changed
file, in both ``run_tests.py`` (the CLI/runner) and ``implement.py`` (the
finish gate). One shared selector owns the union, so both entry points run
the same command set for the same change set — a convergence guarantee an
agent relies on when it validates a cross-skill change locally and then
watches the finish gate.

The reference documents are where an agent learns that contract, so this
module pins it in both directions:

* ``docs/dev/test-skill-reference.md`` documents the selector surface — the
  ``frozenset`` return type, the sorted iteration order that keeps command
  order deterministic, and the outside-group check that spans the union of
  every matched group's ``paths`` (``_changed_outside_group_paths``).
* ``docs/dev/implement-skill-reference.md`` documents the finish gate's use
  of that same selector — ``_run_group_from_changed_files`` running the
  union, the convergence guarantee with ``run_tests.py --scope changed``,
  and the per-command timeout semantics of an N-group run.

Genuine doc↔source cross-checks keep the wording honest rather than pinned
prose: the selector `implement.py` calls is asserted to **be** the runner's
own function (so the convergence sentence cannot drift), and the timeout
fields the docs promise are read from the runner source that emits them.
The behavioural contracts themselves are covered where the code lives
(``skill/test/tests/test_run_tests_scope.py`` and
``tests/test_implement_run_tests_suite_commands.py``); this module does not
re-implement them.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement
from skill.test.scripts import run_tests

TEST_DOC = REPO_ROOT / "docs" / "dev" / "test-skill-reference.md"
IMPLEMENT_DOC = REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"
#: Companion docs that state the same selection order for an operator; they
#: must not keep advertising the old single "smallest group" pick.
TEST_GROUPS_DOC = REPO_ROOT / "docs" / "dev" / "test-groups.md"
NODE_VITEST_DOC = REPO_ROOT / "docs" / "dev" / "node-vitest-selection-order.md"

#: The group-selection step of the changed-scope order in the runner doc.
GROUP_SECTION_START = "1. **Named test groups"
GROUP_SECTION_STOP = "2. **Convention mapping**"

#: The finish-gate section that documents the union run.
GATE_UNION_START = "#### Changed-scope group union in the finish gate"
GATE_UNION_STOP = "#### Gate-failure diagnostics"


def _normalised(path: Path) -> str:
    """Collapse whitespace so assertions survive line rewrapping."""
    assert path.exists(), f"reference doc not found at {path}"
    return " ".join(path.read_text(encoding="utf-8").split())


def _section(document: str, start_marker: str, stop_marker: str) -> str:
    """Return *document* from *start_marker* until the next *stop_marker*."""
    start = document.find(start_marker)
    assert start != -1, f"document must contain {start_marker!r}"
    end = document.find(stop_marker, start + len(start_marker))
    assert end != -1 and end > start, (
        f"{start_marker!r} must be followed by {stop_marker!r}"
    )
    return document[start:end]


def _group_section() -> str:
    return _section(_normalised(TEST_DOC), GROUP_SECTION_START, GROUP_SECTION_STOP)


def _gate_union_section() -> str:
    return _section(_normalised(IMPLEMENT_DOC), GATE_UNION_START, GATE_UNION_STOP)


class TestRunnerReference:
    """The selector's union surface is documented for the runner's readers."""

    def test_selector_is_documented_as_returning_a_frozenset(self) -> None:
        """A caller must expect every match, not one name (AC1)."""
        section = _group_section()

        assert "select_group_from_changed_files" in section
        assert "frozenset" in section
        assert "None" in section, (
            "the doc must state the no-match return (None -> full fallback)"
        )

        # Cross-check: the documented return type is the implemented one.
        signature = inspect.signature(run_tests.select_group_from_changed_files)
        annotation = str(signature.return_annotation)
        assert "frozenset" in annotation, annotation
        assert "None" in annotation, annotation

    def test_selection_group_field_is_documented_as_the_same_set(self) -> None:
        """``ChangedScopeSelection.group`` must not read as a single name."""
        section = _group_section()

        assert "ChangedScopeSelection.group" in section

        group_field = run_tests.ChangedScopeSelection.__annotations__["group"]
        assert "frozenset" in str(group_field), group_field

    def test_sorted_iteration_order_is_documented(self) -> None:
        """Command order must be documented as sorted, never hash order (AC1)."""
        section = _group_section()

        assert "sorted" in section
        assert "hash" in section, (
            "the doc must warn that hash-seed set iteration is not used"
        )

    def test_union_wide_outside_group_check_is_documented(self) -> None:
        """The outside-group check spans every matched group (AC1)."""
        section = _group_section()

        assert "_changed_outside_group_paths" in section
        assert "union" in section

        # Cross-check: the documented helper exists and accepts the matched
        # group names (one name or the iterable of every match).
        assert callable(run_tests._changed_outside_group_paths)
        parameters = inspect.signature(run_tests._changed_outside_group_paths)
        assert "group_names" in parameters.parameters

    def test_multi_group_reason_wording_matches_the_source(self) -> None:
        """The reason an agent sees on a multi-group match is documented."""
        section = _group_section()

        assert "matched groups" in section
        assert "matched groups" in inspect.getsource(
            run_tests.changed_scope_selection
        )


@pytest.mark.parametrize("path", (TEST_GROUPS_DOC, NODE_VITEST_DOC))
def test_companion_docs_describe_the_union_not_a_smallest_pick(
    path: Path,
) -> None:
    """The operator-facing selection-order docs must not contradict the union."""
    text = _normalised(path)

    assert "smallest sufficient group" not in text, (
        f"{path.name} still documents the old single smallest-group pick"
    )
    assert "union" in text, f"{path.name} must state the union of every match"


class TestImplementReference:
    """The finish gate's union run, convergence and timeout are documented."""

    def test_gate_runs_the_union_of_every_matched_group(self) -> None:
        """A cross-skill change set must run every matched suite (AC2)."""
        section = _gate_union_section()

        assert "_run_group_from_changed_files" in section
        assert "union" in section
        assert "sorted" in section, (
            "the documented tooling label must name the sorted group order"
        )
        assert callable(implement._run_group_from_changed_files)

    def test_convergence_with_the_runner_is_a_real_shared_selector(self) -> None:
        """The doc's shared-selector claim must hold for the running code."""
        section = _gate_union_section()

        assert "single source of truth" in section
        assert "changed_scope_selection" in section
        assert "run_tests.py --scope changed" in section

        # The convergence the doc promises is structural: the gate calls the
        # runner's function (no re-derived union). The two modules are loaded
        # under different names (``test.scripts`` vs ``skill.test.scripts``),
        # so compare the function's source rather than object identity.
        gate_selector = implement._changed_scope_selection
        assert gate_selector.__name__ == "changed_scope_selection"
        assert inspect.getsource(gate_selector) == inspect.getsource(
            run_tests.changed_scope_selection
        )
        assert "_changed_scope_selection(" in inspect.getsource(
            implement._run_group_from_changed_files
        )
        assert "group_commands" not in inspect.getsource(
            implement._run_group_from_changed_files
        ), "the gate must not re-derive the group union itself"

    def test_per_command_timeout_for_n_group_runs_is_documented(self) -> None:
        """``timeoutPerCommand`` stays per command across an N-group union."""
        section = _gate_union_section()

        assert "timeoutPerCommand" in section
        for field in ("command_count", "total_timeout_seconds"):
            assert field in section, f"{field} must be documented"

        # Cross-check: the runner really reports both facts for the union.
        runner_source = inspect.getsource(run_tests.run_suite)
        for field in ("command_count", "total_timeout_seconds"):
            assert f'"{field}"' in runner_source, (
                f"the runner no longer reports {field}; the doc would over-claim"
            )
