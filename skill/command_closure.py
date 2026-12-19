
# <!-- REFACTOR-SA-0MXS5XM8R003DDB7
# smell: unused_import
# severity: critical
# description: Local variable `stem` is assigned to but never used
# -->
"""Input-closure resolution for per-command test-cache keys.

The gate cache used to key *every* resolved suite command on the whole git
tree.  One edit anywhere — even under a directory a command never reads —
invalidated all of them, so a 1-AC change paid for suites it could not
possibly have affected.

This module derives one **input closure** per resolved command:

* the test files the command selects (pytest collection / node ``--test``
  globs),
* every source file those tests import transitively (Python AST; static
  TypeScript/JavaScript ``import``/``export … from``), and
* the repository's test/config/lock files (``pytest.ini``, ``pyproject.toml``,
  ``conftest.py``, ``package.json``, ``package-lock.json``, ``.pi/test-config.json``,
  …).

The digest is a SHA-256 over the command, the closure files' **content
tokens** and a manifest of every directory in the state.  That gives the two
properties the cache needs:

* a change to a file inside the closure changes the digest (that command
  re-executes);
* a change to a file outside the closure leaves it unchanged (that command's
  cached verdict is still valid), while
  **adding or removing a directory** changes the directory manifest and so
  invalidates *every* command (a new directory can alter test discovery or
  configuration).

The mapping is deliberately **fail-closed**: an unrecognised command, an
unresolvable relative import, a missing explicit test path, an unreadable
file or a failed state listing raises :class:`ClosureUnavailable`.  The
caller then falls back to the whole-state cache key for the run, invalidating
every command on any change — never silently under-approximating.
"""

from __future__ import annotations

import ast
import hashlib
import os
import posixpath
import re
import shlex
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from shared.git_sandbox import git_env_for_repo

#: Directories never scanned (VCS metadata, dependency trees, build output,
#: caches).  Mirrors ``run_tests._TEST_SCAN_EXCLUDED_DIRS``.
EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".worklog",
        "node_modules",
        "dist",
        "build",
        "coverage",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
    }
)

#: Repo-wide files that can change any command's behaviour (test config,
#: dependency locks, build config).  Every command's closure includes whichever
#: of these exist in the state.
CONFIG_FILE_NAMES = frozenset(
    {
        "pytest.ini",
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
        "tox.ini",
        "conftest.py",
        "package.json",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "Pipfile",
        "Pipfile.lock",
        "uv.lock",
        "tsconfig.json",
        "jsconfig.json",
        "vitest.config.ts",
        "vitest.config.js",
        "vitest.config.mjs",
        "jest.config.js",
        "jest.config.ts",
        "jest.config.mjs",
        ".pi/test-config.json",
    }
)

#: Suffixes of files whose imports are followed.
_PY_SUFFIX = ".py"
_JS_TS_SUFFIXES = (".mjs", ".js", ".cjs", ".jsx", ".ts", ".tsx")

#: Shell glob metacharacters.
_GLOB_CHARS = ("*", "?", "[")

#: Node test-file suffixes recognised when a command has no explicit pattern.
_NODE_TEST_SUFFIXES = (
    ".test.mjs",
    ".test.js",
    ".test.cjs",
    "_test.mjs",
    "_test.js",
    ".spec.mjs",
    ".spec.js",
)

#: pytest options that consume the following token as their value.
_PYTEST_VALUE_OPTIONS = frozenset(
    {
        "-k",
        "-m",
        "-p",
        "-o",
        "-c",
        "-W",
        "-r",
        "--rootdir",
        "--confcutdir",
        "--ignore",
        "--ignore-glob",
        "--deselect",
        "--maxfail",
        "--tb",
        "--capture",
        "--junitxml",
        "--cov",
        "--cov-report",
        "--basetemp",
    }
)

#: Node options that consume the following token as their value.
_NODE_VALUE_OPTIONS = frozenset(
    {"--test-reporter", "--test-reporter-destination", "--test-name-pattern"}
)

_TS_FROM_SPECIFIER_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:import|export)\b[^'\"]*?\bfrom\s*['\"]([^'\"]+)['\"]"
)
_TS_SIDE_EFFECT_IMPORT_RE = re.compile(
    r"(?:^|\n)[ \t]*import\s*['\"]([^'\"]+)['\"]"
)


