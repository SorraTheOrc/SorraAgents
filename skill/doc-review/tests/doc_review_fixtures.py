"""Fixture builders shared by the doc-review tests."""

from __future__ import annotations

import json
from pathlib import Path


def write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


_BANNER = "> **Audience:** developers. **Purpose:** project guidance."


def build_clean_repo(root: Path) -> Path:
    """A small project whose documentation satisfies every stage."""
    write(
        root,
        "README.md",
        (
            "# Widget Project\n\n"
            "> **Audience:** users and developers. **Purpose:** document the widget tool.\n\n"
            "## Quick start\n\n"
            "Run the widget tool to build widgets. It needs a configuration file.\n\n"
            "## Capabilities\n\n"
            "- [widget](docs/widget.md): builds a widget.\n\n"
            "## Documentation\n\n"
            "- [Getting started](docs/getting-started.md)\n"
            "- [Configuration](docs/configuration.md)\n"
            "- [Security](docs/security.md)\n"
            "- [Terminology](docs/terminology.md)\n"
            "- [Widget reference](docs/dev/widget-reference.md)\n"
            "- [Contributing](docs/dev/contributing.md)\n"
            "- [Architecture](docs/dev/architecture.md)\n"
            "- [Release process](docs/dev/release-process.md)\n"
            "- [Widget skill](skill/widget/SKILL.md)\n"
        ),
    )
    write(
        root,
        "docs/widget.md",
        (
            "# Widget\n\n"
            "> **Audience:** users. **Purpose:** how to use the widget tool.\n\n"
            "## Running the widget\n\n"
            "Set the widget configuration, then run the tool. Each run builds one widget.\n"
        ),
    )
    write(
        root,
        "docs/getting-started.md",
        (
            "# Getting started\n\n"
            "> **Audience:** users. **Purpose:** install and first run.\n\n"
            "## Install\n\n"
            "Install the widget tool, then run it once.\n"
        ),
    )
    write(
        root,
        "docs/configuration.md",
        (
            "# Configuration\n\n"
            "> **Audience:** users. **Purpose:** configuration reference.\n\n"
            "## Keys\n\n"
            "The configuration file sets the widget name and output directory.\n"
        ),
    )
    write(
        root,
        "docs/security.md",
        (
            "# Security and secret handling\n\n"
            "> **Audience:** users. **Purpose:** secret handling statement.\n\n"
            "## Secrets\n\n"
            "The widget tool stores no secrets and never writes credentials.\n"
        ),
    )
    write(
        root,
        "docs/terminology.md",
        (
            "# Terminology\n\n"
            "> **Audience:** users. **Purpose:** define project terms.\n\n"
            "## Glossary\n\n"
            "A widget is a single generated unit of output.\n"
        ),
    )
    write(
        root,
        "docs/dev/widget-reference.md",
        (
            "# Widget reference\n\n"
            "> **Audience:** developers. **Purpose:** widget contract.\n"
            "> **Contract owner:** widget maintainers.\n\n"
            "## Behaviour\n\n"
            "The widget capability builds a widget deterministically.\n"
        ),
    )
    write(
        root,
        "docs/dev/contributing.md",
        f"# Contributing\n\n{_BANNER}\n\n## Overview\n\nGuide for contributors.\n",
    )
    write(
        root,
        "docs/dev/architecture.md",
        f"# Architecture\n\n{_BANNER}\n\n## Overview\n\nSystem architecture notes.\n",
    )
    write(
        root,
        "docs/dev/release-process.md",
        f"# Release process\n\n{_BANNER}\n\n## Overview\n\nHow a release is cut.\n",
    )
    write(
        root,
        "skill/widget/SKILL.md",
        "---\nname: widget\ndescription: Build a widget. Use when widget.\n---\n\n# Widget skill\n",
    )
    return root


def write_extension(root: Path, data: dict) -> None:
    write(
        root,
        ".pi/skills_extensions/doc-review/extension.json",
        json.dumps(data, indent=2),
    )
