
# <!-- REFACTOR-SA-0MY5YPDBS0031OHZ
# smell: formatting
# severity: high
# description: Ambiguous variable name: `l`
# -->

# <!-- REFACTOR-SA-0MVF58V4Z003V59S
# smell: simplification
# severity: medium
# description: Use a context manager for opening files
# -->
"""Tests for the shared completion-aware wait helper (SA-0MVCX570P003VLBK).

The helper replaces fixed-length ``sleep N`` polling of background jobs with a
completion-aware wait: it returns the moment the job's completion marker
appears (process exit / checkpoint file / log pattern) and emits a timestamped
progress heartbeat at least once per poll interval, optionally reporting
``working``/``blocked`` to the herdr sidebar. These tests exercise the
observable CLI behaviour: exit codes, early exit, timeout bound, heartbeat
cadence, herdr reporting, silent degradation when herdr env vars are absent,
the ``herdr_status`` startup diagnostic, and the completion notification
channels (terminal bell + opt-in desktop notification, SA-0MVDQF3VW002PKCA).
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

#: The helper CLI under test (the public API exercised through subprocess runs).
_HELPER = Path(__file__).resolve().parent.parent / "wait_for_job.py"
#: Exit codes of the helper CLI.
EXIT_COMPLETED = 0
EXIT_TIMEOUT = 1
EXIT_USAGE = 2


def _run(args, env=None, timeout=90):
    """Run the helper CLI as a subprocess (public API = the CLI)."""
    run_env = dict(os.environ) if env is None else env
    return subprocess.run(
        [sys.executable, str(_HELPER), *args],
        capture_output=True,
        text=True,
        env=run_env,
        timeout=timeout,
        check=False,
    )


def _spawn_job(script, script_args=()):
    """Start a background job (nohup-style) and return the Popen handle."""
    return subprocess.Popen(
        [sys.executable, "-c", script, *script_args],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.fixture(autouse=True)
def _isolate_watcher_env(tmp_path, monkeypatch):
    """Keep watcher records out of the live store and off the live session.

    The wait helper inherits the ambient environment; strip the launching Pi
    session id and redirect the progress store to a temp dir so existing tests
    never register a watcher into the real store. Watcher tests opt in by
    setting ``PI_SESSION_ID`` / ``WORKLOG_JOB_PROGRESS_DIR`` explicitly.
    """
    monkeypatch.delenv("PI_SESSION_ID", raising=False)
    monkeypatch.setenv("WORKLOG_JOB_PROGRESS_DIR", str(tmp_path / "job-progress"))


# ---------------------------------------------------------------------------
# AC1 — CLI contract: exit 0 on completion, non-zero on timeout/failure
# ---------------------------------------------------------------------------


class TestCliContract:
    def test_exit_zero_when_marker_exists(self):
        """A checkpoint file that already exists completes immediately (exit 0)."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            result = _run(["--marker", str(marker), "--timeout", "10"])
            assert result.returncode == EXIT_COMPLETED, result.stderr

    def test_exit_nonzero_on_usage_error(self):
        """No completion condition is a usage error (exit 2)."""
        result = _run(["--timeout", "10"])
        assert result.returncode == EXIT_USAGE
        assert "required" in (result.stderr or "").lower()

    def test_log_pattern_requires_matching_log(self):
        """A --pattern without a corresponding --log is a usage error naming both flags."""
        result = _run(["--pattern", "x", "--timeout", "10"])
        assert result.returncode == EXIT_USAGE
        assert "--pattern" in result.stderr and "--log" in result.stderr, result.stderr

    def test_pid_with_log_without_pattern_completes_on_pid_exit(self):
        """--pid + --log (no --pattern) is accepted: tails the log, exits 0 on PID exit."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "job.log"
            log.write_text("job started\n")
            job = _spawn_job("import time; time.sleep(1.5)")
            try:
                result = _run(
                    ["--pid", str(job.pid), "--log", str(log),
                     "--timeout", "30", "--interval", "1", "--message", "tail job"]
                )
                assert result.returncode == EXIT_COMPLETED, result.stderr
                assert "output: tailing" in result.stdout, result.stdout
                assert "job started" in result.stdout, result.stdout
            finally:
                job.wait(timeout=15)

    def test_log_alone_is_usage_error_naming_missing_marker(self):
        """--log with no other completion marker is a usage error, not a completion condition."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "job.log"
            log.write_text("Audit complete\n")
            result = _run(["--log", str(log), "--timeout", "10"])
            assert result.returncode == EXIT_USAGE, result.stdout
            assert "completion marker" in result.stderr.lower(), result.stderr
            assert "--pattern" not in result.stderr, result.stderr

    def test_log_with_pattern_still_completes_on_match(self):
        """--log paired with --pattern keeps completion-on-regex-match behaviour."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "job.log"
            log.write_text("starting\nAudit complete\n")
            result = _run(
                ["--log", str(log), "--pattern", "Audit complete",
                 "--timeout", "10", "--interval", "1"]
            )
            assert result.returncode == EXIT_COMPLETED, result.stderr

    def test_help_states_log_pattern_rule(self):
        """--help epilog and --log help state that --log needs --pattern or another marker."""
        result = _run(["--help"])
        assert result.returncode == 0, result.stderr
        out = result.stdout.lower()
        assert "completion marker" in out, result.stdout
        assert "--log without --pattern only tails output" in out, result.stdout


# ---------------------------------------------------------------------------
# AC2 — early exit: a ~5 s job with poll interval 1 s returns in < ~20 s
# ---------------------------------------------------------------------------


class TestEarlyExit:
    def test_five_second_job_returns_well_under_twenty_seconds(self):
        """A job completing after ~5 s is detected at the next poll — no fixed long sleep."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "job.marker"
            job = _spawn_job(
                "import sys,time; time.sleep(5); open(sys.argv[1],'w').close()",
                [str(marker)],
            )
            try:
                start = time.monotonic()
                result = _run(
                    ["--marker", str(marker), "--timeout", "60", "--interval", "1"]
                )
                elapsed = time.monotonic() - start
                assert result.returncode == EXIT_COMPLETED, result.stderr
                assert elapsed < 20.0, f"early exit failed: took {elapsed:.1f}s"
                assert elapsed >= 4.0, f"suspiciously fast: {elapsed:.1f}s"
            finally:
                job.wait(timeout=15)

    def test_pid_exit_completion(self):
        """Waiting on a PID returns once that process exits (marker: process exit)."""
        job = _spawn_job("import time; time.sleep(2)")
        try:
            result = _run(["--pid", str(job.pid), "--timeout", "30", "--interval", "1"])
            assert result.returncode == EXIT_COMPLETED, result.stderr
        finally:
            job.wait(timeout=15)

    def test_log_pattern_completion(self):
        """A log line matching the pattern completes the wait (marker: log pattern)."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "job.log"
            log.write_text("")
            job = _spawn_job(
                "import sys,time; time.sleep(1); "
                "open(sys.argv[1],'a').write('Audit complete\\n')",
                [str(log)],
            )
            try:
                result = _run(
                    ["--log", str(log), "--pattern", "Audit complete",
                     "--timeout", "30", "--interval", "1"]
                )
                assert result.returncode == EXIT_COMPLETED, result.stderr
            finally:
                job.wait(timeout=15)


# ---------------------------------------------------------------------------
# AC3 — timeout bound honoured: a job that never completes exits non-zero
# ---------------------------------------------------------------------------


class TestTimeoutBound:
    def test_timeout_bound_is_honoured(self):
        """A never-completing job exits non-zero at (about) the configured timeout."""
        with tempfile.TemporaryDirectory() as td:
            never = Path(td) / "never.marker"
            start = time.monotonic()
            result = _run(["--marker", str(never), "--timeout", "3", "--interval", "1"])
            elapsed = time.monotonic() - start
            assert result.returncode == EXIT_TIMEOUT, result.stdout
            assert elapsed >= 3.0, f"returned before timeout: {elapsed:.1f}s"
            assert elapsed < 12.0, f"timeout overshot badly: {elapsed:.1f}s"


# ---------------------------------------------------------------------------
# AC4 — a timestamped heartbeat line at least once per poll interval
# ---------------------------------------------------------------------------


class TestHeartbeat:
    def test_heartbeat_emitted_at_least_once_per_poll_interval(self):
        """While waiting, a timestamped heartbeat appears at least once per interval."""
        with tempfile.TemporaryDirectory() as td:
            never = Path(td) / "never.marker"
            result = _run(["--marker", str(never), "--timeout", "4", "--interval", "1"])
            assert result.returncode == EXIT_TIMEOUT
            lines = [l for l in result.stdout.splitlines() if l.strip()]
            heartbeats = [l for l in lines if "waiting" in l]
            # Heartbeats at t ~ 0, 1, 2, 3 (one per interval over 4 s).
            assert len(heartbeats) >= 3, f"too few heartbeats: {heartbeats!r}"
            for line in heartbeats:
                assert re.match(r"^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\]", line), line

    def test_json_heartbeat_lines_are_structured(self):
        """--json emits newline-delimited JSON lines with ts/event/elapsed fields."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            result = _run(["--marker", str(marker), "--timeout", "10", "--json"])
            assert result.returncode == EXIT_COMPLETED, result.stderr
            payloads = [json.loads(l) for l in result.stdout.splitlines() if l.strip()]
            assert payloads, "no JSON output"
            assert payloads[-1]["event"] == "completed"
            assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", payloads[-1]["ts"])
            assert "elapsed" in payloads[-1]


