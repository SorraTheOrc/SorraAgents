#!/usr/bin/env python3
"""Shared status lifecycle helper for skills.

Provides a reusable context manager that manages work-item status and stage
transitions consistently across all skills (audit, implement, plan, etc.).

Usage::

    from shared.status_lifecycle import StatusLifecycle

    with StatusLifecycle(
        work_item_id,
        assignee="agent_name",
        target_stage="in_review",
    ) as ctx:
        # ... do work ...
        # On normal exit: status → completed
        # On exception: status → original value (rollback)

The helper is idempotent — safe to call when the work item is already in the
target state. It logs all transitions and raises exceptions on ``wl`` command
failures so callers can handle them explicitly.

Assignee release (release by default, any claim)
------------------------------------------------

A non-empty ``assignee`` is a scheduling hold (``wl next`` skips a held item),
so leaving an agent's claim behind after a run blocks re-dispatch. The helper
therefore **releases the assignee on every exit path by default** — the
successful (``completed``) exit, the exception/rollback exit and the
``restore_on_exit`` exit.

The release covers **any claim**, not only one the helper set itself: the
assignee observed on entry is captured, and a non-empty value is cleared on the
terminal transition. That closes the gap where an agent's pre-claim
(``AGENTS_GLOBAL.md`` step 1 claims *before* the skill runs) survived the
skill's own terminal transition (SA-0MW0F91KN004J06U). Every non-empty
assignee is released, including the producer identity ``Map``: the producer
decided that ``Map`` is not a persistent hold, and ``needsProducerReview`` is
the **only** persistent hold — represented by that flag, which a release never
clears (SA-0MW7QTAHW0030FGV). The predicate is shared with the session/abort
backstop and the stale-claim reaper
(``shared.claim_release.should_release_assignee``).

The same rule is enforced by :meth:`StatusLifecycle.update_status`, the single
choke point every skill's status write goes through. A **direct durable
write** — a prose-only skill such as ``plan``, intake's autoplan
advance, ``effort-and-risk``'s status restore — leaves the active-work state
without
entering the context manager, so it releases the observed claim too
(``release_assignee=None`` decides automatically; ``False`` preserves an
explicit caller decision). That is why a skill cannot reintroduce the hold by
reaching for the low-overhead helper instead of the context manager.

A caller that legitimately needs the hold to survive passes
``preserve_assignee_on_exit=True`` and says why in a comment. The legacy
``clear_assignee_on_exit`` flag is deprecated: it still parses, emits a
``DeprecationWarning`` and has no behavioural effect (release is already the
default), so two flags can never contradict each other.

For testing or custom runners, an injectable ``runner`` callable can be passed::

    def my_runner(cmd: list[str]) -> subprocess.CompletedProcess:
        ...

    with StatusLifecycle(id, runner=my_runner):
        ...

Worklog-dir resolution
----------------------

Skill scripts shell out to the ``wl`` CLI which resolves ``.worklog`` relative
to the caller's cwd. To work regardless of cwd, every ``wl`` invocation is
routed through :func:`run_wl` (or the lower-level ``_run_wl_with_runner``),
which injects ``--worklog-dir`` flags with this precedence:

    1. explicit ``--worklog-dir`` value (:func:`resolve_worklog_flags` arg)
    2. prefix-to-sibling scan (:func:`_find_worklog_dir_by_prefix`) — the
       work-item id prefix (e.g. ``OSL``) is matched against
       ``SIBLING_SCAN_ROOT/*/.worklog/config.yaml`` so a non-SorraAgents item
       resolves to its own project's store even when the harness cwd is the
       framework repo
    3. cwd chain (:func:`worklog_dir_flag`) — ``<cwd>/.worklog``, git root,
       nearest **initialised** ancestor. Only initialised ``.worklog``
       directories are accepted, and an ancestor already named ``.worklog``
       is its own candidate — the ``.worklog/.worklog`` nesting never
       occurs, so a cwd inside ``<main>/.worklog/worktrees/…`` resolves the
       main checkout's store (SA-0MW0JHMJE006GWQB)
    4. no flag (wl resolves from cwd; failures surface real error detail)

Public helpers: :func:`resolve_worklog_dir` (resolve a store for an id),
:func:`resolve_worklog_flags` (resolve flags for a command), and
:func:`worklog_dir_flag` (cwd-chain fallback only).
"""  # noqa: EXE001

from __future__ import annotations

import functools
import json
import logging
import re
import subprocess
import warnings
from collections.abc import Callable
from pathlib import Path

try:
    from .claim_release import record_claim_activity, should_release_assignee
except ImportError:  # pragma: no cover - top-level module layout fallback
    from claim_release import (  # type: ignore[no-redef]
        record_claim_activity,
        should_release_assignee,
    )

LOG = logging.getLogger("skill.shared.status_lifecycle")


class ClaimError(RuntimeError):
    """Raised when a work-item mutation is attempted without holding the claim.

    Subclasses :class:`RuntimeError` for backward compatibility — existing
    ``except RuntimeError`` handlers continue to catch it (SA-0MTFTFUIH000UWM9).
    """


def _normalise_status(status: object) -> str:
    """Normalise a work-item status value to its canonical hyphenated form.

    ``wl`` accepts and stores statuses in hyphenated form (``in-progress``),
    but callers, older data, and other tooling occasionally use the
    underscore variant (``in_progress``). Replacing ``_`` with ``-`` lets
    every status comparison in this module accept either spelling instead
    of matching a single literal (LP-0MUESDZVW006YJ1N; the claim guard must
    not reject a genuinely claimed item — SA-0MTFTFUIH000UWM9).

    Only status values are normalised; stage values (``intake_complete``,
    ``plan_complete``, ``in_review``) legitimately use underscores and are
    never passed through this helper.

    Args:
        status: Raw status value from ``wl`` (or a caller). Non-string
            values are treated as an empty status.

    Returns:
        The status with underscores replaced by hyphens, or ``""`` for
        non-string input.
    """
    if not isinstance(status, str):
        return ""
    return status.replace("_", "-")


