"""Linter execution and severity classification for code quality automation.

Provides:
  - classify_finding(): Map raw linter severity to a normalised level.
  - run_ruff(): Execute ruff on a project and return structured findings.
  - run_eslint(): Execute eslint on a project and return structured findings.
  - run_markdownlint(): Execute markdownlint on a project and return structured findings.
  - run_shellcheck(): Execute shellcheck on a project and return structured findings.
  - run_dotnet_format(): Execute dotnet format on a project and return structured findings.
  - run_linters_for_project(): Orchestrate detection + linting in one call.

Severity mapping
----------------
*Ruff rule-code prefix mapping:*
  - F (Pyflakes errors) → critical
  - E (pycodestyle errors), S (flake8-bandit/security) → high
  - W (pycodestyle warnings), D (pydocstyle), N (pep8-naming),
    UP (pyupgrade), ANN (flake8-annotations) → medium
  - C (mccabe complexity), default unknown → low
  - Any other unrecognised prefix → medium

*ESLint severity mapping:*
  - 2 / "error" → high
  - 1 / "warn" → medium
  - 0 / "off" → low

*Markdownlint severity mapping:*
  - error → high
  - warning → medium
  - default → medium

*Shellcheck severity mapping:*
  - error → high
  - warning → medium
  - default → medium

*dotnet-format severity mapping:*
  - All findings → medium (formatting issues)

Non-Python exclusion (ruff)
----------------------------
Ruff only ever lints Python. Any other file it scans — explicitly passed or
pulled in by a project's ruff config (``include``) — is mis-parsed as Python
and emits false-positive ``invalid-syntax`` findings. Both ruff paths
(explicit-file scope and whole-project scan, read-only and ``--fix``) are
therefore guarded by :data:`RUFF_NON_PYTHON_EXCLUDE`: a project-agnostic,
additive list of ``**/*.<ext>`` globs (TS/JS + ``.yaml``/``.yml``/``.json``/
``.toml``/``.md``) passed via ``--extend-exclude`` with ``--force-exclude``.
In addition, an explicit file scope (``files=[...]`` — e.g. the audit's git
changed-file list) is narrowed to :data:`PYTHON_SOURCE_EXTENSIONS`, because
``--extend-exclude`` alone does not cover explicitly-passed paths.
Genuine ``.py`` findings are never suppressed (CG-0MSXL2L0T009CA3I,
SA-0MT2Q10PX0078DEM, SA-0MSTMAPL40019JX5).

Skip reporting
--------------
Linter commands are resolved in the probe order project-local
``node_modules/.bin/<linter>`` → ``PATH`` → unavailable (see
:mod:`detection`). Each runner entry point (``run_ruff``, ``run_eslint``,
``run_markdownlint``, ``run_shellcheck``, ``run_dotnet_format``) returns an
additive ``skip`` key — ``{"reason": <code>}`` — whenever it did not lint
anything, so a linter that never ran can never be read as a clean scan. The
reason vocabulary is ``linter_unavailable`` (the probe resolved no binary),
``no_matching_files`` (no scanned file belongs to a language the linter
covers) and ``config_missing`` (the linter ran but found no configuration,
e.g. eslint). ``run_linters_for_project`` collects these into the report's
``skipped`` section; the refactor layer adds ``linter_disabled`` for a pass
excluded by ``--no-linter``.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import tomllib

from .detection import detect_languages, get_linters_for_language, probe_linter

try:
    from shared.main_checkout_guard import main_checkout_dev_commit_refusal
except ModuleNotFoundError:  # pragma: no cover - defensive, shared always ships
    main_checkout_dev_commit_refusal = None  # type: ignore[assignment]

LOG = logging.getLogger("code_review.linter_runner")

# ---------------------------------------------------------------------------
# Severity classification
# ---------------------------------------------------------------------------

# Ruff rule-code prefix → severity mapping
_RUFF_SEVERITY_MAP: dict[str, str] = {
    # Critical: Pyflakes errors (undefined names, unused imports, etc.)
    "F": "critical",
    # High: pycodestyle errors, security
    "E": "high",
    "S": "high",
    # Medium: pycodestyle warnings, docstring, naming, upgrade, annotations
    "W": "medium",
    "D": "medium",
    "N": "medium",
    "UP": "medium",
    "ANN": "medium",
    "B": "medium",       # flake8-bugbear
    "SIM": "medium",     # flake8-simplify
    "T20": "medium",     # flake8-print / flake8-debugger
    "PL": "medium",       # Pylint rules
    "RUF": "medium",      # Ruff-specific rules
    # Low: complexity, style
    "C": "low",
    "EXE": "low",        # executable-bit conventions (shebang without +x)
    "ISC": "low",         # implicit-string-concatenation
    "PIE": "low",         # flake8-pie
    "COM": "low",         # flake8-commas
}

_RUFF_DEFAULT_SEVERITY = "medium"

#: File extensions eslint is able to parse. Scoped lint runs must only ever
#: pass these targets to eslint: any other extension (``.py``, ``.md``, …) is
#: parsed as JavaScript and emits a fatal "Parsing error" that surfaces as a
#: blocking high-severity finding (SA-0MUA6W7P1007H2AU). Mirrors the ruff
#: extension guard in ``_run_ruff_check``.
ESLINT_EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx")

#: Python source extensions ruff is allowed to lint. ``_run_ruff_check`` and
#: ``_run_ruff_fix_mode`` narrow any explicit file list down to these before
#: building the ruff command (SA-0MSTMAPL40019JX5).
#:
#: Ruff natively targets ``.py``, ``.pyi`` and ``.ipynb`` notebooks. Other
#: extensions are NOT included even when they look Python-adjacent: ruff
#: parses an explicitly-passed ``.pyx`` (Cython) file as Python and emits
#: false-positive ``invalid-syntax`` findings, exactly like a YAML file, so
#: it belongs on the exclusion side, not here.
PYTHON_SOURCE_EXTENSIONS = (".py", ".pyi", ".ipynb")

# ---------------------------------------------------------------------------
# Skip reasons and probe plumbing (SA-0MXAQVN96002M843)
# ---------------------------------------------------------------------------

#: Machine-readable ``skip`` reasons returned by the runner entry points when a
#: linter did not run (additive ``skip`` key on the result dict).
SKIP_LINTER_UNAVAILABLE = "linter_unavailable"
SKIP_NO_MATCHING_FILES = "no_matching_files"
SKIP_CONFIG_MISSING = "config_missing"

#: Substrings (case-insensitive) eslint emits when no configuration is found.
_ESLINT_CONFIG_MISSING_MARKERS = (
    "couldn't find config",
    "no configuration file",
)


def _skip(reason: str) -> dict[str, str]:
    """Build an additive runner ``skip`` payload."""
    return {"reason": reason}


def _probe_linter_at(linter_name: str, root: Path) -> dict[str, Any]:
    """Probe *linter_name* resolving from the scan root *root*.

    Tolerates legacy one-argument ``probe_linter`` doubles (existing mocks
    accept only the linter name) so the additive probe contract does not
    break them.
    """
    try:
        return probe_linter(linter_name, project_root=root)
    except TypeError:
        return probe_linter(linter_name)


def _resolved_command(linter_name: str, probe: Any) -> str:
    """Return the executable to invoke from a probe result.

    A project-local binary is invoked by its resolved absolute path (it is not
    on PATH). A PATH-resolved linter keeps the bare *linter_name* so the
    command shape for repositories without a project-local linter is
    unchanged, and probe dicts without a ``command`` key (legacy test doubles)
    fall back to *linter_name* too.
    """
    if isinstance(probe, dict):
        command = probe.get("command")
        source = probe.get("source")
        if (
            isinstance(command, str)
            and command
            and source in (None, "project-local")
        ):
            return command
    return linter_name


def _eslint_config_missing(result: Any) -> bool:
    """True when an eslint invocation failed for want of a configuration file."""
    stderr = str(getattr(result, "stderr", "") or "").lower()
    stdout = str(getattr(result, "stdout", "") or "").lower()
    combined = f"{stderr}\n{stdout}"
    if any(marker in combined for marker in _ESLINT_CONFIG_MISSING_MARKERS):
        return True
    # eslint exits 2 on a fatal error; without a parseable report that is the
    # configuration-missing failure mode.
    return getattr(result, "returncode", None) == 2


def _python_source_files(files: list[str] | None) -> list[str]:
    """Narrow an explicit file scope down to lintable Python sources.

    Ruff lints explicitly-passed paths as Python regardless of extension
    (unless ``--force-exclude`` is given), so the audit's git changed-file
    list — which contains YAML/JSON/Markdown/… config files — must be
    filtered to :data:`PYTHON_SOURCE_EXTENSIONS` before any path is handed
    to ``ruff check`` (SA-0MSTMAPL40019JX5: a YAML changed file produced
    121 false-positive ``invalid-syntax`` findings). Shared by the read-only
    check and the ``--fix`` mode so the two can never diverge.

    Returns an empty list when nothing is lintable — callers skip ruff
    entirely in that case.
    """
    if not files:
        return []
    return [f for f in files if str(f).endswith(PYTHON_SOURCE_EXTENSIONS)]

#: Non-Python file extensions ruff must NEVER lint (SA-0MT2Q10PX0078DEM).
#:
#: Ruff is a Python linter: it only parses Python sources, but (a) a
#: project's ruff config may route other files into the checker (e.g.
#: ``include = ["*.py", "*.yaml"]``) and (b) explicitly passed paths are
#: linted as Python regardless of extension unless ``--force-exclude`` is
#: given. Either way a YAML/JSON/TOML/Markdown file mis-parsed as Python
#: emits false-positive ``invalid-syntax`` findings — e.g. the llm
#: project's ``proxy/config-cheap.yaml`` accumulated 155 of them in
#: LP-0MT1F4IQU00828FC.
#:
#: The value is pure gitignore-style globs — a deliberately additive,
#: project-agnostic list with no project-specific paths or names, so it
#: applies to ANY project root (same non-Python config extensions
#: everywhere). It is passed to BOTH ruff paths: the explicit-file scope
#: (``files=[...]``) and the whole-project scan (``files=None``). Genuine
#: ``.py`` findings are never suppressed — ``.py`` is not in the list.
RUFF_NON_PYTHON_EXCLUDE = ",".join(
    f"**/*{ext}"
    for ext in (
        # TS/JS are JavaScript, not Python (CG-0MSXL2L0T009CA3I: 627
        # false positives on a .ts file).
        ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
        # Non-Python configuration/docs files (SA-0MT2Q10PX0078DEM).
        ".yaml", ".yml", ".json", ".toml", ".md",
    )
)

#: Deterministic fallback rule selection for the ruff scan when a project has
#: no explicit ruff rule selection configured. Ruff's long-standing stable
#: default (the installed ruff 0.16.0 instead enables 413 rules by default,
#: including stylistic I001/ISC004/B023), so pinning it keeps audit results
#: independent of the ruff binary version (SA-0MY3W8HZT006U9QQ).
RUFF_DEFAULT_SELECT = "E4,E7,E9,F"


def _ruff_config_rule_selection_configured(root: Path) -> bool:
    """Return True when *root*'s ruff config sets an explicit rule selection.

    Only an explicit ``select`` / ``extend-select`` counts; a config that
    carries only ``per-file-ignores`` (created by audit remediation) does not,
    so the deterministic fallback still applies. A config that exists but
    cannot be parsed is treated as configured (fail open — never override a
    project's rules on a parse error).
    """
    root = Path(root)
    for name in ("ruff.toml", ".ruff.toml"):
        cfg = root / name
        if not cfg.is_file():
            continue
        try:
            data = tomllib.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return True
        sections = [data]
        lint = data.get("lint")
        if isinstance(lint, dict):
            sections.append(lint)
        return any(
            sec.get("select") is not None or sec.get("extend-select") is not None
            for sec in sections
        )

    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return True
        tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
        ruff = tool.get("ruff") if isinstance(tool.get("ruff"), dict) else {}
        lint = ruff.get("lint") if isinstance(ruff.get("lint"), dict) else {}
        return any(
            sec.get(key) is not None
            for sec in (ruff, lint)
            for key in ("select", "extend-select")
        )

    setup_cfg = root / "setup.cfg"
    if setup_cfg.is_file():
        try:
            text = setup_cfg.read_text(encoding="utf-8")
        except OSError:
            return True
        in_ruff = False
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if line.startswith("[") and line.endswith("]"):
                in_ruff = line[1:-1].strip().lower() == "ruff"
                continue
            if in_ruff and line:
                normalised = line.replace(" ", "")
                if normalised.startswith(
                    ("select=", "extend-select=", "extend_select=")
                ):
                    return True
        return False

    return False


def _append_deterministic_ruff_select(cmd: list[str], root: Path) -> None:
    """Append the fallback ``--select`` when the project has none configured."""
    if not _ruff_config_rule_selection_configured(root):
        cmd.extend(["--select", RUFF_DEFAULT_SELECT])


def _classify_ruff(code: str) -> str:
    """Classify a ruff rule code (e.g. ``F841``, ``E302``) to severity.

    The mapping uses the alphabetic prefix of the rule code.
    """
    # Extract alphabetic prefix
    prefix = ""
    for ch in code:
        if ch.isalpha():
            prefix += ch
        else:
            break

    # Try full prefix first (e.g. "ANN", "T20", "UP"), then single char
    if prefix in _RUFF_SEVERITY_MAP:
        return _RUFF_SEVERITY_MAP[prefix]
    if len(prefix) >= 1 and prefix[0] in _RUFF_SEVERITY_MAP:
        return _RUFF_SEVERITY_MAP[prefix[0]]

    return _RUFF_DEFAULT_SEVERITY


# ---------------------------------------------------------------------------
# Ruff config remediation (SA-0MSSSNOZN000LQKR Phase B — T2/F2)
# ---------------------------------------------------------------------------
#
# The false-positive screen (audit Phase 1) classifies ruff findings;
# confident-false-positive critical/high findings are remediated by a
# MINIMAL surgical ruff config edit (per-file-ignores targeted at the
# flagged files only) — never sweeping rule changes, never inline
# suppression comments in source files, and never touching
# ``_RUFF_SEVERITY_MAP`` / ``_classify_ruff`` (T2 AC2).


def locate_ruff_config(project_root: str | Path) -> Path:
    """Locate the ruff config file for *project_root*, creating one if missing.

    Resolution order (Q6 "create if needed", T2 AC1):

    1. ``ruff.toml`` that already exists → returned unchanged.
    2. ``pyproject.toml`` that exists → gains a ``[tool.ruff]`` section when
       absent (a created pyproject-format config), then returned.
    3. Neither exists → ``ruff.toml`` is created (standalone format).

    The created config is an empty ruff section: the remediation edit
    (``apply_ruff_remediation``) fills in the ``per-file-ignores`` entries.
    """
    root = Path(project_root)
    ruff_toml = root / "ruff.toml"
    if ruff_toml.exists():
        return ruff_toml
    pyproject = root / "pyproject.toml"
    if pyproject.exists():
        text = pyproject.read_text(encoding="utf-8")
        if "[tool.ruff]" not in text:
            if text and not text.endswith("\n"):
                text += "\n"
            pyproject.write_text(text + "\n[tool.ruff]\n", encoding="utf-8")
        return pyproject
    ruff_toml.write_text(
        "# Ruff configuration (created by audit remediation)\n",
        encoding="utf-8",
    )
    return ruff_toml


def apply_ruff_remediation(config_path: str | Path,
                          targets: list[dict]) -> bool:
    """Add minimal ``per-file-ignores`` entries for the flagged files.

    *targets* is a list of screen entries (``{"finding": {...}}``) whose
    ``finding`` carries ``file`` + ``code``. Only the flagged file+rule
    pairs are ignored — no sweeping rule changes, no inline suppression
    comments in source files, and
    the severity classifier is never touched (T2 AC2).

    The section header depends on the config format: ``[per-file-ignores]``
    for ``ruff.toml`` and ``[tool.ruff.per-file-ignores]`` for
    ``pyproject.toml``. Existing entries are merged (idempotent).

    E902 (IO error) findings and machine-absolute file paths are skipped
    because they cannot be remediated via per-file-ignores and would
    pollute config with junk entries (SA-0MSXVXVUL0011JKX).

    Returns True when the file was modified, False when there was nothing
    to add (all entries already present, or no file+code pairs).
    """
    entries: dict[str, list[str]] = {}
    for t in targets or []:
        finding = t.get("finding", {}) if isinstance(t, dict) else {}
        file = finding.get("file", "")
        code = finding.get("code", "")
        # Skip E902 (IO error — not fixable via per-file-ignores) and
        # machine-absolute paths (would pollute config with junk keys).
        if code == "E902" or os.path.isabs(file):
            continue
        if file and code:
            entries.setdefault(file, [])
            if code not in entries[file]:
                entries[file].append(code)
    if not entries:
        return False

    config_path = Path(config_path)
    section = (
        "per-file-ignores"
        if config_path.name == "ruff.toml"
        else "tool.ruff.per-file-ignores"
    )
    text = config_path.read_text(encoding="utf-8")
    new_text = _merge_per_file_ignores(text, section, entries)
    if new_text == text:
        return False
    config_path.write_text(new_text, encoding="utf-8")
    return True


def _merge_per_file_ignores(text: str, section: str,
                            entries: dict[str, list[str]]) -> str:
    """Merge ``{file: [codes]}`` into the TOML *section*, preserving the rest.

    Handles both an existing section (merging/updating its keys) and a
    missing section (appended at the end). The file body outside the
    section is preserved verbatim.
    """
    header = f"[{section}]"
    lines = text.splitlines(keepends=True)
    section_idx = next(
        (i for i, ln in enumerate(lines) if ln.strip() == header), None
    )

    merged: dict[str, list[str]] = {}
    body_end = len(lines)
    if section_idx is not None:
        i = section_idx + 1
        while i < len(lines):
            ln = lines[i].strip()
            if ln.startswith("["):
                body_end = i
                break
            if "=" in ln and not ln.startswith("#"):
                key, _, val = ln.partition("=")
                try:
                    k = key.strip().strip('"').strip("'")
                    parsed = tomllib.loads(f"x = {val.strip()}")
                    v = parsed.get("x")
                    if isinstance(v, list):
                        merged[k] = [str(x) for x in v]
                except tomllib.TOMLDecodeError:
                    pass
            i += 1
        body_end = i
    else:
        body_end = len(lines)

    for file, codes in entries.items():
        existing = merged.setdefault(file, [])
        for c in codes:
            if c not in existing:
                existing.append(c)

    body = "".join(
        f"{json.dumps(file)} = {json.dumps(codes)}\n"
        for file, codes in merged.items()
    )
    if section_idx is None:
        if text and not text.endswith("\n"):
            text += "\n"
        return text + f"\n[{section}]\n" + body
    return "".join(lines[:section_idx]) + f"[{section}]\n" + body + "".join(lines[body_end:])


def _classify_eslint(severity: Any) -> str:
    """Classify an eslint message severity to a normalised level.

    Accepts numeric (0, 1, 2) and string ("off", "warn", "error") values,
    as well as string representations of numbers ("0", "1", "2").
    """
    # Normalise string representations
    if isinstance(severity, str):
        if severity.lower() in ("error",):
            return "high"
        if severity.lower() in ("warn", "warning"):
            return "medium"
        if severity.lower() == "off":
            return "low"
        # Try parsing as number
        try:
            severity = int(severity)
        except (ValueError, TypeError):
            return "low"

    if severity == 2:
        return "high"
    if severity == 1:
        return "medium"
    # 0 or anything else
    return "low"


def _run_eslint_findings(
    result: Any,
) -> list[dict[str, Any]]:
    """Parse eslint JSON output into findings.

    Args:
        result: A CompletedProcess-like object from running eslint.

    Returns:
        A list of finding dicts.
    """
    findings: list[dict[str, Any]] = []
    output = result.stdout.strip() if hasattr(result, "stdout") else ""
    if not output:
        return []

    try:
        raw = json.loads(output)
    except json.JSONDecodeError:
        return []

    if not isinstance(raw, list):
        return []

    for file_result in raw:
        if not isinstance(file_result, dict):
            continue
        file_path = str(file_result.get("filePath", ""))
        messages = file_result.get("messages", [])
        if not isinstance(messages, list):
            continue

        for msg in messages:
            if not isinstance(msg, dict):
                continue
            severity_val = msg.get("severity", 1)
            severity = classify_finding("eslint", severity_val)
            findings.append({
                "file": file_path,
                "line": msg.get("line", 0),
                "severity": severity,
                "message": msg.get("message", ""),
                "linter": "eslint",
                "code": msg.get("ruleId", ""),
            })

    return findings


def _run_eslint_check_pass(
    root: Path,
    runner: Callable,
    files: list[str] | None = None,
    command: str = "eslint",
) -> tuple[list[dict[str, Any]], bool]:
    """Run an eslint check pass and report a missing configuration.

    Returns:
        ``(findings, config_missing)`` — ``config_missing`` is True when the
        invocation failed because eslint could not find a configuration file.
    """
    if files:
        js_files = [
            str(f) for f in files
            if str(f).lower().endswith(ESLINT_EXTENSIONS)
        ]
        if not js_files:
            return [], False
        cmd = [command, *js_files, "-f", "json", "--quiet"]
    else:
        cmd = [command, str(root), "-f", "json", "--quiet"]
    result = _invoke_pinned(runner, cmd, root)

    if _eslint_config_missing(result):
        return [], True

    if result.returncode not in (0, 1):
        return [], False

    return _run_eslint_findings(result), False


def _run_eslint_findings_check(
    root: Path,
    runner: Callable,
    files: list[str] | None = None,
    command: str = "eslint",
) -> list[dict[str, Any]]:
    """Run eslint check (without fix) and return structured findings.

    When ``files`` is a non-empty scope it is filtered to JS/TS extensions;
    if no JS/TS target remains, eslint is skipped and ``[]`` returned. This
    prevents eslint from mis-parsing Python (and other) files as JavaScript
    and emitting false blocking findings (SA-0MUA6W7P1007H2AU).

    Args:
        root: The project root path.
        runner: Subprocess runner callable.
        files: Optional scoped file list. Empty/absent means whole project.
        command: The resolved executable to invoke (default: ``eslint``).

    Returns:
        A list of finding dicts.
    """
    findings, _ = _run_eslint_check_pass(root, runner, files, command)
    return findings


def _run_ruff_check(
    root: Path,
    runner: Callable,
    files: list[str] | None = None,
    command: str = "ruff",
) -> list[dict[str, Any]]:
    """Run ruff check (without fix) and return structured findings.

    Excludes every non-Python extension in :data:`RUFF_NON_PYTHON_EXCLUDE`
    (TS/JS, plus YAML/YML/JSON/TOML/Markdown config and docs files) via
    ``--extend-exclude`` + ``--force-exclude`` so ruff never mis-parses them
    as Python and emits false-positive ``invalid-syntax`` findings
    (CG-0MSXL2L0T009CA3I: 627 false positives on a .ts file;
    SA-0MT2Q10PX0078DEM: 155 on a .yaml file).

    Both paths are guarded, additively and independently of the project:

    * **Explicit-file scope** (``files=[...]``) — the list is narrowed to
      :data:`PYTHON_SOURCE_EXTENSIONS` AND the exclusion is passed with
      ``--force-exclude`` (ruff lints explicitly-passed paths regardless of
      ``exclude`` unless ``--force-exclude`` is given).
    * **Whole-project scan** (``files`` empty/None) — ruff is pointed at
      ``root`` with the same ``--extend-exclude``/``--force-exclude``, so a
      project whose ruff config routes ``*.yaml`` (or any other non-Python
      extension) into the checker is still safe.

    Args:
        root: The project root path.
        runner: Subprocess runner callable.
        files: Optional explicit file scope.

    Returns:
        A list of finding dicts.
    """
    findings: list[dict[str, Any]] = []

    # Only pass Python files explicitly: ruff lints explicitly-passed paths
    # regardless of `exclude` unless `--force-exclude` is given, so filter
    # the file list down to Python extensions AND force-exclude.
    if files:
        py_files = _python_source_files(files)
        if not py_files:
            return []
        cmd = [command, "check", *[str(f) for f in py_files],
               "--extend-exclude", RUFF_NON_PYTHON_EXCLUDE,
               "--force-exclude",
               "--output-format", "json", "--quiet"]
    else:
        cmd = [command, "check", str(root),
               "--extend-exclude", RUFF_NON_PYTHON_EXCLUDE,
               "--force-exclude",
               "--output-format", "json", "--quiet"]
    _append_deterministic_ruff_select(cmd, root)
    result = _invoke_pinned(runner, cmd, root)

    if result.returncode not in (0, 1):
        return []

    output = result.stdout.strip()
    if not output:
        return []

    try:
        raw = json.loads(output)
    except json.JSONDecodeError:
        return []

    if not isinstance(raw, list):
        return []

    for item in raw:
        if not isinstance(item, dict):
            continue

        code = str(item.get("code", ""))
        severity = classify_finding("ruff", code)
        loc = item.get("location", {}) or {}
        findings.append({
            "file": str(item.get("filename", "")),
            "line": loc.get("row", 0) if isinstance(loc, dict) else 0,
            "severity": severity,
            "message": item.get("message", ""),
            "linter": "ruff",
            "code": code,
        })

    return findings


def classify_finding(linter: str, raw_severity: Any) -> str:
    """Map a linter's raw severity value to a normalised severity level.

    Args:
        linter: The linter name (``"ruff"``, ``"eslint"``, ``"markdownlint"``,
                ``"shellcheck"``, ``"dotnet-format"``).
        raw_severity: The raw severity value from the linter's output.
                      For ruff this is a rule code like ``"F841"``.
                      For eslint this is a number (0,1,2) or label.
                      For markdownlint/shellcheck this is a string label.
                      For dotnet-format this is ignored (always medium).

    Returns:
        One of ``"critical"``, ``"high"``, ``"medium"``, ``"low"``.
    """
    if linter == "ruff":
        return _classify_ruff(str(raw_severity) if raw_severity is not None else "")
    elif linter == "eslint":
        return _classify_eslint(raw_severity)
    elif linter == "markdownlint":
        return _classify_markdownlint(raw_severity)
    elif linter == "shellcheck":
        return _classify_shellcheck(raw_severity)
    elif linter == "dotnet-format":
        return "medium"
    # Unknown linter
    return "medium"


def _classify_markdownlint(severity: Any) -> str:
    """Classify a markdownlint severity to normalised level.

    Args:
        severity: The severity value (typically "error" or "warning").

    Returns:
        One of "high", "medium", "low".
    """
    if isinstance(severity, str):
        if severity.lower() in ("error",):
            return "high"
        if severity.lower() in ("warn", "warning"):
            return "medium"
    return "medium"


def _classify_shellcheck(severity: Any) -> str:
    """Classify a shellcheck severity to normalised level.

    Args:
        severity: The severity value (typically "error" or "warning").

    Returns:
        One of "high", "medium", "low".
    """
    if isinstance(severity, str):
        if severity.lower() in ("error",):
            return "high"
        if severity.lower() in ("warn", "warning"):
            return "medium"
    return "medium"


# ---------------------------------------------------------------------------
# Linter runners
# ---------------------------------------------------------------------------


def _run_subprocess(cmd: list[str], cwd: str | Path | None = None) -> subprocess.CompletedProcess:
    """Run a subprocess and return the result.

    Uses ``subprocess.run`` with text mode and captured output.
    Returns the CompletedProcess on any outcome (caller checks returncode).
    """
    try:
        result = subprocess.run(  # noqa: PLW1510
            cmd,
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=120,
        )
        return result
    except FileNotFoundError:
        # Linter binary not found
        return subprocess.CompletedProcess(
            args=cmd, returncode=-1,
            stdout="", stderr=f"Binary not found: {cmd[0]}",
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=cmd, returncode=-1,
            stdout="", stderr=f"Timed out: {' '.join(cmd)}",
        )


def _invoke_pinned(runner: Callable, cmd: list[str], root: Path) -> Any:
    """Invoke *runner* with the subprocess cwd pinned to *root*.

    A linter's path arguments are resolved by the **child** process, so
    invoking it with the inherited process cwd ties the scan to wherever the
    caller happens to stand. The audit validates its file scope against
    ``project_root`` (the audit code root) but may itself run from a different
    repository; the mismatch produced ghost ``E902 No such file or directory``
    findings for files that exist under ``project_root`` and no longer exist
    in the scanning repo (WL-0MWVZEZXC00748QD, evidence
    WL-0MWTZEDWG008YMGQ).

    Pinning the cwd also fixes ruff config discovery, which walks up from the
    effective cwd rather than from the passed paths.

    Test doubles (and legacy call sites) often accept only ``cmd``; a stub
    that rejects the ``cwd`` keyword is retried without it so the pin never
    breaks an injectable runner that cannot take one.

    Args:
        runner: Subprocess runner callable.
        cmd: The command to execute.
        root: The project root the command's paths were validated against.

    Returns:
        Whatever *runner* returns.
    """
    try:
        return runner(cmd, cwd=str(root))
    except TypeError as exc:
        if "cwd" not in str(exc):
            raise
        return runner(cmd)


def _commit_changes(
    root: Path,
    linter_name: str,
    runner: Callable | None = None,
) -> bool:
    """Stage and commit any changes made by a linter.

    Refuses — returning ``False`` without staging or committing — when the
    commit would land on ``dev`` in the **main checkout**: that poisons the
    shared ref and blocks every worktree start (SA-0MWM8XZNI0028SRU). A
    deliberate operator hot-fix can opt in with
    ``ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1``. The guard fails open when the
    checkout state cannot be determined (a bare ``root`` in a unit test).

    Args:
        root: The project root path.
        linter_name: The name of the linter (for commit message).
        runner: Optional injectable runner for testing.

    Returns:
        True if changes were committed, False otherwise.
    """
    if runner is None:
        runner = _run_subprocess

    if main_checkout_dev_commit_refusal is not None:
        refusal = main_checkout_dev_commit_refusal(root)
        if refusal:
            LOG.warning("linter auto-fix commit skipped: %s", refusal)
            return False

    try:
        # Check if there are changes to commit
        check = runner(["git", "status", "--porcelain"], cwd=root)
        if not check.stdout.strip():
            return False

        # Stage all changes
        runner(["git", "add", "."], cwd=root)

        # Commit
        msg = f"Auto-fix: {linter_name} applied fixes"
        runner(["git", "commit", "-m", msg], cwd=root)
        return True
    except Exception:  # noqa: BLE001
        # Silently fail - don't block the main flow
        return False


def _normalize_paths(root: str | os.PathLike[str] | None = None) -> Path:
    """Normalise the project root to an absolute Path."""
    if root is None:
        return Path.cwd().resolve()
    return Path(root).resolve()


def _run_linter_fix_mode(
    linter_name: str,
    root: Path,
    runner: Callable,
    *,
    fix_cmd_builder: Callable[[Path], list[str]],
    rescan_cmd_builder: Callable[[Path], list[str]],
    fixes_detected: Callable[[Any, str], bool],
    rescan_parser: Callable[[Any], list[dict[str, Any]]],
    commit_after_fix: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Run a linter in fix mode: fix → detect → optionally commit → rescan.

    Args:
        linter_name: The linter name (for logging/commit messages).
        root: The project root path.
        runner: Subprocess runner callable.
        fix_cmd_builder: Builds the fix command from the project root.
        rescan_cmd_builder: Builds the rescan (post-fix) command.
        fixes_detected: Callable that checks if fixes were applied,
                        receives (result, stdout_output) and returns bool.
        rescan_parser: Parses the rescan output into finding dicts.
        commit_after_fix: Whether to commit changes after fixing.

    Returns:
        A tuple of (findings, fixes_applied).
    """
    # Step 1: Run fix
    cmd = fix_cmd_builder(root)
    result = _invoke_pinned(runner, cmd, root)

    if result.returncode not in (0, 1):
        return [], False

    # Step 2: Detect if fixes were applied
    output = result.stdout.strip() if hasattr(result, "stdout") else ""
    applied = fixes_detected(result, output)

    # Step 3: Optionally commit changes
    if applied and commit_after_fix:
        _commit_changes(root, linter_name, runner=runner)

    # Step 4: Rescan
    cmd = rescan_cmd_builder(root)
    result = _invoke_pinned(runner, cmd, root)

    findings = rescan_parser(result)
    return findings, bool(applied)


def _run_ruff_fix_mode(
    root: Path,
    runner: Callable,
    files: list[str] | None = None,
    command: str = "ruff",
) -> tuple[list[dict[str, Any]], bool]:
    """Run ruff check --fix and return remaining findings.

    Excludes every non-Python extension in :data:`RUFF_NON_PYTHON_EXCLUDE`
    on BOTH the fix pass and the rescan pass, for the explicit-file scope
    and the whole-project scan alike (see :func:`_run_ruff_check` for the
    rationale — ruff must never parse YAML/JSON/TOML/Markdown/TS/JS as
    Python).
    """

    # Only pass Python files explicitly (see _run_ruff_check note).
    _py_files = _python_source_files(files)

    # An explicit scope with nothing lintable must NOT fall back to a
    # whole-project scan: --fix would then rewrite files outside the
    # caller's scope (the audit's changed-file list). Same early exit as
    # _run_ruff_check.
    if files and not _py_files:
        return [], False

    def fix_cmd(root: Path) -> list[str]:
        if _py_files:
            cmd = [command, "check", *[str(f) for f in _py_files], "--fix",
                   "--extend-exclude", RUFF_NON_PYTHON_EXCLUDE,
                   "--force-exclude",
                   "--output-format", "json", "--quiet"]
        else:
            cmd = [command, "check", str(root), "--fix",
                   "--extend-exclude", RUFF_NON_PYTHON_EXCLUDE,
                   "--force-exclude",
                   "--output-format", "json", "--quiet"]
        _append_deterministic_ruff_select(cmd, root)
        return cmd

    def rescan_cmd(root: Path) -> list[str]:
        if _py_files:
            cmd = [command, "check", *[str(f) for f in _py_files],
                   "--extend-exclude", RUFF_NON_PYTHON_EXCLUDE,
                   "--force-exclude",
                   "--output-format", "json", "--quiet"]
        else:
            cmd = [command, "check", str(root),
                   "--extend-exclude", RUFF_NON_PYTHON_EXCLUDE,
                   "--force-exclude",
                   "--output-format", "json", "--quiet"]
        _append_deterministic_ruff_select(cmd, root)
        return cmd

    def fixes_detected(result: Any, output: str) -> bool:
        if result.returncode == 1:
            return True
        if output:
            try:
                raw = json.loads(output)
                return isinstance(raw, list) and len(raw) > 0
            except (json.JSONDecodeError, ValueError):
                pass
        return False

    def rescan_parser(result: Any) -> list[dict[str, Any]]:
        findings: list[dict[str, Any]] = []
        if result.returncode != 1:
            return findings
        output = result.stdout.strip() if hasattr(result, "stdout") else ""
        if not output:
            return findings
        try:
            raw = json.loads(output)
        except json.JSONDecodeError:
            return findings
        if not isinstance(raw, list):
            return findings
        for item in raw:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code", ""))
            severity = classify_finding("ruff", code)
            loc = item.get("location", {}) or {}
            findings.append({
                "file": str(item.get("filename", "")),
                "line": loc.get("row", 0) if isinstance(loc, dict) else 0,
                "severity": severity,
                "message": item.get("message", ""),
                "linter": "ruff",
                "code": code,
            })
        return findings

    return _run_linter_fix_mode(
        "ruff", root, runner,
        fix_cmd_builder=fix_cmd,
        rescan_cmd_builder=rescan_cmd,
        fixes_detected=fixes_detected,
        rescan_parser=rescan_parser,
        commit_after_fix=False,
    )


def _run_eslint_fix_mode(
    root: Path,
    runner: Callable,
    files: list[str] | None = None,
    command: str = "eslint",
) -> tuple[list[dict[str, Any]], bool]:
    """Run eslint --fix and return remaining findings.

    Scoped runs filter ``files`` to JS/TS extensions before building the fix
    and rescan commands; when no JS/TS target remains, eslint is skipped
    entirely and ``([], False)`` is returned (SA-0MUA6W7P1007H2AU).
    """
    if files:
        js_files = [
            str(f) for f in files
            if str(f).lower().endswith(ESLINT_EXTENSIONS)
        ]
        if not js_files:
            return [], False
    else:
        js_files = []

    def fix_cmd(root: Path) -> list[str]:
        if js_files:
            return [command, *js_files, "-f", "json", "--fix", "--quiet"]
        return [command, str(root), "-f", "json", "--fix", "--quiet"]

    def rescan_cmd(root: Path) -> list[str]:
        if js_files:
            return [command, *js_files, "-f", "json", "--quiet"]
        return [command, str(root), "-f", "json", "--quiet"]

    def fixes_detected(result: Any, output: str) -> bool:
        if result.returncode == 1:
            return True
        if output:
            try:
                raw = json.loads(output)
                if isinstance(raw, list):
                    for file_result in raw:
                        if isinstance(file_result, dict):
                            msgs = file_result.get("messages", [])
                            if msgs:
                                return True
            except (json.JSONDecodeError, ValueError):
                pass
        return False

    def rescan_parser(result: Any) -> list[dict[str, Any]]:
        return _run_eslint_findings(result)

    return _run_linter_fix_mode(
        "eslint", root, runner,
        fix_cmd_builder=fix_cmd,
        rescan_cmd_builder=rescan_cmd,
        fixes_detected=fixes_detected,
        rescan_parser=rescan_parser,
        commit_after_fix=True,
    )


def run_ruff(
    project_root: str | os.PathLike[str] | None = None,
    runner: Any = None,
    fix: bool = False,
    files: list[str] | None = None,
) -> dict[str, Any]:
    """Run ruff check on the given project root and return structured findings.

    Only runs if the linter is available on PATH and Python files are detected.
    All non-Python extensions (:data:`RUFF_NON_PYTHON_EXCLUDE` — TS/JS plus
    YAML/YML/JSON/TOML/Markdown) are excluded from BOTH the explicit-file
    scope and the whole-project scan to prevent false-positive lint findings:
    ruff would otherwise mis-parse those files as Python
    (CG-0MSXL2L0T009CA3I, SA-0MT2Q10PX0078DEM).

    Args:
        project_root: Path to the project root (default: cwd).
        runner: Optional injectable runner for testing (must be a callable
                accepting a list of strings and returning a
                ``subprocess.CompletedProcess``-like object).
        fix: If True, run ruff with ``--fix`` to auto-fix issues, then re-scan
             for remaining (non-fixable) issues.
        files: Optional list of file paths to scope the scan to.

    Returns:
        A dict with keys:
          - ``findings``: list of finding dicts
          - ``fixes_applied``: bool — True if any fixes were applied
          - ``skip``: (present only when ruff did not run) ``{"reason": ...}``
            — ``"linter_unavailable"`` or ``"no_matching_files"``.
        Returns empty findings and ``fixes_applied: False`` if ruff is not
        resolvable or no Python files exist.
    """
    root = _normalize_paths(project_root)
    probe = _probe_linter_at("ruff", root)
    if not probe.get("available"):
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_LINTER_UNAVAILABLE),
        }

    command = _resolved_command("ruff", probe)
    languages = detect_languages(root)

    if "python" not in languages:
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_NO_MATCHING_FILES),
        }

    if files and not _python_source_files(files):
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_NO_MATCHING_FILES),
        }

    if runner is None:
        runner = _run_subprocess

    if fix:
        findings, fixes_applied = _run_ruff_fix_mode(
            root, runner, files=files, command=command
        )
    else:
        findings = _run_ruff_check(root, runner, files=files, command=command)
        fixes_applied = False

    return {"findings": findings, "fixes_applied": fixes_applied}


