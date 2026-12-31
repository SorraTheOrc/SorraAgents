"""Import-layout invariants for ``skill/implement/scripts/implement.py``.

SA-0MY5PLPZM002RV0L clears the production-code E402 findings in the
implement orchestration script without touching the two things that must not
change:

* the load-bearing ``sys.path`` bootstrap (``_SKILLS_ROOT`` insertion plus the
  guarded first-party imports below it), and
* the producer's Option A scoping of the ruff E402 exemption
  (SA-0MY4F94HH008NMZI) to test modules only — production-code E402 stays
  visible under ``ruff check --select E402 skill/``.

The lint guard that pins "zero E402 findings" for this file lives in
``tests/test_residual_lint_findings.py``; the tests here pin the *shape* of
the fix so it cannot be re-achieved by moving the bootstrap or by widening
``ruff.toml``.

These are AST/source invariants over the real file — no simulation of ruff.
"""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
IMPLEMENT_PY = REPO_ROOT / "skill" / "implement" / "scripts" / "implement.py"
RUFF_TOML = REPO_ROOT / "ruff.toml"

#: Stdlib imports that sat below the ``fcntl`` try/except and were moved into
#: the top-level stdlib block (SA-0MY5PLPZM002RV0L).
REORDERED_STDLIB_MODULES = frozenset(
    {
        "collections.abc",
        "dataclasses",
        "datetime",
        "pathlib",
        "typing",
    }
)


def _module() -> ast.Module:
    return ast.parse(IMPLEMENT_PY.read_text(encoding="utf-8"))


def _first_statement_index(module: ast.Module, predicate) -> int | None:
    for index, statement in enumerate(module.body):
        if predicate(statement):
            return index
    return None


def _imported_module(statement: ast.AST) -> str | None:
    if isinstance(statement, ast.Import):
        return statement.names[0].name
    if isinstance(statement, ast.ImportFrom):
        return statement.module
    return None


def test_reordered_stdlib_imports_sit_in_the_top_block() -> None:
    """The five stdlib imports precede the first non-import module statement."""
    module = _module()
    body = module.body
    # A module docstring (an ``Expr`` statement) lawfully precedes every import.
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    first_non_import = next(
        (
            index
            for index, statement in enumerate(body)
            if not isinstance(statement, (ast.Import, ast.ImportFrom))
        ),
        None,
    )
    assert first_non_import is not None, "implement.py has no module body?"
    top_block = body[:first_non_import]

    top_modules = {_imported_module(statement) for statement in top_block}
    missing = sorted(REORDERED_STDLIB_MODULES - top_modules)
    assert not missing, (
        "these stdlib imports must live in the top-level import block "
        f"(before the first non-import statement): {missing}"
    )


def test_syspath_bootstrap_precedes_the_guarded_first_party_imports() -> None:
    """The bootstrap still runs before the first-party modules it enables."""
    module = _module()
    source = IMPLEMENT_PY.read_text(encoding="utf-8")

    bootstrap_index = _first_statement_index(
        module,
        lambda statement: "sys.path.insert" in ast.unparse(statement)
        if not isinstance(statement, (ast.Import, ast.ImportFrom))
        else False,
    )
    assert bootstrap_index is not None, "sys.path bootstrap is missing"

    guarded_indexes = [
        index
        for index, statement in enumerate(module.body)
        if _imported_module(statement) == "import_guard"
        or (
            isinstance(statement, ast.Import)
            and any(alias.name == "build_cache" for alias in statement.names)
        )
    ]
    assert guarded_indexes, "guarded first-party imports are missing"
    assert all(index > bootstrap_index for index in guarded_indexes), (
        "the sys.path bootstrap must stay above the first-party imports "
        "it enables"
    )
    assert "sys.path.insert(0, _SKILLS_ROOT_STR)" in source


def test_ruff_config_gains_no_production_e402_exemption() -> None:
    """Option A scoping holds: only test modules may ignore E402."""
    with RUFF_TOML.open("rb") as handle:
        config = tomllib.load(handle)
    per_file_ignores = config.get("lint", {}).get("per-file-ignores", {})

    offenders = [
        pattern
        for pattern, rules in per_file_ignores.items()
        if "E402" in rules and "tests" not in pattern
    ]
    assert not offenders, (
        "ruff.toml must not exempt production code from E402 — the producer's "
        f"Option A decision is test-module scoped only: {offenders}"
    )