class ClosureUnavailable(RuntimeError):
    """The command's input closure cannot be proven (fail closed)."""

    def __init__(self, command: str, reason: str) -> None:
        self.command = command
        self.reason = reason
        super().__init__(f"{command}: {reason}")


@dataclass(frozen=True)
class CommandClosure:
    """Resolved input closure for one command."""

    command: str
    digest: str
    files: tuple[str, ...]
    directories: tuple[str, ...]


@dataclass(frozen=True)
class ClosureResolution:
    """All resolved closures, or a conservative fallback reason.

    ``conservative_reason`` is non-empty when *any* command's closure could
    not be proven; callers must then invalidate every command (whole-state
    key) rather than keying a subset on a partial map.
    """

    closures: dict[str, CommandClosure] = field(default_factory=dict)
    conservative_reason: str = ""


def _is_excluded(path: str) -> bool:
    return any(part in EXCLUDED_DIRS for part in path.split("/"))


def _module_path(path: str) -> str | None:
    """Dotted module name for a repo-relative ``.py`` path."""
    if not path.endswith(".py"):
        return None
    parts = list(Path(path).parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    if not parts:
        return None
    return ".".join(parts)


class _GitTreeState:
    """Read-only view of a git tree (blobs keyed by object id)."""

    def __init__(self, cwd: str, tree: str) -> None:
        self.cwd = cwd
        self.tree = tree
        self._text_cache: dict[str, str] = {}
        self._proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.run(
                ["git", "ls-tree", "-r", "-t", "-z", tree],
                cwd=cwd,
                capture_output=True,
                timeout=60,
                check=False,
                env=git_env_for_repo(cwd),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ClosureUnavailable("", f"cannot list tree {tree}: {exc}") from exc
        if proc.returncode != 0:
            raise ClosureUnavailable(
                "",
                f"cannot list tree {tree}: "
                f"{proc.stderr.decode('utf-8', 'replace').strip()}",
            )
        files: dict[str, str] = {}
        dirs: set[str] = set()
        for entry in proc.stdout.split(b"\0"):
            if not entry:
                continue
            meta, _, raw_path = entry.partition(b"\t")
            path = raw_path.decode("utf-8", "surrogateescape")
            if _is_excluded(path):
                continue
            parts = meta.decode("ascii", "replace").split()
            if len(parts) < 3:
                continue
            kind, obj = parts[1], parts[2]
            if kind == "tree":
                dirs.add(path)
            elif kind in ("blob", "commit"):
                files[path] = obj
                parent = posixpath.dirname(path)
                while parent:
                    dirs.add(parent)
                    parent = posixpath.dirname(parent)
        self.files = files
        self.dirs = tuple(sorted(dirs))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        if self._proc is not None:
            try:
                self._proc.stdin.close()  # type: ignore[union-attr]
                self._proc.wait(timeout=5)
            except Exception:  # noqa: BLE001 - best effort cleanup
                self._proc.kill()
            self._proc = None

    def content_token(self, path: str) -> str:
        return self.files[path]

    def _read_blob(self, obj: str) -> bytes:
        if self._proc is None:
            self._proc = subprocess.Popen(
                ["git", "cat-file", "--batch"],
                cwd=self.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=git_env_for_repo(self.cwd),
            )
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(f"{obj}\n".encode())
        self._proc.stdin.flush()
        header = self._proc.stdout.readline()
        if not header:
            raise ClosureUnavailable("", f"git cat-file closed reading {obj}")
        fields = header.split()
        if len(fields) < 3 or fields[1] == b"missing":
            raise ClosureUnavailable("", f"cannot read blob {obj}")
        size = int(fields[2])
        data = self._proc.stdout.read(size)
        self._proc.stdout.read(1)  # trailing newline
        if len(data) != size:
            raise ClosureUnavailable("", f"short read for blob {obj}")
        return data

    def read_text(self, path: str) -> str:
        if path in self._text_cache:
            return self._text_cache[path]
        obj = self.files.get(path)
        if obj is None:
            raise ClosureUnavailable("", f"path {path!r} missing from tree")
        data = self._read_blob(obj)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ClosureUnavailable("", f"cannot decode {path!r} as UTF-8") from exc
        self._text_cache[path] = text
        return text


class _WorktreeState:
    """Live working-tree view (tracked + untracked non-ignored files)."""

    def __init__(self, cwd: str) -> None:
        self.cwd = Path(cwd)
        cwd_str = str(self.cwd)
        files: set[str] = set()
        listed = False
        for args in (
            ["git", "ls-files", "-z"],
            ["git", "ls-files", "-z", "--others", "--exclude-standard"],
        ):
            try:
                proc = subprocess.run(
                    args,
                    cwd=cwd_str,
                    capture_output=True,
                    timeout=60,
                    check=False,
                    env=git_env_for_repo(cwd_str),
                )
            except (OSError, subprocess.TimeoutExpired):
                proc = None
            if proc is None or proc.returncode != 0:
                listed = False
                break
            listed = True
            for raw in proc.stdout.split(b"\0"):
                if not raw:
                    continue
                path = raw.decode("utf-8", "surrogateescape")
                if _is_excluded(path):
                    continue
                if (self.cwd / path).is_file():
                    files.add(path)
        dirs: set[str] = set()
        if not listed:
            # Non-git directory: walk the tree directly.
            files.clear()
            for dirpath, dirnames, filenames in os.walk(self.cwd):
                dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIRS]
                rel_dir = Path(dirpath).relative_to(self.cwd).as_posix()
                if rel_dir != ".":
                    dirs.add(rel_dir)
                for name in filenames:
                    rel = (
                        name
                        if rel_dir == "."
                        else f"{rel_dir}/{name}"
                    )
                    if not _is_excluded(rel):
                        files.add(rel)
        for path in files:
            parent = posixpath.dirname(path)
            while parent:
                dirs.add(parent)
                parent = posixpath.dirname(parent)
        # Include empty directories too: a newly created empty directory is a
        # new directory and must invalidate every command.
        if listed:
            try:
                for dirpath, dirnames, _ in os.walk(self.cwd):
                    dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIRS]
                    rel_dir = Path(dirpath).relative_to(self.cwd).as_posix()
                    if rel_dir != ".":
                        dirs.add(rel_dir)
            except OSError as exc:
                raise ClosureUnavailable(
                    "", f"cannot walk working tree: {exc}"
                ) from exc
        self.files = {path: "" for path in files}
        self.dirs = tuple(sorted(dirs))
        self._token_cache: dict[str, str] = {}
        self._text_cache: dict[str, str] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def _read_bytes(self, path: str) -> bytes:
        try:
            return (self.cwd / path).read_bytes()
        except OSError as exc:
            raise ClosureUnavailable("", f"cannot read {path!r}: {exc}") from exc

    def content_token(self, path: str) -> str:
        cached = self._token_cache.get(path)
        if cached is None:
            cached = hashlib.sha256(self._read_bytes(path)).hexdigest()
            self._token_cache[path] = cached
        return cached

    def read_text(self, path: str) -> str:
        if path in self._text_cache:
            return self._text_cache[path]
        try:
            text = self._read_bytes(path).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ClosureUnavailable("", f"cannot decode {path!r} as UTF-8") from exc
        self._text_cache[path] = text
        return text


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob supporting ``**`` segments."""
    out = ["^"]
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "*":
            if pattern[i : i + 2] == "**":
                if pattern[i : i + 3] == "**/":
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(r"\[")
            else:
                cls = pattern[i + 1 : end]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                out.append(f"[{cls}]")
                i = end
        else:
            out.append(re.escape(ch))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def _match_glob(pattern: str, files: Iterable[str]) -> set[str]:
    regex = _glob_to_regex(pattern)
    return {path for path in files if regex.match(path)}


def _is_test_file_name(name: str) -> bool:
    return name.startswith("test_") or name.endswith(
        (
            "_test.py",
            ".test.mjs",
            ".spec.mjs",
            "_test.mjs",
            ".test.js",
            ".spec.js",
            "_test.js",
            ".test.ts",
            ".spec.ts",
            ".test.tsx",
            ".spec.tsx",
        )
    )


def _detect_command_kind(tokens: Sequence[str]) -> str:
    """Classify a resolved command as ``pytest``, ``node-test`` or unknown."""
    if not tokens:
        return "unknown"
    basenames = [Path(tok).name for tok in tokens]
    if any(name in ("pytest", "py.test") for name in basenames):
        return "pytest"
    for i, tok in enumerate(tokens):
        if tok == "-m" and i + 1 < len(tokens) and tokens[i + 1] in (
            "pytest",
            "py.test",
        ):
            return "pytest"
    if basenames[0] in ("node", "nodejs") and any(
        tok == "--test" or tok.startswith("--test=") for tok in tokens
    ):
        return "node-test"
    return "unknown"


def _pytest_invocation_index(tokens: Sequence[str]) -> int:
    for i, tok in enumerate(tokens):
        if Path(tok).name in ("pytest", "py.test"):
            return i
        if tok == "-m" and i + 1 < len(tokens) and tokens[i + 1] in (
            "pytest",
            "py.test",
        ):
            return i + 1
    return 0


def _pytest_test_files(command: str, tokens: Sequence[str], state: object) -> set[str]:
    files = set(state.files)  # type: ignore[attr-defined]
    start = _pytest_invocation_index(tokens) + 1
    specs: list[str] = []
    i = start
    while i < len(tokens):
        tok = tokens[i]
        if tok in _PYTEST_VALUE_OPTIONS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        specs.append(tok)
        i += 1
    if not specs:
        return {path for path in files if _is_test_file_name(posixpath.basename(path))}

    selected: set[str] = set()
    for raw in specs:
        spec = raw.split("::", 1)[0]
        if not spec or spec == ".":
            selected |= {
                path for path in files if _is_test_file_name(posixpath.basename(path))
            }
            continue
        if any(ch in spec for ch in _GLOB_CHARS):
            matched = _match_glob(spec.lstrip("./"), files)
            if not matched:
                raise ClosureUnavailable(
                    command, f"test path pattern {spec!r} matches no files"
                )
            selected |= matched
            continue
        spec = spec.lstrip("./")
        if spec in files:
            selected.add(spec)
            continue
        prefix = spec.rstrip("/") + "/"
        under = {path for path in files if path.startswith(prefix)}
        if not under:
            raise ClosureUnavailable(command, f"test path {spec!r} does not exist")
        selected |= under
    return selected


def _node_test_files(command: str, tokens: Sequence[str], state: object) -> set[str]:
    files = set(state.files)  # type: ignore[attr-defined]
    patterns: list[str] = []
    consume_next = False
    for i, tok in enumerate(tokens):
        if consume_next:
            consume_next = False
            continue
        if tok == "--test":
            continue
        if tok.startswith("--test="):
            patterns.append(tok.split("=", 1)[1])
            continue
        if tok in _NODE_VALUE_OPTIONS:
            consume_next = True
            continue
        if tok.startswith("-"):
            continue
        if i == 0:
            continue
        patterns.append(tok)
    if not patterns:
        return {
            path
            for path in files
            if _is_test_file_name(posixpath.basename(path))
        }

    selected: set[str] = set()
    for raw in patterns:
        pattern = raw.lstrip("./")
        if any(ch in pattern for ch in _GLOB_CHARS):
            matched = _match_glob(pattern, files)
            if not matched:
                raise ClosureUnavailable(
                    command, f"test path pattern {raw!r} matches no files"
                )
            selected |= matched
            continue
        if pattern in files:
            selected.add(pattern)
            continue
        prefix = pattern.rstrip("/") + "/"
        under = {path for path in files if path.startswith(prefix)}
        if not under:
            raise ClosureUnavailable(command, f"test path {raw!r} does not exist")
        selected |= under
    return selected


#: Config/lock files whose change can affect a pytest command.
_PYTEST_CONFIG_NAMES = frozenset(
    {
        "pytest.ini",
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
        "tox.ini",
        "conftest.py",
        "poetry.lock",
        "Pipfile",
        "Pipfile.lock",
        "uv.lock",
        "package.json",
        "package-lock.json",
        ".pi/test-config.json",
    }
)

#: Config/lock files whose change can affect a node/vitest command.
_NODE_CONFIG_NAMES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "tsconfig.json",
        "jsconfig.json",
        "vitest.config.ts",
        "vitest.config.js",
        "vitest.config.mjs",
        "jest.config.js",
        "jest.config.ts",
        "jest.config.mjs",
        ".pi/test-config.json",
    }
)


def _config_paths(kind: str, state: object) -> set[str]:
    files = state.files  # type: ignore[attr-defined]
    names = _PYTEST_CONFIG_NAMES if kind == "pytest" else _NODE_CONFIG_NAMES
    chosen: set[str] = set()
    for path in files:
        name = posixpath.basename(path)
        if name in names or (
            kind == "pytest"
            and name.startswith("requirements")
            and name.endswith(".txt")
        ):
            chosen.add(path)
    return chosen


def _build_python_import_index(
    files: Iterable[str],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Map every dotted module suffix and every basename to repo files.

    Registering every dotted suffix lets an import name resolve regardless of
    the sys.path root it was written against: ``shared.git_sandbox`` matches
    ``skill/shared/git_sandbox.py`` while ``test.scripts.run_tests`` matches
    ``skill/test/scripts/run_tests.py``.
    """
    by_suffix: dict[str, set[str]] = {}
    by_stem: dict[str, set[str]] = {}
    for path in files:
        if not path.endswith(".py"):
            continue
        mod = _module_path(path)
        if mod:
            parts = mod.split(".")
            for i in range(len(parts)):
                by_suffix.setdefault(".".join(parts[i:]), set()).add(path)
        by_stem.setdefault(Path(path).stem, set()).add(path)
    return by_suffix, by_stem


