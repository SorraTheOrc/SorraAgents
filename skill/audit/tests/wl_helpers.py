"""Shared mock-runner helpers for the audit skill test suite.

The audit runner's post-update lifecycle readback verification
(WL-0MSVVFBJ2003RRYK) requires ``wl show <id> --json`` to reflect the state
a previous ``wl update --status/--stage`` actually applied — exactly how a
real worklog behaves. Many test mocks previously returned a STATIC pre-audit
state regardless of updates, which would make the verification fail (or,
worse, silently pass a test that models a swallowed update).

:func:`stateful_wl_side_effect` wraps any side_effect-style mock runner
(``mock.side_effect = stateful_wl_side_effect(side_effect)``) and
:func:`make_stateful_runner` wraps a plain callable runner used directly
(e.g. ``cmd_issue(..., runner=make_stateful_runner(fake_runner))``).

Only item-level ``wl show <id> --json`` responses are rewritten; commands
that carry no work-item id, ``--children`` shows, ``audit-show`` lookups,
and non-update commands pass through untouched.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

_WL_ITEM_ID_RE = re.compile(r"^[A-Z][A-Z0-9]*-[A-Z0-9-]+$")

#: Directory holding the shared JSON fixtures for the audit suite.
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

#: Schema-3 fingerprint parity payload (non-ASCII criteria, one modified row).
SCHEMA3_FIXTURE_PATH = FIXTURES_DIR / "audit-fingerprint-schema3.json"


def _wl_item_id(cmd) -> str | None:
    """Return the work-item id referenced by a wl command, if any."""
    for token in cmd:
        if _WL_ITEM_ID_RE.match(token):
            return token
    return None


def stateful_wl_side_effect(side_effect):
    """Wrap a mock runner's ``side_effect`` so it models a real worklog.

    ``wl update --status <s> --stage <t>`` mutates a per-item state that
    subsequent ``wl show <id> --json`` responses reflect. This keeps the
    audit runner's post-update lifecycle readback verification
    (WL-0MSVVFBJ2003RRYK) satisfied in tests whose mocks previously
    returned a static pre-audit state regardless of updates.

    Commands that are not item shows/updates (``audit-show``, ``--children``
    shows, ``create``/``comment``/``list``) pass through untouched.

    Returns a new side_effect callable; assign it to ``mock.side_effect``.
    """
    states: dict[str, dict[str, str]] = {}

    def _apply_update(item_id: str, cmd) -> None:
        state = states.setdefault(item_id, {})
        try:
            idx = cmd.index("--status")
            state["status"] = cmd[idx + 1]
        except (ValueError, IndexError):
            pass
        try:
            idx = cmd.index("--stage")
            state["stage"] = cmd[idx + 1]
        except (ValueError, IndexError):
            pass
        try:
            idx = cmd.index("--priority")
            state["priority"] = cmd[idx + 1]
        except (ValueError, IndexError):
            pass

    def _wrapped(cmd):
        cmd_str = " ".join(cmd)
        item_id = _wl_item_id(cmd)
        result = side_effect(cmd)
        # A wl update applies only when it actually succeeds (rc 0) — a
        # failed/transient update must NOT mutate the modeled state.
        if (
            item_id
            and "update" in cmd_str
            and ("--status" in cmd_str or "--priority" in cmd_str)
            and getattr(result, "returncode", 1) == 0
        ):
            _apply_update(item_id, cmd)
        if (
            item_id
            and item_id in states
            and "show" in cmd_str
            and "--children" not in cmd_str
            and "--json" in cmd_str
            and "audit-show" not in cmd_str
            and getattr(result, "returncode", 1) == 0
            and result.stdout
        ):
            try:
                data = json.loads(result.stdout)
            except (TypeError, ValueError):
                return result
            if isinstance(data, dict):
                wi = data.get("workItem")
                if not isinstance(wi, dict):
                    wi = data  # some fixtures return the item dict directly
                if isinstance(wi, dict):
                    state = states[item_id]
                    wi["status"] = state.get("status", wi.get("status"))
                    wi["stage"] = state.get("stage", wi.get("stage") or "")
                    if "priority" in state:
                        wi["priority"] = state["priority"]
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps(data),
                        stderr=result.stderr,
                    )
        return result

    return _wrapped


def make_stateful_runner(runner):
    """Wrap a plain-function runner (cmd -> CompletedProcess) with the same
    stateful behavior as :func:`stateful_wl_side_effect`."""
    return stateful_wl_side_effect(runner)


# ---------------------------------------------------------------------------
# Content-fingerprint schema markers
# ---------------------------------------------------------------------------

#: Report marker prefix per declared content-fingerprint schema.
#:
#: The audit report embeds one metadata line
#: ``Audit content fingerprint (v<schema>): <sha256-hex>``. Schema 2 is the
#: legacy item-data-only payload; schema 3 adds the ordered acceptance-criteria
#: rows (SA-0MX1TWA02003XA6F). The markers are kept in sync with
#: ``audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIXES`` (landed with the
#: schema-aware digest, SA-0MX1UQPBY003Z35M).
AUDIT_CONTENT_FINGERPRINT_PREFIXES = {
    2: "Audit content fingerprint (v2): ",
    3: "Audit content fingerprint (v3): ",
}

#: Newest accepted schema — the value a fresh audit declares.
AUDIT_CONTENT_FINGERPRINT_LATEST_SCHEMA = 3


def audit_content_fingerprint_prefix(schema: int = 2) -> str:
    """Return the report-marker prefix for a declared fingerprint *schema*.

    Schema-aware replacement for the former single v2 constant: callers that
    model a stored audit choose the schema it declares (2 or 3), and a value
    outside the accepted set raises ``ValueError`` rather than silently
    matching the wrong formula.
    """
    try:
        return AUDIT_CONTENT_FINGERPRINT_PREFIXES[int(schema)]
    except (KeyError, TypeError, ValueError):
        raise ValueError(
            f"unsupported fingerprint schema {schema!r}; expected one of "
            f"{sorted(AUDIT_CONTENT_FINGERPRINT_PREFIXES)}"
        ) from None


#: Backwards-compatible v2 constant (kept in sync with audit_runner).
AUDIT_CONTENT_FINGERPRINT_PREFIX = audit_content_fingerprint_prefix(2)


#: Sentinel for :func:`audit_show_response`'s ``scope_top_level`` knob: the
#: default models a persisted report whose recorded scope MATCHES the code
#: root its session was pinned to.
_SCOPE_TOP_LEVEL_MATCHING = object()

#: Code root a generated ``## Audit Scope`` block records by default. The
#: matching sentinel uses the same value as the recorded ``Git top-level:``.
_DEFAULT_AUDIT_SCOPE_CODE_ROOT = "/repo/root"


def _audit_scope_block(scope_top_level, scope_code_root: str | None) -> str:
    """Render the ``## Audit Scope`` block a real persisted report carries.

    *scope_top_level* is the matching sentinel (a block whose recorded
    ``Git top-level:`` is the code root), ``None`` (a legacy report with no
    block), or the exact value to record — a different checkout's path, or
    the ``<unavailable>`` fail-safe marker. *scope_code_root* overrides the
    code root the ``Code root:`` / ``Worklog root:`` / ``Actually read
    root:`` lines name, so the block reads like a real report.
    """
    if scope_top_level is None:
        return ""
    code_root = scope_code_root or _DEFAULT_AUDIT_SCOPE_CODE_ROOT
    recorded = (
        code_root
        if scope_top_level is _SCOPE_TOP_LEVEL_MATCHING
        else str(scope_top_level)
    )
    return "\n".join([
        "## Audit Scope",
        "",
        f"Code root: {code_root}",
        f"Worklog root: {code_root}",
        f"Actually read root: {code_root}",
        f"Git top-level: {recorded}",
        "Source listing: <empty>",
    ])


def audit_show_response(*, ready_to_close: bool | None = None,
                        fingerprint: str | None = None,
                        schema: int = 2,
                        evidence_fingerprint: str | None = None,
                        evidence_schema: int = 1,
                        audited_at: str = "2026-01-01T00:00:00.000Z",
                        raw_output: str | None = None,
                        work_item_id: str | None = None,
                        returncode: int = 0,
                        stderr: str = "",
                        scope_top_level=_SCOPE_TOP_LEVEL_MATCHING,
                        scope_code_root: str | None = None) -> SimpleNamespace:
    """Build a ``wl audit-show --json`` result for a mock runner.

    Pre-audit audit-record knob for the producer-review rule
    (SA-0MVR9B1UH002BUST): a test passes the stored *ready_to_close* verdict
    and content *fingerprint* to model a producer-reviewed passing audit, or
    ``ready_to_close=None`` (the default) to model "no prior audit".

    The generated report text carries the v2 content-fingerprint metadata
    line exactly as a real stored audit does, so
    ``audit_runner._extract_content_fingerprint`` sees it. Pass *raw_output*
    to model a legacy/manual report verbatim. *work_item_id* embeds the
    audited item's id, which the persistence readback identity guard
    requires. *schema* selects the declared marker version (2 or 3) so a test
    can model a stored audit from either side of the transition.

    *scope_top_level* models the ``## Audit Scope`` block's recorded
    ``Git top-level:`` (WL-0MXMR0W88007BG61 AC1): the default sentinel emits
    a block whose recorded top-level MATCHES the code root, a path string
    records that path (a different checkout), ``None`` omits the block (a
    legacy report), and ``"<unavailable>"`` emits the fail-safe marker.
    *scope_code_root* sets the code root the block's root lines name.
    """
    audit = None
    if ready_to_close is not None or raw_output is not None:
        if raw_output is None:
            lines = [
                f"Ready to close: {'Yes' if ready_to_close else 'No'}",
                "",
            ]
            if work_item_id:
                lines.append(f"Audit report for work item {work_item_id}")
            if fingerprint:
                prefix = audit_content_fingerprint_prefix(schema)
                lines.extend(["", f"{prefix}{fingerprint}"])
            if evidence_fingerprint:
                lines.extend([
                    "",
                    "Implementation evidence fingerprint "
                    f"(v{evidence_schema}): {evidence_fingerprint}",
                ])
            scope_block = _audit_scope_block(scope_top_level, scope_code_root)
            if scope_block:
                lines.extend(["", scope_block])
            raw_output = "\n".join(lines)
        audit = {
            "readyToClose": bool(ready_to_close),
            "auditedAt": audited_at,
            "rawOutput": raw_output,
        }
    payload = {"success": returncode == 0, "audit": audit}
    return SimpleNamespace(
        returncode=returncode, stdout=json.dumps(payload), stderr=stderr,
    )


# ---------------------------------------------------------------------------
# Schema-3 fingerprint fixture + an independent canonical-JSON reference
# ---------------------------------------------------------------------------

#: Python ``json.dumps(ensure_ascii=True)`` short escapes.
_JSON_SHORT_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def _python_json_string(text: str) -> str:
    """Encode *text* as Python ``json.dumps`` does with ``ensure_ascii=True``.

    Control characters use the short escapes Python emits; other C0 controls
    and every non-ASCII code point become ``\\uXXXX`` (a surrogate pair above
    U+FFFF); printable ASCII is left literal. This is a deliberate
    re-implementation (not a call to ``json.dumps``) so the reference cannot
    inherit a formatting change from the production serialiser.
    """
    out = ['"']
    for ch in text:
        code_point = ord(ch)
        if ch in _JSON_SHORT_ESCAPES:
            out.append(_JSON_SHORT_ESCAPES[ch])
        elif code_point < 0x20:
            out.append(f"\\u{code_point:04x}")
        elif code_point < 0x80:
            out.append(ch)
        elif code_point <= 0xFFFF:
            out.append(f"\\u{code_point:04x}")
        else:
            adjusted = code_point - 0x10000
            high = 0xD800 + (adjusted >> 10)
            low = 0xDC00 + (adjusted & 0x3FF)
            out.append(f"\\u{high:04x}\\u{low:04x}")
    out.append('"')
    return "".join(out)


def canonical_json(value: object) -> str:
    """Serialise *value* exactly as ``json.dumps(value, sort_keys=True)``.

    Independent reference implementation of Python's canonical form:
    recursively sorted object keys, ``, ``/``: `` separators and
    ``ensure_ascii=True`` string escaping. Used to prove the recorded
    schema-3 fixture bytes are reproducible without trusting the production
    ``json.dumps`` call (the drift guard for ``ensure_ascii``/separators).
    """
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # The fingerprint payload holds only ints and strings; keep a
        # deterministic representation for completeness.
        return repr(value)
    if isinstance(value, str):
        return _python_json_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda pair: pair[0])
        return (
            "{"
            + ", ".join(
                f"{_python_json_string(str(key))}: {canonical_json(item)}"
                for key, item in items
            )
            + "}"
        )
    raise TypeError(
        f"canonical_json: unsupported value type {type(value).__name__}"
    )


def load_schema3_fixture(path: str | Path | None = None) -> dict:
    """Load the recorded schema-3 fingerprint payload fixture.

    *path* defaults to :data:`SCHEMA3_FIXTURE_PATH`. The fixture carries the
    title, description, ordered acceptance-criteria rows, the expected
    canonical JSON and the expected sha256 digest.
    """
    target = Path(path) if path is not None else SCHEMA3_FIXTURE_PATH
    return json.loads(target.read_text(encoding="utf-8"))


def schema3_payload(fixture: dict) -> dict:
    """Build the schema-3 hashed payload from a loaded fixture.

    Mirrors the contract on ``SA-0MX1TWA02003XA6F``: title and description are
    hashed (sha256 hex), and the ordered acceptance-criteria rows are
    projected onto ``{id, position, text, status}``. ``original_text`` /
    ``justification`` on a ``modified`` row are fixture metadata and are NOT
    hashed, so only a row's current text, status or order changes the digest.
    """
    title = fixture.get("title") or ""
    description = fixture.get("description") or ""
    rows = fixture.get("acceptance_criteria") or []
    return {
        "schema": int(
            fixture.get("schema", AUDIT_CONTENT_FINGERPRINT_LATEST_SCHEMA)
        ),
        "title_hash": hashlib.sha256(str(title).encode("utf-8")).hexdigest(),
        "description_hash": hashlib.sha256(
            str(description).encode("utf-8")
        ).hexdigest(),
        "acceptance_criteria": [
            {
                "id": row.get("id"),
                "position": row.get("position"),
                "text": row.get("text"),
                "status": row.get("status"),
            }
            for row in rows
        ],
    }


# ---------------------------------------------------------------------------
# ``wl ac show`` fake-runner response builders
# ---------------------------------------------------------------------------


def ac_show_response(rows=None, *, work_item_id: str | None = None,
                     success: bool = True, returncode: int = 0,
                     stderr: str = "",
                     raw_stdout: str | None = None) -> SimpleNamespace:
    """Build a ``wl ac show <id> --json`` result for a mock runner.

    *rows* defaults to the shared ``default_criteria`` fixture (one row per
    status). Pass ``rows=[]`` for the migrated-store **empty table** state,
    which makes ``shared.tree_coverage.fetch_acceptance_criteria`` fall back
    to the description prose. *raw_stdout* overrides the serialised payload
    verbatim (for non-JSON/malformed responses); *success=False* yields the
    ``{"success": false}`` error shape.
    """
    from shared.tests.ac_table_fixtures import (
        DEFAULT_WORK_ITEM_ID,
        default_criteria,
        migrated_payload,
    )

    item_id = work_item_id or DEFAULT_WORK_ITEM_ID
    if raw_stdout is not None:
        return SimpleNamespace(
            returncode=returncode, stdout=raw_stdout, stderr=stderr,
        )
    if not success:
        return SimpleNamespace(
            returncode=returncode or 1,
            stdout=json.dumps(
                {"success": False, "error": "Unknown argument: ac"}
            ),
            stderr=stderr,
        )
    if rows is None:
        rows = default_criteria(item_id)
    return SimpleNamespace(
        returncode=returncode,
        stdout=json.dumps(migrated_payload(item_id, rows)),
        stderr=stderr,
    )


def unknown_ac_subcommand_response() -> SimpleNamespace:
    """The response a pre-``ac`` ``wl`` (e.g. 1.2.0) gives for ``wl ac show``.

    Non-zero exit, empty stdout and ``error: unknown command 'ac'`` on stderr
    — the state that drives ``fetch_acceptance_criteria``'s prose fallback.
    """
    return SimpleNamespace(
        returncode=1,
        stdout="",
        stderr="error: unknown command 'ac'\n",
    )


def make_ac_show_runner(rows=None, *, work_item_id: str | None = None,
                        description: str | None = None,
                        support_ac: bool = True):
    """Return a fake runner covering the three ``wl ac show`` states.

    * ``support_ac=True`` with *rows* → a migrated table (default rows).
    * ``support_ac=True`` with ``rows=[]`` → migrated store, empty table.
    * ``support_ac=False`` → unknown-subcommand failure.

    ``wl show`` returns *description* (the prose-fallback source), so a test
    can drive ``fetch_acceptance_criteria`` through both the table and the
    documented prose fallback without a real worklog.
    """
    from shared.tests.ac_table_fixtures import DEFAULT_WORK_ITEM_ID

    item_id = work_item_id or DEFAULT_WORK_ITEM_ID

    def _runner(cmd):
        tokens = [str(token) for token in cmd]
        if "ac" in tokens:
            if not support_ac:
                return unknown_ac_subcommand_response()
            return ac_show_response(rows, work_item_id=item_id)
        if "show" in tokens:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "success": True,
                    "workItem": {
                        "id": item_id,
                        "description": description or "",
                    },
                }),
                stderr="",
            )
        return SimpleNamespace(
            returncode=1,
            stdout="{}",
            stderr=f"fake wl runner: unhandled command {tokens!r}\n",
        )

    return _runner


# ---------------------------------------------------------------------------
# ContextHub discovery (for the cross-repo byte-parity test)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContextHubAvailability:
    """What the parity test can use to run ContextHub's TS fingerprint.

    ``repo_root`` is ``None`` when the repository is absent. Otherwise it
    records the compiled ``dist/audit-fingerprint.js`` build (when present)
    and the resolved ``tsx`` / ``vitest`` binaries (when present).
    ``available`` is true when at least one way to run the implementation
    exists. ``reason`` explains an unavailable result and is empty otherwise.
    """

    repo_root: Path | None = None
    compiled_fingerprint: Path | None = None
    tsx: Path | None = None
    vitest: Path | None = None
    reason: str = ""

    @property
    def available(self) -> bool:
        return any(
            (self.compiled_fingerprint, self.tsx, self.vitest)
        )

    def as_dict(self) -> dict:
        return {
            "repo_root": str(self.repo_root) if self.repo_root else None,
            "compiled_fingerprint": (
                str(self.compiled_fingerprint)
                if self.compiled_fingerprint else None
            ),
            "tsx": str(self.tsx) if self.tsx else None,
            "vitest": str(self.vitest) if self.vitest else None,
            "available": self.available,
            "reason": self.reason,
        }


def _find_tool(name: str, repo_root: Path, environ) -> Path | None:
    """Locate *name* in the repo's ``node_modules/.bin`` or on PATH."""
    local = repo_root / "node_modules" / ".bin" / name
    if local.is_file():
        return local
    found = shutil.which(name, path=environ.get("PATH") or None)
    return Path(found) if found else None


