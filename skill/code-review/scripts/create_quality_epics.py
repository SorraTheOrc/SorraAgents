#!/usr/bin/env python3
"""Compatibility shim for the canonical code-quality epic creator.

The single implementation lives in
``skill/code_review/scripts/create_quality_epics.py`` (importable as
``code_review.scripts.create_quality_epics``). This path used to be a drifted
copy of that module; per SA-0MWRQ8IJ1001JWJL it now re-exports the canonical
module so there is exactly one implementation of the identity dedupe and
re-validation logic.

Usage:
  python3 skill/code-review/scripts/create_quality_epics.py \\
      --findings '<json-array>' [--project-root <path>] [--dry-run]
"""
from __future__ import annotations

import sys
from pathlib import Path

_SKILLS_ROOT = Path(__file__).resolve().parents[2]
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

import code_review.scripts.create_quality_epics as _impl  # noqa: E402

for _name in dir(_impl):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_impl, _name)
del _name

if __name__ == "__main__":
    raise SystemExit(_impl.main())
