"""Shared writer/validator for the ``## Code Root`` work-item declaration.

:mod:`shared.code_root` answers "which repository delivers this work item?";
this module owns the other half of the contract — *producing* and *checking*
the declaration that reader consumes:

- :func:`should_ask_for_code_root` decides whether an item is cross-repo at
  all, so an in-repo interview is asked nothing extra;
- :func:`render_code_root_section` writes/updates the ``## Code Root`` section
  idempotently (never a duplicate section);
- :func:`carry_forward_code_root_declaration` keeps the declaration when a
  skill rewrites a description;
- :func:`validate_code_root_declaration` checks the declared path before an
  item is marked ``plan_complete``.

**One parser.** Every read and every validation goes through
:mod:`shared.code_root` — no second regex, no local precedence rules. The only
logic duplicated here is the section *terminator* rule (the line that ends a
declaration), which exists solely to locate the span a replacement rewrites;
:func:`render_code_root_section` round-trips through the shared reader so a
writer/reader divergence fails a test rather than shipping silently.

Stdlib-only and import-safe by file location, matching ``shared/code_root.py``
and ``shared/key_files.py``.
"""

from __future__ import annotations

import os
import re
import sys

# Ensure the ``shared`` package is importable regardless of cwd (same bootstrap
# as shared/tree_coverage.py: ``__file__`` points inside ``<skills>/shared/``).
_skill_dir = os.path.dirname(os.path.abspath(__file__))
_parent_dir = os.path.dirname(_skill_dir)  # .../<skills>/
if _parent_dir not in sys.path:
    sys.path.insert(0, _parent_dir)

from shared.code_root import (
    CODE_ROOT_HEADING_RE,
    extract_code_root_from_description,
    resolve_code_root,
)
from shared.key_files import extract_key_files_from_description

#: The canonical section heading written by :func:`render_code_root_section`.
SECTION_HEADING = "## Code Root"

#: Verdict reasons for :func:`should_ask_for_code_root`.
REASON_NO_KEY_FILES = "no_key_files"
REASON_IN_REPO = "in_repo"
REASON_KEY_FILES_OUTSIDE = "key_files_outside_checkout"
REASON_CHECKOUT_UNKNOWN = "checkout_unknown"

#: Carry-forward actions for :func:`carry_forward_code_root_declaration`.
ACTION_CARRIED_FORWARD = "carried_forward"
ACTION_UNCHANGED = "unchanged"
ACTION_NOTHING_TO_CARRY = "nothing_to_carry"
ACTION_CONFLICT = "conflict"

#: Verdict actions for :func:`validate_code_root_declaration`.
ACTION_PROCEED = "proceed"
ACTION_OPEN_QUESTION = "open_question"

#: The single high-signal question the interview asks (multiple choice, with
#: the explicit recommendation the shared interview contract requires). Kept
#: here so both skills ask the same question in the same words.
CODE_ROOT_QUESTION = (
    "Which repository delivers this work item's changes? "
    "**Recommended:** the repository that holds the Key Files listed above "
    "(absolute path). Other options: the worklog checkout `{checkout}`, or "
    "another checkout — give its absolute path."
)

# Mirrors the section-terminator rule in shared/code_root.py (a further heading
# or a standalone bold marker ends a declaration). Duplicated only to locate a
# span for replacement; the *value* rules are never re-implemented here.
_TERMINATOR_RE = re.compile(r"^#{1,6}[ \t]")


def _is_terminator(stripped: str) -> bool:
    """True when *stripped* ends a declaration section (shared/code_root rule)."""
    return bool(_TERMINATOR_RE.match(stripped)) or (
        stripped.startswith("**") and not stripped.startswith("- ")
    )


def _canonical_path(code_root: str) -> str:
    """Normalise *code_root* exactly as the shared reader would.

    The value is round-tripped through
    :func:`shared.code_root.extract_code_root_from_description` so the writer
    and the reader cannot disagree about decoration, ``~``/``$HOME`` expansion
    or trailing slashes. Only an absolute path can be written — a relative
    answer is refused here rather than stored for the plan gate to reject.
    """
    rendered = extract_code_root_from_description(
        f"{SECTION_HEADING}\n\n{code_root or ''}\n"
    )
    if not rendered:
        raise ValueError("code root must name a delivery checkout path")
    if not os.path.isabs(rendered):
        raise ValueError(f"code root must be an absolute path: {code_root!r}")
    return rendered


def should_ask_for_code_root(
    description: str | None, worklog_checkout: str | None
) -> dict:
    """Decide whether the interview must ask for the delivery checkout.

    An item is cross-repo when one of its Key Files cannot exist in the
    worklog checkout. Key Files are read with the shared
    :func:`shared.key_files.extract_key_files_from_description` parser; each
    entry is tested for existence inside *worklog_checkout* (absolute entries
    are tested as given, relative entries as checkout-relative).

    An item with no Key Files section — or with no checkout to compare
    against — is treated as in-repo and asked nothing: the interview never
    adds a question it cannot justify.
    """
    key_files = [entry for entry in extract_key_files_from_description(description or "") if entry]
    if not key_files:
        return {
            "ask": False,
            "reason": REASON_NO_KEY_FILES,
            "key_files": [],
            "outside": [],
        }
    if not worklog_checkout:
        return {
            "ask": False,
            "reason": REASON_CHECKOUT_UNKNOWN,
            "key_files": key_files,
            "outside": [],
        }
    outside = [
        entry
        for entry in key_files
        if not os.path.exists(os.path.join(str(worklog_checkout), entry))
    ]
    if outside:
        return {
            "ask": True,
            "reason": REASON_KEY_FILES_OUTSIDE,
            "key_files": key_files,
            "outside": outside,
        }
    return {
        "ask": False,
        "reason": REASON_IN_REPO,
        "key_files": key_files,
        "outside": [],
    }


