"""Fixtures and fake subprocess runners for the acceptance-criteria table.

Contract owner: **SA-0MWY74267003UVSD** (AC table fixtures and fake runner),
a child of the epic **SA-0MWXFFD9N0050SP5** (skills read the AC table).

Why this module exists
----------------------
Acceptance criteria are moving out of the ``## Acceptance Criteria`` prose
section of a work item description and into the worklog
``acceptance_criteria`` table, read through ``wl ac show <id> --json``
(producer: ContextHub ``WL-0MWXBHODR002ZLJG``). Every downstream skills
migration must be tested against **both** store states:

* a **migrated** store, where ``wl ac`` returns structured rows, and
* a **pre-migration** store, where ``wl ac`` fails (unknown subcommand,
  non-JSON output or a non-zero exit) and consumers must fall back to the
  description prose.

These fixtures reproduce both states deterministically and **never spawn the
real ``wl`` binary**. The exact CLI JSON shape is pinned by the producer's
``CLI.md``; this module mirrors it so downstream tests keep passing while the
upstream contract stabilises.

CLI JSON shape (``wl ac show <id> --json``)
-------------------------------------------
::

    {
      "success": true,
      "workItemId": "SA-0MWY74267003UVSD",
      "count": 2,
      "criteria": [
        {
          "id": "SA-A0001",
          "workItemId": "SA-0MWY74267003UVSD",
          "position": 0,
          "text": "The build is green",
          "status": "met",
          "originalText": null,
          "modificationJustification": null
        }
      ]
    }

``status`` is one of ``met``, ``unmet``, ``partial`` or ``modified``. A
``modified`` row carries the pre-change wording in ``originalText`` and the
reason for the change in ``modificationJustification``. The work-item
description for this slice names those reader-level fields
``original_text`` and ``justification``; :func:`reader_row` maps the CLI row
onto exactly those names (the producer's serialised names are camelCase, so
mapping is required rather than optional).

Published vocabulary
--------------------
* store states — :data:`MIGRATED`, and the pre-migration failure modes
  :data:`UNKNOWN_SUBCOMMAND`, :data:`NON_JSON`, :data:`NONZERO_EXIT`
  (collected in :data:`PRE_MIGRATION_MODES`);
* criterion statuses — ``met``, ``unmet``, ``partial``, ``modified``.

Runner injection points
-----------------------
Both consumers take an optional ``runner`` callable of the shape
``runner(cmd: Sequence[str]) -> subprocess.CompletedProcess`` (an object with
``stdout``, ``stderr`` and ``returncode`` attributes):

* ``skill/shared/tree_coverage.py`` — every ``_execute_subprocess`` caller
  accepts ``runner=`` (``extract_acs_from_item``, ``run_coverage_review``, …);
* ``skill/audit/scripts/audit_runner.py`` — ``_run_wl(runner, cmd)`` and the
  helpers that thread a ``Runner`` through a run.

:class:`FakeAcTableRunner` implements that contract and tolerates the
``--worklog-dir <path>`` flag that ``audit_runner._run_wl`` (and
``tree_coverage``'s ``resolve_worklog_flags``) inject, so the same fixture
works at both injection points. :func:`wire_ac_fixtures` wraps an existing
fake runner so a test can add AC behaviour without rewriting it.

Usage
-----
::

    from shared.tests.ac_table_fixtures import (
        NON_JSON, FakeAcTableRunner, make_migrated_runner,
        make_pre_migration_runner, reader_row,
    )

    # Migrated store: a structured row per criterion.
    runner = make_migrated_runner("SA-0MWY74267003UVSD")  # default statuses
    payload = runner(["wl", "ac", "show", "SA-0MWY74267003UVSD", "--json"])
    rows = [reader_row(row) for row in json.loads(payload.stdout)["criteria"]]

    # Pre-migration store: ``wl ac`` fails, prose stays readable.
    runner = make_pre_migration_runner(NON_JSON)
    runner.set_description("SA-0MWY74267003UVSD", "## Acceptance Criteria\n- A\n- B\n")
    assert extract_acs_from_item("SA-0MWY74267003UVSD", runner=runner) == ["A", "B"]

Testing rules (``skill/shared/test-writing-guidelines.md``)
-----------------------------------------------------------
The fixtures return the *genuine* subprocess attribute surface and drive the
**production** readers through their real injection points; no test
re-implements reader logic (no Self-Referential Simulations). Each fixture is
deterministic, in-memory and fast — no real CLI, no worklog store, no network.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

# ---------------------------------------------------------------------------
# Published vocabulary
# ---------------------------------------------------------------------------

#: A store that has run the AC back-fill: ``wl ac show`` returns rows.
MIGRATED = "migrated"

#: Pre-migration failure mode: the installed ``wl`` predates the ``ac``
#: command, so it prints ``error: unknown command 'ac'`` on stderr and exits
#: non-zero.
UNKNOWN_SUBCOMMAND = "unknown_subcommand"

#: Pre-migration failure mode: the command prints human-readable prose (not
#: JSON) on stdout and exits zero — the shape a pre-``ac`` CLI produces when a
#: global fallback swallows the unknown subcommand.
NON_JSON = "non_json"

#: Pre-migration failure mode: a JSON error payload on stdout with a non-zero
#: exit code (``{"success": false, "error": ...}``).
NONZERO_EXIT = "nonzero_exit"

#: Every pre-migration failure mode a reader must fall back from.
PRE_MIGRATION_MODES = (UNKNOWN_SUBCOMMAND, NON_JSON, NONZERO_EXIT)

#: The status vocabulary of an acceptance-criterion row.
AC_STATUSES = ("met", "unmet", "partial", "modified")

#: Default work-item id used when a fixture is built without one.
DEFAULT_WORK_ITEM_ID = "SA-0ACFIXTURE0001"


# ---------------------------------------------------------------------------
# Completed-process stand-in
# ---------------------------------------------------------------------------


class FakeCompletedProcess:
    """Minimal stand-in for :class:`subprocess.CompletedProcess`.

    Exposes exactly the attribute surface both runner contracts read:
    ``stdout``, ``stderr`` and ``returncode``.
    """

    def __init__(
        self,
        stdout: str = "{}",
        returncode: int = 0,
        stderr: str = "",
    ) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"FakeCompletedProcess(returncode={self.returncode!r}, "
            f"stdout={self.stdout!r}, stderr={self.stderr!r})"
        )


# ---------------------------------------------------------------------------
# AC row / payload fixtures
# ---------------------------------------------------------------------------


def ac_row(
    text: str,
    position: int,
    *,
    status: str = "unmet",
    work_item_id: str = DEFAULT_WORK_ITEM_ID,
    row_id: str | None = None,
    original_text: str | None = None,
    justification: str | None = None,
) -> dict[str, Any]:
    """Build one criterion row in the ``wl ac show`` CLI shape.

    ``status`` must be one of :data:`AC_STATUSES`. A ``modified`` row requires
    both ``original_text`` and ``justification``; every other row carries
    ``None`` for both (matching the producer). ``row_id`` defaults to
    ``<prefix>-A<position+1>``.
    """
    if status not in AC_STATUSES:
        raise ValueError(
            f"invalid AC status {status!r}; expected one of {AC_STATUSES}"
        )
    if status == "modified":
        if not original_text or not justification:
            raise ValueError(
                "a 'modified' AC row requires both original_text and justification"
            )
    else:
        original_text = None
        justification = None

    if row_id is None:
        prefix = work_item_id.split("-", 1)[0]
        row_id = f"{prefix}-A{position + 1:04d}"

    return {
        "id": row_id,
        "workItemId": work_item_id,
        "position": position,
        "text": text,
        "status": status,
        "originalText": original_text,
        "modificationJustification": justification,
    }


def default_criteria(work_item_id: str = DEFAULT_WORK_ITEM_ID) -> list[dict[str, Any]]:
    """Return one row per status: ``met``, ``unmet``, ``partial``, ``modified``.

    The ordered set exercises every status the reader must understand, so a
    downstream test can use it as a smoke fixture without inventing wording.
    The ``modified`` row carries both modification fields.
    """
    return [
        ac_row(
            "The build is green",
            0,
            status="met",
            work_item_id=work_item_id,
        ),
        ac_row(
            "The full suite is green on dev",
            1,
            status="unmet",
            work_item_id=work_item_id,
        ),
        ac_row(
            "The documentation is updated",
            2,
            status="partial",
            work_item_id=work_item_id,
        ),
        ac_row(
            "Scope narrowed to the CLI only",
            3,
            status="modified",
            work_item_id=work_item_id,
            original_text="The documentation and the CLI are both updated",
            justification="Docs move to the follow-on slice",
        ),
    ]


def migrated_payload(
    work_item_id: str = DEFAULT_WORK_ITEM_ID,
    criteria: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the full ``wl ac show <id> --json`` payload for a migrated store.

    ``criteria`` defaults to :func:`default_criteria`. ``count`` always matches
    the rows, and the rows are returned in the caller's order (the CLI orders
    by ``position``; fixtures are expected to supply them that way).
    """
    rows = list(default_criteria(work_item_id) if criteria is None else criteria)
    return {
        "success": True,
        "workItemId": work_item_id,
        "count": len(rows),
        "criteria": rows,
    }


