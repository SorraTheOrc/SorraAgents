"""Test-first contract: intake preserves refactor identity markers.

Defines, as failing-first tests, the contract that intake's draft application
step preserves the machine-readable ``Refactor-Finding-Key:``,
``Refactor-Fingerprint:`` and ``Refactor-Affected-Lines:`` lines already present
in a refactor item's description (work item SA-0MWLLKFF0005QSWM, parent
SA-0MWL5PKM5005QS9C AC1/AC2/AC5).

The implementation lands in sibling item SA-0MWLLKJ9K002P09V, which introduces
the pure helpers ``extract_refactor_markers(text) -> list[str]`` and
``merge_markers_into_draft(draft, markers) -> str`` in
``skill/intake/scripts/intake.py`` and wires them into ``cmd_finish``. Until
those helpers exist every test skips with an explicit
``not yet implemented (SA-0MWLLKJ9K002P09V)`` reason, matching the
repository's test-first convention (see
``tests/test_refactor/test_dedupe_identity.py``).

Contract summary (asserted below):

- Markers present at line start in the item's current description appear
  verbatim in the applied description, before the draft's first ``##``
  heading (or at the very top when the draft has no leading heading).
- An item with no marker lines gains none — nothing is ever synthesised.
- Re-running the merge is idempotent: each marker line appears exactly once.
- A non-refactor item's description is byte-identical after the merge.
- Marker strings quoted mid-line inside prose are not treated as markers.
- Only the documented marker set is extracted, in order, de-duplicated.
- A ``wl show`` read failure fails closed to "no markers" (draft unchanged).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

from intake.scripts import intake


ITEM_ID = "SA-TESTMARKER001"
_IMPL_ITEM = "SA-0MWLLKJ9K002P09V"

MARKER_KEY = "Refactor-Finding-Key: S112:skill/example/module.py"
MARKER_FINGERPRINT = f"Refactor-Fingerprint: {'a' * 64}"
MARKER_LINES = "Refactor-Affected-Lines: 10, 12, 15"
ALL_MARKERS = (MARKER_KEY, MARKER_FINGERPRINT, MARKER_LINES)

_MARKER_PREFIXES = (
    "Refactor-Finding-Key:",
    "Refactor-Fingerprint:",
    "Refactor-Affected-Lines:",
)


# ---------------------------------------------------------------------------
# Import / capability guards
# ---------------------------------------------------------------------------


def _require_helpers(*names: str):
    """Skip unless every named intake marker helper has landed.

    Per-helper probing means the implementation item (SA-0MWLLKJ9K002P09V)
    turns the tests green as soon as its helpers exist; while they are missing
    the changed-scope gate stays green via an explicit skip.
    """
    missing = [
        name for name in names if not callable(getattr(intake, name, None))
    ]
    if missing:
        pytest.skip(
            "intake marker preservation not yet implemented: missing "
            f"{', '.join(missing)} ({_IMPL_ITEM})"
        )
    return intake


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _hermetic_worklog():
    """Neutralise host worklog discovery for deterministic unit tests."""
    with (
        mock.patch(
            "shared.status_lifecycle._find_worklog_dir_by_prefix",
            return_value=None,
        ),
        mock.patch("shared.status_lifecycle.worklog_dir_flag", return_value=[]),
    ):
        yield


class _FakeWl:
    """Answers ``wl show`` from mutable state and records description updates."""

    def __init__(
        self,
        description: str,
        tags: list[str] | None = None,
        *,
        fail_show: bool = False,
    ) -> None:
        self.description = description
        self.tags = list(tags or [])
        self.fail_show = fail_show
        self.calls: list[list[str]] = []
        self.applied: list[str] = []
        self.applied_paths: list[Path] = []

    def __call__(self, cmd, *args, **kwargs):
        cmd = list(cmd)
        self.calls.append(cmd)
        if "show" in cmd:
            if self.fail_show:
                raise RuntimeError("wl show failed")
            return {
                "success": True,
                "workItem": {
                    "id": ITEM_ID,
                    "description": self.description,
                    "tags": list(self.tags),
                },
            }
        if "update" in cmd and "--description-file" in cmd:
            path = Path(cmd[cmd.index("--description-file") + 1])
            text = path.read_text(encoding="utf-8")
            self.applied.append(text)
            self.applied_paths.append(path)
            self.description = text
            return {"success": True}
        return {"success": True}


def _run_finish(
    tmp_path: Path,
    *,
    draft: str,
    current_description: str,
    tags: list[str] | None = None,
    fail_show: bool = False,
) -> tuple[_FakeWl, Path]:
    """Run ``cmd_finish`` against a mocked worklog store and return the recorder."""
    draft_path = tmp_path / "draft.md"
    draft_path.write_text(draft, encoding="utf-8")
    fake = _FakeWl(current_description, tags, fail_show=fail_show)
    ok = subprocess.CompletedProcess(
        ["wl"], 0, json.dumps({"success": True}), ""
    )
    with (
        mock.patch.object(intake, "run_wl", side_effect=fake),
        mock.patch("shared.status_lifecycle.subprocess.run", return_value=ok),
    ):
        intake.cmd_finish(ITEM_ID, description_file=str(draft_path))
    return fake, draft_path


# ---------------------------------------------------------------------------
# Contract tests
# ---------------------------------------------------------------------------


def test_markers_preserved_before_first_section_heading(tmp_path):
    """(a) Current markers survive verbatim, before the draft's first ``##``."""
    _require_helpers("extract_refactor_markers", "merge_markers_into_draft")
    current = "\n".join(
        [
            "## Code Smell: unbounded-loop",
            "",
            MARKER_KEY,
            MARKER_FINGERPRINT,
            MARKER_LINES,
            "",
            "Original body.",
        ]
    )
    draft = (
        "# Refined title\n\n"
        "## Summary\n\nRewritten summary.\n\n"
        "## Acceptance Criteria\n\n- criterion\n"
    )
    # No Refactor tag: carrying markers alone is enough to gate preservation.
    fake, draft_path = _run_finish(
        tmp_path, draft=draft, current_description=current, tags=[]
    )
    assert len(fake.applied) == 1
    applied = fake.applied[0]
    lines = applied.splitlines()
    for marker in ALL_MARKERS:
        assert lines.count(marker) == 1, f"exact marker line missing: {marker}"
    first_h2 = applied.index("## Summary")
    assert applied.index(MARKER_KEY) < first_h2
    assert applied.index(MARKER_FINGERPRINT) < first_h2
    assert applied.index(MARKER_LINES) < first_h2
    assert (
        applied.index(MARKER_KEY)
        < applied.index(MARKER_FINGERPRINT)
        < applied.index(MARKER_LINES)
    )
    assert applied.startswith("# Refined title")
    # The caller's draft is never mutated, and the applied text comes from a
    # separate temporary file.
    assert draft_path.read_text(encoding="utf-8") == draft
    assert fake.applied_paths[0] != draft_path


