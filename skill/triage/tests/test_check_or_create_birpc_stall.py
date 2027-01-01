"""Triage helper: birpc worker-transport stall suppression.

PH-0MYBYCQ82003UXQT (covers parent PH-0MYBY5ODU002NXYQ ACs 1-3): a triage
payload carrying the recorded Vitest birpc worker-transport stall tail must be
suppressed as infrastructure instead of minting (or enhancing) a critical
``[test-failure]`` item titled after a Node internal stack frame.

Three contracts are pinned here:

1. **Suppression.** ``check_or_create()`` given the recorded stall tail in
   ``stack_trace`` / ``stdout_excerpt`` returns the ``suppressed_infrastructure``
   shape whose reason names the worker-transport stall, and makes no ``wl``
   call that creates or enhances an item.
2. **One detector home.** The suppression reads the signature through
   ``skill/test/scripts/gate_reason.py::worker_transport_stall`` — steering that
   one detector changes the triage verdict, so ``check_or_create.py`` cannot
   re-spell the regex.
3. **Title guard.** A payload whose ``test_name`` is a ``node:internal/…`` /
   ``node_modules/vitest/…`` frame can never become a ``[test-failure]`` item
   (never minted, never enhanced), even without a stall tail.

Red-first: the new-behaviour tests below are ``xfail(strict=True)`` tracer
bullets until PH-0MYBYCX8T003GE6T lands the suppression; that implementation
sibling removes the markers. The controls (a genuine product test still files
an item; a product frame still wins over stall text; patching the shared
detector to ``None`` disables the suppression) are green before the change and
are deliberately unmarked.

The stall fixture is the literal unhandled-error block recorded in Phonon's
cache entry ``.worklog/cache/26ce440b7d87fbdea7d987f9e31b1465/stderr.txt``
(scope full, ``npm --silent test``, exit 1, 2026-12-31T19:13Z).
"""

from __future__ import annotations

import importlib
import json

import pytest

import triage.scripts.check_or_create as cc
from test.scripts import gate_reason

#: Literal recorded stall tail (unhandled-error block from Phonon cache
#: ``26ce440b7d87fbdea7d987f9e31b1465``). Kept verbatim, including the
#: ``node:internal/timers`` frames that the stall leaves in the tail.
BIRPC_STALL_TAIL = (
    "⎯⎯⎯⎯ Unhandled Rejection ⎯⎯⎯⎯⎯\n"
    'Error: [vitest-worker]: Timeout calling "onTaskUpdate"\n'
    " ❯ Object.onTimeoutError "
    "../../../node_modules/vitest/dist/chunks/rpc.C3q9uwRX.js:69:17\n"
    " ❯ Timeout._onTimeout "
    "../../../node_modules/vitest/dist/chunks/index.68735LiX.js:55:41\n"
    " ❯ listOnTimeout node:internal/timers:585:17\n"
    " ❯ processTimers node:internal/timers:521:7\n"
)

#: The frame-derived test name the incident minted (node:internal stack frame).
INTERNAL_FRAME_TEST_NAME = "node:internal/timers:585:17"

#: A vitest dependency frame used as a candidate test name.
NODE_MODULES_FRAME_TEST_NAME = (
    "../../../node_modules/vitest/dist/chunks/rpc.C3q9uwRX.js:69:17"
)

#: A genuine product test name (control: must keep filing real failures).
PRODUCT_TEST_NAME = "src/tutorial-game-bus-song.test.ts"

_IMPLEMENTATION_ITEM = "PH-0MYBYCX8T003GE6T"
_stall_xfail = pytest.mark.xfail(
    strict=True,
    reason=(
        "birpc stall suppression not yet implemented in check_or_create.py "
        f"({_IMPLEMENTATION_ITEM})"
    ),
)


def _recording_run_wl(candidates: list[dict] | None = None):
    """Stub ``run_wl`` recording every ``wl`` invocation (no live ``wl``).

    Mirrors the mocking style of ``test_check_or_create_infrastructure.py``:
    ``wl list`` returns *candidates* and ``wl create`` mints a synthetic id,
    while every call is recorded so a test can prove nothing was created or
    enhanced.
    """
    calls: list[list[str]] = []
    items = list(candidates or [])

    def fake_run_wl(args):
        calls.append(list(args))
        if not args:
            return None
        if args[0] == "list":
            return json.dumps(
                {"success": True, "count": len(items), "workItems": items}
            )
        if args[0] == "create":
            return json.dumps({"success": True, "id": "SA-NEW"})
        return "{}"

    return calls, fake_run_wl


