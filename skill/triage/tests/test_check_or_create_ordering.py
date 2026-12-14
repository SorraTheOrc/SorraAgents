"""Triage helper: evidence comments precede the matched-item stage advance.

Regression coverage for SA-0MXN5YIFL000KFNW. ``check_or_create`` used to advance
a matched issue's stage to ``intake_complete`` *before* appending the evidence
comment and adding the dependency edge, so a stage advance could land without
the evidence it claims to capture. The matched-issue flow must order its
``wl`` mutations:

1. evidence comment (``wl comment add``)
2. dependency edge (``wl dep add``), when a parent is supplied
3. stage advance (``wl update --stage intake_complete``) **last**

These tests record every ``wl`` call in order and pin that contract. They fail
if the stage advance moves before the evidence comment, or if any mutation
follows the advance.
"""

from __future__ import annotations

import json

import triage.scripts.check_or_create as cc


def _candidate(test_name: str, *, stage: str = "idea") -> dict:
    """An existing, incomplete triage issue that matches *test_name*."""
    return {
        "id": "SA-MATCHED",
        "title": f"[test-failure] {test_name} — failing test",
        "description": f"## Failure Signature\n\n- Test name: {test_name}\n",
        "status": "open",
        "priority": "critical",
        "stage": stage,
        "updatedAt": "2026-12-14T09:00:00Z",
    }


def _recording_run_wl(candidates):
    """Record every ``wl`` invocation in order and serve match candidates."""
    calls: list[list[str]] = []

    def fake_run_wl(args):
        calls.append(list(args))
        if args and args[0] == "list":
            return json.dumps(
                {"success": True, "count": len(candidates), "workItems": candidates}
            )
        if args and args[0] == "create":
            return json.dumps({"id": "SA-NEW"})
        return "{}"

    return calls, fake_run_wl


def _is_list(args: list[str]) -> bool:
    return bool(args) and args[0] == "list"


def _is_comment(args: list[str]) -> bool:
    return args[:2] == ["comment", "add"]


def _is_dep(args: list[str]) -> bool:
    return args[:2] == ["dep", "add"]


def _is_stage_advance(args: list[str]) -> bool:
    return bool(args) and args[0] == "update" and "--stage" in args


def _index_of(calls: list[list[str]], predicate, label: str) -> int:
    for i, args in enumerate(calls):
        if predicate(args):
            return i
    raise AssertionError(f"expected a {label} call, got: {calls!r}")


def _last_mutation_index(calls: list[list[str]]) -> int:
    """Index of the final non-read (non-``list``) call."""
    mutations = [i for i, args in enumerate(calls) if not _is_list(args)]
    assert mutations, f"expected at least one mutation, got: {calls!r}"
    return mutations[-1]


def test_evidence_comment_and_dependency_precede_stage_advance(monkeypatch):
    """AC1/AC2: comment, then dependency edge, then the stage advance last."""
    test_name = "tests/test_x.py::test_y"
    calls, fake_run_wl = _recording_run_wl([_candidate(test_name)])
    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {
            "test_name": test_name,
            "stdout_excerpt": "assert 1 == 2",
            "parent_work_item_id": "SA-PARENT",
        }
    )

    assert result["matchedId"] == "SA-MATCHED"

    comment_i = _index_of(calls, _is_comment, "evidence comment")
    dep_i = _index_of(calls, _is_dep, "dependency edge")
    advance_i = _index_of(calls, _is_stage_advance, "stage advance")

    # AC1: both the evidence comment and the dependency edge precede the advance.
    assert comment_i < advance_i, f"comment must precede advance: {calls!r}"
    assert dep_i < advance_i, f"dependency must precede advance: {calls!r}"
    # Evidence order: comment first, dependency edge second.
    assert comment_i < dep_i, f"comment must precede dependency: {calls!r}"
    # AC2: the stage advance is the last wl mutation, so no comment/estimate
    # (or any other mutation) follows it.
    assert advance_i == _last_mutation_index(calls), (
        f"stage advance must be the last mutation: {calls!r}"
    )


def test_stage_advance_is_last_without_dependency(monkeypatch):
    """AC2: with no parent the advance still follows the evidence comment."""
    test_name = "tests/test_x.py::test_y"
    calls, fake_run_wl = _recording_run_wl([_candidate(test_name)])
    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {"test_name": test_name, "stdout_excerpt": "assert 1 == 2"}
    )

    assert result["matchedId"] == "SA-MATCHED"
    comment_i = _index_of(calls, _is_comment, "evidence comment")
    advance_i = _index_of(calls, _is_stage_advance, "stage advance")
    assert comment_i < advance_i, f"comment must precede advance: {calls!r}"
    assert not any(_is_dep(a) for a in calls), f"no dependency expected: {calls!r}"
    assert advance_i == _last_mutation_index(calls), (
        f"stage advance must be the last mutation: {calls!r}"
    )


def test_no_stage_advance_when_already_past_idea(monkeypatch):
    """A matched item already at intake_complete gets evidence, not a re-advance."""
    test_name = "tests/test_x.py::test_y"
    calls, fake_run_wl = _recording_run_wl(
        [_candidate(test_name, stage="intake_complete")]
    )
    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {"test_name": test_name, "stdout_excerpt": "assert 1 == 2"}
    )

    assert result["matchedId"] == "SA-MATCHED"
    assert any(_is_comment(a) for a in calls)
    assert not any(_is_stage_advance(a) for a in calls)


def test_create_new_issue_path_is_unaffected(monkeypatch):
    """AC4: the create-new-issue path creates only — no comment/advance."""
    calls, fake_run_wl = _recording_run_wl([])
    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {"test_name": "tests/test_new.py::test_new", "stdout_excerpt": "boom"}
    )

    assert result["created"] is True
    assert any(a and a[0] == "create" for a in calls), f"expected create: {calls!r}"
    assert not any(_is_stage_advance(a) for a in calls)
    assert not any(_is_comment(a) for a in calls)
