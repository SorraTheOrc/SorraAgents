"""Reproducible audit verdicts: cwd pin, attestation, fail-closed probes.

WL-0MX8WKFOG0056BZF. A failing audit verdict must be reproducible: re-running
an audit of identical content must not flip the verdict, and audit evidence
must never be drawn from another repository path.

The observed incident: an audit of the ContextHub repository emitted a
``Ready to close: No`` whose evidence claimed ``src/commands/sync.ts`` "does
not exist in this working tree (src/ contains only TheRising* game modules)" —
those modules live in ``~/projects/tce-the-rising``, a *different* project
reachable only through the runner's launch checkout.

These tests pin the deterministic contamination removals:

- AC1 — the model session is pinned to the per-audit target root
  (``_call_pi`` passes ``cwd=``) and the persisted report records the root it
  actually read (a bounded top-level source listing, not only the configured
  root).
- AC2 — a file-existence probe fails closed for a path outside the audited
  repository root, and the cwd-relative fallback in ``_filter_existing_paths``
  is gone.
- AC4 — a regression fixture whose *evidence* cites the external TheRising
  project path.

Every assertion drives production helpers (``_path_is_outside_root``,
``_evidence_cites_external_path``, ``_filter_existing_paths``,
``_actually_read_attestation``, ``_call_pi``) — no re-implementation.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner

#: The exact evidence shape reproduced by the incident: a repo-external,
#: home-relative citation to the TheRising game project.
_THERISING_EVIDENCE = (
    "src/commands/sync.ts does not exist in this working tree "
    "(src/ contains only TheRising* game modules in "
    "~/projects/tce-the-rising/src)"
)


def _make_tree(root: Path, rel_paths: list[str]) -> Path:
    """Create *rel_paths* under *root* and return *root*."""
    root.mkdir(parents=True, exist_ok=True)
    for rel in rel_paths:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n")
    return root


class TestCwdPinnedToAuditRoot:
    """AC1: the Phase 1/2 model session is pinned to the audited root."""

    def test_call_pi_passes_audit_root_as_cwd(self, tmp_path):
        """``_call_pi`` spawns pi with ``cwd=<per-audit target root>``."""
        audit_root = tmp_path / "audited-repo"
        audit_root.mkdir()

        captured: dict = {}

        def fake_popen(cmd, **kwargs):
            captured["cwd"] = kwargs.get("cwd")
            return SimpleNamespace(kill=lambda: None)

        # Return an empty stream so _call_pi degrades to its parse fallback
        # without retrying; the assertion is about the Popen kwargs only.
        with (
            mock.patch.object(audit_runner, "_ACTIVE_AUDIT_ROOT", audit_root),
            mock.patch.object(
                audit_runner.subprocess, "Popen", side_effect=fake_popen,
            ),
            mock.patch.object(
                audit_runner, "_communicate_with_stall",
                return_value=("", ""),
            ),
        ):
            audit_runner._call_pi("prompt", max_retries=0)

        assert captured["cwd"] == str(audit_root), (
            "the model session must be pinned to the per-audit root; "
            f"Popen was called with cwd={captured.get('cwd')!r}"
        )

    def test_call_pi_without_active_root_keeps_launch_cwd(self):
        """Outside a run (``_ACTIVE_AUDIT_ROOT is None``) ``cwd`` is not
        overridden, so direct/unit callers keep the historic behaviour."""
        captured: dict = {}

        def fake_popen(cmd, **kwargs):
            captured["has_cwd"] = "cwd" in kwargs
            captured["cwd"] = kwargs.get("cwd")
            return SimpleNamespace(kill=lambda: None)

        with (
            mock.patch.object(audit_runner, "_ACTIVE_AUDIT_ROOT", None),
            mock.patch.object(
                audit_runner.subprocess, "Popen", side_effect=fake_popen,
            ),
            mock.patch.object(
                audit_runner, "_communicate_with_stall",
                return_value=("", ""),
            ),
        ):
            audit_runner._call_pi("prompt", max_retries=0)

        assert captured["cwd"] is None, (
            "with no active audit root the session must inherit cwd"
        )


class TestOutOfRootProbeFailsClosed:
    """AC2: out-of-root evidence is rejected, never silently admitted."""

    def test_absolute_external_path_is_outside(self, tmp_path):
        root = _make_tree(tmp_path / "audited", ["src/commands/sync.ts"])
        external = _make_tree(
            tmp_path / "tce-the-rising", ["src/game.ts"]
        ) / "src/game.ts"

        assert audit_runner._path_is_outside_root(str(external), root) is True

    def test_absolute_inside_path_is_not_outside(self, tmp_path):
        root = _make_tree(tmp_path / "audited", ["src/commands/sync.ts"])

        assert (
            audit_runner._path_is_outside_root(
                str(root / "src/commands/sync.ts"), root,
            )
            is False
        )

    def test_home_relative_external_path_is_outside(self, tmp_path, monkeypatch):
        # Redirect HOME so ``~/projects/tce-the-rising`` resolves under tmp.
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        root = _make_tree(tmp_path / "audited", ["src/commands/sync.ts"])

        assert (
            audit_runner._path_is_outside_root(
                "~/projects/tce-the-rising/src/game.ts", root,
            )
            is True
        )

    def test_evidence_cites_external_path_detects_therising(self, tmp_path, monkeypatch):
        """AC4 regression fixture: the incident evidence cites an external
        project path, and the detector finds it."""
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        root = _make_tree(tmp_path / "audited", ["src/commands/sync.ts"])

        hits = audit_runner._evidence_cites_external_path(
            _THERISING_EVIDENCE, root,
        )

        assert hits, "the external TheRising citation must be detected"
        assert any("tce-the-rising" in hit for hit in hits), hits

    def test_evidence_cites_external_path_ignores_internal(self, tmp_path):
        root = _make_tree(tmp_path / "audited", ["src/commands/sync.ts"])
        internal = (
            "src/commands/sync.ts exists and is tracked at "
            f"{root / 'src/commands/sync.ts'}"
        )

        assert (
            audit_runner._evidence_cites_external_path(internal, root) == []
        )

    def test_filter_existing_paths_drops_cwd_relative_fallback(self, tmp_path, monkeypatch):
        """A ghost path that exists only relative to the *process* cwd is no
        longer admitted (the removed ``Path(path).exists()`` branch)."""
        root = _make_tree(tmp_path / "project", ["real.py"])
        launch = _make_tree(tmp_path / "launch", ["ghost.py"])
        # Make the process cwd the launch checkout that holds ghost.py.
        monkeypatch.chdir(launch)

        kept = audit_runner._filter_existing_paths(
            ["ghost.py", "real.py"], project_root=root,
        )

        assert "ghost.py" not in kept, (
            "a cwd-relative ghost path must not be admitted: " + repr(kept)
        )
        assert "real.py" in kept, "an in-root repo-relative path is kept"

    def test_filter_existing_paths_rejects_absolute_external(self, tmp_path):
        root = _make_tree(tmp_path / "project", ["real.py"])
        external = _make_tree(
            tmp_path / "tce-the-rising", ["src/game.ts"]
        ) / "src/game.ts"

        kept = audit_runner._filter_existing_paths(
            [str(external)], project_root=root,
        )

        assert kept == [], (
            "an existing but repo-external absolute path must be rejected"
        )


class TestActuallyReadAttestation:
    """AC1: the report records the root actually read plus a source listing."""

    def test_attestation_records_root_and_listing(self, tmp_path):
        root = _make_tree(tmp_path / "audited", ["src/commands/sync.ts", "README.md"])

        text = audit_runner._actually_read_attestation(root)

        assert "Actually read root:" in text
        assert str(root) in text
        assert "Source listing:" in text
        # The distinctive top-level entries appear in the bounded listing.
        assert "src" in text
        assert "README.md" in text

    def test_attestation_degrades_on_missing_root(self):
        text = audit_runner._actually_read_attestation(None)

        assert "Actually read root: <unavailable>" in text
        assert "Source listing: <empty>" in text
