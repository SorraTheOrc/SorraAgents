"""Shared fixtures for the doc-review skill test suite.

``skill/doc-review`` is hyphenated so it is not a valid Python package name;
tests add its ``scripts/`` directory to ``sys.path`` and import the modules
directly, mirroring the ``skill-linter`` and ``agent-log-review`` convention.
"""

from __future__ import annotations

import sys
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _TESTS_DIR.parent / "scripts"
_SKILLS_ROOT = _TESTS_DIR.parents[1]
for _path in (str(_SCRIPTS_DIR), str(_TESTS_DIR), str(_SKILLS_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)
