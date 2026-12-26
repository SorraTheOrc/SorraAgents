"""Code Review skill scripts package (hyphenated compatibility path).

The importable implementation lives in ``skill/code_review/scripts/``
(``code_review.scripts.*``). ``create_quality_epics.py`` here is a thin
re-export shim over that canonical module (SA-0MWRQ8IJ1001JWJL); the other
handlers remain path-compatible copies for tests that load them by file.
"""
