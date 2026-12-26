"""Identity-based idempotence for the code-quality epic generator.

Covers SA-0MX61QKFQ0063C93:

- identity is ``(rule, repository-relative path)`` — the line number is
  excluded from the identity and from the title;
- a second scan of an unchanged finding files nothing;
- a non-deleted item already covering the identity in any status (open or
  completed) suppresses filing, unless the scan reports a regression;
- findings are re-validated against the current tree before filing;
- one item per distinct ``(rule, path)`` when several instances exist;
- both ``create_quality_epics.py`` paths share one implementation;
- the ``Refactor-Finding-Key`` parse path accepts the code-quality key
  format so ``consolidate_duplicates.py`` collapses legacy duplicates.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from code_review.scripts import create_quality_epics as cqe  # noqa: E402
from shared.finding_identity import (  # noqa: E402
    extract_finding_identity,
    parse_finding_key,
)


# ---------------------------------------------------------------------------
# In-memory Worklog runner
# ---------------------------------------------------------------------------

def _proc(stdout: str, returncode: int = 0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def _parse_flags(cmd: list[str]) -> dict[str, str]:
    flags: dict[str, str] = {}
    i = 0
    while i < len(cmd):
        token = str(cmd[i])
        if token.startswith("--"):
            value = str(cmd[i + 1]) if i + 1 < len(cmd) else ""
            flags[token] = value
            i += 2
        else:
            i += 1
    return flags


class FakeWorklog:
    """A minimal in-memory worklog plus a scripted ruff response."""

    def __init__(self, *, active_rules: set[str] | None = None):
        self.items: dict[str, dict[str, Any]] = {}
        self._next_id = 0
        self.calls: list[list[str]] = []
        self.active_rules = set(active_rules or set())
        self.ruff_invocations: list[list[str]] = []

    # -- seeding -----------------------------------------------------------

    def seed(self, item: dict[str, Any]) -> dict[str, Any]:
        stored = {
            "status": "open",
            "issueType": "task",
            "tags": [],
            "createdAt": f"2026-01-01T00:00:{len(self.items):02d}.000Z",
        }
        stored.update(item)
        self.items[stored["id"]] = stored
        return stored

    def children(self, parent_id: str) -> list[dict[str, Any]]:
        return [
            i for i in self.items.values() if i.get("parentId") == parent_id
        ]

    def create_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["wl", "create"]]

    # -- runner ------------------------------------------------------------

    def __call__(self, cmd: list[str]) -> Any:
        self.calls.append(list(cmd))
        if cmd and cmd[0] == "ruff":
            return self._ruff(cmd)
        if cmd[:2] == ["wl", "list"]:
            return self._list(cmd)
        if cmd[:2] == ["wl", "show"]:
            return self._show(cmd)
        if cmd[:2] == ["wl", "create"]:
            return self._create(cmd)
        if cmd[:2] == ["wl", "update"]:
            item = self.items.get(cmd[2])
            flags = _parse_flags(cmd)
            if item and "--priority" in flags:
                item["priority"] = flags["--priority"]
            return _proc(json.dumps({"success": True}))
        if cmd[:3] == ["wl", "comment", "add"]:
            return _proc(json.dumps({"success": True}))
        return _proc(json.dumps({"success": True}))

    def _ruff(self, cmd: list[str]) -> Any:
        self.ruff_invocations.append(list(cmd))
        code = cmd[cmd.index("--select") + 1] if "--select" in cmd else ""
        entries = (
            [{"code": code, "message": "still fires"}]
            if code in self.active_rules
            else []
        )
        return _proc(json.dumps(entries), returncode=1 if entries else 0)

    def _list(self, cmd: list[str]) -> Any:
        term = str(cmd[2]) if len(cmd) > 2 else ""
        flags = _parse_flags(cmd)
        status_filter = flags.get("--status")
        items = []
        for item in self.items.values():
            if item.get("status") == "deleted":
                continue
            if status_filter and item.get("status") != status_filter:
                continue
            haystack = f"{item.get('title', '')}\n{item.get('description', '')}"
            if term.lower() in haystack.lower():
                items.append(dict(item))
        return _proc(json.dumps({"success": True, "workItems": items}))

    def _show(self, cmd: list[str]) -> Any:
        item_id = str(cmd[2])
        if "--children" in cmd:
            return _proc(json.dumps({
                "success": True,
                "children": [dict(c) for c in self.children(item_id)],
            }))
        item = self.items.get(item_id)
        return _proc(json.dumps({"success": True, "workItem": dict(item or {})}))

    def _create(self, cmd: list[str]) -> Any:
        flags = _parse_flags(cmd)
        self._next_id += 1
        item_id = f"SA-T{self._next_id:04d}"
        item = {
            "id": item_id,
            "title": flags.get("--title", ""),
            "description": flags.get("--description", ""),
            "issueType": flags.get("--issue-type", "task"),
            "priority": flags.get("--priority", "medium"),
            "stage": flags.get("--stage", ""),
            "parentId": flags.get("--parent"),
            "tags": [flags["--tags"]] if "--tags" in flags else [],
            "status": "open",
            "createdAt": f"2026-02-01T00:00:{self._next_id:02d}.000Z",
        }
        self.items[item_id] = item
        return _proc(json.dumps({"success": True, "workItem": dict(item)}))


def _finding(**overrides: Any) -> dict[str, Any]:
    finding = {
        "file": "src/app.py",
        "line": 10,
        "severity": "medium",
        "message": "Line too long",
        "linter": "ruff",
        "code": "E501",
    }
    finding.update(overrides)
    return finding


@pytest.fixture()
def tree(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text(
        "def f():\n    return 1\n", encoding="utf-8"
    )
    return tmp_path


# ---------------------------------------------------------------------------
# AC1 — identity excludes the line number
# ---------------------------------------------------------------------------


class TestFindingIdentity:
    def test_identity_is_rule_and_repo_relative_path(self, tree: Path):
        key = cqe._group_findings_by_identity(
            [_finding(line=10), _finding(line=99)], str(tree)
        )
        assert [identity for identity, _ in key] == ["E501:src/app.py"]

    def test_title_excludes_line_number_and_uses_repo_relative_path(
        self, tree: Path
    ):
        absolute = str(tree / "src" / "app.py")
        title = cqe._finding_title(_finding(file=absolute, line=42), str(tree))
        assert title == "[MEDIUM] src/app.py — Line too long (E501)"
        assert ":42" not in title
        assert str(tree) not in title

    def test_description_carries_identity_marker(self, tree: Path):
        group = cqe._group_findings_by_identity(
            [_finding(line=10), _finding(line=12)], str(tree)
        )
        representative = cqe._merge_group(group[0][0], group[0][1])
        description = cqe._finding_description(
            representative, group[0][0], str(tree)
        )
        assert "Refactor-Finding-Key: E501:src/app.py" in description

    def test_parse_finding_key_accepts_code_quality_key(self):
        assert parse_finding_key("ISC004:skill/implement/scripts/implement.py") == {
            "code": "ISC004",
            "path": "skill/implement/scripts/implement.py",
        }


# ---------------------------------------------------------------------------
# AC2 + AC5 — second run, completed items, regressions
# ---------------------------------------------------------------------------


class TestDedupeAgainstExistingItems:
    def test_second_run_unchanged_creates_no_item(self, tree: Path):
        wl = FakeWorklog(active_rules={"E501"})
        first = cqe.create_epics_for_findings(
            [_finding()], runner=wl, project_root=str(tree)
        )
        assert first["children_created"] == 1
        items_after_first = len(wl.items)

        second = cqe.create_epics_for_findings(
            [_finding()], runner=wl, project_root=str(tree)
        )

        assert second["children_created"] == 0
        assert second["findings_deduped"] == 1
        assert len(wl.items) == items_after_first, "no item created on re-scan"

    def test_open_item_for_identity_suppresses_even_when_line_shifted(
        self, tree: Path
    ):
        wl = FakeWorklog(active_rules={"E501"})
        cqe.create_epics_for_findings(
            [_finding(line=10)], runner=wl, project_root=str(tree)
        )
        before = len(wl.items)
        result = cqe.create_epics_for_findings(
            [_finding(line=250, message="shifted")],
            runner=wl,
            project_root=str(tree),
        )
        assert result["children_created"] == 0
        assert len(wl.items) == before

    def test_completed_item_suppresses_filing(self, tree: Path):
        wl = FakeWorklog(active_rules={"E501"})
        wl.seed({
            "id": "SA-COMPLETED",
            "title": "Quality Improvement - Refactoring",
            "description": "Quality Improvement epic",
            "issueType": "epic",
            "status": "completed",
        })
        wl.seed({
            "id": "SA-COMPCHILD",
            "parentId": "SA-COMPLETED",
            "title": "[MEDIUM] src/app.py:10 — Line too long (E501)",
            "description": (
                "Refactor-Finding-Key: E501:src/app.py\n\n"
                "- **File**: src/app.py\n- **Code**: E501\n"
            ),
            "status": "completed",
            "tags": ["Refactor"],
        })
        before = len(wl.items)

        result = cqe.create_epics_for_findings(
            [_finding()], runner=wl, project_root=str(tree)
        )

        assert result["children_created"] == 0
        assert result["findings_deduped"] == 1
        assert result["epic_id"] is None
        assert len(wl.items) == before

    def test_completed_item_reopened_by_explicit_regression(self, tree: Path):
        wl = FakeWorklog(active_rules={"E501"})
        wl.seed({
            "id": "SA-COMPLETED",
            "title": "Quality Improvement - Refactoring",
            "description": "Quality Improvement epic",
            "issueType": "epic",
            "status": "completed",
        })
        wl.seed({
            "id": "SA-COMPCHILD",
            "parentId": "SA-COMPLETED",
            "title": "[MEDIUM] src/app.py — Line too long (E501)",
            "description": (
                "Refactor-Finding-Key: E501:src/app.py\n\n"
                "Discovered during automated code quality review."
            ),
            "status": "completed",
            "tags": ["Refactor"],
        })

        result = cqe.create_epics_for_findings(
            [_finding(regression=True)], runner=wl, project_root=str(tree)
        )

        assert result["children_created"] == 1
        assert result["epic_created"] is True
        assert len(wl.create_calls()) == 2  # epic + child
        child_create = wl.create_calls()[-1]
        assert "Regression of" in " ".join(child_create)
        assert "SA-COMPCHILD" in " ".join(child_create)

    def test_deleted_item_does_not_suppress_filing(self, tree: Path):
        wl = FakeWorklog(active_rules={"E501"})
        wl.seed({
            "id": "SA-DELETED",
            "title": "Quality Improvement - Refactoring",
            "description": "Quality Improvement epic",
            "issueType": "epic",
            "status": "deleted",
        })
        wl.seed({
            "id": "SA-DELCHILD",
            "parentId": "SA-DELETED",
            "title": "[MEDIUM] src/app.py — Line too long (E501)",
            "description": "Refactor-Finding-Key: E501:src/app.py",
            "status": "deleted",
            "tags": ["Refactor"],
        })

        result = cqe.create_epics_for_findings(
            [_finding()], runner=wl, project_root=str(tree)
        )

        assert result["children_created"] == 1

    def test_one_item_per_distinct_rule_and_path_in_one_scan(self, tree: Path):
        wl = FakeWorklog(active_rules={"E501", "F401"})
        (tree / "src" / "other.py").write_text("x = 1\n", encoding="utf-8")
        result = cqe.create_epics_for_findings(
            [
                _finding(line=10, code="E501"),
                _finding(line=20, code="E501"),
                _finding(line=5, code="F401", message="Unused import"),
                _finding(file="src/other.py", line=1, code="E501"),
            ],
            runner=wl,
            project_root=str(tree),
        )
        assert result["children_created"] == 3


# ---------------------------------------------------------------------------
# AC4 — re-validate against the current tree before filing
# ---------------------------------------------------------------------------


class TestRevalidationBeforeFiling:
    def test_no_item_when_rule_no_longer_fires(self, tree: Path):
        wl = FakeWorklog(active_rules=set())  # ruff reports nothing
        result = cqe.create_epics_for_findings(
            [_finding(code="E501")], runner=wl, project_root=str(tree)
        )
        assert result["children_created"] == 0
        assert result["findings_stale"] == 1
        assert result["epic_id"] is None
        assert wl.create_calls() == []

    def test_item_filed_when_rule_still_fires(self, tree: Path):
        wl = FakeWorklog(active_rules={"E501"})
        result = cqe.create_epics_for_findings(
            [_finding(code="E501")], runner=wl, project_root=str(tree)
        )
        assert result["children_created"] == 1
        assert result["findings_stale"] == 0

    def test_no_item_when_target_file_is_gone(self, tree: Path):
        wl = FakeWorklog(active_rules={"E501"})
        result = cqe.create_epics_for_findings(
            [_finding(file="src/gone.py")],
            runner=wl,
            project_root=str(tree),
        )
        assert result["children_created"] == 0
        assert result["findings_stale"] == 1

    def test_ruff_invoked_with_isolated_select_rule(self, tree: Path):
        wl = FakeWorklog(active_rules={"E501"})
        cqe.create_epics_for_findings(
            [_finding(code="E501")], runner=wl, project_root=str(tree)
        )
        assert wl.ruff_invocations
        cmd = wl.ruff_invocations[0]
        assert cmd[0] == "ruff" and "check" in cmd
        assert "--isolated" in cmd
        assert cmd[cmd.index("--select") + 1] == "E501"
        assert cmd[-1].endswith("src/app.py")

    def test_rescan_of_fixed_code_creates_no_item(self, tree: Path):
        wl = FakeWorklog(active_rules={"E501"})
        cqe.create_epics_for_findings(
            [_finding()], runner=wl, project_root=str(tree)
        )
        before = len(wl.items)
        # The rule no longer fires on the next scan (fixed, or stale report).
        wl.active_rules = set()
        result = cqe.create_epics_for_findings(
            [_finding()], runner=wl, project_root=str(tree)
        )
        assert result["children_created"] == 0
        assert len(wl.items) == before


# ---------------------------------------------------------------------------
# AC3 — both create_quality_epics paths share one implementation
# ---------------------------------------------------------------------------


class TestSingleImplementation:
    def _load_hyphen(self):
        path = REPO_ROOT / "skill" / "code-review" / "scripts" / "create_quality_epics.py"
        spec = importlib.util.spec_from_file_location("_hyphen_cqe", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_hyphen_copy_reexports_canonical_objects(self):
        shim = self._load_hyphen()
        for name in (
            "main",
            "create_epics_for_findings",
            "find_or_create_epic",
            "EPIC_TITLE",
            "_is_lintable_finding",
        ):
            assert getattr(shim, name) is getattr(cqe, name)

    def test_hyphen_copy_has_no_business_logic_definitions(self):
        source = (
            REPO_ROOT / "skill" / "code-review" / "scripts"
            / "create_quality_epics.py"
        ).read_text(encoding="utf-8")
        assert "def create_epics_for_findings" not in source
        assert "def find_or_create_epic" not in source

    def test_hyphen_cli_dry_run_exits_zero_and_reports_priority(self):
        shim = self._load_hyphen()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = shim.main([
                "--findings",
                json.dumps([_finding(severity="critical")]),
                "--dry-run",
            ])
        assert rc == 0
        assert "critical" in buf.getvalue()


# ---------------------------------------------------------------------------
# AC6 — Refactor-Finding-Key parse path accepts code-quality format
# ---------------------------------------------------------------------------


class TestConsolidationAcceptsQualityIdentity:
    def _item(self, item_id: str, *, title: str, description: str,
              created_at: str, status: str = "open") -> dict[str, Any]:
        return {
            "id": item_id,
            "title": title,
            "description": description,
            "status": status,
            "issueType": "task",
            "tags": ["Refactor"],
            "createdAt": created_at,
        }

    def test_extract_identity_from_quality_title_with_and_without_line(self):
        legacy = (
            "[LOW] /repo/skill/x.py:18161 — Unparenthesized concatenation "
            "(ISC004)"
        )
        new = "[LOW] skill/x.py — Unparenthesized concatenation (ISC004)"
        # No repo_root: absolute path stays absolute; with repo_root it becomes
        # repository-relative and both forms match.
        assert extract_finding_identity({"title": legacy}, "/repo") == (
            "ISC004:skill/x.py"
        )
        assert extract_finding_identity({"title": new}, "/repo") == (
            "ISC004:skill/x.py"
        )

    def test_extract_identity_from_structured_fields(self):
        item = {
            "title": "anything",
            "description": (
                "## Code quality finding\n\n"
                "- **File**: /repo/skill/x.py\n"
                "- **Code**: ISC004\n"
            ),
        }
        assert extract_finding_identity(item, "/repo") == "ISC004:skill/x.py"

    def test_consolidate_groups_legacy_and_marker_quality_duplicates(
        self, monkeypatch
    ):
        from refactor.scripts import consolidate_duplicates as cd

        monkeypatch.setattr(cd, "_main_root", lambda: "/repo")
        legacy = self._item(
            "SA-LEGACY",
            title=(
                "[LOW] /repo/skill/x.py:42 — Unparenthesized concatenation "
                "(ISC004)"
            ),
            description=(
                "## Code quality finding\n"
                "- **File**: /repo/skill/x.py\n"
                "- **Code**: ISC004\n"
                "- **Line**: 42\n"
            ),
            created_at="2026-11-01T00:00:00.000Z",
        )
        marker = self._item(
            "SA-MODERN",
            title="[LOW] skill/x.py — Unparenthesized concatenation (ISC004)",
            description=(
                "## Code quality finding\n\n"
                "Refactor-Finding-Key: ISC004:skill/x.py\n"
            ),
            created_at="2026-11-02T00:00:00.000Z",
        )

        groups = cd.group_by_identity([legacy, marker])

        assert len(groups) == 1
        assert groups[0]["key"] == "ISC004:skill/x.py"
        assert groups[0]["canonical"]["id"] == "SA-LEGACY"
        assert [d["id"] for d in groups[0]["duplicates"]] == ["SA-MODERN"]

    def test_workitem_creation_parse_path_accepts_quality_key(self):
        from refactor import workitem_creation as wic

        key = "ISC004:skill/implement/scripts/implement.py"
        assert wic.parse_finding_key(key) == parse_finding_key(key)
        assert wic._normalise_finding_key(
            "ISC004:/repo/skill/x.py", "/repo"
        ) == "ISC004:skill/x.py"
