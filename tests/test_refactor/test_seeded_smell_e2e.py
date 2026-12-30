"""Seeded-smell end-to-end test for the refactor linter pipeline.

Covers SA-0MXAQVQJJ004ZT3J.  A fixture project carries a planted
``no-unused-vars`` violation and a pinned project-local eslint shim; scanning
it through the real probe/resolve/run/parse pipeline must surface the finding.

The pinned failure mode is the old vacuous ``[]``: with the local linter hidden
and no PATH linter, the same scan returns no findings -- which is exactly why
the report now has to name the skipped linter and its reason.

No network access: the project-local eslint is a generated shim (no ``npm
install``).  If no local linter can be installed in the test environment the
fixture skips cleanly with a stated reason.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

from code_review.scripts import detection
from refactor import smell_detection as smell_mod
from refactor.scripts import refactor as refactor_mod

_SHIM_SOURCE = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
roots = []
skip_next = False
for arg in args:
    if skip_next:
        skip_next = False
        continue
    if arg == "-f":
        skip_next = True
        continue
    if arg.startswith("-"):
        continue
    candidate = Path(arg)
    if candidate.exists():
        roots.append(candidate)

files = []
for root in roots:
    if root.is_file() and root.suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        files.append(root)
    elif root.is_dir():
        for path in sorted(root.rglob("*")):
            if path.is_file() and "node_modules" not in path.parts and path.suffix in (
                ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"
            ):
                files.append(path)

results = []
for path in files:
    messages = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if line.strip().startswith("const unused"):
            messages.append({
                "ruleId": "no-unused-vars",
                "line": number,
                "message": "'unused' is assigned a value but never used.",
                "severity": 2,
            })
    results.append({"filePath": os.path.abspath(path), "messages": messages})

print(json.dumps(results))
sys.exit(1 if any(item["messages"] for item in results) else 0)
"""


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    detection.probe_cache_clear()
    yield
    detection.probe_cache_clear()


def _make_fixture_project(root: Path, *, with_local_linter: bool = True) -> Path:
    """Create a temp project with a planted violation and optional shim."""
    (root / "src").mkdir(parents=True)
    (root / "package.json").write_text(
        '{"name": "seeded-smell-fixture", "type": "module"}\n',
        encoding="utf-8",
    )
    (root / "eslint.config.js").write_text(
        "export default [{ rules: { 'no-unused-vars': 'error' } }];\n",
        encoding="utf-8",
    )
    (root / "src" / "app.ts").write_text(
        "const unused = 1;\nexport const used = 2;\n",
        encoding="utf-8",
    )
    if with_local_linter:
        python = shutil.which("python3")
        if python is None:
            pytest.skip("no python3 interpreter to build the local linter shim")
        shim = root / "node_modules" / ".bin" / "eslint"
        try:
            shim.parent.mkdir(parents=True, exist_ok=True)
            shim.write_text(_SHIM_SOURCE, encoding="utf-8")
            shim.chmod(0o755)
        except OSError as exc:
            pytest.skip(f"no local linter shim could be installed: {exc}")
        if not os.access(shim, os.X_OK):
            pytest.skip("local linter shim is not executable in this environment")
    return root