def _python_import_candidates(
    index: tuple[dict[str, set[str]], dict[str, set[str]]], name: str
) -> set[str]:
    if not name:
        return set()
    by_suffix, by_stem = index
    candidates = set(by_suffix.get(name, ()))
    if "." not in name:
        candidates |= set(by_stem.get(name, ()))
    return candidates


def _package_inits(path: str, files: set[str]) -> set[str]:
    extras: set[str] = set()
    parent = posixpath.dirname(path)
    while parent:
        init = f"{parent}/__init__.py"
        if init in files:
            extras.add(init)
        parent = posixpath.dirname(parent)
    return extras


_PYTHON_STMT_BODY_ATTRS = ("body", "orelse", "finalbody", "handlers", "cases")


def _iter_python_imports(tree: object) -> Iterable[object]:
    """Yield every Import/ImportFrom node without walking expressions.

    ``ast.walk`` visits every expression node — millions across the repo's
    test suite — while an import can only appear in a statement container.
    Descending only statement bodies keeps the traversal linear in statements
    and still finds imports nested in functions, classes, conditionals, loops,
    ``with`` blocks, ``try`` blocks and ``match`` cases.
    """
    stack: list[object] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
            continue
        for attr in _PYTHON_STMT_BODY_ATTRS:
            value = getattr(node, attr, None)
            if isinstance(value, list) or value is not None and attr == "handlers":
                stack.extend(value)