def reader_row(cli_row: dict[str, Any]) -> dict[str, Any]:
    """Map a CLI row onto the reader-level field names the skills use.

    ``originalText`` becomes ``original_text`` and
    ``modificationJustification`` becomes ``justification``; ``workItemId``
    becomes ``work_item_id``. The CLI's field names are preserved by the
    fixture (:func:`ac_row`) because that is what ``wl`` actually emits; a
    reader normalises them, and this helper is the shared definition of the
    normalised shape.
    """
    return {
        "id": cli_row.get("id"),
        "text": cli_row.get("text"),
        "position": cli_row.get("position"),
        "status": cli_row.get("status"),
        "original_text": cli_row.get("originalText"),
        "justification": cli_row.get("modificationJustification"),
        "work_item_id": cli_row.get("workItemId"),
    }


# ---------------------------------------------------------------------------
# Pre-migration failure fixtures
# ---------------------------------------------------------------------------


def pre_migration_response(mode: str) -> FakeCompletedProcess:
    """Return the process a pre-migration store produces for ``wl ac``.

    * :data:`UNKNOWN_SUBCOMMAND` — stderr ``error: unknown command 'ac'``,
      exit 1, empty stdout (the real pre-``ac`` CLI behaviour).
    * :data:`NON_JSON` — human-readable stdout, exit 0.
    * :data:`NONZERO_EXIT` — JSON error payload on stdout, exit 1.

    Raises :class:`ValueError` for an unknown mode.
    """
    if mode == UNKNOWN_SUBCOMMAND:
        return FakeCompletedProcess(
            stdout="",
            returncode=1,
            stderr="error: unknown command 'ac'\n",
        )
    if mode == NON_JSON:
        return FakeCompletedProcess(
            stdout=(
                "No acceptance criteria table found for this store.\n"
                "Run 'wl doctor upgrade' to migrate it.\n"
            ),
            returncode=0,
            stderr="",
        )
    if mode == NONZERO_EXIT:
        return FakeCompletedProcess(
            stdout=json.dumps(
                {"success": False, "error": "Unknown argument: ac"}
            ),
            returncode=1,
            stderr="",
        )
    raise ValueError(
        f"unknown pre-migration mode {mode!r}; expected one of {PRE_MIGRATION_MODES}"
    )


