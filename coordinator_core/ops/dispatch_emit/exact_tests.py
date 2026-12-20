"""The exact per-run test list: validate it, pin it to the run's record directory, read it back, narrow a
stage's derived targets to it and report drift. Pure except `write_pin` and `read_pin`.

An entry is a repo-relative POSIX test file (`a/test_x.py`) or a node id (`a/test_x.py::Class::test_y`, a
`[param]` suffix accepted and not checked). The pin, not the manifest, is the one source every stage reads.
"""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Iterable, Optional, Sequence

KEY = "exact_tests"
PIN_NAME = "exact-tests.json"
DRIFT = "exact-list-drift"
SKIP_REASON = "not in the run's exact test list"
SCHEMA = 1


class ExactTestsRefused(ValueError):
    """The list cannot be honoured; `problems` holds one `entry: reason` line per bad entry."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("exact test list refused: " + "; ".join(self.problems))


class ExactTestsPinError(ValueError):
    """The pin is unreadable, tampered, empty or conflicts with a second list. Never an ordinary run."""


def _split(entry: str) -> tuple[str, str]:
    file_part, sep, node = entry.partition("::")
    return file_part, (node if sep else "")


def _strip_param(name: str) -> str:
    return name.partition("[")[0]


def _node_problem(source_path: Path, node: str) -> Optional[str]:
    try:
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        return f"file cannot be parsed to check the node ({type(exc).__name__})"
    scope: Sequence[ast.stmt] = tree.body
    segments = node.split("::")
    for i, raw in enumerate(segments):
        name = _strip_param(raw)
        found = None
        for stmt in scope:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and stmt.name == name:
                found = stmt
                break
        if found is None:
            return f"no function or class {name!r} in the file"
        if i < len(segments) - 1:
            if not isinstance(found, ast.ClassDef):
                return f"{name!r} is not a class, so it has no member {_strip_param(segments[i + 1])!r}"
            scope = found.body
    return None


def validate(root: Path, raw: object, *, created: Iterable[str] = ()) -> tuple[str, ...]:
    """The list normalised to repo-relative POSIX, in order, duplicates dropped. Raises `ExactTestsRefused`
    naming EVERY bad entry. `created` holds test files a row declares in writes: an absent file in it is
    allowed, and its nodes are not checked."""
    from coordinator_core.ops.dispatch_emit.ask_stage import _declared_target

    root = Path(root)
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ExactTestsRefused(["<list>: must be a non-empty list of test files or node ids"])
    allowed_absent = {str(c).replace("\\", "/").removeprefix("./") for c in created}
    problems: list[str] = []
    kept: dict[str, None] = {}
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            problems.append(f"{item!r}: not a non-empty string")
            continue
        target = _declared_target(item.strip(), root)
        if target is None:
            problems.append(f"{item}: not a test file path inside the repo")
            continue
        file_part, node = _split(target)
        path = root / file_part
        if not path.is_file():
            if file_part in allowed_absent:
                kept.setdefault(target, None)
            else:
                problems.append(f"{item}: file does not exist")
            continue
        if node:
            why = _node_problem(path, node)
            if why:
                problems.append(f"{item}: {why}")
                continue
        kept.setdefault(target, None)
    if problems:
        raise ExactTestsRefused(problems)
    return tuple(kept)


def _digest(tests: Sequence[str]) -> str:
    return hashlib.sha256(json.dumps(list(tests), ensure_ascii=True).encode("ascii")).hexdigest()


def _pin_path(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(Path(root), run_id) / PIN_NAME


def write_pin(root: Path, run_id: str, tests: Sequence[str]) -> Path:
    """Pin `tests` for the run, atomically. The same list again is a no-op; a different one raises
    `ExactTestsPinError`."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    tests = tuple(tests)
    if not tests:
        raise ExactTestsPinError("an empty list is never pinned")
    path = _pin_path(root, run_id)
    existing = read_pin(root, run_id)
    if existing is not None:
        if existing == tests:
            return path
        raise ExactTestsPinError(f"run {run_id} already pins a different exact test list")
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"schema": SCHEMA, "tests": list(tests), "sha256": _digest(tests)}
    atomic_write_bytes(path, (json.dumps(body, ensure_ascii=True, indent=2) + "\n").encode("ascii"))
    return path


def read_pin(root: Path, run_id: str) -> Optional[tuple[str, ...]]:
    """The run's pinned list, or None only when no pin file exists. An unreadable, tampered or empty pin
    raises `ExactTestsPinError`."""
    path = _pin_path(root, run_id)
    if not path.exists():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExactTestsPinError(f"exact test pin {path} is unreadable: {exc}") from exc
    if not isinstance(body, dict):
        raise ExactTestsPinError(f"exact test pin {path} is malformed or empty")
    tests = body.get("tests")
    if (
        body.get("schema") != SCHEMA
        or not isinstance(tests, list)
        or not tests
        or not all(isinstance(t, str) and t for t in tests)
    ):
        raise ExactTestsPinError(f"exact test pin {path} is malformed or empty")
    if body.get("sha256") != _digest(tests):
        raise ExactTestsPinError(f"exact test pin {path} fails its checksum")
    return tuple(tests)


def _base(entry: str) -> str:
    return _strip_param(entry) if "::" in entry else entry


def covers(tests: Iterable[str], target: str) -> bool:
    """True when a listed entry covers `target`. A file entry covers its nodes; a node entry covers itself
    and its `[param]` cases only."""
    t_file, t_node = _split(target)
    for entry in tests:
        e_file, e_node = _split(entry)
        if e_file != t_file:
            continue
        if not e_node:
            return True
        if t_node and (entry == target or (("[" not in entry) and _base(target) == entry)):
            return True
    return False


def _inside(entry: str, derived: str) -> bool:
    """True when the listed `entry` lies inside the derived target."""
    e_file, e_node = _split(entry)
    d_file, d_node = _split(derived)
    if e_file != d_file:
        return False
    if not d_node:
        return True
    return covers([entry], derived) or (bool(e_node) and entry == derived)


def narrow(tests: Sequence[str], derived: Iterable[str]) -> tuple[list[str], list[str]]:
    """(kept, skipped): kept holds the listed entries inside the derived targets, in list order (a derived
    file keeps its listed nodes); skipped holds the derived targets with no listed entry."""
    derived = list(dict.fromkeys(derived))
    kept: list[str] = []
    skipped: list[str] = []
    for target in derived:
        hits = [e for e in tests if _inside(e, target)]
        if not hits:
            skipped.append(target)
    for entry in tests:
        if any(_inside(entry, d) for d in derived) and entry not in kept:
            kept.append(entry)
    return kept, skipped


def drift(tests: Sequence[str], handed: Iterable[str]) -> list[str]:
    """The handed targets the list does not cover."""
    return [h for h in dict.fromkeys(handed) if not covers(tests, h)]
