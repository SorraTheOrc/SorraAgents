"""Doc-contract tests for the changelog de-duplication and wording rules.

Work item SA-0MX9HJ67M000TBDX (parent SA-0MX915UAR004CLL5) requires the
prior-release digest and wording rules to be documented in the ship skill
reference, with the shipped skill reference copy kept consistent for the
section it covers.  These tests pin the documented contract surfaces:

- ``docs/dev/ship-skill-reference.md`` documents the prior-release digest
  (source, collected text, ID-suffix stripping, fixed bounds, empty/missing
  degradation), the wording rule with its contrasting example, and the
  non-blocking contract.
- ``skill/ship/docs/dev/ship-skill-reference.md`` mirrors the contract for the
  release-focus marker it documents and links back to the dev copy.
- Every exported helper/constant named in the reference exists in
  ``skill/ship/scripts/release/generate-changelog.js``.

The behaviour itself is covered beside the code
(``tests/unit/test-generate-changelog-digest.mjs``,
``tests/unit/test-generate-changelog-focus.mjs`` and the mirrored
``skill/ship/tests/`` suites) — this module only pins the documentation.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEV_DOC = _REPO_ROOT / "docs" / "dev" / "ship-skill-reference.md"
_SKILL_DOC = _REPO_ROOT / "skill" / "ship" / "docs" / "dev" / "ship-skill-reference.md"
_GENERATOR = _REPO_ROOT / "skill" / "ship" / "scripts" / "release" / "generate-changelog.js"

_SECTION_HEADING = "### Changelog de-duplication and wording rules"
_BEFORE_EXAMPLE = "Prevent bar from crashing…"
_AFTER_EXAMPLE = "Hardened foo to prevent bar from crashing when …"
_DOCUMENTED_SYMBOLS = (
    "extractPriorReleaseSummaries",
    "PRIOR_RELEASE_DIGEST_MAX_SECTIONS",
    "PRIOR_RELEASE_DIGEST_MAX_CHARS",
    "CHANGELOG_WORDING_RULES",
)


def _normalised(path: Path) -> str:
    assert path.exists(), f"doc not found at {path}"
    return " ".join(path.read_text(encoding="utf-8").split())


def _section(path: Path, heading: str) -> str:
    """Return the normalised body of the ``### <heading>`` section of *path*."""
    text = path.read_text(encoding="utf-8")
    start = text.find(heading)
    assert start != -1, f"{path} must keep its '{heading}' section"
    match = re.search(r"\n#{1,3} ", text[start + len(heading):])
    end = start + len(heading) + match.start() if match else len(text)
    return " ".join(text[start:end].split())


class TestDevReferenceDocumentsChangelogDedup:
    """AC1/AC2: the dev reference documents the digest, wording rule and contract."""

    def test_prior_release_digest_contract(self):
        section = _section(_DEV_DOC, _SECTION_HEADING)

        assert "extractPriorReleaseSummaries" in section
        assert "## v<version>" in section
        assert "CHANGELOG.md" in section
        assert "Release focus:" in section
        assert "bullet" in section.lower()
        assert "newest first" in section.lower()
        assert "PRIOR_RELEASE_DIGEST_MAX_SECTIONS" in section
        assert "PRIOR_RELEASE_DIGEST_MAX_CHARS" in section
        assert "5 releases" in section
        assert "1 200" in section
        assert "(SA-…)" in section and "suffix" in section.lower()
        assert "undefined" in section and "null" in section
        assert "empty" in section.lower() and "unreadable" in section.lower()

    def test_wording_rule_and_non_blocking_contract(self):
        section = _section(_DEV_DOC, _SECTION_HEADING)
        lowered = section.lower()

        assert "CHANGELOG_WORDING_RULES" in section
        assert "area that changed" in lowered
        assert "outcome as intent" in lowered
        assert _BEFORE_EXAMPLE in section
        assert _AFTER_EXAMPLE in section
        assert "→" in section
        assert "UK English" in section
        assert "non-blocking" in lowered
        assert "llm failure" in lowered
        assert "never fails a release" in lowered


class TestSkillReferenceMirrorsContract:
    """AC3: the shipped skill reference copy is consistent for its sections."""

    def test_skill_copy_carries_the_contract_and_links_back(self):
        section = _section(_SKILL_DOC, _SECTION_HEADING)
        lowered = section.lower()

        assert "PRIOR_RELEASE_DIGEST_MAX_SECTIONS" in section
        assert "PRIOR_RELEASE_DIGEST_MAX_CHARS" in section
        assert "CHANGELOG_WORDING_RULES" in section
        assert "5 releases" in section
        assert "1 200" in section
        assert "(SA-…)" in section and "strip" in lowered
        assert "bullets" in lowered
        assert _BEFORE_EXAMPLE in section
        assert _AFTER_EXAMPLE in section
        assert "UK English" in section
        assert "non-blocking" in lowered
        assert "LLM failure" in section
        assert "never fails a release" in lowered

    def test_both_docs_agree_on_the_example_pair(self):
        for path in (_DEV_DOC, _SKILL_DOC):
            plain = _normalised(path)
            assert _BEFORE_EXAMPLE in plain, f"{path} lacks the before example"
            assert _AFTER_EXAMPLE in plain, f"{path} lacks the after example"

    def test_skill_copy_links_to_the_dev_section(self):
        text = _SKILL_DOC.read_text(encoding="utf-8")
        assert (
            "../../../../docs/dev/ship-skill-reference.md"
            "#changelog-de-duplication-and-wording-rules-sa-0mx915uar004cll5"
        ) in text


class TestDocumentedSymbolsMatchGenerator:
    """AC4: the symbols named in the reference exist in the generator source."""

    def test_documented_exports_exist_in_generator(self):
        source = _GENERATOR.read_text(encoding="utf-8")
        dev_section = _section(_DEV_DOC, _SECTION_HEADING)

        for symbol in _DOCUMENTED_SYMBOLS:
            assert symbol in dev_section, f"reference does not mention {symbol}"
            assert re.search(
                rf"export\s+(?:function|const)\s+{symbol}\b", source
            ), f"{symbol} is documented but not exported by generate-changelog.js"

    def test_documented_bounds_match_the_exported_constants(self):
        source = _GENERATOR.read_text(encoding="utf-8")
        dev_section = _section(_DEV_DOC, _SECTION_HEADING)

        sections_cap = re.search(
            r"PRIOR_RELEASE_DIGEST_MAX_SECTIONS\s*=\s*(\d+)", source
        )
        chars_cap = re.search(r"PRIOR_RELEASE_DIGEST_MAX_CHARS\s*=\s*(\d+)", source)
        assert sections_cap and chars_cap, "bounds constants not found in generator"
        assert f"{sections_cap.group(1)} releases" in dev_section
        digits = chars_cap.group(1)
        formatted = f"{int(digits):,}".replace(",", " ")
        assert formatted in dev_section or digits in dev_section
