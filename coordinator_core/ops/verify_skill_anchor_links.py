"""
coordinator_core.ops.verify_skill_anchor_links — plain module, no registered
op.

Purpose: checks that the `§ <section>` anchor citations in every skill and
command markdown file resolve — **path-directed**. Each citation names its own
target file:

    `coordinator/snippets/em-operating-doctrine.md` § How to Plan and Hand Off
    coordinator-content-repo coordinator/docs/wiki/concurrent-em-git-operations/scoped-safety-commits.md § Current Doctrine
    ~/.claude/CLAUDE.md § Engineering Defaults

For each citation the gate resolves the path THAT citation names, reads THAT
file's headings, and checks the cited section against THAT file's headings.
Invoked from `/update-docs` Phase 11h; on non-zero exit the caller surfaces to
the PM (does NOT auto-fix, does NOT halt `/update-docs`).

History: this gate previously resolved every citation against one hardcoded
file, `<plugin_root>/CLAUDE.md`. DoE retired that file on 2026-07-27 and
doctrine fanned out from a single file into a *set* of surfaces; the gate then
returned exit 2 ("could not check") on every run for a week while reading as a
mere gate failure. Path-directed resolution replaces single-file resolution;
the surface set is DoE-supplied DATA (see "The manifest" below), never a list
hardcoded here. The files scanned are likewise discovered on every run: each
`.md` file at any depth under the plugin root's `skills/` and `commands/`.

A citation names its file as a path (relative to the repo root, the plugin
root or the citing file), a `${CLAUDE_PLUGIN_ROOT}/` path, a markdown link
`[text](path.md) §`, a path followed by `(§ …)`, or a bare basename or path
tail that exactly one markdown file under the plugin root ends with. A tail
shared by two files is UNRESOLVED.
`global CLAUDE.md` is read as `~/.claude/CLAUDE.md` when the manifest aliases it.

Spec backlink: coordinator/commands/update-docs.md § Phase 11h
Origin: verify-skill-anchor-links.sh (DoE b5a4192c, 2026-07-20)

A citation is CHECKED when it was tested against the headings of the file it
names, so its result is OK or DEAD.

Exit codes (parity-critical — the whole point of the 2026-07-27 incident):
  0 — CHECKED at least one citation, no dead anchors (may also record
      QUALIFIED/UNRESOLVED)
  1 — CHECKED, one or more DEAD anchors found
  2 — COULD NOT CHECK: the manifest is present but broken, plugin_root
      itself is unresolvable or missing from disk, a file or directory was
      found but could not be read (or an explicitly passed consumer is
      missing), or the run checked nothing (no OK and no DEAD result).
      Results are still printed where there are any. An unread input
      outranks a DEAD result. `--list` exits 2 when it finds no files or
      cannot read a directory.

Result kinds:
  OK          — cited path resolved AND a heading in that file matches the
                citation; the reported value is the real heading
  QUALIFIED   — the citation names a surface this gate cannot resolve locally
                (`~/.claude/CLAUDE.md` and friends) and the citing line
                qualifies it as global; recorded, not checked
  DEAD        — cited path resolved to a real file, no heading in it matches
  UNRESOLVED  — cited path resolved to nothing on disk

The manifest (OPTIONAL — its absence is NOT an error):
    <plugin_root>/doctrine-surfaces.json, overridable by
    COORDINATOR_DOCTRINE_MANIFEST. Shape v1:
      {"schema_version": 1,
       "surfaces": ["coordinator/snippets/em-operating-doctrine.md", ...],
       "aliases": {"~/.claude/CLAUDE.md": "global-doctrine/CLAUDE.md"}}
    Absent → path-directed mode with no alias map; alias-shaped citations stay
    QUALIFIED and the run still exits 0/1 normally. Present and valid → alias
    citations become genuinely checkable (OK/DEAD instead of QUALIFIED).
    `surfaces` is a disk-existence assertion ONLY — every listed path is
    checked to exist at manifest-load time (catching manifest drift
    promptly) but is never consulted again; it does not gate, restrict, or
    otherwise participate in citation resolution. Only `aliases` feeds
    resolution.

Negative-spec:
    - Headings are NEVER unioned across the surface set. A citation naming
      file A is checked against file A's headings alone. Under union
      resolution a citation naming A passes on a heading that exists only in
      B — partial success reading as health, which is the exact class of
      defect this rewrite exists to remove. Do not "simplify" the per-file
      section cache into one merged section list.
    - "Found nothing" (exit 0) and "looked at nothing" (exit 2) must never
      collapse into one code. A run with no OK and no DEAD result looked at
      nothing and is exit 2, even if it recorded UNRESOLVED, QUALIFIED or
      historical citations. An absent optional manifest is not an error and
      never causes exit 2 by itself (the 2026-07-27 incident).
    - UNRESOLVED is NOT a dead anchor and must NOT set exit 1. Prose
      citations (`OVERVIEW.md § <cluster>`) and placeholders exist; they are
      counted and reported separately so they stay visible without being
      fatal, and alone it does not count as checked.
    - The doctrine surface set is DoE-supplied data. Do NOT hardcode a file
      list here — a hardcoded list is the same defect as the hardcoded path
      with more entries and more ways to half-rot.
    - No allowlist of skill or command names, here or in a manifest: the files
      are discovered under `skills/` and `commands/` only. The rest of the
      repo is not walked. The plugin root is indexed only to resolve a cited
      basename or path tail; the index never adds a file to scan.
    - A missing or unreadable file is SKIPPED (stderr note) and the remaining
      files are still scanned and printed, but ANY skip makes the run COULD
      NOT CHECK (exit 2), never a clean 0 and never a traceback, whose exit 1
      would read as dead anchors.
    - A `§` occurrence with no path-shaped citation immediately before it
      (format drift in the punctuation between path and `§`) is counted as
      `dropped_section_lines` — a diagnostic-only visibility signal (stderr
      note + summary field), never a factor in the exit code.
    - A heading is a `##` through `######` line; the `#` title is not one.
    - Matching ignores case and backticks and stops at word boundaries. In
      order, longest heading first: the text after `§` starts with a whole
      heading; the citation's own text (up to its first closing delimiter)
      equals a heading's leading words; the text after `§` starts with a
      heading's short title (before ` — `, ` (`, `:` or `,`). Sharing only
      some first words of the citation or of the short title is not a match.
    - Only lines carrying a `<something>.md §` citation are scanned; a line
      with a bare `§` and no `.md` path before it is never inspected. A `§`
      with no path in front of it on a line that has an earlier citation
      carries that citation's path forward (`… § A … and § B` cites one file
      twice) — it is NOT re-resolved against a different surface. A CARRIED
      citation is a weaker signal than a path-naming one: DoE's prose puts
      the file after the section as often as before it (`§ Operating
      Assumptions (global ~/.claude/CLAUDE.md)`), so a carried citation that
      misses on a global-qualified line is QUALIFIED, not DEAD. A citation
      that names its own path and misses is always DEAD.
    - `(formerly § Old Heading)` is a rename-history annotation, NOT a live
      anchor — skipped, counted as `historical` in the summary. Checking it
      would report DEAD for the rename the sentence exists to document, and
      DoE's skills carry one of these beside most live citations; a gate
      wrong on most of its findings gets ignored wholesale.
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

from coordinator_core._content_root_primitive import content_root_for
from coordinator_core.content_root import read_content_root


_CONSUMER_DIRS = ("skills", "commands")

_MANIFEST_BASENAME = "doctrine-surfaces.json"
_MANIFEST_SCHEMA_VERSION = 1

_CITATION_LINE_RE = re.compile(r"\.md[`'\"]?\)?[\s§(]*§")

_CITED_PATH_RE = re.compile(r"((?:\$\{)?[~A-Za-z0-9_.][^\s`'\"()\[\]<>]*\.md)[`'\"]?\)?[\s§(]*$")

_HISTORICAL_RE = re.compile(r"formerly[\s§]*$", re.IGNORECASE)

_SECTION_HEADING_RE = re.compile(r"#{2,6} ")

_PLUGIN_ROOT_PREFIX_RE = re.compile(r"^(?:\$?\{)?CLAUDE_PLUGIN_ROOT\}/")

_GLOBAL_CLAUDE_RE = re.compile(r"\bglobal\s+`?CLAUDE\.md[`'\"]?\)?[\s§(]*$")

_GLOBAL_ALIAS = "~/.claude/CLAUDE.md"

# an underscore inside a word belongs to the heading; any other closes italics
_ZONE_END_RE = re.compile(r"(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])|\n")


class AnchorResult(NamedTuple):
    kind: str  # "OK" | "QUALIFIED" | "DEAD" | "UNRESOLVED"
    consumer_rel: str
    line_no: int
    value: str
    cited_path: str


class ScanReport(NamedTuple):
    results: List[AnchorResult]
    skipped: List[str]
    error: str
    notes: List[str]
    historical: int = 0
    dropped_section_lines: int = 0
    # counts `§` lines that never matched `_CITATION_LINE_RE` — a coarse
    # format-drift visibility signal, diagnostic only (never affects exit code).
    # A line with no `§` at all is not a citation and is never counted.
    unreadable: Tuple[str, ...] = ()
    # found but not readable: consumer files, cited files, or directories


class Manifest(NamedTuple):
    path: str
    aliases: Dict[str, str]


class ManifestError(Exception):
    pass


def _plugin_root() -> str:
    """Resolve the plugin root (coordinator/) that owns the skills and commands.

    Env var CLAUDE_PLUGIN_ROOT wins if set, returned verbatim. Otherwise
    resolves via `read_content_root()` (see that module's own docstring
    for its registry/pointer resolution chain) and returns
    <content_root>/coordinator.

    This does NOT derive from this module's own __file__ location. This
    module migrated from coordinator-content-repo to agent-klabauter (DOE-PORT R2-R6,
    commit b644d5a9 there / 8a28a6ca here) while coordinator/skills/ stayed
    in coordinator-content-repo — self-location now resolves to
    <agent-klabauter>/coordinator_core/ops/, a directory with no skills/ at all,
    which previously produced a false "CLAUDE.md not found" error instead of
    a loud, correctly-diagnosed resolution failure. `read_content_root()`
    is the correct authority for "where is the content checkout," independent
    of where THIS module happens to run from. A future reader must not
    "restore" __file__-based resolution to regain the old bash-oracle-adjacent
    shape — that is precisely what caused this break (see
    docs/plans/2026-07-22-coordinator-ops-buildout-from-fence-inventory.md,
    "skill-anchor-links" chunk).

    Fails loud with exit 2 (COULD NOT CHECK) if read_content_root() cannot
    resolve: this is a gate invoked from `/update-docs`, not a never-block
    hook, and an unresolvable content root means the gate examined nothing — which
    must never be reported with the same code as a clean run.
    """
    env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if env:
        return env
    root = read_content_root()
    if not root:
        print(
            "verify_skill_anchor_links: cannot resolve the coordinator root — "
            "read_content_root() returned no result. Set repos.content_root in the "
            "machine-local registry, or set CLAUDE_PLUGIN_ROOT directly. "
            "Nothing was checked.",
            file=sys.stderr,
        )
        sys.exit(2)
    content = content_root_for(root)
    if content is not None:
        return str(content)
    return os.path.join(root, "coordinator")


def _extract_valid_sections(text: str) -> List[str]:
    sections: List[str] = []
    for line in text.splitlines():
        m = _SECTION_HEADING_RE.match(line)
        if m:
            sections.append(line[m.end():])
    return sections


def _is_qualified_global(line: str) -> bool:
    if "~/.claude/CLAUDE.md" in line:
        return True
    if re.search(r"global .*CLAUDE\.md", line):
        return True
    if "(global" in line:
        return True
    return False


def _candidate_roots(plugin_root: str, citing_file: Optional[str]) -> List[str]:
    roots = [os.path.dirname(plugin_root.rstrip(os.sep)), plugin_root]
    if citing_file:
        roots.append(os.path.dirname(citing_file))
    return [r for r in roots if r]


def _resolve_cited_path(
    cited: str,
    plugin_root: str,
    citing_file: Optional[str],
    manifest: Optional[Manifest],
    index: Callable[[], List[str]],
) -> Optional[str]:
    if manifest is not None:
        aliased = manifest.aliases.get(cited)
        if aliased is not None:
            return aliased if os.path.isfile(aliased) else None
    from_root = _PLUGIN_ROOT_PREFIX_RE.sub("", cited)
    if from_root != cited:
        candidate = os.path.normpath(os.path.join(plugin_root, from_root))
        return candidate if os.path.isfile(candidate) else None
    if cited.startswith("~"):
        return None
    if os.path.isabs(cited):
        return cited if os.path.isfile(cited) else None
    for root in _candidate_roots(plugin_root, citing_file):
        candidate = os.path.normpath(os.path.join(root, cited))
        if os.path.isfile(candidate):
            return candidate
    if cited.startswith("."):
        return None
    tail = "/" + cited
    matches = [p for p in index() if p.replace(os.sep, "/").endswith(tail)]
    return matches[0] if len(matches) == 1 else None


def _index_markdown(plugin_root: str) -> Tuple[List[str], List[str]]:
    """Return (markdown files, unlistable directories) under `plugin_root`,
    hidden, `node_modules` and symlinked directories excluded."""
    found: List[str] = []
    unlistable: List[str] = []

    def _on_error(exc: OSError) -> None:
        unlistable.append(str(exc.filename))

    for dirpath, dirnames, filenames in os.walk(plugin_root, onerror=_on_error):
        dirnames[:] = [
            d for d in dirnames if not d.startswith(".") and d != "node_modules"
        ]
        found.extend(
            os.path.join(dirpath, name) for name in filenames if name.endswith(".md")
        )
    return found, unlistable


def _cited_path_before(line: str, pos: int) -> Optional[str]:
    m = _CITED_PATH_RE.search(line[:pos])
    return m.group(1) if m else None


def _zone_after(line: str, end: int) -> str:
    return _ZONE_END_RE.split(line[end:], maxsplit=1)[0]


def _snippet_after(line: str, end: int) -> str:
    snippet = _zone_after(line, end).strip().lstrip('"')[:60]
    return re.sub(r"[.,;:\s]+$", "", snippet)


def _citation_text(line: str, end: int) -> str:
    """Return the citation's own text: the zone after `§` up to its first
    closing delimiter."""
    zone = _zone_after(line, end)
    # an odd count means the citation sits in a code span the next backtick closes
    in_code = line[:end].count("`") % 2 == 1
    start = 1 if zone[:1] in ('"', "'") else 0
    single_open = zone.startswith("'") or bool(
        re.search(r"(?<![A-Za-z0-9])'", line[:end])
    )
    depth = 0
    i = start
    while i < len(zone):
        ch, nxt = zone[i], zone[i + 1 : i + 2]
        if ch == "`" or (ch == '"' and zone[i - 1 : i] in ("", " ")):
            close = -1 if ch == "`" and in_code else zone.find(ch, i + 1)
            if close < 0:
                break
            i = close + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                break
            depth -= 1
        elif ch in '";,|”' or (ch == ":" and not nxt.isalnum()):
            break
        elif ch == "'" and single_open and not nxt.isalnum():
            break
        elif ch == "." and nxt in ("", " "):
            break
        i += 1
    return zone[start:i]


def _fold(text: str) -> str:
    return text.replace("`", "").casefold().strip()


def _starts_with_words(text: str, prefix: str) -> bool:
    if not prefix or not text.startswith(prefix):
        return False
    nxt = text[len(prefix) : len(prefix) + 1]
    # `.`, `:`, `-` or an apostrophe before a letter or digit is inside a word
    if nxt and nxt in ".:-'’" and text[len(prefix) + 1 : len(prefix) + 2].isalnum():
        return False
    return nxt != "_" and not nxt.isalnum()


def _resolve_anchors(line: str, sections: List[str], end: int) -> Tuple[str, str]:
    zone = _zone_after(line, end).replace("`", "").casefold()
    zones = [zone, zone[1:]] if zone.startswith('"') else [zone]
    headings = sorted(
        ((_fold(sec), sec) for sec in sections), key=lambda h: len(h[0]), reverse=True
    )
    for key, sec in headings:
        if any(_starts_with_words(z, key) for z in zones):
            return ("MATCH", sec)

    cited = _fold(_citation_text(line, end))
    for key, sec in headings:
        if _starts_with_words(key, cited):
            return ("MATCH", sec)

    short_titles = sorted(
        ((re.split(r" — | \(|:|,", key, maxsplit=1)[0].rstrip(), sec) for key, sec in headings),
        key=lambda h: len(h[0]),
        reverse=True,
    )
    for title, sec in short_titles:
        if any(_starts_with_words(z, title) for z in zones):
            return ("MATCH", sec)
    return ("MISS", _snippet_after(line, end))


def manifest_path(plugin_root: str) -> str:
    env = os.environ.get("COORDINATOR_DOCTRINE_MANIFEST")
    if env:
        return env
    return os.path.join(plugin_root, _MANIFEST_BASENAME)


def load_manifest(plugin_root: str) -> Optional[Manifest]:
    path = manifest_path(plugin_root)
    if not os.path.isfile(path):
        return None

    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ManifestError(
            f"doctrine manifest at {path} is unparseable JSON: {exc}"
        ) from exc
    except OSError as exc:
        raise ManifestError(f"doctrine manifest at {path} cannot be read: {exc}") from exc

    if not isinstance(raw, dict):
        raise ManifestError(
            f"doctrine manifest at {path} is malformed: top level must be an object, "
            f"got {type(raw).__name__}"
        )

    version = raw.get("schema_version")
    if version != _MANIFEST_SCHEMA_VERSION:
        raise ManifestError(
            f"doctrine manifest at {path} has unknown schema_version {version!r} — "
            f"this gate understands schema_version {_MANIFEST_SCHEMA_VERSION}"
        )

    surfaces = raw.get("surfaces", [])
    aliases = raw.get("aliases", {})
    if not isinstance(surfaces, list) or not all(isinstance(s, str) for s in surfaces):
        raise ManifestError(
            f"doctrine manifest at {path} is malformed: 'surfaces' must be a list of strings"
        )
    if not isinstance(aliases, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in aliases.items()
    ):
        raise ManifestError(
            f"doctrine manifest at {path} is malformed: 'aliases' must be an object of "
            f"string→string"
        )

    def _locate(rel: str) -> Optional[str]:
        if os.path.isabs(rel):
            return rel if os.path.isfile(rel) else None
        for root in _candidate_roots(plugin_root, None):
            candidate = os.path.normpath(os.path.join(root, rel))
            if os.path.isfile(candidate):
                return candidate
        return None

    resolved_aliases: Dict[str, str] = {}
    for entry in surfaces:
        if _locate(entry) is None:
            raise ManifestError(
                f"doctrine manifest at {path} names a surfaces entry missing from disk: "
                f"{entry}"
            )
    for alias, target in aliases.items():
        located = _locate(target)
        if located is None:
            raise ManifestError(
                f"doctrine manifest at {path} names alias {alias!r} → {target}, "
                f"which is missing from disk"
            )
        resolved_aliases[alias] = located

    return Manifest(path=path, aliases=resolved_aliases)


def _discover_consumers(plugin_root: str) -> Tuple[List[str], List[str]]:
    """Return (markdown files, unlistable directories) under `_CONSUMER_DIRS`,
    files sorted by their `/`-separated path relative to `plugin_root`."""
    found: List[str] = []
    unlistable: List[str] = []
    walked = set()

    def _on_error(exc: OSError) -> None:
        unlistable.append(str(exc.filename))

    for top in _CONSUMER_DIRS:
        base = os.path.join(plugin_root, top)
        if not os.path.exists(base):
            continue
        for dirpath, dirnames, filenames in os.walk(
            base, onerror=_on_error, followlinks=True
        ):
            real = os.path.realpath(dirpath)
            if real in walked:
                dirnames[:] = []
                continue
            walked.add(real)
            dirnames.sort()
            found.extend(
                os.path.join(dirpath, name) for name in filenames if name.endswith(".md")
            )
    found.sort(key=lambda p: os.path.relpath(p, plugin_root).replace(os.sep, "/"))
    return found, unlistable


def scan(plugin_root: str, consumers: Optional[List[str]] = None) -> ScanReport:
    """Check the citations in `consumers`, or in every discovered skill and
    command file when `consumers` is None."""
    notes: List[str] = []

    if not os.path.isdir(plugin_root):
        return ScanReport([], [], f"ERROR: plugin root not found at {plugin_root}", notes)

    try:
        manifest = load_manifest(plugin_root)
    except ManifestError as exc:
        return ScanReport([], [], f"ERROR: {exc}", notes)

    if manifest is None:
        notes.append(
            f"note: no doctrine-surface manifest at {manifest_path(plugin_root)} — "
            "running in path-directed mode; alias citations (e.g. ~/.claude/CLAUDE.md) "
            "are recorded QUALIFIED rather than checked. This is informational, not an "
            "error."
        )

    unreadable: List[str] = []
    if consumers is None:
        consumer_list, unreadable = _discover_consumers(plugin_root)
    else:
        consumer_list = consumers

    results: List[AnchorResult] = []
    skipped: List[str] = []
    historical = 0
    dropped_section_lines = 0
    section_cache: Dict[str, List[str]] = {}

    markdown: List[str] = []
    indexed = False

    def _index() -> List[str]:
        nonlocal indexed
        if not indexed:
            indexed = True
            found, unlistable = _index_markdown(plugin_root)
            markdown.extend(found)
            unreadable.extend(d for d in unlistable if d not in unreadable)
        return markdown

    def _sections_of(path: str) -> List[str]:
        if path not in section_cache:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                section_cache[path] = _extract_valid_sections(f.read())
        return section_cache[path]

    for consumer in consumer_list:
        if not os.path.isfile(consumer):
            skipped.append(consumer)
            continue

        prefix = os.path.join(plugin_root, "")
        rel = (
            consumer[len(prefix):].replace(os.sep, "/")
            if consumer.startswith(prefix)
            else consumer
        )

        try:
            with open(consumer, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            unreadable.append(consumer)
            continue

        for line_no, line in enumerate(lines, start=1):
            line = line.rstrip("\n")
            if not _CITATION_LINE_RE.search(line):
                if "§" in line:
                    dropped_section_lines += 1
                continue

            carried: Optional[str] = None
            prev_end = 0
            for m in re.finditer(r"§\s+", line):
                window = line[prev_end:m.start()]
                prev_end = m.end()
                if _HISTORICAL_RE.search(window):
                    historical += 1
                    continue

                explicit = _cited_path_before(line, m.start())
                cited = explicit or carried
                if cited is None:
                    continue
                if (
                    manifest is not None
                    and _GLOBAL_ALIAS in manifest.aliases
                    and _GLOBAL_CLAUDE_RE.search(line[: m.start()])
                ):
                    cited = _GLOBAL_ALIAS
                carried = cited

                target = _resolve_cited_path(
                    cited, plugin_root, consumer, manifest, _index
                )
                if target is None:
                    kind = "QUALIFIED" if _is_qualified_global(line) else "UNRESOLVED"
                    snippet = _snippet_after(line, m.end())
                    results.append(AnchorResult(kind, rel, line_no, snippet, cited))
                    continue

                try:
                    sections = _sections_of(target)
                except OSError:
                    if target not in unreadable:
                        unreadable.append(target)
                    continue

                verdict, value = _resolve_anchors(line, sections, m.end())
                if verdict == "MATCH":
                    kind = "OK"
                elif explicit is None and _is_qualified_global(line):
                    kind = "QUALIFIED"
                else:
                    kind = "DEAD"
                results.append(AnchorResult(kind, rel, line_no, value, cited))

    # Every consumer vanishing (all skipped, none
    # read) must COULD-NOT-CHECK, not a clean 0. Without this, "found
    # nothing" (exit 0, zero coverage) and "looked at nothing" collapse into
    # the same code — exactly the defect class this rewrite exists to close.
    if consumer_list and len(skipped) == len(consumer_list):
        joined = ", ".join(skipped)
        return ScanReport(
            [],
            skipped,
            f"ERROR: no consumer file could be read — all {len(consumer_list)} "
            f"consumer(s) missing from disk: {joined}",
            notes,
        )

    return ScanReport(
        results, skipped, "", notes, historical, dropped_section_lines, tuple(unreadable)
    )


def main(argv: List[str]) -> int:
    plugin_root = _plugin_root()
    mode = argv[0] if argv else "verify"

    if mode == "--list":
        found, unlistable = _discover_consumers(plugin_root)
        for path in found:
            print(path)
        for path in unlistable:
            print(f"SKIPPED (unreadable): {path}", file=sys.stderr)
        if not found:
            print(
                f"verify_skill_anchor_links: no skill or command files found under "
                f"{plugin_root}; nothing was checked.",
                file=sys.stderr,
            )
        return 2 if unlistable or not found else 0

    report = scan(plugin_root)
    if report.error:
        print(report.error, file=sys.stderr)
        return 2

    for note in report.notes:
        print(note, file=sys.stderr)
    for consumer in report.skipped:
        print(f"SKIPPED (not found): {consumer}", file=sys.stderr)
    for path in report.unreadable:
        print(f"SKIPPED (unreadable): {path}", file=sys.stderr)
    if report.dropped_section_lines:
        print(
            f"note: {report.dropped_section_lines} line(s) contained a bare "
            "'§' with no path-shaped citation immediately before it — "
            "possible format drift, not counted as UNRESOLVED/DEAD. "
            "Diagnostic only; does not affect exit code.",
            file=sys.stderr,
        )

    counts = {"OK": 0, "QUALIFIED": 0, "DEAD": 0, "UNRESOLVED": 0}
    exit_code = 2 if report.skipped or report.unreadable else 0

    for r in report.results:
        counts[r.kind] += 1
        if r.kind == "DEAD" and exit_code == 0:
            exit_code = 1
        print(f"{r.kind:<10} {r.consumer_rel}:{r.line_no}  {r.cited_path} § {r.value}")

    print()
    print(
        f"summary: total={len(report.results)} ok={counts['OK']} "
        f"qualified={counts['QUALIFIED']} dead={counts['DEAD']} "
        f"unresolved={counts['UNRESOLVED']} historical={report.historical} "
        f"dropped_section_lines={report.dropped_section_lines}"
    )
    if counts["OK"] + counts["DEAD"] == 0:
        print(
            "verify_skill_anchor_links: no citation was tested against a heading; "
            "nothing was checked.",
            file=sys.stderr,
        )
        exit_code = 2
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
