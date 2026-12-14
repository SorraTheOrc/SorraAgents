"""Infrastructure-failure detection for isolated worktree suite runs.

SA-0MWQZGZ83001RSO6: a suite run in the audit's throwaway execution worktree
can fail because a vendored dependency (``.pi/packages/*/node_modules``) is
present in the populated checkout but absent from the fresh worktree. Such a
failure is environmental, not a product defect, and must be classified as
infrastructure so triage never mints a phantom ``test-failure`` child.

The detector is deliberately conservative: it fires only when the text names a
missing module/package, an importer path resolves **inside** the worktree, and
the named dependency **exists** in the populated checkout.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from shared import test_infra

# ---------------------------------------------------------------------------
# detect_missing_dependency
# ---------------------------------------------------------------------------


class TestDetectMissingDependency:
    def test_node_esm_cannot_find_package(self):
        text = (
            "Cannot find package 'mdast-util-from-markdown' imported from "
            "/wt/.pi/packages/pkg/src/index.js"
        )
        result = test_infra.detect_missing_dependency(text)
        assert result is not None
        assert result["dependency"] == "mdast-util-from-markdown"

    def test_node_cjs_cannot_find_module(self):
        result = test_infra.detect_missing_dependency(
            "Error: Cannot find module 'left-pad'\n"
        )
        assert result is not None
        assert result["dependency"] == "left-pad"

    def test_node_module_not_found_code(self):
        result = test_infra.detect_missing_dependency(
            "Error [ERR_MODULE_NOT_FOUND]: ..."
        )
        assert result is not None

    def test_python_module_not_found(self):
        result = test_infra.detect_missing_dependency(
            "ModuleNotFoundError: No module named 'mdast_util'\n"
        )
        assert result is not None
        assert result["dependency"] == "mdast_util"

    def test_typescript_ts2307(self):
        result = test_infra.detect_missing_dependency(
            "src/x.ts(3,1): error TS2307: Cannot find module 'dep' "
            "or its corresponding type declarations."
        )
        assert result is not None
        assert result["dependency"] == "dep"

    def test_plain_assertion_failure_is_not_missing_dependency(self):
        assert test_infra.detect_missing_dependency(
            "AssertionError: expected 1 == 2"
        ) is None


# ---------------------------------------------------------------------------
# find_importer_in_worktree
# ---------------------------------------------------------------------------


class TestFindImporterInWorktree:
    def test_importer_inside_worktree_is_found(self, tmp_path):
        worktree = tmp_path / "wt"
        importer = worktree / ".pi" / "packages" / "pkg" / "src" / "index.js"
        importer.parent.mkdir(parents=True)
        importer.write_text("// x\n")
        text = f"Cannot find package 'x' imported from {importer}"
        found = test_infra.find_importer_in_worktree(text, worktree.resolve())
        assert found == importer.resolve()

    def test_importer_outside_worktree_is_ignored(self, tmp_path):
        worktree = tmp_path / "wt"
        worktree.mkdir()
        other = tmp_path / "other" / "src" / "index.js"
        other.parent.mkdir(parents=True)
        other.write_text("// x\n")
        text = f"Cannot find package 'x' imported from {other}"
        assert test_infra.find_importer_in_worktree(text, worktree.resolve()) is None

    def test_no_paths_returns_none(self, tmp_path):
        worktree = tmp_path / "wt"
        worktree.mkdir()
        assert test_infra.find_importer_in_worktree(
            "Cannot find module 'x'", worktree.resolve()
        ) is None


# ---------------------------------------------------------------------------
# dependency_present_in_checkout
# ---------------------------------------------------------------------------


class TestDependencyPresentInCheckout:
    def test_root_node_modules(self, tmp_path):
        main = tmp_path / "main"
        (main / "node_modules" / "dep").mkdir(parents=True)
        importer = (tmp_path / "wt" / "x.js")
        assert test_infra.dependency_present_in_checkout(
            main, importer, tmp_path / "wt", "dep"
        )

    def test_vendored_pi_package_node_modules(self, tmp_path):
        main = tmp_path / "main"
        (main / ".pi" / "packages" / "pkg" / "node_modules" / "dep").mkdir(
            parents=True
        )
        worktree = tmp_path / "wt"
        importer = worktree / ".pi" / "packages" / "pkg" / "src" / "index.js"
        assert test_infra.dependency_present_in_checkout(
            main, importer, worktree, "dep"
        )

    def test_importer_ancestor_node_modules(self, tmp_path):
        main = tmp_path / "main"
        (main / "packages" / "pkg" / "node_modules" / "dep").mkdir(
            parents=True
        )
        worktree = tmp_path / "wt"
        importer = worktree / "packages" / "pkg" / "src" / "index.js"
        assert test_infra.dependency_present_in_checkout(
            main, importer, worktree, "dep"
        )

    def test_scoped_dependency(self, tmp_path):
        main = tmp_path / "main"
        (main / "node_modules" / "@scope" / "dep").mkdir(parents=True)
        importer = tmp_path / "wt" / "x.js"
        assert test_infra.dependency_present_in_checkout(
            main, importer, tmp_path / "wt", "@scope/dep"
        )

    def test_absent_dependency(self, tmp_path):
        main = tmp_path / "main"
        main.mkdir()
        importer = tmp_path / "wt" / "x.js"
        assert not test_infra.dependency_present_in_checkout(
            main, importer, tmp_path / "wt", "dep"
        )


# ---------------------------------------------------------------------------
# classify_infrastructure_failure
# ---------------------------------------------------------------------------


def _incident_failure(worktree: Path) -> dict:
    importer = worktree / ".pi" / "packages" / "pkg" / "src" / "index.js"
    return {
        "test_name": "test_rebuild",
        "stdout_excerpt": (
            "Cannot find package 'mdast-util-from-markdown' imported from "
            f"{importer}"
        ),
        "stack_trace": "",
    }


class TestClassifyInfrastructureFailure:
    def _setup(self, tmp_path):
        worktree = tmp_path / "wt"
        main = tmp_path / "main"
        importer = worktree / ".pi" / "packages" / "pkg" / "src" / "index.js"
        importer.parent.mkdir(parents=True)
        importer.write_text("// x\n")
        (main / ".pi" / "packages" / "pkg" / "node_modules"
         / "mdast-util-from-markdown").mkdir(parents=True)
        return worktree, main

    def test_observed_incident_is_classified(self, tmp_path):
        worktree, main = self._setup(tmp_path)
        verdict = test_infra.classify_infrastructure_failure(
            _incident_failure(worktree),
            worktree_root=worktree,
            main_checkout_root=main,
        )
        assert verdict is not None
        assert verdict["notice_code"] == test_infra.INFRA_NOTICE_CODE
        assert verdict["dependency"] == "mdast-util-from-markdown"
        assert "environmental" in verdict["reason"]

    def test_dependency_absent_everywhere_is_not_infrastructure(self, tmp_path):
        worktree = tmp_path / "wt"
        main = tmp_path / "main"
        importer = worktree / ".pi" / "packages" / "pkg" / "src" / "index.js"
        importer.parent.mkdir(parents=True)
        importer.write_text("// x\n")
        main.mkdir()
        verdict = test_infra.classify_infrastructure_failure(
            _incident_failure(worktree),
            worktree_root=worktree,
            main_checkout_root=main,
        )
        assert verdict is None

    def test_importer_outside_worktree_is_not_infrastructure(self, tmp_path):
        worktree = tmp_path / "wt"
        worktree.mkdir()
        main = tmp_path / "main"
        (main / "node_modules" / "mdast-util-from-markdown").mkdir(parents=True)
        failure = {
            "test_name": "t",
            "stdout_excerpt": (
                "Cannot find package 'mdast-util-from-markdown' imported from "
                "/somewhere/else/index.js"
            ),
            "stack_trace": "",
        }
        assert test_infra.classify_infrastructure_failure(
            failure, worktree_root=worktree, main_checkout_root=main
        ) is None

    def test_suite_run_in_main_checkout_is_never_infrastructure(self, tmp_path):
        """No isolation → no environmental causality to prove."""
        main = tmp_path / "main"
        (main / "node_modules" / "dep").mkdir(parents=True)
        importer = main / "src" / "x.js"
        failure = {
            "test_name": "t",
            "stdout_excerpt": f"Cannot find package 'dep' imported from {importer}",
            "stack_trace": "",
        }
        assert test_infra.classify_infrastructure_failure(
            failure, worktree_root=main, main_checkout_root=main
        ) is None

    def test_product_failure_is_not_infrastructure(self, tmp_path):
        worktree, main = self._setup(tmp_path)
        failure = {
            "test_name": "t",
            "stdout_excerpt": "AssertionError: expected 1 == 2",
            "stack_trace": "",
        }
        assert test_infra.classify_infrastructure_failure(
            failure, worktree_root=worktree, main_checkout_root=main
        ) is None

    def test_none_roots_return_none(self):
        failure = {"test_name": "t", "stdout_excerpt": "Cannot find module 'x'"}
        assert test_infra.classify_infrastructure_failure(
            failure, worktree_root=None, main_checkout_root=None
        ) is None
