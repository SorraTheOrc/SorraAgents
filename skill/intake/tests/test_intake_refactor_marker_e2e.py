"""End-to-end regression: an intake-rewritten refactor item suppresses repeats.

Parent ``SA-0MWL5PKM5005QS9C`` AC5/AC7. This module proves the two halves
join up in production code:

* **Half 1** (``skill/intake/scripts/intake.py``) — ``cmd_finish`` preserves
  the ``Refactor-Finding-Key:`` / ``Refactor-Fingerprint:`` /
  ``Refactor-Affected-Lines:`` marker lines through an intake description
  rewrite (unit contract: ``test_intake_marker_preservation.py``).
* **Half 2** (``skill/refactor/workitem_creation.py``) — the pre-creation
  duplicate guard matches a live refactor item either through its marker or,
  for a pre-damaged marker-less legacy item, through the reconstructed
  ``<code>:<path>`` legacy identity (unit contract:
  ``tests/test_refactor/test_dedupe_identity.py``).

The chain is deliberately real end-to-end and uses no re-implemented logic:

1. a smell description is built by ``build_smell_description`` (so the
   marker block can never drift from the production marker format);
2. the real intake ``cmd_finish`` path runs against a mocked ``wl`` and the
   applied description is captured verbatim;
3. the captured description is fed back as the candidate payload of a mocked
   ``wl list`` and the real refactor guard is asked to file the smell again.

No real worklog store is read or mutated — every ``wl`` interaction is
injected/mocked (``run_wl`` for intake, ``subprocess.run`` for the guard).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

from intake.scripts import intake  # noqa: E402
from refactor import workitem_creation as wic  # noqa: E402


ITEM_ID = "SA-0E2E0001"
_MARKER_PREFIXES = (
    "Refactor-Finding-Key:",
    "Refactor-Fingerprint:",
    "Refactor-Affected-Lines:",
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _hermetic_worklog():
    """Neutralise host worklog discovery for deterministic tests."""
    with (
        mock.patch(
            "shared.status_lifecycle._find_worklog_dir_by_prefix",
            return_value=None,
        ),
        mock.patch("shared.status_lifecycle.worklog_dir_flag", return_value=[]),
    ):
        yield


def _cp(
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _make_file(
    tmp_path: Path,
    rel: str = "skill/x.py",
    content: str = "a = 1\n",
) -> Path:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def _smell(
    code: str,
    line: int,
    file_path: str,
    **extra: Any,
) -> dict[str, Any]:
    smell: dict[str, Any] = {
        "file": file_path,
        "line": line,
        "severity": "medium",
        "message": f"{code} finding",
        "source": "linter",
        "smell_type": "lint",
        "code": code,
    }
    smell.update(extra)
    return smell


class _FakeWl:
    """Answers intake's ``wl show`` from state and records description writes."""

    def __init__(
        self,
        description: str,
        tags: list[str] | None = None,
    ) -> None:
        self.description = description
        self.tags = list(tags or [])
        self.applied: list[str] = []

    def __call__(self, cmd, *args, **kwargs):
        cmd = list(cmd)
        if "show" in cmd:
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
            self.description = text
            return {"success": True}
        return {"success": True}


def _run_intake_finish(
    tmp_path: Path,
    *,
    draft: str,
    current_description: str,
    tags: list[str] | None = None,
) -> str:
    """Drive the real ``cmd_finish`` path and return the applied description."""
    draft_path = tmp_path / "draft.md"
    draft_path.write_text(draft, encoding="utf-8")
    fake = _FakeWl(current_description, tags)
    ok = subprocess.CompletedProcess(
        ["wl"], 0, json.dumps({"success": True}), ""
    )
    with (
        mock.patch.object(intake, "run_wl", side_effect=fake),
        mock.patch("shared.status_lifecycle.subprocess.run", return_value=ok),
    ):
        intake.cmd_finish(ITEM_ID, description_file=str(draft_path))
    assert len(fake.applied) == 1, (
        "cmd_finish must apply exactly one description to the item"
    )
    return fake.applied[0]


