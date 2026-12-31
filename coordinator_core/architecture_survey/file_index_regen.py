"""Regenerate the counts in `docs/architecture/file-index.md`, and each system page's `files:` and
`lines:`, from the recorded per-file line counts plus git's diff to HEAD.

    python3 -m coordinator_core.architecture_survey.file_index_regen [--check | --rebaseline] [--repo-root PATH]

The generated block of the file index is the record: the commit it was built from and one line count
per source file. A count is what `git diff --numstat` gives (an unterminated last line is a line).
Only `--rebaseline` recounts all of HEAD.

Exit 0: current, or just written. Exit 1: `--check` found a file out of date. Exit 2: could not
finish (a record that needs `--rebaseline` included), and nothing was written.
"""
from __future__ import annotations

import argparse
import re
import sys
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from pathlib import Path

_INDEX = "docs/architecture/file-index.md"
_SYSTEMS_DIR = "docs/architecture/systems"
_PATHSPEC = ("*.py", "*.js")

_HEADLINE_RE = re.compile(
    r"(\*\*)([\d,]+)( non-test source files across )([\d,]+)( systems, )([\d,]+)"
    r"( of them paged\*\* \()([\d,]+)( lines\), as of )(\d{4}-\d\d-\d\d)"
)
_UNMAPPED_RE = re.compile(r"\b\d[\d,]*(?= (?:files are|file is) unmapped)")
_LAST_MAPPED_RE = re.compile(r"^(last_mapped:[ \t]*)([^ \t\r\n]+)", re.MULTILINE)
_HEADING_RE = re.compile(r"^#{2,6} +(.*?)[ \t\r]*$")
_COUNTED_HEADING_RE = re.compile(
    r"^(#{2,6} +(\S.*?) — )([\d,]+)( files?, )([\d,]+)( lines?)(?:( \()(\d{4}-\d\d-\d\d))?"
)
_CELL_SPLIT_RE = re.compile(r"(?<!\\)\|")
_NUMBER_CELL_RE = re.compile(r"(\s*(?:\*\*)?)(\d[\d,]*)((?:\*\*)?\s*)")
_SEPARATOR_CELL_RE = re.compile(r"\s*:?-+:?\s*")
_TOTAL_RE = re.compile(r"\s*([\w-]+) total\b")
_TICKED_RE = re.compile(r"`([^`]+)`")
_BLOCK_COMMIT_RE = re.compile(r"tracked files at commit ([0-9a-f]{7,40});")
_TOTALS_RE = re.compile(r"^Recorded: (\d+) mapped files, (\d+) unmapped, (\d+) lines\.$")
_MAPPED_ROW_RE = re.compile(r"^(.+?) -> \S+ (\d+)$")
_UNMAPPED_ROW_RE = re.compile(r"^unmapped: (.+) (\d+)$")


class CouldNotFinish(Exception):
    """The run cannot produce a trustworthy result."""