# ---------------------------------------------------------------------------
# Fake subprocess runner
# ---------------------------------------------------------------------------

#: Matches a work-item id such as ``SA-0MWY74267003UVSD``.
_WORK_ITEM_ID_RE = re.compile(r"^[A-Z][A-Z0-9]{1,}-[A-Za-z0-9]+$")


def _strip_global_flags(cmd: Sequence[str]) -> list[str]:
    """Drop ``--worklog-dir <path>`` pairs that callers inject into ``wl``.

    Both injection points may prepend the flag (``audit_runner._run_wl`` always
    resolves one; ``tree_coverage`` adds one outside a worklog root), so the
    fake must be indifferent to it.
    """
    tokens = [str(token) for token in cmd]
    stripped: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--worklog-dir" and index + 1 < len(tokens):
            index += 2
            continue
        if token.startswith("--worklog-dir="):
            index += 1
            continue
        stripped.append(token)
        index += 1
    return stripped


def _find_work_item_id(tokens: Sequence[str]) -> str | None:
    for token in tokens:
        if _WORK_ITEM_ID_RE.match(token):
            return token
    return None


def _coerce_response(value: Any) -> FakeCompletedProcess:
    """Turn a registered dict/list into a JSON success response."""
    if isinstance(value, FakeCompletedProcess):
        return value
    return FakeCompletedProcess(json.dumps(value), 0, "")