def _is_soft_deleted(work_item: object) -> bool:
    """Whether a work-item dict has been soft-deleted.

    ``wl delete`` sets ``deletedBy`` (and ``deleteReason``) and may leave the
    status untouched (e.g. ``open``). A non-empty ``deletedBy`` is therefore
    the authoritative deletion marker: such an item must never be claimed,
    otherwise the downtime dispatcher re-selects it and works it a second
    time (SA-0MUJBLZC60085DI9). Blank/whitespace values are treated as
    "not deleted" so legacy rows with empty strings remain claimable.

    Args:
        work_item: A work-item dict from ``wl show``/``wl list`` (or any
            object).

    Returns:
        True when ``deletedBy`` is a non-blank string.
    """
    if not isinstance(work_item, dict):
        return False
    deleted_by = work_item.get("deletedBy", "")
    return isinstance(deleted_by, str) and deleted_by.strip() != ""


# Valid workflow stages accepted by the ``wl`` CLI (default schema).
#
# Kept in sync with the worklog CLI's default stage configuration
# (``config.stages``: idea, intake_complete, plan_complete, in_review, done)
# and mirrored by ``wl update --stage`` validation. ``update_status`` checks
# this set *before* invoking ``wl`` so an invalid stage (e.g. the retired
# ``in_progress`` value) can never silently cancel an otherwise-valid status
# change — ``wl`` applies status and stage atomically
# (SA-0MUY9PMB7001ENMP). Projects that customise ``stages`` in their
# ``.worklog/config.yaml`` must extend this set in tandem.
VALID_STAGES: tuple[str, ...] = (
    "idea",
    "intake_complete",
    "plan_complete",
    "in_review",
    "done",
)

#: The one status that represents *active work*. A transition **to** it is a
#: claim (``StatusLifecycle`` holds the item), never a release. Every other
#: status is a terminal outcome for the run, so a transition to it releases the
#: claim through the shared choke point
#: (:meth:`StatusLifecycle.update_status`) — not only through the context
#: manager's exit. This is what makes a prose-only skill (``plan``) and a
#: direct durable write (intake's autoplan advance,
#: ``effort-and-risk``'s status restore) honour the assignee-release invariant
#: without having to remember an explicit ``assignee=""``
#: (SA-0MW0F91KN004J06U).
ACTIVE_WORK_STATUS = "in-progress"


# Type alias for an injectable command runner.
# Takes a command list, returns a CompletedProcess (like subprocess.run).
Runner = Callable[[list[str]], subprocess.CompletedProcess]

# Framework repository root: parent of ``skill/shared`` (this module's
# location) — a cwd-independent path. Sibling projects whose worklog stores
# are resolved by work-item prefix live alongside this repo.
def _resolve_repo_root() -> Path:
    """Resolve the framework repository root from this module's location.

    Delegates to :func:`_resolve_owning_checkout_root` with this module's
    own file (symlinks resolved) — the single seam tests exercise.
    """
    return _resolve_owning_checkout_root(Path(__file__).resolve())


def _resolve_owning_checkout_root(module_file: Path) -> Path:
    """Resolve the checkout root that owns a skill/shared module file.

    The module may live inside a git worktree — a full checkout under
    ``<main>/.worklog/worktrees/<name>/`` whose ``skill/`` tree is a complete
    copy. The sibling-projects scan base must be derived from the MAIN
    checkout: a worktree has a ``.git`` FILE (gitdir pointer) at its root,
    while the main checkout has a ``.git`` DIRECTORY. Walking up from the
    module file, the first ancestor that owns ``skill/shared`` and is
    NOT a worktree is the framework main checkout.

    A nested ``skill/skill/shared/status_lifecycle.py`` copy makes a naive
    existence check match the *parent* of the real checkout (``<repo>/skill``)
    one level too deep, because that parent also "owns" the nested copy. Such
    a parent never has a ``.git`` member of its own, so the walk requires the
    owning candidate to be a git checkout root (``.git`` directory; worktrees
    with a ``.git`` FILE are skipped, which restores the pre-nested-copy
    resolution to the main checkout for worktree launches). The walk therefore
    falls through any nested-copy-only candidate to the real owner.

    The tracked copy that originally triggered this (commit aea4c741, an
    absolute symlink) was removed in LP-0MUHOHP82006NT3W; the defensive walk
    is retained so a stray nested copy can never shift the resolved root.
    """
    current = module_file.parent  # skill/shared
    for candidate in current.parents:
        module_copy = candidate / "skill" / "shared" / "status_lifecycle.py"
        if not module_copy.is_file():
            continue
        if (candidate / ".git").is_file():
            continue  # worktree copy (gitdir pointer), not the main checkout
        if (candidate / ".git").is_dir():
            return candidate  # owns skill/shared AND is a checkout root
        # Matched only via the nested skill/skill copy (candidate is
        # <real-checkout>/skill) or a foreign checkout's copy — keep walking
        # to the first ancestor that is a real checkout root.
    # Fallback: conventional layout (repo root = two levels above
    # skill/shared).
    return module_file.parents[2]


REPO_ROOT = _resolve_repo_root()