def _query_aware_run_factory(
    repo_root: Path,
    items: list[dict[str, Any]],
    created: list[list[str]],
    comments: list[list[str]],
    queries: list[list[str]],
):
    """Fake ``subprocess.run`` mirroring ``wl list`` query semantics.

    A positional ``Refactor-Finding-Key:`` search returns only items whose
    title/description actually carry the marker (real substring search cannot
    see marker-less items); ``--tags Refactor`` returns the full refactor
    family. ``git rev-parse`` resolves to *repo_root*; ``wl create`` and
    ``wl comment add`` are recorded, never executed.
    """

    def fake_run(cmd, *args, **kwargs):
        argv = list(cmd) if isinstance(cmd, (list, tuple)) else str(cmd).split()
        prog = argv[0] if argv else ""
        if prog == "git" and "rev-parse" in argv:
            return _cp(stdout=str(repo_root))
        if prog == "wl":
            i = 1
            while i < len(argv) and argv[i] == "--worklog-dir":
                i += 2
            sub = argv[i] if i < len(argv) else ""
            if sub == "list":
                queries.append(argv[i + 1 :])
                if "--tags" in argv:
                    tag_index = argv.index("--tags")
                    tag_value = (
                        argv[tag_index + 1] if tag_index + 1 < len(argv) else ""
                    )
                    tags = {t.strip() for t in tag_value.split(",")}
                    payload = items if "Refactor" in tags else []
                    return _cp(
                        stdout=json.dumps({"success": True, "workItems": payload})
                    )
                terms = [a for a in argv[i + 1 :] if not a.startswith("-")]
                if any("Refactor-Finding-Key:" in term for term in terms):
                    marked = [
                        item
                        for item in items
                        if "Refactor-Finding-Key:"
                        in f"{item.get('title', '')}\n"
                        f"{item.get('description', '')}"
                    ]
                    return _cp(
                        stdout=json.dumps({"success": True, "workItems": marked})
                    )
                return _cp(
                    stdout=json.dumps({"success": True, "workItems": []})
                )
            if sub == "create":
                created.append(argv)
                return _cp(
                    stdout=json.dumps(
                        {
                            "success": True,
                            "workItem": {"id": f"SA-0MOCK{len(created):04d}X"},
                        }
                    )
                )
            if sub == "comment":
                comments.append(argv)
                return _cp(stdout='{"success":true}')
            if sub in ("update", "close"):
                return _cp(stdout='{"success":true}')
        return _cp(stdout='{"success":true,"workItems":[]}')

    return fake_run


def _probe_guard(
    monkeypatch,
    tmp_path: Path,
    items: list[dict[str, Any]],
    smell: dict[str, Any],
) -> tuple[str | None, list[list[str]], list[list[str]]]:
    """Run ``create_smell_work_item`` against mocked ``wl`` items."""
    created: list[list[str]] = []
    comments: list[list[str]] = []
    queries: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        _query_aware_run_factory(tmp_path, items, created, comments, queries),
    )
    monkeypatch.setattr(wic.shutil, "which", lambda _name: "/usr/bin/wl")
    result = wic.create_smell_work_item(smell, str(tmp_path))
    return result, created, queries


def _work_item(
    item_id: str,
    title: str,
    description: str,
    *,
    status: str = "open",
) -> dict[str, Any]:
    return {
        "id": item_id,
        "title": title,
        "description": description,
        "status": status,
        "issueType": "task",
        "tags": ["Refactor"],
        "createdAt": "2026-11-01T00:00:00.000Z",
    }


# ---------------------------------------------------------------------------
# AC1: marker-carrying refactor item survives intake rewrite
# ---------------------------------------------------------------------------


def test_intake_rewrite_preserves_markers_and_guard_suppresses_repeat(
    monkeypatch, tmp_path
):
    """Real build → intake finish → refactor guard returns the same item."""
    file_path = _make_file(tmp_path)
    smell = _smell("S112", 10, str(file_path))

    # The marker block comes from production code so it cannot drift.
    original = wic.build_smell_description(smell, str(tmp_path))
    lines = original.splitlines()
    for prefix in _MARKER_PREFIXES:
        assert any(line.startswith(prefix) for line in lines), (
            f"build_smell_description must emit {prefix}"
        )

    draft = (
        "# Refined title\n\n"
        "## Summary\n\n"
        "Intake rewrote the brief while keeping the identity.\n\n"
        "## Acceptance Criteria\n\n- criterion\n"
    )
    applied = _run_intake_finish(
        tmp_path,
        draft=draft,
        current_description=original,
        tags=["Refactor"],
    )

    applied_lines = applied.splitlines()
    for prefix in _MARKER_PREFIXES:
        matches = [line for line in applied_lines if line.startswith(prefix)]
        assert len(matches) == 1, (
            f"intake rewrite lost or duplicated the {prefix} marker: {applied}"
        )
    assert applied.startswith("# Refined title")

    item = _work_item(
        ITEM_ID,
        wic.build_smell_title(smell, str(tmp_path)),
        applied,
    )
    result, created, _queries = _probe_guard(
        monkeypatch, tmp_path, [item], smell
    )
    assert not created, (
        f"a marked refactor item rewritten by intake must suppress the "
        f"repeat filing, created={created}"
    )
    assert result is None, (
        f"identical affected lines must silently dedupe, got {result!r}"
    )
    assert (
        wic._find_existing_worklog_item(smell, str(tmp_path)) or {}
    ).get("id") == ITEM_ID


# ---------------------------------------------------------------------------
# AC1 (second case): pre-damaged marker-less legacy item
# ---------------------------------------------------------------------------


