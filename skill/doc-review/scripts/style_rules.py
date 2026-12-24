
# <!-- REFACTOR-SA-0MXUB9WVA001TRXT
# smell: simplification
# severity: medium
# description: Use a single `if` statement instead of nested `if` statements
# -->
"""Normative rule registry for the doc-review skill.

The registry is the single source of truth for every finding the skill
reports: each finding cites a stable rule id from here, so advice is
consistent and disputes are decidable.

Three rule families share one registry:

* ``STYLE-*`` — the normative prose style guide (voice, UK English, length,
  headings, cross-referencing, code formatting, enumerations, terminology,
  comments-versus-docs, dates, metadata, forbidden patterns).
* ``LAYOUT-*`` — where documentation lives (structure, naming, depth, links).
* ``REQ-*`` — what documentation must exist per capability and per project.

Project-local extension (``.pi/skills_extensions/doc-review/extension.json``)
may **add** rules and **override** project conventions, but it can never
**remove or weaken** a baseline rule: deletion/disable keys and severity
downgrades raise :class:`StyleExtensionError`. That is the machine-checkable
half of the "extensible, not weakenable" contract.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SEVERITIES = ("critical", "major", "minor")
SEVERITY_RANK = {"critical": 3, "major": 2, "minor": 1}

#: Keys an extension may never use: they express removal or weakening.
FORBIDDEN_EXTENSION_KEYS = frozenset(
    {
        "remove",
        "remove_rules",
        "disable",
        "disable_rules",
        "weaken",
        "delete",
        "delete_rules",
        "remove_layout",
        "remove_required_docs",
    }
)

SKILL_NAME = "doc-review"


class StyleExtensionError(ValueError):
    """Raised when an extension tries to remove or weaken a baseline rule."""


@dataclass(frozen=True)
class StyleRule:
    """One normative rule with a stable id and a default severity."""

    id: str
    category: str
    title: str
    description: str
    severity: str


def _rule(rule_id: str, category: str, title: str, description: str, severity: str = "major") -> StyleRule:
    return StyleRule(
        id=rule_id,
        category=category,
        title=title,
        description=description,
        severity=severity,
    )


# ---------------------------------------------------------------------------
# Baseline rules — the immutable core (extensions may add, never remove)
# ---------------------------------------------------------------------------

BASELINE_RULES: tuple[StyleRule, ...] = (
    # Style guide: voice and tense
    _rule(
        "STYLE-VOICE-01",
        "style",
        "Second person imperative for instructions",
        "Write instructions in the second person imperative (\"Run the script\"), "
        "not as suggestions or first person.",
    ),
    _rule(
        "STYLE-VOICE-02",
        "style",
        "Third person present for reference; active voice",
        "Describe behaviour in the third person present tense and prefer the "
        "active voice over the passive.",
    ),
    # Language
    _rule(
        "STYLE-LANG-01",
        "style",
        "UK English spelling",
        "Use UK English spelling (organise, behaviour, licence) except for "
        "proper nouns and code identifiers.",
    ),
    # Length
    _rule(
        "STYLE-LEN-01",
        "style",
        "Sentences average at most 25 words",
        "Keep sentences averaging no more than 25 words; split long sentences.",
    ),
    _rule(
        "STYLE-LEN-02",
        "style",
        "Paragraphs at most five sentences",
        "Keep paragraphs to five sentences or fewer and to one idea per "
        "paragraph; lead with the point.",
    ),
    # Headings
    _rule(
        "STYLE-HEAD-01",
        "style",
        "One H1, sentence case, hierarchy to H3",
        "Use one H1 per document, sentence-case headings, and a heading "
        "hierarchy no deeper than H3; add a table of contents only beyond "
        "about 150 lines.",
    ),
    _rule(
        "STYLE-HEAD-02",
        "style",
        "Audience and purpose banner for ambiguous documents",
        "Give an ambiguous document an audience/purpose banner "
        "(\"> **Audience:** ... **Purpose:** ...\").",
        "minor",
    ),
    # Cross-referencing
    _rule(
        "STYLE-REF-01",
        "style",
        "Cross-reference instead of restating",
        "Link to the canonical section or anchor with descriptive link text "
        "(never \"click here\"); shared rules are linked, never copied.",
    ),
    # Code and commands
    _rule(
        "STYLE-CODE-01",
        "style",
        "Fenced blocks carry a language; commands are runnable",
        "Fence code blocks with a language, show commands exactly as they run, "
        "and mark placeholders as <placeholder>; identifiers, paths and flags "
        "stay in inline code.",
    ),
    # Enumerations
    _rule(
        "STYLE-ENUM-01",
        "style",
        "Tables for parallel facts, lists for sets, numbers for steps",
        "Use a table for more than three parallel facts, a list for sets, and "
        "a numbered list for ordered steps.",
        "minor",
    ),
    # Terminology
    _rule(
        "STYLE-TERM-01",
        "style",
        "Define acronyms and keep one term per concept",
        "Define an acronym at first use, use one term per concept, and avoid "
        "marketing adjectives.",
        "minor",
    ),
    # Comments versus docs
    _rule(
        "STYLE-DOCS-01",
        "style",
        "Comments carry why, code carries how",
        "Write code comments for the why (rationale, invariants, constraints, "
        "hazards), never to narrate the mechanics of the next few lines.",
    ),
    # Time and versions
    _rule(
        "STYLE-TIME-01",
        "style",
        "Absolute ISO dates and explicit versions",
        "Use absolute ISO dates and explicit versions; avoid \"recently\" or "
        "\"currently\" without a version or date.",
        "minor",
    ),
    # Metadata
    _rule(
        "STYLE-META-01",
        "style",
        "Developer references carry a metadata banner",
        "Developer references in docs/dev/ carry Audience, Purpose and "
        "Contract-owner metadata lines.",
        "minor",
    ),
    # Forbidden patterns
    _rule(
        "STYLE-FORB-01",
        "style",
        "Forbidden documentation patterns",
        "No duplicated blocks, stale screenshots, TODO-only sections, or "
        "undefined jargon.",
    ),
    # Layout
    _rule(
        "LAYOUT-01",
        "layout",
        "README.md is the single entry hub",
        "The root README.md is the entry point: purpose, quick start, "
        "capability table and links to the user and developer doc hubs.",
        "critical",
    ),
    _rule(
        "LAYOUT-02",
        "layout",
        "One canonical in-repo file per topic",
        "Docs live in-repo next to the code they describe; each fact has one "
        "canonical file, Markdown only.",
    ),
    _rule(
        "LAYOUT-03",
        "layout",
        "File naming convention",
        "Use kebab-case .md names: <topic>-reference.md for developer "
        "reference, <feature>.md for user guides; date prefixes only on ADRs.",
        "minor",
    ),
    _rule(
        "LAYOUT-04",
        "layout",
        "Documentation tree depth",
        "Keep docs within two directory levels under docs/; a sub-directory "
        "README.md is allowed only for a genuine sub-hub.",
        "minor",
    ),
    _rule(
        "LAYOUT-05",
        "layout",
        "Every document reachable from README within two hops",
        "Every project document is reachable from the root README.md within "
        "two link hops; an orphan or misplaced doc is a finding.",
        "major",
    ),
    _rule(
        "LAYOUT-06",
        "layout",
        "Relative in-repository links only",
        "Links are relative: never absolute paths, machine-local paths or "
        "file:// URLs.",
        "major",
    ),
    _rule(
        "LAYOUT-07",
        "layout",
        "Local assets live under docs/assets/",
        "Images and diagrams live under docs/assets/ with relative references; "
        "no binaries in the repository root.",
        "minor",
    ),
    _rule(
        "LAYOUT-08",
        "layout",
        "Skill documentation location",
        "A skill lives at skill/<name>/SKILL.md with its developer reference "
        "at docs/dev/<name>-skill-reference.md.",
        "minor",
    ),
    # Required documentation — per capability
    _rule(
        "REQ-CAP-01",
        "required",
        "User-facing entry for every capability",
        "Every user-visible capability has a user-facing entry reachable from "
        "README.md covering what it does, when to use it, a worked example, "
        "required configuration and failure modes.",
        "critical",
    ),
    _rule(
        "REQ-CAP-02",
        "required",
        "README capability-table bullet per capability",
        "README.md carries a capability-table bullet linking to the "
        "capability's user-facing entry.",
        "major",
    ),
    _rule(
        "REQ-CAP-03",
        "required",
        "Developer reference for every capability",
        "Each capability has a developer reference in docs/dev/ covering "
        "behaviour, invariants, key files, extension points and errors/exit "
        "codes; light detail may defer to commented code.",
        "major",
    ),
    _rule(
        "REQ-CAP-04",
        "required",
        "CHANGELOG entries are generated, not hand-written",
        "The CHANGELOG entry is generated by the release process; duplicating "
        "it by hand is a finding.",
        "minor",
    ),
    # Required documentation — per project
    _rule(
        "REQ-PROJ-01",
        "required",
        "README.md exists",
        "The project has a root README.md.",
        "critical",
    ),
    _rule(
        "REQ-PROJ-02",
        "required",
        "Getting-started documentation exists",
        "The project documents getting started (or records an explicit waiver "
        "with a reason).",
        "major",
    ),
    _rule(
        "REQ-PROJ-03",
        "required",
        "Configuration reference exists",
        "The project documents its configuration (or records an explicit "
        "waiver with a reason).",
        "major",
    ),
    _rule(
        "REQ-PROJ-04",
        "required",
        "Contributing guide exists",
        "The project documents how to contribute (or records an explicit "
        "waiver with a reason).",
        "major",
    ),
    _rule(
        "REQ-PROJ-05",
        "required",
        "Architecture overview exists",
        "The project documents its architecture (or records an explicit "
        "waiver with a reason).",
        "major",
    ),
    _rule(
        "REQ-PROJ-06",
        "required",
        "Release process exists",
        "The project documents its release process (or records an explicit "
        "waiver with a reason).",
        "major",
    ),
    _rule(
        "REQ-PROJ-07",
        "required",
        "Security and secret-handling statement when secrets are involved",
        "When the project handles secrets or credentials, it carries a "
        "security/secret-handling statement (or records an explicit waiver).",
        "major",
    ),
    _rule(
        "REQ-PROJ-08",
        "required",
        "Terminology or glossary for project acronyms",
        "When the project uses its own acronyms, it carries a terminology or "
        "glossary section (or records an explicit waiver).",
        "minor",
    ),
)

#: Lookup of baseline rules by id.
BASELINE_RULE_IDS: tuple[str, ...] = tuple(r.id for r in BASELINE_RULES)

#: Which documentation-layout categories the skill checks.
DEFAULT_LAYOUT: dict[str, Any] = {
    "entry_point": "README.md",
    "max_docs_depth": 2,
    "max_link_hops": 2,
    "locations": [
        {
            "id": "readme",
            "pattern": "README.md",
            "audience": "both",
            "holds": "Purpose, quick start, capability table, doc hub links, licence.",
        },
        {
            "id": "user-docs",
            "pattern": "docs/*.md",
            "audience": "user",
            "holds": "Getting started, usage per feature, configuration, FAQ, troubleshooting.",
        },
        {
            "id": "developer-docs",
            "pattern": "docs/dev/*.md",
            "audience": "developer",
            "holds": "<skill-or-subsystem>-reference.md, architecture.md, contributing.md, release-process.md.",
        },
        {
            "id": "adr",
            "pattern": "docs/dev/adr/*.md",
            "audience": "developer",
            "holds": "Decision records — immutable once accepted; superseded by a new record.",
        },
        {
            "id": "skills",
            "pattern": "skill/<name>/SKILL.md",
            "audience": "both",
            "holds": "A skill's own instructions; its developer reference lives in docs/dev/<name>-skill-reference.md.",
        },
        {
            "id": "assets",
            "pattern": "docs/assets/",
            "audience": "both",
            "holds": "Images/diagrams referenced relatively; no binaries in the root.",
        },
    ],
}

#: Project-level required documents: id -> id of the rule that judges it.
REQUIRED_PROJECT_DOCS: tuple[dict[str, str], ...] = (
    {"id": "readme", "rule": "REQ-PROJ-01", "path": "README.md"},
    {"id": "getting-started", "rule": "REQ-PROJ-02", "topic": "getting-started"},
    {"id": "configuration", "rule": "REQ-PROJ-03", "topic": "configuration"},
    {"id": "contributing", "rule": "REQ-PROJ-04", "topic": "contributing"},
    {"id": "architecture", "rule": "REQ-PROJ-05", "topic": "architecture"},
    {"id": "release-process", "rule": "REQ-PROJ-06", "topic": "release-process"},
    {"id": "security", "rule": "REQ-PROJ-07", "topic": "security"},
    {"id": "terminology", "rule": "REQ-PROJ-08", "topic": "terminology"},
)

#: Per-capability obligations, in report order.
CAPABILITY_OBLIGATIONS: tuple[str, ...] = (
    "user-entry",
    "readme-capability-bullet",
    "developer-reference",
    "changelog",
)


@dataclass(frozen=True)
class RuleSet:
    """Merged baseline + project-extension rules for one review."""

    rules: Mapping[str, StyleRule]
    layout: Mapping[str, Any]
    required_project_docs: tuple[Mapping[str, Any], ...]
    capability_obligations: tuple[str, ...]
    allow_duplicates: tuple[Mapping[str, str], ...] = ()
    not_applicable: Mapping[str, str] = field(default_factory=dict)
    extra_stages: tuple[Mapping[str, Any], ...] = ()
    prefix: str | None = None
    postfix: str | None = None
    extension_present: bool = False

    def rule(self, rule_id: str) -> StyleRule:
        return self.rules[rule_id]

    def as_dict(self) -> dict[str, Any]:
        return {
            "rules": {
                rid: {
                    "id": r.id,
                    "category": r.category,
                    "title": r.title,
                    "description": r.description,
                    "severity": r.severity,
                }
                for rid, r in self.rules.items()
            },
            "layout": self.layout,
            "required_project_docs": list(self.required_project_docs),
            "capability_obligations": list(self.capability_obligations),
            "allow_duplicates": list(self.allow_duplicates),
            "not_applicable": dict(self.not_applicable),
            "extra_stages": list(self.extra_stages),
        }


def baseline_rules() -> dict[str, StyleRule]:
    """Return a fresh ``{rule_id: StyleRule}`` map of the baseline rules."""
    return {r.id: r for r in BASELINE_RULES}


def _check_forbidden_keys(value: Any, path: str = "extension") -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            name = str(key).lower()
            if name in FORBIDDEN_EXTENSION_KEYS:
                raise StyleExtensionError(
                    f"Extension key {path}.{key} is forbidden: an extension may add "
                    "or override project conventions but can never remove, disable "
                    "or weaken a baseline rule."
                )
            _check_forbidden_keys(child, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for i, child in enumerate(value):
            _check_forbidden_keys(child, f"{path}[{i}]")


def _coerce_rule(raw: Any) -> StyleRule:
    if not isinstance(raw, Mapping):
        raise StyleExtensionError(f"Style rule must be an object, got {raw!r}")
    rule_id = str(raw.get("id", "")).strip()
    if not rule_id:
        raise StyleExtensionError("Style rule is missing its stable 'id'")
    severity = str(raw.get("severity", "major")).lower()
    if severity not in SEVERITY_RANK:
        raise StyleExtensionError(
            f"Style rule {rule_id} has unknown severity {raw.get('severity')!r}; "
            f"expected one of {', '.join(SEVERITIES)}"
        )
    return StyleRule(
        id=rule_id,
        category=str(raw.get("category", "style")),
        title=str(raw.get("title", rule_id)),
        description=str(raw.get("description", "")),
        severity=severity,
    )


def _validate_duplicate_allowlist(entries: Any) -> tuple[Mapping[str, str], ...]:
    result: list[Mapping[str, str]] = []
    if entries is None:
        return ()
    if not isinstance(entries, (list, tuple)):
        raise StyleExtensionError("allow_duplicates must be a list")
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise StyleExtensionError("allow_duplicates entries must be objects")
        reason = str(entry.get("reason", "")).strip()
        if not reason:
            raise StyleExtensionError(
                "allow_duplicates entry carries no 'reason'; an intentional "
                "duplicate must record why it is allowed"
            )
        if not entry.get("file") and not entry.get("heading"):
            raise StyleExtensionError(
                "allow_duplicates entry must name a 'file' or 'heading'"
            )
        result.append({str(k): str(v) for k, v in entry.items()})
    return tuple(result)


def _validate_not_applicable(entries: Any) -> dict[str, str]:
    result: dict[str, str] = {}
    if entries is None:
        return result
    if isinstance(entries, Mapping):
        entries = [
            {"id": k, "reason": v} for k, v in entries.items()
        ] if all(isinstance(v, str) for v in entries.values()) else entries
    if not isinstance(entries, (list, tuple)):
        raise StyleExtensionError(
            "not_applicable must be a list of {id, reason} objects"
        )
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise StyleExtensionError("not_applicable entries must be objects")
        ident = str(entry.get("id", "")).strip()
        reason = str(entry.get("reason", "")).strip()
        if not ident or not reason:
            raise StyleExtensionError(
                "not_applicable entry requires both 'id' and a non-empty 'reason'"
            )
        result[ident] = reason
    return result


def _merge_rule(
    rules: dict[str, StyleRule], incoming: StyleRule, *, baseline: Mapping[str, StyleRule]
) -> None:
    existing = baseline.get(incoming.id) or rules.get(incoming.id)
    if existing is not None:
        if SEVERITY_RANK[incoming.severity] < SEVERITY_RANK[existing.severity]:
            raise StyleExtensionError(
                f"Extension weakens rule {incoming.id}: severity "
                f"{incoming.severity!r} is below the baseline "
                f"{existing.severity!r}. An extension may add or override a "
                "project convention, never weaken a baseline rule."
            )
    rules[incoming.id] = incoming


def merge_rules(
    extension_data: Mapping[str, Any] | None = None,
    *,
    prefix: str | None = None,
    postfix: str | None = None,
    extension_present: bool = False,
) -> RuleSet:
    """Merge baseline rules with project-extension data.

    Absence (``None`` or ``{}``) is a no-op and yields the baseline rule set.
    """
    data: Mapping[str, Any] = extension_data or {}
    if not isinstance(data, Mapping):
        raise StyleExtensionError("extension data must be a JSON object")
    _check_forbidden_keys(data)

    baseline = baseline_rules()
    rules = dict(baseline)

    # 1. Added (or overriding) rules.
    incoming_rules = data.get("style_rules") or data.get("rules") or []
    if not isinstance(incoming_rules, (list, tuple)):
        raise StyleExtensionError("style_rules must be a list of rule objects")
    for raw in incoming_rules:
        _merge_rule(rules, _coerce_rule(raw), baseline=baseline)

    # 2. Explicit overrides of existing rules: never weaken severity.
    overrides = data.get("style_overrides") or {}
    if not isinstance(overrides, Mapping):
        raise StyleExtensionError("style_overrides must be an object")
    for rule_id, patch in overrides.items():
        if rule_id not in rules:
            raise StyleExtensionError(
                f"style_overrides names unknown rule {rule_id!r}"
            )
        if not isinstance(patch, Mapping):
            raise StyleExtensionError(
                f"style_overrides.{rule_id} must be an object"
            )
        base = rules[rule_id]
        severity = str(patch.get("severity", base.severity)).lower()
        if severity not in SEVERITY_RANK:
            raise StyleExtensionError(
                f"style_overrides.{rule_id} has unknown severity {severity!r}"
            )
        origin = baseline.get(rule_id, base)
        if SEVERITY_RANK[severity] < SEVERITY_RANK[origin.severity]:
            raise StyleExtensionError(
                f"style_overrides.{rule_id} weakens severity "
                f"{origin.severity!r} to {severity!r}, which an extension may "
                "not do"
            )
        rules[rule_id] = StyleRule(
            id=base.id,
            category=str(patch.get("category", base.category)),
            title=str(patch.get("title", base.title)),
            description=str(patch.get("description", base.description)),
            severity=severity,
        )

    # 3. Layout: project conventions override/add locations by id.
    layout: dict[str, Any] = {
        "entry_point": DEFAULT_LAYOUT["entry_point"],
        "max_docs_depth": DEFAULT_LAYOUT["max_docs_depth"],
        "max_link_hops": DEFAULT_LAYOUT["max_link_hops"],
        "locations": [dict(loc) for loc in DEFAULT_LAYOUT["locations"]],
    }
    layout_ext = data.get("layout") or {}
    if not isinstance(layout_ext, Mapping):
        raise StyleExtensionError("layout must be an object")
    for key, value in layout_ext.items():
        if key == "locations":
            if not isinstance(value, (list, tuple)):
                raise StyleExtensionError("layout.locations must be a list")
            by_id = {str(loc.get("id")): dict(loc) for loc in layout["locations"]}
            order = [str(loc.get("id")) for loc in layout["locations"]]
            for loc in value:
                if not isinstance(loc, Mapping) or not loc.get("id"):
                    raise StyleExtensionError(
                        "layout.locations entries must be objects carrying an 'id'"
                    )
                loc_id = str(loc["id"])
                if loc_id in by_id:
                    by_id[loc_id].update(dict(loc))
                else:
                    by_id[loc_id] = dict(loc)
                    order.append(loc_id)
            layout["locations"] = [by_id[i] for i in order]
        else:
            layout[key] = value

    # 4. Required project docs: add or override, never drop.
    required_docs = [dict(entry) for entry in REQUIRED_PROJECT_DOCS]
    required_ext = data.get("required_project_docs") or []
    if not isinstance(required_ext, (list, tuple)):
        raise StyleExtensionError("required_project_docs must be a list")
    by_doc_id = {entry["id"]: entry for entry in required_docs}
    for entry in required_ext:
        if not isinstance(entry, Mapping) or not entry.get("id"):
            raise StyleExtensionError(
                "required_project_docs entries must be objects carrying an 'id'"
            )
        doc_id = str(entry["id"])
        if entry.get("required") is False and doc_id in by_doc_id:
            raise StyleExtensionError(
                f"required_project_docs may not mark baseline document "
                f"{doc_id!r} as not required; record a waiver instead"
            )
        if doc_id in by_doc_id:
            by_doc_id[doc_id].update(dict(entry))
        else:
            new_entry = dict(entry)
            new_entry.setdefault("rule", "REQ-PROJ-01")
            required_docs.append(new_entry)
            by_doc_id[doc_id] = new_entry

    obligations = list(CAPABILITY_OBLIGATIONS)
    ob_ext = data.get("capability_obligations") or []
    if not isinstance(ob_ext, (list, tuple)):
        raise StyleExtensionError("capability_obligations must be a list")
    for entry in ob_ext:
        if isinstance(entry, Mapping):
            if entry.get("required") is False and entry.get("id") in obligations:
                raise StyleExtensionError(
                    "capability_obligations may not make a baseline obligation "
                    "optional"
                )
            ident = str(entry.get("id", ""))
        else:
            ident = str(entry)
        if ident and ident not in obligations:
            obligations.append(ident)

    extra_stages: list[Mapping[str, Any]] = []
    stages_ext = data.get("extra_stages") or []
    if not isinstance(stages_ext, (list, tuple)):
        raise StyleExtensionError("extra_stages must be a list")
    for entry in stages_ext:
        if not isinstance(entry, Mapping) or not entry.get("id"):
            raise StyleExtensionError(
                "extra_stages entries must be objects carrying an 'id'"
            )
        extra_stages.append(dict(entry))

    return RuleSet(
        rules=rules,
        layout=layout,
        required_project_docs=tuple(required_docs),
        capability_obligations=tuple(obligations),
        allow_duplicates=_validate_duplicate_allowlist(data.get("allow_duplicates")),
        not_applicable=_validate_not_applicable(data.get("not_applicable")),
        extra_stages=tuple(extra_stages),
        prefix=prefix,
        postfix=postfix,
        extension_present=extension_present or bool(data),
    )


def build_rule_set(extension: Any | None = None) -> RuleSet:
    """Build a :class:`RuleSet` from a shared ``SkillExtension`` or raw mapping.

    ``None`` and an absent extension are both a no-op (baseline only).
    """
    if extension is None:
        return merge_rules(None)
    if isinstance(extension, Mapping):
        return merge_rules(extension, extension_present=bool(extension))
    data = getattr(extension, "data", None) or None
    return merge_rules(
        data,
        prefix=getattr(extension, "prefix", None),
        postfix=getattr(extension, "postfix", None),
        extension_present=bool(getattr(extension, "present", False)),
    )


def load_rule_set(project_root: str | Path, loader: Any | None = None) -> RuleSet:
    """Load and merge the project-local extension for the doc-review skill.

    ``loader`` is injectable for tests; the default uses the shared resolver
    in ``skill/shared/skill_extensions.py``.
    """
    if loader is not None:
        return build_rule_set(loader(SKILL_NAME, project_root))
    from shared.skill_extensions import load_extension

    return build_rule_set(load_extension(SKILL_NAME, project_root))