SIBLING_SCAN_ROOT: Path = REPO_ROOT.parent
"""Directory scanned by the prefix-to-project sibling worklog resolution.

Sibling projects (whose ``.worklog/config.yaml`` carries a ``prefix:`` marker)
live alongside the framework repository that ships these shared helpers, i.e.
under ``REPO_ROOT.parent``. Basing the scan on ``REPO_ROOT`` — a cwd-independent
path derived from this module's own location — keeps worklog resolution correct
when a skill script is launched from the framework repo, the skill install
directory, or any other non-project cwd.
"""


# ======================================================================
# Worklog-dir resolution
# ======================================================================


def _is_initialized_worklog(path: Path) -> bool:
    """True when *path* is a usable (initialized) worklog directory.

    An initialized worklog has an ``initialized`` marker file (or a
    ``worklog.db``). A directory holding only ``config.yaml`` — e.g. a
    git worktree's committed copy of ``.worklog/`` — is NOT initialized
    and pointing ``wl`` at it fails with "Worklog system is not initialized".

    Args:
        path: Candidate ``.worklog`` directory.

    Returns:
        True if the directory exists and is initialized.
    """
    return path.is_dir() and (
        (path / "initialized").is_file() or (path / "worklog.db").is_file()
    )


def _worklog_candidate(directory: Path) -> Path:
    """Candidate ``.worklog`` path for *directory* on the resolution chain.

    When *directory* is itself already named ``.worklog`` the candidate is
    that directory itself — it is never extended to ``.worklog/.worklog``.
    Any other directory's candidate is ``directory / ".worklog"``.

    This is the **no double suffix** rule behind the implement-worktree
    layout: a cwd inside ``<main>/.worklog/worktrees/wl-<id>-<slug>`` walks
    its ancestors, one of which IS ``<main>/.worklog`` — the worklog
    directory that is itself an ancestor is the candidate, so the walk must
    consider ``<main>/.worklog``, never ``<main>/.worklog/.worklog``
    (SA-0MW0JHMJE006GWQB).

    Args:
        directory: cwd, git root, or an ancestor on the resolution chain.

    Returns:
        The candidate ``.worklog`` path (accepted only when initialised).
    """
    if directory.name == ".worklog":
        return directory
    return directory / ".worklog"


def _detect_worklog_dir() -> Path | None:
    """Detect the target project's initialised ``.worklog`` directory.

    Resolution order (mirrors ``audit_runner.TARGET_PROJECT_ROOT``):
      1. ``<cwd>/.worklog``
      2. ``<git root>/.worklog`` via ``git rev-parse --show-toplevel``
      3. nearest ancestor directory containing ``.worklog``

    **Initialised candidates only.** A candidate ``.worklog`` is accepted
    only when :func:`_is_initialized_worklog` is true — a worktree's
    committed ``config.yaml``-only ``.worklog/`` copy (uninitialised) is
    never returned; resolution continues to the nearest initialised
    ancestor, and returns ``None`` when nothing initialised exists.

    **No double suffix.** Each ancestor's candidate comes from
    :func:`_worklog_candidate`: an ancestor already named ``.worklog`` is
    its own candidate, so a cwd inside
    ``<main>/.worklog/worktrees/wl-<id>-<slug>`` resolves the main
    checkout's initialised store (which is itself an ancestor) rather than
    a nested ``<main>/.worklog/.worklog`` (SA-0MW0JHMJE006GWQB).

    Returns ``None`` when no worklog directory can be resolved (the caller
    should then run ``wl`` without ``--worklog-dir`` and surface the error).
    """
    cwd = Path.cwd()
    cand = _worklog_candidate(cwd)
    if _is_initialized_worklog(cand):
        return cand
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            cand = _worklog_candidate(Path(proc.stdout.strip()))
            if _is_initialized_worklog(cand):
                return cand
    except OSError:
        pass
    for parent in cwd.parents:
        cand = _worklog_candidate(parent)
        if _is_initialized_worklog(cand):
            return cand
    return None


def _extract_work_item_prefix(cmd: list[str] | tuple[str, ...]) -> str | None:
    """Extract the work-item id prefix (e.g. ``OSL``) from a wl command.

    Returns the prefix before the first ``-`` in an argument that looks like a
    work item id (e.g. ``OSL-0MSABC7SB001NVUN``), or ``None`` when no such
    argument is present (e.g. ``wl list``).
    """
    for arg in cmd:
        m = re.match(r"^([A-Z]{2,5})-[A-Z0-9]+$", arg)
        if m:
            return m.group(1)
    return None


def _find_worklog_dir_by_prefix(prefix: str) -> Path | None:
    """Find the ``.worklog`` dir of a sibling project with matching config prefix.

    Scans ``SIBLING_SCAN_ROOT/*/.worklog/config.yaml`` and returns the
    first ``.worklog`` directory whose ``prefix:`` value equals *prefix*.
    Returns ``None`` when no sibling project matches (or the scan is not
    possible, e.g. SIBLING_SCAN_ROOT does not exist).

    The scan is memoized (SA-0MSL1YX24000V2MG): the prefix→dir mapping is
    static within a process, and the audit runner resolves this per ``wl``
    command (dozens per multi-child audit). The cache key includes the scan
    root so tests that patch ``SIBLING_SCAN_ROOT`` remain isolated.
    """
    return _find_worklog_dir_by_prefix_cached(SIBLING_SCAN_ROOT, prefix)


@functools.cache
def _find_worklog_dir_by_prefix_cached(scan_root: Path, prefix: str) -> Path | None:
    """Memoized core of :func:`_find_worklog_dir_by_prefix`.

    Keyed on ``(scan_root, prefix)`` — the scan root is included so callers
    that swap ``SIBLING_SCAN_ROOT`` (tests) never observe stale results.
    """
    try:
        configs = sorted(scan_root.glob("*/.worklog/config.yaml"))
    except OSError:
        return None
    for config in configs:
        try:
            text = config.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("prefix:"):
                value = stripped.split(":", 1)[1].strip().strip('"\'')
                if value == prefix:
                    return config.parent
    return None


