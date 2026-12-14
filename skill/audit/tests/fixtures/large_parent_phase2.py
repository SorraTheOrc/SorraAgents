"""Reusable offline fixture: the 2026-11-24 large-parent Phase 2 shape.

SA-0MWXYCCMR008H8V8 (C1) — deterministic reproduction of the failing
Phase 2 deep-analysis input so the prompt-size hypothesis can be evaluated
without a live provider:

* a parent with ``CHILD_COUNT`` (14) children, **all** ``completed``/``done``
  and each carrying a persisted-audit marker (``child_audit_ready=True`` +
  ``reused_from``), exactly like the audited parent ``RISE-0MW7V58ZP0058NMI``;
* a ~18 KB parent description (headline + evidence prose + a 50-entry Key
  Files section + the acceptance-criteria list);
* ``AC_COUNT`` (9) parent acceptance criteria;
* the persisted audit report comment (bounded only by production's
  ``_WORK_ITEM_EVIDENCE_MAX_CHARS`` = 12 KB) that production splices into the
  Phase 2 prompt as the WORK ITEM EVIDENCE block.

Everything is generated from constants — no host reads, no clock, no network —
so two builds are byte-identical.

The fixture drives the **production** prompt-construction path
:func:`audit_runner._run_phase2_deep_analysis` through
:func:`capture_parent_phase2_prompt`; no prompt text is assembled or copied
here. ``offline_runner`` pins the git-backed manifest sources (touched files,
changed files, repo index) so the captured prompt never depends on the
checkout the tests happen to run in.

Recorded size
-------------
:func:`build_large_parent_phase2_fixture` records
``recorded_prompt_size`` — the ``{prompt_bytes, prompt_tokens_est}`` measured
from that production prompt (AC5). The token estimate is the contract the
production measurement (C3, SA-0MWXYCEU800148UB) must implement::

    prompt_bytes      = len(prompt.encode("utf-8"))
    prompt_tokens_est = ceil(prompt_bytes / 4)   # ~4 bytes/token

Pass ``record_prompt_size=False`` for callers that only need the work-item
dicts (e.g. diagnosis-contract tests that patch the measurement).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_SKILL_ROOT = Path(__file__).resolve().parents[3]
if str(_SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILL_ROOT))

from audit.scripts import audit_runner

#: Parent id used by the fixture. The ``LGP`` prefix is deliberately not a
#: real worklog prefix, so ``_resolve_owning_project_root`` fails open (None)
#: instead of resolving the host repository.
PARENT_ID = "LGP-0TESTPARENT000"

#: Number of children on the audited parent (the incident had 14).
CHILD_COUNT = 14

#: Number of parent acceptance criteria (the incident had 9).
AC_COUNT = 9

#: Minimum UTF-8 size of the parent description (~18 KB in the incident).
DESCRIPTION_TARGET_BYTES = 18 * 1024

#: Size of the persisted audit report comment. Production bounds the WORK
#: ITEM EVIDENCE block at ``_WORK_ITEM_EVIDENCE_MAX_CHARS`` (12 000 chars);
#: the incident prompt carried the full block.
PERSISTED_AUDIT_REPORT_CHARS = 12_000

#: Bytes-per-token divisor of the ``prompt_tokens_est`` contract (C3).
BYTES_PER_TOKEN_EST = 4

#: Repo index the fixture's file scope manifest is built from. Fixed so the
#: captured prompt is identical on every host.
FIXTURE_REPO_FILES = [
    "AGENTS.md",
    "README.md",
    "docs/dev/audit-skill-reference.md",
    "docs/dev/implement-skill-reference.md",
    "skill/audit/SKILL.md",
    "skill/audit/scripts/audit_runner.py",
    "skill/audit/tests/conftest.py",
    "skill/audit/tests/fixtures/large_parent_phase2.py",
    "skill/audit/tests/test_audit_provider_error_reporting.py",
    "skill/audit/tests/test_audit_runner_phase2.py",
    "skill/audit/tests/test_audit_runner_phase2_prompt_size.py",
    "skill/shared/status_lifecycle.py",
]

#: Key Files listed in the parent description (the manifest source).
KEY_FILES = [
    "skill/audit/scripts/audit_runner.py",
    "skill/audit/tests/test_audit_runner_phase2.py",
    "skill/audit/tests/test_audit_runner_phase2_benchmark.py",
    "skill/audit/tests/test_audit_provider_error_reporting.py",
    "skill/audit/SKILL.md",
    "docs/dev/audit-skill-reference.md",
] + [
    f"skill/audit/scripts/phase2_helper_{n:02d}.py" for n in range(1, 45)
]

#: Acceptance criteria texts (one per ``AC_COUNT`` slot).
AC_TEXTS = [
    (
        "AC1 — Phase 2 deep analysis measures the exact prompt it sends "
        "(bytes and estimated tokens) before launch, including on a failing "
        "provider call."
    ),
    (
        "AC2 — The measured size is retrievable from the call result, the "
        "per-call timing line and the debug-log entry for every deep call."
    ),
    (
        "AC3 — A provider error with no agent_end usage block still reports "
        "the measured prompt size, so the failing prompt size is never lost."
    ),
    (
        "AC4 — The provider-error evidence distinguishes a prompt-size / "
        "context signal from a transient proxy-capacity signal."
    ),
    (
        "AC5 — The remediation text names the recovery action that matches "
        "the diagnosed cause."
    ),
    (
        "AC6 — The bounded retry policy is preserved (one extra attempt, "
        "slot-aware backoff); the change extends it rather than replacing it."
    ),
    (
        "AC7 — Acceptance criteria are never silently truncated by any prompt "
        "size guard; any bound is documented and measured."
    ),
    "AC8 — Verdict semantics and the canonical report format are unchanged.",
    (
        "AC9 — A fixture-based regression test reproduces the large-parent "
        "shape offline and pins the measured prompt size."
    ),
]

#: Deterministic prose repeated to reach ``DESCRIPTION_TARGET_BYTES``.
_PROSE_PARAGRAPH = (
    "The failing run persisted calls=2 parse_ok=1 parse_failed=0 timeouts=0 "
    "provider_errors=1 with every acceptance criterion degraded to partial and "
    "a remediation that blamed proxy capacity only. The parent Phase 1 "
    "input_tokens fell from roughly 27.5k on the failing runs to roughly 8.5k "
    "on the later passing runs, so the failure is prompt-size dependent and "
    "the diagnostic must report the measured size rather than a bare "
    "finish_reason: error. This paragraph is fixture prose; it exists only to "
    "give the parent description its incident-sized (~18 KB) body."
)

#: Header of the persisted audit report comment (render shape of a real
#: ``_assemble_issue_report`` output).
_AUDIT_REPORT_HEADER = (
    "# Audit Report — {parent_id}\n\n"
    "**Verdict: Ready to close: Yes**\n\n"
    "## Acceptance Criteria Status\n\n"
    "| AC | Verdict | Evidence |\n"
    "|---|---|---|\n"
)

#: Repeated note padded into the persisted audit report to fill the block.
_AUDIT_REPORT_NOTE = (
    "Read-only Phase 2 evidence: the acceptance criterion above was verified "
    "against the named implementation file and its test. The audit persisted "
    "this report so a later parent run can reuse the child verdicts without a "
    "duplicate Phase 2 call."
)


def estimate_prompt_tokens(prompt_bytes: int) -> int:
    """The pinned ``prompt_tokens_est`` contract (``ceil(bytes / 4)``)."""
    divisor = BYTES_PER_TOKEN_EST
    return (int(prompt_bytes) + divisor - 1) // divisor


def measure_prompt(prompt: str) -> dict:
    """Measure *prompt* with the contract production must implement (C3)."""
    prompt_bytes = len(prompt.encode("utf-8"))
    return {
        "prompt_bytes": prompt_bytes,
        "prompt_tokens_est": estimate_prompt_tokens(prompt_bytes),
    }


def offline_runner(cmd) -> subprocess.CompletedProcess:
    """Deterministic git stand-in for the Phase 2 file-scope manifest.

    ``git ls-files`` answers the fixed :data:`FIXTURE_REPO_FILES` index so the
    repo-index section is host-independent; every other git command fails, so
    the touched-files / changed-files sources fail open (``None`` / ``[]``)
    exactly as they do for an uncommitted fixture item.
    """
    argv = list(cmd)
    if argv[:2] == ["git", "ls-files"]:
        return subprocess.CompletedProcess(
            argv, 0, "\n".join(FIXTURE_REPO_FILES) + "\n", "",
        )
    return subprocess.CompletedProcess(argv, 1, "", "")


def _build_description() -> str:
    """Build the ~18 KB parent description (prose + Key Files + AC list)."""
    parts = [
        (
            "# Audit Phase 2 deep analysis fails with a provider error on "
            "large parent items\n"
        ),
        "## Headline\n",
        (
            "Phase 2 deep analysis on this large parent terminates with "
            "`Provider finish_reason: error` after roughly 90-110 s while a "
            "smaller prompt succeeds, and the captured prompt size is "
            "unknown.\n"
        ),
        "## Evidence\n",
    ]
    while len("\n".join(parts).encode("utf-8")) < DESCRIPTION_TARGET_BYTES - 3000:
        parts.append(_PROSE_PARAGRAPH + "\n")
    parts.append("## Key Files\n")
    parts.extend(f"- `{path}`" for path in KEY_FILES)
    parts.append("\n## Acceptance Criteria\n")
    parts.extend(f"- {text}" for text in AC_TEXTS)
    return "\n".join(parts)


def _build_persisted_audit_report() -> str:
    """Build the 12 KB persisted audit report comment."""
    rows = "\n".join(
        f"| AC{i} | met | skill/audit/scripts/audit_runner.py:"
        f"{7200 + i * 10} |"
        for i in range(1, AC_COUNT + 1)
    )
    header = _AUDIT_REPORT_HEADER.format(parent_id=PARENT_ID) + rows + "\n\n"
    body = ""
    while len(header) + len(body) < PERSISTED_AUDIT_REPORT_CHARS:
        body += _AUDIT_REPORT_NOTE + "\n\n"
    return (header + body)[:PERSISTED_AUDIT_REPORT_CHARS]


def build_parent_issue() -> dict:
    """The large parent work-item dict (description ~18 KB, Key Files, ACs)."""
    return {
        "id": PARENT_ID,
        "title": (
            "Audit Phase 2 deep analysis: provider error on large parent "
            "items"
        ),
        "status": "in-progress",
        "stage": "plan_complete",
        "priority": "high",
        "issueType": "bug",
        "description": _build_description(),
        "risk": "Medium",
        "effort": "Small",
    }


def build_ac_results() -> list[dict]:
    """The parent's 9 Phase 1 screening results (all ``met``)."""
    return [
        {
            "index": index,
            "text": text,
            "verdict": "met",
            "evidence": (
                f"skill/audit/scripts/audit_runner.py:{7200 + index * 10}"
            ),
        }
        for index, text in enumerate(AC_TEXTS)
    ]


