#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MY12QSOD00280ZT
# smell: unknown
# severity: medium
# description: Remove exception handler; error is immediately re-raised
# -->
# <!-- REFACTOR-SA-0MXUB9U5A005SKZ1
# smell: bug_risk
# severity: medium
# description: Function definition does not bind loop variable `paragraph`
# -->
# <!-- REFACTOR-SA-0MXUB9RED0058DUY
# smell: ruff_specific
# severity: medium
# description: Unpacked variable `other_heading` is never used
# -->
# <!-- REFACTOR-SA-0MXUB9OTW002CNNQ
# smell: simplification
# severity: medium
# description: Return the condition directly
# -->
# <!-- REFACTOR-SA-0MXUB9M120013YPH
# smell: formatting
# severity: low
# description: Shebang is present but file is not executable
# -->
"""doc_review.py — CLI and orchestration for the doc-review skill.

The review is staged: every stage inspects a distinct aspect of the project's
documentation, produces rule-cited findings with per-finding evidence, and
(in the default edit mode) resolves them in place through the ``author``
model. ``--report-only`` / ``--dry-run`` assesses without writing.

Entry points and contracts live in ``skill/doc-review/SKILL.md`` and
``docs/dev/doc-review-skill-reference.md``; this module is the machine half.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SKILLS_ROOT = Path(__file__).resolve().parents[2]
_SKILLS_ROOT_STR = str(_SKILLS_ROOT)
if _SKILLS_ROOT_STR in sys.path:
    sys.path.remove(_SKILLS_ROOT_STR)
sys.path.insert(0, _SKILLS_ROOT_STR)

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from import_guard import guard_shared_import

try:
    from shared import finding_filing
    from shared.skill_extensions import SkillExtensionError
    from shared.status_lifecycle import StatusLifecycle
except ModuleNotFoundError as _missing_shared:  # pragma: no cover - env guard
    guard_shared_import(_missing_shared.name)

import capability_inventory
import checkpoint as checkpoint_mod
import link_graph
import llm_author
import style_rules

SKILL_NAME = "doc-review"
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2

#: Stable stage ids, in report order. The consumer ship gate depends on these
#: names and on the completeness verdict vocabulary.
STAGE_IDS: tuple[str, ...] = (
    "structure",
    "completeness",
    "duplication",
    "conciseness",
    "accuracy",
    "developer-docs",
)

STAGE_DEFINITIONS: dict[str, dict[str, str]] = {
    "structure": {
        "title": "Structure and navigation",
        "inspects": (
            "README.md as a hub, doc-tree depth, naming, orphan and misplaced "
            "documents against the documented layout."
        ),
        "evidence": "file path, heading/line, layout rule id (LAYOUT-*).",
        "severity": "critical for a missing hub; major for orphans/misplaced; minor for depth/naming.",
    },
    "completeness": {
        "title": "Completeness",
        "inspects": (
            "Repository-derived capability inventory diffed against reachable "
            "documentation; per-capability documented/partial/missing/not-applicable."
        ),
        "evidence": (
            "capability id, satisfying doc file/heading/anchor or the reason "
            "nothing satisfies it, REQ-CAP-* rule id."
        ),
        "severity": "critical for an undocumented user-facing capability; major for partial.",
    },
    "duplication": {
        "title": "Duplication versus cross-referencing",
        "inspects": (
            "Duplicated blocks across reachable documents and the canonical "
            "location each restating document should link to."
        ),
        "evidence": "both file/line spans, the duplicated quote, the canonical path.",
        "severity": "major for a verbatim duplicated block; minor for a near-copy.",
    },
    "conciseness": {
        "title": "Conciseness and readability",
        "inspects": "Paragraph and sentence length, UK English spelling, scannability.",
        "evidence": "file, line, quote, STYLE-LEN-*/STYLE-LANG-* rule id.",
        "severity": "major for unreadable length; minor for spelling/length nits.",
    },
    "accuracy": {
        "title": "Accuracy and freshness",
        "inspects": "Broken internal links/anchors, escaping and absolute paths.",
        "evidence": "file, line, raw target, resolved target, STYLE-REF-01/LAYOUT-06.",
        "severity": "major for a broken link or anchor.",
    },
    "developer-docs": {
        "title": "Developer documentation and code comments",
        "inspects": (
            "docs/dev reference metadata banners and whether developer docs "
            "defer mechanism to commented code (why, not how)."
        ),
        "evidence": "file, line, missing metadata line, STYLE-META-01/STYLE-DOCS-01.",
        "severity": "minor for missing metadata; major for how-narrating comments.",
    },
}

VERDICT_DOCUMENTED = "documented"
VERDICT_PARTIAL = "partial"
VERDICT_MISSING = "missing"
VERDICT_NOT_APPLICABLE = "not-applicable"
VERDICTS = (
    VERDICT_DOCUMENTED,
    VERDICT_PARTIAL,
    VERDICT_MISSING,
    VERDICT_NOT_APPLICABLE,
)

#: Common US spellings the style guide's UK English rule flags.
US_SPELLINGS: dict[str, str] = {
    "behavior": "behaviour",
    "behaviors": "behaviours",
    "color": "colour",
    "colors": "colours",
    "organize": "organise",
    "organized": "organised",
    "organization": "organisation",
    "prioritize": "prioritise",
    "customize": "customise",
    "normalize": "normalise",
    "centralize": "centralise",
    "license": "licence",
    "artifact": "artefact",
    "artifacts": "artefacts",
    "analyze": "analyse",
    "analyzed": "analysed",
}

#: Work-item fields the content fingerprint hashes — never mutated by a
#: doc-review run (a mutation would invalidate the audits gating a release).
IMMUTABLE_WORKLOG_FLAGS = (
    "--title",
    "--description",
    "--acceptance-criteria",
    "--ac",
    "--acs",
)

_WORD_BOUNDARY = r"[^A-Za-z0-9_]"


class DocReviewError(RuntimeError):
    """A fail-closed doc-review error (non-zero exit, tree untouched)."""


class WorklogMutationRefused(DocReviewError):
    """Raised when a doc-review run attempts to mutate immutable worklog data."""


class WorktreeRequiredError(DocReviewError):
    """Raised when an edit run is attempted outside an implementation worktree."""


# ---------------------------------------------------------------------------
# Worklog immutability guard
# ---------------------------------------------------------------------------


def is_worklog_mutation_forbidden(argv: Sequence[str]) -> bool:
    """True when *argv* would mutate title, description or acceptance criteria."""
    if not argv:
        return False
    executable = Path(str(argv[0])).name
    if executable != "wl":
        return False
    args = [str(a) for a in argv[1:]]
    subcommand = next((a for a in args if not a.startswith("-")), "")
    if subcommand == "ac":
        return any(a in {"add", "edit", "remove", "delete", "set"} for a in args)
    if subcommand == "update" and any(
        arg.startswith(flag) for arg in args for flag in IMMUTABLE_WORKLOG_FLAGS
    ):
        return True
    return False


def run_wl_immutable(
    argv: Sequence[str],
    *,
    runner: Callable[..., Any] | None = None,
) -> Any:
    """Run a ``wl`` command, refusing any mutation of fingerprinted fields."""
    if is_worklog_mutation_forbidden(argv):
        raise WorklogMutationRefused(
            "Refusing to mutate work-item title/description/acceptance criteria "
            f"during a doc-review run: {' '.join(argv)}. Those fields are hashed "
            "by the audit content fingerprint and a change would invalidate the "
            "audits gating a release."
        )
    run = runner or _default_runner
    return run(list(argv))


def _default_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, capture_output=True, text=True, check=False, **kwargs
    )


# ---------------------------------------------------------------------------
# Stage detectors
# ---------------------------------------------------------------------------


def _finding(
    stage: str,
    rule_id: str,
    severity: str | None,
    file: str,
    line: int,
    quote: str,
    message: str,
    *,
    anchor: str | None = None,
    proposed_edit: dict[str, str] | None = None,
) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "stage": stage,
        "rule_id": rule_id,
        "severity": severity or "major",
        "file": file,
        "line": line,
        "quote": quote,
        "message": message,
    }
    if anchor:
        finding["anchor"] = anchor
    if proposed_edit:
        finding["proposed_edit"] = proposed_edit
    return finding


def _read_reachable(root: Path, graph: link_graph.LinkGraph) -> dict[str, str]:
    docs: dict[str, str] = {}
    for node in graph.nodes:
        path = root / node["path"]
        try:
            docs[node["path"]] = path.read_text(encoding="utf-8")
        except OSError:
            continue
    return docs


def detect_structure(
    root: Path,
    graph: link_graph.LinkGraph,
    rule_set: style_rules.RuleSet,
    docs: Mapping[str, str],
) -> tuple[list[dict[str, Any]], list[str]]:
    findings: list[dict[str, Any]] = []
    checked: list[str] = ["README.md entry hub", "doc-tree depth", "file naming"]
    if graph.entry_missing:
        findings.append(
            _finding(
                "structure",
                "LAYOUT-01",
                rule_set.rule("LAYOUT-01").severity,
                graph.entry,
                1,
                graph.entry,
                "Root README.md is missing; the project has no documentation hub.",
            )
        )

    max_depth = int(rule_set.layout.get("max_docs_depth", 2))
    for node in graph.nodes:
        rel = node["path"]
        checked.append(f"layout:{rel}")
        parts = Path(rel).parts
        if len(parts) >= 2 and parts[0] == "docs":
            depth = len(parts) - 1
            if depth > max_depth:
                findings.append(
                    _finding(
                        "structure",
                        "LAYOUT-04",
                        rule_set.rule("LAYOUT-04").severity,
                        rel,
                        1,
                        rel,
                        f"Document is {depth} levels under docs/ (max {max_depth}).",
                    )
                )
        stem = Path(rel).stem
        is_adr = "adr" in parts
        if not is_adr and re.match(r"^\d{4}-\d{2}-\d{2}-", stem):
            findings.append(
                _finding(
                    "structure",
                    "LAYOUT-03",
                    rule_set.rule("LAYOUT-03").severity,
                    rel,
                    1,
                    rel,
                    "Date-prefixed document outside docs/dev/adr/.",
                )
            )
        if (
            not is_adr
            and stem not in {"README", "AGENTS", "AGENTS_GLOBAL", "CHANGELOG", "LICENSE", "SKILL"}
            and re.search(r"[A-Z_ ]", stem)
        ):
            findings.append(
                _finding(
                    "structure",
                    "LAYOUT-03",
                    rule_set.rule("LAYOUT-03").severity,
                    rel,
                    1,
                    rel,
                    "Document name is not kebab-case.",
                )
            )
    # Orphans and hop depth are shared with the accuracy stage's graph.
    findings.extend(
        f
        for f in link_graph.link_graph_as_findings(graph)
        if f["stage"] == "structure"
    )
    return findings, checked


def _capability_mentions(
    cap: Mapping[str, str], docs: Mapping[str, str]
) -> dict[str, list[dict[str, Any]]]:
    """Locate capability mentions grouped by obligation surface."""
    name = str(cap.get("name", "")).lower()
    pattern = re.compile(
        rf"{_WORD_BOUNDARY}{re.escape(name)}{_WORD_BOUNDARY}", re.IGNORECASE
    )
    surfaces: dict[str, list[dict[str, Any]]] = {"user": [], "dev": [], "readme": []}
    for rel, text in docs.items():
        if name and name in rel.lower():
            headings = link_graph.extract_headings(text)
            first = headings[0] if headings else None
            hit = {
                "file": rel,
                "heading": first.text if first else "",
                "anchor": first.anchor if first else "",
                "line": first.line if first else 1,
            }
            if rel == "README.md":
                surfaces["readme"].append(hit)
            elif rel.startswith("docs/dev/"):
                surfaces["dev"].append(hit)
            else:
                surfaces["user"].append(hit)
            continue
        if not name or not pattern.search(text):
            continue
        line_no = 1
        matched_line = ""
        for line_no, line in enumerate(text.splitlines(), 1):
            if pattern.search(line):
                matched_line = line
                break
        headings = link_graph.extract_headings(text)
        heading = ""
        anchor = ""
        for h in headings:
            if h.line <= line_no:
                heading, anchor = h.text, h.anchor
        hit = {
            "file": rel,
            "heading": heading,
            "anchor": anchor,
            "line": line_no,
        }
        if rel == "README.md":
            if "[" in matched_line and "](" in matched_line:
                surfaces["readme"].append(hit)
            else:
                surfaces["user"].append(hit)
        elif rel.startswith("docs/dev/"):
            surfaces["dev"].append(hit)
        elif rel.startswith("docs/"):
            surfaces["user"].append(hit)
        else:
            # Other reachable doc (e.g. AGENTS.md) counts as a mention only.
            surfaces["user"].append(hit)
    return surfaces


def classify_capabilities(
    inventory: Mapping[str, Any],
    docs: Mapping[str, str],
    rule_set: style_rules.RuleSet,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Classify every capability as documented/partial/missing/not-applicable."""
    verdicts: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    waivers = dict(rule_set.not_applicable)

    for cap in inventory.get("capabilities") or []:
        cap_id = str(cap.get("id", ""))
        cap_name = str(cap.get("name", ""))
        waiver_reason = waivers.get(cap_id) or waivers.get(cap_name)
        if waiver_reason:
            verdicts.append(
                {
                    "id": cap_id,
                    "name": cap_name,
                    "kind": cap.get("kind", ""),
                    "source": cap.get("source", ""),
                    "verdict": VERDICT_NOT_APPLICABLE,
                    "reason": waiver_reason,
                    "evidence": None,
                    "obligations": {},
                }
            )
            continue

        surfaces = _capability_mentions(cap, docs)
        user_hit = surfaces["user"][0] if surfaces["user"] else None
        readme_hit = surfaces["readme"][0] if surfaces["readme"] else None
        dev_hit = surfaces["dev"][0] if surfaces["dev"] else None
        changelog_mentioned = any(
            "changelog" in rel.lower() and cap_name
            for rel in docs
        ) and any(
            cap_name.lower() in text.lower()
            for rel, text in docs.items()
            if "changelog" in rel.lower()
        )
        obligations = {
            "user-entry": bool(user_hit or readme_hit),
            "readme-capability-bullet": bool(readme_hit),
            "developer-reference": bool(dev_hit),
            "changelog": bool(changelog_mentioned),
        }
        evidence = user_hit or readme_hit or dev_hit

        if not any((user_hit, readme_hit, dev_hit)):
            verdict = VERDICT_MISSING
            reason = (
                "no documentation reachable from README.md mentions this capability"
            )
            rule_id = "REQ-CAP-01"
        elif obligations["user-entry"] and obligations["developer-reference"]:
            verdict = VERDICT_DOCUMENTED
            reason = "user-facing entry and developer reference found"
            rule_id = ""
        else:
            missing = [
                ob
                for ob in ("user-entry", "developer-reference")
                if not obligations[ob]
            ]
            verdict = VERDICT_PARTIAL
            reason = "missing: " + ", ".join(missing)
            rule_id = "REQ-CAP-03" if "developer-reference" in missing else "REQ-CAP-01"

        verdicts.append(
            {
                "id": cap_id,
                "name": cap_name,
                "kind": cap.get("kind", ""),
                "source": cap.get("source", ""),
                "verdict": verdict,
                "reason": reason,
                "evidence": evidence,
                "obligations": obligations,
            }
        )
        if verdict in (VERDICT_MISSING, VERDICT_PARTIAL):
            findings.append(
                _finding(
                    "completeness",
                    rule_id,
                    rule_set.rule(rule_id).severity
                    if verdict == VERDICT_MISSING
                    else "major",
                    str(cap.get("source") or "README.md"),
                    1,
                    cap_id,
                    f"Capability {cap_name!r} is {verdict}: {reason}.",
                    anchor=evidence.get("anchor") if isinstance(evidence, dict) else None,
                )
            )
    return verdicts, findings