def _follow_python_imports(command: str, state: object, closure: set[str]) -> set[str]:
    import ast as _ast

    files = set(state.files)  # type: ignore[attr-defined]
    module_index = _build_python_import_index(files)
    # Include the import index for every .py file (paths only), not just the
    # closure, so a selected test can resolve an import before it is added.
    added: set[str] = set()
    queue = [path for path in closure if path.endswith(_PY_SUFFIX)]
    seen_parsed: set[str] = set()
    while queue:
        current = queue.pop()
        if current in seen_parsed:
            continue
        seen_parsed.add(current)
        try:
            text = state.read_text(current)  # type: ignore[attr-defined]
        except ClosureUnavailable as exc:
            raise ClosureUnavailable(command, exc.reason) from exc
        try:
            tree = _ast.parse(text)
        except (SyntaxError, ValueError) as exc:
            raise ClosureUnavailable(
                command, f"cannot parse Python file {current!r}: {exc}"
            ) from exc
        new_paths: set[str] = set()
        for node in _iter_python_imports(tree):
            if isinstance(node, _ast.Import):
                for alias in node.names:
                    cands = _python_import_candidates(module_index, alias.name)
                    for p in cands:
                        new_paths.add(p)
                        new_paths |= _package_inits(p, files)
            elif isinstance(node, _ast.ImportFrom):
                level = node.level or 0
                module = node.module or ""
                if level:
                    # Relative import: resolve against the importing file's
                    # package; a missing target is an unresolvable path.
                    base_parts = Path(current).parent.parts
                    ascend = level - 1
                    if ascend > len(base_parts):
                        raise ClosureUnavailable(
                            command,
                            f"relative import escapes the repository in {current!r}",
                        )
                    base_dir = Path(*base_parts[: len(base_parts) - ascend]) if ascend else Path(*base_parts)
                    rel_base = (base_dir / module.replace(".", "/")).as_posix() if module else base_dir.as_posix()
                    rel_base = posixpath.normpath(rel_base)
                    candidates: set[str] = set()
                    if rel_base not in ("", "."):
                        for cand in (f"{rel_base}.py", f"{rel_base}/__init__.py"):
                            if cand in files:
                                candidates.add(cand)
                    # ``from . import x`` imports submodules x as well.
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        sub_base = posixpath.join(rel_base, alias.name).replace(".", "/")
                        sub_base = posixpath.normpath(sub_base)
                        for cand in (
                            f"{sub_base}.py",
                            f"{sub_base}/__init__.py",
                        ):
                            if cand in files:
                                candidates.add(cand)
                    if not candidates:
                        raise ClosureUnavailable(
                            command,
                            f"relative import in {current!r} does not resolve: "
                            f"{'.' * level}{module}",
                        )
                    new_paths |= candidates
                elif module:
                    cands = _python_import_candidates(module_index, module)
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        cands |= _python_import_candidates(
                            module_index, f"{module}.{alias.name}"
                        )
                    # Absolute imports that match no repo module are stdlib or
                    # third-party: external to this repository's closure.
                    for p in cands:
                        new_paths.add(p)
                        new_paths |= _package_inits(p, files)
        for path in new_paths:
            if path not in closure:
                closure.add(path)
                added.add(path)
            if path.endswith(_PY_SUFFIX) and path not in seen_parsed:
                queue.append(path)
    return added


