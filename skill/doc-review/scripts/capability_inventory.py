
# <!-- REFACTOR-SA-0MXUB9ITS003HEV0
# smell: unknown
# severity: medium
# description: Prefer `TypeError` exception for invalid type
# -->
"""Repository-derived capability inventory for the doc-review skill.

The completeness stage must diff the documentation against what the project
actually ships, so the inventory is derived from **repository artefacts** —
skill directories, command documents, top-level scripts and package scripts —
never from the docs themselves. A feature that exists only in the worklog
therefore cannot make itself look documented.

Projects that cannot be inventoried automatically (an unusual layout) fall
back to an explicit inventory: either an inventory JSON file supplied on the
command line or a prompted list. Absence of any inventory is reported as
``complete: false`` — the completeness stage never silently claims coverage.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_FRONTMATTER_NAME_RE = re.compile(r"^name:\s*[\"']?([^\s\"']+)", re.MULTILINE)
_EXCLUDED_DIRS = frozenset(
    {".git", ".worklog", ".pi", "node_modules", "__pycache__", ".venv", "venv"}
)


@dataclass(frozen=True)
class Capability:
    """One user-visible capability surface derived from the repository."""

    id: str
    name: str
    kind: str
    source: str


def _skill_capabilities(root: Path) -> list[Capability]:
    result: list[Capability] = []
    skills_dir = root / "skill"
    if not skills_dir.is_dir():
        return result
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        name = skill_md.parent.name
        try:
            text = skill_md.read_text(encoding="utf-8")
        except OSError:
            text = ""
        match = _FRONTMATTER_NAME_RE.search(text[:4000])
        if match:
            name = match.group(1)
        result.append(
            Capability(
                id=f"skill:{name}",
                name=name,
                kind="skill",
                source=skill_md.relative_to(root).as_posix(),
            )
        )
    return result


def _command_capabilities(root: Path) -> list[Capability]:
    result: list[Capability] = []
    commands_dir = root / "command"
    if not commands_dir.is_dir():
        return result
    for path in sorted(commands_dir.rglob("*.md")):
        if any(part in _EXCLUDED_DIRS for part in path.parts):
            continue
        if path.name.lower() == "readme.md":
            continue
        name = path.stem
        result.append(
            Capability(
                id=f"command:{name}",
                name=name,
                kind="command",
                source=path.relative_to(root).as_posix(),
            )
        )
    return result


def _script_capabilities(root: Path) -> list[Capability]:
    result: list[Capability] = []
    scripts_dir = root / "scripts"
    if not scripts_dir.is_dir():
        return result
    for path in sorted(scripts_dir.iterdir()):
        if not path.is_file():
            continue
        if path.suffix not in {".py", ".sh", ".js", ".mjs"}:
            continue
        name = path.stem
        result.append(
            Capability(
                id=f"script:{name}",
                name=name,
                kind="script",
                source=path.relative_to(root).as_posix(),
            )
        )
    return result


def _package_script_capabilities(root: Path) -> list[Capability]:
    result: list[Capability] = []
    package_json = root / "package.json"
    if not package_json.is_file():
        return result
    try:
        data = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return result
    scripts = data.get("scripts")
    if not isinstance(scripts, Mapping):
        return result
    for name in sorted(scripts):
        if name in {"build", "test"}:
            # Generic lifecycle hooks, not distinct capabilities.
            continue
        result.append(
            Capability(
                id=f"npm:{name}",
                name=name,
                kind="package-script",
                source="package.json",
            )
        )
    return result


def discover_capabilities(root: str | Path) -> list[Capability]:
    """Derive the capability inventory from repository artefacts."""
    root_path = Path(root)
    capabilities: list[Capability] = []
    capabilities.extend(_skill_capabilities(root_path))
    capabilities.extend(_command_capabilities(root_path))
    capabilities.extend(_script_capabilities(root_path))
    capabilities.extend(_package_script_capabilities(root_path))
    # Stable, de-duplicated order.
    seen: set[str] = set()
    unique: list[Capability] = []
    for cap in capabilities:
        if cap.id in seen:
            continue
        seen.add(cap.id)
        unique.append(cap)
    return unique


def parse_inventory_entries(entries: Iterable[Any]) -> list[Capability]:
    """Validate manually supplied capability entries."""
    result: list[Capability] = []
    for raw in entries or []:
        if isinstance(raw, Capability):
            result.append(raw)
            continue
        if isinstance(raw, str):
            name = raw.strip()
            if not name:
                continue
            result.append(
                Capability(
                    id=f"manual:{name}",
                    name=name,
                    kind="manual",
                    source="manual-inventory",
                )
            )
            continue
        if not isinstance(raw, Mapping):
            raise ValueError(f"Invalid capability entry: {raw!r}")
        name = str(raw.get("name") or raw.get("id") or "").strip()
        if not name:
            raise ValueError("Capability entry requires a name or id")
        kind = str(raw.get("kind", "manual"))
        ident = str(raw.get("id") or f"{kind}:{name}")
        result.append(
            Capability(
                id=ident,
                name=str(raw.get("name", name)),
                kind=kind,
                source=str(raw.get("source", "manual-inventory")),
            )
        )
    return result


def load_inventory_file(path: str | Path) -> list[Capability]:
    """Load a manual capability inventory from a JSON file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, Mapping):
        data = data.get("capabilities", [])
    if not isinstance(data, list):
        raise ValueError("Inventory JSON must be a list or {'capabilities': [...]}")
    return parse_inventory_entries(data)


def build_inventory(
    root: str | Path,
    *,
    inventory_file: str | Path | None = None,
    prompt_fallback: Callable[[], Iterable[Any] | None] | None = None,
) -> dict[str, Any]:
    """Build the inventory, applying the explicit fallback when needed.

    Returns a JSON-serialisable dict with ``source``, ``complete``,
    ``capabilities`` and ``warnings``.
    """
    warnings: list[str] = []
    capabilities: list[Capability] = []

    if inventory_file is not None:
        capabilities = load_inventory_file(inventory_file)
        source = "manual"
    else:
        capabilities = discover_capabilities(root)
        source = "auto" if capabilities else "none"

    if not capabilities:
        if prompt_fallback is not None:
            prompted = prompt_fallback()
            if prompted:
                capabilities = parse_inventory_entries(prompted)
                source = "prompted"
            else:
                warnings.append(
                    "No capability inventory could be derived and the prompted "
                    "inventory was empty; completeness cannot be claimed."
                )
        else:
            warnings.append(
                "No capability inventory could be derived automatically; "
                "supply --inventory-file or prompt the producer for the "
                "capability list — completeness cannot be claimed."
            )

    complete = bool(capabilities)
    return {
        "source": source,
        "complete": complete,
        "capabilities": [asdict(cap) for cap in capabilities],
        "warnings": warnings,
    }