# ---------------------------------------------------------------------------
# AC5 — herdr sidebar reporting: sent when env vars set, silent degradation
# ---------------------------------------------------------------------------


class SpyHerdrServer:
    """A tiny Unix-socket server that captures JSON lines sent by the helper."""

    def __init__(self, sock_path):
        self.sock_path = str(sock_path)
        self.received: list[str] = []
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(self.sock_path)
        self._server.listen(1)
        self._server.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(2)
                    data = conn.recv(65536)
                    if data:
                        self.received.append(data.decode(errors="replace"))
                except OSError:
                    pass

    def close(self):
        self._stop.set()
        try:
            self._server.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


class TestHerdrReporting:
    def test_report_agent_sent_when_env_vars_set(self):
        """HERDR_SOCKET_PATH + HERDR_PANE_ID set → a pane.report_agent message is sent."""
        with tempfile.TemporaryDirectory() as td:
            sock_path = Path(td) / "herdr.sock"
            marker = Path(td) / "job.marker"
            spy = SpyHerdrServer(sock_path)
            job = _spawn_job(
                "import sys,time; time.sleep(1); open(sys.argv[1],'w').close()",
                [str(marker)],
            )
            env = dict(os.environ)
            env["HERDR_SOCKET_PATH"] = str(sock_path)
            env["HERDR_PANE_ID"] = "w1:p1"
            try:
                result = _run(
                    ["--marker", str(marker), "--timeout", "30", "--interval", "1"],
                    env=env,
                )
                assert result.returncode == EXIT_COMPLETED, result.stderr
                time.sleep(0.3)  # let the spy thread drain pending connections
                assert spy.received, "no pane.report_agent message received"
                first = json.loads(spy.received[0].strip().splitlines()[0])
                assert first["method"] == "pane.report_agent"
                params = first["params"]
                assert params["state"] == "working"
                assert params["pane_id"] == "w1:p1"
                assert params["agent"] == "wait_for_job"
                assert str(first["id"]).startswith("herdr:")
                assert isinstance(params["seq"], int) and params["seq"] > 0
            finally:
                job.wait(timeout=15)
                spy.close()

    def test_silent_degradation_without_env(self):
        """No HERDR_* env vars → the helper completes normally with no error."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "job.marker"
            job = _spawn_job(
                "import sys,time; time.sleep(1); open(sys.argv[1],'w').close()",
                [str(marker)],
            )
            env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
            try:
                result = _run(
                    ["--marker", str(marker), "--timeout", "30", "--interval", "1"],
                    env=env,
                )
                assert result.returncode == EXIT_COMPLETED, result.stderr
                assert "error" not in (result.stderr or "").lower()
            finally:
                job.wait(timeout=15)

    def test_fail_open_when_socket_unreachable(self):
        """A socket path with no listener is silently ignored (fail-open)."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "job.marker"
            env = dict(os.environ)
            env["HERDR_SOCKET_PATH"] = str(Path(td) / "missing.sock")
            env["HERDR_PANE_ID"] = "w1:p1"
            job = _spawn_job(
                "import sys,time; time.sleep(1); open(sys.argv[1],'w').close()",
                [str(marker)],
            )
            try:
                result = _run(
                    ["--marker", str(marker), "--timeout", "30", "--interval", "1"],
                    env=env,
                )
                assert result.returncode == EXIT_COMPLETED, result.stderr
            finally:
                job.wait(timeout=15)


