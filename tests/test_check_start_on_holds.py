"""Tests for the stale ``startOn`` hold check (SA-0MWW2NW5A000LO4E AC7/AC8).

``startOn`` is only for a real, time-based dependency. A future-dated item is
excluded from ``wl list`` / ``wl next`` by default, so an abandoned hold hides
work until its date arrives. ``scripts/check_start_on_holds.py`` reports a
future hold that either exceeds a configurable horizon (default 90 days) or
carries no recorded clearing condition (marker ``startOn clearing condition:``
in a comment).

The fixtures here are the four cases AC8 names:

* a legitimate near-term hold — not flagged;
* an over-horizon hold — flagged ``over_horizon``;
* a hold with no recorded clearing condition — flagged
  ``no_clearing_condition``;
* a cleared item (``startOn`` in the past) — not flagged.

The pure evaluation is exercised directly so every reason can be driven
without a worklog; the CLI is exercised end-to-end against an isolated
``wl`` store created with ``wl init`` in ``tmp_path`` (the live store is never
touched).
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "check_start_on_holds.py"

_REAL_WL = shutil.which("wl")

#: A fixed instant so the horizon arithmetic is deterministic.
NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)

#: The marker a hold's comment must carry (case-insensitive).
CLEARING_MARKER = "startOn clearing condition:"


def _load_module():
    """Load the check by file location.

    Deliberately *not* ``import scripts.check_start_on_holds``: the repo-root
    ``scripts`` package collides with ``skill/scripts`` and importing it here
    would shadow that package for the audit-runner imports in
    ``tests/conftest.py``.
    """
    spec = importlib.util.spec_from_file_location(
        "_check_start_on_holds", SCRIPT
    )
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise RuntimeError(f"cannot load the check from {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_check = _load_module()
evaluate_holds = _check.evaluate_holds
has_clearing_condition = _check.has_clearing_condition
parse_instant = _check.parse_instant


def _iso(instant: datetime) -> str:
    return instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _item(
    *,
    item_id: str,
    title: str,
    start_on: datetime,
    status: str = "open",
) -> dict:
    return {
        "id": item_id,
        "title": title,
        "startOn": _iso(start_on),
        "status": status,
    }


def _comment(text: str) -> dict:
    return {"author": "agent", "comment": text}


# ===========================================================================
# Pure evaluation: the four AC8 fixtures
# ===========================================================================


class TestEvaluateHolds:
    def test_legitimate_near_term_hold_is_not_flagged(self):
        """Within the horizon *and* carrying the marker -> no flag."""
        item = _item(
            item_id="SA-TEST000000000001",
            title="Wait for the vendor release",
            start_on=NOW + timedelta(days=10),
        )
        comments = {
            item["id"]: [
                _comment(
                    f"{CLEARING_MARKER} the vendor publishes 2.0 on the "
                    "scheduled date."
                )
            ]
        }
        flags = evaluate_holds(
            [item], comments, now=NOW, horizon_days=90
        )
        assert flags == []

    def test_over_horizon_hold_is_flagged(self):
        """Beyond the default 90-day horizon -> flagged ``over_horizon``."""
        item = _item(
            item_id="SA-TEST000000000002",
            title="Wait until the 2027 maintenance window",
            start_on=NOW + timedelta(days=200),
        )
        comments = {
            item["id"]: [
                _comment(f"{CLEARING_MARKER} the window opens in 2027.")
            ]
        }
        flags = evaluate_holds(
            [item], comments, now=NOW, horizon_days=90
        )
        assert len(flags) == 1
        flag = flags[0]
        assert flag["id"] == item["id"]
        assert flag["title"] == item["title"]
        assert flag["startOn"] == item["startOn"]
        assert "over_horizon" in flag["reasons"]
        assert "no_clearing_condition" not in flag["reasons"]

    def test_hold_without_clearing_condition_is_flagged(self):
        """Near-term but no marker in any comment -> flagged."""
        item = _item(
            item_id="SA-TEST000000000003",
            title="Somehow parked",
            start_on=NOW + timedelta(days=10),
        )
        comments = {item["id"]: [_comment("Not scheduled yet.")]}
        flags = evaluate_holds(
            [item], comments, now=NOW, horizon_days=90
        )
        assert len(flags) == 1
        assert flags[0]["reasons"] == ["no_clearing_condition"]

    def test_hold_with_no_comments_is_flagged(self):
        """No comments at all cannot carry a clearing condition."""
        item = _item(
            item_id="SA-TEST000000000004",
            title="Silently parked",
            start_on=NOW + timedelta(days=10),
        )
        flags = evaluate_holds([item], {}, now=NOW, horizon_days=90)
        assert len(flags) == 1
        assert flags[0]["reasons"] == ["no_clearing_condition"]

    def test_cleared_item_is_not_flagged(self):
        """A ``startOn`` in the past is not a hold and is never flagged."""
        item = _item(
            item_id="SA-TEST000000000005",
            title="Cleared hold",
            start_on=NOW - timedelta(days=1),
        )
        flags = evaluate_holds([item], {}, now=NOW, horizon_days=90)
        assert flags == []

    def test_item_without_start_on_is_not_flagged(self):
        """An item with no ``startOn`` has no hold."""
        item = {
            "id": "SA-TEST000000000006",
            "title": "No hold",
            "startOn": None,
            "status": "open",
        }
        flags = evaluate_holds([item], {}, now=NOW, horizon_days=90)
        assert flags == []

    def test_both_reasons_are_reported_together(self):
        """Over-horizon and missing a marker -> both reasons, once each."""
        item = _item(
            item_id="SA-TEST000000000007",
            title="Long and undocumented",
            start_on=NOW + timedelta(days=365),
        )
        flags = evaluate_holds([item], {}, now=NOW, horizon_days=90)
        assert len(flags) == 1
        assert set(flags[0]["reasons"]) == {
            "over_horizon",
            "no_clearing_condition",
        }

    def test_horizon_is_configurable(self):
        """A 30-day hold is inside a 90-day horizon but beyond a 7-day one."""
        item = _item(
            item_id="SA-TEST000000000008",
            title="Thirty day hold",
            start_on=NOW + timedelta(days=30),
        )
        comments = {
            item["id"]: [_comment(f"{CLEARING_MARKER} the event date.")]
        }
        assert evaluate_holds([item], comments, now=NOW, horizon_days=90) == []
        flags = evaluate_holds([item], comments, now=NOW, horizon_days=7)
        assert [f["id"] for f in flags] == [item["id"]]
        assert flags[0]["reasons"] == ["over_horizon"]

    def test_horizon_boundary_is_not_exceeded(self):
        """Exactly at the horizon is not ``over`` it."""
        item = _item(
            item_id="SA-TEST000000000009",
            title="On the boundary",
            start_on=NOW + timedelta(days=90),
        )
        comments = {
            item["id"]: [_comment(f"{CLEARING_MARKER} the event date.")]
        }
        flags = evaluate_holds([item], comments, now=NOW, horizon_days=90)
        assert flags == []

    def test_marker_is_case_insensitive(self):
        """The marker spelling is a convention, not a case-sensitive token."""
        item = _item(
            item_id="SA-TEST000000000010",
            title="Lower-case marker",
            start_on=NOW + timedelta(days=10),
        )
        comments = {
            item["id"]: [
                _comment("starton CLEARING CONDITION: the deploy window.")
            ]
        }
        flags = evaluate_holds([item], comments, now=NOW, horizon_days=90)
        assert flags == []

    def test_plain_string_comments_are_accepted(self):
        """Evaluation accepts ``wl``'s dict shape and a bare string list."""
        item = _item(
            item_id="SA-TEST000000000011",
            title="String comments",
            start_on=NOW + timedelta(days=10),
        )
        comments = {item["id"]: [f"{CLEARING_MARKER} the event date."]}
        assert evaluate_holds([item], comments, now=NOW, horizon_days=90) == []


