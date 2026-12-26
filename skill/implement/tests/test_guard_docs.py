
# <!-- REFACTOR-SA-0MY4DRIHC00362Q9
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->

# <!-- REFACTOR-SA-0MXD4A60G0010W0X
# smell: unused_import
# severity: critical
# description: Local variable `prefix` is assigned to but never used
# -->
"""Docs-vs-source consistency for the finish main-checkout guard.

SA-0MVXVC127009T0NP: an agent that hits the finish main-checkout guard reads
`docs/dev/implement-skill-reference.md` § "Finish main-checkout guard" to
predict what the guard will do — which stages it verifies, what the report
entry it is reading carries, which comment it is about to receive and why a
path is or is not allow-listed. A stage added to the code, a report field
renamed, or a test reference that no longer resolves would silently leave that
guidance wrong, so this test fails in either direction:

* every stage the code can record is documented, and the documented stage
  table lists exactly those stages, and
* every report field the document promises exists under the names it shows,
  and every test reference it makes resolves to a real test file (and test
  function where named).

The documents are read as text on purpose: the contract under test *is* the
wording an operator sees. No source grep: the stage vocabulary and field
values come from the production module, the references are resolved on disk.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement

GUARD_DOC = REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"
WORKTREE_DOC = REPO_ROOT / "docs" / "dev" / "worktree-isolation.md"

#: The top-level keys of ``report["steps"]["main_checkout_guard"]`` the
#: document promises, and the keys of one ``guard["verifies"]`` entry.
GUARD_REPORT_FIELDS: tuple[str, ...] = (
    "repo_root",
    "snapshot_at",
    "baseline_paths",
    "own_churn",
    "verifies",
    "verdict",
)
VERIFY_ENTRY_FIELDS: tuple[str, ...] = (
    "stage",
    "at",
    "verdict",
    "offending",
    "actor_evidence",
)

#: Test files that the guard section references without a directory (they live
#: beside this test). A bare name is resolved against the candidate dirs below.
TEST_DIRS: tuple[Path, ...] = (
    REPO_ROOT / "skill" / "implement" / "tests",
    REPO_ROOT / "tests",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _guard_section() -> str:
    """The markdown of the guard section, from its heading to the next `## `."""
    lines = _read(GUARD_DOC).splitlines()
    start = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("## Finish main-checkout guard")
    )
    end = next(
        (i for i, line in enumerate(lines[start + 1 :], start=start + 1)
         if line.startswith("## ")),
        len(lines),
    )
    return "\n".join(lines[start:end])


def _documented_stage_table() -> list[str]:
    """The first-column stage labels of the verify-stage table, in order."""
    lines = _guard_section().splitlines()
    header = next(
        (i for i, line in enumerate(lines) if line.startswith("| Stage |")),
        None,
    )
    assert header is not None, (
        "the guard section lost its verify-stage table: an agent cannot "
        "predict which stages can appear in guard['verifies']"
    )
    stages: list[str] = []
    for row in lines[header + 1 :]:
        if re.match(r"^\|\s*-{3,}", row):
            continue  # the markdown header separator
        match = re.match(r"^\|\s*`([a-z_]+)`\s*\|", row)
        if match is None:
            break
        stages.append(match.group(1))
    return stages


def _stage_row(stage: str) -> str:
    """The markdown table row documenting *stage*."""
    for line in _guard_section().splitlines():
        if re.match(rf"^\|\s*`{re.escape(stage)}`\s*\|", line):
            return line
    raise AssertionError(f"no table row documents verify stage {stage!r}")


def _resolve_test_file(name: str) -> Path | None:
    """Resolve a test-file reference from the guard section to a real file."""
    if name.startswith(("skill/", "tests/")):
        candidate = REPO_ROOT / name
        return candidate if candidate.is_file() else None
    for directory in TEST_DIRS:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    matches = sorted(REPO_ROOT.glob(f"skill/*/tests/{name}"))
    return matches[0] if matches else None


def _test_references(section: str | None = None) -> list[tuple[str, str | None]]:
    """``(file, function or None)`` for every test reference in *section*."""
    pattern = re.compile(r"([\w/\.-]+\.py)(?:::(\w+))?")
    references: list[tuple[str, str | None]] = []
    for match in pattern.finditer(section if section is not None else _guard_section()):
        name = match.group(1)
        if "/" not in name and not name.startswith("test_"):
            continue  # not a test-file reference (e.g. `implement.py`)
        references.append((name, match.group(2)))
    return references


@pytest.mark.parametrize("stage", implement.VERIFY_STAGES)
def test_every_verify_stage_is_documented(stage: str) -> None:
    """A stage the code can record in ``verifies`` must be explained."""
    section = _guard_section()
    assert f"`{stage}`" in section, (
        f"verify stage {stage!r} can appear in guard['verifies'] but is not "
        "documented in the guard section"
    )
    # And it must be in the stage table, not merely mentioned in prose.
    assert stage in _documented_stage_table(), (
        f"verify stage {stage!r} is not listed in the verify-stage table"
    )


def test_documented_stage_table_matches_the_source_vocabulary() -> None:
    """The table lists exactly the stages the code can produce, in order."""
    documented = _documented_stage_table()

    assert documented == list(implement.VERIFY_STAGES), (
        "the documented verify stages and VERIFY_STAGES have drifted: "
        f"documented={documented}, source={list(implement.VERIFY_STAGES)}"
    )


def test_refactor_stage_is_documented_as_advisory() -> None:
    """The non-gating refactor verify must be described as advisory."""
    row = _stage_row("refactor").lower()

    assert "advisory" in row, (
        "the refactor verify row must state that it is advisory — it is "
        "report/comment only and never aborts the run"
    )
    assert "no" in row, (
        "the refactor verify row must state that it does not abort the run"
    )


@pytest.mark.parametrize("field", GUARD_REPORT_FIELDS)
def test_every_guard_report_field_is_documented(field: str) -> None:
    """Each top-level guard report field is documented under its real name."""
    assert f'guard["{field}"]' in _guard_section(), (
        f"guard report field {field!r} is not documented in the guard section"
    )


@pytest.mark.parametrize("field", VERIFY_ENTRY_FIELDS)
def test_every_verify_entry_field_is_documented(field: str) -> None:
    """Each field of a ``verifies`` entry is documented under its real name."""
    assert f"verifies[].{field}" in _guard_section(), (
        f"verify entry field {field!r} is not documented in the guard section"
    )


def test_guard_section_test_references_exist() -> None:
    """Every test file/test function the section names must exist."""
    references = _test_references()
    assert references, (
        "the guard section references no test at all: it must name the "
        "regression pins for the behaviour it documents"
    )
    for name, function in references:
        resolved = _resolve_test_file(name)
        assert resolved is not None, (
            f"the guard section references {name!r}, which does not exist"
        )
        if function is not None:
            assert re.search(
                rf"^def {re.escape(function)}\b", _read(resolved), re.MULTILINE
            ), (
                f"the guard section references {name}::{function}, but "
                f"{resolved.relative_to(REPO_ROOT)} has no such test"
            )


def test_attribution_contract_is_documented() -> None:
    """The attribution contract is where a reader of the guard looks."""
    section = _guard_section()

    assert "own_churn" in section
    assert "observed dirty" in section, (
        "the section must state that own_churn is confined to churn observed "
        "in the finished checkout"
    )
    assert "never allow-listed" in section, (
        "the section must state that deletions are never allow-listed"
    )
    assert "_repository_root_mismatch" in section, (
        "the section must name the finished-repo confinement check"
    )


def test_fail_closed_repo_root_rule_is_documented() -> None:
    """The fail-closed ``repo_root`` resolution rule is documented."""
    section = _guard_section()

    assert "### Fail-closed `repo_root` resolution" in section, (
        "the guard section must have a dedicated fail-closed repo_root rule"
    )
    assert "_resolve_main_repo_root" in section
    assert "derived" in section, (
        "the section must state that the main root is derived, never trusted "
        "from the state file alone"
    )


def test_worktree_isolation_reference_lists_the_failure_path_stages() -> None:
    """The normative main-checkout table names the failure-path stages too."""
    doc = _read(WORKTREE_DOC)

    for stage in implement.VERIFY_STAGES:
        if stage == "refactor":
            continue  # advisory, called out separately in the sentence
        assert f"`{stage}`" in doc, (
            f"worktree-isolation.md does not name the {stage!r} verify stage "
            "in the finish guard row, so its enforcement table is stale"
        )


# ---------------------------------------------------------------------------
# Placement-guard contract (SA-0MWRSDFRL001MBVT)
#
# The tightened rule (parent SA-0MWRCSJK8000H9HA): non-excluded main-checkout
# dirt is a placement violation even when the child's worktree also holds
# work. The docs that an agent reads before/after a refusal must state that,
# enumerate the exemptions that legitimately remain, explain the cwd/sibling
# asymmetry, and give the recovery. These tests pin the wording to the code and
# tests it names so the docs cannot drift back to the retired exemption.
# ---------------------------------------------------------------------------

PLACEMENT_HEADING = "## The placement guard"
STEP_0_5_HEADING = "### Step 0.5"

#: The seven preserved exemption classes and the label each documented row
#: uses. The classification comes from the shipped guard; removing a class from
#: the code (or adding one) must change this tuple and the doc together.
EXEMPTION_LABELS: tuple[str, ...] = (
    "Clean main checkout",
    ".worklog/",
    "ignoreDirtyPaths",
    "Submodule noise",
    "Spawn-failure evidence",
    "Behind-only worktree",
    "Sibling-surface exemption",
    "Foreign-worktree churn",
)

#: The retired exemption sentence family: the docs must no longer claim that a
#: worktree holding work makes every foreign surface unrelated.
RETIRED_EXEMPTION_PHRASES: tuple[str, ...] = (
    "the child's own worktree holding the work makes every other change surface unrelated",
    "worktree holds no work — no dirty files and **no commits ahead of**",
)

#: The single baseline seam the guard routes every foreign dirty path through.
BASELINE_SEAM = "_attributable_foreign_paths"


def _section_under(path: Path, heading: str) -> str:
    """The markdown from *heading* to the next heading of the same or level."""
    lines = _read(path).splitlines()
    level = len(heading) - len(heading.lstrip("#"))
    start = next(
        (i for i, line in enumerate(lines) if line.startswith(heading)),
        None,
    )
    assert start is not None, f"{path.name} lost the {heading!r} section"
    end = next(
        (
            i
            for i, line in enumerate(lines[start + 1 :], start=start + 1)
            if re.match(rf"^#{{{1},{level}}} ", line)
        ),
        len(lines),
    )
    return "\n".join(lines[start:end])


def _placement_section() -> str:
    return _section_under(WORKTREE_DOC, PLACEMENT_HEADING)


def test_placement_guard_states_the_tightened_rule() -> None:
    """Main-checkout dirt is a violation even when the worktree holds work."""
    section = " ".join(_placement_section().split())

    assert "even when the child's worktree also holds work" in section, (
        "the placement guard must state the tightened rule: non-excluded "
        "main-checkout dirt is a violation even when the child's worktree "
        "also holds work"
    )
    for retired in RETIRED_EXEMPTION_PHRASES:
        assert retired not in section, (
            f"the placement guard still states the retired exemption: {retired!r}"
        )


@pytest.mark.parametrize("label", EXEMPTION_LABELS)
def test_placement_guard_enumerates_each_preserved_exemption(label: str) -> None:
    """Every preserved exemption class is named in the placement section."""
    assert label in _placement_section(), (
        f"the placement guard does not enumerate the preserved exemption "
        f"{label!r}; an operator could not predict which dirt is exempt"
    )


def test_placement_guard_explains_the_cwd_sibling_asymmetry() -> None:
    """The finish gate's cwd/sibling asymmetry is spelled out."""
    section = " ".join(_placement_section().split())

    assert "asymmetry" in section.lower(), (
        "the placement guard must name the cwd/sibling asymmetry"
    )
    assert "main-checkout" in section and "scan" in section.lower(), (
        "the asymmetry text must state that the main-checkout scan runs for "
        "every cwd"
    )
    assert "sibling" in section.lower() and "cwd" in section.lower()