def _ts_specifiers(text: str) -> set[str]:
    specs: set[str] = set()
    for pattern in (_TS_FROM_SPECIFIER_RE, _TS_SIDE_EFFECT_IMPORT_RE):
        for match in pattern.finditer(text):
            specs.add(match.group(1))
    return specs


def _resolve_ts_specifier(
    importer: str, specifier: str, files: set[str]
) -> set[str]:
    """Resolve a relative TS/JS specifier to repo files.

    Returns an empty set for a bare (package/alias/builtin) specifier, which
    is external.  Raises :class:`ClosureUnavailable` (via the caller) when a
    relative specifier resolves to no file in the state.
    """
    if not specifier.startswith("."):
        return set()
    base = posixpath.normpath(
        posixpath.join(posixpath.dirname(importer), specifier)
    )
    if base in ("", ".", "..") or base.startswith("../"):
        return set()  # handled by caller as unresolved? see below
    candidates: list[str] = []
    stem = base
    for ext in (".js", ".mjs", ".cjs", ".jsx"):
        if base.endswith(ext):
            candidates.append(base[: -len(ext)] + ".ts")
            candidates.append(base[: -len(ext)] + ".tsx")
            break
    candidates.append(base)
    for ext in _JS_TS_SUFFIXES + (".json",):
        candidates.append(base + ext)
    for ext in _JS_TS_SUFFIXES + (".json",):
        candidates.append(f"{base}/index{ext}")
    return {path for path in candidates if path in files and path != importer}