# ---------------------------------------------------------------------------
# AC7 — completion notification: terminal bell + optional notify-send (SA-0MVDQF3VW002PKCA)
# ---------------------------------------------------------------------------


class TestCompletionNotification:
    def test_bell_emitted_on_completion(self):
        """A completed wait emits a terminal bell char in text mode."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            result = _run(["--marker", str(marker), "--timeout", "10"])
            assert result.returncode == EXIT_COMPLETED, result.stderr
            assert "\a" in result.stdout, "no terminal bell on completion"

    def test_bell_emitted_on_timeout(self):
        """A timed-out wait emits a terminal bell char (still audible as failure)."""
        with tempfile.TemporaryDirectory() as td:
            never = Path(td) / "never.marker"
            result = _run(["--marker", str(never), "--timeout", "2", "--interval", "1"])
            assert result.returncode == EXIT_TIMEOUT, result.stdout
            assert "\a" in result.stdout, "no terminal bell on timeout"

    def test_no_bell_in_json_mode(self):
        """--json stays pure newline-delimited JSON — no stray bell char."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            result = _run(["--marker", str(marker), "--timeout", "10", "--json"])
            assert result.returncode == EXIT_COMPLETED, result.stderr
            assert "\a" not in result.stdout, "bell leaked into JSON output"
            for line in result.stdout.splitlines():
                if line.strip():
                    json.loads(line)  # every line must parse as JSON

    def test_notify_send_fired_when_enabled_and_binary_present(self):
        """WAIT_NOTIFY=1 + notify-send on PATH → a desktop notification is fired."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            shim_dir = Path(td) / "bin"
            shim_dir.mkdir()
            notify_log = Path(td) / "notify.log"
            shim = shim_dir / "notify-send"
            shim.write_text(
                "#!/bin/sh\nprintf '%s\\n' \"$@\" >> \"$NOTIFY_LOG\"\n"
            )
            shim.chmod(0o755)
            env = dict(os.environ)
            env["WAIT_NOTIFY"] = "1"
            env["PATH"] = f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"
            env["NOTIFY_LOG"] = str(notify_log)
            result = _run(["--marker", str(marker), "--timeout", "10"], env=env)
            assert result.returncode == EXIT_COMPLETED, result.stderr
            time.sleep(0.3)  # allow the fire-and-forget subprocess to write
            assert notify_log.exists(), "notify-send shim was never invoked"
            text = notify_log.read_text()
            assert "wait_for_job" in text
            assert "completed" in text

    def test_notify_send_fail_soft_without_binary(self):
        """WAIT_NOTIFY=1 but no notify-send on PATH → wait still completes, no crash."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            empty_dir = Path(td) / "emptybin"
            empty_dir.mkdir()
            env = dict(os.environ)
            env["WAIT_NOTIFY"] = "1"
            env["PATH"] = str(empty_dir)
            result = _run(["--marker", str(marker), "--timeout", "10"], env=env)
            assert result.returncode == EXIT_COMPLETED, result.stderr

    def test_notify_send_disabled_by_default(self):
        """No WAIT_NOTIFY → no desktop notification fires (fail-closed by default)."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            shim_dir = Path(td) / "bin"
            shim_dir.mkdir()
            notify_log = Path(td) / "notify.log"
            shim = shim_dir / "notify-send"
            shim.write_text(
                "#!/bin/sh\nprintf '%s\\n' \"$@\" >> \"$NOTIFY_LOG\"\n"
            )
            shim.chmod(0o755)
            env = dict(os.environ)
            env.pop("WAIT_NOTIFY", None)
            env["PATH"] = f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"
            env["NOTIFY_LOG"] = str(notify_log)
            result = _run(["--marker", str(marker), "--timeout", "10"], env=env)
            assert result.returncode == EXIT_COMPLETED, result.stderr
            time.sleep(0.3)
            assert not notify_log.exists(), "notify-send fired without WAIT_NOTIFY=1"


# ---------------------------------------------------------------------------
# AC8 — herd status diagnostic: startup line shows whether sidebar reporting is live
# ---------------------------------------------------------------------------


class TestHerdrStatusDiagnostic:
    def test_status_reports_enabled_when_env_vars_set(self):
        """HERDR_SOCKET_PATH + HERDR_PANE_ID set → startup line reports enabled + pane."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            env = dict(os.environ)
            env["HERDR_SOCKET_PATH"] = str(Path(td) / "herdr.sock")
            env["HERDR_PANE_ID"] = "w1:p1"
            result = _run(["--marker", str(marker), "--timeout", "10"], env=env)
            assert result.returncode == EXIT_COMPLETED, result.stderr
            assert "herdr reporting enabled" in result.stdout
            assert "w1:p1" in result.stdout

    def test_status_reports_disabled_without_env(self):
        """No HERDR_* env vars → startup line explains the sidebar will not update."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
            result = _run(["--marker", str(marker), "--timeout", "10"], env=env)
            assert result.returncode == EXIT_COMPLETED, result.stderr
            assert "herdr reporting disabled" in result.stdout
            assert "HERDR_SOCKET_PATH" in result.stdout

    def test_herdr_status_is_structured_in_json_mode(self):
        """--json carries the herd status as a structured event (no parse break)."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
            result = _run(["--marker", str(marker), "--timeout", "10", "--json"], env=env)
            assert result.returncode == EXIT_COMPLETED, result.stderr
            payloads = [json.loads(l) for l in result.stdout.splitlines() if l.strip()]
            statuses = [p for p in payloads if p.get("event") == "herdr_status"]
            assert statuses, "no herdr_status event emitted"
            assert statuses[0]["enabled"] is False
            assert payloads[-1]["event"] == "completed"