class NeedsRebaseline(CouldNotFinish):
    """The recorded counts cannot be used."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"{reason}; run with --rebaseline")


@dataclass(frozen=True)
class Stamp:
    """The date and commit id written into the file index."""

    date: str
    commit: str


@dataclass(frozen=True)
class Counts:
    """What HEAD says: mapped files by system, lines per source file (mapped and unmapped), unmapped
    source files, how many systems have a page with `files:`, and the prefixes outside which nothing
    is mapped."""

    by_system: dict[str, tuple[str, ...]]
    lines: dict[str, int]
    unmapped: tuple[str, ...]
    paged: int
    prefixes: tuple[str, ...]


def _n(value: int) -> str:
    return f"{value:,}"


def _directory_files(paths: list[str], token: str) -> list[str]:
    """Members of sorted `paths` under `token`: `dir/` is everything below, `dir/*.py` direct `.py`."""
    flat = token.endswith("/*.py")
    prefix = token[: -len("*.py")] if flat else token
    below = paths[bisect_left(paths, prefix) : bisect_left(paths, prefix[:-1] + "0")]
    if not flat:
        return below
    return [p for p in below if p.endswith(".py") and "/" not in p[len(prefix) :]]


class _Table:
    """One table's columns, and the rewrite of its data rows."""

    def __init__(self, header: list[str], section: str, counts: Counts, paths: list[str], problems: list[str]) -> None:
        self.counts, self.paths, self.problems = counts, paths, problems
        self.files_col = header.index("Files") if "Files" in header else None
        self.lines_col = header.index("Lines") if "Lines" in header else None
        self.directory_col = header.index("Directory") if "Directory" in header else None
        self.remaining = section == "The remaining systems" and header[:1] == ["System"]

    def _members(self, cells: list[str], row: str) -> list[str] | None:
        """The files this row counts, or None (reported) when the row cannot be matched."""
        by_system = self.counts.by_system
        if self.remaining:
            system = cells[0].strip(" *`")
            if system in by_system:
                return list(by_system[system])
        elif self.directory_col < len(cells):
            cell = cells[self.directory_col]
            total = _TOTAL_RE.match(cell.replace("*", "").replace("`", ""))
            if total:
                if total.group(1) in by_system:
                    return list(by_system[total.group(1)])
            else:
                tokens = [
                    t for t in _TICKED_RE.findall(cell)
                    if t.endswith(("/", "/*.py")) and t.startswith(tuple(f"{p}/" for p in self.counts.prefixes))
                ]
                if tokens:
                    members: set[str] = set()
                    for token in tokens:
                        found = _directory_files(self.paths, token)
                        if not found:
                            self.problems.append(f"no mapped file under {token}: {row}")
                        members.update(found)
                    return sorted(members)
        self.problems.append(f"unmatched table row: {row}")
        return None

    def row(self, line: str) -> str:
        if not self.remaining and self.directory_col is None:
            return line
        parts = _CELL_SPLIT_RE.split(line)
        cells = parts[1:-1]
        members = self._members(cells, line.strip()) if cells else None
        if members is None:
            return line
        for col, value in (
            (self.files_col, len(members)),
            (self.lines_col, sum(self.counts.lines[p] for p in members)),
        ):
            if col is None:
                continue
            if col >= len(cells):
                self.problems.append(f"unmatched table row: {line.strip()}")
                return line
            match = _NUMBER_CELL_RE.fullmatch(cells[col])
            if match:
                parts[col + 1] = f"{match.group(1)}{_n(value)}{match.group(3)}"
        return "|".join(parts)


def _block(existing: str, counts: Counts, commit: str) -> str:
    """`existing` with the generated per-file block rebuilt, in the file's own line ending."""
    from coordinator_core.architecture_survey import render

    rows = [{"path": p, "system": s} for s, members in counts.by_system.items() for p in members]
    block = render._block_text(
        {
            "systems": [],
            "needs": {"file-index": {"covered": True, "payload": rows}},
            "index": {
                "state": "unmeasured",
                "reason": f"the file list is the tracked files at commit {commit}; example-retrieval-repo was not asked",
            },
        },
        line_counts=counts.lines,
        unmapped=counts.unmapped,
    )
    eol = "\r\n" if "\r\n" in existing else "\n"
    text, added = render._file_index_text(existing, block.replace("\n", eol))
    return text.replace("\r\n", "\n").replace("\n", eol) if added else text