class TestHelpers:
    def test_parse_instant_accepts_z_suffix(self):
        parsed = parse_instant("2026-12-08T12:00:00Z")
        assert parsed == NOW

    def test_parse_instant_accepts_offset(self):
        parsed = parse_instant("2026-12-08T13:00:00+01:00")
        assert parsed == NOW

    def test_parse_instant_returns_none_for_garbage(self):
        assert parse_instant("not-a-date") is None
        assert parse_instant("") is None
        assert parse_instant(None) is None

    def test_has_clearing_condition_detects_marker(self):
        assert has_clearing_condition([_comment(CLEARING_MARKER + " x")])
        assert not has_clearing_condition([_comment("no marker here")])
        assert not has_clearing_condition([])


# ===========================================================================
# CLI contract (AC7: ``--json`` names id, title, startOn and reason)
# ===========================================================================

pytestmark_cli = pytest.mark.skipif(
    _REAL_WL is None,
    reason="wl CLI is required for the end-to-end startOn-hold check",
)


def _run(cmd, cwd):
    return subprocess.run(
        cmd, cwd=str(cwd), capture_output=True, text=True, check=False
    )


def _init_worklog(tmp_path: Path) -> Path:
    worklog_dir = tmp_path / ".worklog"
    result = _run(
        [
            "wl", "init",
            "--worklog-dir", str(worklog_dir),
            "--project-name", "startOn check",
            "--prefix", "SOH",
            "--auto-export", "no",
            "--auto-sync", "no",
            "--json",
        ],
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return worklog_dir


def _create_item(
    tmp_path: Path,
    worklog_dir: Path,
    *,
    title: str,
    start_on: datetime,
) -> str:
    result = _run(
        [
            "wl", "create",
            "--title", title,
            "--description", "fixture",
            "--priority", "low",
            "--issue-type", "task",
            "--status", "open",
            "--start-on", _iso(start_on),
            "--worklog-dir", str(worklog_dir),
            "--json",
        ],
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)["workItem"]["id"]


def _add_comment(tmp_path: Path, worklog_dir: Path, item_id: str, text: str):
    result = _run(
        [
            "wl", "comment", "add", item_id,
            "--comment", text,
            "--author", "fixture",
            "--worklog-dir", str(worklog_dir),
            "--json",
        ],
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _run_check(tmp_path: Path, worklog_dir: Path, *extra: str):
    return _run(
        [
            sys.executable, str(SCRIPT),
            "--worklog-dir", str(worklog_dir),
            "--now", _iso(NOW),
            "--json",
            *extra,
        ],
        tmp_path,
    )


@pytestmark_cli
class TestCliContract:
    def test_legitimate_hold_exits_zero(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        item_id = _create_item(
            tmp_path, worklog_dir,
            title="Legitimate near-term hold",
            start_on=NOW + timedelta(days=10),
        )
        _add_comment(
            tmp_path, worklog_dir, item_id,
            f"{CLEARING_MARKER} the vendor release date.",
        )
        result = _run_check(tmp_path, worklog_dir)
        assert result.returncode == 0, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["status"] == "ok"
        assert payload["skipped"] is False
        assert payload["flagged_count"] == 0
        assert payload["flagged"] == []

    def test_over_horizon_hold_is_reported_with_details(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        title = "Over-horizon hold"
        item_id = _create_item(
            tmp_path, worklog_dir,
            title=title,
            start_on=NOW + timedelta(days=200),
        )
        _add_comment(
            tmp_path, worklog_dir, item_id,
            f"{CLEARING_MARKER} the 2027 window.",
        )
        result = _run_check(tmp_path, worklog_dir)
        assert result.returncode == 1, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["status"] == "warning"
        assert payload["flagged_count"] == 1
        flag = payload["flagged"][0]
        assert flag["id"] == item_id
        assert flag["title"] == title
        # ``wl`` normalises the stored instant, so compare the parsed value.
        assert parse_instant(flag["startOn"]) == NOW + timedelta(days=200)
        assert flag["reasons"] == ["over_horizon"]

    def test_missing_clearing_condition_is_reported(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        item_id = _create_item(
            tmp_path, worklog_dir,
            title="Undocumented hold",
            start_on=NOW + timedelta(days=10),
        )
        _add_comment(tmp_path, worklog_dir, item_id, "Not scheduled yet.")
        result = _run_check(tmp_path, worklog_dir)
        assert result.returncode == 1, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["flagged"][0]["id"] == item_id
        assert payload["flagged"][0]["reasons"] == ["no_clearing_condition"]

    def test_cleared_item_is_not_reported(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        _create_item(
            tmp_path, worklog_dir,
            title="Cleared hold",
            start_on=NOW - timedelta(days=1),
        )
        result = _run_check(tmp_path, worklog_dir)
        assert result.returncode == 0, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["flagged_count"] == 0

    def test_unreadable_store_is_fail_open(self, tmp_path: Path):
        """A missing/inaccessible store reports ``skipped`` and exits 0."""
        missing = tmp_path / "does-not-exist" / ".worklog"
        result = _run_check(tmp_path, missing)
        assert result.returncode == 0, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["status"] == "skipped"
        assert payload["skipped"] is True
        assert "reason" in payload


# ===========================================================================
# Documentation and call-site guards (AC1-AC6, AC9)
# ===========================================================================

AGENTS_GLOBAL = REPO_ROOT / "AGENTS_GLOBAL.md"
ASSIGNEE_RELEASE_REFERENCE = REPO_ROOT / "docs" / "dev" / "assignee-release.md"
SKILL_DOCS = (
    REPO_ROOT / "skill" / "intake" / "SKILL.md",
    REPO_ROOT / "skill" / "plan" / "SKILL.md",
    REPO_ROOT / "skill" / "implement" / "SKILL.md",
)


def _start_on_policy_section() -> str:
    """The AGENTS_GLOBAL `startOn` policy section, up to the next H2."""
    content = AGENTS_GLOBAL.read_text(encoding="utf-8")
    section = content.split("## startOn: real time-based dependencies only", 1)
    assert len(section) == 2, (
        "AGENTS_GLOBAL.md lacks the `## startOn: real time-based dependencies "
        "only` section"
    )
    return section[1].split("\n## ", 1)[0]


class TestDocumentation:
    def test_start_on_is_documented_as_first_class(self):
        """AC1: definition, dispatch exclusion and the clearing command."""
        section = _start_on_policy_section()
        assert "earliest instant" in section
        assert "createdAt" in section
        assert "--include-not-started" in section
        assert "--starts-before" in section
        assert 'wl update <id> --start-on ""' in section

    def test_legitimate_uses_and_sequencing_redirect(self):
        """AC2: the only legitimate uses, an example, and the `wl dep` redirect."""
        section = _start_on_policy_section()
        for term in (
            "external event",
            "maintenance window",
            "availability",
            "wl dep",
            "--parent",
        ):
            assert term in section
        assert "Worked example" in section

    def test_anti_patterns_are_named(self):
        """AC3: each parking anti-pattern and its correct mechanism."""
        section = _start_on_policy_section()
        for phrase in (
            "not scheduled yet",
            "deprioritised",
            "waiting on another work item",
            "needs producer review",
            "do not dispatch during this session",
        ):
            assert phrase in section

    def test_clearing_obligation_is_stated(self):
        """AC4: the marker, the clearing command and the defect framing."""
        section = _start_on_policy_section()
        assert "startOn clearing condition:" in section
        assert '--start-on ""' in section
        assert "defect" in section

    def test_rca_is_recorded_with_ids_and_dates(self):
        """AC9: the TCE motivating case is auditable, not asserted."""
        section = _start_on_policy_section()
        for token in ("CG-0MWR0BG9H007AFNU", "2026-11-21", "2027-06-01"):
            assert token in section
        # The full RCA (both satisfied epics) lives in the hold-model reference.
        reference = ASSIGNEE_RELEASE_REFERENCE.read_text(encoding="utf-8")
        for token in (
            "CG-0MWR0BG9H007AFNU",
            "2026-11-21",
            "2027-06-01",
            "CG-0MWNFVLYT003M7XF",
            "CG-0MWPY2ECE002P2NH",
        ):
            assert token in reference

    def test_agents_global_cross_links_the_hold_model(self):
        """AC6: the combined hold model is reachable from AGENTS_GLOBAL."""
        section = _start_on_policy_section()
        assert (
            "/home/rgardler/projects/SorraAgents/docs/dev/assignee-release.md"
            in section
        )

    def test_assignee_release_documents_the_combined_hold_model(self):
        """AC6: one document explains why an item is not dispatching."""
        content = ASSIGNEE_RELEASE_REFERENCE.read_text(encoding="utf-8")
        for term in (
            "startOn",
            "needsProducerReview",
            "only persistent hold",
            "assignee",
            "startOn clearing condition:",
            "check_start_on_holds.py",
            "CG-0MWR0BG9H007AFNU",
        ):
            assert term in content, (
                "docs/dev/assignee-release.md does not document "
                f"{term!r}"
            )

    def test_skills_warn_against_start_on_parking(self):
        """AC5: every skill that could set `startOn` carries the rule."""
        for path in SKILL_DOCS:
            content = path.read_text(encoding="utf-8")
            assert "startOn" in content, f"{path} lacks the startOn rule"
            assert "startOn clearing condition:" in content, (
                f"{path} lacks the clearing-condition marker"
            )

    def test_no_skill_code_sets_start_on(self):
        """AC5: the audit finding — no skill code passes ``--start-on``."""
        offenders = []
        for path in sorted(REPO_ROOT.glob("skill/**/*.*")):
            if path.suffix not in {".py", ".js", ".ts", ".sh"}:
                continue
            if "__pycache__" in path.parts:
                continue
            if "--start-on" in path.read_text(errors="ignore"):
                offenders.append(str(path.relative_to(REPO_ROOT)))
        assert not offenders, (
            "skill code passes --start-on (only a real time-based dependency "
            f"may set it): {offenders}"
        )