def build_children() -> list[dict]:
    """``CHILD_COUNT`` completed/done children carrying persisted audits."""
    return [
        {
            "id": f"LGP-0TESTCHILD{n:04d}",
            "title": f"Phase 2 child slice {n}",
            "status": "completed",
            "stage": "done",
            "priority": "high",
            "issueType": "task",
            "risk": "Medium",
            "effort": "Medium",
            "reused_from": f"LGP-0TESTCHILD{n:04d}",
            "child_audit_ready": True,
            "description": (
                f"Child slice {n} of the large-parent Phase 2 hardening "
                "scope; its own audit is persisted."
            ),
            "ac_results": [
                {
                    "index": i,
                    "text": f"Child {n} AC{i + 1}",
                    "verdict": "met",
                    "evidence": (
                        f"skill/audit/scripts/audit_runner.py:"
                        f"{8000 + n * 10 + i}"
                    ),
                }
                for i in range(2)
            ],
        }
        for n in range(1, CHILD_COUNT + 1)
    ]


def build_comments() -> list[dict]:
    """The persisted audit report comment spliced into the Phase 2 prompt."""
    return [
        {
            "id": "LGP-C0TESTAUDIT0000001",
            "workItemId": PARENT_ID,
            "author": "audit",
            "createdAt": "2026-11-24T18:24:58.000Z",
            "comment": _build_persisted_audit_report(),
            "references": [],
        }
    ]


