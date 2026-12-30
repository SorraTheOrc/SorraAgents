"""Producer-review freshness signal over new implementation work.

SA-0MY1K57NU003F1X3 — a producer review of an item is not preserved forever
when its title/description stay unchanged: remediation commits landed after
the review must re-arm ``needsProducerReview`` (or be reported as needing
review by the ship preflight), while benign bookkeeping comments and
lifecycle flips must not.

The content fingerprint stays item-data-only and zero-git
(SA-0MVIDI8E00063OOP); a separate implementation-evidence fingerprint covers
the item's attributable commits, the paths they touch and its Key Files.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner

_ITEM = {
    "id": "TEST-1",
    "title": "Producer review freshness",
    "description": (
        "## Key Files\n\n"
        "- `src/app.py`\n"
        "\n## Acceptance Criteria\n"
        "- AC1: re-arm after new work\n"
    ),
}

_SHA_A = "a" * 40
_SHA_B = "b" * 40
_SHA_C = "c" * 40


def _runner(*, commits=(), changed_paths=None, resolvable=None,
            fail_log=False):
    """Fake runner for the evidence-fingerprint computation."""
    changed_paths = changed_paths or {}
    resolvable = resolvable or {}

    def _run(cmd):
        joined = " ".join(cmd)
        if cmd[:1] == ["git"]:
            if "--grep=" in joined:
                if fail_log:
                    return SimpleNamespace(
                        returncode=128, stdout="", stderr="git failed",
                    )
                return SimpleNamespace(
                    returncode=0, stdout="\n".join(commits), stderr="",
                )
            if "rev-parse" in joined:
                candidate = cmd[-1].removesuffix("^{commit}")
                if candidate in resolvable:
                    return SimpleNamespace(
                        returncode=0, stdout=resolvable[candidate] + "\n",
                        stderr="",
                    )
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            if "--no-walk" in joined:
                lines = []
                for sha in commits:
                    lines.extend(changed_paths.get(sha, []))
                return SimpleNamespace(
                    returncode=0, stdout="\n".join(lines), stderr="",
                )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return _run


def _evidence(*, commits=(), changed_paths=None, resolvable=None,
              item=None, comments=None):
    return audit_runner._compute_implementation_evidence_fingerprint(
        _runner(
            commits=commits, changed_paths=changed_paths,
            resolvable=resolvable,
        ),
        "TEST-1",
        work_item=dict(item or _ITEM),
        comments=comments,
    )


class TestImplementationEvidenceFingerprint:
    def test_deterministic_for_same_evidence(self):
        first = _evidence(commits=[_SHA_A])
        second = _evidence(commits=[_SHA_A])
        assert first is not None
        assert first == second

    def test_new_commit_changes_the_fingerprint(self):
        before = _evidence(commits=[_SHA_A])
        after = _evidence(commits=[_SHA_A, _SHA_B])
        assert before != after

    def test_comment_only_change_does_not_change_the_fingerprint(self):
        before = _evidence(
            commits=[_SHA_A],
            comments=[{"comment": "Session started"}],
        )
        after = _evidence(
            commits=[_SHA_A],
            comments=[
                {"comment": "Session started"},
                {"comment": "Lifecycle flip recorded"},
            ],
        )
        assert before == after

    def test_comment_recorded_new_commit_changes_the_fingerprint(self):
        before = _evidence(commits=[_SHA_A], resolvable={_SHA_B[:10]: _SHA_B})
        after = _evidence(
            commits=[_SHA_A],
            resolvable={_SHA_B[:10]: _SHA_B},
            comments=[{"comment": f"Work committed: {_SHA_B[:10]}"}],
        )
        assert before != after

    def test_unresolvable_comment_hex_token_is_ignored(self):
        before = _evidence(commits=[_SHA_A])
        after = _evidence(
            commits=[_SHA_A],
            comments=[{"comment": "ref 1234567890 not a commit"}],
        )
        assert before == after

    def test_changed_paths_change_the_fingerprint(self):
        before = _evidence(
            commits=[_SHA_A],
            changed_paths={_SHA_A: ["src/app.py"]},
        )
        after = _evidence(
            commits=[_SHA_A],
            changed_paths={_SHA_A: ["src/app.py", "src/other.py"]},
        )
        assert before != after

    def test_key_files_are_included(self):
        other = dict(_ITEM, description="## Key Files\n\n- `src/other.py`\n")
        assert _evidence(commits=[_SHA_A]) != _evidence(
            commits=[_SHA_A], item=other,
        )

    def test_git_failure_returns_none(self):
        """Ambiguous git state fails safe (caller then flags the item)."""
        assert _evidence(commits=[_SHA_A]) is not None
        result = audit_runner._compute_implementation_evidence_fingerprint(
            _runner(commits=[_SHA_A], fail_log=True),
            "TEST-1", work_item=dict(_ITEM),
        )
        assert result is None

    def test_unavailable_work_item_returns_none(self):
        def _wl_failure(cmd):
            return SimpleNamespace(
                returncode=1, stdout="", stderr="wl failed",
            )
        assert audit_runner._compute_implementation_evidence_fingerprint(
            _wl_failure, "TEST-1",
        ) is None


class TestEvidenceFingerprintReportLine:
    def test_extract_round_trips_versioned_line(self):
        line = (
            f"{audit_runner.AUDIT_EVIDENCE_FINGERPRINT_PREFIX}{'d' * 64}"
        )
        assert audit_runner._extract_evidence_fingerprint(
            f"Ready to close: Yes\n\n{line}\n"
        ) == (1, "d" * 64)

    def test_extract_ignores_absent_or_unversioned_line(self):
        assert audit_runner._extract_evidence_fingerprint(
            "Ready to close: Yes\n"
        ) is None
        assert audit_runner._extract_evidence_fingerprint(
            "Implementation evidence fingerprint: " + "d" * 64
        ) is None

    def test_assemble_issue_report_embeds_the_line(self):
        report = audit_runner._assemble_issue_report(
            dict(_ITEM),
            [{"text": "AC1", "verdict": "met", "evidence": "ok"}],
            [],
            content_fingerprint="c" * 64,
            evidence_fingerprint="e" * 64,
        )
        assert (
            f"{audit_runner.AUDIT_EVIDENCE_FINGERPRINT_PREFIX}{'e' * 64}"
            in report
        )

    def test_summarise_prior_audit_reads_evidence_fingerprint(self):
        report = (
            "Ready to close: Yes\n\n"
            f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}{'c' * 64}\n\n"
            f"{audit_runner.AUDIT_EVIDENCE_FINGERPRINT_PREFIX}{'e' * 64}\n"
        )
        summary = audit_runner._summarise_prior_audit({
            "readyToClose": True,
            "rawOutput": report,
        })
        assert summary["fingerprint"] == "c" * 64
        assert summary["evidence_fingerprint"] == "e" * 64
        assert summary["evidence_fingerprint_schema"] == 1

    def test_legacy_report_has_no_evidence_fingerprint(self):
        summary = audit_runner._summarise_prior_audit({
            "readyToClose": True,
            "rawOutput": (
                "Ready to close: Yes\n\n"
                f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}{'c' * 64}\n"
            ),
        })
        assert summary["evidence_fingerprint"] is None


class TestProducerReviewPreservedWithEvidence:
    def _prior(self, **overrides):
        prior = {
            "readyToClose": True,
            "fingerprint": "fp",
            "currentFingerprint": "fp",
            "evidence_fingerprint": "ev",
            "currentEvidenceFingerprint": "ev",
        }
        prior.update(overrides)
        return prior

    def test_matching_content_and_evidence_is_preserved(self):
        assert audit_runner._producer_review_preserved(
            {"needsProducerReview": False}, self._prior(),
        ) is True

    def test_changed_implementation_evidence_is_not_preserved(self):
        assert audit_runner._producer_review_preserved(
            {"needsProducerReview": False},
            self._prior(evidence_fingerprint="old"),
        ) is False

    def test_missing_stored_evidence_fails_safe(self):
        prior = self._prior()
        del prior["evidence_fingerprint"]
        assert audit_runner._producer_review_preserved(
            {"needsProducerReview": False}, prior,
        ) is False

    def test_missing_current_evidence_fails_safe(self):
        prior = self._prior()
        del prior["currentEvidenceFingerprint"]
        assert audit_runner._producer_review_preserved(
            {"needsProducerReview": False}, prior,
        ) is False

    def test_decision_reason_names_implementation_work_change(self):
        ctx = audit_runner._AuditContext(
            issue_id="TEST-1", persist=False, timeout=None,
            parent_timeout=None, pi_bin="pi", model=None,
            model_source="local", runner=_runner(),
            json_mode=False, debug_log=None, force=True,
            worklog_dir=None, batch_phase2=False, green_run=None,
            audit_children=False, max_child_audits=None, run_tests=False,
        )
        ctx.wi = dict(_ITEM)
        ctx.prior_audit = self._prior(evidence_fingerprint="old")
        decision = audit_runner._resolve_producer_review_decision(ctx, "yes")
        assert decision["action"] == audit_runner.PRODUCER_REVIEW_REQUIRED
        assert "implementation work changed" in decision["reason"]
