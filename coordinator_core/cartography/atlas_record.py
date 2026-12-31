"""
coordinator_core.cartography.atlas_record — RECORDED architecture-atlas parser.

Purpose: parses the RECORDED state of `docs/architecture/file-index.md` (the
mapping rule and its `## Directory → system` package table) plus the
RECORDED per-system `files:` fingerprints from `docs/architecture/systems/
<system>.md` frontmatter, into a frozen, in-memory mapping. This artifact
answers "what does the atlas CLAIM is catalogued?" — it is authoritative
about what the atlas *claims*, NEVER about what the repo *is*. A doc/tree
disagreement discovered via this module is drift to report, not evidence
the repo is wrong; see the plan's "Decision" section for why file-index.md
is not a custody surface in the DR-236 sense.

The mapping rule and package table are parsed from `file-index.md`'s
recorded prose/tables, not recomputed from a live tree walk — `last_mapped`
freezes the reference point a consumer compares against
(coordinator_core.cartography.churn.compare_against_recorded_atlas).

Rules 2-9 (including 8a), 11-14 are hardcoded here from the recorded table's literal
text (docs/architecture/file-index.md:23-37) — they do not vary run to run
without a doc edit, and parsing free-form English glob prose out of a
markdown table cell for those rows would add fragility with no benefit. Only
rule 10's `<pkg>` -> system table is actually scanned out of the doc body
(`package_systems`), since that table's membership is the part expected to
grow over time.

Spec backlink: pln-cartography-churn-emergent-det-8f59ce
§ chunk C2 (atlas_record — parse and expand file-index.md's recorded mapping
rule into a frozen catalogued set); § "Decision — source of the catalogued
set" (ruled: derive from the artifact, not the mapping-rule implementation).

Negative-spec:
  - Does NOT walk the live tree or shell out to git — `load_recorded_atlas`
    reads exactly two things: file-index.md and systems/*.md, both under the
    given root. `parse_recorded_atlas` reads nothing at all.
    `expand_recorded_mapping` takes an already-enumerated
    tracked-path list from the caller; it never calls git itself, keeping it
    independently testable without a git fixture.
  - Does NOT raise on a missing/unreadable/unparseable atlas — always
    returns a RecordedAtlas, with `error=ATLAS_UNREADABLE` and a non-empty
    `error_detail` on failure (AC8): an explicit discriminated failure,
    never a silently-empty mapping mistaken for "fully catalogued".
  - Does NOT reconcile `systems/cartography.md`'s recorded `files: 7` against
    file-index.md's remaining-systems table's `8` — both are recorded state;
    the system page is preferred as the fingerprint source of record per
    file-index.md's own "Recomputing the fingerprints" section, and the
    inconsistency is left exactly as recorded, not "fixed" here.
  - Does NOT extend, import, or reuse coordinator_core.cartography.file_index
    — that module answers an unordered, unfiltered, all-tracked-files
    question; this module answers the recorded, ordered, filtered one.
  - Does NOT hand-edit or regenerate file-index.md / systems/*.md — those
    are generated substrate, read-only from this module's perspective.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence

ATLAS_UNREADABLE = "atlas_unreadable"
#: File parsed (readable, `## Directory → system` section found) but the
#: rule-10 package table scan yielded zero packages because the section
#: itself was not found — distinct from ATLAS_UNREADABLE (file missing or
#: unparseable) and from a genuinely-empty-but-valid atlas (section found,
#: table deliberately empty).
ATLAS_PARSED_ZERO_RULES = "atlas_parsed_zero_rules"

_FILE_INDEX_RELPATH = "docs/architecture/file-index.md"
_SYSTEMS_DIR_RELPATH = "docs/architecture/systems"
ORDERED_PREFIX_HEADING = "## Directory → system rules"
_ORDERED_PREFIX_ROW = re.compile(r"^\|\s*(\d+)\s*\|\s*`([\w./-]+/)`\s*\|\s*([\w-]+)\s*\|\s*$")
_PREFIX_TABLE_EXCLUDED_DIRS = frozenset({"tests", "test", "__pycache__", "node_modules", "dist"})

#: Basenames the recorded input filter excludes outright (rule verbatim from
#: file-index.md:19-21).
_EXCLUDED_BASENAME_PATTERNS = (
    re.compile(r"^test_.*"),
    re.compile(r".*_test\.py$"),
    re.compile(r"^conftest\.py$"),
    re.compile(r".*\.test\.js$"),
    # `scratch_*.py` -- self-declared throwaway probes (e.g.
    # `scratch_check_forwarders.py`'s own header: "Not part of the
    # deliverable -- safe to delete"), same non-source class as the
    # `state/**` residue file-index.md's own "Non-system paths" section
    # already carves out. Added 2026-08-26.
    re.compile(r"^scratch_.*\.py$"),
)

_EXCLUDED_BASENAME = re.compile("|".join(f"(?:{p.pattern})" for p in _EXCLUDED_BASENAME_PATTERNS))

#: Path-prefix directories the recorded input filter excludes outright.
#: `docs/plans/` and `docs/problems/` hold session-authored falsifiers, repros
#: and one-shot migration scripts (same class as `docs/research/`, as are the
#: one-off helpers under `docs/design/` and `docs/handoff-support/`); `setup/dist/`
#: is the OSS publish payload (same class as `dist/`, `pip/`).
_EXCLUDED_DIR_PREFIXES = (
    "archive/",
    "tasks/",
    "dist/",
    "pip/",
    "docs/research/",
    "docs/plans/",
    "docs/problems/",
    "docs/design/",
    "docs/handoff-support/",
    "setup/dist/",
)

#: Rules 2-9 and 8a — literal, hardcoded from file-index.md:26-36. Rule 1
#: (state/**, not a system) and rules 10-12 are handled specially in
#: recorded_system_for_path / _build_rules, not listed here.
_HARDCODED_RULE_SPECS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("coordinator/", "bin/"), "operator-cli"),
    (("scripts/",), "install-substrate"),
    (("coordinator_core/ops/emit/",), "emit-engine"),
    (("coordinator_core/ops/ceremony/",), "ceremony-ops"),
    (("coordinator_core/ops/fleet/",), "fleet-ops"),
    (("coordinator_core/ops/session/",), "session-ops"),
    (("coordinator_core/ops/docgen/",), "docgen"),
    (("coordinator_core/ops/dispatch_emit/",), "dispatch-emit"),
    (("coordinator_core/ops/",), "ops-flat"),
)

#: Rules 13-16 — CI glue that gates the cockpit-contract release tag; repo-root plugin file; the Rust engine with its
#: proof machine; the function-hook plugins. Appended after rule 12 so they never shadow a lower-ordinal rule.
_TRAILING_RULE_SPECS: tuple[tuple[tuple[str, ...], str], ...] = (
    ((".github/scripts/",), "contract-schemas"),
    (("drive_root_write_guard.py",), "install-substrate"),
    (("crates/", "proof/"), "native-engine"),
    (("hooks-module/",), "hooks"),
)

_ASSEMBLER_SUFFIXES = ("_assemble", "_complete")


@dataclass(frozen=True)
class MappingRule:
    """One ordered row of the recorded mapping rule (file-index.md:23-37).

    Attributes:
        ordinal: 1-based rule number, matching the recorded table's `#`
            column — first-match-wins over ascending ordinal.
        patterns: path-prefix patterns this rule matches (e.g.
            ``("coordinator_core/ops/emit/",)``). Rule 10 and 11 are
            represented with a synthetic marker pattern; see
            ``recorded_system_for_path`` for how they are actually applied.
        system: the system name this rule maps to, or ``None`` when the rule
            matches but names no system (rule 1: "not a system").
    """

    ordinal: int
    patterns: tuple[str, ...]
    system: str | None


@dataclass(frozen=True)
class RecordedAtlas:
    """The frozen, RECORDED architecture-atlas state — never a live re-read.

    Attributes:
        last_mapped: the `last_mapped` stamp from file-index.md's frontmatter
            (e.g. ``"2026-08-06"``), or ``None`` on failure.
        rules: ordered mapping rules, first-match-wins.
        package_systems: ``<pkg>`` -> system name, for rule 10
            (``coordinator_core/<pkg>/**``), scanned out of the recorded
            `## Directory → system` body.
        system_files: system -> RECORDED file count, sourced from each
            `docs/architecture/systems/<system>.md` page's `files:`
            frontmatter key (the fingerprint source of record per
            file-index.md's "Recomputing the fingerprints" section).
        error: ``None`` on success, else ``ATLAS_UNREADABLE`` (file missing or
            unparseable) or ``ATLAS_PARSED_ZERO_RULES`` (file readable but the
            `## Directory → system` section was not found, so the rule-10
            package table could not be scanned at all).
        error_detail: human-readable failure reason when ``error`` is set,
            else ``None``.
    """

    last_mapped: str | None
    rules: tuple[MappingRule, ...]
    package_systems: dict[str, str]
    system_files: dict[str, int]
    error: str | None
    error_detail: str | None
    ordered_prefix_table: bool = False


def _empty_atlas(detail: str) -> RecordedAtlas:
    return RecordedAtlas(
        last_mapped=None,
        rules=(),
        package_systems={},
        system_files={},
        error=ATLAS_UNREADABLE,
        error_detail=detail,
    )


def _parse_last_mapped(text: str) -> str | None:
    match = re.search(r"^last_mapped:\s*(\S+)\s*$", text, re.MULTILINE)
    if not match:
        return None
    return match.group(1).strip().strip('"').strip("'")


def _parse_package_systems(text: str) -> tuple[dict[str, str], bool]:
    """Scan the `## Directory → system` body for `coordinator_core/<pkg>/`
    tokens, attributing each to the enclosing `###` section heading, plus
    the `### The remaining systems` table rows (per EM decision, binding for
    this chunk).

    Returns ``(package_systems, section_found)`` — ``section_found`` is
    ``False`` when the `## Directory → system` heading itself is absent from
    the doc (a malformed/rewritten atlas), distinct from the heading being
    present with a table that is legitimately empty.
    """
    package_systems: dict[str, str] = {}

    section_match = re.search(
        r"^## Directory → system\s*$(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL
    )
    if not section_match:
        return package_systems, False
    body = section_match.group(1)

    pkg_token_re = re.compile(r"`coordinator_core/([A-Za-z0-9_]+)/")

    # Per-###-section attribution (rule text + tables under each heading,
    # excluding "The remaining systems", handled separately below).
    heading_re = re.compile(r"^### (.+?)\s*$", re.MULTILINE)
    headings = list(heading_re.finditer(body))
    for idx, heading_match in enumerate(headings):
        heading_text = heading_match.group(1)
        if heading_text.strip() == "The remaining systems":
            continue
        # System name is the text up to the first " — " / " -- " / em-dash.
        system_name = re.split(r"\s+—\s+|\s+--\s+", heading_text, maxsplit=1)[0].strip()
        start = heading_match.end()
        end = headings[idx + 1].start() if idx + 1 < len(headings) else len(body)
        section_body = body[start:end]
        for pkg_match in pkg_token_re.finditer(section_body):
            package_systems[pkg_match.group(1)] = system_name

    # "The remaining systems" table: | System | Directories | Files | Lines |
    remaining_match = re.search(
        r"^### The remaining systems\s*$(.*?)(?=^## |\Z)", body, re.MULTILINE | re.DOTALL
    )
    if remaining_match:
        remaining_body = remaining_match.group(1)
        for line in remaining_body.splitlines():
            stripped = line.strip()
            if not stripped.startswith("|") or stripped.startswith("|---"):
                continue
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) < 2:
                continue
            system_cell, directories_cell = cells[0], cells[1]
            if system_cell.lower() == "system":
                continue
            for pkg_match in pkg_token_re.finditer(directories_cell):
                package_systems[pkg_match.group(1)] = system_cell

    return package_systems, True


def _build_rules(package_systems: dict[str, str]) -> tuple[MappingRule, ...]:
    # `ordinal` is list position; past rule 8a it is one more than the file-index rule number.
    rules: list[MappingRule] = [MappingRule(ordinal=1, patterns=("state/",), system=None)]
    ordinal = 2
    for patterns, system in _HARDCODED_RULE_SPECS:
        rules.append(MappingRule(ordinal=ordinal, patterns=patterns, system=system))
        ordinal += 1
    # Rule 10 — represented with a synthetic marker; actual dispatch happens
    # in recorded_system_for_path via package_systems.
    rules.append(MappingRule(ordinal=ordinal, patterns=("coordinator_core/<pkg>/",), system=None))
    ordinal += 1
    # Rule 11 — assemblers, synthetic marker (suffix-based, not prefix-based).
    rules.append(MappingRule(ordinal=ordinal, patterns=("coordinator_core/<pkg-suffix>/",), system="assemblers"))
    ordinal += 1
    # Rule 12 — flat top-level *.py.
    rules.append(MappingRule(ordinal=ordinal, patterns=("coordinator_core/*.py",), system="engine-runtime"))
    ordinal += 1
    for patterns, system in _TRAILING_RULE_SPECS:
        rules.append(MappingRule(ordinal=ordinal, patterns=patterns, system=system))
        ordinal += 1
    return tuple(rules)


def _parse_ordered_prefix_rules(text: str) -> tuple[MappingRule, ...] | None:
    lines = iter(text.splitlines())
    if not any(line.rstrip() == ORDERED_PREFIX_HEADING for line in lines):
        return None
    rules = []
    for line in lines:
        if line.startswith("## "):
            break
        match = _ORDERED_PREFIX_ROW.fullmatch(line)
        if match:
            ordinal, prefix, system = match.groups()
            if int(ordinal) != len(rules) + 1:
                raise ValueError("ordered prefix table has a missing or out-of-order rule")
            rules.append(MappingRule(int(ordinal), (prefix,), system))
        elif re.match(r"^\|\s*\d", line):
            raise ValueError("invalid ordered prefix rule")
    if not rules:
        raise ValueError("ordered prefix table has no rules")
    return tuple(rules)


def load_recorded_atlas(root: str | Path) -> RecordedAtlas:
    """Parse the RECORDED atlas from ``<root>/docs/architecture/``.

    Reads ``file-index.md`` for ``last_mapped``, the rule ordering, and the
    rule-10 package table, and each ``systems/<system>.md`` page's `files:`
    frontmatter for ``system_files``. Never raises — an unreadable, missing,
    or unparseable atlas yields ``error=ATLAS_UNREADABLE`` with a non-empty
    ``error_detail`` and empty ``rules``/``package_systems``/``system_files``
    (AC8).
    """
    try:
        root_path = Path(root)
        file_index_path = root_path / _FILE_INDEX_RELPATH
        if not file_index_path.is_file():
            return _empty_atlas(f"missing atlas file: {file_index_path}")

        text = file_index_path.read_text(encoding="utf-8")
        systems_dir = root_path / _SYSTEMS_DIR_RELPATH
        page_texts = (
            [p.read_text(encoding="utf-8") for p in sorted(systems_dir.glob("*.md"))]
            if systems_dir.is_dir()
            else []
        )
    except Exception as exc:  # noqa: BLE001
        return _empty_atlas(f"failed to parse atlas: {exc}")
    return parse_recorded_atlas(text, page_texts, source=str(file_index_path))


def parse_page_fingerprint(page_text: str) -> tuple[str, int] | None:
    """`(system, files)` recorded by one system page, or None when it lacks either key."""
    system_match = re.search(r"^system:\s*(\S+)\s*$", page_text, re.MULTILINE)
    files_match = re.search(r"^files:\s*(\d+)\s*$", page_text, re.MULTILINE)
    if not (system_match and files_match):
        return None
    return system_match.group(1).strip(), int(files_match.group(1))


def parse_recorded_atlas(
    file_index_text: str, page_texts: Sequence[str], *, source: str = _FILE_INDEX_RELPATH
) -> RecordedAtlas:
    """`load_recorded_atlas` over already-read text (a commit's blobs); never raises.

    `source` names the file-index in `error_detail`.
    """
    try:
        text = file_index_text.replace("\r\n", "\n")
        last_mapped = _parse_last_mapped(text)
        ordered_rules = _parse_ordered_prefix_rules(text)
        if ordered_rules is None:
            package_systems, section_found = _parse_package_systems(text)
            rules = _build_rules(package_systems)
        else:
            package_systems, section_found = {}, True
            rules = ordered_rules

        system_files: dict[str, int] = dict(
            fingerprint for fingerprint in map(parse_page_fingerprint, page_texts) if fingerprint
        )

        if not section_found:
            return RecordedAtlas(
                last_mapped=last_mapped,
                rules=rules,
                package_systems=package_systems,
                system_files=system_files,
                error=ATLAS_PARSED_ZERO_RULES,
                error_detail=(
                    f"{source} parsed but no '## Directory → system' "
                    "section was found; zero rule-10 packages extracted"
                ),
            )

        return RecordedAtlas(
            last_mapped=last_mapped,
            rules=rules,
            package_systems=package_systems,
            system_files=system_files,
            error=None,
            error_detail=None,
            ordered_prefix_table=ordered_rules is not None,
        )
    except Exception as exc:  # noqa: BLE001
        return _empty_atlas(f"failed to parse atlas: {exc}")


def is_source_candidate(relpath: str) -> bool:
    """The recorded input filter (file-index.md:19-21), applied to one path.

    `.py`/`.js` only, excluding ``archive/``, ``tasks/``, ``dist/``,
    ``pip/``, ``docs/research/``, ``docs/plans/``, ``docs/problems/``,
    ``docs/design/``, ``docs/handoff-support/``, ``setup/dist/``, and excluding any file whose basename is ``test_*``,
    ``*_test.py``, ``conftest.py``, ``*.test.js``, or whose path contains
    ``/tests/``.
    """
    normalized = relpath.replace("\\", "/").lstrip("/")
    if not (normalized.endswith(".py") or normalized.endswith(".js")):
        return False
    for prefix in _EXCLUDED_DIR_PREFIXES:
        if normalized == prefix.rstrip("/") or normalized.startswith(prefix):
            return False
    if "/tests/" in f"/{normalized}/":
        return False
    basename = normalized.rsplit("/", 1)[-1]
    for pattern in _EXCLUDED_BASENAME_PATTERNS:
        if pattern.match(basename):
            return False
    return True


def mapped_path_prefixes(atlas: RecordedAtlas) -> tuple[str, ...]:
    """The literal directories and files outside which no rule of `atlas` names a system.

    Sorted, without trailing slashes, and with no entry nested inside another.
    """
    found: set[str] = set()
    for rule in atlas.rules:
        if rule.ordinal == 1 and not atlas.ordered_prefix_table:
            continue
        for pattern in rule.patterns:
            found.add(re.split(r"[<*]", pattern, maxsplit=1)[0].rstrip("/"))
    kept: list[str] = []
    for prefix in sorted(found):
        if not any(prefix == k or prefix.startswith(f"{k}/") for k in kept):
            kept.append(prefix)
    return tuple(kept)


def _matches_prefix(normalized: str, prefix: str) -> bool:
    stripped = prefix.rstrip("/")
    return normalized == stripped or normalized.startswith(prefix)


def recorded_system_for_path(relpath: str, atlas: RecordedAtlas) -> str | None:
    """First-match-wins system lookup over ``atlas.rules``.

    Returns the system name, ``None`` when the recorded mapping covers the
    path but names no system (rule 1), or ``None`` when no rule covers the
    path at all.
    """
    normalized = relpath.replace("\\", "/").lstrip("/")

    if atlas.ordered_prefix_table:
        normalized = normalized.removeprefix("coordinator-content-repo:")
        return next((rule.system for rule in atlas.rules if _matches_prefix(normalized, rule.patterns[0])), None)

    for rule in atlas.rules:
        if rule.ordinal == 1:
            if _matches_prefix(normalized, "state/"):
                return None
            continue

        if rule.patterns == ("coordinator_core/<pkg>/",):
            # Rule 10: coordinator_core/<pkg>/** for <pkg> in package_systems.
            core_prefix = "coordinator_core/"
            if normalized.startswith(core_prefix):
                rest = normalized[len(core_prefix):]
                if "/" in rest:
                    pkg = rest.split("/", 1)[0]
                    if pkg in atlas.package_systems:
                        return atlas.package_systems[pkg]
            continue

        if rule.patterns == ("coordinator_core/<pkg-suffix>/",):
            # Rule 11: coordinator_core/<pkg>/** where <pkg> ends _assemble/_complete.
            core_prefix = "coordinator_core/"
            if normalized.startswith(core_prefix):
                rest = normalized[len(core_prefix):]
                if "/" in rest:
                    pkg = rest.split("/", 1)[0]
                    if pkg.endswith(_ASSEMBLER_SUFFIXES):
                        return "assemblers"
            continue

        if rule.patterns == ("coordinator_core/*.py",):
            # Rule 12: coordinator_core/*.py, flat top-level only.
            core_prefix = "coordinator_core/"
            if normalized.startswith(core_prefix):
                rest = normalized[len(core_prefix):]
                if "/" not in rest and rest.endswith(".py"):
                    return rule.system
            continue

        # Rules 2-9, 8a, 13, 14: plain path-prefix patterns.
        for pattern in rule.patterns:
            if _matches_prefix(normalized, pattern):
                return rule.system

    return None


@dataclass(frozen=True)
class RecordedExpansion:
    """Live tracked-file membership under the RECORDED mapping rule.

    Attributes:
        by_system: system -> sorted tuple of live paths the recorded rule
            maps there.
        uncatalogued: sorted tuple of candidates the recorded rule maps to
            no system at all (neither rule 1's "not a system" nor any
            catalogued rule matched).
        considered_count: number of candidates that passed
            ``is_source_candidate`` — the stated denominator.
    """

    by_system: dict[str, tuple[str, ...]]
    uncatalogued: tuple[str, ...]
    considered_count: int


def expand_recorded_mapping(
    tracked: Sequence[str], atlas: RecordedAtlas
) -> RecordedExpansion:
    """Expand the recorded mapping rule over an already-enumerated path list.

    Pure — no git shell-out. Applies ``is_source_candidate`` then
    ``recorded_system_for_path`` to each candidate.
    """
    by_system: dict[str, list[str]] = {}
    uncatalogued: list[str] = []
    considered_count = 0

    for raw_path in tracked:
        relpath = raw_path.replace("\\", "/").lstrip("/")
        if atlas.ordered_prefix_table:
            components = relpath.split("/")
            if (components[0] != "coordinator" or components[-1].startswith(".")
                    or _PREFIX_TABLE_EXCLUDED_DIRS.intersection(components[1:-1])):
                continue
        elif not is_source_candidate(relpath):
            continue
        considered_count += 1

        system = recorded_system_for_path(relpath, atlas)
        if system is None:
            # Distinguish rule-1 "not a system" coverage from "no rule
            # covered this path at all" — both report as uncatalogued here,
            # since neither is a catalogued system.
            if _is_rule1_covered(relpath):
                continue
            uncatalogued.append(relpath)
            continue

        by_system.setdefault(system, []).append(relpath)

    return RecordedExpansion(
        by_system={system: tuple(sorted(paths)) for system, paths in by_system.items()},
        uncatalogued=tuple(sorted(uncatalogued)),
        considered_count=considered_count,
    )


def count_recorded_mapping(tracked: Iterable[str], atlas: RecordedAtlas) -> dict[str, int]:
    """`{system: file count}` of `expand_recorded_mapping(tracked, atlas).by_system`, deciding
    exclusion and system once per directory."""
    if atlas.ordered_prefix_table:
        expansion = expand_recorded_mapping(list(tracked), atlas)
        return {system: len(paths) for system, paths in expansion.by_system.items()}

    counts: dict[str, int] = {}
    # Keyed by suffix too: rule 12 takes a flat `.py` and not a flat `.js`.
    decided: dict[tuple[str, bool], str | None] = {}
    excluded_name = _EXCLUDED_BASENAME.match
    for path in tracked:
        if not path.endswith((".py", ".js")):
            continue
        if "\\" in path or path.startswith("/"):
            path = path.replace("\\", "/").lstrip("/")
        directory, _, name = path.rpartition("/")
        if excluded_name(name):
            continue
        key = (directory, path.endswith(".py"))
        # A root-level file can be named by a single-file rule, so it is never shared.
        if directory and key in decided:
            system = decided[key]
        else:
            system = recorded_system_for_path(path, atlas) if is_source_candidate(path) else None
            decided[key] = system
        if system is not None:
            counts[system] = counts.get(system, 0) + 1
    return counts


def _is_rule1_covered(relpath: str) -> bool:
    return _matches_prefix(relpath, "state/")
