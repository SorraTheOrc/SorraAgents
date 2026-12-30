#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MY52YONL004PZ6K
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""Scope-evidence guard: quoted audit run IDs are NOT absent commit SHAs
(SA-0MY136N8A008ZRZJ AC6-AC9).

After the sibling-held fix, re-auditing ContextHub item
``WL-0MXRJ5W81008PHXE`` was refused by the same guard's absent-sha channel:
the item's own comment (written 2026-12-26T11:52Z) quoted two 32-hex audit
execution run IDs::

    ... run ids c69b5f5282f04edd8e095131a95d0400 and
    ce540b747df5496ca0cd3684136c7916, zero pi calls) ...

``_COMMIT_SHA_RE`` (7-40 hex) matches them and ``_is_commit_sha_reference``
accepted them as plausible commit citations (hex letters, space-delimited),
so ``ctx.integration_absent_shas`` was non-empty and the audit aborted with
a wrong-repository ``Audit scope error``.

These tests pin:

- AC6: run-ID tokens (a ``run ids <hex> and <hex>`` prose list, or a
  ``run_id=<hex>`` marker) are not plausible commit-sha references, so the
  guard does not abort;
- AC7: a genuine absent 40-hex commit-sha citation still aborts (fail
  closed), and the existing SA-0MXYX5J1B000YE9E cases stay green;
- AC9: the abort message does not suggest ``--code-root`` when an explicit
  code root was already supplied (and still suggests it when none was).