def run_eslint(
    project_root: str | os.PathLike[str] | None = None,
    runner: Any = None,
    fix: bool = False,
    files: list[str] | None = None,
) -> dict[str, Any]:
    """Run eslint on the given project root and return structured findings.

    Only runs if eslint is available on PATH and TypeScript files are detected.

    Args:
        project_root: Path to the project root (default: cwd).
        runner: Optional injectable runner for testing.
        fix: If True, run eslint with ``--fix`` to auto-fix issues, then re-scan
             for remaining (non-fixable) issues.

    Returns:
        A dict with keys:
          - ``findings``: list of finding dicts
          - ``fixes_applied``: bool — True if any fixes were applied
          - ``skip``: (present only when eslint did not run, or failed for
            want of a configuration) ``{"reason": ...}`` — one of
            ``"linter_unavailable"``, ``"no_matching_files"`` or
            ``"config_missing"``.
    """
    root = _normalize_paths(project_root)
    probe = _probe_linter_at("eslint", root)
    if not probe.get("available"):
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_LINTER_UNAVAILABLE),
        }

    command = _resolved_command("eslint", probe)
    languages = detect_languages(root)

    if "typescript" not in languages and "javascript" not in languages:
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_NO_MATCHING_FILES),
        }

    if files and not [
        f for f in files if str(f).lower().endswith(ESLINT_EXTENSIONS)
    ]:
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_NO_MATCHING_FILES),
        }

    if runner is None:
        runner = _run_subprocess

    if fix:
        findings, fixes_applied = _run_eslint_fix_mode(
            root, runner, files, command=command
        )
        return {"findings": findings, "fixes_applied": fixes_applied}

    findings, config_missing = _run_eslint_check_pass(
        root, runner, files, command
    )
    if config_missing:
        return {
            "findings": findings,
            "fixes_applied": False,
            "skip": _skip(SKIP_CONFIG_MISSING),
        }

    return {"findings": findings, "fixes_applied": False}