def discover_context_hub(repo_root: str | Path | None = None, *,
                         environ=None) -> ContextHubAvailability:
    """Locate ContextHub and a way to run its TypeScript fingerprint.

    Resolution order for the repository: *repo_root*, then ``$CONTEXTHUB_DIR``,
    then ``~/projects/ContextHub``. Reports a non-empty compiled
    ``dist/audit-fingerprint.js`` plus any ``tsx``/``vitest`` runner found in
    the repo or on PATH. **Never raises**: a missing repository, a malformed
    path or missing tooling yields ``available=False`` with a ``reason`` —
    the parity test decides whether to skip on that (and only on that).
    """
    try:
        env = os.environ if environ is None else environ
        if repo_root is None:
            configured = env.get("CONTEXTHUB_DIR")
            repo_root = (
                Path(configured).expanduser()
                if configured
                else Path("~/projects/ContextHub").expanduser()
            )
        root = Path(repo_root).expanduser()
        if not root.is_dir():
            return ContextHubAvailability(
                reason=f"ContextHub repository not found at {root}"
            )

        compiled = root / "dist" / "audit-fingerprint.js"
        if not (compiled.is_file() and compiled.stat().st_size > 0):
            compiled = None
        tsx = _find_tool("tsx", root, env)
        vitest = _find_tool("vitest", root, env)
        reason = (
            ""
            if any((compiled, tsx, vitest))
            else "no compiled dist build, tsx or vitest found"
        )
        return ContextHubAvailability(
            repo_root=root,
            compiled_fingerprint=compiled,
            tsx=tsx,
            vitest=vitest,
            reason=reason,
        )
    except Exception as exc:  # noqa: BLE001 -- discovery must never raise
        return ContextHubAvailability(
            reason=f"ContextHub discovery failed: {exc}"
        )