def resolve_worklog_dir(work_item_id: str) -> Path | None:
    """Resolve the worklog directory that owns *work_item_id*.

    Resolution order:
      1. Prefix-to-sibling scan: extract the id prefix (e.g. ``OSL``) and
         match it against ``SIBLING_SCAN_ROOT/*/.worklog/config.yaml``.
      2. cwd-chain fallback (:func:`_detect_worklog_dir`).

    Returns ``None`` when no worklog directory can be resolved.
    """
    prefix = _extract_work_item_prefix([work_item_id])
    if prefix:
        wl_dir = _find_worklog_dir_by_prefix(prefix)
        if wl_dir is not None:
            return wl_dir
    return _detect_worklog_dir()


def resolve_worklog_flags(
    cmd: list[str] | tuple[str, ...],
    explicit_dir: str | None = None,
) -> list[str]:
    """Resolve ``--worklog-dir`` flags for a wl command.

    Resolution order:
      1. explicit ``--worklog-dir`` value (from CLI / caller)
      2. prefix-to-project sibling scan: extract the work-item id prefix from
         the command and match it against
         ``SIBLING_SCAN_ROOT/*/.worklog/config.yaml``
      3. cwd-chain fallback (:func:`worklog_dir_flag`)
      4. no flag (wl resolves from cwd)
    """
    if explicit_dir:
        return ["--worklog-dir", explicit_dir]
    prefix = _extract_work_item_prefix(cmd)
    if prefix:
        wl_dir = _find_worklog_dir_by_prefix(prefix)
        if wl_dir is not None:
            return ["--worklog-dir", str(wl_dir)]
    return worklog_dir_flag()


def worklog_dir_flag() -> list[str]:
    """Return ``["--worklog-dir", <path>]`` when cwd is not a worklog root.

    Skill scripts shell out to the ``wl`` CLI which resolves ``.worklog``
    relative to the caller's cwd. When the cwd is not already a worklog
    project root (e.g. the skill install dir), pass the explicit
    ``--worklog-dir`` so the command succeeds regardless of cwd.

    **Initialised candidates only.** A git worktree's ``.worklog/`` contains
    only the committed ``config.yaml`` and is NOT initialized, so ``wl``
    fails from inside a worktree unless pointed at an initialised store.
    Resolution accepts a candidate only when :func:`_is_initialized_worklog`
    is true and never builds a nested ``.worklog/.worklog``
    (:func:`_worklog_candidate`): since worktrees live under the main
    checkout's ``.worklog/worktrees/``, the nearest initialised ancestor
    of a worktree cwd is the main checkout's ``.worklog`` itself
    (SA-0MW0JHMJE006GWQB).

    Returns an empty list when no initialised worklog directory is
    resolvable (the command will run as-is and any failure will surface
    real error detail).
    """
    if _is_initialized_worklog(_worklog_candidate(Path.cwd())):
        return []  # cwd is itself an initialised worklog root
    wl_dir = _detect_worklog_dir()
    if wl_dir is None:
        return []
    return ["--worklog-dir", str(wl_dir)]


def _wl_error_detail(proc: subprocess.CompletedProcess) -> str:
    """Extract error detail from a failed ``wl`` subprocess.

    ``wl`` prints its error as JSON on **stdout** (e.g.
    ``{"success": false, "error": "..."}``) with a non-zero exit code and
    usually empty stderr. Parse the stdout JSON ``error`` field first, then
    fall back to stdout text, then stderr. Never returns an empty string.
    """
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if out:
        try:
            data = json.loads(out)
            if isinstance(data, dict) and data.get("error"):
                return str(data["error"])
        except json.JSONDecodeError:
            pass
        return out
    if err:
        return err
    return "(no output)"


