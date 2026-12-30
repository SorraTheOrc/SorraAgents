"""Transitive Markdown link discovery for the doc-review skill.

The graph starts at the project's root ``README.md`` and follows every
relative Markdown link transitively, restricted to repository Markdown. It
records:

* the reachable tree and hop distance from the entry point;
* nested links and cycles (a cycle is visited once, never looped);
* missing internal targets and links escaping the repository;
* broken in-repository anchors (``file.md#anchor``);
* external links (recorded for link-checking, never fetched for content);
* orphan Markdown files unreachable from ``README.md``.

External URLs are never fetched here: the review only records them so a
link-check pass can run separately.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

#: Directories never treated as project documentation.
EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".worklog",
        ".pi",
        ".pytest_cache",
        ".venv",
        "venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "vendor",
    }
)

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_LINK_RE = re.compile(r"\[([^\]\n]*)\]\(([^)\n]+)\)")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


@dataclass(frozen=True)
class Heading:
    level: int
    text: str
    line: int
    anchor: str


@dataclass(frozen=True)
class Link:
    label: str
    target: str
    line: int


@dataclass
class LinkGraph:
    entry: str
    scope: str = ""
    entry_missing: bool = False
    nodes: list[dict] = field(default_factory=list)
    edges: list[dict] = field(default_factory=list)
    missing: list[dict] = field(default_factory=list)
    broken_anchors: list[dict] = field(default_factory=list)
    escaping: list[dict] = field(default_factory=list)
    absolute_paths: list[dict] = field(default_factory=list)
    external: list[dict] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    tree: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "entry": self.entry,
            "scope": self.scope,
            "entry_missing": self.entry_missing,
            "nodes": self.nodes,
            "edges": self.edges,
            "missing": self.missing,
            "broken_anchors": self.broken_anchors,
            "escaping": self.escaping,
            "absolute_paths": self.absolute_paths,
            "external": self.external,
            "orphans": self.orphans,
            "tree": self.tree,
        }


def _strip_code(text: str) -> list[tuple[int, str]]:
    """Return ``(line_no, line)`` with fenced blocks and inline code removed."""
    result: list[tuple[int, str]] = []
    in_fence = False
    for line_no, line in enumerate(text.splitlines(), 1):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        result.append((line_no, _INLINE_CODE_RE.sub("", line)))
    return result


def parse_links(text: str) -> list[Link]:
    """Extract Markdown links outside code fences and inline code."""
    links: list[Link] = []
    for line_no, line in _strip_code(text):
        for match in _LINK_RE.finditer(line):
            raw = match.group(2).strip()
            # Drop an optional Markdown title: [x](path "title").
            if raw.startswith("<") and ">" in raw:
                raw = raw[1 : raw.index(">")]
            else:
                raw = raw.split()[0] if raw.split() else raw
            if not raw:
                continue
            links.append(Link(label=match.group(1).strip(), target=raw, line=line_no))
    return links


def slugify(heading_text: str) -> str:
    """GitHub-style anchor slug for a heading."""
    lowered = heading_text.strip().lower()
    kept = re.sub(r"[^a-z0-9 _-]", "", lowered)
    slug = re.sub(r"\s+", "-", kept).strip("-")
    return re.sub(r"-+", "-", slug)


def extract_headings(text: str) -> list[Heading]:
    """Return headings with line numbers and unique GitHub-style anchors."""
    headings: list[Heading] = []
    seen: dict[str, int] = {}
    in_fence = False
    for line_no, line in enumerate(text.splitlines(), 1):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING_RE.match(line)
        if not match:
            continue
        level = len(match.group(1))
        heading_text = match.group(2).strip()
        base = slugify(heading_text)
        count = seen.get(base, 0)
        seen[base] = count + 1
        anchor = base if count == 0 else f"{base}-{count}"
        headings.append(
            Heading(level=level, text=heading_text, line=line_no, anchor=anchor)
        )
    return headings


def iter_markdown_files(root: Path) -> list[str]:
    """Return repo-relative POSIX paths for every project Markdown file."""
    root = Path(root)
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in EXCLUDED_DIRS and not d.startswith(".")
        )
        for filename in sorted(filenames):
            if not filename.endswith(".md"):
                continue
            path = Path(dirpath) / filename
            found.append(path.relative_to(root).as_posix())
    return sorted(found)


class ScopeError(ValueError):
    """A requested review scope (document or subtree) is unusable."""


def resolve_scope(
    root: str | Path, scope: str | None
) -> tuple[str, list[str], str]:
    """Resolve an optional review *scope* to ``(entry, corpus, scope_rel)``.

    ``scope`` is a repo-relative Markdown document or a directory subtree. An
    empty scope keeps the whole-project review starting at ``README.md``. A
    directory scope restricts the corpus to that subtree and enters at its own
    ``README.md`` when present, otherwise at its shallowest document. An
    unusable scope (missing path, non-Markdown file, directory without
    Markdown) raises :class:`ScopeError` rather than silently reviewing the
    whole project.
    """
    root_path = Path(root).resolve()
    corpus = iter_markdown_files(root_path)
    raw = str(scope or "").strip().strip("/")
    if not raw or raw == ".":
        return "README.md", corpus, ""
    candidate = root_path / raw
    if not candidate.exists():
        raise ScopeError(f"review scope does not exist: {raw}")
    if candidate.is_dir():
        prefix = raw + "/"
        scoped = [path for path in corpus if path.startswith(prefix)]
        if not scoped:
            raise ScopeError(
                f"review scope directory holds no Markdown: {raw}"
            )
        readme = prefix + "README.md"
        if readme in scoped:
            return readme, scoped, raw
        entry = sorted(scoped, key=lambda p: (p.count("/"), p))[0]
        return entry, scoped, raw
    if not raw.endswith(".md"):
        raise ScopeError(f"review scope is not a Markdown document: {raw}")
    rel = candidate.relative_to(root_path).as_posix()
    return rel, corpus, rel


def _resolve_target(
    root: Path, from_rel: str, raw_target: str
) -> tuple[str, str | None, str | None]:
    """Classify a link target.

    Returns ``(kind, resolved_rel, anchor)`` where ``kind`` is one of
    ``external``, ``anchor``, ``absolute``, ``escaping``, ``missing``,
    ``directory`` or ``file``.
    """
    if _SCHEME_RE.match(raw_target) or raw_target.startswith("//"):
        return "external", None, None
    path_part, _, anchor = raw_target.partition("#")
    path_part = unquote(path_part)
    anchor = unquote(anchor) or None
    if not path_part:
        return "anchor", from_rel, anchor
    if path_part.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", path_part):
        return "absolute", path_part, anchor

    base = (root / from_rel).parent if from_rel else root
    candidate = (base / path_part).resolve()
    root_resolved = Path(root).resolve()
    try:
        rel = candidate.relative_to(root_resolved).as_posix()
    except ValueError:
        return "escaping", path_part, anchor
    if candidate.is_dir():
        return "directory", rel, anchor
    if not candidate.exists():
        return "missing", rel, anchor
    return "file", rel, anchor


def discover_link_graph(
    root: str | Path,
    entry: str = "README.md",
    *,
    markdown_files: list[str] | None = None,
    scope: str = "",
) -> LinkGraph:
    """Discover the transitive link graph from *entry*.

    A missing entry point yields ``entry_missing=True`` and every corpus file
    as an orphan.
    """
    root_path = Path(root).resolve()
    corpus = list(markdown_files) if markdown_files is not None else iter_markdown_files(root_path)
    graph = LinkGraph(entry=entry, scope=scope)

    entry_path = root_path / entry
    if not entry_path.is_file():
        graph.entry_missing = True
        graph.orphans = sorted(corpus)
        return graph

    heading_cache: dict[str, list[Heading]] = {}
    text_cache: dict[str, str] = {}

    def load(rel: str) -> tuple[str, list[Heading]]:
        if rel not in text_cache:
            text = (root_path / rel).read_text(encoding="utf-8")
            text_cache[rel] = text
            heading_cache[rel] = extract_headings(text)
        return text_cache[rel], heading_cache[rel]

    reachable: set[str] = set()
    hop: dict[str, int] = {}
    queue: list[tuple[str, int]] = [(entry, 0)]

    # Nested spanning tree, built as we visit each node once.
    tree_root: dict = {"path": entry, "children": []}
    tree_nodes: dict[str, dict] = {entry: tree_root}

    while queue:
        current, distance = queue.pop(0)
        if current in reachable:
            continue
        reachable.add(current)
        hop[current] = distance
        text, headings = load(current)
        anchors = {h.anchor for h in headings}
        node = {
            "path": current,
            "hop": distance,
            "headings": [
                {
                    "level": h.level,
                    "text": h.text,
                    "line": h.line,
                    "anchor": h.anchor,
                }
                for h in headings
            ],
        }
        graph.nodes.append(node)

        for link in parse_links(text):
            kind, resolved, anchor = _resolve_target(root_path, current, link.target)
            if kind == "external":
                graph.external.append(
                    {"from": current, "url": link.target, "line": link.line}
                )
                continue
            if kind == "anchor":
                if anchor and anchor not in anchors:
                    graph.broken_anchors.append(
                        {
                            "from": current,
                            "to": resolved,
                            "anchor": anchor,
                            "line": link.line,
                        }
                    )
                continue
            if kind == "absolute":
                graph.absolute_paths.append(
                    {
                        "from": current,
                        "target": link.target,
                        "line": link.line,
                    }
                )
                continue
            if kind == "escaping":
                graph.escaping.append(
                    {
                        "from": current,
                        "target": link.target,
                        "line": link.line,
                    }
                )
                continue
            if kind == "directory":
                graph.edges.append(
                    {
                        "from": current,
                        "to": resolved,
                        "target": link.target,
                        "line": link.line,
                        "kind": "directory",
                    }
                )
                continue
            if kind == "missing":
                graph.missing.append(
                    {
                        "from": current,
                        "target": resolved or link.target,
                        "raw_target": link.target,
                        "line": link.line,
                    }
                )
                continue
            # Existing in-repository file.
            graph.edges.append(
                {
                    "from": current,
                    "to": resolved,
                    "target": link.target,
                    "line": link.line,
                    "kind": "file",
                }
            )
            if resolved.endswith(".md"):
                if anchor:
                    _, target_headings = load(resolved)
                    if anchor not in {h.anchor for h in target_headings}:
                        graph.broken_anchors.append(
                            {
                                "from": current,
                                "to": resolved,
                                "anchor": anchor,
                                "line": link.line,
                            }
                        )
                if resolved not in reachable:
                    queue.append((resolved, distance + 1))
                    if resolved not in tree_nodes:
                        child = {"path": resolved, "children": []}
                        tree_nodes[resolved] = child
                        tree_nodes.setdefault(current, tree_root)["children"].append(
                            child
                        )

    graph.tree = tree_root
    graph.orphans = sorted(p for p in corpus if p not in reachable)
    return graph


def link_graph_as_findings(graph: LinkGraph) -> list[dict]:
    """Convert graph defects into rule-cited findings (evidence included)."""
    findings: list[dict] = []
    for item in graph.missing:
        findings.append(
            {
                "stage": "accuracy",
                "rule_id": "STYLE-REF-01",
                "severity": "major",
                "file": item["from"],
                "line": item["line"],
                "quote": item.get("raw_target", item["target"]),
                "message": f"Link target is missing: {item['target']}",
            }
        )
    for item in graph.broken_anchors:
        findings.append(
            {
                "stage": "accuracy",
                "rule_id": "STYLE-REF-01",
                "severity": "major",
                "file": item["from"],
                "line": item["line"],
                "quote": f"#{item['anchor']}",
                "message": (
                    f"Anchor {item['anchor']!r} does not exist in {item['to']}"
                ),
            }
        )
    for item in graph.escaping:
        findings.append(
            {
                "stage": "accuracy",
                "rule_id": "LAYOUT-06",
                "severity": "major",
                "file": item["from"],
                "line": item["line"],
                "quote": item["target"],
                "message": "Link escapes the repository root",
            }
        )
    for item in graph.absolute_paths:
        findings.append(
            {
                "stage": "structure",
                "rule_id": "LAYOUT-06",
                "severity": "major",
                "file": item["from"],
                "line": item["line"],
                "quote": item["target"],
                "message": "Absolute link path; use a relative in-repo link",
            }
        )
    for orphan in graph.orphans:
        findings.append(
            {
                "stage": "structure",
                "rule_id": "LAYOUT-05",
                "severity": "major",
                "file": orphan,
                "line": 1,
                "quote": orphan,
                "message": "Document is unreachable from the root README.md",
            }
        )
    for node in graph.nodes:
        if node["hop"] > 2:
            findings.append(
                {
                    "stage": "structure",
                    "rule_id": "LAYOUT-05",
                    "severity": "minor",
                    "file": node["path"],
                    "line": 1,
                    "quote": node["path"],
                    "message": (
                        f"Document is {node['hop']} link hops from README.md "
                        "(expected at most two)"
                    ),
                }
            )
    return findings
