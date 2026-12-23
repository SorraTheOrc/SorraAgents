
# <!-- REFACTOR-SA-0MY01ELMR009EKNE
# smell: unused_import
# severity: critical
# description: Consider f-string instead of string join
# -->
"""Behavioural tests for the agent round-trip measurement harness.

Covers **SA-0MXP8K3O80070YAN** AC4: ``scripts/measure_agent_round_trips.py``
reports the tracked before/after metrics per implement session — the median
number of file read/search ``bash`` calls and the median non-bash (LLM turn)
minutes — over the selected implement sessions in a window.

The fixture logs are synthetic (real assistant ``toolCall`` / ``toolResult``
pairs) so every metric is deterministic; no test reads the live session store.
"""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "measure_agent_round_trips.py"


def _load_module():
    assert SCRIPT.exists(), f"harness missing: {SCRIPT}"
    spec = importlib.util.spec_from_file_location(
        "_measure_agent_round_trips", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def harness():
    return _load_module()


def _record(role: str, content, timestamp: str, **extra) -> dict:
    message = {"role": role, "content": content}
    message.update(extra)
    return {"type": "message", "timestamp": timestamp, "message": message}


def _tool_call(call_id: str, command: str, timestamp: str, name: str = "bash") -> dict:
    arguments = {"command": command} if name == "bash" else {}
    return _record(
        "assistant",
        [{"type": "toolCall", "id": call_id, "name": name, "arguments": arguments}],
        timestamp,
    )


def _tool_result(call_id: str, text: str, timestamp: str) -> dict:
    return _record(
        "toolResult",
        [{"type": "text", "text": text}],
        timestamp,
        toolCallId=call_id,
        toolName="bash",
    )


def _bash(call_id: str, command: str, start: str, end: str, text: str = "") -> list[dict]:
    return [
        _tool_call(call_id, command, start),
        _tool_result(call_id, text, end),
    ]


def _write_session(root: Path, name: str, records: list[dict], project: str) -> Path:
    directory = root / project
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.jsonl"
    lines = [json.dumps(record) for record in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


_SORRA = "--home-agent-projects-SorraAgents--"


def _implement_session(root: Path, name: str, *, start_min: int = 0) -> Path:
    """A session with 2 read/search probes and 20 minutes of non-bash time."""
    base = datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc) + timedelta(
        minutes=start_min
    )

    def stamp(seconds: int) -> str:
        return (base + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

    records = [
        _tool_call("c1", "cd /w && rg -n foo src", stamp(0)),
        _tool_result("c1", "src/x.py:1:foo", stamp(10)),
        _tool_call(
            "c2",
            "python3 skill/implement/scripts/implement.py start SA-X --json",
            stamp(20),
        ),
        _tool_result("c2", "{}", stamp(30)),
        _tool_call("c3", "cat README.md", stamp(40)),
        _tool_result("c3", "readme", stamp(50)),
        _tool_call("c4", "echo done", stamp(1200)),
        _tool_result("c4", "done", stamp(1210)),
    ]
    return _write_session(root, name, records, _SORRA)


# ---------------------------------------------------------------------------
# Metric definitions
# ---------------------------------------------------------------------------


def test_read_search_classification_counts_file_probes_only(harness):
    """Read/search calls are file probes rooted at the command's first word
    (after an optional ``cd … &&`` prefix); skill runners are excluded."""
    assert harness.is_read_search_command("rg -n foo src")
    assert harness.is_read_search_command("cd /tmp/wt && grep -rn bar .")
    assert harness.is_read_search_command("ls -la; echo hi")
    assert not harness.is_read_search_command("git status --short")
    assert not harness.is_read_search_command(
        "python3 skill/implement/scripts/implement.py finish SA-X --json"
    )
    assert not harness.is_read_search_command("wl --worklog-dir /x/.worklog show SA-X --json")
    assert not harness.is_read_search_command("echo hello")


def test_analyse_session_reports_calls_and_non_bash_minutes(harness, tmp_path):
    session = harness.analyse_session(_implement_session(tmp_path, "s1"))
    assert session is not None
    assert session["bash_calls"] == 4
    assert session["read_search_calls"] == 2
    # Span is 20m10s (10:00:00 -> 10:20:10); bash paired durations = 40s.
    assert session["span_minutes"] == pytest.approx(20.167, abs=0.01)
    assert session["non_bash_minutes"] == pytest.approx(19.5, abs=0.01)


def test_session_without_an_implement_command_is_not_selected(harness, tmp_path):
    records = [
        _tool_call("c1", "rg -n foo src", "2026-11-25T10:00:00Z"),
        _tool_result("c1", "hit", "2026-11-25T10:00:10Z"),
    ]
    path = _write_session(tmp_path, "plain", records, _SORRA)
    assert harness.analyse_session(path) is None


def test_analyse_window_aggregates_medians_and_selection(harness, tmp_path):
    _implement_session(tmp_path, "s1", start_min=0)
    _implement_session(tmp_path, "s2", start_min=30)
    report = harness.analyse_window(
        tmp_path,
        since="2026-11-25T00:00:00Z",
        until="2026-11-26T00:00:00Z",
        projects=("SorraAgents",),
        min_sessions=1,
    )
    assert report["success"] is True
    assert report["selection"]["sessions"] == 2
    metrics = report["metrics"]
    assert metrics["median_bash_calls"] == 4
    assert metrics["median_read_search_calls"] == 2
    assert metrics["median_non_bash_minutes"] == pytest.approx(19.5, abs=0.01)
    assert metrics["sessions"] == 2


def test_window_boundary_and_min_sessions_evaluable_flag(harness, tmp_path):
    _implement_session(tmp_path, "s1", start_min=0)
    report = harness.analyse_window(
        tmp_path,
        since="2026-11-25T00:00:00Z",
        until="2026-11-26T00:00:00Z",
        projects=("SorraAgents",),
        min_sessions=20,
    )
    assert report["selection"]["sessions"] == 1
    assert report["evaluable"] is False
    assert report["min_sessions"] == 20

    empty = harness.analyse_window(
        tmp_path,
        since="2026-12-01T00:00:00Z",
        until="2026-12-02T00:00:00Z",
        projects=("SorraAgents",),
    )
    assert empty["selection"]["sessions"] == 0
    assert empty["evaluable"] is False


def test_cli_json_output(harness, tmp_path, capsys):
    _implement_session(tmp_path, "s1", start_min=0)
    _implement_session(tmp_path, "s2", start_min=30)
    code = harness.main(
        [
            "--sessions-root", str(tmp_path),
            "--project", "SorraAgents",
            "--since", "2026-11-25T00:00:00Z",
            "--until", "2026-11-26T00:00:00Z",
            "--min-sessions", "2",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "round_trips"
    assert payload["selection"]["sessions"] == 2
    assert payload["evaluable"] is True
    assert payload["metrics"]["median_read_search_calls"] == 2


def test_cli_rejects_an_invalid_since(harness, tmp_path):
    with pytest.raises(SystemExit):
        harness.main(["--sessions-root", str(tmp_path), "--since", "not-a-time", "--json"])


def _sample_report() -> dict:
    return {
        "selection": {"sessions": 3},
        "evaluable": True,
        "metrics": {
            "median_bash_calls": 12.0,
            "median_read_search_calls": 4.5,
            "median_non_bash_minutes": 7.25,
            "median_session_minutes": 33.0,
        },
    }


def test_render_report_text_without_comparison(harness):
    # Pins the exact rendered text so the ISC004 remediation (parenthesising
    # the implicit f-string concatenation in the first ``lines`` element) is
    # provably output-neutral: the expected bytes are hard-coded here, not
    # derived from the production code.
    rendered = harness._render(_sample_report(), None)
    assert rendered == "\n".join([
        "Agent round trips — 3 implement sessions (evaluable: True)",
        "  median bash calls          : 12.0",
        "  median read/search calls   : 4.5",
        "  median non-bash minutes    : 7.25",
        "  median session minutes     : 33.0",
    ])


def test_render_report_text_with_comparison(harness):
    # A falsy delta entry (None) is skipped; a populated one appends the
    # before -> after line. Same byte-pinning rationale as above.
    comparison = {
        "change": {
            "median_read_search_calls": {
                "before": 6.0,
                "after": 4.5,
                "change": -1.5,
                "percent_change": -25.0,
            },
            "median_bash_calls": None,
        }
    }
    rendered = harness._render(_sample_report(), comparison)
    assert rendered == "\n".join([
        "Agent round trips — 3 implement sessions (evaluable: True)",
        "  median bash calls          : 12.0",
        "  median read/search calls   : 4.5",
        "  median non-bash minutes    : 7.25",
        "  median session minutes     : 33.0",
        "  median_read_search_calls: 6.0 -> 4.5 (-1.5, -25.0%)",
    ])


def test_cli_is_read_only(harness, tmp_path, capsys):
    path = _implement_session(tmp_path, "s1", start_min=0)
    before = path.stat().st_mtime_ns
    harness.main(["--sessions-root", str(tmp_path), "--since", "2026-11-25T00:00:00Z",
                  "--json"])
    capsys.readouterr()
    assert path.stat().st_mtime_ns == before
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == [path.name]
