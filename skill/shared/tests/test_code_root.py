"""Red-first contract tests for the shared code-root declaration reader.

These tests pin the behaviour of ``skill/shared/code_root.py``, the single
reader that answers "which repository delivers this work item?" for
WL-0MXN4WVSB008M42R AC2. They are written **before** the reader exists (the
reader is the blocked child WL-0MXN5KKOO0022WZR) and define the contract it
must satisfy:

``extract_code_root_from_description(description) -> str | None``
    Parses a ``## Code Root`` section (heading or bold ``**Code Root:**``
    form). Returns ``None`` when no section is present — never an empty string
    that reads as a path. Otherwise returns the normalised declaration:
    surrounding whitespace and backticks stripped, ``~`` and ``$HOME`` expanded
    and trailing slashes removed. An empty or whitespace-only section returns
    ``""`` so resolution can report it as an error rather than "no
    declaration".

``resolve_code_root(flag=None, env=None, description=None) -> dict``
    Returns a structured resolution with the keys ``code_root``, ``source``,
    ``error`` and ``reason`` — never a bare path. Precedence is exactly:
    explicit flag > ``IMPLEMENT_CODE_ROOT`` environment variable > ``## Code
    Root`` declaration > the worklog checkout (``source`` is respectively
    ``flag``, ``environment``, ``declaration`` or ``worklog-checkout``). An
    explicitly empty flag value falls through to the next rung. A rejected
    value reports ``code_root=None`` with a non-empty ``error`` and a named
    ``reason`` (never a silent downgrade to the default); the named reasons
    are ``multiple_paths``, ``relative_path``, ``path_not_found``,
    ``not_a_git_root`` and ``empty_declaration``.

The reader has landed (WL-0MXN5KKOO0022WZR); the red-first ``xfail`` marker was
removed with the implementation so these tests now gate the contract.

Every fixture is a real git repository under ``tmp_path`` built with the shared
``git_sandbox`` helpers: no network, no ``pi`` process and no worklog store.
The reader is imported lazily inside each test so the red-first checkpoint is a
clean per-test ``ImportError``, not a module-level collection crash.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

from shared import git_sandbox as gs

# Provenance vocabulary reported by resolve_code_root()["source"].
SOURCE_FLAG = "flag"
SOURCE_ENVIRONMENT = "environment"
SOURCE_DECLARATION = "declaration"
SOURCE_WORKLOG_CHECKOUT = "worklog-checkout"

# Named rejection reasons reported by resolve_code_root()["reason"].
REASON_MULTIPLE_PATHS = "multiple_paths"
REASON_RELATIVE_PATH = "relative_path"
REASON_PATH_NOT_FOUND = "path_not_found"
REASON_NOT_A_GIT_ROOT = "not_a_git_root"
REASON_EMPTY_DECLARATION = "empty_declaration"

def _reader():
    """Import the reader lazily so its absence is a clean per-test ImportError."""
    from shared import code_root

    return code_root


def _git_repo(root: Path) -> Path:
    """A throwaway git working-tree root with one commit, via git_sandbox."""
    repo = gs.init_repo(root)
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    gs.commit_all(repo, "fixture")
    return repo


def _declaration(path: Path | str) -> str:
    """A description whose Code Root section declares *path*."""
    return f"# Item\n\n## Code Root\n\n{path}\n"


def _assert_rejected(result: dict, reason: str) -> None:
    """A rejection names its reason, carries an error and returns no root."""
    assert result["reason"] == reason
    assert result["error"]
    assert result["code_root"] is None


@pytest.fixture(autouse=True)
def _clean_code_root_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep an ambient IMPLEMENT_CODE_ROOT out of every precedence case."""
    monkeypatch.delenv("IMPLEMENT_CODE_ROOT", raising=False)


@pytest.fixture()
def worklog_checkout(tmp_path: Path) -> Path:
    """The worklog's repository — the default (last) precedence rung."""
    return _git_repo(tmp_path / "worklog-checkout")


@pytest.fixture()
def code_repo(tmp_path: Path) -> Path:
    """A distinct cross-repo delivery checkout."""
    return _git_repo(tmp_path / "code-repo")


@pytest.fixture()
def second_repo(tmp_path: Path) -> Path:
    """A second distinct repository for the multiple-paths rejection case."""
    return _git_repo(tmp_path / "second-repo")


@pytest.fixture()
def env_repo(tmp_path: Path) -> Path:
    """A distinct repository selected by IMPLEMENT_CODE_ROOT."""
    return _git_repo(tmp_path / "env-repo")


@pytest.fixture()
def flag_repo(tmp_path: Path) -> Path:
    """A distinct repository selected by the explicit flag."""
    return _git_repo(tmp_path / "flag-repo")


# ---------------------------------------------------------------------------
# Parser contract: the ``## Code Root`` section
# ---------------------------------------------------------------------------


def test_extracts_path_from_heading_declaration(code_repo: Path) -> None:
    """The ``## Code Root`` heading form yields its declared path."""
    reader = _reader()

    assert reader.extract_code_root_from_description(
        _declaration(code_repo)
    ) == str(code_repo)