# ======================================================================
# Default runner
# ======================================================================


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess:
    """Default command runner using ``subprocess.run``."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_wl_with_runner(runner: Runner, cmd: list[str], explicit_dir: str | None = None) -> dict:
    """Run a ``wl`` command via an injectable runner and return parsed JSON.

    Args:
        runner: A callable that takes a command list and returns a CompletedProcess.
        cmd: The command as a list of strings.
        explicit_dir: Optional explicit ``.worklog`` directory. When given it
            takes precedence over prefix-to-sibling and cwd-chain resolution
            (used by skills that already resolved their target store, e.g.
            standup's ``--worklog-dir``).

    Returns:
        The parsed JSON response dict.

    Raises:
        RuntimeError: If the command fails or returns invalid JSON. The error
            message includes the underlying ``wl`` error detail (stdout JSON
            ``error`` field, stdout text, or stderr).
    """
    full_cmd = list(cmd)
    if full_cmd and full_cmd[0] == "wl":
        # Inject --worklog-dir with precedence: explicit > prefix-to-sibling
        # scan > cwd chain > none, so the command targets the correct worklog
        # store regardless of the caller's cwd.
        full_cmd[1:1] = resolve_worklog_flags(full_cmd, explicit_dir=explicit_dir)
    LOG.debug("Running: %s", " ".join(full_cmd))
    proc = runner(full_cmd)
    if proc.returncode != 0:
        raise RuntimeError(
            f"wl command failed ({' '.join(full_cmd)}): {_wl_error_detail(proc)}"
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from wl: {exc}") from exc
    if isinstance(data, dict) and data.get("success") is False:
        raise RuntimeError(
            f"Worklog command failed: {data.get('error', 'unknown error')}"
        )
    return data


# Backwards-compatible convenience wrapper using the default runner
def _run_wl(cmd: list[str]) -> dict:
    """Run a ``wl`` command using the default subprocess runner.

    See :func:`_run_wl_with_runner` for details.
    """
    return _run_wl_with_runner(_default_runner, cmd)


def run_wl(
    cmd: list[str],
    runner: Runner | None = None,
    explicit_dir: str | None = None,
) -> dict:
    """Run a ``wl`` command via the shared runner (public helper).

    Thin public wrapper over :func:`_run_wl_with_runner` for skill scripts
    that shell out to ``wl`` (worklog-dir injection + detailed errors).

    Args:
        cmd: The ``wl`` command as a list of strings.
        runner: Optional injectable command runner for testing.
        explicit_dir: Optional explicit ``.worklog`` directory; takes
            precedence over automatic resolution.

    Returns:
        The parsed JSON response dict.

    Raises:
        RuntimeError: If the command fails or returns invalid JSON.
    """
    return _run_wl_with_runner(
        runner or _default_runner, cmd, explicit_dir=explicit_dir
    )


# ======================================================================
# StatusLifecycle context manager
# ======================================================================


class StatusLifecycle:
    """Context manager for work-item status lifecycle management.

    Captures original status on entry, sets ``in_progress``, and:

    - **Normal exit:** transitions to ``completed`` (optionally advancing stage)
    - **Exception exit:** restores original status (rollback)
    - **Assignee release (default):** any **non-empty** claim is cleared on
      **every** exit path: the successful (``completed``) exit, the
      exception/rollback exit and the ``restore_on_exit`` exit. This releases
      the scheduling hold (non-empty assignee = hold; clear to release) so an
      item is never left on a lingering claim that blocks re-dispatch. The
      rule covers an externally pre-set claim the run did not set itself (the
      workflow's pre-claim), as well as the ``assignee=`` set on entry. Every
      non-empty assignee is released, including the producer identity ``Map``
      (SA-0MW7QTAHW0030FGV). ``needsProducerReview`` is the **only** persistent
      hold and is never cleared by a release (predicate shared with
      ``shared.claim_release``).
    - **preserve_assignee_on_exit=True:** the documented opt-out — the
      assignee is never touched on any exit path. Legitimate uses: a caller
      that is deliberately keeping the item on a scheduling hold, and a
      read-only analysis that must restore a pre-existing assignee it
      captured.
    - **clear_assignee_on_exit (deprecated):** accepted for backwards
      compatibility only. It emits a ``DeprecationWarning`` and has **no**
      behavioural effect (release is already the default), so it can never
      contradict ``preserve_assignee_on_exit``; remove it from call sites.
    - **restore_on_exit=True:** restores the original status on success too —
      for read-only analysis skills (find-related, refactor, effort-and-risk)
      that must NOT advance the workflow stage. This avoids setting
      ``status=completed`` on items still in ``idea``/``intake_complete``/
      ``plan_complete`` stages, which the wl CLI rejects (``completed`` is
      only compatible with stages ``in_review``/``done``).
    - **Idempotent:** safe to call when work item is already in the target state

    Args:
        work_item_id: The work item ID (e.g. ``SA-XXXX``).
        assignee: Optional assignee name. Set on entry; this is the claim the
            context manager holds, so it is also the value released on every
            exit path (unless the caller opts out with
            ``preserve_assignee_on_exit``).
        target_stage: Optional stage value (e.g. ``in_review``) to set
            on successful exit.
        clear_assignee_on_exit: **Deprecated, no behavioural effect.** Accepted
            for backwards compatibility; emits a ``DeprecationWarning`` when
            passed at all. Release is the default — remove the argument.
        preserve_assignee_on_exit: Opt out of the default release: keep the
            assignee (and any pre-existing hold) exactly as it is on every
            exit path. Pass it only when the hold is deliberate, with an
            inline comment explaining why.
        restore_on_exit: If True, restore the original status on successful
            exit instead of advancing to ``completed``.
        runner: Optional injectable command runner for testing.
            Must have signature ``(cmd: list[str]) -> subprocess.CompletedProcess``.

    Raises:
        RuntimeError: If a ``wl`` command fails. Callers can catch and handle.

    Example::

        with StatusLifecycle("SA-0ABC123"):
            run_audit()

        # Status is now ``completed``

        with StatusLifecycle("SA-0ABC123", target_stage="in_review"):
            implement()

        # Status is now ``completed``, stage is ``in_review``

        with StatusLifecycle("SA-0ABC123", assignee="agent", target_stage="in_review"):
            implement()

        # Status is ``completed`` and the agent's claim is released

        with StatusLifecycle("SA-0ABC123", restore_on_exit=True):
            find_related_work()

        # Status is restored to its pre-run value (never ``completed``)
    """

    def __init__(
        self,
        work_item_id: str,
        *,
        assignee: str | None = None,
        target_stage: str | None = None,
        restore_on_exit: bool = False,
        clear_assignee_on_exit: bool | None = None,
        preserve_assignee_on_exit: bool = False,
        runner: Runner | None = None,
    ) -> None:
        if clear_assignee_on_exit is not None:
            warnings.warn(
                "StatusLifecycle(clear_assignee_on_exit=...) is deprecated and "
                "has no effect: assignee release is now the default. Remove "
                "the argument; a caller that must keep the hold passes "
                "preserve_assignee_on_exit=True instead.",
                DeprecationWarning,
                stacklevel=2,
            )
        self._work_item_id = work_item_id
        self._assignee = assignee
        self._target_stage = target_stage
        self._restore_on_exit = restore_on_exit
        self._preserve_assignee_on_exit = preserve_assignee_on_exit
        self._runner = runner or _default_runner
        self._original_status: str = "open"  # safe default
        self._did_set_in_progress: bool = False
        # The hold observed on entry (before this run claimed anything). It is
        # what the widened release covers: a claim set outside this context
        # manager (the workflow pre-claim) is released on the terminal
        # transition too (SA-0MW0F91KN004J06U).
        self._original_assignee: str = ""

    # ------------------------------------------------------------------
    # Public helpers (usable outside context manager too)
    # ------------------------------------------------------------------

    @staticmethod
    def show(work_item_id: str, runner: Runner | None = None) -> dict:
        """Fetch a work item via ``wl show`` and return the parsed JSON.

        Args:
            work_item_id: The work item ID.
            runner: Optional injectable runner for testing.

        Returns:
            The parsed JSON dict from ``wl show``.

        Raises:
            RuntimeError: If the ``wl`` command fails.
        """
        r = runner or _default_runner
        return _run_wl_with_runner(r, ["wl", "show", work_item_id, "--json"])

    @staticmethod
    def update_status(
        work_item_id: str,
        status: str,
        stage: str | None = None,
        assignee: str | None = None,
        needs_producer_review: bool | None = None,
        runner: Runner | None = None,
        release_assignee: bool | None = None,
    ) -> dict:
        """Update a work item's status (and optionally stage/assignee/needs_producer_review).

        This is the **single choke point** every skill's status transition goes
        through, so it also enforces the assignee-release invariant for direct
        durable writes (a skill that never wraps its run in the context
        manager). Unless the caller says otherwise, a transition that leaves
        the active-work state releases any claim the item currently carries —
        including a workflow pre-claim the caller did not set itself and the
        producer identity ``Map`` (SA-0MW0F91KN004J06U, SA-0MW7QTAHW0030FGV).
        ``needsProducerReview`` is the sole persistent hold: its flag is never
        modified by the release.

        Args:
            work_item_id: The work item ID.
            status: New status value (e.g. ``open``, ``in_progress``, ``completed``).
            stage: Optional new stage value.
            assignee: Optional new assignee value. An explicit value (including
                ``""``) is written verbatim and disables the automatic
                release, so a caller that manages the hold itself is never
                overridden.
            needs_producer_review: Optional boolean. When set, passes
                ``--needs-producer-review yes|no`` to ``wl update``.
                ``None`` (default) omits the flag entirely, preserving
                backward compatibility. The flag is the persistent hold; it
                does not suppress the assignee release (the flag itself is
                never cleared by a release).
            runner: Optional injectable runner for testing.
            release_assignee: Explicit release decision. ``None`` (default)
                decides automatically — release any non-empty claim when the
                transition leaves the active-work state
                (:data:`ACTIVE_WORK_STATUS`). ``True`` forces the check even
                for a claim status, ``False`` never releases (used by
                :class:`StatusLifecycle` itself, which has already decided on
                its exit path).

        Returns:
            The parsed JSON dict from ``wl update``.

        Raises:
            RuntimeError: If the ``wl`` command fails.
            ValueError: If ``stage`` is not one of :data:`VALID_STAGES`.
                Validation happens *before* ``wl`` is invoked so an invalid
                stage (which ``wl`` would reject atomically, cancelling the
                status change) can never silently swallow the update.
        """
        if stage is not None and stage not in VALID_STAGES:
            raise ValueError(
                f"Invalid stage {stage!r} for work item {work_item_id}. "
                f"Valid stages: {', '.join(VALID_STAGES)}. "
                f"Note: 'in_progress' is a status, not a stage — use "
                f"update_status({work_item_id!r}, 'in-progress') for a claim."
            )
        cmd = ["wl", "update", work_item_id, "--status", status, "--json"]
        if stage is not None:
            cmd.extend(["--stage", stage])
        r = runner or _default_runner
        if (
            assignee is None
            and StatusLifecycle._auto_release_requested(status, release_assignee)
            and StatusLifecycle._holds_releasable_claim(work_item_id, r)
        ):
            # Release the scheduling hold together with the terminal
            # transition (assignee-hold convention: non-empty assignee = hold;
            # clear to release). Every non-empty claim is released, including
            # the producer identity ``Map``; the ``needsProducerReview`` flag
            # is the only persistent hold and is never cleared here.
            assignee = ""
        if assignee is not None:
            cmd.extend(["--assignee", assignee])
        if needs_producer_review is not None:
            npr_value = "yes" if needs_producer_review else "no"
            cmd.extend(["--needs-producer-review", npr_value])
        result = _run_wl_with_runner(r, cmd)
        StatusLifecycle._record_claim_activity_anchor(
            work_item_id, result, explicit_assignee=assignee, runner=r
        )
        return result

    @staticmethod
    def _auto_release_requested(
        status: str,
        release_assignee: bool | None,
    ) -> bool:
        """Whether a transition should release an observed claim on its own.

        ``release_assignee`` is the caller's explicit decision and always
        wins. Otherwise a transition **away** from the active-work status is a
        terminal outcome of the run, so the claim goes — including the
        producer identity ``Map``. A handoff that sets
        ``needs_producer_review=True`` in the same write still releases the
        assignee: the flag is the persistent hold, and the release never
        clears it (SA-0MW7QTAHW0030FGV).
        """
        if release_assignee is not None:
            return release_assignee
        return _normalise_status(status) != ACTIVE_WORK_STATUS

    @staticmethod
    def _holds_releasable_claim(work_item_id: str, runner: Runner) -> bool:
        """Whether *work_item_id* currently holds a releasable claim.

        Best-effort read: when the item cannot be fetched the transition still
        proceeds (logging a debug line) rather than failing the status write —
        the release is a backstop, never a precondition for the transition.
        """
        try:
            data = _run_wl_with_runner(
                runner, ["wl", "show", work_item_id, "--json"]
            )
        except RuntimeError:
            LOG.debug(
                "Could not read %s to inspect its assignee; proceeding without "
                "an automatic release",
                work_item_id,
            )
            return False
        item = data.get("workItem") if isinstance(data, dict) else None
        return should_release_assignee(item if isinstance(item, dict) else {})

    @staticmethod
    def _record_claim_activity_anchor(
        work_item_id: str,
        update_result: object,
        *,
        explicit_assignee: str | None,
        runner: Runner,
    ) -> None:
        """Refresh the immutable claim-activity anchor after a lifecycle write.

        The holder is read from the ``wl update --json`` response's
        ``workItem`` (no extra command), so a release leaves no anchor and a
        status/stage change on a claimed item does. The anchor is what the
        stale-claim reaper measures idle time from, so a merge's ``updatedAt``
        re-stamp can no longer reset the clock (SA-0MXI1DEIE003TBUQ). Best
        effort — a write without a ``workItem`` payload or a failed marker
        comment never fails the transition.
        """
        updated = (
            update_result.get("workItem")
            if isinstance(update_result, dict)
            else None
        )
        if not isinstance(updated, dict):
            return
        holder = str(updated.get("assignee") or "").strip()
        if not holder:
            return
        event = "claim" if explicit_assignee else "transition"
        record_claim_activity(work_item_id, holder, event=event, runner=runner)

    @staticmethod
    def require_claimed(
        work_item_id: str,
        runner: Runner | None = None,
    ) -> dict:
        """Assert the work item is currently ``in_progress`` (claim held).

        Fails closed when work is attempted without a claim — the invariant
        ``actively worked => in_progress``. Call before any ``wl`` mutation
        (create children, update description, wire deps, add comments) and
        immediately after an in-session producer-approval resume (SA-0MTFTFUIH000UWM9).

        Args:
            work_item_id: The work item ID to check.
            runner: Optional injectable runner for testing.

        Returns:
            The ``wl show`` response dict when the item is ``in_progress``.

        Raises:
            ClaimError: If the item's status is not ``in_progress`` (subclasses
                :class:`RuntimeError` for backward compatibility; the ``open``
                window caused duplicate dispatch of AH-0MTFPDKDU006QUDC on
                2026-08-30).
            RuntimeError: If ``wl show`` itself fails.
        """
        data = StatusLifecycle.show(work_item_id, runner=runner)
        wi = data.get("workItem", {}) if isinstance(data, dict) else {}
        if _is_soft_deleted(wi):
            raise ClaimError(
                f"Work item {work_item_id} is soft-deleted and must not be claimed or mutated. "
                f"A deleted item can never be worked; create a new work item instead."
            )
        status = wi.get("status", "") if isinstance(wi, dict) else ""
        if _normalise_status(status) != "in-progress":
            raise ClaimError(
                f"Work item {work_item_id} must be in-progress before mutation "
                f"(current status: {status or 'unknown'}). "
                f"Re-claim with StatusLifecycle.update_status({work_item_id!r}, 'in-progress') "
                f"or StatusLifecycle.ensure_claimed({work_item_id!r}) before mutating."
            )
        return data

    @staticmethod
    def ensure_claimed(
        work_item_id: str,
        *,
        assignee: str | None = None,
        runner: Runner | None = None,
    ) -> dict:
        """Ensure the work item is ``in_progress``, reclaiming if needed.

        Idempotent re-claim helper for in-session resume paths (e.g. plan
        approval gate — SA-0MTFTFUIH000UWM9). If the item is already
        ``in_progress`` this is a no-op (verified via ``wl show``); otherwise
        it transitions to ``in_progress`` (optionally setting assignee) before
        any further mutation. Prefer :meth:`require_claimed` when the caller
        must *not* silently reclaim.

        Args:
            work_item_id: The work item ID to ensure is claimed.
            assignee: Optional assignee to set when reclaiming. Ignored
                when already ``in_progress``.
            runner: Optional injectable runner for testing.

        Returns:
            The ``wl show`` response when already claimed, otherwise the
            ``wl update`` response from the reclaim.

        Raises:
            RuntimeError: If ``wl show`` or the reclaim ``wl update`` fails.
        """
        data = StatusLifecycle.show(work_item_id, runner=runner)
        wi = data.get("workItem", {}) if isinstance(data, dict) else {}
        if _is_soft_deleted(wi):
            raise ClaimError(
                f"Work item {work_item_id} is soft-deleted and must not be claimed or mutated. "
                f"A deleted item can never be worked; create a new work item instead."
            )
        status = wi.get("status", "") if isinstance(wi, dict) else ""
        if _normalise_status(status) == "in-progress":
            LOG.debug("ensure_claimed: %s already in-progress — no-op", work_item_id)
            return data
        kwargs: dict = {"status": "in-progress", "runner": runner}
        if assignee is not None:
            kwargs["assignee"] = assignee
        LOG.info(
            "ensure_claimed: reclaiming %s to in-progress (was %s)",
            work_item_id,
            status or "unknown",
        )
        return StatusLifecycle.update_status(work_item_id, **kwargs)

    @staticmethod
    def reclaim(
        work_item_id: str,
        *,
        assignee: str | None = None,
        runner: Runner | None = None,
    ) -> dict:
        """Alias for :meth:`ensure_claimed` — idempotent re-claim (SA-0MTFTFUIH000UWM9)."""
        return StatusLifecycle.ensure_claimed(
            work_item_id, assignee=assignee, runner=runner
        )

    # ------------------------------------------------------------------
    # Context manager protocol
    # ------------------------------------------------------------------

    def __enter__(self) -> StatusLifecycle:  # noqa: PYI034
        """Capture original status, set ``in_progress`` (and optional assignee)."""
        # Capture original status
        try:
            data = self.show(self._work_item_id, runner=self._runner)
            wi = data.get("workItem", {})
            self._original_status = wi.get("status", "open")
            self._original_assignee = str(wi.get("assignee") or "")
            LOG.info(
                "Captured original status for %s: %s (assignee=%r)",
                self._work_item_id,
                self._original_status,
                self._original_assignee,
            )
        except RuntimeError:
            LOG.warning(
                "Could not fetch work item %s; defaulting original status to 'open'",
                self._work_item_id,
            )
            self._original_status = "open"

        # Set in_progress
        try:
            kwargs: dict = {"status": "in-progress", "runner": self._runner}
            if self._assignee is not None:
                kwargs["assignee"] = self._assignee
            self.update_status(self._work_item_id, **kwargs)
            self._did_set_in_progress = True
            LOG.info(
                "Set status=in_progress for %s (original: %s)",
                self._work_item_id,
                self._original_status,
            )
        except RuntimeError:
            LOG.error(
                "Failed to set in_progress for %s",
                self._work_item_id,
            )
            raise

        return self

    def __exit__(
        self,
        exc_type: type | None,  # noqa: PYI036
        exc_val: BaseException | None,
        exc_tb: object | None,  # noqa: PYI036
    ) -> bool | None:
        """On success: set completed (or restore original if restore_on_exit).

        On exception: restore original status.
        """
        if exc_type is not None:
            # Exception path — restore original status
            self._restore_original(reason="failure")
            # Do NOT suppress the exception
            return None

        if self._restore_on_exit:
            # Read-only mode — restore the original status on success too so
            # the item is never advanced to ``completed`` (which the wl CLI
            # rejects for idea/intake_complete/plan_complete stages).
            self._restore_original(reason="restore_on_exit")
            LOG.info(
                "Restored original status=%s for %s (restore_on_exit)",
                self._original_status,
                self._work_item_id,
            )
            return None

        # Success path — transition to completed
        try:
            kwargs: dict = {
                "status": "completed",
                "runner": self._runner,
                # The exit path has already decided: never let the
                # update_status backstop second-guess preserve_assignee_on_exit.
                "release_assignee": False,
            }
            if self._target_stage is not None:
                kwargs["stage"] = self._target_stage
            if self._should_release_assignee():
                # Release the scheduling hold together with the completed
                # transition (assignee-hold convention: non-empty assignee =
                # hold; clear to release). Release is the default — only the
                # documented ``preserve_assignee_on_exit`` opt-out suppresses
                # it — so a completed item is never left on a claim, including
                # the producer identity ``Map``.
                kwargs["assignee"] = ""
            self.update_status(self._work_item_id, **kwargs)
            LOG.info(
                "Set status=completed for %s (stage=%s)",
                self._work_item_id,
                self._target_stage or "unchanged",
            )
        except RuntimeError:
            LOG.error(
                "Failed to set completed for %s",
                self._work_item_id,
            )
            raise

        return None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _should_release_assignee(self) -> bool:
        """Whether the exit path clears the assignee (release-by-default).

        Release is the default on **every** exit path (success, rollback and
        ``restore_on_exit``), so a caller cannot reintroduce a scheduling hold
        by omission. Two claims are covered:

        * the ``assignee=`` this context manager set on entry (its own hold);
        * a claim the run **observed on entry** but did not set itself — the
          workflow pre-claim (``AGENTS_GLOBAL.md`` step 1 claims before the
          skill runs), whose hold previously survived the skill's terminal
          transition (SA-0MW0F91KN004J06U).

        Every non-empty assignee is released, including the producer identity
        ``Map``; the ``needsProducerReview`` flag is the only persistent hold
        and is never cleared by the release (shared predicate:
        :func:`shared.claim_release.should_release_assignee`).

        Returns:
            ``True`` when the exit path should write ``--assignee ""``.
        """
        if self._preserve_assignee_on_exit:
            # Documented opt-out: the caller owns the hold (a deliberately
            # scheduling-held item, or a pre-existing assignee it restores
            # itself).
            return False
        if self._assignee is not None:
            return True
        return should_release_assignee({"assignee": self._original_assignee})

    def _restore_original(self, *, reason: str = "failure") -> None:
        """Restore the original status (releasing a held assignee)."""
        if not self._did_set_in_progress:
            return  # Nothing was changed, nothing to restore

        try:
            kwargs: dict = {
                "status": self._original_status,
                "runner": self._runner,
                # The exit path has already decided: never let the
                # update_status backstop second-guess preserve_assignee_on_exit.
                "release_assignee": False,
            }
            release = self._should_release_assignee()
            if release:
                # Release the scheduling hold on the way out (default on every
                # exit path) so an aborted/read-only run never leaves the item
                # on a lingering claim, including the producer identity
                # ``Map``.
                kwargs["assignee"] = ""
            self.update_status(self._work_item_id, **kwargs)
            extra = ", assignee cleared" if release else ""
            LOG.info(
                "Restored status=%s for %s (%s exit%s)",
                self._original_status,
                self._work_item_id,
                reason,
                extra,
            )
        except RuntimeError:
            LOG.warning(
                "Failed to restore status=%s for %s (suppressed)",
                self._original_status,
                self._work_item_id,
            )