def _mutating_wl_calls(calls: list[list[str]]) -> list[list[str]]:
    """The ``wl`` calls that would mint or enhance a work item."""
    return [c for c in calls if c and c[0] in {"create", "comment", "update", "dep"}]


def _stall_payload(**overrides) -> dict:
    """A triage payload carrying the recorded stall tail."""
    payload = {
        "test_name": PRODUCT_TEST_NAME,
        "stack_trace": BIRPC_STALL_TAIL,
        "stdout_excerpt": BIRPC_STALL_TAIL,
    }
    payload.update(overrides)
    return payload


class TestStallTailSuppression:
    """AC1: the recorded stall tail is suppressed as infrastructure."""

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(
                {"test_name": PRODUCT_TEST_NAME, "stack_trace": BIRPC_STALL_TAIL},
                id="stack_trace-only",
            ),
            pytest.param(
                {"test_name": PRODUCT_TEST_NAME, "stdout_excerpt": BIRPC_STALL_TAIL},
                id="stdout_excerpt-only",
            ),
            pytest.param(
                {
                    "test_name": PRODUCT_TEST_NAME,
                    "stack_trace": BIRPC_STALL_TAIL,
                    "stdout_excerpt": BIRPC_STALL_TAIL,
                },
                id="both-fields",
            ),
        ],
    )
    @_stall_xfail
    def test_stall_tail_is_suppressed_without_creating_an_item(
        self, payload, monkeypatch
    ):
        calls, fake_run_wl = _recording_run_wl()
        monkeypatch.setattr(cc, "run_wl", fake_run_wl)

        result = cc.check_or_create(payload)

        assert result.get("suppressed") is True
        assert result.get("created") is False
        assert result.get("issueId") is None
        assert result.get("matchedId") is None
        assert "suppressed_infrastructure" in str(result.get("reason", ""))
        assert _mutating_wl_calls(calls) == [], (
            "a worker-transport stall must create no item and enhance none"
        )

    @_stall_xfail
    def test_suppression_reason_names_the_worker_transport_stall(
        self, monkeypatch
    ):
        _, fake_run_wl = _recording_run_wl()
        monkeypatch.setattr(cc, "run_wl", fake_run_wl)

        result = cc.check_or_create(_stall_payload())

        reason = str(result.get("reason", "")).lower()
        assert "suppressed_infrastructure" in reason
        assert "worker" in reason and "stall" in reason


class TestTitleGuard:
    """AC3: a ``node:internal`` / ``node_modules/vitest`` frame never becomes a title."""

    @pytest.mark.parametrize(
        "test_name",
        [
            pytest.param(INTERNAL_FRAME_TEST_NAME, id="node-internal-585"),
            pytest.param("node:internal/timers:521:7", id="node-internal-521"),
            pytest.param(NODE_MODULES_FRAME_TEST_NAME, id="node-modules-vitest"),
        ],
    )
    @_stall_xfail
    def test_frame_test_name_with_stall_tail_never_mints_an_item(
        self, test_name, monkeypatch
    ):
        calls, fake_run_wl = _recording_run_wl()
        monkeypatch.setattr(cc, "run_wl", fake_run_wl)

        result = cc.check_or_create(_stall_payload(test_name=test_name))

        assert result.get("created") is False
        assert "suppressed_infrastructure" in str(result.get("reason", ""))
        assert _mutating_wl_calls(calls) == []
        assert not any(
            call and call[0] == "create" and "node:" in " ".join(call)
            for call in calls
        )

    @pytest.mark.parametrize(
        "test_name",
        [
            pytest.param(INTERNAL_FRAME_TEST_NAME, id="node-internal"),
            pytest.param(NODE_MODULES_FRAME_TEST_NAME, id="node-modules-vitest"),
        ],
    )
    @_stall_xfail
    def test_frame_test_name_is_suppressed_even_without_a_stall_tail(
        self, test_name, monkeypatch
    ):
        calls, fake_run_wl = _recording_run_wl()
        monkeypatch.setattr(cc, "run_wl", fake_run_wl)

        result = cc.check_or_create(
            {
                "test_name": test_name,
                "stack_trace": f" ❯ {test_name}\n",
                "stdout_excerpt": f" ❯ {test_name}\n",
            }
        )

        assert result.get("created") is False
        assert "suppressed_infrastructure" in str(result.get("reason", ""))
        assert _mutating_wl_calls(calls) == []

    @_stall_xfail
    def test_internal_frame_payload_never_enhances_an_existing_item(
        self, monkeypatch
    ):
        existing = {
            "id": "PH-EXISTING-INTERNAL-FRAME",
            "title": "[test-failure] node:internal/timers:585:17 — failing test",
            "description": "- Test name: node:internal/timers:585:17\n",
            "status": "open",
            "stage": "idea",
            "updatedAt": "2026-12-31T19:18:00Z",
        }
        calls, fake_run_wl = _recording_run_wl([existing])
        monkeypatch.setattr(cc, "run_wl", fake_run_wl)

        result = cc.check_or_create(_stall_payload(test_name=INTERNAL_FRAME_TEST_NAME))

        assert result.get("created") is False
        assert result.get("matchedId") is None
        assert _mutating_wl_calls(calls) == []


