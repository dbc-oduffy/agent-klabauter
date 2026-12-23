"""
coordinator_core.updatedocs.readme_wikis — derive the `docs/README.md` "Wikis and Guides" table.

Purpose: render the section's `| Wiki entry | Topic |` table from the `*.md` files in
`docs/wiki` (Topic = `readme_index._extract_title`: frontmatter title, else first
heading, else stem) and splice it into the README, leaving every other line alone.

Negative spec: only the Wikis table (the unbroken block of table lines headed
`| Wiki entry | Topic |`) under the "Wikis and Guides" heading is rewritten; prose, other
tables, line endings and every other section are preserved byte for byte.
Rows are sorted by filename so a second run is a no-op. Never constructs a `GateResult`;
the sweep layer (`coordinator_core.ops.updatedocs_sweeps`) maps the result to a verdict.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from coordinator_core.updatedocs import _stamp_cache
from coordinator_core.updatedocs._common import UpdatedocsTargetMissing
from coordinator_core.updatedocs.readme_index import (
    _SECTION_HEADING_RE,
    _extract_title,
)

SECTION_NAME = "Wikis and Guides"
_TABLE_HEADER = ("| Wiki entry | Topic |", "|---|---|")


@dataclass(frozen=True)
class WikisSyncResult:
    changed: bool
    rows: int
    added: int
    dropped: int


def render_wikis_table(wiki_dir: Path) -> list[str]:
    """Table lines (header, separator, one row per `*.md` in `wiki_dir`, sorted by name).

    Raises `OSError` if `wiki_dir` cannot be listed.
    """
    names = sorted(name for name, _ in _stamp_cache.list_md(wiki_dir))
    lines = list(_TABLE_HEADER)
    for name in names:
        topic = _extract_title(wiki_dir / name).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| [`{name}`](wiki/{name}) | {topic} |")
    return lines


def _row_targets(lines: list[str]) -> set[str]:
    return {ln.split("](wiki/", 1)[1].split(")", 1)[0] for ln in lines if "](wiki/" in ln}


def _section_span(readme_text: str) -> tuple[int, int] | None:
    headings = list(_SECTION_HEADING_RE.finditer(readme_text))
    for index, match in enumerate(headings):
        if match.group(1) == SECTION_NAME:
            end = headings[index + 1].start() if index + 1 < len(headings) else len(readme_text)
            return match.end(), end
    return None


def _cells(line: str) -> list[str]:
    return [cell.strip().lower() for cell in line.strip().strip("|").split("|")]


def _wikis_block(body_lines: list[str]) -> tuple[int, int] | None:
    """Half-open line range of the first table block headed like `_TABLE_HEADER`."""
    wanted = _cells(_TABLE_HEADER[0])
    index = 0
    while index < len(body_lines):
        if not body_lines[index].startswith("|"):
            index += 1
            continue
        stop = index
        while stop < len(body_lines) and body_lines[stop].startswith("|"):
            stop += 1
        if _cells(body_lines[index]) == wanted:
            return index, stop
        index = stop
    return None


def splice_wikis_table(readme_text: str, table_lines: list[str]) -> str | None:
    """`readme_text` with the Wikis table of the Wikis section replaced by `table_lines`.

    A section with no Wikis table gets one inserted after its heading; any other table
    stays. New lines take the README's line ending. Returns None when the README has no
    "Wikis and Guides" heading.
    """
    span = _section_span(readme_text)
    if span is None:
        return None
    start, end = span
    body_lines = readme_text[start:end].split("\n")
    block = _wikis_block(body_lines)
    if block:
        first, stop = block
        eol = "\r" if body_lines[first].endswith("\r") else ""
        last_eol = "\r" if body_lines[stop - 1].endswith("\r") else ""
        body_lines[first:stop] = [ln + eol for ln in table_lines[:-1]] + [table_lines[-1] + last_eol]
    else:
        eol = "\r" if "\r\n" in readme_text else ""
        at = 1 if body_lines[0] in ("", "\r") else 0
        body_lines[at:at] = [ln + eol for ln in [*table_lines, ""]]
    return readme_text[:start] + "\n".join(body_lines) + readme_text[end:]


def sync_readme_wikis(repo_root: Path, *, dry_run: bool = False) -> WikisSyncResult:
    """Rewrite the Wikis table of `<repo_root>/docs/README.md` from `docs/wiki`.

    With `dry_run`, writes nothing; the result describes what a real run would do.
    Raises `UpdatedocsTargetMissing` when `docs/README.md`, `docs/wiki` or the section
    heading is absent; nothing is written in that case.
    """
    docs_dir = Path(repo_root) / "docs"
    readme_path = docs_dir / "README.md"
    wiki_dir = docs_dir / "wiki"
    if not readme_path.is_file():
        raise UpdatedocsTargetMissing(readme_path)
    if not wiki_dir.is_dir():
        raise UpdatedocsTargetMissing(wiki_dir)

    try:
        table = render_wikis_table(wiki_dir)
    except OSError:
        raise UpdatedocsTargetMissing(wiki_dir) from None
    with readme_path.open("r", encoding="utf-8", errors="surrogateescape", newline="") as fh:
        original = fh.read()
    updated = splice_wikis_table(original, table)
    if updated is None:
        raise UpdatedocsTargetMissing(readme_path)

    start, end = _section_span(original)
    old_lines = original[start:end].split("\n")
    block = _wikis_block(old_lines)
    old_targets = _row_targets(old_lines[block[0] : block[1]]) if block else set()
    new_targets = _row_targets(table)
    if updated != original and not dry_run:
        with readme_path.open("w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            fh.write(updated)
    return WikisSyncResult(
        changed=updated != original,
        rows=len(new_targets),
        added=len(new_targets - old_targets),
        dropped=len(old_targets - new_targets),
    )