def _follow_js_ts_imports(command: str, state: object, closure: set[str]) -> set[str]:
    files = set(state.files)  # type: ignore[attr-defined]
    added: set[str] = set()
    queue = [path for path in closure if path.endswith(_JS_TS_SUFFIXES)]
    seen: set[str] = set()
    while queue:
        current = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        try:
            text = state.read_text(current)  # type: ignore[attr-defined]
        except ClosureUnavailable as exc:
            raise ClosureUnavailable(command, exc.reason) from exc
        for specifier in _ts_specifiers(text):
            if not specifier.startswith("."):
                continue
            target = posixpath.normpath(
                posixpath.join(posixpath.dirname(current), specifier)
            )
            if target in ("", ".", "..") or target.startswith("../"):
                raise ClosureUnavailable(
                    command,
                    f"relative import escapes the repository in {current!r}: "
                    f"{specifier}",
                )
            resolved = _resolve_ts_specifier(current, specifier, files)
            if not resolved:
                # A static scanner can see a template/literal that looks like
                # an import (a test that writes a module on disk and imports
                # it). Resolve it conservatively to every repo file with the
                # same basename; only a basename absent from the repository
                # is genuinely unresolvable (fail closed).
                wanted = posixpath.basename(target)
                stems = {wanted}
                for ext in (".js", ".mjs", ".cjs", ".jsx"):
                    if wanted.endswith(ext):
                        stems.add(wanted[: -len(ext)] + ".ts")
                        stems.add(wanted[: -len(ext)] + ".tsx")
                        break
                resolved = {
                    path
                    for path in files
                    if posixpath.basename(path) in stems and path != current
                }
            if not resolved:
                raise ClosureUnavailable(
                    command,
                    f"relative import in {current!r} does not resolve: "
                    f"{specifier}",
                )
            for path in resolved:
                if path not in closure:
                    closure.add(path)
                    added.add(path)
                if path.endswith(_JS_TS_SUFFIXES) and path not in seen:
                    queue.append(path)
    return added


