"""Doc hygiene tests for the implement skill."""

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SKILL_MD = _REPO_ROOT / "skill" / "implement" / "SKILL.md"
_REFERENCE_DOC = _REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"


def _skill_content() -> str:
    assert _SKILL_MD.exists(), f"implement skill doc not found at {_SKILL_MD}"
    return _SKILL_MD.read_text(encoding="utf-8")


def test_implement_skill_uses_pi_command_names_instead_of_opencode_paths() -> None:
    content = _skill_content()
    assert ".command/" not in content
    assert "Intake/interview helpers: `intake`, `plan`, `interview`." in content


def test_implement_skill_has_no_dangling_any_asset_line() -> None:
    content = _skill_content()
    assert not re.search(r"^\s*-\s+any\s*$", content, re.MULTILINE)


# ── Push-policy clarity (SA-0MT4D6N7T004LFYO) ────────────────────────────────

class TestPushPolicyClarity:
    """The security note must not read as requiring operator approval for
    dev pushes (incident: TCE CG-0MT3IPFSF005KEFB stalled at the push gate
    awaiting authorization that the workflow already grants)."""

    def test_dev_push_is_pre_authorized(self) -> None:
        """SKILL.md must state that pushing the feature branch to `dev`
        needs no additional approval when tests and build pass."""
        content = _skill_content()
        assert "pre-authorized" in content or "no additional operator approval" in content, (
            "Security note must explicitly pre-authorize dev pushes"
        )

    def test_security_note_scoped_to_protected_branches_and_prs(self) -> None:
        """The explicit-permission requirement must name protected branches
        (main/master/HEAD) and PRs — not the dev integration push."""
        content = _skill_content()
        note = content.split("Security note")[1].split("Privacy note")[0]
        assert "main" in note and "master" in note and "HEAD" in note, (
            "Security note must scope the permission requirement to "
            "main/master/HEAD and PRs"
        )
        assert "dev" in note, "Security note must reference the dev exception"

    def test_worktree_push_mechanics_documented(self) -> None:
        """The pre-push hook runs `wl sync`, which fails from worktrees;
        the skill must document running wl sync from the main checkout and
        the WORKLOG_SKIP_PRE_PUSH=1 bypass."""
        content = _skill_content()
        assert "WORKLOG_SKIP_PRE_PUSH" in content, (
            "Step 8 must document the WORKLOG_SKIP_PRE_PUSH=1 worktree bypass"
        )


# ── Finish lock, verified sync, refusal recovery (SA-0MVPZGAU5001FDO3) ───────


def _normalised(path: Path) -> str:
    assert path.exists(), f"File not found: {path}"
    return " ".join(path.read_text(encoding="utf-8").split())


def _finish_refusal_section() -> str:
    """The reference-doc 'Finish lock, verified sync and refusal recovery' block.

    The prose was relocated verbatim from ``skill/implement/SKILL.md``
    (SA-0MVYDCUWA001Z8K0, AC5), so the contract is asserted against the
    reference doc.
    """
    content = _normalised(_REFERENCE_DOC)
    marker = "Finish lock, verified sync and refusal recovery"
    start = content.find(marker)
    assert start != -1, f"{_REFERENCE_DOC.name} must document {marker!r}"
    end = content.find("Pre-push blocking check", start)
    assert end != -1 and end > start, (
        "the finish-refusal section must precede the pre-push check section"
    )
    return content[start:end]


