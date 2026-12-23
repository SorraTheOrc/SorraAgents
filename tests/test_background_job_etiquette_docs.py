
# <!-- REFACTOR-SA-0MVF595KS003KTNG
# smell: simplification
# severity: medium
# description: Use a single `if` statement instead of nested `if` statements
# -->
"""Tests for the background-job etiquette docs rollout (SA-0MVDP5JTK009HWOT).

Asserts the observable deliverables of the rollout: the canonical shared doc
exists, documents the pattern and the deprecation of fixed ``sleep N``
polling, and every skill/location that launches or waits on background jobs
references it. The legacy bare-``sleep N`` polling recommendation must not
remain in any skill doc (AC3).
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

SHARED_DOC = REPO_ROOT / "skill" / "shared" / "background-job-etiquette.md"
HELPER = REPO_ROOT / "skill" / "shared" / "wait_for_job.py"

#: Locations that launch or wait on background jobs and must reference the
#: shared etiquette section (child AC2).
REQUIRED_REFS = [
    REPO_ROOT / "skill" / "implement" / "SKILL.md",
    REPO_ROOT / "skill" / "audit" / "SKILL.md",
    REPO_ROOT / "docs" / "dev" / "audit-skill-reference.md",
    REPO_ROOT / "skill" / "ship" / "SKILL.md",
    REPO_ROOT / "skill" / "plan" / "SKILL.md",
    REPO_ROOT / "skill" / "test" / "SKILL.md",
    REPO_ROOT / "AGENTS_GLOBAL.md",
]

#: Skills/docs that historically recommended fixed-length polling loops and
#: must not still recommend a bare ``sleep N`` background poll (AC3).
LEGACY_POLL_DOCS = [
    REPO_ROOT / "docs" / "dev" / "audit-skill-reference.md",
]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TestSharedEtiquetteDoc:
    """AC1 — the canonical shared doc exists and defines the pattern."""

    def test_shared_doc_exists(self):
        assert SHARED_DOC.exists(), "shared background-job-etiquette.md must exist"

    def test_documents_launch_prepare_wait_collect_pattern(self):
        text = _text(SHARED_DOC)
        assert "launch → prepare other work → one completion-driven wait" in text
        assert "Collect" in text or "collect" in text

    def test_references_wait_for_job_helper(self):
        text = _text(SHARED_DOC)
        assert "wait_for_job.py" in text
        # The referenced helper must actually exist.
        assert HELPER.exists()

    def test_deprecates_fixed_sleep_polling(self):
        text = _text(SHARED_DOC)
        assert "Deprecated" in text or "deprecated" in text
        assert "sleep" in text.lower()
        assert "model round-trip" in text or "round-trip" in text

    def test_work_item_traceability(self):
        # The doc names the delivering work items (parent + this rollout).
        text = _text(SHARED_DOC)
        assert "SA-0MVCX570P003VLBK" in text
        assert "SA-0MVDP5JTK009HWOT" in text

    def test_doc_states_log_pairing_rule(self):
        """The etiquette doc states --log needs --pattern or another completion marker."""
        text = _text(SHARED_DOC)
        assert "--log" in text and "--pattern" in text
        assert "only tails output" in text


class TestRolloutReferences:
    """AC2 — every listed skill/location references the shared section."""

    def test_each_required_file_references_shared_doc(self):
        missing = [
            str(p.relative_to(REPO_ROOT))
            for p in REQUIRED_REFS
            if not p.exists() or "background-job-etiquette" not in _text(p)
        ]
        assert not missing, (
            "files must reference skill/shared/background-job-etiquette.md: "
            + ", ".join(missing)
        )

    def test_each_required_file_references_the_helper(self):
        missing = [
            str(p.relative_to(REPO_ROOT))
            for p in REQUIRED_REFS
            if "wait_for_job" not in _text(p)
        ]
        assert not missing, (
            "files must reference the wait_for_job.py helper: "
            + ", ".join(missing)
        )


class TestNoLegacySleepPolling:
    """AC3 — no skill doc still recommends a bare fixed-length sleep poll."""

    def test_legacy_docs_do_not_recommend_fixed_poll_loop(self):
        offenders = []
        for path in LEGACY_POLL_DOCS:
            text = _text(path)
            # A bare recommendation of fixed-interval polling (e.g. "report
            # progress every 3 minutes" / "sleep 900; grep") must be gone.
            if "every 3 minutes" in text or "sleep 900; grep" in text:
                offenders.append(str(path.relative_to(REPO_ROOT)))
        assert not offenders, (
            "legacy fixed-length polling recommendations remain: "
            + ", ".join(offenders)
        )

    def test_no_skill_doc_recommends_bare_sleep_n_poll(self):
        offenders = []
        for md in (REPO_ROOT / "skill").glob("*/SKILL.md"):
            text = md.read_text(encoding="utf-8", errors="replace")
            # Only flag recommended patterns (a code block / sentence that
            # *endorses* sleeping), not the deprecation warnings themselves.
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped.startswith((">", "```", "#")) and (
                    "sleep 900" in stripped or "sleep 30" in stripped
                ):
                    offenders.append(f"{md.relative_to(REPO_ROOT)}: {stripped}")
        assert not offenders, (
            "skill docs recommend bare fixed-length sleep polling:\n"
            + "\n".join(offenders)
        )


# ---------------------------------------------------------------------------
# Docs lint: documented wait_for_job.py invocations must satisfy the CLI
# ---------------------------------------------------------------------------

#: Flag tokens recognised inside a documented helper invocation.
_FLAG_RE = re.compile(r"--[a-z][a-z-]*")


def _flags_in(invocation: str) -> set[str]:
    return set(_FLAG_RE.findall(invocation))


def _documented_invocations(text: str) -> list[str]:
    """Extract ``wait_for_job.py`` invocations from markdown *text*.

    Handles fenced code blocks (blockquote-prefixed lines and backslash line
    continuations) and inline code spans (which may soft-wrap across lines).
    Extraction starts at ``wait_for_job.py`` so only the command flags matter.
    """
    invocations: list[str] = []

    def add_block(block: str) -> None:
        block = re.sub(r"(?m)^[ \t]*>[ \t]?", "", block)
        block = re.sub(r"\\\s*\n\s*", " ", block)
        for line in block.splitlines():
            idx = line.find("wait_for_job.py")
            if idx != -1:
                invocations.append(line[idx:])

    def add_inline(span: str) -> None:
        joined = re.sub(r"\s+", " ", span).strip()
        idx = joined.find("wait_for_job.py")
        if idx != -1:
            invocations.append(joined[idx:])

    def take_fence(match: re.Match) -> str:
        add_block(match.group(1))
        return " "

    def take_inline(match: re.Match) -> str:
        span = match.group(2)
        if "wait_for_job.py" in span:
            add_inline(span)
        return " "

    without_fences = re.sub(r"```[^\n]*\n(.*?)```", take_fence, text, flags=re.DOTALL)
    without_code = re.sub(
        r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", take_inline, without_fences, flags=re.DOTALL
    )
    # Plain (unformatted) lines: only a real command, not a prose mention.
    for line in re.sub(r"\\\s*\n\s*", " ", without_code).splitlines():
        idx = line.find("wait_for_job.py")
        if idx != -1 and re.match(r"wait_for_job\.py\s+--", line[idx:]):
            invocations.append(line[idx:])
    return invocations


def _contract_violations(invocation: str) -> list[str]:
    """Return CLI-contract violations for a documented invocation's flags."""
    flags = _flags_in(invocation)
    problems: list[str] = []
    if "--pattern" in flags and "--log" not in flags:
        problems.append("--pattern without --log")
    if "--log" in flags and "--pattern" not in flags and not (
        "--pid" in flags or "--marker" in flags
    ):
        problems.append("bare --log without --pattern or --pid/--marker")
    if not (
        "--pid" in flags
        or "--marker" in flags
        or ("--log" in flags and "--pattern" in flags)
    ):
        problems.append("no completion marker")
    return problems