def test_legacy_damaged_item_recognised_by_guard(monkeypatch, tmp_path):
    """A marker-less intake-rewritten item still suppresses via the fallback."""
    file_path = _make_file(tmp_path)
    smell = _smell("S112", 10, str(file_path))

    legacy_description = (
        "## Summary\n\n"
        "Intake rewrote this brief; the refactor identity markers are gone.\n\n"
        "- **File:** `skill/x.py`\n"
        "- **Code:** `S112`\n"
    )
    # No markers anywhere: the intake finish path has nothing to preserve and
    # applies the intake-style draft verbatim.
    draft = (
        "# Refactored lint brief\n\n"
        "## Problem\n\n"
        "Intake prose without identity markers.\n\n"
        "- **Code:** `S112`\n"
        "- **File:** `skill/x.py`\n"
    )
    applied = _run_intake_finish(
        tmp_path,
        draft=draft,
        current_description=legacy_description,
        tags=["Refactor"],
    )
    assert applied == draft
    for prefix in _MARKER_PREFIXES:
        assert prefix not in applied

    item = _work_item(
        ITEM_ID,
        wic.build_smell_title(smell, str(tmp_path)),
        applied,
    )
    result, created, queries = _probe_guard(
        monkeypatch, tmp_path, [item], smell
    )
    assert not created, (
        f"a pre-damaged legacy item must suppress the repeat filing "
        f"through the legacy fallback, created={created}"
    )
    # The legacy item carries no Affected-Lines marker, so the repeat is
    # recorded as a comment on the existing item and its id is returned.
    assert result == ITEM_ID, (
        f"expected the legacy item's id, got {result!r}"
    )
    assert any("--tags" in query for query in queries), (
        f"the marker-less item is only visible to the tag query, "
        f"queries={queries}"
    )
    assert (
        wic._find_existing_worklog_item(smell, str(tmp_path)) or {}
    ).get("id") == ITEM_ID


def test_legacy_title_only_item_recognised_by_guard(monkeypatch, tmp_path):
    """Title ``Refactor: <smell> in <path>`` alone reconstructs the identity."""
    file_path = _make_file(tmp_path, "skill/y.py")
    smell = _smell("", 7, str(file_path), smell_type="long_method")
    applied = _run_intake_finish(
        tmp_path,
        draft=(
            "# Long method brief\n\n"
            "## Code Smell: long_method\n\n"
            "Intake removed the structured Code/File fields and the "
            "identity markers; only the smell heading and the "
            "``Refactor: <smell> in <path>`` title remain.\n"
        ),
        current_description="# Legacy item\n\nNo markers.\n",
        tags=["Refactor"],
    )
    item = _work_item(ITEM_ID, "Refactor: Long Method in skill/y.py", applied)
    result, created, _queries = _probe_guard(
        monkeypatch, tmp_path, [item], smell
    )
    assert not created, (
        f"a title-only legacy item must suppress the repeat filing, "
        f"created={created}"
    )
    assert result == ITEM_ID


# ---------------------------------------------------------------------------
# AC2: controls — no over-suppression
# ---------------------------------------------------------------------------


def test_different_rule_code_files_a_new_item(monkeypatch, tmp_path):
    """The same flow with a different rule code files a new item."""
    file_path = _make_file(tmp_path)
    original_smell = _smell("S112", 10, str(file_path))
    original = wic.build_smell_description(original_smell, str(tmp_path))
    applied = _run_intake_finish(
        tmp_path,
        draft="# Refined title\n\n## Summary\n\nRewritten.\n",
        current_description=original,
        tags=["Refactor"],
    )
    item = _work_item(
        ITEM_ID,
        wic.build_smell_title(original_smell, str(tmp_path)),
        applied,
    )
    other_smell = _smell("F401", 10, str(file_path))

    result, created, _queries = _probe_guard(
        monkeypatch, tmp_path, [item], other_smell
    )
    assert len(created) == 1, (
        f"a different rule code must file a new item, created={created}"
    )
    assert result == "SA-0MOCK0001X"


def test_terminal_legacy_item_does_not_suppress(monkeypatch, tmp_path):
    """A completed (terminal) legacy item does not suppress filing."""
    file_path = _make_file(tmp_path)
    smell = _smell("S112", 10, str(file_path))
    applied = _run_intake_finish(
        tmp_path,
        draft=(
            "## Summary\n\n"
            "Intake prose.\n\n"
            "- **File:** `skill/x.py`\n"
            "- **Code:** `S112`\n"
        ),
        current_description="# Legacy item\n\nNo markers.\n",
        tags=["Refactor"],
    )
    item = _work_item(
        ITEM_ID,
        wic.build_smell_title(smell, str(tmp_path)),
        applied,
        status="completed",
    )

    result, created, _queries = _probe_guard(
        monkeypatch, tmp_path, [item], smell
    )
    assert len(created) == 1, (
        f"a terminal legacy item must not suppress filing, created={created}"
    )
    assert result == "SA-0MOCK0001X"
