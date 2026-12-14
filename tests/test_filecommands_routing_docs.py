"""Doc-contract tests for the repo-declared ``fileCommands`` routing surface.

SA-0MX6ONPCU004U5TI / SA-0MX6RO4V3009W0I5: a repo declares an ordered
``fileCommands`` list in ``.pi/skills_extensions/test/extension.json`` and
changed-scope selection routes each matching file through the declared command,
with ``{files}`` replaced by the sorted, shell-quoted matches. The routing
itself is covered where the code lives
(``skill/test/tests/test_run_tests_scope.py`` and
``skill/test/tests/test_run_tests_type.py``); this module only keeps the
consumer-facing documentation honest and proves the documented JSON example is
a shape the real reader accepts.

The two documents are:

* ``skill/test/SKILL.md`` — the agent-facing summary (declaration, ``{files}``,
  sorted/quoted substitution, ordering and group precedence, fail-closed rules).
* ``docs/dev/test-skill-reference.md`` — the same contract with the JSON
  example and the validation/error behaviour.

Every assertion cross-checks the prose against the source so a doc cannot drift
from the surface it promises.
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.test.scripts import run_tests

SKILL_DOC = REPO_ROOT / "skill" / "test" / "SKILL.md"
REFERENCE_DOC = REPO_ROOT / "docs" / "dev" / "test-skill-reference.md"
EXTENSIONS_DOC = REPO_ROOT / "docs" / "dev" / "skill-extensions.md"

#: Section markers that bound the fileCommands material in each document.
SKILL_SECTION_START = "**Per-file command routing (`fileCommands`).**"
SKILL_SECTION_STOP = "### 1b. Caching, concurrency and evidence"
REFERENCE_SECTION_START = (
    "#### Per-file command routing (`fileCommands`) (SA-0MX6ONPCU004U5TI)"
)
REFERENCE_SECTION_STOP = "### 2. Scope-aware execution"


def _normalised(path: Path) -> str:
    """Collapse whitespace so assertions survive line rewrapping."""
    assert path.exists(), f"documented surface not found at {path}"
    return " ".join(path.read_text(encoding="utf-8").split())


def _section(text: str, start_marker: str, stop_marker: str) -> str:
    """Return *text* from *start_marker* until the next *stop_marker*."""
    start = text.find(start_marker)
    assert start != -1, f"document must contain {start_marker!r}"
    end = text.find(stop_marker, start + len(start_marker))
    assert end != -1 and end > start, (
        f"{start_marker!r} must be followed by {stop_marker!r}"
    )
    return text[start:end]


def _documented_section(path: Path, start_marker: str, stop_marker: str) -> str:
    return _section(_normalised(path), start_marker, stop_marker)


def _documented_json_example(path: Path, start_marker: str) -> dict:
    """Parse the fenced ``json`` example inside a document's section."""
    raw = path.read_text(encoding="utf-8")
    section_start = raw.find(start_marker)
    assert section_start != -1, f"document must contain {start_marker!r}"
    fence = raw.find("```json", section_start)
    assert fence != -1, "the section must carry a fenced json example"
    body_start = raw.find("\n", fence) + 1
    body_end = raw.find("```", body_start)
    assert body_end != -1, "the json example must be fenced"
    return json.loads(raw[body_start:body_end])


def test_declaration_reader_shape_matches_the_documentation() -> None:
    """The documented keys/placeholder are the ones the reader consumes."""
    assert run_tests.FILES_PLACEHOLDER == "{files}"
    assert run_tests.FileCommandDeclaration._fields == ("pattern", "command")


def test_earliest_match_is_the_routing_precedence() -> None:
    """The doc's "earliest declaration wins" is the implemented matcher."""
    source = inspect.getsource(run_tests._first_matching_declaration)
    assert "fnmatch.fnmatchcase" in source
    assert "enumerate(declarations)" in source