def test_placement_guard_gives_the_recovery() -> None:
    """The section tells a refused agent how to clear the violation."""
    section = " ".join(_placement_section().split())

    assert "Move the edit into the worktree" in section, (
        "the placement guard must give the move-into-the-worktree recovery"
    )
    assert "Commit or stash it in the main checkout" in section, (
        "the placement guard must give the commit/stash recovery"
    )


def test_placement_guard_exemption_classes_resolve_to_code_and_tests() -> None:
    """Each exemption/guard name resolves to shipped code and a real test."""
    source = Path(implement.__file__).read_text(encoding="utf-8")

    for symbol in (
        "_worktree_placement_violation",
        "_child_main_checkout_violation",
        "_is_live_foreign_surface",
        "record_session_baseline",
        BASELINE_SEAM,
    ):
        assert f"def {symbol}" in source or symbol in source, (
            f"the placement guard names {symbol!r}, which is not in the code"
        )

    references = _test_references(_placement_section())
    assert references, (
        "the placement guard references no test at all: it must name the "
        "regression pins for the exemptions it documents"
    )
    for name, function in references:
        resolved = _resolve_test_file(name)
        assert resolved is not None, (
            f"the placement guard references {name!r}, which does not exist"
        )
        if function is not None:
            assert re.search(
                rf"^(?:    )?def {re.escape(function)}\b",
                _read(resolved),
                re.MULTILINE,
            ), (
                f"the placement guard references {name}::{function}, but "
                f"{resolved.relative_to(REPO_ROOT)} has no such test"
            )