def rewrite_index(text: str, counts: Counts, stamp: Stamp | None = None) -> tuple[str, list[str]]:
    """`(new text, problems)`. Pure: no stamp keeps the dates and commit id already in `text`, so
    `text` is current exactly when the result equals it. `problems` names every heading, row or
    sentence that could not be counted."""
    problems: list[str] = []
    paths = sorted(p for members in counts.by_system.values() for p in members)
    lines = text.split("\n")
    section, table, fenced, generated = "", None, False, False
    for i, line in enumerate(lines):
        if "<!-- generated:structure begin -->" in line:
            generated = True
        if generated or line.startswith("```"):
            if "<!-- generated:structure end -->" in line:
                generated = False
            elif not generated:
                fenced = not fenced
            table = None
            continue
        if fenced:
            continue
        if line.startswith("|"):
            if table is None:
                header = [c.strip(" *\r") for c in _CELL_SPLIT_RE.split(line)[1:-1]]
                table = _Table(header, section, counts, paths, problems)
            elif not all(_SEPARATOR_CELL_RE.fullmatch(c) for c in _CELL_SPLIT_RE.split(line)[1:-1]):
                lines[i] = table.row(line)
            continue
        table = None
        heading = _HEADING_RE.match(line)
        if not heading:
            continue
        section = heading.group(1)
        counted = _COUNTED_HEADING_RE.match(line)
        if not counted:
            continue
        system = counted.group(2).strip(" *`")
        if system not in counts.by_system:
            problems.append(f"unknown system in heading: {line.strip()}")
            continue
        members = counts.by_system[system]
        new = (
            f"{counted.group(1)}{_n(len(members))}{counted.group(4)}"
            f"{_n(sum(counts.lines[p] for p in members))}{counted.group(6)}"
        )
        if counted.group(8):
            new += counted.group(7) + (stamp.date if stamp else counted.group(8))
        lines[i] = new + line[counted.end() :]
    text = "\n".join(lines)

    def _headline(m: re.Match[str]) -> str:
        return "".join((
            m[1], _n(len(paths)), m[3], _n(len(counts.by_system)), m[5], _n(counts.paged),
            m[7], _n(sum(counts.lines[p] for p in paths)), m[9], stamp.date if stamp else m[10],
        ))

    text, found = _HEADLINE_RE.subn(_headline, text, count=1)
    if not found:
        problems.append("headline not found")
    text, found = _UNMAPPED_RE.subn(_n(len(counts.unmapped)), text, count=1)
    if not found:
        problems.append("'files are unmapped' sentence not found")
    fm_end = text.find("\n---", 3) if text.startswith("---") else -1
    if stamp and fm_end >= 0:
        text = _LAST_MAPPED_RE.sub(lambda m: m[1] + stamp.date, text[:fm_end], count=1) + text[fm_end:]

    present = _BLOCK_COMMIT_RE.search(text)
    commit = stamp.commit[:12] if stamp else present.group(1) if present else "0" * 12
    return _block(text, counts, commit), problems


def _read_record(text: str) -> tuple[str, dict[str, int]]:
    """`(commit id, {path: lines})` recorded in the index's generated block."""
    from coordinator_core.architecture_survey import render

    block = render._BLOCK_RE.search(text)
    body = block.group(0) if block else ""
    commit = _BLOCK_COMMIT_RE.search(body)
    if commit is None:
        raise NeedsRebaseline("the generated block names no commit")
    totals = None
    mapped: list[tuple[str, int]] = []
    unmapped: list[tuple[str, int]] = []
    for line in body.splitlines():
        if match := _TOTALS_RE.match(line):
            totals = tuple(map(int, match.groups()))
        elif match := _UNMAPPED_ROW_RE.match(line):
            unmapped.append((match[1], int(match[2])))
        elif match := _MAPPED_ROW_RE.match(line):
            mapped.append((match[1], int(match[2])))
    if totals is None:
        raise NeedsRebaseline("the generated block has no line counts")
    record = dict(mapped + unmapped)
    if (len(mapped), len(unmapped), sum(record.values())) != totals or len(record) != len(mapped) + len(unmapped):
        raise NeedsRebaseline("the generated block's rows do not add up to its totals line")
    return commit[1], record


def _git(root: str, args: list[str], data: bytes | None = None, *, bulk: bool = False) -> bytes:
    from coordinator_core.git.run import run_git

    result = run_git(["-C", root, *args], binary=True, input=data, bulk=bulk)
    if not result.ok:
        raise CouldNotFinish(f"git {args[0]} failed ({result.cause}): {result.stderr.strip()}")
    return result.stdout_bytes