All tests run offline against the real temp-repo fixture pair.
"""  # noqa: EXE001
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.test_audit_report_audit_scope import (
    _IN_REPO_KEY_FILE_DESCRIPTION,
    _run_scope_probe,
    _run_scope_probe_on_pair,
)
from audit.tests.test_audit_runner_launch_context import (
    _make_cross_repo_pair,
)

#: The two 32-hex audit execution run IDs quoted in WL-0MXRJ5W81008PHXE's
#: question comment (run ids of failed audit attempts, not git objects).
_RUN_ID_1 = "c69b5f5282f04edd8e095131a95d0400"
_RUN_ID_2 = "ce540b747df5496ca0cd3684136c7916"

#: Comment quoting a run-id list in prose (the ContextHub shape).
_RUN_IDS_COMMENT = (
    "question: audit blocked — the runner (once without and once with "
    f"--code-root /x/ContextHub; run ids {_RUN_ID_1} and {_RUN_ID_2}, "
    "zero pi calls) aborted with Audit scope error."
)

#: Comment quoting the AUDIT_RELIABILITY_SUMMARY ``run_id=<hex>`` marker.
_RUN_ID_MARKER_COMMENT = (
    "AUDIT_RELIABILITY_SUMMARY calls=0 parse_ok=0 "
    "elapsed_seconds=7.31 run_id=59b4dc3ab06b44e1b5166e5dac0194ab"
)

#: A plausible full-length (40-hex) commit sha that exists in no fixture repo
#: — the genuine absent-commit-reference shape that must keep aborting.
_ABSENT_COMMIT_SHA = "deadbeef" * 5

#: A comment citing that absent commit sha as a standalone citation.
_ABSENT_SHA_COMMENT = f"Delivered in commit {_ABSENT_COMMIT_SHA}."


class TestRunIdTokensAreNotCommitReferences:
    """AC6: audit run-ID hex tokens are execution identifiers, not commit
    citations — neither classifier-positive nor guard-triggering."""

    def test_classifier_rejects_run_id_tokens_and_keeps_commit_citations(self):
        """AC6 unit: ``_is_commit_sha_reference`` rejects a token in a
        ``run ids X and Y`` prose list and a ``run_id=X`` marker, while a
        genuine standalone commit-sha citation remains plausible."""
        list_text = f"(run ids {_RUN_ID_1} and {_RUN_ID_2}, zero pi calls)"
        for token in (_RUN_ID_1, _RUN_ID_2):
            index = list_text.index(token)
            assert not audit_runner._is_commit_sha_reference(
                token, list_text, index, index + len(token),
            ), f"run-id list member {token} must not be a commit citation"

        marker_text = f"AUDIT run_id={_RUN_ID_1} calls=0"
        index = marker_text.index(_RUN_ID_1)
        assert not audit_runner._is_commit_sha_reference(
            _RUN_ID_1, marker_text, index, index + len(_RUN_ID_1),
        ), "a run_id=<hex> marker value must not be a commit citation"

        citation_text = f"Delivered in commit {_ABSENT_COMMIT_SHA}."
        index = citation_text.index(_ABSENT_COMMIT_SHA)
        assert audit_runner._is_commit_sha_reference(
            _ABSENT_COMMIT_SHA, citation_text, index,
            index + len(_ABSENT_COMMIT_SHA),
        ), "a standalone commit-sha citation must remain plausible"

    def test_quoted_run_ids_comment_does_not_abort(self, tmp_path, capsys):
        """AC6 end-to-end (the ContextHub shape): an in-repo item whose
        comment quotes a run-id list audits normally."""
        rc, pi_calls, persisted, _repo_a, _repo_b = _run_scope_probe(
            tmp_path,
            description=_IN_REPO_KEY_FILE_DESCRIPTION,
            comments=[{"comment": _RUN_IDS_COMMENT}],
        )
        err = capsys.readouterr().err

        assert rc == 0, (
            "a quoted audit run-id list must not abort the audit as a "
            f"wrong repository: {err}"
        )
        assert "Audit scope error" not in err, err
        assert pi_calls > 0, "the audit must proceed to Phase 1"
        assert persisted, "the audit must persist a report"

    def test_run_id_marker_comment_does_not_abort(self, tmp_path, capsys):
        """AC6 end-to-end: a quoted AUDIT_RELIABILITY_SUMMARY line carrying
        ``run_id=<32hex>`` must not abort the audit."""
        rc, pi_calls, persisted, _repo_a, _repo_b = _run_scope_probe(
            tmp_path,
            description=_IN_REPO_KEY_FILE_DESCRIPTION,
            comments=[{"comment": _RUN_ID_MARKER_COMMENT}],
        )
        err = capsys.readouterr().err

        assert rc == 0, (
            "a run_id=<hex> marker in a comment must not abort the audit: "
            f"{err}"
        )
        assert "Audit scope error" not in err, err
        assert pi_calls > 0
        assert persisted


class TestGenuineAbsentCommitShaStillAborts:
    """AC7: narrowing the run-ID class must not weaken the absent-sha guard
    for genuine commit references."""

    def test_absent_commit_sha_citation_still_aborts(self, tmp_path, capsys):
        """A standalone absent 40-hex commit-sha citation still fails closed
        before Phase 1, naming the sha."""
        rc, pi_calls, persisted, _repo_a, _repo_b = _run_scope_probe(
            tmp_path,
            description=_IN_REPO_KEY_FILE_DESCRIPTION,
            comments=[{"comment": _ABSENT_SHA_COMMENT}],
        )
        err = capsys.readouterr().err

        assert rc == 1, err
        assert "Audit scope error" in err, err
        assert _ABSENT_COMMIT_SHA in err, err
        assert pi_calls == 0, "the guard must abort before any pi call"
        assert persisted == []


class TestAbortRemedyWithExplicitCodeRoot:
    """AC9: the absent-sha abort remedy must not suggest ``--code-root``
    when the run already has an explicit code root."""

    def test_explicit_code_root_is_not_suggested_again(self, tmp_path, capsys):
        """AC9: with ``--code-root`` naming the audited root, the abort
        message must not tell the operator to re-run with ``--code-root``."""
        worklog_a, repo_a, repo_b = _make_cross_repo_pair(tmp_path)
        rc, pi_calls, persisted = _run_scope_probe_on_pair(
            worklog_a, repo_a, repo_b,
            description=_IN_REPO_KEY_FILE_DESCRIPTION,
            comments=[{"comment": _ABSENT_SHA_COMMENT}],
            code_root=str(repo_a),
        )
        err = capsys.readouterr().err

        assert rc == 1, err
        assert "Audit scope error" in err, err
        assert _ABSENT_COMMIT_SHA in err, err
        assert "--code-root" not in err, (
            "the abort message must not suggest --code-root when one was "
            f"already supplied: {err}"
        )
        assert pi_calls == 0
        assert persisted == []

    def test_without_code_root_the_suggestion_remains(self, tmp_path, capsys):
        """AC9 control: without an explicit code root the abort message
        still suggests ``--code-root`` as the remedy."""
        rc, _pi_calls, _persisted, _repo_a, _repo_b = _run_scope_probe(
            tmp_path,
            description=_IN_REPO_KEY_FILE_DESCRIPTION,
            comments=[{"comment": _ABSENT_SHA_COMMENT}],
        )
        err = capsys.readouterr().err

        assert rc == 1, err
        assert "Audit scope error" in err, err
        assert "--code-root" in err, (
            f"without an explicit code root the remedy must suggest it: {err}"
        )