# ---------------------------------------------------------------------------
# Phase 2 Linter runners
# ---------------------------------------------------------------------------


def run_markdownlint(
    project_root: str | os.PathLike[str] | None = None,
    runner: Any = None,
    fix: bool = False,
    files: list[str] | None = None,
) -> dict[str, Any]:
    """Run markdownlint on the given project root and return structured findings.

    Only runs if the linter is available on PATH and Markdown files are detected.

    Args:
        project_root: Path to the project root (default: cwd).
        runner: Optional injectable runner for testing.
        fix: If True, run markdownlint with ``--fix`` to auto-fix issues, then
             re-scan for remaining (non-fixable) issues.

    Returns:
        A dict with keys:
          - ``findings``: list of finding dicts
          - ``fixes_applied``: bool — True if any fixes were applied
          - ``skip``: (present only when markdownlint did not run) ``{"reason": ...}``
            — ``"linter_unavailable"`` or ``"no_matching_files"``.
    """
    root = _normalize_paths(project_root)
    probe = _probe_linter_at("markdownlint", root)
    if not probe.get("available"):
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_LINTER_UNAVAILABLE),
        }

    command = _resolved_command("markdownlint", probe)
    languages = detect_languages(root)

    if "markdown" not in languages:
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_NO_MATCHING_FILES),
        }

    if runner is None:
        runner = _run_subprocess

    fixes_applied = False

    if fix:
        # Run markdownlint with --fix to auto-fix issues
        if files:
            cmd = [command, "--fix", "--json", *[str(f) for f in files]]
        else:
            cmd = [command, "--fix", "--json", str(root)]
        result = _invoke_pinned(runner, cmd, root)

        # markdownlint may exit 0 or 1; check if fixes were applied by
        # looking at git changes
        _commit_changes(root, "markdownlint", runner=runner)
        fixes_applied = True

        # Re-scan to get remaining issues
        if files:
            cmd = [command, "--json", *[str(f) for f in files]]
        else:
            cmd = [command, "--json", str(root)]
        result = _invoke_pinned(runner, cmd, root)
    else:
        # Normal check mode
        if files:
            cmd = [command, "--json", *[str(f) for f in files]]
        else:
            cmd = [command, "--json", str(root)]
        result = _invoke_pinned(runner, cmd, root)

    findings: list[dict[str, Any]] = []
    if result.returncode not in (0, 1):
        return {"findings": findings, "fixes_applied": fixes_applied}

    output = result.stdout.strip()
    if not output:
        return {"findings": findings, "fixes_applied": fixes_applied}

    try:
        raw = json.loads(output)
    except json.JSONDecodeError:
        return {"findings": findings, "fixes_applied": fixes_applied}

    if not isinstance(raw, list):
        return {"findings": findings, "fixes_applied": fixes_applied}

    for item in raw:
        if not isinstance(item, dict):
            continue
        severity = classify_finding("markdownlint", item.get("severity", "warning"))
        findings.append({
            "file": str(item.get("path", "")),
            "line": item.get("lineNumber", 0),
            "severity": severity,
            "message": item.get("message", ""),
            "linter": "markdownlint",
            "code": str(item.get("rule", "")),
        })

    return {"findings": findings, "fixes_applied": fixes_applied}