class TestSingleDetectorHome:
    """AC2: the signature is read through gate_reason.worker_transport_stall."""

    @_stall_xfail
    def test_suppression_follows_the_shared_detector(self):
        """Steering ``gate_reason.worker_transport_stall`` steers triage.

        A tail with no stall text is suppressed when the one detector reports a
        signature — a re-spelled regex in ``check_or_create.py`` would ignore
        the patched detector and file an item instead.
        """
        calls, fake_run_wl = _recording_run_wl()
        original = gate_reason.worker_transport_stall
        try:
            gate_reason.worker_transport_stall = lambda result: (
                'Timeout calling "onTaskUpdate"'
            )
            importlib.reload(cc)
            cc.run_wl = fake_run_wl
            result = cc.check_or_create(
                {
                    "test_name": PRODUCT_TEST_NAME,
                    "stack_trace": "no stall signature in this tail",
                }
            )
        finally:
            gate_reason.worker_transport_stall = original
            importlib.reload(cc)

        assert result.get("suppressed") is True
        assert "suppressed_infrastructure" in str(result.get("reason", ""))
        assert _mutating_wl_calls(calls) == []

    def test_no_local_copy_when_the_detector_reports_no_stall(self):
        """With the one detector returning None, a stall tail files an item.

        A green control: there is no second copy of the signature in
        ``check_or_create.py``, so patching the detector to ``None`` disables
        the stall suppression.
        """
        calls, fake_run_wl = _recording_run_wl()
        original = gate_reason.worker_transport_stall
        try:
            gate_reason.worker_transport_stall = lambda result: None
            importlib.reload(cc)
            cc.run_wl = fake_run_wl
            result = cc.check_or_create(_stall_payload())
        finally:
            gate_reason.worker_transport_stall = original
            importlib.reload(cc)

        assert result.get("created") is True
        assert any(call and call[0] == "create" for call in calls)


class TestGenuineFailureControls:
    """Green controls: the suppression stays narrow and never hides a bug."""

    def test_product_test_name_still_creates_a_test_failure_item(
        self, monkeypatch
    ):
        calls, fake_run_wl = _recording_run_wl()
        monkeypatch.setattr(cc, "run_wl", fake_run_wl)

        result = cc.check_or_create(
            {
                "test_name": "tests/unit/score.test.ts::scores",
                "stack_trace": "AssertionError: expected 1 to be 2",
                "stdout_excerpt": "AssertionError: expected 1 to be 2",
            }
        )

        assert result.get("created") is True
        assert any(call and call[0] == "create" for call in calls)

    def test_product_frame_wins_over_a_stall_signature(self, monkeypatch):
        """A genuine product frame keeps the failure a ``test_failure``."""
        calls, fake_run_wl = _recording_run_wl()
        monkeypatch.setattr(cc, "run_wl", fake_run_wl)

        tail = BIRPC_STALL_TAIL + " ❯ tests/unit/score.test.ts:14:20\n"
        result = cc.check_or_create(
            {
                "test_name": "tests/unit/score.test.ts::scores",
                "stack_trace": tail,
                "stdout_excerpt": tail,
            }
        )

        assert result.get("created") is True
        assert any(call and call[0] == "create" for call in calls)
