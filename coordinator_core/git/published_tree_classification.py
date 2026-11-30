"""Pure classifier: which of a commit's published top-level names does the
landing allowlist (field 7 of its `publish-targets.portable` row) leave
unclassified?

Every function here is pure -- string/dict logic only, never a spawned
process, and no `coordinator_core.ops` import. `coordinator/bin/publish-allowlist-generate.py`
forbids the `coordinator_core.ops` edge on its side, and loading a
`coordinator/bin` script into the commit route from here would be the same
layering inversion the other direction. `_ROWS` and `_ALLOWLIST_FIELD`
duplicate the generator's constants on purpose; `test_published_tree_
classification.py`'s parity test pins the duplicate so it cannot drift
silently.

Callers do their own I/O: `touched_published_names` is a pure prefix test on
the pathspec's index keys, and `unclassified` takes an injected
`read_landing` so this module never opens a file itself.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

_ROWS: Tuple[Tuple[str, str], ...] = (
    ("agent-klabauter", "coordinator_core"),
    ("agent-klabauter-coordinator-bin", "coordinator/bin"),
)

#: Field index of the allowlist CSV in a `publish-targets.portable` row --
#: duplicates the generator's `_ALLOWLIST_FIELD`.
_ALLOWLIST_FIELD = 6

PORTABLE_PATH = "setup/publish-targets.portable"
DECLARATIONS_PATH = "setup/publish-allowlist-declarations.yaml"


def touched_published_names(paths: Sequence[str]) -> Dict[str, FrozenSet[str]]:
    result: Dict[str, set] = {}
    for row_name, source_subdir in _ROWS:
        prefix_parts = PurePosixPath(source_subdir).parts
        depth = len(prefix_parts)
        names = set()
        for p in paths:
            parts = PurePosixPath(p).parts
            if len(parts) <= depth:
                continue
            if parts[:depth] != prefix_parts:
                continue
            names.add(parts[depth])
        if names:
            result[row_name] = frozenset(names)
    return {k: v for k, v in result.items()}


def mirror_source_path(path: str, owner_repo: str) -> Optional[str]:
    """The agent-klabauter repo-relative source of `path` when it names a file under a publish-row
    destination of `owner_repo`'s checkout, else None.

    `path` is repo-relative, or absolute / `..`-relative with a component equal to `owner_repo`
    (any separator, any drive); the destination subdir must follow that component. Pure: reads
    only `_ROWS`, no filesystem."""
    if owner_repo not in {row for row, _ in _ROWS}:
        return None
    posix = path.replace("\\", "/")
    parts = [p for p in posix.split("/") if p not in ("", ".")]
    if posix.startswith("/") or (len(posix) > 1 and posix[1] == ":") or ".." in parts:
        if owner_repo not in parts:
            return None
        parts = parts[parts.index(owner_repo) + 1:]
    for _row, subdir in _ROWS:
        prefix = PurePosixPath(subdir).parts
        if len(parts) >= len(prefix) and tuple(parts[: len(prefix)]) == prefix:
            return "/".join(parts) + ("/" if posix.endswith("/") else "")
    return None


def field7_inclusions(portable_text: str, row_name: str) -> FrozenSet[str]:
    for line in portable_text.splitlines():
        if not line.startswith(f"{row_name}|"):
            continue
        fields = line.split("|")
        if len(fields) <= _ALLOWLIST_FIELD:
            return frozenset()
        entries = [e for e in fields[_ALLOWLIST_FIELD].split(",") if e]
        return frozenset(e for e in entries if not e.startswith("!"))
    return frozenset()


def deny_names(declarations_text: str, row_name: str) -> FrozenSet[str]:
    import yaml

    data = yaml.safe_load(declarations_text)
    if not isinstance(data, dict):
        return frozenset()
    rows = data.get("rows")
    if not isinstance(rows, dict):
        return frozenset()
    row = rows.get(row_name)
    if not isinstance(row, dict):
        return frozenset()
    deny_entries = row.get("deny") or []
    return frozenset(
        entry["name"] if isinstance(entry, dict) else entry for entry in deny_entries
    )


def with_inclusions(portable_text: str, additions: Dict[str, Sequence[str]]) -> str:
    """`portable_text` with each row's field 7 re-derived the way the generator
    derives it -- sorted inclusions, then the row's `!` exclusions -- after
    admitting `additions` (row name -> names). Rows not in `additions` are
    untouched."""
    lines = portable_text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        row_name = line.split("|", 1)[0]
        names = additions.get(row_name)
        if not names:
            continue
        body = line.rstrip("\r\n")
        eol = line[len(body):]
        fields = body.split("|")
        if len(fields) <= _ALLOWLIST_FIELD:
            continue
        entries = [e for e in fields[_ALLOWLIST_FIELD].split(",") if e]
        inclusions = {e for e in entries if not e.startswith("!")} | set(names)
        exclusions = [e for e in entries if e.startswith("!")]
        fields[_ALLOWLIST_FIELD] = ",".join(sorted(inclusions) + exclusions)
        lines[i] = "|".join(fields) + eol
    return "".join(lines)


def unclassified(
    touched: Dict[str, FrozenSet[str]],
    read_landing: Callable[[str], Optional[str]],
) -> List[Tuple[str, str]]:
    """Touched names the allowlist leaves unclassified; the landing path admits
    them with `with_inclusions` rather than refusing."""
    refused: List[Tuple[str, str]] = []
    portable_text = read_landing(PORTABLE_PATH)
    if portable_text is None:
        return refused
    for row_name, names in touched.items():
        inclusions = field7_inclusions(portable_text, row_name)
        missing = sorted(names - inclusions)
        if not missing:
            continue
        declarations_text = read_landing(DECLARATIONS_PATH)
        if declarations_text is None:
            continue
        denied = deny_names(declarations_text, row_name)
        for name in missing:
            if name not in denied:
                refused.append((row_name, name))
    return refused