class TestDocumentedWaitInvocations:
    """Docs lint: every documented wait_for_job.py invocation satisfies the CLI."""

    def _doc_paths(self) -> list[Path]:
        paths = {
            *REPO_ROOT.glob("skill/**/SKILL.md"),
            *REPO_ROOT.glob("docs/dev/*.md"),
            SHARED_DOC,
        }
        return sorted(paths)

    def test_documented_invocations_satisfy_cli_contract(self):
        offenders = []
        count = 0
        for path in self._doc_paths():
            for invocation in _documented_invocations(_text(path)):
                if not _flags_in(invocation):
                    continue  # prose mention, not an invocation
                count += 1
                problems = _contract_violations(invocation)
                if problems:
                    offenders.append(
                        f"{path.relative_to(REPO_ROOT)}: {', '.join(problems)} "
                        f"in {invocation!r}"
                    )
        assert count >= 4, f"expected documented invocations, found {count}"
        assert not offenders, (
            "documented wait_for_job.py invocations violate the CLI contract:\n"
            + "\n".join(offenders)
        )

    def test_bare_log_invocation_is_flagged(self):
        doc = "Run `wait_for_job.py --log /tmp/job.log --timeout 60` to wait.\n"
        invocations = [i for i in _documented_invocations(doc) if _flags_in(i)]
        assert invocations, "extractor found no invocation"
        assert any(_contract_violations(i) for i in invocations)

    def test_bare_log_in_fenced_block_is_flagged(self):
        doc = (
            "```bash\n"
            "python3 skill/shared/wait_for_job.py \\\n"
            "  --log /tmp/job.log --timeout 60\n"
            "```\n"
        )
        invocations = [i for i in _documented_invocations(doc) if _flags_in(i)]
        assert invocations, "extractor found no invocation"
        assert any(_contract_violations(i) for i in invocations)

    def test_valid_invocations_are_not_flagged(self):
        doc = (
            "```bash\n"
            "python3 wait_for_job.py --pid $PID --log /tmp/job.log --timeout 60\n"
            "python3 wait_for_job.py --log /tmp/job.log --pattern done --timeout 60\n"
            "```\n"
        )
        invocations = [i for i in _documented_invocations(doc) if _flags_in(i)]
        assert len(invocations) == 2, invocations
        assert not any(_contract_violations(i) for i in invocations)
