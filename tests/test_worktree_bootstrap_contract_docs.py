"""Doc-contract tests for the shared worktree bootstrap contract.

The implement, audit-execution and merge-gate worktrees must all reproduce the
declared expected-dirty link farm; ``docs/dev/worktree-bootstrap.md`` is the
single-sourced contract. These tests keep the contract page, the audit runbook,
the code-comment references and the README from drifting apart
(SA-0MX4LVQ59000MHUE AC1/AC2/AC3/AC6).
"""
from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BOOTSTRAP_DOC = REPO_ROOT / "docs" / "dev" / "worktree-bootstrap.md"
AUDIT_REF = REPO_ROOT / "docs" / "dev" / "audit-skill-reference.md"
AUDIT_RUNNER = REPO_ROOT / "skill" / "audit" / "scripts" / "audit_runner.py"
README = REPO_ROOT / "README.md"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_bootstrap_contract_doc_exists_and_states_the_shared_contract():
    assert BOOTSTRAP_DOC.exists(), (
        "docs/dev/worktree-bootstrap.md must exist: it is the single-sourced "
        "contract shared by implement, audit-execution and merge-gate worktrees"
    )
    text = _read(BOOTSTRAP_DOC)

    for surface in (
        "implement worktree",
        "audit execution worktree",
        "merge-gate integration worktree",
    ):
        assert surface.lower() in text.lower(), (
            f"worktree-bootstrap.md must name the {surface}"
        )

    # The declaration is the source, and it is read from the worktree (the
    # audited commit), never from the host checkout.
    assert "ignoreDirtyPaths" in text
    assert "never from the host checkout" in text
    assert "materialise_expected_dirty_paths" in text
    # Symlink-only and fail-open.
    assert "Symlinks only" in text
    assert "fail-open" in text.lower()
    # Ordering hazard: after submodule init, before build/test.
    assert "_ensure_worktree_submodules" in text
    assert "SA-0MVTOR53E003IIEQ" in text
    # The reason the contract exists: an authoritative cold-cache signal.
    assert "cold-cache" in text.lower()
    assert "authoritative" in text.lower()
    assert "tests/infra/implement_extension_declaration.test.ts" in text


def test_audit_runbook_references_the_contract_in_both_worktree_sections():
    text = _read(AUDIT_REF)
    assert "[worktree-bootstrap.md](worktree-bootstrap.md)" in text
    assert "materialise_expected_dirty_paths" in text

    integration_start = text.index("**Integrate (when evidence exists")
    integration_end = text.index("\n", integration_start)
    integration_section = text[integration_start:integration_end]
    assert "materialise_expected_dirty_paths" in integration_section
    assert "worktree-bootstrap.md" in integration_section
    assert "after" in integration_section and "submodule init" in integration_section

    execution_start = text.index("**Fresh origin/dev execution worktree (AC1)**")
    execution_end = text.index("\n", execution_start)
    execution_section = text[execution_start:execution_end]
    assert "materialise_expected_dirty_paths" in execution_section
    assert "worktree-bootstrap.md" in execution_section


def test_audit_runner_comments_at_both_materialise_call_sites_reference_the_doc():
    text = _read(AUDIT_RUNNER)
    marker = "docs/dev/worktree-bootstrap.md"
    assert text.count(marker) >= 2, (
        "both audit_runner.py materialise_expected_dirty_paths call sites must "
        "reference the shared contract doc docs/dev/worktree-bootstrap.md"
    )
    # Each materialise_expected_dirty_paths( call site is preceded by its
    # comment block; ensure both call sites have the doc reference nearby.
    call_marker = "materialise_expected_dirty_paths(worktree_path"
    call_indices = []
    start = 0
    while True:
        idx = text.find(call_marker, start)
        if idx == -1:
            break
        call_indices.append(idx)
        start = idx + len(call_marker)
    assert len(call_indices) == 2, (
        "expected exactly two materialise_expected_dirty_paths call sites "
        "(execution worktree and merge-gate integration worktree)"
    )
    for idx in call_indices:
        window = text[max(0, idx - 900):idx]
        assert marker in window, (
            "the comment block preceding each materialise_expected_dirty_paths "
            "call must reference docs/dev/worktree-bootstrap.md"
        )


def test_readme_links_the_shared_bootstrap_contract():
    assert "docs/dev/worktree-bootstrap.md" in _read(README)