class TestFinishLockAndVerifiedSyncDocs:
    """AC: the lock, verified sync and refusal recovery are documented."""

    def test_documents_bounded_wait_and_crash_safety(self) -> None:
        section = _finish_refusal_section()
        assert "IMPLEMENT_FINISH_LOCK_TIMEOUT" in section
        assert "IMPLEMENT_START_LOCK_TIMEOUT" in section
        assert "flock" in section
        assert "stale lock file cannot block a later finish" in section
        assert "indefinite wait is rejected" in section

    def test_documents_a_single_bounded_wait_instead_of_a_retry_loop(self) -> None:
        """The finish-lock guidance is one call that waits internally.

        Regression for the 2026-11-13 AI_Hell shape: an agent hand-rolled
        ``for attempt in 1..8; finish …; wait_for_job.py`` and spent 45
        minutes absorbing five lock holders (SA-0MWFJS65O005JMJF). The skill
        must teach the single bounded internal wait and must not contain a
        bespoke finish retry loop.
        """
        skill = _normalised(_SKILL_MD)
        assert "never a retry loop" in skill
        assert "IMPLEMENT_FINISH_LOCK_TIMEOUT" in skill
        assert "15 minutes" in skill
        # No *executable* bespoke finish retry loop: the guidance may describe
        # the anti-pattern it forbids, but never as runnable code.
        assert not re.search(
            r"for attempt in (?:range\(|\d)", _skill_content()
        ), "the implement skill must not teach a bespoke finish retry loop"

        section = _finish_refusal_section()
        assert "bounded internal wait" in section
        assert "IMPLEMENT_FINISH_LOCK_TIMEOUT" in section
        assert "retry loops" in section
        assert "current holder" in section
        assert "SIGINT" in section and "SIGTERM" in section

    def test_documents_the_verified_reversible_advance(self) -> None:
        section = _finish_refusal_section()
        assert "git merge --ff-only" in section
        assert "refs/remotes/origin/dev" in section
        assert "reset --merge" in section
        assert "reset --hard" in section  # the prose forbids it explicitly
        assert "local_dev_diverged" in section

    def test_documents_the_ancestry_assertion_failing_closed(self) -> None:
        section = _finish_refusal_section()
        assert "git merge-base --is-ancestor" in section
        assert "AncestryAssertionError" in section
        assert "never report success for an orphaned commit" in section

    def test_documents_the_refusal_recovery_path(self) -> None:
        section = _finish_refusal_section()
        assert "retained" in section
        assert "stays `open`" in section
        assert "git rebase origin/dev" in section
        assert "git push origin HEAD:refs/heads/dev" in section
        assert ".worklog/locks/main-checkout.lock" in section
        assert "scripts/install_pi.sh" in section
        assert "only after" in section

    def test_step_9_cross_links_the_recovery_section(self) -> None:
        content = _normalised(_SKILL_MD)
        assert (
            "relocated-finish-lock-verified-sync-and-refusal-recovery" in content
        ), "Step 9 must cross-link the relocated finish-lock recovery section"
        reference = _normalised(_REFERENCE_DOC)
        assert "Finish lock, verified sync and refusal recovery" in reference
        assert "per-repository finish lock" in reference

    def test_reference_doc_documents_the_same_contract(self) -> None:
        doc = _normalised(_REFERENCE_DOC)
        assert (
            "Verified reversible local-dev sync and post-push ancestry "
            "assertion" in doc
        )
        for token in (
            "local_dev_fast_forward",
            "local_dev_restore",
            "ancestry_assertion",
            "AncestryAssertionError",
            "branch_moved_since_advance",
            "local_dev_diverged",
            "commit_not_based_on_remote_tip",
            "scripts/install_pi.sh",
        ):
            assert token in doc, f"reference doc is missing {token!r}"


# ── Finish git steps, hooks and the store lock (SA-0MX9FP2TU007LTEP) ─────────

_WORKLOG_SYNC_DOC = _REPO_ROOT / "docs" / "dev" / "worklog-sync.md"


class TestFinishGitStepHookBypassDocs:
    """The finish-side hook-bypass, timeout-reap and store-lock contract
    (SA-0MX90WZKU008BIRT fix slices) must stay documented, so the prose
    cannot silently disappear."""

    def test_reference_doc_documents_hooks_disabled_hygiene_steps(self) -> None:
        doc = _normalised(_REFERENCE_DOC)
        assert "Hook-free main-checkout hygiene" in doc
        for token in (
            "core.hooksPath=/dev/null",
            "_git_hooks_disabled_cmd",
            "WORKLOG_SKIP_POST_PULL",
            "WORKLOG_SKIP_POST_CHECKOUT",
            "_fast_forward_local_dev_for_push",
            "_sync_parent_branch",
            "_restore_repo_state",
        ):
            assert token in doc, f"reference doc is missing {token!r}"

    def test_reference_doc_excludes_the_push_step_from_the_bypass(self) -> None:
        doc = _normalised(_REFERENCE_DOC)
        assert "The push is explicitly excluded" in doc, (
            "the bypass section must state that the push keeps its hooks"
        )
        assert "pre-push" in doc, (
            "the exclusion must name the pre-push gate it must not bypass"
        )

    def test_reference_doc_documents_the_timeout_reap_contract(self) -> None:
        doc = _normalised(_REFERENCE_DOC)
        for token in (
            "Timed-out hygiene step reaping",
            "GitStepTimeoutError",
            "_kill_process_group",
            "process group",
        ):
            assert token in doc, f"reference doc is missing {token!r}"

    def test_reference_doc_documents_the_store_lock_remedy(self) -> None:
        doc = _normalised(_REFERENCE_DOC)
        assert ".worklog/worklog-data.jsonl.lock" in doc, (
            "the remedy must name the stale store lock file"
        )
        assert "wl unlock" in doc, (
            "the remedy must name the operator-run wl unlock command"
        )

    def test_worklog_sync_doc_documents_the_finish_bypass(self) -> None:
        """worklog-sync.md must state that finish's main-checkout hygiene
        steps bypass the post-pull sync, and that the bypass is not a
        licence to skip the pre-push gate (SA-0MX9FP2TU007LTEP AC2)."""
        content = _normalised(_WORKLOG_SYNC_DOC)
        assert "Hook-free main-checkout hygiene" in content, (
            "worklog-sync.md must document finish's main-checkout hygiene "
            "bypass of the post-pull sync"
        )
        for token in (
            "WORKLOG_SKIP_POST_PULL",
            "core.hooksPath=/dev/null",
            "not a licence",
            "pre-push",
        ):
            assert token in content, f"worklog-sync.md is missing {token!r}"