def test_item_without_markers_gains_none(tmp_path):
    """(b) An item whose description has no markers gains none."""
    _require_helpers("extract_refactor_markers", "merge_markers_into_draft")
    current = "# Existing item\n\nNo identity markers here.\n"
    draft = "# Refined item\n\n## Summary\n\nNew text.\n"
    fake, _ = _run_finish(
        tmp_path, draft=draft, current_description=current, tags=["Refactor"]
    )
    assert fake.applied == [draft]
    applied = fake.applied[0]
    for prefix in _MARKER_PREFIXES:
        assert prefix not in applied


def test_repeated_finish_does_not_duplicate_markers(tmp_path):
    """(c) Re-running the merge/finish is idempotent."""
    _require_helpers("extract_refactor_markers", "merge_markers_into_draft")
    current = "\n".join(
        [
            "## Code Smell: unbounded-loop",
            "",
            MARKER_KEY,
            MARKER_FINGERPRINT,
            MARKER_LINES,
            "",
        ]
    )
    draft = "# Refined title\n\n## Summary\n\nRewritten summary.\n"

    fake_first, _ = _run_finish(
        tmp_path, draft=draft, current_description=current, tags=["Refactor"]
    )
    first_applied = fake_first.applied[0]

    fake_second, _ = _run_finish(
        tmp_path, draft=draft, current_description=first_applied, tags=["Refactor"]
    )
    second_applied = fake_second.applied[0]

    assert second_applied == first_applied
    for marker in ALL_MARKERS:
        assert second_applied.splitlines().count(marker) == 1