def build_large_parent_phase2_fixture(*, record_prompt_size: bool = True) -> dict:
    """Build the fixture dict, optionally recording the measured prompt size.

    Returns ``{"issue", "ac_results", "children", "comments"}`` plus, when
    *record_prompt_size* is set, ``"recorded_prompt_size"`` — the
    ``{prompt_bytes, prompt_tokens_est}`` measured from the production
    Phase 2 prompt (AC5).
    """
    fixture = {
        "issue": build_parent_issue(),
        "ac_results": build_ac_results(),
        "children": build_children(),
        "comments": build_comments(),
    }
    if record_prompt_size:
        fixture["recorded_prompt_size"] = measure_prompt(
            capture_parent_phase2_prompt(fixture)
        )
    return fixture


def capture_parent_phase2_prompt(fixture: dict | None = None) -> str:
    """Return the production parent Phase 2 prompt for *fixture*.

    Calls the real :func:`audit_runner._run_phase2_deep_analysis` with only
    the transport mocked (``_call_pi_and_maybe_log``) — prompt assembly is
    production code, never copied here (AC1). ``offline_runner`` pins the
    git-backed manifest sources so the prompt is host-independent.
    """
    from unittest import mock

    if fixture is None:
        fixture = build_large_parent_phase2_fixture(record_prompt_size=False)

    captured: dict[str, str] = {}

    def _capture(issue_id, context, prompt, **_kwargs):
        captured["prompt"] = prompt
        return {"extracted_text": "[]"}

    with mock.patch.object(
        audit_runner, "_call_pi_and_maybe_log", side_effect=_capture,
    ):
        audit_runner._run_phase2_deep_analysis(
            fixture["issue"],
            fixture["ac_results"],
            fixture["children"],
            "test-model",
            runner=offline_runner,
            comments=fixture["comments"],
        )

    if "prompt" not in captured:
        raise AssertionError(
            "production Phase 2 prompt construction produced no parent call"
        )
    return captured["prompt"]
