"""Headless-safe extension allow-list for the audit and driven-child runners.

Parent epic SA-0MXXYFQ2A005MPIS (child SA-0MXXZO5Y200553MX): the headless
audit runner (``skill/audit/scripts/audit_runner.py``) and the implement-skill
driven-child spawners (``skill/implement/scripts/implement.py``) run Pi with
``--no-extensions`` so no extension-provided ``turn_end`` handler can trip
Pi core's boundary dispatch (SA-0MUY9PYBD009Y7J5). ``--no-extensions``
disables extension *discovery* only — a repeatable ``-e <path>`` still loads
a named extension explicitly — so both runners may carry a small, curated
allow-list without re-enabling discovery.

This module is the single shared definition of that allow-list:

- **ContextHub ``local-preference``**
  (``packages/tui/extensions/local-preference/index.ts``): sends the
  ``X-Local-Preference`` header from the ``HERDR_LOCAL_PREFERENCE`` knob,
  logs ``X-Local-Route`` decisions, and performs a bounded
  ``before_provider_request`` admission wait (``POST /llama/local/reserve``
  with ``dry_run: true``) so a ``local-preferred`` session waits out a
  refusal instead of failing with a 429. It registers **no** ``turn_end``
  hook and is fail-open when the knob is unset — with no knob the request
  path is byte-identical to a headerless session.
- **SorraAgents ``worktree_confinement``**
  (``skill/implement/extensions/worktree_confinement.ts``): the bundled
  pre-edit confinement extension, driven children only (its path is resolved
  by ``implement.py`` next to its own package, not here).

Resolution contract (pinned by the hermetic tests of SA-0MXXZNOOZ008QT6A):
the ``HERDR_CONTEXTHUB_ROOT`` environment variable names the ContextHub
checkout (the ``HERDR_BIN_PATH`` precedent — an env override, never a
host-dependent sibling-checkout guess). Everything here is **fail-open**:
when the variable is unset or the declared checkout lacks the extension
file, the ``-e`` flag is skipped (logged) and the caller's remaining
``--no-extensions`` isolation flags are preserved — a missing checkout is
never a hard failure.

Forbidden modules: a module that registers a ``turn_end`` handler (the
ContextHub ``Worklog`` recovery/leaked-tool-call extensions,
``proxy-sse-signals``) must never ride a headless child's ``-e`` flags; the
markers below name them for regression guards.

Admission-wait accounting: the extension's wait is bounded by
``HERDR_LOCAL_ADMISSION_MAX_WAIT_S`` (default 300 s) per provider request.
Runners must keep their stall/timeout budgets above that bound so an
admission wait is never misdiagnosed as a stall — see
:func:`resolve_admission_max_wait_seconds`.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path

LOG = logging.getLogger(__name__)

#: Environment variable naming the ContextHub checkout that carries the
#: allow-list extensions (the ``HERDR_BIN_PATH`` precedent).
CONTEXTHUB_ROOT_ENV = "HERDR_CONTEXTHUB_ROOT"

#: The local-preference extension's path relative to the checkout root.
LOCAL_PREFERENCE_RELATIVE_PATH = Path(
    "packages/tui/extensions/local-preference/index.ts"
)

#: The knob forwarded to children: when set to ``local-preferred`` in the
#: driving environment, the extension injects the ``X-Local-Preference``
#: header on every proxied request. Unset stays unset (fail-open: no header,
#: proxy default ``remote-ok``) — an empty value is never injected.
LOCAL_PREFERENCE_ENV = "HERDR_LOCAL_PREFERENCE"

#: Environment variable bounding the extension's per-request admission wait
#: (seconds), mirroring the ContextHub extension's own knob of the same
#: name. Runners keep their stall/timeout budgets above this bound.
ADMISSION_MAX_WAIT_ENV = "HERDR_LOCAL_ADMISSION_MAX_WAIT_S"

#: Default admission-wait bound (seconds), mirroring the ContextHub
#: extension's ``DEFAULT_ADMISSION_MAX_WAIT_S``.
DEFAULT_ADMISSION_MAX_WAIT_SECONDS = 300

#: Modules that register a ``turn_end`` handler and trigger the Pi headless
#: boundary crash — they must never ride a headless child's ``-e`` flags
#: (parent epic "Known hazard"; SA-0MUY9PYBD009Y7J5 incident context).
FORBIDDEN_HEADLESS_EXTENSION_MARKERS = (
    "Worklog",
    "proxy-sse-signals",
    "leaked-tool-call",
)


def resolve_local_preference_extension(
    env_map: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve the local-preference extension under the declared checkout.

    Args:
        env_map: Environment mapping to read (defaults to ``os.environ``).
            The variable names the checkout on the machine running the
            runner — the child environment is irrelevant to resolution.

    Returns:
        The resolved extension path, or ``None`` when the allow-list entry
        must be skipped (fail-open): the variable is unset, or the declared
        checkout does not contain the extension file. A skip is logged, never
        raised — the caller's ``--no-extensions`` isolation is preserved
        either way.
    """
    env = env_map if env_map is not None else os.environ
    root = (env.get(CONTEXTHUB_ROOT_ENV) or "").strip()
    if not root:
        LOG.debug(
            "%s is unset; skipping the local-preference -e flag "
            "(fail-open: no X-Local-Preference header from this runner).",
            CONTEXTHUB_ROOT_ENV,
        )
        return None
    candidate = Path(root) / LOCAL_PREFERENCE_RELATIVE_PATH
    if not candidate.is_file():
        LOG.warning(
            "Declared ContextHub checkout %s lacks the local-preference "
            "extension (%s); skipping the -e flag (fail-open).",
            root, candidate,
        )
        return None
    return candidate


