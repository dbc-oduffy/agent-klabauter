"""coordinator_core.write_guards._memory_evict -- evict the oldest memory file into a lesson.

``evict_oldest`` writes the oldest UTF-8 body file of a project ``memory/``
dir into one ``state/lessons/`` record (``queue_append``; the project root is
the payload ``cwd``'s repo, or ``QUEUE_APPEND_OUTPUT_ROOT`` in tests), removes
it together with every ``MEMORY.md`` index row linking it, and appends one
``{path, name, type, evicted_at, lesson}`` JSON line to
``memory-evictions.jsonl`` in the dir's parent (outside ``memory/``, so the
log counts toward no cap).
Order: lesson, verify body and source bytes, unlink, log, then drop index rows (a failed row drop is
tolerated, and runs even when the log write fails, so the index never keeps a
row for an unlinked file). Raises ``OSError`` on transfer failure; the caller degrades to a
deny. Spawns nothing.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISREG
from typing import Iterator, Optional

INDEX_NAME = "MEMORY.md"
LOG_NAME = "memory-evictions.jsonl"
LESSON_TAG = "evicted-from-memory"

_FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_LINK_TARGET_RE = re.compile(r"\]\(([^)\s]+)\)")


def _frontmatter_value(content: str, key: str) -> Optional[str]:
    m = _FM_RE.match(content)
    if not m:
        return None
    for line in m.group(1).splitlines():
        k, sep, v = line.partition(":")
        if sep and k.strip() == key:
            v = v.strip().strip("'\"").strip()
            return v or None
    return None


def _row_links(row: str, name: str) -> bool:
    return any(t == name for t in _LINK_TARGET_RE.findall(row))


def _drop_rows(index: Path, name: str) -> None:
    """Rewrite ``index`` without the ``"- "`` rows whose link target is ``name``."""
    try:
        text = index.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    lines = text.splitlines(keepends=True)
    kept = [ln for ln in lines if not (ln.startswith("- ") and _row_links(ln, name))]
    if len(kept) != len(lines):
        index.write_text("".join(kept), encoding="utf-8")


def _claim(out: str, cwd: Optional[str], session_id: str) -> None:
    """Claim the lesson for ``session_id`` so the commit carry picks it up;
    skipped silently when unclaimable."""
    if not session_id:
        return
    try:
        from coordinator_core.session import scope as session_scope
        from coordinator_core.write_guards._repo_root import resolve_repo_root

        root = resolve_repo_root(cwd)
        if not root:
            return
        rel = os.path.relpath(os.path.realpath(out), os.path.realpath(root))
        if not rel.startswith(".."):
            session_scope.touch_written_path(session_id, Path(rel).as_posix(), str(root))
    except Exception:
        return


def _write_lesson(
    content: str, name: str, cwd: Optional[str], session_id: str
) -> str:
    """Write ``content`` as one lesson record; absolute path. Raises ``OSError``."""
    import yaml

    try:
        from coordinator_core.ops.queue_append import prepare_queue_entry, write_prepared_entry
        from coordinator_core.write_guards._repo_root import resolve_repo_root

        root = resolve_repo_root(cwd)
        prepared = prepare_queue_entry(
            "lessons",
            title=_frontmatter_value(content, "name") or Path(name).stem,
            body=content,
            scope="project",
            status="open",
            tags=[LESSON_TAG],
            evidence=f"evicted from memory/{name} at the memory-store cap",
            caller_worktree=Path(root) if root else None,
            session_id=session_id or "",
        )
        if prepared.fields["body"] != content:
            raise OSError("lesson preparation changed memory text")
        # The queue's block scalar strips final newlines. Keep the validated fields and digest.
        document = yaml.safe_load(prepared.yaml_content)
        if document["body"] != content:
            document["body"] = content
            prepared = replace(prepared, yaml_content=yaml.safe_dump(document, sort_keys=False))
        result = write_prepared_entry(prepared)
        out = result.get("out_path")
    except Exception as exc:
        raise OSError(f"lesson write failed: {exc}") from exc
    if not out:
        raise OSError("lesson write returned no path")
    _claim(str(out), cwd, session_id)
    return str(out)


def eligible_bodies(mem_dir: Path) -> Iterator[tuple[Path, str]]:
    """The same ordered snapshots for index simulation and eviction."""
    files = [p for p in mem_dir.iterdir() if p.is_file() and p.name.casefold() != INDEX_NAME.casefold()]
    found = False
    for path in sorted(files, key=lambda p: (p.stat().st_mtime_ns, p.name)):
        if path.is_symlink():
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue
        found = True
        yield path, text
    if files and not found:
        raise OSError("no eligible UTF-8 memory body")


class TwoSavesPreserved(OSError):
    """Restoration collided with a concurrent save and both files are present."""

    def __init__(self, original: Path, held: Path) -> None:
        super().__init__(f"memory preserved at {held}, could not restore {original}")
        self.original = original
        self.held = held


def _retire(path: Path, source: bytes, lesson: Path, saved: bytes) -> None:
    # A concurrent save can replace the public name between a comparison and unlink.
    hold = Path(tempfile.mkdtemp(dir=path.parent, prefix=".evict-"))
    held = hold / path.name
    try:
        path.rename(held)
        try:
            if held.is_symlink() or held.read_bytes() != source or lesson.read_bytes() != saved:
                raise OSError("memory or lesson changed during eviction")
            held.unlink()
        except BaseException:
            try:
                if os.name == "nt":
                    held.rename(path)  # Windows rename refuses to replace an existing name.
                else:
                    os.link(held, path, follow_symlinks=False)
                    with suppress(OSError):
                        held.unlink()
            except OSError as exc:
                if isinstance(exc, FileExistsError):
                    both_files = False
                    with suppress(OSError):
                        both_files = S_ISREG(path.lstat().st_mode) and S_ISREG(held.lstat().st_mode)
                    if both_files:
                        raise TwoSavesPreserved(path, held) from exc
                raise OSError(f"memory preserved at {held}, could not restore {path}") from exc
            raise
    finally:
        with suppress(OSError):
            hold.rmdir()


def evict_oldest(
    mem_dir: Path, *, cwd: Optional[str] = None, session_id: str = ""
) -> Optional[dict]:
    """Retire the oldest eligible memory, or return None for an empty store."""
    victim = next(eligible_bodies(mem_dir), None)
    if victim is None:
        return None
    return evict_body(*victim, cwd=cwd, session_id=session_id)


def evict_body(
    oldest: Path, text: str, *, cwd: Optional[str] = None, session_id: str = ""
) -> dict:
    """Retire this exact candidate after reading the persisted lesson back."""
    import yaml

    mem_dir = oldest.parent
    source = text.encode("utf-8")
    if oldest.read_bytes() != source:
        raise OSError("memory changed before eviction")
    lesson = _write_lesson(text, oldest.name, cwd, session_id)
    saved = Path(lesson).read_bytes()
    try:
        persisted = yaml.safe_load(saved.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise OSError("cannot decode persisted lesson") from exc
    if not isinstance(persisted, dict) or persisted.get("body") != text:
        raise OSError("persisted lesson body differs from memory")
    _retire(oldest, source, Path(lesson), saved)
    if os.path.lexists(oldest):
        raise OSError("new memory appeared during eviction")

    record = {
        "path": str(oldest),
        "name": oldest.name,
        "type": _frontmatter_value(text, "type") or "unknown",
        "evicted_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "lesson": lesson,
    }
    try:
        with open(mem_dir.parent / LOG_NAME, "a", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\n")
    finally:
        try:
            _drop_rows(mem_dir / INDEX_NAME, oldest.name)
        except (OSError, UnicodeDecodeError):
            pass
    return record