class FakeAcTableRunner:
    """In-memory ``wl`` runner with migrated and pre-migration AC behaviour.

    The callable contract is ``runner(cmd) -> FakeCompletedProcess`` — the one
    ``tree_coverage._execute_subprocess`` and ``audit_runner._run_wl`` accept —
    so tests inject it directly and never spawn the real ``wl`` binary.

    Behaviour for ``wl ac show <id> --json``:

    * ``mode=MIGRATED`` — the registered rows for ``<id>`` (an item with no
      registered rows yields ``count: 0`` and an empty ``criteria`` list, the
      legitimate "migrated store, no AC rows for this item" state);
    * any :data:`PRE_MIGRATION_MODES` value — the matching failure response.

    Non-``ac`` commands are answered from the small in-memory store
    (:meth:`set_description`, :meth:`set_children`, :meth:`set_dependencies`,
    :meth:`register`) so a pre-migration store is still fully readable through
    ``wl show`` — that is what makes the prose-fallback test realistic.
    """

    def __init__(self, mode: str = MIGRATED) -> None:
        self.mode = mode
        self._criteria: dict[str, list[dict[str, Any]]] = {}
        self._descriptions: dict[str, str] = {}
        self._children: dict[str, list[dict[str, Any]]] = {}
        self._dependencies: dict[str, list[dict[str, Any]]] = {}
        self._responses: dict[str, Any] = {}
        #: Every stripped command the runner received, in call order.
        self.calls: list[list[str]] = []
        #: Every command exactly as received (including injected flags).
        self.raw_calls: list[list[str]] = []

    # -- store construction -------------------------------------------------

    def set_criteria(
        self,
        work_item_id: str,
        criteria: Sequence[dict[str, Any]] | None = None,
    ) -> None:
        """Register the AC rows for a migrated-store item (defaults if None)."""
        self._criteria[work_item_id] = list(
            default_criteria(work_item_id) if criteria is None else criteria
        )

    def set_description(self, work_item_id: str, description: str) -> None:
        """Register the description returned by ``wl show <id> --json``."""
        self._descriptions[work_item_id] = description

    def set_children(
        self, work_item_id: str, children: Sequence[dict[str, Any]]
    ) -> None:
        """Register the item's direct children.

        They are returned by both ``wl list --parent <id> --json`` (the shape
        ``shared.tree_coverage._wl_show_children`` reads) and
        ``wl show <id> --children --json`` (the legacy descendant form).
        """
        self._children[work_item_id] = list(children)

    def set_dependencies(
        self, work_item_id: str, dependencies: Sequence[dict[str, Any]]
    ) -> None:
        """Register the rows returned by ``wl dep list <id> --json``."""
        self._dependencies[work_item_id] = list(dependencies)

    def register(self, key: str, value: Any) -> None:
        """Register a raw response (dict/list or :class:`FakeCompletedProcess`).

        ``key`` is ``<command>:<work item id>`` (``show``, ``show:children``,
        ``dep:list``). The ``ac`` command is controlled by :attr:`mode` and
        :meth:`set_criteria` instead.
        """
        self._responses[key] = value

    # -- runner contract ----------------------------------------------------

    def __call__(self, cmd: Sequence[str]) -> FakeCompletedProcess:
        self.raw_calls.append([str(token) for token in cmd])
        tokens = _strip_global_flags(cmd)
        self.calls.append(list(tokens))
        work_item_id = _find_work_item_id(tokens)

        if "ac" in tokens:
            return self._ac_response(tokens, work_item_id)

        key = _response_key(tokens)
        if key is not None and work_item_id is not None:
            full_key = f"{key}:{work_item_id}"
            if full_key in self._responses:
                return _coerce_response(self._responses[full_key])
            if key == "show:children" and work_item_id in self._children:
                return _coerce_response(
                    {"success": True, "children": self._children[work_item_id]}
                )
            if key == "show" and work_item_id in self._descriptions:
                return _coerce_response(
                    {
                        "success": True,
                        "workItem": {
                            "id": work_item_id,
                            "description": self._descriptions[work_item_id],
                        },
                    }
                )
            if key == "dep:list":
                return _coerce_response(
                    {
                        "success": True,
                        "dependencies": self._dependencies.get(work_item_id, []),
                    }
                )
            if key == "list:parent":
                return _coerce_response(
                    {
                        "success": True,
                        "workItems": self._children.get(work_item_id, []),
                    }
                )
            if key == "show:children":
                return _coerce_response({"success": True, "children": []})
            if key == "show":
                return _coerce_response(
                    {"success": True, "workItem": {"id": work_item_id, "description": ""}}
                )

        return FakeCompletedProcess(
            stdout="{}",
            returncode=1,
            stderr=f"fake wl runner: unhandled command {list(tokens)!r}\n",
        )

    def _ac_response(
        self, tokens: Sequence[str], work_item_id: str | None
    ) -> FakeCompletedProcess:
        if self.mode != MIGRATED:
            return pre_migration_response(self.mode)
        if work_item_id is None:
            return FakeCompletedProcess(
                stdout=json.dumps(
                    {"success": False, "error": "Missing work item id"}
                ),
                returncode=1,
                stderr="",
            )
        rows = self._criteria.get(work_item_id, [])
        return FakeCompletedProcess(
            stdout=json.dumps(
                {
                    "success": True,
                    "workItemId": work_item_id,
                    "count": len(rows),
                    "criteria": list(rows),
                }
            ),
            returncode=0,
            stderr="",
        )


