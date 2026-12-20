"""Witnessed test_targets record: scoped tests an EM supplied to a run through ``workflow.revise``.

Invariant: a supplied target lives only in a run's record dir (beside ``add_writes.jsonl``) and carries the
resolved session id of the supplying EM. Stdlib plus the session witness; spawns no process.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.session.declared_writes import declare_write

TEST_TARGETS_FILE = "test_targets.jsonl"
MAX_ENTRIES = 64


def validate(entries: object, root) -> list[str]:
    """Normalise ``test_targets`` to a deduped list of repo-relative test paths (a ``::node`` suffix is kept).

    Raises ``ValueError`` naming the first entry that is not a clean repo-relative test path or whose file is absent.
    """
    from coordinator_core.ops.dispatch_emit.run_artifacts import _norm_rel

    if not isinstance(entries, (list, tuple)):
        raise ValueError("test_targets must be a list of repo-relative test paths")
    if len(entries) > MAX_ENTRIES:
        raise ValueError(f"test_targets holds {len(entries)} entries; the cap is {MAX_ENTRIES}")
    from pathlib import PurePosixPath

    from coordinator_core.ops.dispatch_emit.pathspec import _is_test_file

    out: list[str] = []
    for i, raw in enumerate(entries):
        rel = _norm_rel(raw)
        if rel is None:
            raise ValueError(f"test_targets[{i}] {raw!r} is not a clean repo-relative path")
        file_rel = rel.split("::", 1)[0]
        if not (Path(root) / file_rel).is_file():
            raise ValueError(f"test_targets[{i}] {rel!r} does not exist under the repo root")
        if not _is_test_file(PurePosixPath(file_rel)):
            raise ValueError(f"test_targets[{i}] {rel!r} is not a test path")
        if rel not in out:
            out.append(rel)
    return out


def record(dir_: Path, targets: list[str], witness: str) -> Path:
    """Append one ``{path, witness, at}`` JSON line per target to ``dir_/test_targets.jsonl``."""
    from coordinator_core.atomic_append import append_line

    sink = Path(dir_) / TEST_TARGETS_FILE
    sink.parent.mkdir(parents=True, exist_ok=True)
    at = datetime.now(timezone.utc).isoformat()
    for t in targets:
        line = json.dumps({"path": t, "witness": witness, "at": at}, ensure_ascii=False)
        append_line(sink, (line + "\n").encode("utf-8"))
    declare_write(sink)
    return sink


def read(dirs: Iterable[Path]) -> list[str]:
    """Supplied targets across the dirs, first-seen order, deduplicated; never raises."""
    seen: dict[str, None] = {}
    for d in dirs:
        try:
            text = (Path(d) / TEST_TARGETS_FILE).read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        for line in text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            path = obj.get("path") if isinstance(obj, dict) else None
            if isinstance(path, str) and path:
                seen.setdefault(path, None)
    return list(seen)


def merge(base: Iterable[str], dirs: Iterable[Path]) -> tuple[str, ...]:
    """``base`` followed by every supplied target not already in it; the stage's manifest ``test_targets``."""
    out: dict[str, None] = dict.fromkeys(base)
    for t in read(dirs):
        out.setdefault(t, None)
    return tuple(out)


def witness(root) -> Optional[str]:
    """The resolved session id of the supplying caller, or None on any failure."""
    from coordinator_core.ops.dispatch_emit import run_add_writes

    return run_add_writes.witness(root)
