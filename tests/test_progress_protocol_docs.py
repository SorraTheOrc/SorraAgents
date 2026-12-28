"""Docs contract tests for the job-progress protocol documentation
(SA-0MXN54H2F00434PI).

The progress protocol (``skill/shared/job_progress.py``), the session watcher
linkage in ``skill/shared/wait_for_job.py`` and the ``job-status-updates`` Pi
extension were delivered by sibling items, but the *documentation* that makes
the feature discoverable lagged behind: the shared background-job etiquette
guide — the canonical doc every skill points at before it launches a long job —
said nothing about publishing progress or about the automatic 15-minute
in-session update.

These tests pin the observable documentation deliverables:

* the etiquette guide documents the protocol (record shape, CLI usage, where
  records live, TTL cleanup) and the automatic update, including how to opt a
  job in (AC1);
* the extension README documents configuration (interval, fallback behaviour,
  model-summary opt-in), the injection channel and the non-interruption
  guarantee (AC2);
* ``wait_for_job.py``'s module docstring and ``--help`` mention the watcher
  linkage and progress reporting (AC3);
* links in the edited docs resolve and the prose is UK English (AC5).

The assertions are deliberately about *content a reader needs*, not about
verbatim phrasing, so the docs can be reworded without breaking them.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

ETIQUETTE_DOC = REPO_ROOT / "skill" / "shared" / "background-job-etiquette.md"
EXTENSION_README = REPO_ROOT / "pi-client" / "job-status-updates" / "README.md"
WAIT_HELPER = REPO_ROOT / "skill" / "shared" / "wait_for_job.py"
PROTOCOL_MODULE = REPO_ROOT / "skill" / "shared" / "job_progress.py"

_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")

#: American spellings that must not appear in the docs written for this item.
_US_SPELLINGS = (
    "behavior",
    "color",
    "organize",
    "recognize",
    "analyze",
    "center",
    "fiber",
)


def _text(path: Path) -> str:
    assert path.exists(), f"missing documentation file: {path}"
    return path.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    """Return the body of *heading* up to the next same-or-higher level heading."""
    match = re.search(
        rf"(?m)^(#{{2,6}})[^\n]*{re.escape(heading)}[^\n]*$", text
    )
    assert match, f"no heading matching {heading!r} in the document"
    level = len(match.group(1))
    rest = text[match.end():]
    following = re.search(rf"(?m)^#{{1,{level}}} ", rest)
    return rest[: following.start()] if following else rest


class TestEtiquetteDocumentsProgressProtocol:
    """AC1 — the shared etiquette guide documents the protocol and updates."""

    def test_has_a_progress_protocol_section(self):
        body = _section(_text(ETIQUETTE_DOC), "Progress protocol")
        assert body.strip(), "the Progress protocol section is empty"

    def test_names_the_protocol_module_and_helper(self):
        text = _text(ETIQUETTE_DOC)
        assert "job_progress.py" in text
        assert PROTOCOL_MODULE.exists(), "the documented module must exist"

    def test_documents_the_record_shape(self):
        body = _section(_text(ETIQUETTE_DOC), "Progress protocol")
        for field in (
            "job_id",
            "session_id",
            "message",
            "status",
            "steps",
            "eta_seconds",
            "eta_source",
        ):
            assert field in body, f"record shape omits {field!r}"
        # Step statuses and ETA provenance are the two vocabularies a
        # publisher must get right, so both must be spelled out.
        assert "pending" in body and "running" in body
        assert "done" in body and "failed" in body
        assert "extrapolated" in body

    def test_documents_cli_usage(self):
        body = _section(_text(ETIQUETTE_DOC), "Progress protocol")
        assert "job_progress.py" in body
        for subcommand in ("set", "step", "complete", "show"):
            assert subcommand in body, f"CLI docs omit the {subcommand!r} subcommand"
        assert "--job-id" in body and "--session-id" in body

    def test_documents_where_records_live_and_the_store_override(self):
        body = _section(_text(ETIQUETTE_DOC), "Progress protocol")
        assert ".worklog/tmp/job-progress" in body, "store location not documented"
        assert "WORKLOG_JOB_PROGRESS_DIR" in body, "store override not documented"

    def test_documents_ttl_cleanup(self):
        body = _section(_text(ETIQUETTE_DOC), "Progress protocol")
        assert "cleanup_stale" in body, "TTL cleanup not documented"
        # Watcher records are exempt from TTL cleanup — a reader who ages one
        # out mid-wait silently stops in-session updates, so say so.
        assert "watcher" in body.lower()

    def test_documents_the_automatic_in_session_update(self):
        text = _text(ETIQUETTE_DOC)
        assert "15 minutes" in text or "15-minute" in text, (
            "the automatic update cadence is not documented"
        )
        assert "job-status-updates" in text, "the extension is not named"

    def test_documents_how_to_opt_a_job_in(self):
        body = _section(_text(ETIQUETTE_DOC), "Progress protocol")
        # The waiter links on PI_SESSION_ID; instrumented jobs additionally
        # need WORKLOG_JOB_ID (job_progress.linkage_from_env).
        assert "PI_SESSION_ID" in body
        assert "WORKLOG_JOB_ID" in body
        assert "--job-id" in body

    def test_points_at_the_extension_readme(self):
        text = _text(ETIQUETTE_DOC)
        assert "job-status-updates/README.md" in text


class TestExtensionReadmeDocumentsTheFeature:
    """AC2 — the extension README covers config, channel and guarantees."""

    def test_documents_interval_configuration(self):
        text = _text(EXTENSION_README)
        assert "PI_JOB_STATUS_INTERVAL_SECONDS" in text
        assert "900" in text, "the 15-minute default is not stated"

    def test_documents_fallback_behaviour(self):
        text = _text(EXTENSION_README)
        assert "fallback" in text.lower()
        # The fallback is a deterministic log/state summary, not a model call.
        assert "deterministic" in text.lower()

    def test_documents_model_summary_opt_in(self):
        text = _text(EXTENSION_README)
        assert "PI_JOB_STATUS_MODEL_SUMMARY" in text

    def test_documents_the_injection_channel(self):
        text = _text(EXTENSION_README)
        assert "sendUserMessage" in text
        for channel in ("setWidget", "notify", "appendEntry"):
            assert channel in text, f"injection channel {channel!r} not documented"

    def test_states_the_non_interruption_guarantee(self):
        text = _text(EXTENSION_README).lower()
        assert "never" in text
        assert "interrupt" in text or "restart" in text or "steer" in text

    def test_has_a_progress_protocol_section(self):
        body = _section(_text(EXTENSION_README), "Progress protocol")
        assert "job_progress.py" in body


class TestWaitHelperDocumentsTheLinkage:
    """AC3 — wait_for_job.py's docstring and --help mention the linkage."""

    def test_module_docstring_mentions_watcher_and_progress(self):
        source = WAIT_HELPER.read_text(encoding="utf-8")
        docstring = re.search(r'^"""(.*?)"""', source, re.DOTALL | re.MULTILINE)
        assert docstring, "wait_for_job.py has no module docstring"
        body = docstring.group(1).lower()
        assert "watcher" in body
        assert "progress" in body
        assert "pi_session_id" in body

    def test_help_output_mentions_the_linkage(self):
        result = subprocess.run(
            [sys.executable, str(WAIT_HELPER), "--help"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        out = result.stdout.lower()
        assert "watcher" in out, "--help does not mention the watcher record"
        assert "pi_session_id" in out, "--help does not name PI_SESSION_ID"


class TestDocsHygiene:
    """AC5 — links resolve and the prose is UK English."""

    def _edited_docs(self):
        return (ETIQUETTE_DOC, EXTENSION_README)

    def test_relative_links_resolve(self):
        broken: list[str] = []
        for doc in self._edited_docs():
            text = _text(doc)
            # Fenced blocks hold illustrative commands, not real references.
            outside_fences = re.sub(r"```[^\n]*\n(.*?)```", " ", text, flags=re.DOTALL)
            for match in _LINK_RE.finditer(outside_fences):
                target = match.group(1).strip()
                if target.startswith(("#", "mailto:")) or "://" in target:
                    continue
                file_target = target.split("#", 1)[0]
                if not file_target or file_target.startswith("/"):
                    continue
                resolved = (doc.parent / file_target).resolve()
                if not resolved.exists():
                    broken.append(f"{doc.relative_to(REPO_ROOT)} -> {target}")
        assert not broken, "broken relative links:\n" + "\n".join(broken)

    def test_docs_are_uk_english(self):
        offenders = []
        for doc in self._edited_docs():
            lowered = _text(doc).lower()
            for spelling in _US_SPELLINGS:
                if spelling in lowered:
                    offenders.append(f"{doc.relative_to(REPO_ROOT)}: {spelling}")
        assert not offenders, "US spellings in docs:\n" + "\n".join(offenders)

    def test_etiquette_doc_still_documents_the_wait_pattern(self):
        """The new section must not displace the existing pattern guidance."""
        text = _text(ETIQUETTE_DOC)
        assert "launch → prepare other work → one completion-driven wait" in text
        assert "wait_for_job.py" in text