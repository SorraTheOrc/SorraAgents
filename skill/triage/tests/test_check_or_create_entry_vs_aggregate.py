"""Entry-vs-aggregate triage routing for post-push verification refusals.

Regression coverage for SA-0MX2HBO4E009UWGO. A post-push full-suite cache gap
was filed as a critical ``[test-failure]`` **blocking child** of the
implementing feature item (observed on Phonon as ``PH-0MX2AVP130013SJV``):

* the ``[gate-artefact]`` / ``[test-failure]`` decision is made from the
  verification's **entries** (any ``red`` entry ⇒ critical test-failure),
  never from the aggregate verdict alone;
* a cache gap carries agent-satisfiable acceptance criteria and never a
  "the test passes" criterion naming a test that does not exist;
* a gate/cache artefact is attached ``discovered-from`` the reporting item —
  never as a blocking child, so ``phase_parent`` never surfaces it as an epic
  grandchild;
* a genuine red regression still files a critical ``test-failure`` item that
  blocks the reporting item.
"""

from __future__ import annotations

import json

import triage.scripts.check_or_create as cc

#: The signature the post-push verification helper names a cache-miss refusal.
GATE_SIGNATURE = (
    "post-push full-suite verification: no valid full-suite cache entry"
)

#: Exact evidence values from the observed incident item (Phonon
#: PH-0MX2AVP130013SJV).
OBSERVED_EXCERPT = "No valid full-suite cache entry for: npm --silent test"
OBSERVED_COMMIT = "034b245"


def _recording_run_wl(candidates=(), *, created_id="SA-NEW"):
    """Build a ``run_wl`` fake recording ``list``/``create``/``dep``/``comment``."""
    calls = {"list": [], "comment": [], "create": [], "dep": [], "update": []}

    def fake_run_wl(args):
        if not args:
            return None
        if args[0] == "list":
            calls["list"].append(list(args))
            return json.dumps(
                {"success": True, "count": len(candidates), "workItems": list(candidates)}
            )
        if args[0] == "comment":
            calls["comment"].append(list(args))
            return "{}"
        if args[0] == "create":
            calls["create"].append(list(args))
            return json.dumps({"id": created_id})
        if args[0] == "dep":
            calls["dep"].append(list(args))
            return "{}"
        if args[0] == "update":
            calls["update"].append(list(args))
            return "{}"
        return None

    return calls, fake_run_wl


def _arg(args: list[str], flag: str) -> str | None:
    return args[args.index(flag) + 1] if flag in args else None


def _without_worklog_target(args: list[str]) -> list[str]:
    """Strip the ownership target ``--worklog-dir <path>`` flag pair."""
    out: list[str] = []
    skip = False
    for token in args:
        if skip:
            skip = False
            continue
        if token == "--worklog-dir":
            skip = True
            continue
        out.append(token)
    return out


# ---------------------------------------------------------------------------
# AC1 — the observed payload files a [gate-artefact], not a [test-failure]
# ---------------------------------------------------------------------------


def test_observed_cache_gap_payload_files_gate_artefact(monkeypatch):
    """The exact observed incident payload yields title/tags/priority per AC1."""
    calls, fake_run_wl = _recording_run_wl()
    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {
            "test_name": GATE_SIGNATURE,
            "stdout_excerpt": OBSERVED_EXCERPT,
            "stack_trace": "",
            "commit_hash": OBSERVED_COMMIT,
            "category": "gate_artefact",
        }
    )

    assert result["created"] is True
    create_args = calls["create"][0]
    assert _arg(create_args, "--title") == f"[gate-artefact] {GATE_SIGNATURE}"
    assert _arg(create_args, "--tags") == "gate-artefact"
    assert _arg(create_args, "--priority") == "high"
    body = _arg(create_args, "--description")
    assert OBSERVED_EXCERPT in body
    assert OBSERVED_COMMIT in body
    # AC2: no acceptance criterion names a nonexistent test.
    assert f"The test `{GATE_SIGNATURE}` passes" not in body
    assert "run_tests.py --scope full" in body


# ---------------------------------------------------------------------------
# AC2 — mixed verification: signature is the red entry, gap is evidence only
# ---------------------------------------------------------------------------