def run_shellcheck(
    project_root: str | os.PathLike[str] | None = None,
    runner: Any = None,
    files: list[str] | None = None,
) -> dict[str, Any]:
    """Run shellcheck on the given project root and return structured findings.

    Only runs if shellcheck is resolvable and Shell files are detected.

    Args:
        project_root: Path to the project root (default: cwd).
        runner: Optional injectable runner for testing.
        files: Optional list of file paths to scope the scan to.

    Returns:
        A dict with keys ``findings`` (list of finding dicts), ``fixes_applied``
        (always False — shellcheck has no fix mode) and, when shellcheck did
        not run, ``skip`` (``{"reason": "linter_unavailable" |
        "no_matching_files"}``).
    """
    root = _normalize_paths(project_root)
    probe = _probe_linter_at("shellcheck", root)
    if not probe.get("available"):
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_LINTER_UNAVAILABLE),
        }

    command = _resolved_command("shellcheck", probe)
    languages = detect_languages(root)

    if "shell" not in languages:
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_NO_MATCHING_FILES),
        }

    if runner is None:
        runner = _run_subprocess

    findings: list[dict[str, Any]] = []

    # Find shell scripts to check
    shell_files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for filename in filenames:
            ext = os.path.splitext(filename)[1].lower()
            if ext in {".sh", ".bash", ".zsh", ".ksh"}:
                shell_files.append(Path(dirpath) / filename)

    if not shell_files:
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_NO_MATCHING_FILES),
        }

    # Scope to the provided file list when given (SA-0MSKB6VWU000RT58).
    if files:
        scoped = {str(Path(f).resolve()) for f in files}
        shell_files = [p for p in shell_files if str(p.resolve()) in scoped]
        if not shell_files:
            return {
                "findings": [],
                "fixes_applied": False,
                "skip": _skip(SKIP_NO_MATCHING_FILES),
            }

    for shell_file in shell_files:
        cmd = [command, "-f", "json", str(shell_file)]
        result = _invoke_pinned(runner, cmd, root)

        if result.returncode not in (0, 1):
            continue

        output = result.stdout.strip()
        if not output:
            continue

        try:
            raw = json.loads(output)
        except json.JSONDecodeError:
            continue

        # shellcheck -f json outputs a list of diagnostics
        diagnostics = raw if isinstance(raw, list) else [raw]
        for diag in diagnostics:
            if not isinstance(diag, dict):
                continue
            severity = classify_finding("shellcheck", diag.get("severity", "warning"))
            findings.append({
                "file": str(diag.get("file", "")),
                "line": diag.get("line", 0),
                "severity": severity,
                "message": diag.get("message", ""),
                "linter": "shellcheck",
                "code": str(diag.get("code", "")),
            })

    return {"findings": findings, "fixes_applied": False}


