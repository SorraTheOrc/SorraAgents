
# <!-- REFACTOR-RISE-0MY0U2K3J0067J9J
# smell: unknown
# severity: medium
# description: Import block is un-sorted or un-formatted
# -->
"""Post-push verification must defer to the gate's recorded command list.

Fail-first regression coverage for RISE-0MXZR724P005GCH7 — the test-first
slice of RISE-0MXZN8I2D00025J1 (Code Root: SorraAgents).

Bug premise: ``finish``'s post-push verification re-resolves the full-suite
command list itself. When the repository's pinned full profile is pytest-only
but the re-resolution diverges (convention detection appending
``node --test`` commands the gate never ran), verification reports
``verdict=missing`` for those phantom commands and refuses the terminal
transition even though the dev-push gate proved the pushed tree green.

The contract these tests pin:

1. **Gate command-list authority** — when the dev-push gate recorded the
   full-suite command list it resolved for the pushed tree, verification
   checks exactly that list. A pinned pytest-only full profile with a green
   gate record verifies ``green``, with no ``missing`` for node commands the
   gate never ran (parent AC1, AC3).
2. **Fail closed on entries** — a recorded/resolved command without a valid
   tree- or change-set-keyed cache entry still yields ``missing`` and refuses
   the terminal transition (parent AC2).
3. **Fail closed on staleness** — an expired recording refuses (``missing``);
   it is never silently replaced by a re-resolved list, so a stale record can
   never become a silent green.
4. **No recording, unchanged behaviour** — an absent recording keeps the
   historical re-resolution (legacy entries, pre-fix pushes).

As in ``test_post_push_verification_tree.py``, the tests exercise the real
``_resolve_post_push_verification`` against a hermetic repository and the
real per-repo cache; only the suite-command resolver is stubbed (the real
resolver needs the test skill's project layout, which is irrelevant here).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

import test_cache
from shared import git_sandbox as gs

from skill.implement.scripts import implement

#: The pytest-only pinned full profile the gate actually ran.
PINNED_COMMAND = "pytest -q -r a --disable-warnings"

#: The node commands a divergent convention-detection re-resolution appends
#: even though the pinned profile never produced them.
NODE_COMMANDS = [
    'node --test "tests/node/**/*.mjs"',
    'node --test "tests/cli/**/*.mjs"',
    'node --test "tests/unit/**/*.mjs"',
]

#: What the stubbed resolver returns for the fixture: the pinned command plus
#: the divergent node commands — the mismatch the gate record must absorb.
DIVERGENT_COMMANDS = [PINNED_COMMAND, *NODE_COMMANDS]


def _make_repo(tmp_path: Path) -> Path:
    """A hermetic dev-branch repository pinning a pytest-only full profile."""
    repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
    (repo / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    (repo / "README.md").write_text("# fixture\n", encoding="utf-8")
    pi_dir = repo / ".pi"
    pi_dir.mkdir()
    (pi_dir / "test-config.json").write_text(
        json.dumps({"suiteCommands": [PINNED_COMMAND], "timeoutPerCommand": 60}),
        encoding="utf-8",
    )
    gs.commit_all(repo, "seed")
    # Created after the commit (gitignored) so the working tree stays clean.
    (repo / ".worklog").mkdir()
    return repo


def _head_commit(repo: Path) -> str:
    return gs.run_git(repo, ["rev-parse", "HEAD"], check=True).stdout.strip()


def _head_tree(repo: Path) -> str:
    return gs.run_git(repo, ["rev-parse", "HEAD^{tree}"], check=True).stdout.strip()


def _store_tree_entry(
    repo: Path,
    command: str,
    tree: str,
    *,
    exit_code: int = 0,
    stdout: str = "1 passed\n",
) -> None:
    """Record a full-suite verdict keyed on *tree*, exactly as the gate does."""
    test_cache.store(
        command,
        tree,
        cwd=str(repo),
        stdout=stdout,
        stderr="",
        exit_code=exit_code,
        scope="full",
        test_type="full",
        fingerprint_kind=test_cache.FINGERPRINT_KIND_TREE,
    )


def _stub_divergent_commands(monkeypatch) -> None:
    """Make the re-resolution return the divergent set (pinned + node)."""
    monkeypatch.setattr(
        implement, "_resolve_full_suite_commands", lambda _cwd: list(DIVERGENT_COMMANDS)
    )


def _stub_pinned_commands(monkeypatch) -> None:
    """Make the re-resolution return only the pinned pytest command."""
    monkeypatch.setattr(
        implement, "_resolve_full_suite_commands", lambda _cwd: [PINNED_COMMAND]
    )


def test_pinned_pytest_profile_with_green_gate_record_verifies_green(
    tmp_path: Path, monkeypatch
) -> None:
    """Parent AC1/AC3: the gate's recorded list is the checked list.

    The bug premise is pinned first: with the divergent re-resolution and no
    gate recording, verification demands the node entries the pinned profile
    never produced and reports ``missing``. After the gate records the list
    it actually ran, the same green tree entry verifies ``green`` on exactly
    the recorded command — no ``missing`` for the node commands.
    """
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    _store_tree_entry(repo, PINNED_COMMAND, tree)
    _stub_divergent_commands(monkeypatch)

    # Premise: without the gate's recording, the re-resolved list demands
    # entries the pinned pytest-only profile never produced.
    before = implement._resolve_post_push_verification(str(repo), str(repo), commit)
    assert before["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    missing = {e["command"] for e in before["entries"] if e["verdict"] == implement.POST_PUSH_VERDICT_MISSING}
    assert missing == set(NODE_COMMANDS), (
        "premise: the divergent re-resolution misses exactly the node commands"
    )

    # The gate records the command list it resolved/ran for this tree.
    test_cache.record_gate_command_list([PINNED_COMMAND], tree, cwd=str(repo))

    verification = implement._resolve_post_push_verification(str(repo), str(repo), commit)

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert verification["success"] is True
    assert verification["executed"] is False
    assert verification["commands"] == [PINNED_COMMAND], (
        "verification must check the gate's recorded list, not the re-resolution"
    )
    checked = [entry["command"] for entry in verification["entries"]]
    assert checked == [PINNED_COMMAND]
    assert not any("node --test" in command for command in checked), (
        "no missing verdict may be demanded for node commands the gate never ran"
    )
    assert verification["entries"][0]["verdict"] == implement.POST_PUSH_VERDICT_GREEN


def test_recorded_command_without_cache_entry_still_refuses(
    tmp_path: Path, monkeypatch
) -> None:
    """Parent AC2: gate authority widens nothing — an uncached command misses.

    The recorded list contains a command the gate recorded but whose tree-
    keyed entry is absent, so verification must still report ``missing`` for
    it and refuse the terminal transition (fail closed).
    """
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    _store_tree_entry(repo, PINNED_COMMAND, tree)
    uncached = NODE_COMMANDS[0]
    test_cache.record_gate_command_list(
        [PINNED_COMMAND, uncached], tree, cwd=str(repo)
    )
    _stub_divergent_commands(monkeypatch)

    verification = implement._resolve_post_push_verification(str(repo), str(repo), commit)

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    assert verification["success"] is False
    by_command = {entry["command"]: entry for entry in verification["entries"]}
    assert by_command[PINNED_COMMAND]["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert by_command[uncached]["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    assert by_command[uncached]["cache_root"] is None
    assert uncached not in {
        entry["command"] for entry in verification["entries"]
        if entry["command"] == NODE_COMMANDS[1]
    }, "commands outside the recorded list are never checked"


def test_absent_gate_record_keeps_historical_resolution_and_refuses_uncached(
    tmp_path: Path, monkeypatch
) -> None:
    """Legacy fallback: no recording ⇒ re-resolved commands, still fail closed.

    Pre-fix pushes and legacy entries have no gate recording; verification
    must keep the historical re-resolution (unchanged behaviour) and refuse
    when the re-resolved command has no valid entry.
    """
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    _stub_pinned_commands(monkeypatch)

    verification = implement._resolve_post_push_verification(str(repo), str(repo), commit)

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    assert verification["success"] is False
    assert verification["commands"] == [PINNED_COMMAND], (
        "an absent recording must not alter the historical resolution"
    )
    assert test_cache.query_gate_command_list(
        _head_tree(repo), cwd=str(repo)
    ) is None, "premise: no gate recording exists for the pushed tree"


def test_expired_gate_record_refuses_even_when_reresolution_would_be_green(
    tmp_path: Path, monkeypatch
) -> None:
    """Fail closed on staleness: an expired record never becomes a silent green.

    The recording is expired, yet the re-resolved command has a valid green
    tree entry — a silently-degrading implementation would fall back to the
    re-resolution and report ``green``. The contract forbids that: the expired
    recording must refuse (``missing``) with an explanatory reason.
    """
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    _store_tree_entry(repo, PINNED_COMMAND, tree)
    test_cache.record_gate_command_list(
        [PINNED_COMMAND],
        tree,
        cwd=str(repo),
        completed_at=time.time() - test_cache.DEFAULT_TTL_SECONDS - 60,
    )
    _stub_divergent_commands(monkeypatch)

    verification = implement._resolve_post_push_verification(str(repo), str(repo), commit)

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    assert verification["success"] is False
    assert "expired" in verification["reason"].lower()
    assert verification["entries"] == [], (
        "an expired recording refuses outright; it never degrades into "
        "entry-by-entry re-resolution"
    )


def test_gate_command_list_record_roundtrip_expiry_and_corruption(tmp_path: Path) -> None:
    """The record API keeps an expired recording visible, never absent.

    The fail-closed verification above depends on ``query_gate_command_list``
    distinguishing *expired* (returned with ``expired=True``) from *absent*
    (``None``): only absence may fall back to re-resolution. Corrupt or
    mismatched records degrade to absent rather than raising.
    """
    repo = _make_repo(tmp_path)
    fingerprint = "a" * 40

    test_cache.record_gate_command_list([PINNED_COMMAND], fingerprint, cwd=str(repo))
    recorded = test_cache.query_gate_command_list(fingerprint, cwd=str(repo))
    assert recorded is not None
    assert recorded["commands"] == [PINNED_COMMAND]
    assert recorded["expired"] is False

    # Expired stays visible as expired — never degrades into "absent".
    test_cache.record_gate_command_list(
        [PINNED_COMMAND],
        fingerprint,
        cwd=str(repo),
        completed_at=time.time() - test_cache.DEFAULT_TTL_SECONDS - 60,
    )
    recorded = test_cache.query_gate_command_list(fingerprint, cwd=str(repo))
    assert recorded is not None
    assert recorded["expired"] is True

    # A different fingerprint kind never sees the tree-keyed record.
    assert (
        test_cache.query_gate_command_list(
            fingerprint,
            cwd=str(repo),
            fingerprint_kind=test_cache.FINGERPRINT_KIND_CHANGE_SET,
        )
        is None
    )

    # A corrupt record degrades to absent rather than raising.
    record_path = (
        test_cache.cache_dir(str(repo))
        / test_cache.GATE_COMMAND_LIST_DIRNAME
        / f"{test_cache.FINGERPRINT_KIND_TREE}-{fingerprint}.json"
    )
    record_path.write_text("{not json", encoding="utf-8")
    assert test_cache.query_gate_command_list(fingerprint, cwd=str(repo)) is None