def _closure_for_command(
    command: str,
    state: object,
    directories: tuple[str, ...],
) -> CommandClosure:
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        raise ClosureUnavailable(command, f"cannot parse command: {exc}") from exc
    kind = _detect_command_kind(tokens)
    if kind == "pytest":
        closure = _pytest_test_files(command, tokens, state)
    elif kind == "node-test":
        closure = _node_test_files(command, tokens, state)
    else:
        raise ClosureUnavailable(
            command,
            "command kind is not statically resolvable to an input closure",
        )
    closure |= _config_paths(kind, state)
    # Follow the command's own language's imports transitively (each BFS walks
    # to its fixpoint internally); a pytest command never reads JS/TS and a
    # node command never reads Python, so the two closures stay independent.
    if kind == "pytest":
        _follow_python_imports(command, state, closure)
    else:
        _follow_js_ts_imports(command, state, closure)

    hasher = hashlib.sha256()
    hasher.update(b"command-closure-v1\0")
    hasher.update(command.encode("utf-8", "surrogateescape"))
    hasher.update(b"\0directories\0")
    for directory in directories:
        hasher.update(directory.encode("utf-8", "surrogateescape") + b"\0")
    for path in sorted(closure):
        try:
            token = state.content_token(path)  # type: ignore[attr-defined]
        except ClosureUnavailable as exc:
            raise ClosureUnavailable(command, exc.reason) from exc
        hasher.update(b"\0file\0")
        hasher.update(path.encode("utf-8", "surrogateescape"))
        hasher.update(b"\0")
        hasher.update(token.encode("ascii", "replace"))
    return CommandClosure(
        command=command,
        digest=hasher.hexdigest(),
        files=tuple(sorted(closure)),
        directories=directories,
    )


def resolve_command_closures(
    cwd: str | Path,
    commands: Sequence[str],
    *,
    target_tree: str | None = None,
) -> ClosureResolution:
    """Resolve one input closure per command in *commands*.

    When *target_tree* is a git tree SHA the closure describes that tree (the
    gate's would-be commit tree); otherwise it describes the live working
    tree.  Any unresolvable input returns a conservative result with
    ``conservative_reason`` set — the caller must invalidate every command.
    """
    cwd_str = str(Path(cwd).resolve())
    try:
        if target_tree:
            state_cm: object = _GitTreeState(cwd_str, str(target_tree))
        else:
            state_cm = _WorktreeState(cwd_str)
    except ClosureUnavailable as exc:
        return ClosureResolution(conservative_reason=exc.reason or str(exc))
    with state_cm as state:  # type: ignore[attr-defined]
        directories = state.dirs  # type: ignore[attr-defined]
        closures: dict[str, CommandClosure] = {}
        for command in commands:
            try:
                closures[command] = _closure_for_command(
                    command, state, directories
                )
            except ClosureUnavailable as exc:
                return ClosureResolution(
                    conservative_reason=f"{command}: {exc.reason}"
                )
        return ClosureResolution(closures=closures)


def compute_command_closure_digest(
    cwd: str | Path,
    command: str,
    *,
    target_tree: str | None = None,
) -> str | None:
    """Return one command's closure digest, or ``None`` when unresolvable."""
    resolution = resolve_command_closures(
        cwd, [command], target_tree=target_tree
    )
    if resolution.conservative_reason:
        return None
    closure = resolution.closures.get(command)
    return closure.digest if closure is not None else None


__all__ = [
    "EXCLUDED_DIRS",
    "ClosureResolution",
    "ClosureUnavailable",
    "CommandClosure",
    "compute_command_closure_digest",
    "resolve_command_closures",
]