def run_dotnet_format(
    project_root: str | os.PathLike[str] | None = None,
    runner: Any = None,
    fix: bool = False,
    files: list[str] | None = None,
) -> dict[str, Any]:
    """Run dotnet-format on the given project root and return structured findings.

    Only runs if dotnet-format is available on PATH and C# files are detected.

    Args:
        project_root: Path to the project root (default: cwd).
        runner: Optional injectable runner for testing.
        fix: If True, run dotnet format without ``--verify-no-changes`` to
             auto-format files.

    Returns:
        A dict with keys:
          - ``findings``: list of finding dicts
          - ``fixes_applied``: bool — True if any formatting was applied
          - ``skip``: (present only when dotnet-format did not run)
            ``{"reason": ...}`` — ``"linter_unavailable"`` or
            ``"no_matching_files"``.
    """
    root = _normalize_paths(project_root)
    probe = _probe_linter_at("dotnet-format", root)
    if not probe.get("available"):
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_LINTER_UNAVAILABLE),
        }

    languages = detect_languages(root)

    if "csharp" not in languages:
        return {
            "findings": [],
            "fixes_applied": False,
            "skip": _skip(SKIP_NO_MATCHING_FILES),
        }

    if runner is None:
        runner = _run_subprocess

    fixes_applied = False

    if fix:
        # Auto-format mode: run without --verify-no-changes
        cmd = ["dotnet", "format", str(root), "--verbosity", "quiet"]
        result = _invoke_pinned(runner, cmd, root)

        # Check if changes were made by looking at git status
        status = _run_subprocess(["git", "status", "--porcelain"], cwd=root)
        if status.stdout.strip():
            fixes_applied = True
            _commit_changes(root, "dotnet-format", runner=runner)

        # Re-scan for remaining issues (should be none after fix, but check)
        cmd = ["dotnet", "format", str(root), "--verify-no-changes", "--verbosity", "quiet"]
        result = _invoke_pinned(runner, cmd, root)
    else:
        # Normal check mode
        cmd = ["dotnet", "format", str(root), "--verify-no-changes", "--verbosity", "quiet"]
        result = _invoke_pinned(runner, cmd, root)

    findings: list[dict[str, Any]] = []
    if result.returncode not in (0, 1):
        return {"findings": findings, "fixes_applied": fixes_applied}

    output = (result.stdout + result.stderr).strip()
    if not output:
        return {"findings": findings, "fixes_applied": fixes_applied}

    # dotnet format outputs file paths for violations
    scoped = None
    if files:
        scoped = {str(Path(f).resolve()) for f in files}
    for line in output.splitlines():
        line = line.strip()
        if line and (line.endswith(".cs") or line.endswith(".csproj")):  # noqa: PIE810
            if scoped is not None and str(Path(line).resolve()) not in scoped:
                continue
            findings.append({
                "file": line,
                "line": 0,
                "severity": "medium",
                "message": "Formatting violation detected",
                "linter": "dotnet-format",
                "code": "formatting",
            })

    return {"findings": findings, "fixes_applied": fixes_applied}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def run_linters_for_project(
    project_root: str | os.PathLike[str] | None = None,
    runner: Any = None,
    fix: bool = False,
    files: list[str] | None = None,
) -> dict[str, Any]:
    """Detect languages, probe linters, and run all available linters.

    Args:
        project_root: Path to the project root (default: cwd).
        runner: Optional injectable runner for testing.
        fix: If True, run all linters with auto-fix mode enabled.
        files: Optional list of file paths (absolute or relative to
               project_root) to scope the scan to. When provided, only these
               files are linted instead of the whole project
               (SA-0MSKB6VWU000RT58). Passed through to every linter.

    Returns:
        A dict with keys:
          - ``languages``: list of detected language names
          - ``linters``: list of probe results
          - ``total_findings``: total number of findings
          - ``findings_by_severity``: dict of severity → count
          - ``findings``: list of finding dicts
          - ``fixes_applied``: total number of linters that applied fixes
          - ``skipped``: list of ``{"linter": name, "reason": reason}`` for
            every available linter whose run was skipped (additive)
    """
    root = _normalize_paths(project_root)
    languages = detect_languages(root)

    # Collect linter probe results
    linters: list[dict[str, Any]] = []
    seen_linters: set[str] = set()
    for lang in languages:
        for linter_name in get_linters_for_language(lang):
            if linter_name not in seen_linters:
                seen_linters.add(linter_name)
                linters.append(_probe_linter_at(linter_name, root))

    # Run all available linters
    all_findings: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    fixes_applied = 0

    def _record_skip(name: str, result: Any) -> None:
        if isinstance(result, dict) and isinstance(result.get("skip"), dict):
            skipped.append({"linter": name, "reason": str(result["skip"].get("reason", ""))})

    for linter_info in linters:
        if not linter_info.get("available"):
            continue
        linter_name = linter_info["name"]
        if linter_name == "ruff":
            result = run_ruff(root, runner=runner, fix=fix, files=files)
            _record_skip(linter_name, result)
            all_findings.extend(result.get("findings", []))
            if result.get("fixes_applied"):
                fixes_applied += 1
        elif linter_name == "eslint":
            result = run_eslint(root, runner=runner, fix=fix, files=files)
            _record_skip(linter_name, result)
            all_findings.extend(result.get("findings", []))
            if result.get("fixes_applied"):
                fixes_applied += 1
        elif linter_name == "markdownlint":
            result = run_markdownlint(root, runner=runner, fix=fix, files=files)
            _record_skip(linter_name, result)
            all_findings.extend(result.get("findings", []))
            if result.get("fixes_applied"):
                fixes_applied += 1
        elif linter_name == "shellcheck":
            result = run_shellcheck(root, runner=runner, files=files)
            _record_skip(linter_name, result)
            all_findings.extend(result.get("findings", []))
        elif linter_name == "dotnet-format":
            result = run_dotnet_format(root, runner=runner, fix=fix, files=files)
            _record_skip(linter_name, result)
            all_findings.extend(result.get("findings", []))
            if result.get("fixes_applied"):
                fixes_applied += 1

    # Count by severity
    severity_counts: dict[str, int] = {"critical": 0, "high": 0, "medium": 0, "low": 0}
    for finding in all_findings:
        sev = finding.get("severity", "medium")
        if sev in severity_counts:
            severity_counts[sev] += 1

    return {
        "languages": languages,
        "linters": linters,
        "total_findings": len(all_findings),
        "findings_by_severity": severity_counts,
        "findings": all_findings,
        "fixes_applied": fixes_applied,
        "skipped": skipped,
    }