_TOPIC_PATTERNS: dict[str, tuple[str, ...]] = {
    "getting-started": ("getting started", "getting-started", "quick start"),
    "configuration": ("configuration", "config"),
    "contributing": ("contributing",),
    "architecture": ("architecture",),
    "release-process": ("release process", "release-process"),
    "security": ("security", "secret"),
    "terminology": ("terminology", "glossary"),
}


def classify_project_docs(
    docs: Mapping[str, str],
    rule_set: style_rules.RuleSet,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Check the project-level required-document obligations."""
    results: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    waivers = dict(rule_set.not_applicable)
    haystack = {rel: text.lower() for rel, text in docs.items()}
    for entry in rule_set.required_project_docs:
        doc_id = str(entry["id"])
        rule_id = str(entry.get("rule", "REQ-PROJ-01"))
        waiver = waivers.get(doc_id)
        if waiver:
            results.append(
                {
                    "id": doc_id,
                    "verdict": VERDICT_NOT_APPLICABLE,
                    "reason": waiver,
                    "evidence": None,
                    "rule_id": rule_id,
                }
            )
            continue
        path = entry.get("path")
        topic = str(entry.get("topic") or doc_id)
        matched: str | None = None
        if path and (path in docs):
            matched = str(path)
        if matched is None:
            needles = _TOPIC_PATTERNS.get(topic, (topic,))
            for rel, text in haystack.items():
                if any(n in rel.lower() for n in needles):
                    matched = rel
                    break
                if any(n in text for n in needles) and rel.startswith("docs/"):
                    matched = rel
                    break
        if matched:
            results.append(
                {
                    "id": doc_id,
                    "verdict": VERDICT_DOCUMENTED,
                    "reason": f"found in {matched}",
                    "evidence": {"file": matched},
                    "rule_id": rule_id,
                }
            )
        else:
            reason = (
                f"no {doc_id} documentation reachable from README.md and no "
                "recorded waiver"
            )
            results.append(
                {
                    "id": doc_id,
                    "verdict": VERDICT_MISSING,
                    "reason": reason,
                    "evidence": None,
                    "rule_id": rule_id,
                }
            )
            findings.append(
                _finding(
                    "completeness",
                    rule_id,
                    rule_set.rule(rule_id).severity,
                    "README.md",
                    1,
                    doc_id,
                    f"Project required document {doc_id!r} is missing: {reason}.",
                )
            )
    return results, findings


def detect_duplication(
    docs: Mapping[str, str],
    rule_set: style_rules.RuleSet,
    *,
    min_lines: int = 4,
    min_chars: int = 120,
) -> tuple[list[dict[str, Any]], list[str]]:
    findings: list[dict[str, Any]] = []
    checked: list[str] = []
    allow = list(rule_set.allow_duplicates)

    def allowed(rel: str, heading: str) -> bool:
        for entry in allow:
            if entry.get("file") and entry["file"] == rel:
                return True
            if entry.get("heading") and entry["heading"].lower() in heading.lower():
                return True
        return False

    blocks: list[tuple[str, int, str, str]] = []
    for rel, text in sorted(docs.items()):
        checked.append(rel)
        lines = text.splitlines()
        current_heading = ""
        i = 0
        while i < len(lines):
            line = lines[i]
            if line.lstrip().startswith("#"):
                current_heading = line.strip("# ").strip()
            if not line.strip():
                i += 1
                continue
            j = i
            chunk: list[str] = []
            while j < len(lines) and lines[j].strip():
                chunk.append(lines[j].rstrip())
                j += 1
            if len(chunk) >= min_lines:
                block = "\n".join(c.strip() for c in chunk)
                if len(block) >= min_chars and not allowed(rel, current_heading):
                    blocks.append((rel, i + 1, block, current_heading))
            i = j

    seen: dict[str, tuple[str, int, str]] = {}
    for rel, line_no, block, heading in blocks:
        if block in seen:
            other_rel, other_line, other_heading = seen[block]
            if other_rel == rel:
                continue
            findings.append(
                _finding(
                    "duplication",
                    "STYLE-FORB-01",
                    rule_set.rule("STYLE-FORB-01").severity,
                    rel,
                    line_no,
                    block.splitlines()[0],
                    (
                        f"Duplicated block also at {other_rel}:{other_line}; "
                        f"keep the canonical copy at {other_rel} and cross-reference it."
                    ),
                )
            )
        else:
            seen[block] = (rel, line_no, heading)
    return findings, checked


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def detect_conciseness(
    docs: Mapping[str, str],
    rule_set: style_rules.RuleSet,
) -> tuple[list[dict[str, Any]], list[str]]:
    findings: list[dict[str, Any]] = []
    checked: list[str] = []
    for rel, text in sorted(docs.items()):
        checked.append(rel)
        in_fence = False
        paragraph: list[tuple[int, str]] = []

        def flush() -> None:
            if not paragraph:
                return
            joined = " ".join(line.strip() for _, line in paragraph)
            sentences = [s for s in _SENTENCE_SPLIT_RE.split(joined) if s.strip()]
            if len(sentences) > 5:
                findings.append(
                    _finding(
                        "conciseness",
                        "STYLE-LEN-02",
                        "minor",
                        rel,
                        paragraph[0][0],
                        joined[:120],
                        (
                            f"Paragraph has {len(sentences)} sentences "
                            "(style guide maximum is 5)."
                        ),
                    )
                )
            paragraph.clear()

        for line_no, line in enumerate(text.splitlines(), 1):
            if line.strip().startswith("```") or line.strip().startswith("~~~"):
                flush()
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if not line.strip():
                flush()
                continue
            if line.lstrip().startswith("#") or line.lstrip().startswith("|"):
                flush()
                continue
            paragraph.append((line_no, line))

            for us, uk in US_SPELLINGS.items():
                for match in re.finditer(
                    rf"(?<![A-Za-z]){re.escape(us)}(?![A-Za-z])", line, re.IGNORECASE
                ):
                    original = match.group(0)
                    replacement = uk.capitalize() if original[0].isupper() else uk
                    findings.append(
                        _finding(
                            "conciseness",
                            "STYLE-LANG-01",
                            "minor",
                            rel,
                            line_no,
                            original,
                            (
                                f"US spelling {original!r}; use UK English "
                                f"{replacement!r}."
                            ),
                            proposed_edit={
                                "file": rel,
                                "line": str(line_no),
                                "old_text": original,
                                "new_text": replacement,
                            },
                        )
                    )
        flush()
    return findings, checked


def detect_accuracy(
    graph: link_graph.LinkGraph,
    rule_set: style_rules.RuleSet,
) -> tuple[list[dict[str, Any]], list[str]]:
    all_findings = link_graph.link_graph_as_findings(graph)
    findings = [f for f in all_findings if f["stage"] == "accuracy"]
    for f in findings:
        if f["rule_id"] in rule_set.rules:
            f["severity"] = rule_set.rule(f["rule_id"]).severity
    checked = [
        f"link-graph:{graph.entry}",
        f"edges:{len(graph.edges)}",
        f"external-links:{len(graph.external)}",
    ]
    return findings, checked


def detect_developer_docs(
    root: Path,
    graph: link_graph.LinkGraph,
    rule_set: style_rules.RuleSet,
    docs: Mapping[str, str],
) -> tuple[list[dict[str, Any]], list[str]]:
    findings: list[dict[str, Any]] = []
    checked: list[str] = []
    for rel, text in sorted(docs.items()):
        if not rel.startswith("docs/dev/"):
            continue
        checked.append(rel)
        head = "\n".join(text.splitlines()[:8])
        if "**Audience:**" not in head or "**Purpose:**" not in head:
            findings.append(
                _finding(
                    "developer-docs",
                    "STYLE-META-01",
                    rule_set.rule("STYLE-META-01").severity,
                    rel,
                    1,
                    rel,
                    (
                        "Developer reference lacks an Audience/Purpose metadata "
                        "banner."
                    ),
                )
            )
    # Code-comment narration check (why vs how): flag comments that step the
    # reader through the next line's mechanics.
    how_re = re.compile(
        r"^\s*(#|//)\s*(Step \d+|Get the|Set the|Loop over|Increment|Return the)\b"
    )
    code_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in {"node_modules", ".git", ".worklog", "__pycache__", ".venv", "venv", "dist", "build", ".pi"}
        )
        for filename in sorted(filenames):
            if filename.endswith((".py", ".js", ".mjs")):
                code_files.append(Path(dirpath) / filename)
    for path in code_files:
        rel_parts = path.relative_to(root).parts
        if rel_parts[0] == "tests":
            continue
        rel = path.relative_to(root).as_posix()
        checked.append(f"comments:{rel}")
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line_no, line in enumerate(lines, 1):
            if how_re.match(line):
                findings.append(
                    _finding(
                        "developer-docs",
                        "STYLE-DOCS-01",
                        rule_set.rule("STYLE-DOCS-01").severity,
                        rel,
                        line_no,
                        line.strip()[:120],
                        "Comment narrates the code's mechanics; comments carry why.",
                    )
                )
                break
    return findings, checked


# ---------------------------------------------------------------------------
# Editing pass
# ---------------------------------------------------------------------------


def _apply_text_edits(
    root: Path,
    finding_edits: Sequence[Mapping[str, Any]],
    checkpoint: checkpoint_mod.Checkpoint | None,
) -> list[dict[str, Any]]:
    applied: list[dict[str, Any]] = []
    root_resolved = root.resolve()
    for edit in finding_edits:
        rel = str(edit.get("file", ""))
        old_text = str(edit.get("old_text", ""))
        new_text = str(edit.get("new_text", ""))
        if not rel or not old_text or old_text == new_text:
            continue
        target = (root / rel).resolve()
        try:
            target.relative_to(root_resolved)
        except ValueError as exc:
            raise DocReviewError(
                f"Refusing edit outside the project root: {rel}"
            ) from exc
        if not target.is_file():
            continue
        text = target.read_text(encoding="utf-8")
        if old_text not in text:
            continue
        target.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
        applied.append(
            {
                "file": rel,
                "old_text": old_text,
                "new_text": new_text,
                "rule_id": edit.get("rule_id", ""),
            }
        )
    return applied


def _extract_edit_json(raw: str) -> Mapping[str, Any]:
    """Parse the author model's edit payload from *raw*.

    The author model (a reasoning model behind the local proxy) may wrap the
    JSON object in a markdown code fence or surround it with prose. Try, in
    order: every fenced ```` ```json ... ``` ```` block, the whole text, and
    the outermost ``{...}`` span. Raise the existing non-JSON AuthorError when
    none of them parses as a JSON object.
    """
    text = (raw or "").strip()
    candidates: list[str] = []
    for match in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL):
        candidates.append(match.group(1))
    candidates.append(text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    last_error: json.JSONDecodeError | None = None
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_error = exc
            continue
        if isinstance(parsed, Mapping):
            return parsed
    raise llm_author.AuthorError(
        f"Author model returned non-JSON edit payload: {last_error}"
    )


def _author_edits(
    root: Path,
    findings: Sequence[Mapping[str, Any]],
    author_client: llm_author.AuthorClient,
) -> list[dict[str, Any]]:
    if not findings:
        return []
    payload = {
        "task": "Apply the minimal documentation edit for each finding.",
        "findings": [
            {
                "rule_id": f.get("rule_id"),
                "file": f.get("file"),
                "line": f.get("line"),
                "quote": f.get("quote"),
                "message": f.get("message"),
            }
            for f in findings
        ],
        "response_schema": {
            "edits": [
                {
                    "file": "<repo-relative path>",
                    "old_text": "<exact existing text>",
                    "new_text": "<replacement text>",
                }
            ]
        },
    }
    raw = author_client.complete(
        json.dumps(payload, indent=2),
        system=(
            "You are the documentation author for this repository. Reply with "
            "JSON only: {\"edits\": [{\"file\", \"old_text\", \"new_text\"}]}. "
            "Never invent behaviour not evidenced in the repository."
        ),
    )
    try:
        parsed = _extract_edit_json(raw)
    except llm_author.AuthorError:
        raise
    edits = parsed.get("edits") if isinstance(parsed, Mapping) else None
    if not isinstance(edits, list):
        raise llm_author.AuthorError(
            "Author model response lacks an 'edits' list"
        )
    return [dict(e) for e in edits if isinstance(e, Mapping)]


def apply_editing_pass(
    root: Path,
    findings: Sequence[Mapping[str, Any]],
    *,
    rule_set: style_rules.RuleSet,
    author_client: llm_author.AuthorClient | None,
    report_only: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve findings in place (or list proposed edits in report-only).

    Returns ``(edits, changed_files)``. Any author-model failure restores the
    checkpoint and re-raises so the tree is left untouched.
    """
    deterministic: list[dict[str, Any]] = []
    for finding in findings:
        edit = finding.get("proposed_edit")
        if isinstance(edit, Mapping):
            deterministic.append({**edit, "rule_id": finding.get("rule_id", "")})

    if report_only:
        return [dict(e) for e in deterministic], []

    checkpoint = checkpoint_mod.Checkpoint(root)
    checkpoint.capture()
    try:
        applied = _apply_text_edits(root, deterministic, checkpoint)
        remaining = [
            f
            for f in findings
            if "proposed_edit" not in f
        ]
        if remaining:
            if author_client is None:
                raise llm_author.AuthorError(
                    "An author model client is required to resolve findings in "
                    "edit mode; pass --model or DOC_REVIEW_MODEL."
                )
            author_edits = _author_edits(root, remaining, author_client)
            applied.extend(_apply_text_edits(root, author_edits, checkpoint))
        changed = checkpoint.changed_paths()
        return applied, changed
    except Exception:
        checkpoint.restore()
        raise


# ---------------------------------------------------------------------------
# Worktree and commit helpers
# ---------------------------------------------------------------------------


def is_inside_worktree(root: Path) -> bool:
    """True when *root* is an implementation worktree, not the main checkout."""
    env_path = os.environ.get("IMPLEMENT_WORKTREE_PATH", "").strip()
    resolved = str(Path(root).resolve())
    if env_path and Path(env_path).resolve() == Path(root).resolve():
        return True
    return ".worklog/worktrees/" in resolved.replace("\\", "/") + "/"


def ensure_worktree(
    root: Path,
    work_item_id: str,
    *,
    release: bool,
    runner: Callable[[list[str]], Any] | None = None,
) -> dict[str, Any]:
    """Enforce the worktree rule for edit runs.

    Release mode is the single release-authorised exception (the ship skill
    owns the checkout and the Code Freeze marker blocks implement starts).
    """
    if release:
        return {"mode": "release", "worktree": str(root), "exception": True}
    if is_inside_worktree(root):
        return {"mode": "worktree", "worktree": str(root), "exception": False}
    run = runner or _default_runner
    implement = str(
        Path(_SKILLS_ROOT) / "implement" / "scripts" / "implement.py"
    )
    proc = run([sys.executable, implement, "start", work_item_id, "--json"])
    returncode = getattr(proc, "returncode", 0)
    stdout = getattr(proc, "stdout", "") or ""
    if returncode != 0:
        raise WorktreeRequiredError(
            "Edit run must happen inside an implementation worktree created by "
            f"implement.py start {work_item_id}; start failed: {stdout[:300]}"
        )
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        data = {}
    worktree = (data.get("worktree") or {}).get("worktree_path") or data.get(
        "worktree_path"
    )
    raise WorktreeRequiredError(
        "implement.py start created worktree "
        f"{worktree or '<unknown>'}; re-run doc-review inside that worktree."
    )


def test_runner_path() -> Path:
    """Path to the test skill's runner (the only sanctioned test entry point)."""
    return _SKILLS_ROOT / "test" / "scripts" / "run_tests.py"


def _has_build_script(root: Path) -> bool:
    """True when the project's root package.json declares a ``build`` script."""
    manifest = Path(root) / "package.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return isinstance(scripts, dict) and bool(scripts.get("build"))


def run_commit_gate(
    root: Path,
    changed_files: Sequence[str],
    *,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the build → changed-scope test gate before documentation commits.

    Mirrors the implement workflow's ordering: the project build must be clean
    and the changed-scope test gate must pass, or the commit is refused. A
    project without a ``package.json`` ``build`` script is a skipped build
    (no-op). The test gate delegates to the test skill's runner, never an
    ad-hoc invocation, and fails closed when that runner is unavailable.
    """
    if not changed_files:
        return {"success": True, "build": {"skipped": True}, "tests": {"skipped": True}}
    run = runner or (lambda argv: _default_runner(argv, cwd=str(root)))
    result: dict[str, Any] = {"success": False}
    if _has_build_script(root):
        build = run(["npm", "run", "build"])
        build_result = {
            "skipped": False,
            "success": getattr(build, "returncode", 0) == 0,
            "stdout": (getattr(build, "stdout", "") or "").strip(),
            "stderr": (getattr(build, "stderr", "") or "").strip(),
        }
    else:
        build_result = {
            "skipped": True,
            "success": True,
            "reason": "no build script in package.json",
        }
    result["build"] = build_result
    if not build_result["success"]:
        detail = (build_result.get("stderr") or build_result.get("stdout") or "")[:300]
        raise DocReviewError(
            "Documentation review build gate failed; nothing was committed. "
            f"npm run build: {detail}"
        )

    runner_script = test_runner_path()
    if not runner_script.is_file():
        raise DocReviewError(
            "Documentation review test gate unavailable: test skill runner not "
            f"found at {runner_script}; nothing was committed."
        )
    test_proc = run(
        [
            sys.executable,
            str(runner_script),
            "--scope",
            "changed",
            "--json",
            "--project-root",
            str(root),
        ]
    )
    test_result = {
        "skipped": False,
        "scope": "changed",
        "success": getattr(test_proc, "returncode", 0) == 0,
        "stdout": (getattr(test_proc, "stdout", "") or "").strip(),
        "stderr": (getattr(test_proc, "stderr", "") or "").strip(),
    }
    result["tests"] = test_result
    if not test_result["success"]:
        detail = (test_result.get("stderr") or test_result.get("stdout") or "")[:400]
        raise DocReviewError(
            "Documentation review changed-scope test gate failed; nothing was "
            f"committed. run_tests.py --scope changed: {detail}"
        )
    result["success"] = True
    return result


def commit_edits(
    root: Path,
    changed_files: Sequence[str],
    work_item_id: str,
    *,
    release: bool,
    git_runner: Callable[[list[str]], Any] | None = None,
) -> dict[str, Any] | None:
    """Gate, then commit the doc changes; return ``{hash, message, files}``."""
    if not changed_files:
        return None
    run = git_runner or (lambda argv: _default_runner(argv, cwd=str(root)))
    message = (
        f"{work_item_id}: release documentation review"
        if release
        else f"{work_item_id}: documentation review"
    )
    add = run(["git", "add", "--", *changed_files])
    if getattr(add, "returncode", 0) != 0:
        raise DocReviewError(
            f"git add failed: {(getattr(add, 'stderr', '') or '')[:300]}"
        )
    run_commit_gate(root, changed_files, runner=run)
    commit_argv = ["git", "commit", "-m", message]
    if release and git_runner is None:
        # The release doc-gate commits in the main checkout on dev and
        # immediately fast-forwards that commit to dev (pushToDev). That
        # deliberate flow is the operator override the published-tip guard
        # documents (ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1).
        commit = _default_runner(
            commit_argv,
            cwd=str(root),
            env={**os.environ, "ALLOW_MAIN_CHECKOUT_DEV_COMMIT": "1"},
        )
    else:
        commit = run(commit_argv)
    if getattr(commit, "returncode", 0) != 0:
        stderr = getattr(commit, "stderr", "") or ""
        stdout = getattr(commit, "stdout", "") or ""
        if "nothing to commit" in (stdout + stderr).lower():
            return None
        raise DocReviewError(f"git commit failed: {stderr[:300]}")
    head = run(["git", "rev-parse", "HEAD"])
    commit_hash = (getattr(head, "stdout", "") or "").strip()
    return {"hash": commit_hash, "message": message, "files": list(changed_files)}


#: Environment override that bypasses the pre-push worklog sync from a
#: worktree. The gate above already ran build and changed-scope tests, and the
#: hook's `wl sync` refuses from a linked worktree (it belongs to the main
#: checkout).
_PUSH_SKIP_HOOK_SYNC = "WORKLOG_SKIP_PRE_PUSH"


def push_to_dev(
    root: Path,
    commit_hash: str,
    *,
    release: bool,
    git_runner: Callable[[list[str]], Any] | None = None,
) -> dict[str, Any]:
    """Push the documentation commit to ``dev`` (never to ``main``).

    Release mode leaves the push to the ship documentation gate, which owns
    the dev fast-forward after the release checks pass.
    """
    if release:
        return {
            "pushed": False,
            "reason": "release mode: the ship documentation gate owns the dev push",
        }
    run = git_runner or (lambda argv: _default_runner(argv, cwd=str(root)))
    push_argv = ["git", "push", "origin", "HEAD:refs/heads/dev"]
    if git_runner is None:
        push = _default_runner(
            push_argv,
            cwd=str(root),
            env={**os.environ, _PUSH_SKIP_HOOK_SYNC: "1"},
        )
    else:
        push = run(push_argv)
    if getattr(push, "returncode", 0) != 0:
        detail = (getattr(push, "stderr", "") or getattr(push, "stdout", "") or "")[:400]
        raise DocReviewError(
            f"git push to dev failed for {commit_hash or 'HEAD'}: {detail}"
        )
    return {"pushed": True, "branch": "dev", "hash": commit_hash}


def commit_and_push(
    root: Path,
    changed_files: Sequence[str],
    work_item_id: str,
    *,
    release: bool,
    git_runner: Callable[[list[str]], Any] | None = None,
) -> dict[str, Any]:
    """Commit the documentation edits (gated) and push them to ``dev``."""
    commit = commit_edits(
        root, changed_files, work_item_id, release=release, git_runner=git_runner
    )
    if commit is None:
        return {
            "commit": None,
            "push": {"pushed": False, "reason": "no documentation changes"},
        }
    push = push_to_dev(
        root,
        commit.get("hash", ""),
        release=release,
        git_runner=git_runner,
    )
    return {"commit": commit, "push": push}


def parse_wl_create_id(stdout: str) -> str:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise DocReviewError(f"wl create returned non-JSON output: {exc}") from exc
    item = data.get("workItem") or data.get("item") or data
    ident = item.get("id") if isinstance(item, dict) else None
    if not ident:
        raise DocReviewError("wl create output carried no work-item id")
    return str(ident)


RELEASE_REVIEW_TITLE = "Release documentation review"
"""Title of the release-scoped documentation review item."""

REVIEW_TITLE = "Documentation review"
"""Title of a non-release documentation review item."""

RELEASE_REVIEW_CODE = "DOC-REVIEW-RELEASE"
"""Finding-identity code for a release-scoped doc-review item."""

REVIEW_CODE = "DOC-REVIEW"
"""Finding-identity code for a non-release doc-review item."""

DEFAULT_REVIEW_SCOPE_PATH = "README.md"
"""Repo-relative identity path for a whole-project review (its entry doc)."""


def _review_identity_path(scope: str | None) -> str:
    """Return the repo-relative identity path for a review *scope*.

    A whole-project review (no scope) is identified by its entry document so
    the identity stays a real, relative path; a scoped review is identified by
    the scope path itself, giving each scope its own review item.
    """
    raw = str(scope or "").strip().strip("/")
    if not raw or raw == ".":
        return DEFAULT_REVIEW_SCOPE_PATH
    return raw


def associate_work_item(
    work_item_id: str | None,
    *,
    release: bool,
    wl_runner: Callable[[list[str]], Any] | None = None,
    scope: str | None = None,
    repo_root: str | Path | None = None,
) -> tuple[str, bool]:
    """Return ``(work_item_id, created)``, filing idempotently via the helper.

    Filing goes through the shared identity-aware helper
    (:func:`shared.finding_filing.file_finding`, the module behind the
    ``finding_filing.py`` CLI), so the review item is identified by
    ``<code>:<repo-relative scope>``: a repeated run for the same
    project/scope resolves the existing item and appends an occurrence
    comment instead of creating another ``Release documentation review``
    twin (SA-0MYASQVO9009HJ5V). The explicit-id argument short-circuits
    without any lookup or filing.
    """
    if work_item_id:
        return work_item_id, False
    title = RELEASE_REVIEW_TITLE if release else REVIEW_TITLE
    finding = {
        "code": RELEASE_REVIEW_CODE if release else REVIEW_CODE,
        "file": _review_identity_path(scope),
        "title": title,
        "issue_type": "task",
        "severity": "medium",
        "source": SKILL_NAME,
        "message": f"{title} pass recorded by the doc-review skill",
    }
    try:
        result = finding_filing.file_finding(
            finding,
            repo_root=str(repo_root) if repo_root is not None else None,
            runner=wl_runner or _default_runner,
        )
    except finding_filing.FilingError as exc:
        raise DocReviewError(f"doc-review work-item filing failed: {exc}") from exc
    return str(result["item_id"]), bool(result["created"])


# ---------------------------------------------------------------------------
# Review orchestration
# ---------------------------------------------------------------------------


def run_review(
    root: str | Path,
    *,
    stages: Sequence[str] | None = None,
    model: str | None = None,
    env: Mapping[str, str] | None = None,
    report_only: bool = False,
    release: bool = False,
    scope: str | None = None,
    inventory_file: str | Path | None = None,
    prompt_fallback: Callable[[], Any] | None = None,
    extension_loader: Any | None = None,
    author_client: Any | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Run the staged review and return the machine-readable report.

    ``scope`` optionally narrows the reviewed surface to a named document or
    subtree (see :func:`link_graph.resolve_scope`); the stages stay the same.
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise DocReviewError(f"Project root does not exist: {root_path}")

    try:
        rule_set = style_rules.load_rule_set(root_path, loader=extension_loader)
    except (style_rules.StyleExtensionError, SkillExtensionError) as exc:
        raise DocReviewError(f"Invalid doc-review extension: {exc}") from exc

    extra_stage_ids = [str(s["id"]) for s in rule_set.extra_stages]
    valid_stages = list(STAGE_IDS) + extra_stage_ids
    selected = list(stages) if stages else list(STAGE_IDS)
    unknown = [s for s in selected if s not in valid_stages]
    if unknown:
        raise DocReviewError(
            f"Unknown stage(s): {', '.join(unknown)}; valid stages: "
            f"{', '.join(valid_stages)}"
        )
    if stages:
        enabled_stages = selected
    else:
        enabled_stages = list(STAGE_IDS) + extra_stage_ids

    resolved_model = llm_author.resolve_model(model, env)
    try:
        entry, corpus, scope_rel = link_graph.resolve_scope(root_path, scope)
    except link_graph.ScopeError as exc:
        raise DocReviewError(str(exc)) from exc
    graph = link_graph.discover_link_graph(
        root_path, entry=entry, markdown_files=corpus, scope=scope_rel
    )
    docs = _read_reachable(root_path, graph)
    inventory = capability_inventory.build_inventory(
        root_path,
        inventory_file=inventory_file,
        prompt_fallback=prompt_fallback,
    )

    stage_results: dict[str, dict[str, Any]] = {}
    all_findings: list[dict[str, Any]] = []
    verdicts: list[dict[str, Any]] = []
    project_docs: list[dict[str, Any]] = []
    warnings: list[str] = list(inventory.get("warnings") or [])

    for stage in enabled_stages:
        if stage == "structure":
            findings, checked = detect_structure(root_path, graph, rule_set, docs)
        elif stage == "completeness":
            verdicts, findings = classify_capabilities(inventory, docs, rule_set)
            proj_results, proj_findings = classify_project_docs(docs, rule_set)
            project_docs = proj_results
            findings.extend(proj_findings)
            checked = [str(c.get("id")) for c in inventory.get("capabilities") or []]
            if not inventory.get("complete"):
                findings.append(
                    _finding(
                        "completeness",
                        "REQ-CAP-01",
                        "major",
                        "README.md",
                        1,
                        "capability-inventory",
                        (
                            "The capability inventory is incomplete, so "
                            "completeness cannot be claimed."
                        ),
                    )
                )
        elif stage == "duplication":
            findings, checked = detect_duplication(docs, rule_set)
        elif stage == "conciseness":
            findings, checked = detect_conciseness(docs, rule_set)
        elif stage == "accuracy":
            findings, checked = detect_accuracy(graph, rule_set)
        elif stage == "developer-docs":
            findings, checked = detect_developer_docs(
                root_path, graph, rule_set, docs
            )
        else:
            extra = next(
                (
                    s
                    for s in rule_set.extra_stages
                    if str(s.get("id")) == stage
                ),
                {},
            )
            findings, checked = [], [f"extension-stage:{extra.get('title', stage)}"]
        for finding in findings:
            finding["stage"] = stage
        stage_results[stage] = {
            "definition": STAGE_DEFINITIONS.get(
                stage,
                {
                    "title": str(
                        next(
                            (
                                s
                                for s in rule_set.extra_stages
                                if str(s.get("id")) == stage
                            ),
                            {},
                        ).get("title", stage)
                    ),
                    "inspects": str(
                        next(
                            (
                                s
                                for s in rule_set.extra_stages
                                if str(s.get("id")) == stage
                            ),
                            {},
                        ).get("description", "Project extension stage."),
                    ),
                    "evidence": "as supplied by the project extension.",
                    "severity": "project-defined.",
                }
            ),
            "findings": findings,
            "evidence_checked": checked,
        }
        all_findings.extend(findings)

    # Only the completeness findings run when that stage is selected; other
    # stages still receive the graph-derived findings they own.
    edits: list[dict[str, Any]] = []
    changed_files: list[str] = []
    if not report_only and all_findings:
        client = author_client
        if client is None:
            client = llm_author.AuthorClient(model=model, env=env)
        edits, changed_files = apply_editing_pass(
            root_path,
            all_findings,
            rule_set=rule_set,
            author_client=client,
            report_only=report_only,
        )
    elif report_only and all_findings:
        edits, changed_files = apply_editing_pass(
            root_path,
            all_findings,
            rule_set=rule_set,
            author_client=None,
            report_only=True,
        )

    by_severity: dict[str, int] = {"critical": 0, "major": 0, "minor": 0}
    by_stage: dict[str, int] = {}
    for finding in all_findings:
        by_severity[finding.get("severity", "major")] = (
            by_severity.get(finding.get("severity", "major"), 0) + 1
        )
        by_stage[finding["stage"]] = by_stage.get(finding["stage"], 0) + 1
    verdict_counts = {v: 0 for v in VERDICTS}
    for verdict in verdicts:
        verdict_counts[verdict["verdict"]] = verdict_counts.get(
            verdict["verdict"], 0
        ) + 1

    mode = "release" if release else ("report-only" if report_only else "edit")
    report: dict[str, Any] = {
        "metadata": {
            "skill": SKILL_NAME,
            "project_root": str(root_path),
            "mode": mode,
            "scope": scope_rel,
            "model": resolved_model,
            "stages": enabled_stages,
            "extension_present": rule_set.extension_present,
            "inventory_source": inventory.get("source"),
            "inventory_complete": inventory.get("complete"),
            "generated_at": now or datetime.now(UTC).isoformat(),
        },
        "stages": stage_results,
        "completeness": {
            "verdicts": verdicts,
            "project_docs": project_docs,
        },
        "link_graph": graph.as_dict(),
        "summary": {
            "findings": len(all_findings),
            "by_severity": by_severity,
            "by_stage": by_stage,
            "verdicts": verdict_counts,
        },
        "edits": edits,
        "changed": bool(changed_files),
        "changed_files": changed_files,
        "warnings": warnings,
    }
    if rule_set.prefix is not None:
        report["extension_prefix"] = rule_set.prefix
    if rule_set.postfix is not None:
        report["extension_postfix"] = rule_set.postfix
    return report


def render_work_item_summary(report: Mapping[str, Any]) -> str:
    """Render the review scope and findings summary recorded on a work item."""
    meta = report["metadata"]
    summary = report["summary"]
    scope = meta.get("scope") or ""
    scope_text = f"{scope}" if scope else "README.md (whole project)"
    severities = summary.get("by_severity", {})
    stages = summary.get("by_stage", {})
    verdicts = summary.get("verdicts", {})
    return (
        f"doc-review run — scope: {scope_text}; "
        f"stages: {', '.join(meta.get('stages', []))}; "
        f"mode: {meta.get('mode')}; "
        f"model: {meta.get('model', {}).get('model', 'unknown')}; "
        f"findings: {summary.get('findings', 0)} "
        f"(critical {severities.get('critical', 0)}, "
        f"major {severities.get('major', 0)}, "
        f"minor {severities.get('minor', 0)}); "
        "by stage: "
        + (", ".join(f"{k}={v}" for k, v in stages.items()) or "none")
        + "; capabilities: "
        + (
            ", ".join(f"{k}={v}" for k, v in verdicts.items() if v)
            or "none"
        )
    )


def record_run_on_work_item(
    work_item_id: str | None,
    report: Mapping[str, Any],
    *,
    wl_runner: Callable[[list[str]], Any] | None = None,
) -> str | None:
    """Record the review scope and findings summary on the work item.

    Only a comment is written (never a fingerprinted field). A report-only run
    with no associated work item records nothing.
    """
    if not work_item_id:
        return None
    summary = render_work_item_summary(report)
    run = wl_runner or _default_runner
    proc = run_wl_immutable(
        [
            "wl",
            "comment",
            "add",
            work_item_id,
            "--comment",
            summary,
            "--author",
            SKILL_NAME,
            "--json",
        ],
        runner=run,
    )
    if getattr(proc, "returncode", 0) != 0:
        raise DocReviewError(
            "Could not record the review summary on "
            f"{work_item_id}: {(getattr(proc, 'stderr', '') or '')[:300]}"
        )
    return summary


def render_text_report(report: Mapping[str, Any]) -> str:
    """Render a concise human-readable summary of *report*."""
    meta = report["metadata"]
    summary = report["summary"]
    lines = [
        f"=== {SKILL_NAME} report ({meta['mode']}) ===",
        f"Project: {meta['project_root']}",
        f"Scope: {meta.get('scope') or 'README.md (whole project)'}",
        f"Model: {meta['model']['model']} (source: {meta['model']['source']})",
        f"Stages: {', '.join(meta['stages'])}",
        (
            f"Findings: {summary['findings']} "
            f"(critical {summary['by_severity'].get('critical', 0)}, "
            f"major {summary['by_severity'].get('major', 0)}, "
            f"minor {summary['by_severity'].get('minor', 0)})"
        ),
    ]
    verdicts = summary.get("verdicts", {})
    lines.append(
        "Capabilities: "
        + ", ".join(f"{k}={v}" for k, v in verdicts.items())
    )
    for stage, data in report["stages"].items():
        lines.append(f"[{stage}] {len(data['findings'])} finding(s)")
        for finding in data["findings"][:10]:
            lines.append(
                f"  - {finding['severity']} {finding['rule_id']} "
                f"{finding['file']}:{finding['line']} — {finding['message']}"
            )
        if len(data["findings"]) > 10:
            lines.append(
                f"  ... and {len(data['findings']) - 10} more finding(s)"
            )
    if report.get("changed_files"):
        lines.append("Changed files: " + ", ".join(report["changed_files"]))
    else:
        lines.append("No documentation changes made.")
    if report.get("commit"):
        lines.append(f"Commit: {report['commit']['hash']}")
    if report.get("push") and report["push"].get("pushed"):
        lines.append(f"Pushed to: {report['push'].get('branch', 'dev')}")
    if report.get("warnings"):
        for warning in report["warnings"]:
            lines.append(f"Warning: {warning}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="doc_review.py",
        description="Staged documentation review with in-place rewriting.",
    )
    parser.add_argument(
        "work_item_id",
        nargs="?",
        help="Work item to associate with the review (created when omitted).",
    )
    parser.add_argument(
        "--report-only",
        "--dry-run",
        dest="report_only",
        action="store_true",
        help="Assess only; document proposed edits without writing them.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the machine-readable report as JSON.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Override the author model (default Local Proxy/author).",
    )
    parser.add_argument(
        "--release",
        action="store_true",
        help=(
            "Release mode: commit docs on the ship checkout without a "
            "worktree (the one release-authorised exception) and refuse any "
            "work-item title/description/AC mutation."
        ),
    )
    parser.add_argument(
        "--stages",
        default=None,
        help=f"Comma-separated subset of stages ({', '.join(STAGE_IDS)}).",
    )
    parser.add_argument(
        "--inventory-file",
        default=None,
        help="Manual capability inventory JSON when auto-discovery suffices not.",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="Project root to review (default: current directory).",
    )
    parser.add_argument(
        "--path",
        "--scope",
        dest="scope",
        default=None,
        help=(
            "Narrow the review to a named Markdown document or a subtree "
            "directory (default: the whole project from README.md)."
        ),
    )
    parser.add_argument(
        "--no-commit",
        action="store_true",
        help="Apply edits without committing (local experimentation only).",
    )
    parser.add_argument(
        "--parent-branch",
        default="dev",
        help="Parent branch for the implementation worktree (default dev).",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    wl_runner: Callable[[list[str]], Any] | None = None,
    git_runner: Callable[[list[str]], Any] | None = None,
    worktree_runner: Callable[[list[str]], Any] | None = None,
    author_client: Any | None = None,
    env: Mapping[str, str] | None = None,
    status_lifecycle_factory: Callable[..., Any] | None = None,
    now: str | None = None,
) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE

    root = Path(args.root).resolve()
    stages = (
        [s.strip() for s in args.stages.split(",") if s.strip()]
        if args.stages
        else None
    )
    mode_report_only = bool(args.report_only)
    release = bool(args.release)

    work_item_id: str | None = args.work_item_id
    created_item = False
    try:
        if not mode_report_only:
            work_item_id, created_item = associate_work_item(
                work_item_id,
                release=release,
                wl_runner=wl_runner,
                scope=args.scope,
                repo_root=root,
            )
            ensure_worktree(
                root, work_item_id or "UNKNOWN", release=release, runner=worktree_runner
            )
            if not release:
                # Refuse edits in the main checkout even if the worktree helper
                # was injected.
                pass

        lifecycle_cm = None
        if work_item_id and not mode_report_only:
            factory = status_lifecycle_factory or StatusLifecycle
            lifecycle_cm = factory(
                work_item_id,
                assignee=SKILL_NAME,
                target_stage="in_review",
                restore_on_exit=created_item,
                runner=wl_runner,
            )

        if lifecycle_cm is not None:
            with lifecycle_cm:
                report = run_review(
                    root,
                    stages=stages,
                    model=args.model,
                    env=env,
                    report_only=mode_report_only,
                    release=release,
                    scope=args.scope,
                    inventory_file=args.inventory_file,
                    author_client=author_client,
                    now=now,
                )
        else:
            report = run_review(
                root,
                stages=stages,
                model=args.model,
                env=env,
                report_only=mode_report_only,
                release=release,
                scope=args.scope,
                inventory_file=args.inventory_file,
                author_client=author_client,
                now=now,
            )

        report["work_item"] = (
            {"id": work_item_id, "created": created_item}
            if work_item_id
            else None
        )

        if (
            not mode_report_only
            and not args.no_commit
            and report.get("changed_files")
            and work_item_id
        ):
            outcome = commit_and_push(
                root,
                report["changed_files"],
                work_item_id,
                release=release,
                git_runner=git_runner,
            )
            report["commit"] = outcome["commit"]
            report["push"] = outcome["push"]
            commit = outcome["commit"]
            if commit:
                # Record the commit hash as a comment (never a field mutation).
                run = wl_runner or _default_runner
                run_wl_immutable(
                    [
                        "wl",
                        "comment",
                        "add",
                        work_item_id,
                        "--comment",
                        (
                            "doc-review: committed documentation changes "
                            f"({commit['hash']})"
                        ),
                        "--author",
                        SKILL_NAME,
                        "--json",
                    ],
                    runner=run,
                )

        # Idempotency: a clean re-run (no findings, no changes) records
        # nothing, so a second pass over an unchanged tree leaves the work
        # item untouched.
        if work_item_id and (
            report["summary"]["findings"] or report.get("changed_files")
        ):
            record_run_on_work_item(work_item_id, report, wl_runner=wl_runner)

        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(render_text_report(report))
        return EXIT_OK
    except (DocReviewError, llm_author.AuthorError, WorklogMutationRefused) as exc:
        if args.json:
            print(json.dumps({"success": False, "error": str(exc)}, indent=2))
        else:
            print(f"doc-review failed: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