def test_extracts_path_from_bold_declaration(code_repo: Path) -> None:
    """The ``**Code Root:**`` bold form yields its declared path."""
    reader = _reader()

    assert reader.extract_code_root_from_description(
        f"# Item\n\n**Code Root:** {code_repo}\n"
    ) == str(code_repo)


def test_strips_surrounding_whitespace(code_repo: Path) -> None:
    """Leading and trailing whitespace around the declaration is ignored."""
    reader = _reader()

    assert reader.extract_code_root_from_description(
        f"# Item\n\n## Code Root\n\n   {code_repo}   \n"
    ) == str(code_repo)


def test_unwraps_backticked_path(code_repo: Path) -> None:
    """A backtick-wrapped declaration yields the bare path."""
    reader = _reader()

    assert reader.extract_code_root_from_description(
        f"# Item\n\n## Code Root\n\n`{code_repo}`\n"
    ) == str(code_repo)


def test_expands_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leading ``~`` expands to the current user's home directory."""
    reader = _reader()
    home = tmp_path / "home"
    (home / "code-repo").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))

    assert reader.extract_code_root_from_description(
        "## Code Root\n\n~/code-repo\n"
    ) == str(home / "code-repo")


def test_expands_dollar_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leading ``$HOME`` expands to the current user's home directory."""
    reader = _reader()
    home = tmp_path / "home"
    (home / "code-repo").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))

    assert reader.extract_code_root_from_description(
        "## Code Root\n\n$HOME/code-repo\n"
    ) == str(home / "code-repo")


def test_removes_trailing_slash(code_repo: Path) -> None:
    """A trailing slash on the declared path is normalised away."""
    reader = _reader()

    assert reader.extract_code_root_from_description(
        f"## Code Root\n\n{code_repo}/\n"
    ) == str(code_repo)


def test_absent_section_returns_none() -> None:
    """An absent section is "no declaration", never an empty string path."""
    reader = _reader()

    assert reader.extract_code_root_from_description(
        "## Problem\n\nNo Code Root section here.\n"
    ) is None


# ---------------------------------------------------------------------------
# Rejection cases: each carries a single named reason
# ---------------------------------------------------------------------------