def test_files_substitution_sorts_and_shell_quotes() -> None:
    """``{files}`` really is sorted and shell-quoted as documented."""
    source = inspect.getsource(run_tests._route_declared_files)
    assert "sorted(selected)" in source
    assert "shlex.quote" in source
    assert "FILES_PLACEHOLDER" in source


class TestAgentFacingSummary:
    """``skill/test/SKILL.md`` carries the concise contract an agent reads."""

    def test_documents_declaration_placeholder_and_substitution(self) -> None:
        section = _documented_section(
            SKILL_DOC, SKILL_SECTION_START, SKILL_SECTION_STOP
        )

        assert "fileCommands" in section
        assert "{files}" in section
        assert "sorted" in section
        assert "shell-quoted" in section

    def test_documents_ordering_and_group_precedence(self) -> None:
        section = _documented_section(
            SKILL_DOC, SKILL_SECTION_START, SKILL_SECTION_STOP
        )

        assert "earliest" in section
        assert "precedence" in section
        assert "group" in section
        assert "de-duplicated" in section

    def test_documents_fail_closed_rules(self) -> None:
        section = _documented_section(
            SKILL_DOC, SKILL_SECTION_START, SKILL_SECTION_STOP
        )

        assert "Fail closed" in section or "fail closed" in section
        assert "SkillExtensionError" in section
        assert "extension.json" in section
        assert "without `{files}`" in section


class TestImplementationReference:
    """``docs/dev/test-skill-reference.md`` carries the full contract."""

    def test_documents_the_same_contract_with_validation(self) -> None:
        section = _documented_section(
            REFERENCE_DOC, REFERENCE_SECTION_START, REFERENCE_SECTION_STOP
        )

        for required in (
            "fileCommands",
            "{files}",
            "sorted",
            "shell-quoted",
            "fnmatch",
            "shlex.quote",
            "earliest",
            "precedence",
            "SkillExtensionError",
            "extension.json",
            "CHANGED_SCOPE_DECLARATION_NO_RUNNABLE",
        ):
            assert required in section, f"reference doc must document {required!r}"

    def test_documents_validation_and_error_behaviour(self) -> None:
        section = _documented_section(
            REFERENCE_DOC, REFERENCE_SECTION_START, REFERENCE_SECTION_STOP
        )

        assert "not a JSON array" in section
        assert "not a JSON object" in section
        assert "empty array" in section
        assert "byte-for-byte" in section


@pytest.mark.parametrize(
    ("path", "start_marker"),
    (
        (SKILL_DOC, SKILL_SECTION_START),
        (REFERENCE_DOC, REFERENCE_SECTION_START),
    ),
    ids=("skill-md", "reference"),
)
def test_documented_json_example_is_accepted_by_the_reader(
    path: Path, start_marker: str, tmp_path: Path
) -> None:
    """Every documented example shape is exercised by the real reader.

    The example is parsed from the doc (so a future edit is validated too) and
    written into a throwaway project's extension file; ``file_commands_
    declaration`` must return exactly those entries. That proves the documented
    shape is valid, not illustrative prose that the reader would reject.
    """
    example = _documented_json_example(path, start_marker)
    assert isinstance(example.get("fileCommands"), list)
    assert example["fileCommands"], "the example must declare at least one entry"

    directory = tmp_path / ".pi" / "skills_extensions" / "test"
    directory.mkdir(parents=True)
    (directory / "extension.json").write_text(
        json.dumps(example), encoding="utf-8"
    )

    declarations = run_tests.file_commands_declaration(tmp_path)

    assert len(declarations) == len(example["fileCommands"])
    for declaration, entry in zip(declarations, example["fileCommands"]):
        assert declaration.pattern == entry["pattern"]
        assert declaration.command == entry["command"]
        assert run_tests.FILES_PLACEHOLDER in declaration.command


def test_generic_extension_contract_points_at_the_test_consumer_schema() -> None:
    """The shared extension convention documents the test consumer schema."""
    text = _normalised(EXTENSIONS_DOC)

    assert "Consumer schema: test `fileCommands`" in text
    assert "fileCommands" in text
    assert "{files}" in text
    assert "SkillExtensionError" in text