def _declaration_section_span(description: str) -> tuple[int, int] | None:
    """Return the (start, end) character span of the existing declaration.

    *end* is the start of the terminating line (the next heading or bold
    marker), or the end of the description when the section runs to the end.
    ``None`` when no declaration is present.
    """
    match = CODE_ROOT_HEADING_RE.search(description)
    if match is None:
        return None
    body = description[match.end():]
    position = match.end()
    end = len(description)
    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        if stripped and _is_terminator(stripped):
            end = position
            break
        position += len(line)
    return match.start(), end


def render_code_root_section(description: str | None, code_root: str) -> dict:
    """Write *code_root* into *description* as the ``## Code Root`` section.

    Returns ``{"description", "changed", "action", "declared"}`` where action
    is ``"appended"`` (no declaration yet — the section is added),
    ``"replaced"`` (a different checkout was declared — the existing section
    is rewritten in place) or ``"unchanged"`` (the same checkout is declared —
    nothing is written).

    The section is placed at the end of the description when appended and
    stays where it was when replaced, so a declaration followed by further
    sections keeps its position. Re-running with the same answer never adds a
    duplicate section, and the result always reads back through
    :func:`shared.code_root.extract_code_root_from_description`.

    Raises:
        ValueError: If *code_root* is not an absolute path.
    """
    text = description or ""
    value = _canonical_path(code_root)
    span = _declaration_section_span(text)

    if span is None:
        return {
            "description": _join_blocks([text, f"{SECTION_HEADING}\n\n{value}"]),
            "changed": True,
            "action": "appended",
            "declared": value,
        }

    existing = extract_code_root_from_description(text)
    if existing == value:
        return {
            "description": text,
            "changed": False,
            "action": "unchanged",
            "declared": value,
        }

    start, end = span
    return {
        "description": _join_blocks(
            [text[:start], f"{SECTION_HEADING}\n\n{value}", text[end:]]
        ),
        "changed": True,
        "action": "replaced",
        "declared": value,
    }


def _join_blocks(blocks: list[str]) -> str:
    """Join non-empty blocks with a blank line and a trailing newline."""
    parts = [block.strip("\n") for block in blocks]
    return "\n\n".join(part for part in parts if part) + "\n"


def carry_forward_code_root_declaration(
    old_description: str | None, new_description: str | None
) -> dict:
    """Keep the ``## Code Root`` declaration across a description rewrite.

    Returns ``{"description", "changed", "action", "declared",
    "other_declared"}``. *action* is:

    - ``"nothing_to_carry"`` — the item declares no checkout (an in-repo item
      gains no section);
    - ``"unchanged"`` — the rewrite kept the same declaration;
    - ``"carried_forward"`` — the rewrite dropped it, so it is restored;
    - ``"conflict"`` — the rewrite declared a *different* checkout. The
      rewrite is returned untouched and the disagreement is reported for an
      Open Question rather than merged silently.

    An empty declaration carries nothing forward; the validation gate reports
    that case by name.
    """
    new_text = new_description or ""
    old_declared = extract_code_root_from_description(old_description or "")
    new_declared = extract_code_root_from_description(new_text)

    if not old_declared:
        return {
            "description": new_text,
            "changed": False,
            "action": ACTION_NOTHING_TO_CARRY,
            "declared": None,
            "other_declared": new_declared,
        }
    if new_declared == old_declared:
        return {
            "description": new_text,
            "changed": False,
            "action": ACTION_UNCHANGED,
            "declared": old_declared,
            "other_declared": new_declared,
        }
    if new_declared is None:
        rendered = render_code_root_section(new_text, old_declared)
        return {
            "description": rendered["description"],
            "changed": True,
            "action": ACTION_CARRIED_FORWARD,
            "declared": old_declared,
            "other_declared": None,
        }
    return {
        "description": new_text,
        "changed": False,
        "action": ACTION_CONFLICT,
        "declared": old_declared,
        "other_declared": new_declared,
    }


def validate_code_root_declaration(description: str | None) -> dict:
    """Validate the declared delivery checkout of *description*.

    Returns ``{"declared", "valid", "action", "code_root", "reason", "error",
    "source"}``. ``action`` is ``"proceed"`` when there is nothing to validate
    (no declaration — an in-repo item) or the declaration resolves, and
    ``"open_question"`` when the declared path is unusable — a named rejection
    from the shared reader, never a silent drop.

    The process environment is pinned empty for the resolution: a driven
    implement session exports ``IMPLEMENT_CODE_ROOT``, and an environment that
    outranked the declaration would pass an item whose declaration is broken.
    """
    declared = extract_code_root_from_description(description or "")
    if declared is None:
        return {
            "declared": False,
            "valid": True,
            "action": ACTION_PROCEED,
            "code_root": None,
            "reason": None,
            "error": None,
            "source": None,
        }

    # The *flag* rung is the shared reader's "validate this candidate" rung;
    # pinning the environment keeps it from masking the declaration.
    resolution = resolve_code_root(
        flag=declared, env="", description=description or ""
    )
    if resolution.get("code_root"):
        return {
            "declared": True,
            "valid": True,
            "action": ACTION_PROCEED,
            "code_root": resolution["code_root"],
            "reason": None,
            "error": None,
            "source": "declaration",
        }
    return {
        "declared": True,
        "valid": False,
        "action": ACTION_OPEN_QUESTION,
        "code_root": declared or None,
        "reason": resolution.get("reason"),
        "error": resolution.get("error"),
        "source": "declaration",
    }