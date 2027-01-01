"""Contract tests for the shared identity-aware finding-filing helper.

These tests define the observable contract of
``skill/shared/finding_filing.py`` (import path ``shared.finding_filing``)
*test-first* — written before the helper exists, so the module is loaded with
``pytest.importorskip`` and every test stays skipped until the implementation
child lands. They exercise the production helper API and CLI only; nothing in
this file re-implements filing logic (anti-pattern: Self-Referential
Simulations). Primary behaviour runs against a real throwaway ``wl`` store;
the fail-safe path runs against an in-memory *pre-ContextHub* ``wl`` CLI that
rejects the identity-field flags.

Contract
--------

``file_finding(finding, *, repo_root=None, worklog_dir=None, runner=None) -> dict``
    ``finding`` is a finding dict accepted by ``finding_identity`` helpers:
    ``code`` (or ``rule`` / ``smell_type``), ``file`` (or ``path``), and the
    optional evidence fields ``line``, ``message``, ``severity``, ``run_id``,
    ``source``. ``runner`` is an injectable ``wl`` command runner returning an
    object with ``returncode``, ``stdout`` and ``stderr`` (the same seam as
    ``shared.status_lifecycle.run_wl``).

    Returns a dict with keys:

    - ``identity`` — normalised ``<code>:<repo-relative-path>`` (never a line
      number, absolute path or worktree prefix);
    - ``item_id`` — the resolved (existing or newly created) work item id;
    - ``created`` — ``True`` only when a new work item was created;
    - ``outcome`` — ``"created"``, ``"reused"`` or ``"duplicate-suppressed"``;
    - ``item`` — the resolved work item dict.

    A newly created item carries the durable identity in its ContextHub
    ``findingKey`` field and in a ``Refactor-Finding-Key: <identity>`` marker
    in its description (the fallback lookup key for older stores). A repeat
    filing of an identity that already exists (in any status) resolves the
    existing item, appends an occurrence/evidence comment (file, line, run
    metadata) and creates zero new items.

    When the helper cannot safely establish whether the identity already
    exists (lookup failure), it raises ``FilingError`` (a ``RuntimeError``
    subclass) and creates nothing — it never creates a twin.

CLI
    ``python3 skill/shared/finding_filing.py --code C --file F [--line N]
    [--message M] [--run-id R] [--severity S] [--repo-root DIR]
    [--worklog-dir DIR] [--json]``

    Exits 0 after filing and prints the resolved work item id alone on stdout
    (or the JSON result dict with ``--json``); exits non-zero without creating
    anything when filing fails.

Related work items:
- SA-0MYASQJ290069ELK (this test-first child)
- SA-0MYASQLQF008GR9L (shared identity-aware filing helper)
- SA-0MY633W30004C6LS (parent)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

FINDING_FILING_MODULE = "shared.finding_filing"
pytest.importorskip(FINDING_FILING_MODULE)

from shared.finding_filing import FilingError, file_finding  # noqa: E402

CLI_PATH = _SKILLS_ROOT / "shared" / "finding_filing.py"

REAL_WL = shutil.which("wl")
requires_wl = pytest.mark.skipif(
    REAL_WL is None,
    reason="requires the real wl CLI on PATH for the throwaway worklog store",
)


# ---------------------------------------------------------------------------
# Real throwaway worklog store (exercises the real wl CLI)
# ---------------------------------------------------------------------------


def _clean_env() -> dict[str, str]:
    """Environment scrubbed of worktree/session leakage for a fixture repo."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "IMPLEMENT_", "PI_"))
    }
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


