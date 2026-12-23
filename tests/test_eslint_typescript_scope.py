"""TypeScript files must never reach a JS-only ESLint parser (SA-0MXZNYLAK002R1CF).

The code-quality audit passes its changed-file list straight to
``linter_runner.run_eslint``, so a ``.ts`` file in scope is handed to eslint.
No TypeScript parser (``@typescript-eslint/parser``) is installed, so eslint
parses TypeScript as JavaScript and emits a fatal ``Parsing error`` — reported
as a *high* severity finding against a file that is not even broken
(``worktree_confinement.ts:19 — Parsing error: Unexpected token {``).

The project already decided that TypeScript is out of eslint's scope until a
TS parser is installed, but expressed it only in the ESLint v9 flat config
(``eslint.config.js``). The eslint on this host is v6, which never reads a
flat config — it reads ``.eslintrc.json`` — so the ignore was invisible to the
linter that actually runs and the false positive kept recurring.

These tests pin both configuration paths (legacy ``.eslintignore`` and the
flat config) and, where eslint is installed, prove end to end that a
TypeScript file produces no findings.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

ESLINTRC_PATH = REPO_ROOT / ".eslintrc.json"
ESLINT_IGNORE_PATH = REPO_ROOT / ".eslintignore"
FLAT_CONFIG_PATH = REPO_ROOT / "eslint.config.js"

#: The file the automated code-quality review flagged (SA-0MXZNYLAK002R1CF).
FLAGGED_TS_FILE = "skill/implement/extensions/worktree_confinement.ts"

#: Directories that must never contribute TypeScript files to the scan.
_SKIPPED_DIRS = {"node_modules", ".worklog", ".git", "dist", "coverage"}


def _tracked_typescript_files() -> list[str]:
    """Repo-relative ``.ts``/``.tsx`` paths under version control."""
    result = subprocess.run(
        ["git", "ls-files", "*.ts", "*.tsx"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        return []
    paths = [p for p in result.stdout.split() if p.strip()]
    return [
        p
        for p in paths
        if not any(part in _SKIPPED_DIRS for part in Path(p).parts)
    ]


def _run_eslint(targets: list[str], cwd: Path) -> list[dict]:
    """Run eslint exactly as the linter runner does and return the JSON report."""
    eslint = shutil.which("eslint")
    assert eslint is not None, "eslint must be resolved by the caller"
    result = subprocess.run(
        [eslint, *targets, "-f", "json", "--quiet"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode in (0, 1), (
        f"eslint failed (rc={result.returncode}): {result.stderr[:400]}"
    )
    report = json.loads(result.stdout or "[]")
    assert isinstance(report, list)
    return report


def _fatal_messages(report: list[dict]) -> list[str]:
    findings: list[str] = []
    for file_result in report:
        if not isinstance(file_result, dict):
            continue
        for msg in file_result.get("messages", []) or []:
            if isinstance(msg, dict) and (
                msg.get("fatal") or msg.get("severity", 0) >= 2
            ):
                findings.append(
                    f"{file_result.get('filePath')}: "
                    f"line {msg.get('line')} — {msg.get('message')}"
                )
    return findings


class TestLegacyEslintIgnoresTypeScript:
    """The config path eslint v6–v8 actually reads must ignore TypeScript."""

    def test_eslintignore_exists(self):
        assert ESLINT_IGNORE_PATH.exists(), (
            ".eslintignore is required: eslint < v9 reads it (and ignores "
            "eslint.config.js), so without it TypeScript reaches the JS parser"
        )

    def test_eslintignore_covers_typescript_extensions(self):
        patterns = {
            line.strip()
            for line in ESLINT_IGNORE_PATH.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        assert "**/*.ts" in patterns, patterns
        assert "**/*.tsx" in patterns, patterns

    def test_eslintrc_still_configured_for_esm(self):
        """The ignore file supplements the config, it does not replace it."""
        assert ESLINTRC_PATH.exists()
        config = json.loads(ESLINTRC_PATH.read_text())
        assert config.get("parserOptions", {}).get("sourceType") == "module"


class TestFlatConfigIgnoresTypeScript:
    """ESLint v9+ keeps the same TypeScript scope in its flat config."""

    def test_flat_config_exists(self):
        assert FLAT_CONFIG_PATH.exists()

    def test_flat_config_ignores_typescript_extensions(self):
        content = FLAT_CONFIG_PATH.read_text()
        assert '"**/*.ts"' in content, (
            "eslint.config.js must ignore **/*.ts — no TypeScript parser is "
            "installed, so eslint would emit fatal parsing errors"
        )
        assert '"**/*.tsx"' in content


@pytest.mark.skipif(
    shutil.which("eslint") is None, reason="eslint is not installed"
)
class TestTypeScriptFilesAreNotLinted:
    """End-to-end: a TypeScript file yields no eslint findings."""

    def test_flagged_file_produces_no_findings(self):
        target = REPO_ROOT / FLAGGED_TS_FILE
        assert target.exists(), f"guarded file is missing: {target}"
        findings = _fatal_messages(_run_eslint([FLAGGED_TS_FILE], REPO_ROOT))
        assert findings == [], (
            "TypeScript reached the JavaScript parser:\n" + "\n".join(findings)
        )

    def test_every_tracked_typescript_file_produces_no_findings(self):
        ts_files = _tracked_typescript_files()
        assert ts_files, "expected tracked TypeScript files to guard"
        findings = _fatal_messages(_run_eslint(ts_files, REPO_ROOT))
        assert findings == [], (
            "TypeScript reached the JavaScript parser:\n" + "\n".join(findings)
        )

    def test_ignore_mechanism_suppresses_a_new_typescript_file(self, tmp_path):
        """A fresh TypeScript file is ignored by the config, not by luck.

        Copies the repository's eslint configuration into a scratch project so
        the assertion is about the config's ignore patterns rather than the
        particular file that was flagged.
        """
        for config in (ESLINTRC_PATH, ESLINT_IGNORE_PATH, FLAT_CONFIG_PATH):
            shutil.copy(config, tmp_path / config.name)

        source = tmp_path / "widget.ts"
        source.write_text(
            "import type { Widget } from './widget.js';\n"
            "export const make = (input: Widget): Widget => input;\n"
        )

        findings = _fatal_messages(_run_eslint(["widget.ts"], tmp_path))
        assert findings == [], (
            "A TypeScript file was parsed as JavaScript despite the "
            "project's ignore patterns:\n" + "\n".join(findings)
        )

    def test_javascript_files_are_still_linted(self, tmp_path):
        """The ignore list targets non-JS files only.

        A JavaScript syntax error must still surface: the TypeScript ignore
        must not widen into ignoring JavaScript.
        """
        for config in (ESLINTRC_PATH, ESLINT_IGNORE_PATH, FLAT_CONFIG_PATH):
            shutil.copy(config, tmp_path / config.name)

        (tmp_path / "broken.js").write_text("export const = ;\n")

        findings = _fatal_messages(_run_eslint(["broken.js"], tmp_path))
        assert findings, "a JavaScript syntax error must still be reported"
        assert any("Parsing error" in finding for finding in findings)