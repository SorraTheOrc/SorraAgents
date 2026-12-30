#!/usr/bin/env python3
"""Lightweight verifiable-acceptance-criteria lint (SA-0MY1K5AP50053DHL).

Acceptance criteria must state an **observable outcome or behaviour**. Three
common wording artefacts defeat that and caused repeated audit rejections
("whack-a-mole"):

* ``bare-path`` — the criterion is a file path, or a list of files to modify,
  so an untouched file looks like a partially unmet criterion;
* ``retired-symbol`` — the criterion requires a named code symbol to be
  removed/renamed/exist, which turns false after any refactor;
* ``red-first`` — "the test fails before implementation" phrasing, which is
  evidence of a test-first process, not a post-hoc observable criterion.

This module flags those rows. It is **advisory**: read-only, never mutates
the worklog, never gates closure. Use it at plan time (pre-completion) and
audit time (re-audit coordination) to reword offending rows before an audit
turns them into literal ``partial`` findings.

CLI (always JSON)::

    python3 skill/shared/ac_verifiability.py --text "<criterion>" [--text ...]
    python3 skill/shared/ac_verifiability.py --description-file <path>
    python3 skill/shared/ac_verifiability.py --work-item-id <id> [--worklog-dir DIR]
    [--fail-on-findings]   # exit 1 when any row is flagged (default exit 0)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path

#: Imported lazily so the lint works as a standalone script from any cwd.
fetch_acceptance_criteria = None  # type: ignore[assignment]
extract_acceptance_criteria = None  # type: ignore[assignment]

_MARKER_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_CHECKBOX_RE = re.compile(r"^\[[ xX~-]\]\s+")
_BACKTICK_SPAN_RE = re.compile(r"`([^`]+)`")

#: A trailing file extension such as ``.py`` / ``.tsx`` / ``.md``.
_FILE_EXTENSION_RE = re.compile(r"^[\w.@+-]+\.[A-Za-z][A-Za-z0-9]{0,5}$")

#: Words that may surround path tokens in a file-modification/list criterion.
_LIST_CONNECTOR_WORDS = frozenset({
    "a", "add", "added", "all", "and", "are", "be", "been", "both", "change",
    "changed", "create", "created", "delete", "deleted", "edit", "edited",
    "exist", "exists", "file", "files", "in", "is", "list", "lists", "modify",
    "modified", "must", "only", "or", "path", "paths", "present", "remove",
    "removed", "the", "touch", "touched", "update", "updated", "was", "were",
})

#: Wording that requires a symbol to be removed/renamed/gone.
_RETIREMENT_RE = re.compile(
    r"\b(?:"
    r"remov(?:e|es|ed|ing)|delet(?:e|es|ed|ing)|retir(?:e|es|ed|ing)"
    r"|renam(?:e|es|ed|ing)"
    r"|no\s+longer\s+(?:exists?|present|exported|defined|used|needed)"
    r"|does\s+not\s+exist|is\s+gone"
    r")\b",
    re.IGNORECASE,
)

#: A backticked code symbol (identifier, dotted/qualified name, call).
_SYMBOL_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:(?:\.|::|->)[A-Za-z_][A-Za-z0-9_]*)*(?:\(\))?$"
)

#: "test fails before implementation" / red-first phrasing.
_RED_FIRST_PATTERNS = (
    re.compile(r"\bred[-\s]?first\b", re.IGNORECASE),
    re.compile(r"\bfails?\s+before\s+(?:the\s+)?(?:implementation|fix|change|patch|code|feature)\b", re.IGNORECASE),
    re.compile(r"\btests?\s+fails?\s+before\b", re.IGNORECASE),
    re.compile(r"\b(?:every|each|all)\s+(?:new\s+)?tests?\s+fails?\b", re.IGNORECASE),
    re.compile(r"\bnew\s+tests?\s+fails?\b", re.IGNORECASE),
    re.compile(r"\bregression\s+tests?\s+fails?\b", re.IGNORECASE),
    re.compile(r"\btests?\s+fails?\s+(?:against|without|on)\s+(?:the\s+)?(?:current|existing|old)\b", re.IGNORECASE),
    re.compile(r"\bfails?\s+without\s+the\s+(?:change|fix|implementation|patch)\b", re.IGNORECASE),
    re.compile(r"\btests?\s+that\s+fails?\s+before\b", re.IGNORECASE),
)

_REASONS = {
    "bare-path": (
        "criterion is a file path or file-modification list; state the "
        "observable outcome/behaviour instead"
    ),
    "retired-symbol": (
        "criterion requires a named code symbol to be removed/renamed/present; "
        "state the observable behaviour that remains true after refactors"
    ),
    "red-first": (
        "criterion uses 'test fails before implementation' / red-first "
        "phrasing; record test-first evidence as a work-item comment instead"
    ),
}


def _strip_markers(text: str) -> str:
    """Strip list markers, checkboxes, surrounding whitespace/quotes."""
    stripped = text.strip()
    stripped = _MARKER_RE.sub("", stripped)
    stripped = _CHECKBOX_RE.sub("", stripped)
    return stripped.strip().strip("`").strip('"\'').strip()


def _is_path_token(token: str) -> bool:
    """True when *token* looks like a repository file or directory path."""
    tok = token.strip().strip("`'\"()[]{}")
    tok = tok.rstrip(".,;:!?")
    if not tok or any(ch.isspace() for ch in tok):
        return False
    if tok.startswith(("./", "../", "/")):
        return len(tok) > 2
    if "/" in tok:
        parts = [part for part in tok.strip("/").split("/") if part]
        if not parts:
            return False
        if token.rstrip().endswith("/"):
            return True
        return bool(_FILE_EXTENSION_RE.match(parts[-1]))
    return bool(_FILE_EXTENSION_RE.match(tok))


def _path_tokens(text: str) -> list[str]:
    """Extract path-like tokens (backticked or bare) in order, de-duplicated."""
    tokens: list[str] = []
    for span in _BACKTICK_SPAN_RE.findall(text):
        candidate = span.strip()
        if _is_path_token(candidate) and candidate not in tokens:
            tokens.append(candidate)
    without_spans = _BACKTICK_SPAN_RE.sub(" ", text)
    for raw in re.split(r"[\s,;]+", without_spans):
        candidate = raw.strip("\"'()[]{}.,;:!?")
        if candidate and _is_path_token(candidate) and candidate not in tokens:
            tokens.append(candidate)
    return tokens


def _is_bare_path_criterion(text: str) -> bool:
    stripped = _strip_markers(text)
    if not stripped or any(ch.isspace() for ch in stripped):
        return False
    return _is_path_token(stripped)


def _is_file_modification_list(text: str) -> bool:
    tokens = _path_tokens(text)
    if not tokens:
        return False
    remaining = text
    for token in sorted(tokens, key=len, reverse=True):
        remaining = remaining.replace(f"`{token}`", " ").replace(token, " ")
    words = [
        word for word in re.split(r"[^A-Za-z]+", remaining.lower()) if word
    ]
    return all(word in _LIST_CONNECTOR_WORDS for word in words)


def _has_retired_symbol(text: str) -> bool:
    if not _RETIREMENT_RE.search(text):
        return False
    for span in _BACKTICK_SPAN_RE.findall(text):
        candidate = span.strip()
        if _is_path_token(candidate):
            continue
        if _SYMBOL_RE.match(candidate):
            return True
    return False


def _has_red_first_phrasing(text: str) -> bool:
    return any(pattern.search(text) for pattern in _RED_FIRST_PATTERNS)


def lint_acceptance_criterion(text: str) -> list[dict[str, str]]:
    """Return the findings for one criterion text (empty when clean)."""
    findings: list[dict[str, str]] = []
    if not isinstance(text, str) or not text.strip():
        return findings
    if _is_bare_path_criterion(text) or _is_file_modification_list(text):
        findings.append({
            "rule": "bare-path",
            "reason": _REASONS["bare-path"],
        })
    if _has_retired_symbol(text):
        findings.append({
            "rule": "retired-symbol",
            "reason": _REASONS["retired-symbol"],
        })
    if _has_red_first_phrasing(text):
        findings.append({
            "rule": "red-first",
            "reason": _REASONS["red-first"],
        })
    return findings


def lint_acceptance_criteria(texts: Iterable[str]) -> list[dict[str, object]]:
    """Lint an ordered list of criteria, keeping each flagged row's index."""
    results: list[dict[str, object]] = []
    for index, text in enumerate(texts):
        for finding in lint_acceptance_criterion(text):
            results.append({
                "index": index,
                "text": text,
                **finding,
            })
    return results