def test_rejects_multiple_paths(
    worklog_checkout: Path,
    code_repo: Path,
    second_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More than one path in the section is a named rejection."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)
    description = f"## Code Root\n\n{code_repo}\n{second_repo}\n"

    result = reader.resolve_code_root(description=description)

    _assert_rejected(result, REASON_MULTIPLE_PATHS)


def test_rejects_relative_path(
    worklog_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative declared path is rejected, never resolved against cwd."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)

    result = reader.resolve_code_root(
        description="## Code Root\n\nrelative/code-repo\n"
    )

    _assert_rejected(result, REASON_RELATIVE_PATH)


def test_rejects_nonexistent_path(
    worklog_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A declared path that does not exist is rejected, not defaulted."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)
    missing = tmp_path / "missing-repo"

    result = reader.resolve_code_root(
        description=f"## Code Root\n\n{missing}\n"
    )

    _assert_rejected(result, REASON_PATH_NOT_FOUND)


def test_rejects_existing_directory_that_is_not_a_git_root(
    worklog_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path that exists but is not a git working-tree root is rejected."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)
    plain = tmp_path / "plain-directory"
    plain.mkdir()

    result = reader.resolve_code_root(
        description=f"## Code Root\n\n{plain}\n"
    )

    _assert_rejected(result, REASON_NOT_A_GIT_ROOT)


def test_rejects_empty_declaration(
    worklog_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty section is an error, not "no declaration"."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)

    result = reader.resolve_code_root(description="## Code Root\n\n   \n")

    _assert_rejected(result, REASON_EMPTY_DECLARATION)


# ---------------------------------------------------------------------------
# Resolution precedence: one rung per case
# ---------------------------------------------------------------------------


def test_flag_beats_environment_and_declaration(
    worklog_checkout: Path,
    flag_repo: Path,
    env_repo: Path,
    code_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The explicit flag outranks the environment and the declaration."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)
    monkeypatch.setenv("IMPLEMENT_CODE_ROOT", str(env_repo))

    result = reader.resolve_code_root(
        flag=str(flag_repo), description=_declaration(code_repo)
    )

    assert (result["source"], result["code_root"]) == (
        SOURCE_FLAG,
        str(flag_repo),
    )


def test_environment_beats_declaration(
    worklog_checkout: Path,
    env_repo: Path,
    code_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IMPLEMENT_CODE_ROOT outranks the ``## Code Root`` declaration."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)
    monkeypatch.setenv("IMPLEMENT_CODE_ROOT", str(env_repo))

    result = reader.resolve_code_root(description=_declaration(code_repo))

    assert (result["source"], result["code_root"]) == (
        SOURCE_ENVIRONMENT,
        str(env_repo),
    )


def test_declaration_beats_worklog_checkout(
    worklog_checkout: Path,
    code_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``## Code Root`` declaration outranks the worklog checkout."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)

    result = reader.resolve_code_root(description=_declaration(code_repo))

    assert (result["source"], result["code_root"]) == (
        SOURCE_DECLARATION,
        str(code_repo),
    )


def test_worklog_checkout_is_the_default(
    worklog_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no flag, environment or declaration, the worklog checkout wins."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)

    result = reader.resolve_code_root()

    assert (result["source"], result["code_root"]) == (
        SOURCE_WORKLOG_CHECKOUT,
        str(worklog_checkout),
    )


def test_explicitly_empty_flag_falls_through_to_environment(
    worklog_checkout: Path,
    env_repo: Path,
    code_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty flag value is treated as absent, falling through to env."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)
    monkeypatch.setenv("IMPLEMENT_CODE_ROOT", str(env_repo))

    result = reader.resolve_code_root(
        flag="", description=_declaration(code_repo)
    )

    assert (result["source"], result["code_root"]) == (
        SOURCE_ENVIRONMENT,
        str(env_repo),
    )


# ---------------------------------------------------------------------------
# Provenance and structured result shape
# ---------------------------------------------------------------------------


def test_cross_repo_resolution_reports_its_provenance(
    worklog_checkout: Path,
    code_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cross-repo root is distinguishable from the worklog checkout."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)

    result = reader.resolve_code_root(description=_declaration(code_repo))

    assert result["source"] == SOURCE_DECLARATION
    assert result["code_root"] == str(code_repo)
    assert result["code_root"] != str(worklog_checkout)


def test_resolution_is_a_structured_result_not_a_bare_path(
    worklog_checkout: Path,
    code_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful resolution returns the structured payload with no error."""
    reader = _reader()
    monkeypatch.chdir(worklog_checkout)

    result = reader.resolve_code_root(description=_declaration(code_repo))

    assert set(result) >= {"code_root", "source", "error", "reason"}
    assert result["error"] is None


# ---------------------------------------------------------------------------
# Default toplevel runner: the explicit ``check=False`` contract (SA-0MYE6OKD0004V1PQ)
# ---------------------------------------------------------------------------


class _FakeCompleted:
    """Stand-in for ``subprocess.CompletedProcess`` with fixed fields."""

    def __init__(self, returncode: int, stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout


class _FakeSubprocess:
    """Records the keyword arguments of every ``run`` call; returns canned results."""

    def __init__(self, results: list) -> None:
        self._results = list(results)
        self.calls: list[dict] = []

    def run(self, cmd, **kwargs):
        self.calls.append({"cmd": cmd, **kwargs})
        outcome = self._results.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _patch_fake_subprocess(
    reader, monkeypatch: pytest.MonkeyPatch, results: list
) -> _FakeSubprocess:
    """Swap the reader's ``subprocess`` for a recording fake; return the fake."""
    fake = _FakeSubprocess(results)
    monkeypatch.setattr(reader, "subprocess", fake)
    return fake


def test_default_runner_passes_explicit_check_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``subprocess.run`` is called with an explicit ``check`` keyword (PLW1510).

    The keyword pins the deliberate non-raising contract: the reader inspects
    ``returncode`` itself, so ``check`` must be present and ``False`` rather
    than absent (implicit) or ``True`` (would raise on a non-git path).
    """
    reader = _reader()
    fake = _patch_fake_subprocess(
        reader, monkeypatch, [_FakeCompleted(0, "/some/root\n")]
    )

    result = reader._default_git_toplevel_runner("/some/path")

    assert result == "/some/root"
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert "check" in call, "subprocess.run must pass an explicit check= keyword"
    assert call["check"] is False


def test_default_runner_returns_none_on_nonzero_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-zero exit resolves to ``None`` — no exception for a non-git path."""
    reader = _reader()
    fake = _patch_fake_subprocess(
        reader, monkeypatch, [_FakeCompleted(128, "")]
    )

    assert reader._default_git_toplevel_runner("/not/a/repo") is None
    assert fake.calls[0]["check"] is False


def test_default_runner_strips_git_override_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient git-override variables are removed from the child environment."""
    reader = _reader()
    monkeypatch.setenv("GIT_DIR", "/tmp/ambient.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/tmp/ambient-worktree")
    fake = _patch_fake_subprocess(
        reader, monkeypatch, [_FakeCompleted(0, "/some/root\n")]
    )

    result = reader._default_git_toplevel_runner("/some/path")

    assert result == "/some/root"
    child_env = fake.calls[0]["env"]
    assert "GIT_DIR" not in child_env
    assert "GIT_WORK_TREE" not in child_env


def test_default_runner_returns_none_on_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing git binary (``OSError``) still resolves to ``None``."""
    reader = _reader()
    _patch_fake_subprocess(reader, monkeypatch, [OSError("git not found")])

    assert reader._default_git_toplevel_runner("/some/path") is None
