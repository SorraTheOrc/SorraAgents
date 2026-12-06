"""Triage helper: infrastructure-verdict suppression.

SA-0MWQZGZ83001RSO6: a suite failure that is an artefact of an isolated
audit worktree (a dependency the populated checkout resolves is missing from
the worktree) must never mint or enhance a critical ``test-failure`` item. The
suppression mirrors the phantom contract (WL-0MVSPZ1FH000RWET): it fires only
on an explicit runner signal, never on inferred similarity.
"""

from __future__ import annotations

import json

import triage.scripts.check_or_create as cc
from shared.test_infra import INFRA_NOTICE_CODE


class TestDetectInfrastructure:
    def test_explicit_flag_is_suppressed(self):
        verdict = cc.detect_infrastructure({"infrastructure": True})
        assert verdict is not None
        assert verdict["notice_code"] == INFRA_NOTICE_CODE

    def test_notice_code_is_suppressed(self):
        verdict = cc.detect_infrastructure({"notice_code": INFRA_NOTICE_CODE})
        assert verdict is not None
        assert verdict["notice_code"] == INFRA_NOTICE_CODE

    def test_missing_dependency_field_is_suppressed(self):
        verdict = cc.detect_infrastructure({"missing_dependency_in_worktree": True})
        assert verdict is not None
        assert verdict["notice_code"] == INFRA_NOTICE_CODE

    def test_plain_payload_is_not_suppressed(self):
        assert cc.detect_infrastructure({"test_name": "t"}) is None

    def test_foreign_notice_code_is_not_suppressed(self):
        assert cc.detect_infrastructure(
            {"notice_code": "state_changed_during_run"}
        ) is None


class TestCheckOrCreateInfrastructureSuppression:
    def test_infrastructure_payload_never_touches_wl(self, monkeypatch):
        """Suppression runs before any lookup/creation — zero ``wl`` calls."""
        calls: list[list[str]] = []

        def fake_run_wl(args):
            calls.append(list(args))
            return json.dumps({"success": True, "workItems": []})

        monkeypatch.setattr(cc, "run_wl", fake_run_wl)

        result = cc.check_or_create({
            "test_name": "tests/test_x.py::test_rebuild",
            "stdout_excerpt": "Cannot find package 'x' imported from /wt/x.js",
            "infrastructure": True,
            "notice_code": INFRA_NOTICE_CODE,
        })

        assert result["suppressed"] is True
        assert result["created"] is False
        assert result["issueId"] is None
        assert result["notice_code"] == INFRA_NOTICE_CODE
        assert calls == [], "an infrastructure verdict must not mutate the worklog"

    def test_notice_code_only_payload_never_touches_wl(self, monkeypatch):
        calls: list[list[str]] = []
        monkeypatch.setattr(
            cc, "run_wl", lambda args: calls.append(list(args)) or "{}"
        )

        result = cc.check_or_create({
            "test_name": "t",
            "notice_code": INFRA_NOTICE_CODE,
        })

        assert result["suppressed"] is True
        assert calls == []