def _import_tree_coverage() -> None:
    """Import the shared AC readers lazily (script mode needs sys.path help)."""
    global fetch_acceptance_criteria, extract_acceptance_criteria
    if fetch_acceptance_criteria is not None and extract_acceptance_criteria is not None:
        return
    skills_root = str(Path(__file__).resolve().parents[1])
    repo_root = str(Path(__file__).resolve().parents[2])
    if skills_root not in sys.path:
        sys.path.append(skills_root)
    if repo_root not in sys.path:
        sys.path.append(repo_root)
    from shared.tree_coverage import (
        extract_acceptance_criteria as _extract,
        fetch_acceptance_criteria as _fetch,
    )
    if fetch_acceptance_criteria is None:
        fetch_acceptance_criteria = _fetch
    if extract_acceptance_criteria is None:
        extract_acceptance_criteria = _extract


def _work_item_texts(work_item_id: str, worklog_dir: str | None) -> list[str]:
    _import_tree_coverage()
    assert fetch_acceptance_criteria is not None
    rows = fetch_acceptance_criteria(work_item_id, worklog_dir=worklog_dir)
    return [
        row.get("text", "")
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("text"), str)
    ]


def _description_texts(path: Path) -> list[str]:
    _import_tree_coverage()
    assert extract_acceptance_criteria is not None
    return extract_acceptance_criteria(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Flag acceptance criteria that are bare paths, retired-symbol "
            "requirements, or red-first phrasing (advisory, read-only)."
        ),
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--text", action="append",
        help="criterion text to lint (repeatable)",
    )
    source.add_argument(
        "--description-file",
        help="markdown file whose ## Acceptance Criteria section to lint",
    )
    source.add_argument(
        "--work-item-id",
        help="work item whose acceptance criteria to lint",
    )
    parser.add_argument(
        "--worklog-dir",
        help="explicit worklog directory for --work-item-id",
    )
    parser.add_argument(
        "--fail-on-findings", action="store_true",
        help="exit 1 when any criterion is flagged (default exit 0)",
    )
    args = parser.parse_args(argv)

    if args.text:
        texts = list(args.text)
        source_name = "text"
    elif args.description_file:
        texts = _description_texts(Path(args.description_file))
        source_name = "description"
    else:
        texts = _work_item_texts(args.work_item_id, args.worklog_dir)
        source_name = "work-item"

    findings = lint_acceptance_criteria(texts)
    payload = {
        "success": True,
        "ok": not findings,
        "source": source_name,
        "criteria_count": len(texts),
        "count": len(findings),
        "findings": findings,
    }
    print(json.dumps(payload, indent=2))
    if args.fail_on_findings and findings:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
