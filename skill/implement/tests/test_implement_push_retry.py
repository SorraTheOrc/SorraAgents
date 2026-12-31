"""Push transport-retry policy for ``git_push_to_dev`` (SA-0MVSJX5HS002DJHI).

AC4: a transient transport close (``Connection ... closed by remote host``,
``Connection reset by peer``, ``remote end hung up unexpectedly``,
``kex_exchange_identification``) is retried up to a bounded number of attempts
with jittered exponential backoff **from the same cwd**; AC1
(SA-0MW22SEMV00230O5) extends the retryable set to the observed
concurrent-run auth/transport failures (``Permission denied (publickey)``,
``Could not read from remote repository``, connect timeouts, a remote
``Internal Server Error``). Branch-policy rejections and other content
conditions fail fast — retrying cannot fix them (non-fast-forward keeps its
dedicated rebase recovery).

Bounded push timeout (SA-0MXTNAMB4004TOD0, test child SA-0MY32RQWZ001GA9T)
--------------------------------------------------------------------------
The 2026-12-25 incident (SA-0MXSCV3JP005PSMZ) was a push to a stale GitHub IP
whose SSH connection blackholed: ``git_push_to_dev`` resolved its bound from
``timeoutPerCommand`` (5400 s in this repo — sized for the full suite), so one
stalled connection held ``.worklog/locks/main-checkout.lock`` for up to 90
minutes while a concurrent ``finish`` gave up after 15. ``TestPushTimeout
Resolution`` and ``TestPushTimeoutRetry`` below pin the contract that fixes it:

* the push bound is **decoupled** from the suite budget — ``pushTimeoutSeconds``
  from ``.pi/test-config.json``, defaulting to ``DEFAULT_PUSH_TIMEOUT`` (600 s),
  never ``timeoutPerCommand``;
* a timed-out push is **retried** on the same bounded budget as a transport
  close (each attempt reaping its process group), and ``PushTimeoutError`` is
  raised **only** once the attempts are exhausted.

Those expectations are the test-first half of the parent: the production change
lands in the sibling fix item **SA-0MY32RSBN009KAXA**, so every new expectation
carries ``xfail(strict=True)`` naming it. The markers are removed by that
change set — an ``XPASS`` under ``strict=True`` is a failure, so the fix cannot
land while a stale marker still describes it. ``test_lock_release_after_a_push_timeout``
in ``test_finish_push_robustness.py`` holds the matching ``phase_finish``-level
AC (the lock is released on the timeout path).

Hermetic: ``subprocess.Popen`` is replaced with a scripted fake process and the
backoff sleep seam is recorded, so no git process runs and no wall-clock time
passes. The gate's machine-readable ``gate_reason`` is carried into
``evidence_out`` on failure for ``implement.py finish`` to report (AC2).
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement

TRANSPORT_CLOSE = (
    b"kex_exchange_identification: Connection closed by remote host\n"
    b"Connection to github.com closed by remote host.\n"
    b"fatal: Could not read from remote repository.\n"
)
AUTH_FAILURE = (
    b"git@github.com: Permission denied (publickey).\n"
    b"fatal: Could not read from remote repository.\n"
)


class _FakeProc:
    """A minimal stand-in for a ``git push`` child process.

    ``timeouts`` records the ``timeout`` value every ``communicate`` call was
    given, which is the only observable of *which* bound the push resolved
    (the push timeout vs. the suite's ``timeoutPerCommand``).
    """

    pid = 424242

    def __init__(self, returncode: int, stderr: bytes, timeout: bool = False) -> None:
        self.returncode = returncode
        self._stderr = stderr
        self._timeout = timeout
        self.timeouts: list = []

    def communicate(self, timeout=None):
        self.timeouts.append(timeout)
        if self._timeout:
            raise subprocess.TimeoutExpired(cmd="git push", timeout=timeout or 0)
        return (b"", self._stderr)

    def wait(self):
        return self.returncode


#: The real ``Popen`` — non-push commands (e.g. the evidence path's
#: ``git rev-parse``) must still run so the fixture's git state is readable.
_REAL_POPEN = subprocess.Popen


def _scripted_popen(script, calls, procs=None):
    """Return a ``Popen`` replacement yielding *script* entries in order.

    Only ``git push`` invocations are faked and recorded; every other command
    (the success path's ``git rev-parse`` evidence probe) delegates to the real
    ``Popen`` so the fixture is not starved of its script.

    Each fake process is appended to *procs* when given, so a test can read the
    per-attempt ``communicate`` timeouts instead of only the attempt count.
    """
    iterator = iter(script)

    def factory(argv, **kwargs):
        if list(argv[:2]) != ["git", "push"]:
            return _REAL_POPEN(argv, **kwargs)
        calls.append(
            {
                "argv": list(argv),
                "cwd": kwargs.get("cwd"),
                "env": kwargs.get("env"),
            }
        )
        item = next(iterator)
        if item == "timeout":
            proc = _FakeProc(-9, b"", timeout=True)
        else:
            returncode, stderr = item
            proc = _FakeProc(returncode, stderr)
        if procs is not None:
            procs.append(proc)
        return proc

    return factory


@pytest.fixture
def push_harness(monkeypatch, tmp_path):
    """Drive ``git_push_to_dev`` with a scripted push and recorded backoff."""
    calls: list[dict] = []
    sleeps: list[float] = []
    kills: list[int] = []
    procs: list[_FakeProc] = []

    def install(script):
        calls.clear()
        sleeps.clear()
        kills.clear()
        procs.clear()
        monkeypatch.setattr(
            implement.subprocess, "Popen", _scripted_popen(script, calls, procs)
        )
        monkeypatch.setattr(
            implement, "_push_retry_sleep", lambda seconds: sleeps.append(seconds)
        )
        monkeypatch.setattr(
            implement, "_kill_process_group", lambda pid: kills.append(pid)
        )

    return {
        "cwd": str(tmp_path),
        "calls": calls,
        "sleeps": sleeps,
        "kills": kills,
        "procs": procs,
        "install": install,
    }


def _write_push_config(root: Path, config: dict) -> None:
    """Stage ``.pi/test-config.json`` under *root* with *config*."""
    (root / ".pi").mkdir(parents=True, exist_ok=True)
    (root / ".pi" / "test-config.json").write_text(
        json.dumps(config), encoding="utf-8"
    )


def _push_timeout_resolver():
    """Return ``implement._resolve_push_timeout`` or fail with its reason.

    The helper is added by the sibling fix item, so a missing symbol must read
    as *that*, never as an opaque ``AttributeError`` deep inside the xfail.
    """
    resolver = getattr(implement, "_resolve_push_timeout", None)
    assert callable(resolver), (
        "implement._resolve_push_timeout(cwd) must resolve the push-specific "
        "bound (pushTimeoutSeconds, default DEFAULT_PUSH_TIMEOUT) — added by "
        "SA-0MY32RSBN009KAXA"
    )
    return resolver


# ── Retryable vs non-retryable stderr ───────────────────────────────────────


class TestRetryablePatterns:
    @pytest.mark.parametrize(
        "message",
        [
            "Connection to github.com closed by remote host.",
            "Connection reset by peer",
            "fatal: the remote end hung up unexpectedly",
            "kex_exchange_identification: read: Connection reset",
            # AC1 (SA-0MW22SEMV00230O5): the concurrent-run auth/transport
            # signatures are classified as transient and retried.
            "git@github.com: Permission denied (publickey).",
            "fatal: Could not read from remote repository.",
            "ssh: connect to host github.com port 22: Connection timed out",
            "! [remote rejected]   HEAD -> dev (Internal Server Error)",
        ],
    )
    def test_transport_messages_are_retryable(self, message: str) -> None:
        assert implement._is_retryable_push_transport(message) is True

    @pytest.mark.parametrize(
        "message",
        [
            # Content rejections and gate refusals are never retried as
            # transport (AC1: distinct from a real content rejection).
            "remote: error: GH006: Protected branch update failed",
            "! [rejected]  wl-x -> dev (non-fast-forward)",
            "gate_reason=slot_contention",
            "",
        ],
    )
    def test_real_errors_are_not_retryable(self, message: str) -> None:
        assert implement._is_retryable_push_transport(message) is False


# ── Backoff policy ──────────────────────────────────────────────────────────


class TestBackoff:
    def test_backoff_grows_exponentially(self) -> None:
        rng = random.Random(0)
        first = implement._push_transport_backoff(1, rng)
        second = implement._push_transport_backoff(2, rng)
        assert first < second

    def test_backoff_is_jittered(self) -> None:
        values = {
            implement._push_transport_backoff(1, random.Random(seed))
            for seed in range(1, 20)
        }
        assert len(values) > 1, "concurrent pushers would retry in lockstep"

    def test_backoff_is_capped(self) -> None:
        for seed in range(20):
            value = implement._push_transport_backoff(10, random.Random(seed))
            assert value <= implement.PUSH_RETRY_CAP_SECONDS * 1.25

    def test_single_attempt_budget_covers_initial_plus_two_retries(self) -> None:
        assert implement.PUSH_RETRY_MAX_ATTEMPTS == 3


# ── git_push_to_dev retry behaviour ─────────────────────────────────────────


class TestGitPushToDevRetry:
    def test_transient_close_is_retried_then_succeeds(self, push_harness):
        push_harness["install"](
            [
                (128, TRANSPORT_CLOSE),
                (128, TRANSPORT_CLOSE),
                (0, b""),
            ]
        )

        result = implement.git_push_to_dev(
            push_harness["cwd"], "wl-test", "abc123"
        )

        assert result is True
        assert len(push_harness["calls"]) == 3
        assert len(push_harness["sleeps"]) == 2

    def test_retry_reuses_same_cwd_argv_and_env_without_bypass(self, push_harness):
        """AC3: a transport retry is byte-identical to the first attempt.

        Same cwd, same argv, same env — and none of the documented bypass
        injections (``--no-verify``, ``TEST_SCOPE_SKIP``) may appear, so the
        pre-push gate runs again against the same tree and serves its cached
        full-suite entry.
        """
        push_harness["install"](
            [(128, TRANSPORT_CLOSE), (128, TRANSPORT_CLOSE), (0, b"")]
        )

        implement.git_push_to_dev(push_harness["cwd"], "wl-test", "abc123")

        calls = push_harness["calls"]
        assert {call["cwd"] for call in calls} == {push_harness["cwd"]}

        expected_argv = [
            "git", "push", implement.PUSH_REMOTE_NAME, "wl-test:refs/heads/dev",
        ]
        for call in calls:
            assert call["argv"] == expected_argv, (
                "a retry must re-run the identical push; no --no-verify or "
                f"other injected args (got {call['argv']})"
            )

        envs = [call["env"] or {} for call in calls]
        assert len({tuple(sorted(env.items())) for env in envs}) == 1, (
            "a retry must re-run with the identical env so the gate re-serves "
            f"its cached entry; env varied across attempts: {envs}"
        )
        ambient = set(os.environ.items())
        for env in envs:
            extras = set(env.items()) - ambient
            # ``GIT_SSH_COMMAND`` carries the SSH keepalive (SA-0MVWNHLQQ002TFZR)
            # and ``TMPDIR`` the disk-backed scratch dir: neither bypasses the
            # gate. Anything else (e.g. TEST_SCOPE_SKIP) is forbidden.
            assert all(
                key in ("TMPDIR", "GIT_SSH_COMMAND") for key, _ in extras
            ), (
                "a retry must not inject TEST_SCOPE_SKIP or any other bypass "
                f"env; unexpected keys: {extras}"
            )
            assert "ServerAliveInterval" in env.get("GIT_SSH_COMMAND", ""), (
                "every attempt must carry the SSH keepalive so the gate cannot "
                "idle out the connection"
            )

    def test_transport_retry_is_bounded(self, push_harness):
        transport = (128, TRANSPORT_CLOSE)
        push_harness["install"]([transport] * implement.PUSH_RETRY_MAX_ATTEMPTS)

        with pytest.raises(implement.PushTransportLostError):
            implement.git_push_to_dev(
                push_harness["cwd"], "wl-test", "abc123"
            )

        assert len(push_harness["calls"]) == implement.PUSH_RETRY_MAX_ATTEMPTS
        assert len(push_harness["sleeps"]) == implement.PUSH_RETRY_MAX_ATTEMPTS - 1

    def test_exhausted_trail_reports_attempts_backoff_and_final_reason(
        self, push_harness, caplog
    ):
        """AC4: an exhausted retry trail reports the attempt count, the
        backoff actually used and the final reason (via the log trail).
        """
        transport = (128, TRANSPORT_CLOSE)
        push_harness["install"]([transport] * implement.PUSH_RETRY_MAX_ATTEMPTS)

        with (
            caplog.at_level(logging.WARNING, logger=implement.LOG.name),
            pytest.raises(implement.PushTransportLostError),
        ):
            implement.git_push_to_dev(
                push_harness["cwd"], "wl-test", "abc123"
            )
        assert len(push_harness["calls"]) == implement.PUSH_RETRY_MAX_ATTEMPTS
        assert len(push_harness["sleeps"]) == implement.PUSH_RETRY_MAX_ATTEMPTS - 1

        records = [r for r in caplog.records if r.name == implement.LOG.name]
        retries = [
            r.getMessage() for r in records if "retrying in" in r.getMessage()
        ]
        assert len(retries) == implement.PUSH_RETRY_MAX_ATTEMPTS - 1, (
            f"the trail must log each retry with its backoff; got {retries}"
        )
        for index, message in enumerate(retries):
            match = re.search(
                r"attempt (\d)/\d failed.*retrying in ([\d.]+)s", message
            )
            assert match is not None, (
                f"retry record must name the attempt and backoff: {message}"
            )
            attempt, logged_delay = int(match.group(1)), float(match.group(2))
            assert attempt == index + 1
            assert logged_delay == pytest.approx(
                push_harness["sleeps"][index], abs=0.06
            ), "the trail must report the backoff that was actually used"

        final = next(
            (
                r.getMessage()
                for r in records
                if "attempt" in r.getMessage()
                and "retrying" not in r.getMessage()
            ),
            "",
        )
        assert f"attempt {implement.PUSH_RETRY_MAX_ATTEMPTS}/" in final
        assert "Could not read from remote repository." in final, (
            "the exhausted trail must end with the final reason (the stderr): "
            f"{final}"
        )

    def test_content_rejection_fails_fast(self, push_harness):
        # A branch-policy rejection is a *content* condition — retrying it
        # cannot fix it, so it must fail immediately (AC1: distinct from the
        # transient transport set).
        content = (
            b"remote: error: GH006: Protected branch update failed for "
            b"refs/heads/dev.\n"
            b"remote: This branch is protected and requires a pull request.\n"
        )
        push_harness["install"]([(128, content)])

        result = implement.git_push_to_dev(
            push_harness["cwd"], "wl-test", "abc123"
        )

        assert result is False
        assert len(push_harness["calls"]) == 1, (
            "content rejections must not retry"
        )
        assert push_harness["sleeps"] == []

    def test_transient_auth_is_retried_then_succeeds(self, push_harness):
        """AC1: an auth refusal is transient infrastructure, not a fail-fast.

        The observed concurrent-run signature ``Permission denied (publickey)``
        is retried on the bounded budget with backoff, so a leaf `finish` no
        longer dies on one flaky key handshake (SA-0MW22SEMV00230O5).
        """
        push_harness["install"](
            [(128, AUTH_FAILURE), (128, AUTH_FAILURE), (0, b"")]
        )

        result = implement.git_push_to_dev(
            push_harness["cwd"], "wl-test", "abc123"
        )

        assert result is True
        assert len(push_harness["calls"]) == 3
        assert len(push_harness["sleeps"]) == 2

    def test_auth_exhaustion_raises_the_distinct_transport_error(
        self, push_harness
    ):
        """AC1: exhausted auth is *transport* infrastructure, never a bare
        "push failed" and never the misleading "push manually" hint."""
        push_harness["install"]([(128, AUTH_FAILURE)] * implement.PUSH_RETRY_MAX_ATTEMPTS)
        evidence: dict = {}

        with pytest.raises(implement.PushTransportExhaustedError) as excinfo:
            implement.git_push_to_dev(
                push_harness["cwd"],
                "wl-test",
                "abc123",
                evidence_out=evidence,
            )

        assert len(push_harness["calls"]) == implement.PUSH_RETRY_MAX_ATTEMPTS
        assert evidence["success"] is False
        assert evidence["reason"] == "transport"
        assert "infrastructure" in str(excinfo.value).lower()
        assert excinfo.value.attempts == implement.PUSH_RETRY_MAX_ATTEMPTS

    def test_non_fast_forward_still_raises_without_retry(self, push_harness):
        stderr = (
            b"! [rejected]  wl-test -> dev (non-fast-forward)\n"
            b"error: failed to push some refs\n"
        )
        push_harness["install"]([(1, stderr)])

        with pytest.raises(implement.PushNonFastForwardError):
            implement.git_push_to_dev(push_harness["cwd"], "wl-test", "abc123")

        assert len(push_harness["calls"]) == 1
        assert push_harness["sleeps"] == []

    def test_every_push_attempt_is_bounded_by_its_own_communicate_timeout(
        self, push_harness
    ):
        """An explicit ``timeout`` bound reaches every attempt's ``communicate``.

        Companion to :class:`TestPushTimeoutRetry`: it proves the harness really
        hands the resolved bound to the child, so a failing bound assertion in
        that class is about *which* bound was resolved, not about the timeout
        never being applied.
        """
        push_harness["install"](["timeout"] * implement.PUSH_RETRY_MAX_ATTEMPTS)

        with pytest.raises(implement.PushTimeoutError):
            implement.git_push_to_dev(
                push_harness["cwd"], "wl-test", "abc123", timeout=1
            )

        assert push_harness["calls"], "the push never ran"
        assert set(push_harness["procs"][0].timeouts) == {1}, (
            f"the explicit bound was not applied: {push_harness['procs'][0].timeouts}"
        )


# ── Bounded, decoupled push timeout (SA-0MXTNAMB4004TOD0) ─────────────────
#
# Test-first slice for the 2026-12-25 stale-IP incident: the production change
# is the sibling fix item SA-0MY32RSBN009KAXA. Every expectation below is
# ``xfail(strict=True)`` until it lands, and that change set removes the
# markers — a strict marker turning an ``XPASS`` into a failure is what stops a
# stale contract description outliving the code it describes.

#: The single reason string every marker in this module names, so a reader of
#: the xfail report knows exactly which change set retires it.
PUSH_TIMEOUT_FIX = "SA-0MY32RSBN009KAXA"


class TestPushTimeoutResolution:
    """The push bound is its own config key, never the suite's budget.

    ``timeoutPerCommand`` sizes the full-suite gate (5400 s in this repo); a
    network stall must be bounded by a *push*-specific value, otherwise one
    blackholed connection holds the repository-wide finish lock for an hour and
    a half.
    """

    @pytest.mark.xfail(
        strict=True,
        reason=f"push timeout decoupled from timeoutPerCommand by {PUSH_TIMEOUT_FIX}",
    )
    def test_push_timeout_reads_its_own_config_key(self, tmp_path: Path) -> None:
        """``pushTimeoutSeconds`` wins, independently of ``timeoutPerCommand``."""
        _write_push_config(
            tmp_path, {"timeoutPerCommand": 5400, "pushTimeoutSeconds": 120}
        )

        assert _push_timeout_resolver()(str(tmp_path)) == 120

    @pytest.mark.xfail(
        strict=True,
        reason=f"push timeout decoupled from timeoutPerCommand by {PUSH_TIMEOUT_FIX}",
    )
    def test_push_timeout_default_is_600_not_the_suite_budget(
        self, tmp_path: Path
    ) -> None:
        """No ``pushTimeoutSeconds`` → 600 s, even with a huge suite budget."""
        _write_push_config(tmp_path, {"timeoutPerCommand": 5400})

        assert implement.DEFAULT_PUSH_TIMEOUT == 600
        assert _push_timeout_resolver()(str(tmp_path)) == (
            implement.DEFAULT_PUSH_TIMEOUT
        )

    @pytest.mark.xfail(
        strict=True,
        reason=f"push timeout decoupled from timeoutPerCommand by {PUSH_TIMEOUT_FIX}",
    )
    @pytest.mark.parametrize(
        "config",
        [
            {},  # no config file at all
            {"timeoutPerCommand": 5400},  # suite budget only
            {"pushTimeoutSeconds": 0},  # non-positive
            {"pushTimeoutSeconds": -1},
            {"pushTimeoutSeconds": True},  # bool is not a timeout
            {"pushTimeoutSeconds": "120"},  # wrong type
        ],
    )
    def test_push_timeout_falls_back_to_the_default(
        self, tmp_path: Path, config: dict
    ) -> None:
        """Missing/invalid values fall back to the default — never to 0 or a
        negative bound, and never to the 5400 s suite budget."""
        _write_push_config(tmp_path, config)

        assert _push_timeout_resolver()(str(tmp_path)) == (
            implement.DEFAULT_PUSH_TIMEOUT
        )

    @pytest.mark.xfail(
        strict=True,
        reason=f"push timeout decoupled from timeoutPerCommand by {PUSH_TIMEOUT_FIX}",
    )
    def test_a_stalled_push_uses_the_push_bound_not_the_suite_budget(
        self, push_harness
    ) -> None:
        """End to end: the bound a stalled push is killed on is the push bound.

        This is the observable that matters — the repo is configured with the
        real-world shape that caused the incident (``timeoutPerCommand`` 5400),
        so the child must be given the push bound and nothing else.
        """
        _write_push_config(
            Path(push_harness["cwd"]),
            {"timeoutPerCommand": 5400, "pushTimeoutSeconds": 60},
        )
        push_harness["install"](["timeout"])

        with pytest.raises(implement.PushTimeoutError) as excinfo:
            implement.git_push_to_dev(push_harness["cwd"], "wl-test", "abc123")

        assert excinfo.value.timeout == 60, (
            f"the push was bounded at {excinfo.value.timeout}s; a stalled push "
            "must use the push-specific bound, not timeoutPerCommand (5400s)"
        )


class TestPushTimeoutRetry:
    """A timed-out push is a transport-class failure: bounded, then retried.

    Killing the process group is necessary but not sufficient — the first
    implementation re-raised ``PushTimeoutError`` on the first timeout, so one
    flaky connection cost the whole finish. The retry must reuse the *same*
    bounded budget and backoff as a transport close, and only an exhaustion of
    that budget reports the timeout.
    """

    @pytest.mark.xfail(
        strict=True,
        reason=f"timed-out push retried by {PUSH_TIMEOUT_FIX}",
    )
    def test_a_timeout_is_retried_then_succeeds(self, push_harness) -> None:
        """Two stalled attempts and a clean third push succeed."""
        push_harness["install"](["timeout", "timeout", (0, b"")])

        result = implement.git_push_to_dev(
            push_harness["cwd"], "wl-test", "abc123"
        )

        assert result is True
        assert len(push_harness["calls"]) == 3, push_harness["calls"]
        assert len(push_harness["sleeps"]) == 2, push_harness["sleeps"]

    @pytest.mark.xfail(
        strict=True,
        reason=f"timed-out push retried by {PUSH_TIMEOUT_FIX}",
    )
    def test_every_timed_out_attempt_reaps_its_own_process_group(
        self, push_harness
    ) -> None:
        """Each killed attempt is reaped before the retry, not just the last.

        A survivor would keep the pre-push hook tree running against the next
        attempt's worktree (SA-0MX4SKIZG003082B).
        """
        push_harness["install"](["timeout"] * implement.PUSH_RETRY_MAX_ATTEMPTS)

        with pytest.raises(implement.PushTimeoutError):
            implement.git_push_to_dev(
                push_harness["cwd"], "wl-test", "abc123"
            )

        assert push_harness["kills"] == [_FakeProc.pid] * (
            implement.PUSH_RETRY_MAX_ATTEMPTS
        ), (
            "every timed-out attempt must kill its process group; killed "
            f"{len(push_harness['kills'])} of "
            f"{len(push_harness['calls'])} attempts"
        )

    @pytest.mark.xfail(
        strict=True,
        reason=f"timed-out push retried by {PUSH_TIMEOUT_FIX}",
    )
    def test_push_timeout_is_raised_only_once_the_budget_is_exhausted(
        self, push_harness
    ) -> None:
        """``PushTimeoutError`` names the exhausted attempt count, not attempt 1."""
        attempts = implement.PUSH_RETRY_MAX_ATTEMPTS
        push_harness["install"](["timeout"] * attempts)

        with pytest.raises(implement.PushTimeoutError):
            implement.git_push_to_dev(
                push_harness["cwd"], "wl-test", "abc123"
            )

        assert len(push_harness["calls"]) == attempts, (
            f"a timeout must be retried up to PUSH_RETRY_MAX_ATTEMPTS "
            f"({attempts}); the push ran {len(push_harness['calls'])} time(s)"
        )
        assert len(push_harness["sleeps"]) == attempts - 1, push_harness["sleeps"]

    @pytest.mark.xfail(
        strict=True,
        reason=f"timed-out push retried by {PUSH_TIMEOUT_FIX}",
    )
    def test_a_retry_after_a_timeout_carries_the_identical_argv_and_env(
        self, push_harness
    ) -> None:
        """A post-timeout retry re-runs the identical push.

        Same rule as the transport retry: the pre-push gate must re-run against
        the same tree and serve its cached verdict, so no bypass argument or
        extra env may appear on the retry.
        """
        push_harness["install"](["timeout", (0, b"")])

        implement.git_push_to_dev(push_harness["cwd"], "wl-test", "abc123")

        calls = push_harness["calls"]
        assert len(calls) == 2, calls
        expected_argv = [
            "git", "push", implement.PUSH_REMOTE_NAME, "wl-test:refs/heads/dev",
        ]
        for call in calls:
            assert call["argv"] == expected_argv, call["argv"]
            assert call["cwd"] == push_harness["cwd"]
        envs = [call["env"] or {} for call in calls]
        assert len({tuple(sorted(env.items())) for env in envs}) == 1, envs


# ── Gate reason carried on failure (AC2) ────────────────────────────────────


class TestGateReasonEvidence:
    def test_failed_gate_reason_and_stderr_tail_reach_the_caller(
        self, push_harness
    ):
        stderr = (
            b"pre-push: full-suite gate for dev/main push\n"
            b"gate_reason=slot_contention\n"
            b"ERROR: No free test slot\n"
        )
        push_harness["install"]([(1, stderr)])
        evidence: dict = {}

        result = implement.git_push_to_dev(
            push_harness["cwd"], "wl-test", "abc123", evidence_out=evidence
        )

        assert result is False
        assert evidence["success"] is False
        assert evidence["gate_reason"] == "slot_contention"
        assert "No free test slot" in evidence["stderr_tail"]

    def test_result_without_a_gate_reason_reports_none(self, push_harness):
        push_harness["install"]([(1, b"some other push failure\n")])
        evidence: dict = {}

        implement.git_push_to_dev(
            push_harness["cwd"], "wl-test", "abc123", evidence_out=evidence
        )

        assert evidence["success"] is False
        assert evidence["gate_reason"] is None


# ── Retry trail carried on the evidence (AC3, SA-0MVXEQEI500641SJ) ──────────


class TestRetryTrailEvidence:
    """The attempt trail must reach ``evidence_out``, not only the log.

    ``finish`` exposes this on ``report["steps"]["push"]`` so a ``--json``
    consumer can see how many attempts a dev push made and the backoff it
    actually slept (SA-0MVXEQEI500641SJ AC3).
    """

    def test_success_after_a_retry_exposes_the_trail(self, push_harness):
        push_harness["install"]([(128, TRANSPORT_CLOSE), (0, b"")])
        evidence: dict = {}

        result = implement.git_push_to_dev(
            push_harness["cwd"], "wl-test", "abc123", evidence_out=evidence
        )

        assert result is True
        assert evidence["attempts"] == 2
        trail = evidence["retry_trail"]
        assert len(trail) == 1, trail
        assert trail[0]["attempt"] == 1
        assert trail[0]["reason"] == "transport_close"
        assert trail[0]["delay_seconds"] == pytest.approx(
            push_harness["sleeps"][0], abs=0.001
        ), "the trail must report the backoff actually slept"

    def test_exhausted_trail_is_exposed_on_failure(self, push_harness):
        transport = (128, TRANSPORT_CLOSE)
        push_harness["install"]([transport] * implement.PUSH_RETRY_MAX_ATTEMPTS)
        evidence: dict = {}

        with pytest.raises(implement.PushTransportLostError):
            implement.git_push_to_dev(
                push_harness["cwd"], "wl-test", "abc123", evidence_out=evidence
            )

        assert evidence["success"] is False
        assert evidence["reason"] == "connection_closed"
        assert evidence["transport_lost"] is True
        assert evidence["attempts"] == implement.PUSH_RETRY_MAX_ATTEMPTS
        trail = evidence["retry_trail"]
        assert [entry["attempt"] for entry in trail] == [1, 2], trail
        for entry, slept in zip(trail, push_harness["sleeps"]):
            assert entry["delay_seconds"] == pytest.approx(slept, abs=0.001)

    def test_fail_fast_still_reports_a_single_attempt(self, push_harness):
        # A content rejection (branch policy) is the fail-fast case now: it
        # returns False on the first attempt with a distinct ``content``
        # reason, never retried (AC1).
        content = (
            b"remote: error: GH006: Protected branch update failed for "
            b"refs/heads/dev.\n"
        )
        push_harness["install"]([(128, content)])
        evidence: dict = {}

        implement.git_push_to_dev(
            push_harness["cwd"], "wl-test", "abc123", evidence_out=evidence
        )

        assert evidence["attempts"] == 1
        assert evidence["retry_trail"] == []
        assert evidence["reason"] == "content"


class TestParseGateReason:
    def test_last_gate_reason_line_wins(self) -> None:
        stderr = "gate_reason=unknown\ngate_reason=timeout\n"
        assert implement._parse_gate_reason(stderr) == "timeout"

    def test_no_line_returns_none(self) -> None:
        assert implement._parse_gate_reason("nothing here") is None

    def test_lookalike_text_is_not_a_reason_line(self) -> None:
        assert implement._parse_gate_reason("note: gate_reason=timeout") is None