def test_non_refactor_item_description_byte_identical(tmp_path):
    """(d) A non-refactor item's applied description is byte-identical."""
    _require_helpers("extract_refactor_markers", "merge_markers_into_draft")
    current = "# Ordinary task\n\nOriginal description.\n"
    draft = "Draft with odd spacing   \n\n## Details\n\nKept byte for byte.\n\n"
    fake, _ = _run_finish(
        tmp_path, draft=draft, current_description=current, tags=[]
    )
    assert len(fake.applied) == 1
    assert fake.applied[0] == draft


def test_draft_without_leading_heading_places_markers_at_very_top(tmp_path):
    """Heading-less draft: preserved markers go to the very top."""
    _require_helpers("extract_refactor_markers", "merge_markers_into_draft")
    current = "\n".join(["# Original", "", *ALL_MARKERS, ""])
    draft = "Plain opening paragraph with no heading.\n\n## Details\n\nBody.\n"
    fake, _ = _run_finish(
        tmp_path, draft=draft, current_description=current, tags=[]
    )
    applied = fake.applied[0]
    lines = applied.splitlines()
    assert lines[:3] == list(ALL_MARKERS)
    assert applied.index(MARKER_LINES) < applied.index("## Details")
    assert applied.endswith(draft)


def test_midline_marker_mentions_are_not_preserved(tmp_path):
    """Marker strings quoted mid-line inside prose are not markers."""
    helper = _require_helpers(
        "extract_refactor_markers", "merge_markers_into_draft"
    )
    current = "\n".join(
        [
            "# Notes",
            "",
            f'Prose quotes "{MARKER_KEY}" mid-sentence.',
            f"Another sentence mentions {MARKER_FINGERPRINT} inline.",
            f"Final sentence cites {MARKER_LINES} inline.",
            "",
        ]
    )
    assert helper.extract_refactor_markers(current) == []
    draft = "# Refined title\n\n## Summary\n\nBody.\n"
    fake, _ = _run_finish(
        tmp_path, draft=draft, current_description=current, tags=["Refactor"]
    )
    assert fake.applied == [draft]


def test_extract_returns_only_documented_marker_lines_in_order():
    """Only the documented marker set at line start, ordered and de-duplicated."""
    helper = _require_helpers("extract_refactor_markers")
    text = "\n".join(
        [
            "Some preamble",
            MARKER_FINGERPRINT,
            MARKER_KEY,
            "Refactor-Verification-Command: ruff check --select S112 skill/x.py",
            MARKER_LINES,
            MARKER_KEY,
            "",
        ]
    )
    assert helper.extract_refactor_markers(text) == [
        MARKER_FINGERPRINT,
        MARKER_KEY,
        MARKER_LINES,
    ]


def test_show_read_failure_fails_closed_to_draft_unchanged(tmp_path):
    """A failed current-description read behaves as 'no markers'."""
    _require_helpers("extract_refactor_markers", "merge_markers_into_draft")
    current = "\n".join([*ALL_MARKERS, ""])
    draft = "# Refined title\n\n## Summary\n\nBody.\n"
    fake, _ = _run_finish(
        tmp_path,
        draft=draft,
        current_description=current,
        tags=["Refactor"],
        fail_show=True,
    )
    assert fake.applied == [draft]