def _diff(root: str, old: str, new: str, *, bulk: bool = False) -> list[tuple]:
    """`(status, old mode, new mode, path, added, removed)` per `.py`/`.js` file that differs between
    two trees; `added` and `removed` are None for a binary file."""
    out = _git(
        root,
        ["diff-tree", "-r", "--raw", "--numstat", "--no-renames", "-z", old, new, "--", *_PATHSPEC],
        bulk=bulk,
    )
    tokens = iter(out.decode("utf-8", "surrogateescape").split("\0"))
    raw: dict[str, tuple[str, str, str]] = {}
    numstat: dict[str, tuple[str, str]] = {}
    for token in tokens:
        if token.startswith(":"):
            old_mode, new_mode, _old_id, _new_id, status = token[1:].split()
            raw[next(tokens)] = (status, old_mode, new_mode)
        elif token:
            added, removed, path = token.split("\t", 2)
            numstat[path] = (added, removed)
    if raw.keys() != numstat.keys():
        raise CouldNotFinish("git diff-tree listed different files in its raw and numstat output")
    return [
        (*meta, path, *(None if n == "-" else int(n) for n in numstat[path]))
        for path, meta in raw.items()
    ]


def _admitted(paths: list[str], atlas) -> set[str]:
    """The paths the record holds: the source files the mapping rules count or report unmapped."""
    from coordinator_core.cartography.atlas_record import expand_recorded_mapping

    mapping = expand_recorded_mapping(paths, atlas)
    return set(mapping.uncatalogued).union(*mapping.by_system.values())


def _apply_diff(record: dict[str, int], changes: list[tuple], atlas) -> None:
    """Carry `record` forward over `changes`, in place."""
    admitted = _admitted([change[3] for change in changes], atlas)
    for status, old_mode, new_mode, path, added, removed in changes:
        if path not in admitted:
            continue
        was_file, is_file = old_mode.startswith("100"), new_mode.startswith("100")
        if status == "D" or not is_file:
            if was_file and path not in record:
                raise NeedsRebaseline(f"{path} was removed but is not recorded")
            record.pop(path, None)
            continue
        if added is None or removed is None:
            raise NeedsRebaseline(f"git reports {path} as binary")
        if status == "A" or not was_file:
            if path in record:
                raise NeedsRebaseline(f"{path} was added but is already recorded")
            # A symlink or submodule turned file is diffed against its one-line stand-in.
            count = added - removed + (0 if status == "A" else 1)
        elif path not in record:
            raise NeedsRebaseline(f"{path} changed but is not recorded")
        else:
            count = record[path] + added - removed
        if count < 0:
            raise NeedsRebaseline(f"the line count of {path} would be negative")
        record[path] = count


def _delta_record(root: str, sha: str, index_text: str, atlas) -> dict[str, int]:
    """The recorded counts brought up to commit `sha`; reads no mapped file."""
    recorded, record = _read_record(index_text)
    if sha.startswith(recorded):
        return record
    from coordinator_core.git.run import run_git

    if not run_git(["-C", root, "merge-base", "--is-ancestor", recorded, sha]).ok:
        raise NeedsRebaseline(f"the recorded commit {recorded} is not an ancestor of HEAD")
    _apply_diff(record, _diff(root, recorded, sha), atlas)
    return record


def _full_record(root: str, sha: str, atlas) -> dict[str, int]:
    """Every source file of commit `sha` with its line count; a binary file counts 0."""
    empty = _git(root, ["hash-object", "-t", "tree", "--stdin"], b"").decode("ascii").strip()
    changes = _diff(root, empty, sha, bulk=True)
    files = {path: added or 0 for _status, _old, new_mode, path, added, _removed in changes if new_mode.startswith("100")}
    return {path: files[path] for path in _admitted(list(files), atlas)}