class RealStore:
    """A throwaway initialised ``QZ`` worklog store driven through real ``wl``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.worklog_dir = root / ".worklog"

    def wl(self, *args: str) -> dict[str, Any]:
        proc = subprocess.run(
            [REAL_WL, "--worklog-dir", str(self.worklog_dir), *args, "--json"],
            cwd=str(self.root),
            capture_output=True,
            text=True,
            env=_clean_env(),
            timeout=120,
            check=False,
        )
        assert proc.returncode == 0, f"wl {args}\n{proc.stdout}\n{proc.stderr}"
        return json.loads(proc.stdout)

    def items(self) -> list[dict[str, Any]]:
        return self.wl("list", "--deleted").get("workItems", [])

    def item(self, item_id: str) -> dict[str, Any]:
        return self.wl("show", item_id)["workItem"]

    def comments(self, item_id: str) -> list[str]:
        payload = self.wl("comment", "list", item_id)
        return [str(c.get("comment", "")) for c in payload.get("comments", [])]

    def mark_completed(self, item_id: str) -> None:
        self.wl("ac", "add", item_id, "contract test criterion")
        self.wl("update", item_id, "--status", "completed", "--stage", "in_review")

    def seed_legacy_marker_item(self, identity: str) -> str:
        """Seed an item *without* a findingKey field, marker only."""
        created = self.wl(
            "create",
            "--title",
            "[HIGH] legacy finding",
            "--description",
            f"Refactor-Finding-Key: {identity}\nLegacy item filed before the field existed.",
        )
        return str(created["id"])


@pytest.fixture
def store(tmp_path: Path) -> RealStore:
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".worklog").mkdir()
    if REAL_WL is None:
        pytest.skip("requires the real wl CLI on PATH")
    proc = subprocess.run(
        [
            REAL_WL,
            "init",
            "--worklog-dir",
            str(root / ".worklog"),
            "--prefix",
            "QZ",
            "--project-name",
            "finding filing contract fixture",
            "--auto-export",
            "no",
            "--auto-sync",
            "no",
            "--agents-template",
            "skip",
            "--json",
        ],
        cwd=str(root),
        capture_output=True,
        text=True,
        env=_clean_env(),
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return RealStore(root)


def _finding(**overrides: Any) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "code": "F401",
        "file": "src/a.py",
        "line": 42,
        "message": "unused import",
        "severity": "high",
        "run_id": "run-001",
    }
    finding.update(overrides)
    return finding


def _file(store: RealStore, finding: dict[str, Any]) -> dict[str, Any]:
    return file_finding(
        finding,
        repo_root=str(store.root),
        worklog_dir=str(store.worklog_dir),
    )


# ---------------------------------------------------------------------------
# Pre-ContextHub wl fake (no --finding-key / --occurrence-comment support)
# ---------------------------------------------------------------------------


class OldWorklog:
    """In-memory pre-ContextHub ``wl`` CLI used only for the fail-safe path.

    Models the *tool* the helper integrates with (an older worklog CLI without
    the identity field or occurrence-comment flags), not the filing logic.
    """

    def __init__(
        self,
        items: list[dict[str, Any]] | None = None,
        *,
        fail_lookups: bool = False,
    ) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[str]] = {}
        for item in items or []:
            base = {
                "description": "",
                "status": "open",
                "stage": "idea",
                "priority": "medium",
                "tags": [],
            }
            item = {**base, **item}
            self.items[item["id"]] = item
            self.comments[item["id"]] = []
        self.commands: list[list[str]] = []
        self.fail_lookups = fail_lookups
        self._seq = 0

    # -- runner --------------------------------------------------------

    def runner(self, cmd: list[str]) -> SimpleNamespace:
        argv = [str(token) for token in cmd]
        self.commands.append(argv)
        args = argv[1:] if argv and argv[0] == "wl" else list(argv)
        args = self._strip_globals(args)
        if any(token in ("--help", "-h") for token in args):
            # Pre-ContextHub help: no --finding-key / --occurrence-comment.
            return self._text(
                "Usage: wl create [options]\n  -t, --title <title>\n  -d, --description <text>\n"
            )
        for flag in (
            "--finding-key",
            "--occurrence-comment",
            "--allow-duplicate",
            "--dedup-window",
        ):
            if any(t == flag or t.startswith(flag + "=") for t in args):
                return self._fail(f"error: unknown option '{flag}'")
        if not args:
            return self._fail("error: missing command")
        command = args[0]
        handler = {
            "create": self._create,
            "list": self._list,
            "show": self._show,
            "update": self._update,
            "comment": self._comment,
        }.get(command)
        if handler is None:
            return self._fail(f"error: unknown command '{command}'")
        return handler(args)

    @staticmethod
    def _strip_globals(args: list[str]) -> list[str]:
        globals_with_value = {"--worklog-dir", "--prefix", "--format", "-F"}
        rest: list[str] = []
        index = 0
        while index < len(args):
            token = args[index]
            if token in globals_with_value:
                index += 2
                continue
            if token in ("--json", "--verbose"):
                index += 1
                continue
            rest.append(token)
            index += 1
        return rest

    # -- commands ------------------------------------------------------

    def _create(self, args: list[str]) -> SimpleNamespace:
        title = self._flag(args, "-t", "--title") or ""
        description = self._flag(args, "-d", "--description") or ""
        status = self._flag(args, "-s", "--status") or "open"
        priority = self._flag(args, "-p", "--priority") or "medium"
        tags = [tag for tag in (self._flag(args, "--tags") or "").split(",") if tag]
        self._seq += 1
        item_id = f"QZ-OLD00000000000{self._seq}"
        item = {
            "id": item_id,
            "title": title,
            "description": description,
            "status": status,
            "stage": "idea",
            "priority": priority,
            "tags": tags,
            "findingKey": None,
        }
        self.items[item_id] = item
        self.comments[item_id] = []
        return self._ok({"success": True, "id": item_id, "workItem": dict(item)})

    def _list(self, args: list[str]) -> SimpleNamespace:
        if self.fail_lookups:
            return self._fail("wl: database is locked")
        term = next((token for token in args[1:] if not token.startswith("-")), "")
        tags_filter = self._flag(args, "--tags")
        wanted_tags = {t for t in (tags_filter or "").split(",") if t}
        status_filter = self._flag(args, "-s", "--status")
        matched = []
        for item in self.items.values():
            haystack = f"{item['title']}\n{item['description']}"
            if term and term not in haystack:
                continue
            if wanted_tags and not wanted_tags <= set(item.get("tags", [])):
                continue
            if status_filter and item.get("status") != status_filter:
                continue
            matched.append(dict(item))
        return self._ok({"success": True, "workItems": matched})

    def _show(self, args: list[str]) -> SimpleNamespace:
        if self.fail_lookups:
            return self._fail("wl: database is locked")
        item_id = args[1] if len(args) > 1 else ""
        item = self.items.get(item_id)
        if item is None:
            return self._fail(f"error: work item {item_id} not found")
        return self._ok({"success": True, "workItem": dict(item)})

    def _update(self, args: list[str]) -> SimpleNamespace:
        item_id = args[1] if len(args) > 1 else ""
        item = self.items.get(item_id)
        if item is None:
            return self._fail(f"error: work item {item_id} not found")
        for flag, key in (
            ("--description", "description"),
            ("-d", "description"),
            ("--status", "status"),
            ("-s", "status"),
            ("--stage", "stage"),
        ):
            value = self._flag(args, flag)
            if value is not None:
                item[key] = value
        tags = self._flag(args, "--tags")
        if tags is not None:
            item["tags"] = [tag for tag in tags.split(",") if tag]
        return self._ok({"success": True, "workItem": dict(item)})

    def _comment(self, args: list[str]) -> SimpleNamespace:
        if len(args) < 3:
            return self._fail("error: comment requires an action and an id")
        action, item_id = args[1], args[2]
        if item_id not in self.items:
            return self._fail(f"error: work item {item_id} not found")
        if action == "list":
            return self._ok(
                {
                    "success": True,
                    "comments": [{"comment": text} for text in self.comments[item_id]],
                }
            )
        if action == "add":
            text = self._flag(args, "--comment") or ""
            self.comments[item_id].append(text)
            return self._ok({"success": True})
        return self._fail(f"error: unknown comment action '{action}'")

    # -- helpers -------------------------------------------------------

    @property
    def create_commands(self) -> list[list[str]]:
        return [cmd for cmd in self.commands if "create" in cmd]

    def comments_for(self, item_id: str) -> list[str]:
        return list(self.comments.get(item_id, []))

    @staticmethod
    def _flag(args: list[str], *names: str) -> str | None:
        for index, token in enumerate(args):
            for name in names:
                if token == name and index + 1 < len(args):
                    return args[index + 1]
                if token.startswith(name + "="):
                    return token.split("=", 1)[1]
        return None

    @staticmethod
    def _ok(payload: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    @staticmethod
    def _text(text: str) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout=text, stderr="")

    @staticmethod
    def _fail(message: str) -> SimpleNamespace:
        return SimpleNamespace(returncode=1, stdout="", stderr=message)


def _old_file(finding: dict[str, Any], worklog: OldWorklog) -> dict[str, Any]:
    return file_finding(finding, worklog_dir="/tmp/old-wl", runner=worklog.runner)


# ---------------------------------------------------------------------------
# New identity: creates one item carrying the durable identity
# ---------------------------------------------------------------------------


@requires_wl
class TestNewIdentity:
    def test_creates_exactly_one_item_with_durable_identity(
        self, store: RealStore
    ) -> None:
        result = _file(store, _finding())

        assert result["created"] is True
        assert result["outcome"] == "created"
        assert result["identity"] == "F401:src/a.py"
        assert result["item_id"]
        assert result["item"]["id"] == result["item_id"]
        items = store.items()
        assert len(items) == 1
        persisted = store.item(result["item_id"])
        assert persisted.get("findingKey") == "F401:src/a.py"
        assert "Refactor-Finding-Key: F401:src/a.py" in persisted["description"]

    def test_identity_never_contains_the_line_number(self, store: RealStore) -> None:
        result = _file(store, _finding(line=1234))
        assert result["identity"] == "F401:src/a.py"
        assert "1234" not in result["identity"]


# ---------------------------------------------------------------------------
# Repeat filing of a known identity (existing item in any status)
# ---------------------------------------------------------------------------


@requires_wl
class TestTitleAndIssueTypeOverride:
    """An explicit title/issue type overrides the convention, not identity."""

    def test_explicit_title_and_issue_type_are_honoured(
        self, store: RealStore
    ) -> None:
        result = _file(
            store,
            {
                "code": "DOC-REVIEW-RELEASE",
                "file": "README.md",
                "title": "Release documentation review",
                "issue_type": "task",
                "severity": "medium",
            },
        )

        assert result["created"] is True
        persisted = store.item(result["item_id"])
        assert persisted["title"] == "Release documentation review"
        assert persisted.get("issueType") == "task"
        assert persisted.get("findingKey") == "DOC-REVIEW-RELEASE:README.md"
        assert "Refactor-Finding-Key: DOC-REVIEW-RELEASE:README.md" in persisted["description"]

    def test_distinct_identities_with_the_same_title_create_two_items(
        self, store: RealStore
    ) -> None:
        """The identity is authoritative; the same-title window must not conflate."""
        first = _file(
            store,
            {
                "code": "DOC-REVIEW-RELEASE",
                "file": "README.md",
                "title": "Release documentation review",
                "issue_type": "task",
            },
        )
        second = _file(
            store,
            {
                "code": "DOC-REVIEW-RELEASE",
                "file": "docs",
                "title": "Release documentation review",
                "issue_type": "task",
            },
        )

        assert first["item_id"] != second["item_id"]
        assert second["created"] is True
        assert len(store.items()) == 2

    def test_repeat_filing_with_title_override_reuses_by_identity(
        self, store: RealStore
    ) -> None:
        finding = {
            "code": "DOC-REVIEW-RELEASE",
            "file": "README.md",
            "title": "Release documentation review",
            "issue_type": "task",
        }
        first = _file(store, finding)
        second = _file(store, finding)

        assert second["item_id"] == first["item_id"]
        assert second["created"] is False
        assert second["outcome"] == "reused"
        assert len(store.items()) == 1


class TestRepeatFiling:
    @pytest.mark.parametrize(
        "target_status",
        ["open", "blocked", "in-progress", "completed"],
    )
    def test_existing_item_in_any_status_is_resolved_with_zero_new_items(
        self, store: RealStore, target_status: str
    ) -> None:
        first = _file(store, _finding(line=42))
        item_id = first["item_id"]
        if target_status == "completed":
            store.mark_completed(item_id)
        elif target_status != "open":
            store.wl("update", item_id, "--status", target_status)
        assert store.item(item_id)["status"] == target_status

        repeat = _file(store, _finding(line=99))

        assert repeat["item_id"] == item_id
        assert repeat["created"] is False
        assert repeat["outcome"] != "created"
        assert len(store.items()) == 1

    def test_repeat_filing_appends_occurrence_evidence_comment(
        self, store: RealStore
    ) -> None:
        first = _file(store, _finding(line=42, run_id="run-001"))
        item_id = first["item_id"]
        before = store.comments(item_id)

        _file(store, _finding(line=99, run_id="run-002"))

        after = store.comments(item_id)
        assert len(after) == len(before) + 1
        occurrence = after[-1]
        assert "src/a.py" in occurrence
        assert "99" in occurrence
        assert "run-002" in occurrence

    def test_deleted_item_is_suppressed_with_zero_new_items(
        self, store: RealStore
    ) -> None:
        first = _file(store, _finding())
        item_id = first["item_id"]
        store.wl("delete", item_id)

        repeat = _file(store, _finding(line=7))

        assert repeat["item_id"] == item_id
        assert repeat["created"] is False
        assert repeat["outcome"] == "duplicate-suppressed"
        assert len(store.items()) == 1


# ---------------------------------------------------------------------------
# Marker loss / intake rewrite
# ---------------------------------------------------------------------------


@requires_wl
class TestMarkerLossIntakeRewrite:
    def test_rewritten_description_still_resolves_by_durable_identity(
        self, store: RealStore
    ) -> None:
        first = _file(store, _finding())
        item_id = first["item_id"]
        # Simulate an intake rewrite that wholesale-replaces the description
        # and drops the prose marker.
        store.wl(
            "update",
            item_id,
            "--description",
            "Rewritten by intake: prose only, no marker anywhere.",
        )
        assert "Refactor-Finding-Key" not in store.item(item_id)["description"]

        repeat = _file(store, _finding(line=77))

        assert repeat["item_id"] == item_id
        assert repeat["created"] is False
        assert len(store.items()) == 1

    def test_legacy_marker_only_item_is_reused_not_twinned(
        self, store: RealStore
    ) -> None:
        legacy_id = store.seed_legacy_marker_item("F401:src/a.py")
        assert store.item(legacy_id).get("findingKey") in (None, "")

        result = _file(store, _finding(line=42))

        assert result["item_id"] == legacy_id
        assert result["created"] is False
        assert len(store.items()) == 1


# ---------------------------------------------------------------------------
# Line drift
# ---------------------------------------------------------------------------


@requires_wl
class TestLineDrift:
    def test_same_code_and_path_at_a_different_line_resolves_same_item(
        self, store: RealStore
    ) -> None:
        first = _file(store, _finding(line=42, message="unused import"))
        second = _file(store, _finding(line=311, message="still unused"))

        assert first["identity"] == second["identity"] == "F401:src/a.py"
        assert second["item_id"] == first["item_id"]
        assert second["created"] is False
        assert len(store.items()) == 1


# ---------------------------------------------------------------------------
# Worktree-path drift
# ---------------------------------------------------------------------------


@requires_wl
class TestWorktreePathDrift:
    def test_absolute_and_worktree_paths_normalise_to_the_same_identity(
        self, store: RealStore
    ) -> None:
        relative = _file(store, _finding(file="src/a.py"))
        absolute = _file(store, _finding(file=str(store.root / "src/a.py"), line=50))
        worktree = _file(
            store,
            _finding(
                file=str(
                    store.root
                    / ".worklog"
                    / "worktrees"
                    / "wl-SA-0TEST-branch"
                    / "src"
                    / "a.py"
                ),
                line=60,
            ),
        )

        assert relative["identity"] == "F401:src/a.py"
        assert absolute["identity"] == relative["identity"]
        assert worktree["identity"] == relative["identity"]
        assert absolute["item_id"] == relative["item_id"]
        assert worktree["item_id"] == relative["item_id"]
        assert absolute["created"] is False
        assert worktree["created"] is False
        assert len(store.items()) == 1

    def test_worktree_path_filed_first_then_repo_relative_resolves(
        self, store: RealStore
    ) -> None:
        first = _file(
            store,
            _finding(
                file=str(
                    store.root
                    / ".worklog"
                    / "worktrees"
                    / "wl-SA-0TEST-branch"
                    / "src"
                    / "b.py"
                )
            ),
        )
        second = _file(store, _finding(file="./src/b.py"))

        assert first["identity"] == "F401:src/b.py"
        assert second["item_id"] == first["item_id"]
        assert second["created"] is False
        assert len(store.items()) == 1


# ---------------------------------------------------------------------------
# Fail-safe: pre-ContextHub wl falls back to the marker lookup, no twins
# ---------------------------------------------------------------------------


class TestFailSafeWithoutContextHub:
    def test_old_wl_reuses_marker_carrying_item(self) -> None:
        old = OldWorklog(
            [
                {
                    "id": "QZ-OLDMARKED00001",
                    "title": "[HIGH] src/a.py — unused import (F401)",
                    "description": "Refactor-Finding-Key: F401:src/a.py\nbody",
                }
            ]
        )

        result = _old_file(_finding(line=42), old)

        assert result["item_id"] == "QZ-OLDMARKED00001"
        assert result["created"] is False
        assert result["outcome"] == "reused"
        assert old.create_commands == []

    def test_old_wl_reuses_marker_item_after_worktree_drift(self) -> None:
        old = OldWorklog(
            [
                {
                    "id": "QZ-OLDMARKED00002",
                    "title": "[HIGH] src/a.py — unused import (F401)",
                    "description": (
                        "Refactor-Finding-Key: F401:"
                        ".worklog/worktrees/wl-SA-0OLD-branch/src/a.py\nbody"
                    ),
                }
            ]
        )

        result = _old_file(_finding(file="src/a.py", line=5), old)

        assert result["item_id"] == "QZ-OLDMARKED00002"
        assert result["created"] is False
        assert old.create_commands == []

    def test_old_wl_resolves_legacy_title_after_marker_loss(self) -> None:
        old = OldWorklog(
            [
                {
                    "id": "QZ-OLDLEGACY00003",
                    "title": "[HIGH] src/a.py — unused import (F401)",
                    "description": "Intake rewritten prose, marker gone.",
                }
            ]
        )

        result = _old_file(_finding(line=88), old)

        assert result["item_id"] == "QZ-OLDLEGACY00003"
        assert result["created"] is False
        assert old.create_commands == []

    def test_old_wl_new_identity_creates_one_marker_item_then_reuses(
        self,
    ) -> None:
        old = OldWorklog()

        first = _old_file(_finding(line=42), old)
        second = _old_file(_finding(line=99), old)

        assert first["created"] is True
        assert first["outcome"] == "created"
        assert first["identity"] == "F401:src/a.py"
        assert len(old.create_commands) == 1
        created = old.items[first["item_id"]]
        assert "Refactor-Finding-Key: F401:src/a.py" in created["description"]
        assert second["item_id"] == first["item_id"]
        assert second["created"] is False
        assert len(old.items) == 1
        assert len(old.create_commands) == 1

    def test_old_wl_repeat_filing_appends_occurrence_comment(self) -> None:
        old = OldWorklog()
        first = _old_file(_finding(line=42, run_id="run-001"), old)

        _old_file(_finding(line=99, run_id="run-002"), old)

        comments = old.comments_for(first["item_id"])
        assert any("src/a.py" in comment and "99" in comment for comment in comments), (
            comments
        )

    def test_old_wl_lookup_failure_fails_closed_and_never_creates_a_twin(
        self,
    ) -> None:
        old = OldWorklog(
            [
                {
                    "id": "QZ-OLDMARKED00004",
                    "title": "[HIGH] src/a.py — unused import (F401)",
                    "description": "Refactor-Finding-Key: F401:src/a.py\nbody",
                }
            ],
            fail_lookups=True,
        )

        with pytest.raises(FilingError):
            _old_file(_finding(line=42), old)
        assert old.create_commands == []
        assert len(old.items) == 1


# ---------------------------------------------------------------------------
# CLI entry point (usable from Node)
# ---------------------------------------------------------------------------


def _run_cli(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CLI_PATH), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=_clean_env(),
        timeout=120,
        check=False,
    )


@requires_wl
class TestCli:
    def test_cli_prints_bare_item_id_then_reuses_it_on_repeat_run(
        self, store: RealStore
    ) -> None:
        common = [
            "--code",
            "F401",
            "--file",
            "src/a.py",
            "--message",
            "unused import",
            "--repo-root",
            str(store.root),
            "--worklog-dir",
            str(store.worklog_dir),
        ]
        first = _run_cli(
            [*common, "--line", "42", "--run-id", "run-001"], cwd=store.root
        )

        assert first.returncode == 0, first.stdout + first.stderr
        item_id = first.stdout.strip()
        assert item_id and "\n" not in item_id
        assert store.item(item_id).get("findingKey") == "F401:src/a.py"

        second = _run_cli(
            [*common, "--line", "99", "--run-id", "run-002"], cwd=store.root
        )

        assert second.returncode == 0, second.stdout + second.stderr
        assert second.stdout.strip() == item_id
        assert len(store.items()) == 1

    def test_cli_json_reports_identity_created_and_item_id(
        self, store: RealStore
    ) -> None:
        args = [
            "--code",
            "F401",
            "--file",
            "src/a.py",
            "--line",
            "42",
            "--message",
            "unused import",
            "--repo-root",
            str(store.root),
            "--worklog-dir",
            str(store.worklog_dir),
            "--json",
        ]

        first = _run_cli(args, cwd=store.root)
        assert first.returncode == 0, first.stdout + first.stderr
        payload = json.loads(first.stdout)
        assert payload["identity"] == "F401:src/a.py"
        assert payload["created"] is True
        assert payload["outcome"] == "created"
        assert payload["item_id"] == payload["item"]["id"]

        second = _run_cli(args, cwd=store.root)
        assert second.returncode == 0, second.stdout + second.stderr
        repeat = json.loads(second.stdout)
        assert repeat["item_id"] == payload["item_id"]
        assert repeat["created"] is False
        assert len(store.items()) == 1

    def test_cli_title_and_issue_type_overrides_file_idempotently(
        self, store: RealStore
    ) -> None:
        args = [
            "--code",
            "DOC-REVIEW-RELEASE",
            "--file",
            "README.md",
            "--title",
            "Release documentation review",
            "--issue-type",
            "task",
            "--repo-root",
            str(store.root),
            "--worklog-dir",
            str(store.worklog_dir),
            "--json",
        ]

        first = _run_cli(args, cwd=store.root)
        assert first.returncode == 0, first.stdout + first.stderr
        payload = json.loads(first.stdout)
        assert payload["created"] is True
        assert payload["identity"] == "DOC-REVIEW-RELEASE:README.md"
        persisted = store.item(payload["item_id"])
        assert persisted["title"] == "Release documentation review"
        assert persisted.get("issueType") == "task"

        second = _run_cli(args, cwd=store.root)
        assert second.returncode == 0, second.stdout + second.stderr
        repeat = json.loads(second.stdout)
        assert repeat["item_id"] == payload["item_id"]
        assert repeat["created"] is False
        assert len(store.items()) == 1
