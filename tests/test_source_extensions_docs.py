"""Doc-contract tests for the repo-declared ``sourceExtensions`` vocabulary.

SA-0MX25CSFW0046M3M: the changed-scope fail-closed guard only fires for a
changed path the selectable vocabulary recognises, so a repo whose sources use
suffixes outside ``TRACKED_SOURCE_EXTENSIONS`` had its uncovered files silently
dropped. ``.pi/test-config.json`` now accepts an optional ``sourceExtensions``
list, and ``docs/dev/test-skill-reference.md`` is where an operator (or an
agent) learns the key exists.

These tests pin the doc↔source coupling rather than the prose: the documented
key name must be the constant the runner reads, the documented default
vocabulary must be the one the runner carries, and the documented Rust example
must be the observed blind spot (a group-matched ``rust/**`` file plus a root
``build.rs``). The selection behaviour itself is covered where the code lives
(``skill/test/tests/test_run_tests_groups.py``).
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.test.scripts import run_tests

TEST_DOC = REPO_ROOT / "docs" / "dev" / "test-skill-reference.md"


def _normalised() -> str:
    """The reference doc with whitespace collapsed (survives rewrapping)."""
    assert TEST_DOC.exists(), f"reference doc not found at {TEST_DOC}"
    return " ".join(TEST_DOC.read_text(encoding="utf-8").split())


class TestSourceExtensionsReference:
    """The documented key, default and example match the runner."""

    def test_documented_key_is_the_one_the_runner_reads(self) -> None:
        """The doc's key name must be ``SOURCE_EXTENSIONS_KEY`` itself."""
        doc = _normalised()

        assert run_tests.SOURCE_EXTENSIONS_KEY == "sourceExtensions"
        assert f"`{run_tests.SOURCE_EXTENSIONS_KEY}`" in doc, (
            "the reference must document the key the runner reads"
        )

    def test_default_vocabulary_is_documented_as_unchanged_when_absent(
        self,
    ) -> None:
        """AC2/AC4: the doc states the absent-key default, and it is the code's."""
        doc = _normalised()

        assert "TRACKED_SOURCE_EXTENSIONS" in doc
        assert "with the key absent" in doc.lower()
        for suffix in run_tests.TRACKED_SOURCE_EXTENSIONS:
            assert f"`{suffix}`" in doc, f"default suffix {suffix} undocumented"

    def test_rust_example_is_documented_and_reachable(self) -> None:
        """AC4: the Rust blind spot (``build.rs`` / ``rust/**``) is documented."""
        doc = _normalised()

        assert "`build.rs`" in doc
        assert "`rust/**`" in doc
        assert "CHANGED_SCOPE_GROUP_INCOMPLETE" in doc, (
            "the fail-closed reason the key triggers must be named"
        )

    def test_resolver_is_called_with_a_project_root(self) -> None:
        """The doc's key is read per project root, not from a global."""
        doc = _normalised()
        parameters = inspect.signature(
            run_tests.selectable_source_extensions
        ).parameters

        assert "project_root" in parameters
        assert "project_root" in doc, (
            "the reference must state the key is resolved per project root"
        )
