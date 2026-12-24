"""Unit tests for transitive Markdown link discovery."""

from __future__ import annotations

from pathlib import Path

import link_graph
from doc_review_fixtures import write


def test_nested_links_are_followed_transitively(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "[a](docs/a.md)\n")
    write(tmp_path, "docs/a.md", "# A\n\n[b](dev/b.md)\n")
    write(tmp_path, "docs/dev/b.md", "# B\n\n[c](c.md)\n")
    write(tmp_path, "docs/dev/c.md", "# C\n")

    graph = link_graph.discover_link_graph(tmp_path)

    paths = {node["path"]: node["hop"] for node in graph.nodes}
    assert paths == {
        "README.md": 0,
        "docs/a.md": 1,
        "docs/dev/b.md": 2,
        "docs/dev/c.md": 3,
    }
    assert graph.orphans == []
    assert any(
        f["rule_id"] == "LAYOUT-05" and f["file"] == "docs/dev/c.md"
        for f in link_graph.link_graph_as_findings(graph)
    )


def test_cycle_is_visited_once_and_terminates(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "[a](docs/a.md)\n")
    write(tmp_path, "docs/a.md", "[b](b.md) [readme](../README.md)\n")
    write(tmp_path, "docs/b.md", "[a](a.md)\n")

    graph = link_graph.discover_link_graph(tmp_path)

    assert {node["path"] for node in graph.nodes} == {
        "README.md",
        "docs/a.md",
        "docs/b.md",
    }
    assert graph.tree["path"] == "README.md"
    assert graph.tree["children"][0]["path"] == "docs/a.md"


def test_missing_link_target_is_recorded(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Docs\n\nSee [missing](docs/nope.md).\n")

    graph = link_graph.discover_link_graph(tmp_path)

    assert graph.missing == [
        {
            "from": "README.md",
            "target": "docs/nope.md",
            "raw_target": "docs/nope.md",
            "line": 3,
        }
    ]
    findings = link_graph.link_graph_as_findings(graph)
    assert any(f["rule_id"] == "STYLE-REF-01" for f in findings)


def test_broken_and_valid_anchors(tmp_path: Path) -> None:
    write(
        tmp_path,
        "README.md",
        "[ok](docs/a.md#the-heading) [bad](docs/a.md#not-there) [self](#missing-self)\n",
    )
    write(tmp_path, "docs/a.md", "# A\n\n## The heading\n")

    graph = link_graph.discover_link_graph(tmp_path)

    anchors = {(item["from"], item["anchor"]) for item in graph.broken_anchors}
    assert ("README.md", "not-there") in anchors
    assert ("README.md", "missing-self") in anchors
    assert ("README.md", "the-heading") not in anchors


def test_escaping_and_absolute_links_are_flagged(tmp_path: Path) -> None:
    write(
        tmp_path,
        "README.md",
        "[out](../outside.md) [abs](/etc/hosts) [file](file:///tmp/x.md)\n",
    )

    graph = link_graph.discover_link_graph(tmp_path)

    assert graph.escaping and graph.escaping[0]["target"] == "../outside.md"
    assert graph.absolute_paths and graph.absolute_paths[0]["target"] == "/etc/hosts"
    # file:// is an external scheme, recorded but never followed.
    assert any(item["url"].startswith("file://") for item in graph.external)


def test_external_links_are_recorded_not_followed(tmp_path: Path) -> None:
    write(
        tmp_path,
        "README.md",
        "See [site](https://example.com/page) and [mail](mailto:a@b.test).\n",
    )

    graph = link_graph.discover_link_graph(tmp_path)

    assert {item["url"] for item in graph.external} == {
        "https://example.com/page",
        "mailto:a@b.test",
    }
    assert [node["path"] for node in graph.nodes] == ["README.md"]


def test_orphan_markdown_is_reported(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Hub\n")
    write(tmp_path, "docs/orphan.md", "# Orphan\n")
    write(tmp_path, "node_modules/pkg/README.md", "# Vendored\n")

    graph = link_graph.discover_link_graph(tmp_path)

    # Vendored markdown is excluded entirely; the project orphan is reported.
    assert graph.orphans == ["docs/orphan.md"]


def test_missing_entry_reports_every_file_as_orphan(tmp_path: Path) -> None:
    write(tmp_path, "docs/a.md", "# A\n")
    write(tmp_path, "README.md", "# Hub\n")
    (tmp_path / "README.md").unlink()

    graph = link_graph.discover_link_graph(tmp_path)

    assert graph.entry_missing is True
    assert graph.orphans == ["docs/a.md"]


def test_links_inside_code_fences_are_ignored(tmp_path: Path) -> None:
    write(
        tmp_path,
        "README.md",
        "# Hub\n\n```markdown\n[fake](docs/nope.md)\n```\n\n`[inline](x.md)`\n",
    )

    graph = link_graph.discover_link_graph(tmp_path)

    assert graph.missing == []
    assert graph.edges == []


def test_slugify_and_headings_assign_unique_anchors() -> None:
    assert link_graph.slugify("The Heading!") == "the-heading"
    headings = link_graph.extract_headings("# Title\n\n## Same\n\n## Same\n")
    assert [h.anchor for h in headings] == ["title", "same", "same-1"]