class TestSeededSmellPipeline:
    """AC3: a planted violation survives the real probe/run/parse pipeline."""

    def test_planted_violation_is_reported(
        self,
        tmp_path: Path,
    ) -> None:
        project = _make_fixture_project(tmp_path / "proj")
        source = project / "src" / "app.ts"
        probe = detection.probe_linter("eslint", project_root=source.parent)
        if not probe.get("available"):
            pytest.skip(
                f"no local linter could be resolved in this environment: {probe}"
            )
        collector: dict[str, Any] = {"linters": [], "skipped": []}

        findings = smell_mod.detect_linter_smells(
            files=[str(source)],
            linter_report=collector,
        )

        assert findings, "the seeded no-unused-vars violation was not reported"
        finding = next(
            item for item in findings if item["code"] == "no-unused-vars"
        )
        assert Path(finding["file"]).name == "app.ts"
        assert finding["line"] == 1
        assert finding["source"] == "linter"
        eslint_entries = [
            entry for entry in collector["linters"] if entry["linter"] == "eslint"
        ]
        assert eslint_entries
        assert eslint_entries[0]["status"] == "ran"
        assert eslint_entries[0]["source"] == "project-local"

    def test_pipeline_report_carries_the_planted_violation(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        project = _make_fixture_project(tmp_path / "proj")
        source = project / "src" / "app.ts"
        probe = detection.probe_linter("eslint", project_root=source.parent)
        if not probe.get("available"):
            pytest.skip(
                f"no local linter could be resolved in this environment: {probe}"
            )
        monkeypatch.setattr(
            refactor_mod,
            "detect_session_files",
            lambda *args, **kwargs: {
                "changed": [],
                "untracked": [],
                "all_files": [str(source)],
            },
        )
        monkeypatch.setattr(
            refactor_mod,
            "auto_fix_files",
            lambda *args, **kwargs: {"fixes_applied": False, "fixed_findings": []},
        )
        monkeypatch.setattr(
            refactor_mod,
            "remediate_pre_existing",
            lambda *args, **kwargs: {
                "work_items_created": [],
                "comments_injected": 0,
                "comment_errors": 0,
            },
        )

        report = refactor_mod.refactor_pipeline()

        assert any(
            smell["code"] == "no-unused-vars"
            for smell in report["smells_detected"]
        )
        assert report["summary"]["linters_ran"] == 1
        assert any(
            entry["linter"] == "eslint"
            and entry["status"] == "ran"
            and entry["source"] == "project-local"
            for entry in report["linters"]
        )

    def test_hidden_local_linter_pins_the_vacuous_empty_result(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The pre-fix failure mode: no linter resolves -> bare ``[]``."""
        project = _make_fixture_project(
            tmp_path / "proj", with_local_linter=False
        )
        source = project / "src" / "app.ts"
        empty_bin = tmp_path / "empty-bin"
        empty_bin.mkdir()
        monkeypatch.setenv("PATH", str(empty_bin))
        detection.probe_cache_clear()
        collector: dict[str, Any] = {"linters": [], "skipped": []}

        findings = smell_mod.detect_linter_smells(
            files=[str(source)],
            linter_report=collector,
        )

        assert findings == []
        records = [
            entry for entry in collector["skipped"] if entry["linter"] == "eslint"
        ]
        assert records
        assert records[0]["reason"] == "linter_unavailable"
        assert records[0]["files"] == 1


class TestAutoFixSeededSmell:
    """AC1: the auto-fix pass uses the project-pinned linter end to end."""

    def test_auto_fix_reports_the_planted_violation_with_local_eslint(
        self,
        tmp_path: Path,
    ) -> None:
        project = _make_fixture_project(tmp_path / "proj")
        source = project / "src" / "app.ts"
        probe = detection.probe_linter("eslint", project_root=project)
        if not probe.get("available"):
            pytest.skip(
                f"no local linter could be resolved in this environment: {probe}"
            )
        collector: dict[str, Any] = {"linters": [], "skipped": []}

        result = refactor_mod.auto_fix_files(
            files=[str(source)],
            linter_report=collector,
            project_root=str(project),
        )

        assert any(
            finding.get("code") == "no-unused-vars"
            for finding in result["fixed_findings"]
        ), "the seeded violation was not reported by the auto-fix pass"
        eslint_entries = [
            entry for entry in collector["linters"] if entry["linter"] == "eslint"
        ]
        assert eslint_entries
        assert eslint_entries[0]["status"] == "ran"
        assert eslint_entries[0]["source"] == "project-local"
        assert result["fixes_applied"] is True