def local_preference_extension_argv(
    env_map: Mapping[str, str] | None = None,
) -> list[str]:
    """The explicit ``-e`` argv pair for the local-preference extension.

    Returns:
        ``["-e", "<resolved path>"]`` when the extension resolves, and an
        empty list when it must be skipped (fail-open — see
        :func:`resolve_local_preference_extension`). The caller keeps
        ``--no-extensions`` and every other flag in place.
    """
    path = resolve_local_preference_extension(env_map)
    if path is None:
        return []
    return ["-e", str(path)]


def resolve_admission_max_wait_seconds(
    env_map: Mapping[str, str] | None = None,
) -> int:
    """Resolve the admission-wait bound (seconds) the extension defers by.

    Mirrors the ContextHub extension's knob: ``HERDR_LOCAL_ADMISSION_MAX_WAIT_S``
    bounds the total ``before_provider_request`` admission wait per provider
    request (default :data:`DEFAULT_ADMISSION_MAX_WAIT_SECONDS`). Runners use
    this bound to keep their stall/timeout budgets above the wait so an
    admission wait is never misdiagnosed as a stall.

    Args:
        env_map: Environment mapping to read (defaults to ``os.environ``).

    Returns:
        A positive number of seconds. An unset, invalid or non-positive value
        falls back to the default with a warning (fail-open).
    """
    env = env_map if env_map is not None else os.environ
    raw = (env.get(ADMISSION_MAX_WAIT_ENV) or "").strip()
    if not raw:
        return DEFAULT_ADMISSION_MAX_WAIT_SECONDS
    try:
        value = int(raw)
    except ValueError:
        LOG.warning(
            "Invalid %s value %r; using the default admission-wait bound "
            "(%d s).",
            ADMISSION_MAX_WAIT_ENV, raw, DEFAULT_ADMISSION_MAX_WAIT_SECONDS,
        )
        return DEFAULT_ADMISSION_MAX_WAIT_SECONDS
    if value <= 0:
        LOG.warning(
            "Non-positive %s value %r; using the default admission-wait "
            "bound (%d s).",
            ADMISSION_MAX_WAIT_ENV, raw, DEFAULT_ADMISSION_MAX_WAIT_SECONDS,
        )
        return DEFAULT_ADMISSION_MAX_WAIT_SECONDS
    return value