def _regenerate(root: str, check: bool, rebaseline: bool) -> int:
    from coordinator_core.cartography.atlas_freshness import with_page_counts
    from coordinator_core.cartography.atlas_record import (
        expand_recorded_mapping,
        mapped_path_prefixes,
        parse_page_fingerprint,
        parse_recorded_atlas,
    )
    from coordinator_core.git.git_state import head_sha

    sha = head_sha(root)
    if not sha:
        raise CouldNotFinish(f"{root} is not a git checkout with a commit")
    base = Path(root)
    if not (base / _INDEX).is_file():
        raise CouldNotFinish(f"no atlas: {_INDEX} is missing")

    # The bytes each new file is computed from, and re-checked against before writing.
    read = {_INDEX: (base / _INDEX).read_bytes()}
    for page in sorted((base / _SYSTEMS_DIR).glob("*.md")):
        read[f"{_SYSTEMS_DIR}/{page.name}"] = page.read_bytes()
    texts = {rel: data.decode("utf-8") for rel, data in read.items()}
    atlas = parse_recorded_atlas(texts[_INDEX], [t for rel, t in texts.items() if rel != _INDEX])
    if atlas.error:
        raise CouldNotFinish(f"unreadable mapping rules: {atlas.error_detail}")
    if atlas.ordered_prefix_table:
        raise CouldNotFinish("this atlas uses the ordered-prefix layout, which this command does not serve")

    lines = _full_record(root, sha, atlas) if rebaseline else _delta_record(root, sha, texts[_INDEX], atlas)
    mapping = expand_recorded_mapping(list(lines), atlas)

    pages = {}
    for rel, text in texts.items():
        fingerprint = None if rel == _INDEX else parse_page_fingerprint(text)
        if fingerprint:
            pages[rel] = fingerprint[0]
    counts = Counts(
        mapping.by_system, lines, mapping.uncatalogued, len(set(pages.values())), mapped_path_prefixes(atlas)
    )

    new: dict[str, bytes] = {}
    index_text, problems = rewrite_index(texts[_INDEX], counts)
    if rebaseline or index_text != texts[_INDEX]:
        index_text, problems = rewrite_index(texts[_INDEX], counts, Stamp(date.today().isoformat(), sha))
    if index_text != texts[_INDEX]:
        new[_INDEX] = index_text.encode("utf-8")
    for rel, system in pages.items():
        members = mapping.by_system.get(system, ())
        data = with_page_counts(read[rel], len(members), sum(lines[p] for p in members))
        if data is not None:
            new[rel] = data

    for path in mapping.uncatalogued:
        print(f"unmapped: {path}")
    for problem in problems:
        print(problem, file=sys.stderr)
    if check:
        for rel in new:
            print(f"out of date: {rel}")
        return 1 if new else 0

    changed = [rel for rel in new if (base / rel).read_bytes() != read[rel]]
    if changed:
        raise CouldNotFinish(f"changed during the run, nothing written: {', '.join(changed)}")
    for rel, data in new.items():
        (base / rel).write_bytes(data)
        print(f"wrote {rel}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Command entry point; returns the exit code the module docstring defines."""
    parser = argparse.ArgumentParser(
        prog="file_index_regen", description="Regenerate the atlas file index and page counts."
    )
    parser.add_argument("--check", action="store_true", help="write nothing; exit 1 if a file is out of date")
    parser.add_argument("--rebaseline", action="store_true", help="recount every source file from HEAD, then write")
    parser.add_argument("--repo-root", help="default: the checkout holding the current directory")
    args = parser.parse_args(argv)
    try:
        if args.check and args.rebaseline:
            raise CouldNotFinish("--check and --rebaseline cannot be used together")
        root = args.repo_root
        if root is None:
            from coordinator_core.git.repo_root import show_toplevel

            root = show_toplevel()
            if root is None:
                raise CouldNotFinish("not inside a git checkout")
        return _regenerate(str(root), args.check, args.rebaseline)
    except Exception as exc:  # noqa: BLE001 -- every failure is exit 2, never "stale" or "current"
        print(f"file_index_regen: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