def test_reference_documents_finish_step_0_5_placement_gate() -> None:
    """The finish reference documents Step 0.5 scanning from inside the tree."""
    section = " ".join(_section_under(GUARD_DOC, STEP_0_5_HEADING).split())

    assert "from inside the worktree" in section, (
        "the Step 0.5 note must state that the main checkout is scanned from "
        "inside the worktree"
    )
    assert "even when the worktree also holds work" in section, (
        "the Step 0.5 note must state the tightened rule"
    )
    assert "cwd" in section, (
        "the Step 0.5 note must state that cwd never short-circuits the scan"
    )
    assert BASELINE_SEAM in section, (
        "the Step 0.5 note must name the baseline seam so the exemption is "
        "predictable"
    )
    assert "worktree_placement" in section, (
        "the Step 0.5 note must keep the worktree_placement report field "
        "accurate"
    )


def test_phase_parent_placement_bullet_states_the_tightened_rule() -> None:
    """The parent-recursion guard bullet no longer states the old rule."""
    text = _read(GUARD_DOC)
    start = text.index("**Worktree placement guard**")
    end = text.index("- A parent with no children", start)
    bullet = " ".join(text[start:end].split())

    assert "even when the worktree also holds work" in bullet, (
        "the phase_parent/phase_drive guard bullet must state the tightened "
        "rule"
    )
    assert "while the main checkout is dirty" not in bullet, (
        "the phase_parent/phase_drive guard bullet still states the retired "
        "worktree-empty condition"
    )
    assert BASELINE_SEAM in bullet, (
        "the guard bullet must name the baseline seam"
    )
