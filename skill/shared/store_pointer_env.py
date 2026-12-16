"""Worklog store-pointer environment scrubbing for test subprocesses.

``WL_WORKLOG_DIR`` is a **store pointer**: the ``wl`` CLI (and
``shared.project_name``) honour it over cwd-based store discovery. A driven
child session exports it (``implement.py drive``'s child-env injection,
SA-0MWROFAG800719G4) so a plain ``wl`` call reaches the child's owning store.
That pointer must NOT reach the test subprocesses the child's dev-push
full-suite gate spawns: fresh-repo/temp-project fixtures rely on cwd-based
discovery, and an inherited pointer redirects them at the host project's
store (SA-0MXPLVKQA000GLNA).

This helper is the single shared choke point for that scrub, layered over the
repository-override scrub (``shared.git_sandbox.scrub_repository_overrides``)
by every production path that spawns a test subprocess
(``test_runner.subprocess_env_with_scrubbed_overrides``). The scrub applies to
the **test subprocess environment only** — the driven child session itself
keeps the variable for its own ``wl`` store resolution.

The helper is deliberately stdlib-only and loadable by file location, mirroring
``shared.git_sandbox``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

#: Environment variables that redirect Worklog store resolution. Git has
#: ``GIT_DIR`` & co. (``shared.git_sandbox``); this is the worklog-store
#: equivalent — a leaked value makes an otherwise-hermetic fixture resolve the
#: pointed-at store instead of its own temp-dir store.
STORE_POINTER_ENV_VARS: tuple[str, ...] = (
    "WL_WORKLOG_DIR",
)


def scrub_store_pointers(
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a copy of *env* with every store-pointer variable removed.

    Args:
        env: Mapping to scrub (defaults to ``os.environ``). Neither the input
            mapping nor ``os.environ`` is mutated.

    Returns:
        A new ``dict`` containing every entry of *env* except the names in
        :data:`STORE_POINTER_ENV_VARS`.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    cleaned = dict(source)
    for name in STORE_POINTER_ENV_VARS:
        cleaned.pop(name, None)
    return cleaned


def store_pointer_vars_present(
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Return the store-pointer variable names present in *env*.

    Used by the runner diagnostics (which name the scrubbed variables, never
    their values — a pointer reveals a project layout). Defaults to
    ``os.environ``.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    return tuple(name for name in STORE_POINTER_ENV_VARS if name in source)