def test_mixed_signature_names_red_entry_and_gap_is_supporting_evidence(monkeypatch):
    """A red signature stays the title/signature; the cache gap is evidence only."""
    calls, fake_run_wl = _recording_run_wl()
    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    red_test = "tests/test_demo.py::test_boom"
    gap_line = (
        "No valid full-suite cache entry for: npm --silent test"
    )
    result = cc.check_or_create(
        {
            "test_name": red_test,
            "stdout_excerpt": f"$ npm --silent test\nFAILED {red_test} - AssertionError",
            "stack_trace": "",
            "commit_hash": OBSERVED_COMMIT,
            "category": "test_failure",
            "supporting_evidence": [gap_line],
        }
    )

    assert result["created"] is True
    create_args = calls["create"][0]
    title = _arg(create_args, "--title")
    body = _arg(create_args, "--description")
    # The signature and title name the red entry, never the cache gap.
    assert title == f"[test-failure] {red_test} — failing test"
    assert "no valid full-suite cache entry" not in title.lower()
    signature_section = body.split("## Failure Signature", 1)[1].split("##", 1)[0]
    assert red_test in signature_section
    assert "cache entry" not in signature_section
    # The cache gap is recorded as supporting evidence only.
    assert "## Supporting Evidence" in body
    supporting = body.split("## Supporting Evidence", 1)[1]
    assert gap_line in supporting


# ---------------------------------------------------------------------------
# AC3 — attached discovered-from, never a blocking child of the feature item
# ---------------------------------------------------------------------------


def test_gate_artefact_attaches_discovered_from_not_blocking_parent(monkeypatch):
    """A gate artefact is linked discovered-from, never via --parent/dep add."""
    calls, fake_run_wl = _recording_run_wl()
    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {
            "test_name": GATE_SIGNATURE,
            "stdout_excerpt": OBSERVED_EXCERPT,
            "commit_hash": OBSERVED_COMMIT,
            "category": "gate_artefact",
            "discovered_from_work_item_id": "SA-FEATURE",
        }
    )

    assert result["created"] is True
    create_args = calls["create"][0]
    # Not a child of the implementing feature item.
    assert "--parent" not in create_args
    # Relationship direction: the new item was discovered-from the reporter.
    body = _arg(create_args, "--description")
    assert "discovered-from: SA-FEATURE" in body
    assert calls["dep"] == []


def test_gate_artefact_never_parents_even_if_parent_work_item_id_supplied(monkeypatch):
    """Defence: a gate artefact converts a supplied parent into discovered-from."""
    calls, fake_run_wl = _recording_run_wl()
    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {
            "test_name": GATE_SIGNATURE,
            "stdout_excerpt": OBSERVED_EXCERPT,
            "commit_hash": OBSERVED_COMMIT,
            "category": "gate_artefact",
            "parent_work_item_id": "SA-FEATURE",
        }
    )

    assert result["created"] is True
    create_args = calls["create"][0]
    assert "--parent" not in create_args
    body = _arg(create_args, "--description")
    assert "discovered-from: SA-FEATURE" in body
    assert calls["dep"] == []


# ---------------------------------------------------------------------------
# AC4 — a genuine red regression still blocks the implementing item
# ---------------------------------------------------------------------------


def test_red_regression_still_creates_a_blocking_child(monkeypatch):
    """A red test-failure keeps the critical blocking-child attachment."""
    calls, fake_run_wl = _recording_run_wl()
    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {
            "test_name": "tests/test_demo.py::test_boom",
            "stdout_excerpt": "FAILED tests/test_demo.py::test_boom",
            "commit_hash": OBSERVED_COMMIT,
            "category": "test_failure",
            "parent_work_item_id": "SA-FEATURE",
        }
    )

    assert result["created"] is True
    create_args = calls["create"][0]
    assert _arg(create_args, "--parent") == "SA-FEATURE"
    assert _arg(create_args, "--priority") == "critical"
    assert "test-failure" in _arg(create_args, "--tags")


def test_red_regression_match_still_adds_blocking_dependency(monkeypatch):
    """Enhancing an existing red item still makes it block the reporting item."""
    existing = {
        "id": "SA-RED-EXISTING",
        "title": "[test-failure] tests/test_demo.py::test_boom — failing test",
        "description": "## Failure Signature\n\n- Test name: tests/test_demo.py::test_boom\n",
        "status": "open",
        "priority": "critical",
        "updatedAt": "2026-11-20T09:00:00Z",
    }
    calls, fake_run_wl = _recording_run_wl([existing])
    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {
            "test_name": "tests/test_demo.py::test_boom",
            "stdout_excerpt": "FAILED tests/test_demo.py::test_boom",
            "category": "test_failure",
            "parent_work_item_id": "SA-FEATURE",
        }
    )

    assert result["created"] is False
    assert result["matchedId"] == "SA-RED-EXISTING"
    dep_edges = [c for c in calls["dep"] if c[:2] == ["dep", "add"]]
    assert [_without_worklog_target(edge) for edge in dep_edges] == [
        ["dep", "add", "SA-FEATURE", "SA-RED-EXISTING", "--json"]
    ]