# ---------------------------------------------------------------------------
# AC7/AC8/AC9 — live job output: auto-detected source, incremental last-N, vitals
# ---------------------------------------------------------------------------


def _spawn_writing_job(log_path, lines=6, delay=0.4):
    """Start a job that writes numbered lines to *log_path* via redirect."""
    script = (
        "import sys,time\n"
        "handles = [open(sys.argv[1], 'w', buffering=1)]\n"
        "for i in range(1, int(sys.argv[2]) + 1):\n"
        "    for h in handles:\n"
        "        h.write(f'job output line {i}\\n')\n"
        "    time.sleep(float(sys.argv[3]))\n"
        "for h in handles:\n"
        "    h.close()\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", script, str(log_path), str(lines), str(delay)],
        stdout=open(log_path, "a"),
        stderr=subprocess.STDOUT,
    )


class TestLiveOutput:
    def test_explicit_log_is_tailed(self):
        """AC7: --log names the tailed source and its lines appear in the output."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "job.log"
            log.write_text("")
            job = _spawn_writing_job(log, lines=4, delay=0.4)
            try:
                result = _run(
                    ["--log", str(log), "--pattern", "never-matches",
                     "--timeout", "12", "--interval", "1", "--message", "job"]
                )
                assert "output: tailing" in result.stdout, result.stdout
                assert str(log) in result.stdout
                assert "job output line 1" in result.stdout, result.stdout
            finally:
                job.wait(timeout=20)

    def test_pid_stdout_log_is_auto_detected(self):
        """AC7: for --pid, the job's redirected stdout log is discovered and tailed."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "auto.log"
            job = _spawn_writing_job(log, lines=6, delay=0.5)
            try:
                time.sleep(0.2)  # let the child open its redirect
                result = _run(
                    ["--pid", str(job.pid), "--timeout", "30", "--interval", "1",
                     "--message", "job"]
                )
                assert "output: tailing" in result.stdout, result.stdout
                assert str(log) in result.stdout, result.stdout
                assert "job output line 1" in result.stdout, result.stdout
            finally:
                job.wait(timeout=20)

    def test_no_tail_disables_output(self):
        """AC7: --no-tail suppresses the output source line and tailed lines."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "job.log"
            log.write_text("job output line 1\n")
            result = _run(
                ["--log", str(log), "--pattern", "never-matches", "--no-tail",
                 "--timeout", "2", "--interval", "1"]
            )
            assert "output: tailing" not in result.stdout
            assert "job output line 1" not in result.stdout

    def test_only_new_lines_are_emitted(self):
        """AC8: each poll emits only lines written since the previous poll."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "inc.log"
            log.write_text("")
            job = _spawn_writing_job(log, lines=8, delay=1.0)
            try:
                result = _run(
                    ["--log", str(log), "--pattern", "never-matches",
                     "--timeout", "6", "--interval", "2"]
                )
                # Line 1 was emitted once, not repeated by every subsequent poll.
                assert result.stdout.count("job output line 1\n") == 1, result.stdout
                assert "job output line 5" in result.stdout, result.stdout
            finally:
                job.kill()
                job.wait(timeout=20)

    def test_tail_output_is_capped_at_tail_lines(self):
        """AC8: a burst larger than --tail-lines emits at most that many lines."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "burst.log"
            log.write_text("")
            job = _spawn_writing_job(log, lines=40, delay=0.01)
            job.wait(timeout=30)
            result = _run(
                ["--log", str(log), "--pattern", "never-matches",
                 "--timeout", "2", "--interval", "1", "--tail-lines", "10"]
            )
            tailed = [l for l in result.stdout.splitlines() if "job output line" in l]
            assert len(tailed) <= 10, f"cap not applied: {len(tailed)} lines"
            assert any("line 40" in l for l in tailed), tailed

    def test_block_buffered_job_gets_streaming_hint(self):
        """AC7: a tail with no output yet explains block-buffering and how to fix it."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "buffered.log"
            log.write_text("")
            # Default (block-buffered) stdout: nothing reaches the file for a while.
            with open(log, "w") as log_fh:
                job = subprocess.Popen(
                    [sys.executable, "-c",
                     "import time\nfor i in range(5):\n    print('buffered line')\n    time.sleep(1)"],
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                )
                try:
                    result = _run(
                        ["--pid", str(job.pid), "--timeout", "3", "--interval", "1"]
                    )
                    assert "block-buffering" in result.stdout, result.stdout
                    assert "python3 -u" in result.stdout or "stdbuf" in result.stdout
                finally:
                    job.kill()
                    job.wait(timeout=20)

    def test_progress_line_reports_process_vitals(self):
        """AC9: each poll emits a compact progress line with state/cpu/rss/threads/elapsed."""
        job = _spawn_job("import time; time.sleep(6)")
        try:
            result = _run(
                ["--pid", str(job.pid), "--timeout", "3", "--interval", "1"]
            )
            progress = [l for l in result.stdout.splitlines() if "progress:" in l]
            assert progress, result.stdout
            line = progress[0]
            for field in ("state=", "cpu=", "rss=", "threads=", "children=", "elapsed "):
                assert field in line, f"missing {field} in: {line}"
        finally:
            job.kill()
            job.wait(timeout=20)

    def test_unreadable_output_hints_at_log_flag(self):
        """AC9: a pipe-backed stdout is explained, and --log is suggested."""
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "never.marker"
            job = _spawn_job("import time; time.sleep(5)")
            try:
                result = _run(
                    ["--pid", str(job.pid), "--marker", str(marker),
                     "--timeout", "2", "--interval", "1"]
                )
                assert "no readable output" in result.stdout, result.stdout
                assert "--log" in result.stdout
            finally:
                job.kill()
                job.wait(timeout=20)

    def test_output_tail_is_available_in_json_mode(self):
        """AC8: --json emits structured output events rather than breaking the stream."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "j.log"
            log.write_text("alpha line\nbeta line\n")
            result = _run(
                ["--log", str(log), "--pattern", "never-matches",
                 "--timeout", "2", "--interval", "1", "--json"]
            )
            payloads = [json.loads(l) for l in result.stdout.splitlines() if l.strip()]
            output_events = [p for p in payloads if p.get("event") == "output"]
            assert output_events, payloads
            joined = "\n".join(e.get("message", "") for e in output_events)
            assert "alpha line" in joined and "beta line" in joined


# ---------------------------------------------------------------------------
# Watcher linkage: register at wait start + remove on every terminal path
# (SA-0MXN52VIY0065RDP)
# ---------------------------------------------------------------------------


def _wait_until(predicate, deadline_seconds=10.0):
    """Poll *predicate* until true or *deadline_seconds* elapse (test helper)."""
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _watcher_env(store: Path, session_id):
    """Build a subprocess env with an isolated progress store and session id."""
    env = dict(os.environ)
    env["WORKLOG_JOB_PROGRESS_DIR"] = str(store)
    if session_id is None:
        env.pop("PI_SESSION_ID", None)
    else:
        env["PI_SESSION_ID"] = session_id
    return env


class TestWatcherLinkage:
    def test_watcher_record_written_at_wait_start_and_removed_on_completion(self):
        """AC1/AC2: a wait with PI_SESSION_ID registers a record naming the job,
        session, markers/logs, timeout, start time and progress path; it is
        removed once the wait completes."""
        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / "progress"
            session = "sess-register"
            marker = Path(td) / "job.marker"
            log = Path(td) / "job.log"
            log.write_text("job running\n")
            job = _spawn_job(
                "import sys,time; time.sleep(2); open(sys.argv[1],'w').close()",
                [str(marker)],
            )
            env = _watcher_env(store, session)
            try:
                proc = subprocess.Popen(
                    [sys.executable, str(_HELPER), "--marker", str(marker),
                     "--log", str(log), "--job-id", "job-xyz",
                     "--timeout", "30", "--interval", "1",
                     "--message", "watched job"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    env=env,
                )
                watcher = store / session / "_watcher.json"
                assert _wait_until(watcher.exists), "watcher record not written"
                record = json.loads(watcher.read_text())
                assert record["record_type"] == "watcher"
                assert record["job_id"] == "job-xyz"
                assert record["session_id"] == session
                assert record["timeout"] == 30
                assert record["message"] == "watched job"
                assert record["markers"], "no markers recorded"
                assert str(marker) in json.dumps(record["markers"])
                assert str(log) in record["logs"]
                assert record["started_at"]
                assert record["progress_path"].endswith(
                    f"{session}/job-xyz.json"
                ), record["progress_path"]
                proc.communicate(timeout=30)
                assert proc.returncode == EXIT_COMPLETED, proc.stderr
                assert not watcher.exists(), "watcher record not removed on completion"
            finally:
                job.wait(timeout=15)

    def test_job_id_defaults_when_not_given(self):
        """AC1: omitting --job-id still names a derived job id in the record."""
        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / "progress"
            session = "sess-default"
            marker = Path(td) / "myjob.marker"
            job = _spawn_job(
                "import sys,time; time.sleep(2); open(sys.argv[1],'w').close()",
                [str(marker)],
            )
            env = _watcher_env(store, session)
            try:
                proc = subprocess.Popen(
                    [sys.executable, str(_HELPER), "--marker", str(marker),
                     "--timeout", "30", "--interval", "1"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    env=env,
                )
                watcher = store / session / "_watcher.json"
                assert _wait_until(watcher.exists), "watcher record not written"
                record = json.loads(watcher.read_text())
                assert record["job_id"] == "myjob"  # Path(marker).stem
                assert record["progress_path"].endswith(f"{session}/myjob.json")
                proc.communicate(timeout=30)
                assert proc.returncode == EXIT_COMPLETED, proc.stderr
            finally:
                job.wait(timeout=15)

    def test_watcher_removed_on_timeout(self):
        """AC2: the watcher record is removed when the wait times out (exit 1)."""
        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / "progress"
            session = "sess-timeout"
            never = Path(td) / "never.marker"
            env = _watcher_env(store, session)
            proc = subprocess.Popen(
                [sys.executable, str(_HELPER), "--marker", str(never),
                 "--timeout", "3", "--interval", "1"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=env,
            )
            watcher = store / session / "_watcher.json"
            assert _wait_until(watcher.exists), "watcher record not written"
            proc.communicate(timeout=30)
            assert proc.returncode == EXIT_TIMEOUT
            assert not watcher.exists(), "watcher record not removed on timeout"

    def test_watcher_removed_on_interruption(self):
        """AC2: the watcher record is removed when the wait is interrupted (130)."""
        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / "progress"
            session = "sess-interrupt"
            never = Path(td) / "never.marker"
            env = _watcher_env(store, session)
            proc = subprocess.Popen(
                [sys.executable, str(_HELPER), "--marker", str(never),
                 "--timeout", "60", "--interval", "1"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=env,
            )
            watcher = store / session / "_watcher.json"
            assert _wait_until(watcher.exists), "watcher record not written"
            proc.send_signal(signal.SIGINT)
            proc.communicate(timeout=30)
            assert proc.returncode == 130
            assert not watcher.exists(), "watcher record not removed on interrupt"

    def test_no_session_id_skips_registration_silently(self):
        """AC3: without PI_SESSION_ID nothing is registered and behaviour is unchanged."""
        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / "progress"
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            env = _watcher_env(store, None)
            assert "PI_SESSION_ID" not in env
            result = _run(["--marker", str(marker), "--timeout", "10"], env=env)
            assert result.returncode == EXIT_COMPLETED, result.stderr
            assert not store.exists() or not list(store.rglob("*.json"))
            assert "watcher" not in (result.stderr or "").lower()

    def test_watcher_write_failure_is_best_effort(self):
        """A registration write failure is ignored with a stderr note; wait still works."""
        with tempfile.TemporaryDirectory() as td:
            # Parent of the store is a regular file, so the store cannot be created.
            blocker = Path(td) / "blocker"
            blocker.write_text("not a dir")
            store = blocker / "progress"
            marker = Path(td) / "done.marker"
            marker.write_text("ok")
            env = _watcher_env(store, "sess-fail")
            result = _run(["--marker", str(marker), "--timeout", "10"], env=env)
            assert result.returncode == EXIT_COMPLETED, result.stderr
            assert "watcher" in (result.stderr or "").lower(), result.stderr

    def test_help_documents_progress_linkage(self):
        """AC4: --help documents the PI_SESSION_ID watcher/progress linkage."""
        result = _run(["--help"])
        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert "PI_SESSION_ID" in out, out
        assert "watcher" in out.lower(), out
        assert "--job-id" in out, out


# ---------------------------------------------------------------------------
# AC6 — the implement skill documents the background-job etiquette pattern
# ---------------------------------------------------------------------------


class TestDocumentation:
    def test_implement_skill_documents_background_job_etiquette(self):
        """AC6: the implement skill documents the etiquette and deprecates sleep polling."""
        skill_md = REPO_ROOT / "skill" / "implement" / "SKILL.md"
        text = skill_md.read_text()
        assert "Background Job Etiquette" in text
        assert "sleep" in text.lower()
        assert "wait_for_job.py" in text