def _response_key(tokens: Sequence[str]) -> str | None:
    """Classify a ``wl`` command as a readable store query.

    Recognised keys are ``show``, ``show:children``, ``list:parent`` (direct
    children, the form ``_wl_show_children`` uses) and ``dep:list``.
    """
    if "dep" in tokens and "list" in tokens:
        return "dep:list"
    if "list" in tokens and "--parent" in tokens:
        return "list:parent"
    if "show" in tokens:
        return "show:children" if "--children" in tokens else "show"
    return None


# ---------------------------------------------------------------------------
# Factory / wiring helpers
# ---------------------------------------------------------------------------


def make_migrated_runner(
    work_item_id: str = DEFAULT_WORK_ITEM_ID,
    criteria: Sequence[dict[str, Any]] | None = None,
) -> FakeAcTableRunner:
    """Return a runner whose ``wl ac show`` returns migrated rows.

    ``criteria`` defaults to :func:`default_criteria`. Pass ``[]`` explicitly
    for a migrated store whose item has no AC rows (the prose-fallback state).
    """
    runner = FakeAcTableRunner(mode=MIGRATED)
    runner.set_criteria(work_item_id, criteria)
    return runner


def make_pre_migration_runner(
    mode: str = UNKNOWN_SUBCOMMAND,
    work_item_id: str = DEFAULT_WORK_ITEM_ID,
    description: str | None = None,
) -> FakeAcTableRunner:
    """Return a runner that fails ``wl ac`` the way an un-upgraded store does.

    ``description`` (when given) is what ``wl show <id> --json`` returns, so a
    reader test can prove the prose fallback still yields criteria.
    """
    if mode not in PRE_MIGRATION_MODES:
        raise ValueError(
            f"unknown pre-migration mode {mode!r}; expected one of {PRE_MIGRATION_MODES}"
        )
    runner = FakeAcTableRunner(mode=mode)
    if description is not None:
        runner.set_description(work_item_id, description)
    return runner


def wire_ac_fixtures(
    base_runner: Any,
    *,
    work_item_id: str = DEFAULT_WORK_ITEM_ID,
    criteria: Sequence[dict[str, Any]] | None = None,
    mode: str = MIGRATED,
) -> Any:
    """Wrap *base_runner* so ``wl ac`` is answered by the AC fixtures.

    ``base_runner`` is any runner callable (for example the ``_FakeWlRunner``
    in ``test_tree_coverage.py``). Commands containing ``ac`` go to a
    :class:`FakeAcTableRunner`; every other command is delegated to
    ``base_runner`` unchanged, so an existing fake keeps answering
    ``wl show`` / ``wl dep`` and only gains AC behaviour. Returns the wrapped
    callable — usable at both the ``tree_coverage`` and ``audit_runner``
    ``runner=`` injection points.
    """
    ac_runner = (
        make_migrated_runner(work_item_id, criteria)
        if mode == MIGRATED
        else make_pre_migration_runner(mode, work_item_id)
    )

    def wired(cmd: Sequence[str]) -> Any:
        if "ac" in _strip_global_flags(cmd):
            return ac_runner(cmd)
        return base_runner(cmd)

    return wired
