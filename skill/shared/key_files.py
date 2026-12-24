"""Shared Key-Files parsing and dirty-path overlap checks.

One parser for the ``## Key Files`` section so every consumer agrees on what a
work item says it will touch: ``implement.py``'s dirty-tree classifier (the
safety gate that decides whether a dirty main checkout is attributable to the
item) and ``concurrent_actor.py``'s multi-candidate correlation (which ranks
candidate owners by overlap with a guard's offending paths,
SA-0MX0G2M2J006XYQV). Keeping one implementation means attribution and the
classifier can never disagree about an item's Key Files.

Stdlib-only and import-safe: the shared ``concurrent_actor`` helper is loaded
by file location, so this module must not depend on package context.
"""

from __future__ import annotations

import os
import re

# Matches ``## Key Files``, ``## Key Files (predicted)`` and the plan
# helper's ``**Key Files:**`` form (SA-0MV0NSOGE000OSMR).
KEY_FILES_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s*Key Files.*|\*\*Key Files:?\*\*.*)\s*$",
    re.MULTILINE | re.IGNORECASE,
)


def extract_key_files_from_description(description: str) -> list[str]:
    """Extract file paths from a work item description's Key Files section.

    Handles the heading variants seen across real work items — ``## Key
    Files``, ``## Key Files (predicted)`` and the plan helper's
    ``**Key Files:**`` form. Returns an empty list when no Key Files section
    is present; callers treat that as "relevance cannot be judged" and stay
    conservative (SA-0MV0NSOGE000OSMR).
    """
    if not description:
        return []
    match = KEY_FILES_HEADING_RE.search(description)
    if not match:
        return []
    files: list[str] = []
    for line in description[match.end():].splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # A redundant Key Files heading inside the section does not end it:
        # real descriptions carry both ``## Key Files`` and the plan
        # writer's ``**Key Files:**`` marker (WL-0MXN5KT25005APPB).
        if KEY_FILES_HEADING_RE.match(line):
            continue
        # A further markdown heading, or a standalone bold section marker,
        # ends the Key Files list.
        if re.match(r"^#{1,6}\s", stripped) or (
            stripped.startswith("**") and not stripped.startswith("- ")
        ):
            break
        backtick = re.search(r"`([^`]+)`", stripped)
        if backtick:
            candidate = backtick.group(1).strip()
        else:
            bullet = re.match(r"^[-*]\s+(\S+)", stripped)
            candidate = bullet.group(1) if bullet else ""
        if candidate:
            files.append(candidate)
    return files


def dirty_file_matches_key_files(dirty_path: str, key_files: list[str]) -> bool:
    """True when *dirty_path* plausibly overlaps one of *key_files*.

    Matching is deliberately generous (errs toward *relevant*, which keeps
    the conservative abort) — equality, directory-prefix containment in
    either direction, or a matching basename. This is agent-discretion
    encoded as a simple, deterministic overlap check; it is not a whitelist
    (SA-0MV0NSOGE000OSMR).
    """
    dirty = dirty_path.strip().lstrip("./")
    if not dirty:
        return False
    dirty_base = os.path.basename(dirty.rstrip("/"))
    for key in key_files:
        candidate = key.strip().lstrip("./")
        if not candidate:
            continue
        if dirty == candidate:
            return True
        if dirty.startswith(candidate.rstrip("/") + "/"):
            return True
        if candidate.startswith(dirty.rstrip("/") + "/"):
            return True
        if dirty_base and os.path.basename(candidate.rstrip("/")) == dirty_base:
            return True
    return False


def overlapping_paths(
    dirty_paths: list[str] | tuple[str, ...], key_files: list[str]
) -> list[str]:
    """The entries of *dirty_paths* that overlap *key_files* (order preserved).

    An empty result means the work item's Key Files do not explain the dirty
    paths, so the caller must not treat it as their owner.
    """
    return [
        path for path in dirty_paths
        if dirty_file_matches_key_files(path, key_files)
    ]
