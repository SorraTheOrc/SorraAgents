"""Tests for the claim-drift check (SA-0MXQ494MI000JBS8).

``scripts/check_claim_drift.py`` reports:

(a) in-progress items with a dispatcher-family assignee, older than the
    threshold, with no matching live pane and no live claim lock; and
(b) assignees with no dispatch/start comment trace.

Fixtures cover live-pane, live-lock and orphan cases, the fresh and
comment-covered cases, and the fail-open paths. The pure evaluation is driven
directly; the CLI is exercised against an isolated ``wl`` store in
``tmp_path`` (the live store is never touched).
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
SCRIPT = REPO_ROOT / "scripts" / "check_claim_drift.py"
HYGIENE = REPO_ROOT / "scripts" / "hygiene_check.sh"

_REAL_WL = shutil.which("wl")

NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
DISPATCH_COMMENT = (
    "Auto-dispatched by the herdr downtime worker at 2026-12-08T11:00:00Z "
    "— running /skill:implement SA-TEST000000000001."
)


def _load_module():
    spec = importlib.util.spec_from_file_location("_check_claim_drift", SCRIPT)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise RuntimeError(f"cannot load the check from {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_check = _load_module()
evaluate_drift = _check.evaluate_drift
has_dispatch_comment = _check.has_dispatch_comment
live_pane_item_ids = _check.live_pane_item_ids
extract_work_item_ids = _check.extract_work_item_ids
parse_instant = _check.parse_instant


def _iso(instant: datetime) -> str:
    return instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _item(
    *,
    item_id: str,
    assignee: str = "Implement (D)",
    status: str = "in-progress",
    claimed_at: datetime | None = None,
) -> dict:
    claimed = claimed_at if claimed_at is not None else NOW - timedelta(minutes=120)
    return {
        "id": item_id,
        "title": f"Item {item_id}",
        "status": status,
        "stage": "plan_complete",
        "assignee": assignee,
        "claimedAt": _iso(claimed),
    }


def _comment(text: str) -> dict:
    return {"author": "agent", "comment": text}


# ===========================================================================
# Pure evaluation: live-pane, live-lock, orphan, fresh
# ===========================================================================


class TestEvaluateDrift:
    def test_live_pane_suppresses_the_stale_dispatcher_finding(self):
        item = _item(item_id="SA-TEST000000000001")
        flags = evaluate_drift(
            [item],
            {item["id"]: [_comment(DISPATCH_COMMENT)]},
            now=NOW,
            live_pane_ids={item["id"]},
        )
        assert flags == []

    def test_live_lock_suppresses_the_stale_dispatcher_finding(self):
        item = _item(item_id="SA-TEST000000000002")
        flags = evaluate_drift(
            [item],
            {item["id"]: [_comment(DISPATCH_COMMENT)]},
            now=NOW,
            live_lock_ids={item["id"]},
        )
        assert flags == []

    def test_orphan_dispatcher_claim_is_flagged(self):
        item = _item(item_id="SA-TEST000000000003")
        flags = evaluate_drift([item], {}, now=NOW)
        assert len(flags) == 1
        flag = flags[0]
        assert flag["id"] == item["id"]
        assert flag["reasons"] == [
            "no_dispatch_comment",
            "stale_dispatcher_claim_no_live_evidence",
        ]
        assert flag["age_source"] == "claimedAt"
        assert flag["age_minutes"] == 120.0

    def test_orphan_with_only_a_stale_lock_file_is_flagged(self):
        """File existence is never liveness evidence — absent live lock set."""
        item = _item(item_id="SA-TEST000000000004")
        flags = evaluate_drift(
            [item],
            {item["id"]: [_comment(DISPATCH_COMMENT)]},
            now=NOW,
            live_pane_ids=set(),
            live_lock_ids=set(),
        )
        assert [f["reasons"] for f in flags] == [
            ["stale_dispatcher_claim_no_live_evidence"]
        ]

    def test_fresh_dispatcher_claim_is_not_age_flagged(self):
        item = _item(
            item_id="SA-TEST000000000005",
            claimed_at=NOW - timedelta(minutes=5),
        )
        flags = evaluate_drift(
            [item],
            {item["id"]: [_comment(DISPATCH_COMMENT)]},
            now=NOW,
            max_age_minutes=30,
        )
        assert flags == []

    def test_threshold_is_configurable(self):
        item = _item(
            item_id="SA-TEST000000000006",
            claimed_at=NOW - timedelta(minutes=20),
        )
        comments = {item["id"]: [_comment(DISPATCH_COMMENT)]}
        assert evaluate_drift([item], comments, now=NOW, max_age_minutes=30) == []
        flags = evaluate_drift([item], comments, now=NOW, max_age_minutes=10)
        assert [f["id"] for f in flags] == [item["id"]]

    def test_live_pane_fixture_is_not_age_flagged_even_when_pane_is_fresh(self):
        """The pane/lock check is independent of claim age beyond the threshold."""
        item = _item(
            item_id="SA-TEST000000000007",
            claimed_at=NOW - timedelta(hours=3),
        )
        flags = evaluate_drift(
            [item],
            {item["id"]: [_comment(DISPATCH_COMMENT)]},
            now=NOW,
            live_pane_ids={item["id"]},
            live_lock_ids=set(),
        )
        assert flags == []

    def test_assignee_without_dispatch_comment_is_flagged(self):
        item = _item(
            item_id="SA-TEST000000000008",
            assignee="implement",
            status="in-progress",
        )
        flags = evaluate_drift([item], {}, now=NOW)
        assert [f["reasons"] for f in flags] == [["no_dispatch_comment"]]

    def test_assignee_with_dispatch_comment_is_clean(self):
        item = _item(
            item_id="SA-TEST000000000009",
            assignee="implement",
            status="in-progress",
        )
        flags = evaluate_drift(
            [item],
            {item["id"]: [_comment("Implementation started - Worktree: x")]},
            now=NOW,
        )
        assert flags == []

    def test_terminal_items_are_ignored(self):
        items = [
            _item(
                item_id=f"SA-TEST00000000001{i}",
                assignee="Implement (D)",
                status=status,
            )
            for i, status in enumerate(("completed", "done", "deleted"))
        ]
        assert evaluate_drift(items, {}, now=NOW) == []

    def test_non_dispatcher_old_claim_is_not_age_flagged(self):
        item = _item(
            item_id="SA-TEST000000000020",
            assignee="Map",
            status="in-progress",
        )
        flags = evaluate_drift(
            [item],
            {item["id"]: [_comment(DISPATCH_COMMENT)]},
            now=NOW,
        )
        assert flags == []

    def test_legacy_clock_fallback_is_reported(self):
        item = _item(item_id="SA-TEST000000000021")
        item.pop("claimedAt")
        item["updatedAt"] = _iso(NOW - timedelta(minutes=60))
        item["activityAt"] = _iso(NOW - timedelta(minutes=90))
        flags = evaluate_drift(
            [item],
            {item["id"]: [_comment(DISPATCH_COMMENT)]},
            now=NOW,
        )
        assert len(flags) == 1
        assert flags[0]["age_source"] == "updatedAt"
        assert flags[0]["age_minutes"] == 60.0

    def test_unavailable_panes_suppress_only_the_pane_dependent_class(self):
        item = _item(item_id="SA-TEST000000000022")
        flags = evaluate_drift(
            [item],
            {item["id"]: [_comment(DISPATCH_COMMENT)]},
            now=NOW,
            panes_available=False,
        )
        assert flags == []

        commentless = _item(item_id="SA-TEST000000000023")
        flags = evaluate_drift(
            [commentless], {}, now=NOW, panes_available=False
        )
        assert [f["reasons"] for f in flags] == [["no_dispatch_comment"]]


# ===========================================================================
# Pane payload parsing / helpers
# ===========================================================================


class TestPaneParsing:
    def test_live_pane_ids_come_from_label_and_titles(self):
        payload = {
            "id": "cli:pane:list",
            "result": {
                "panes": [
                    {
                        "pane_id": "w1:p1",
                        "label": "Downtime triggered implement X - SA-0AAAAAA1",
                        "agent": "pi",
                        "agent_status": "working",
                    },
                    {
                        "pane_id": "w1:p2",
                        "terminal_title": "π - SA-0BBBBBB2",
                        "agent": "pi",
                        "agent_status": "idle",
                    },
                ]
            },
        }
        assert live_pane_item_ids(payload) == {"SA-0AAAAAA1", "SA-0BBBBBB2"}

    def test_terminal_agent_status_is_not_a_live_pane(self):
        payload = {
            "panes": [
                {
                    "pane_id": "w1:p3",
                    "label": "Downtime triggered implement X - SA-0CCCCCC3",
                    "agent": "pi",
                    "agent_status": "done",
                },
                {
                    "pane_id": "w1:p4",
                    "label": "Work Items",
                    "agent_status": "unknown",
                },
            ]
        }
        assert live_pane_item_ids(payload) == set()

    def test_malformed_payload_returns_none(self):
        assert live_pane_item_ids({"unexpected": True}) is None

    def test_extract_ids_ignores_short_or_lowercase_tokens(self):
        assert extract_work_item_ids("work on sa-0AAAAAA1 and X-1") == set()
        assert extract_work_item_ids("SA-0AAAAAA1, SA-0BBBBBB2") == {
            "SA-0AAAAAA1",
            "SA-0BBBBBB2",
        }

    def test_dispatch_markers(self):
        assert has_dispatch_comment([_comment(DISPATCH_COMMENT)])
        assert has_dispatch_comment([_comment("Implementation started - x")])
        assert has_dispatch_comment([_comment("Session ID: abc")])
        assert not has_dispatch_comment([_comment("unrelated note")])
        assert not has_dispatch_comment([])

    def test_parse_instant_handles_z_and_garbage(self):
        assert parse_instant("2026-12-08T12:00:00Z") == NOW
        assert parse_instant("garbage") is None


# ===========================================================================
# CLI contract with isolated store fixtures
# ===========================================================================

pytestmark_cli = pytest.mark.skipif(
    _REAL_WL is None,
    reason="wl CLI is required for the end-to-end claim-drift check",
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
            "--project-name", "claim drift",
            "--prefix", "CDR",
            "--auto-export", "no",
            "--auto-sync", "no",
            "--json",
        ],
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return worklog_dir


def _create_claimed_item(
    tmp_path: Path, worklog_dir: Path, title: str, assignee: str = "Implement (D)"
) -> str:
    created = _run(
        [
            "wl", "create",
            "--title", title,
            "--description", "fixture",
            "--priority", "low",
            "--issue-type", "task",
            "--worklog-dir", str(worklog_dir),
            "--json",
        ],
        tmp_path,
    )
    assert created.returncode == 0, created.stdout + created.stderr
    item_id = json.loads(created.stdout)["workItem"]["id"]
    updated = _run(
        [
            "wl", "update", item_id,
            "--status", "in-progress",
            "--assignee", assignee,
            "--worklog-dir", str(worklog_dir),
            "--json",
        ],
        tmp_path,
    )
    assert updated.returncode == 0, updated.stdout + updated.stderr
    return item_id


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


def _panes_file(tmp_path: Path, panes: list[dict]) -> Path:
    path = tmp_path / "panes.json"
    path.write_text(
        json.dumps({"id": "cli:pane:list", "result": {"panes": panes}}),
        encoding="utf-8",
    )
    return path


def _live_pane(item_id: str, *, status: str = "working") -> dict:
    return {
        "pane_id": "w1:p1",
        "label": f"Downtime triggered implement X - {item_id}",
        "agent": "pi",
        "agent_status": status,
    }


def _run_check(
    tmp_path: Path,
    worklog_dir: Path,
    *,
    now: datetime,
    panes_file: Path | None = None,
    locks_dir: Path | None = None,
    extra: tuple[str, ...] = (),
):
    cmd = [
        sys.executable, str(SCRIPT),
        "--worklog-dir", str(worklog_dir),
        "--now", _iso(now),
        "--json",
        *extra,
    ]
    if panes_file is not None:
        cmd.extend(["--panes-file", str(panes_file)])
    if locks_dir is not None:
        cmd.extend(["--locks-dir", str(locks_dir)])
    return _run(cmd, tmp_path)


@pytestmark_cli
class TestCliContract:
    def test_orphan_dispatcher_claim_is_reported(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        item_id = _create_claimed_item(tmp_path, worklog_dir, "Orphan claim")
        now = datetime.now(timezone.utc) + timedelta(hours=2)
        panes = _panes_file(tmp_path, [])
        locks = tmp_path / "locks"
        locks.mkdir()

        result = _run_check(
            tmp_path, worklog_dir, now=now, panes_file=panes, locks_dir=locks
        )

        assert result.returncode == 1, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["status"] == "warning"
        assert payload["flagged_count"] == 1
        flag = payload["flagged"][0]
        assert flag["id"] == item_id
        assert "stale_dispatcher_claim_no_live_evidence" in flag["reasons"]
        assert "no_dispatch_comment" in flag["reasons"]

    def test_live_pane_fixture_is_clean(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        item_id = _create_claimed_item(tmp_path, worklog_dir, "Live pane claim")
        _add_comment(
            tmp_path, worklog_dir, item_id,
            f"Auto-dispatched by the herdr downtime worker — running /skill:implement {item_id}.",
        )
        now = datetime.now(timezone.utc) + timedelta(hours=2)
        panes = _panes_file(tmp_path, [_live_pane(item_id)])
        locks = tmp_path / "locks"
        locks.mkdir()

        result = _run_check(
            tmp_path, worklog_dir, now=now, panes_file=panes, locks_dir=locks
        )

        assert result.returncode == 0, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["status"] == "ok"
        assert payload["flagged"] == []

    def test_terminated_pane_does_not_suppress_the_finding(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        item_id = _create_claimed_item(tmp_path, worklog_dir, "Done pane claim")
        _add_comment(tmp_path, worklog_dir, item_id, DISPATCH_COMMENT)
        now = datetime.now(timezone.utc) + timedelta(hours=2)
        panes = _panes_file(tmp_path, [_live_pane(item_id, status="done")])
        locks = tmp_path / "locks"
        locks.mkdir()

        result = _run_check(
            tmp_path, worklog_dir, now=now, panes_file=panes, locks_dir=locks
        )

        assert result.returncode == 1, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["flagged"][0]["reasons"] == [
            "stale_dispatcher_claim_no_live_evidence"
        ]

    def test_live_lock_fixture_is_clean(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        item_id = _create_claimed_item(tmp_path, worklog_dir, "Live lock claim")
        _add_comment(tmp_path, worklog_dir, item_id, DISPATCH_COMMENT)
        now = datetime.now(timezone.utc) + timedelta(hours=2)
        panes = _panes_file(tmp_path, [])
        locks = tmp_path / "locks"
        locks.mkdir()
        lock_file = locks / f"child-{item_id}.lock"
        lock_file.write_text(json.dumps({"pid": 1, "agent": "implement"}), encoding="utf-8")

        holder = subprocess.Popen(
            [
                sys.executable, "-c",
                "import fcntl, sys, time\n"
                "f = open(sys.argv[1], 'r+')\n"
                "fcntl.flock(f, fcntl.LOCK_EX)\n"
                "print('locked', flush=True)\n"
                "time.sleep(60)\n",
                str(lock_file),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None
            assert holder.stdout.readline().strip() == "locked"
            result = _run_check(
                tmp_path, worklog_dir, now=now, panes_file=panes, locks_dir=locks
            )
        finally:
            holder.terminate()
            holder.wait(timeout=10)

        assert result.returncode == 0, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["status"] == "ok"
        assert payload["flagged"] == []

    def test_free_lock_file_does_not_suppress_the_finding(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        item_id = _create_claimed_item(tmp_path, worklog_dir, "Stale lock claim")
        _add_comment(tmp_path, worklog_dir, item_id, DISPATCH_COMMENT)
        now = datetime.now(timezone.utc) + timedelta(hours=2)
        panes = _panes_file(tmp_path, [])
        locks = tmp_path / "locks"
        locks.mkdir()
        # A lock file whose recorded pid is provably dead and whose flock is free.
        (locks / f"child-{item_id}.lock").write_text(
            json.dumps({"pid": 999999999, "agent": "implement"}), encoding="utf-8"
        )

        result = _run_check(
            tmp_path, worklog_dir, now=now, panes_file=panes, locks_dir=locks
        )

        assert result.returncode == 1, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["flagged"][0]["reasons"] == [
            "stale_dispatcher_claim_no_live_evidence"
        ]

    def test_no_dispatch_comment_is_reported_for_any_assignee(
        self, tmp_path: Path
    ):
        worklog_dir = _init_worklog(tmp_path)
        item_id = _create_claimed_item(
            tmp_path, worklog_dir, "Commentless claim", assignee="implement"
        )
        now = datetime.now(timezone.utc) + timedelta(hours=2)
        panes = _panes_file(tmp_path, [])
        locks = tmp_path / "locks"
        locks.mkdir()

        result = _run_check(
            tmp_path, worklog_dir, now=now, panes_file=panes, locks_dir=locks
        )

        assert result.returncode == 1, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["flagged"][0]["id"] == item_id
        assert payload["flagged"][0]["reasons"] == ["no_dispatch_comment"]

    def test_fresh_claim_is_not_age_flagged(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        _create_claimed_item(tmp_path, worklog_dir, "Fresh claim")
        now = datetime.now(timezone.utc) + timedelta(minutes=5)
        panes = _panes_file(tmp_path, [])
        locks = tmp_path / "locks"
        locks.mkdir()

        result = _run_check(
            tmp_path, worklog_dir, now=now, panes_file=panes, locks_dir=locks
        )

        # No dispatch comment still flags (b), but the pane/lock class stays quiet.
        payload = json.loads(result.stdout)
        for flag in payload["flagged"]:
            assert "stale_dispatcher_claim_no_live_evidence" not in flag["reasons"]

    def test_unavailable_panes_is_fail_open(self, tmp_path: Path):
        worklog_dir = _init_worklog(tmp_path)
        item_id = _create_claimed_item(tmp_path, worklog_dir, "No pane data")
        _add_comment(tmp_path, worklog_dir, item_id, DISPATCH_COMMENT)
        now = datetime.now(timezone.utc) + timedelta(hours=2)

        result = _run_check(
            tmp_path,
            worklog_dir,
            now=now,
            panes_file=tmp_path / "missing-panes.json",
            locks_dir=tmp_path / "locks",
        )

        assert result.returncode == 0, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["panes_available"] is False
        assert payload["flagged"] == []

    def test_unreadable_store_is_skipped(self, tmp_path: Path):
        result = _run_check(
            tmp_path,
            tmp_path / "missing-worklog",
            now=datetime.now(timezone.utc),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["status"] == "skipped"
        assert payload["skipped"] is True


def test_hygiene_check_wires_the_claim_drift_check():
    content = HYGIENE.read_text(encoding="utf-8")
    assert "check_claim_drift" in content
    assert "scripts/check_claim_drift.py" in content
