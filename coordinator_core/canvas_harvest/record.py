"""canvas_harvest.record - writes the harvest record directory from a lifted canvas read.

Every check and every frame read happens before the first write. Harvest.json is
written last; consumers verify the accompanying snapshot before accepting it.
Every write is claimed_write.replace_bytes. A removed file cannot be claimed and is returned
in RecordWrite.deleted for the committing session to name.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from datetime import datetime
from pathlib import Path

from coordinator_core.canvas_harvest import model
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.session.claimed_write import replace_bytes

_EXTRA_FILES = 3  # threads.rendered.txt, SETTLED.md, harvest.json
_MAX_FILE_BYTES = 8 * 1024 * 1024
_MAX_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_DIRECTORY_ENTRIES = 512


def file_stamp(path: Path) -> tuple:
    """Identity and change indicators of a regular evidence file."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("expected a regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def bounded_bytes(path: Path, limit: int, *, export_root: Path | None = None) -> bytes:
    """Read a bounded regular file without following substituted path components."""
    from coordinator_core.canvas_harvest.lift import _open_export, _owned

    path = path.absolute()
    temp = Path(tempfile.gettempdir())
    if path.is_relative_to(temp):
        path = temp.resolve() / path.relative_to(temp)
    root = Path(path.anchor)
    parts = path.relative_to(root).parts
    if not parts or ".." in parts:
        raise model.HarvestError(model.UNSAFE_PATH, str(path))
    checked = []
    current = root
    for index, part in enumerate(parts):
        current /= part
        info = current.lstat()
        expected = stat.S_ISREG if index == len(parts) - 1 else stat.S_ISDIR
        if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise model.HarvestError(model.UNSAFE_PATH, str(path))
        if export_root is not None and current != export_root and current.is_relative_to(export_root):
            if not _owned(info, index != len(parts) - 1):
                raise model.HarvestError(model.UNSAFE_PATH, str(path))
        checked.append((current, info))
    if export_root is not None and info.st_nlink != 1:
        raise model.HarvestError(model.UNSAFE_PATH, str(path))
    if info.st_size > limit:
        raise model.HarvestError(model.RECORD_TOO_LARGE, str(path))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(_open_export(root, parts, checked, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened) or not stat.S_ISREG(opened.st_mode):
            raise model.HarvestError(model.UNSAFE_PATH, str(path))
        if export_root is not None and (not _owned(opened, False) or opened.st_nlink != 1):
            raise model.HarvestError(model.UNSAFE_PATH, str(path))
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if len(data) > limit:
        raise model.HarvestError(model.RECORD_TOO_LARGE, str(path))
    if (opened.st_mtime_ns, opened.st_size) != (after.st_mtime_ns, after.st_size) or any(
        not os.path.samestat(before, component.lstat()) for component, before in checked
    ):
        raise model.HarvestError(model.UNSAFE_PATH, f"file changed during read: {path}")
    return data


def _check_prior_record(out_dir: Path, artifact_id: str) -> None:
    prior = out_dir / "harvest.json"
    if not prior.is_file():
        return
    try:
        prior_id = json.loads(bounded_bytes(prior, 256 * 1024))["artifact"]["id"]
    except (OSError, ValueError, KeyError, TypeError, model.HarvestError):
        raise model.HarvestError(model.RECORD_UNPARSEABLE, str(prior.name)) from None
    if prior_id != artifact_id:
        raise model.HarvestError(
            model.RECORD_ARTIFACT_MISMATCH, f"record holds {prior_id!r}, harvest is of {artifact_id!r}"
        )


def _frame_source(frame: model.FrameSource, transcript_dir) -> Path:
    source = Path(frame.saved_to)
    if source.is_absolute():
        return source
    if transcript_dir is None:
        raise model.HarvestError(model.FRAME_SOURCE_MISSING, f"{frame.saved_to!r} has no transcript directory")
    base = Path(transcript_dir)
    resolved = contained_path(base / source, [base])
    if resolved is None:
        raise model.HarvestError(model.UNSAFE_PATH, f"{frame.saved_to!r} resolves outside the transcript directory")
    return base / source


def _stale(directory: Path, keep: set, pattern: str) -> list:
    if not directory.exists() and not directory.is_symlink():
        return []
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise model.HarvestError(model.UNSAFE_PATH, str(directory))
    count = 0
    stale = []
    pending = [directory]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                count += 1
                if count > _MAX_DIRECTORY_ENTRIES:
                    raise model.HarvestError(model.RECORD_TOO_LARGE, "snapshot directory exceeds ceiling")
                path = Path(entry.path)
                info = entry.stat(follow_symlinks=False)
                if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise model.HarvestError(model.UNSAFE_PATH, str(path))
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif not stat.S_ISREG(info.st_mode):
                    raise model.HarvestError(model.UNSAFE_PATH, str(path))
                elif path not in keep and (pattern == "**/*" or path.suffix == ".json"):
                    stale.append(path)
    return sorted(stale)


def snapshot_digest(payloads: dict[Path, bytes], out_dir: Path) -> str:
    """Digest the complete snapshot, including paths and rendered/thread bytes."""
    entries = sorted((path.relative_to(out_dir).as_posix(), hashlib.sha256(data).hexdigest())
                     for path, data in payloads.items())
    return hashlib.sha256(model.dump_json(entries)).hexdigest()


def snapshot_payloads(lifted: model.Lifted, out_dir: Path) -> dict[Path, bytes]:
    """Validate all sources and assemble the complete bounded snapshot before publication."""
    out_dir = Path(out_dir)
    read = lifted.artifact_read
    if read is None:
        raise model.HarvestError(model.NO_MAIN_LOOP_READ, "no artifact read to record")
    comments = lifted.comments
    threads = list(comments.threads) if comments is not None else []
    rendered = comments.rendered_text if comments is not None else ""
    frames = list(read.frames)

    # Ceiling counts project/** only; lift drops type runtime files, so frames holds none in production.
    count = sum(model.is_project_file(f.path) for f in frames) + len(threads) + _EXTRA_FILES
    if count > model.MAX_RECORD_FILES:
        raise model.HarvestError(model.RECORD_TOO_LARGE, f"{count} files, ceiling {model.MAX_RECORD_FILES}")

    frames_dir = out_dir / "frames"
    threads_dir = out_dir / "threads"
    frame_targets = [model.safe_child(frames_dir, f.path) for f in frames]
    ids = model.thread_ids(threads)
    thread_targets = [model.safe_child(threads_dir, f"{tid}.json") for tid in ids]
    tree = {target for path in frame_targets + thread_targets for target in (path, *path.parents)
            if target != out_dir and target.is_relative_to(out_dir)}
    if len(tree) > _MAX_DIRECTORY_ENTRIES:
        raise model.HarvestError(model.RECORD_TOO_LARGE, "snapshot directory exceeds ceiling")
    for names, what in (([f.path for f in frames], "frame path"), ([f"{t}.json" for t in ids], "thread id")):
        folded = [n.casefold() for n in names]
        if len(set(folded)) != len(folded):
            raise model.HarvestError(model.UNSAFE_PATH, f"two {what}s equal under case-folding")

    sources = [_frame_source(frame, lifted.transcript_dir) for frame in frames]
    payloads = {target: model.dump_json(thread) for target, thread in zip(thread_targets, threads)}
    payloads[out_dir / "threads.rendered.txt"] = rendered.encode("utf-8")
    total = sum(len(data) for data in payloads.values())
    try:
        sizes = [source.stat().st_size for source in sources]
    except OSError as exc:
        raise model.HarvestError(model.FRAME_SOURCE_MISSING, str(exc)) from None
    if total + sum(sizes) > _MAX_TOTAL_BYTES or any(size > _MAX_FILE_BYTES for size in sizes) or any(
        len(data) > _MAX_FILE_BYTES for data in payloads.values()
    ):
        raise model.HarvestError(model.RECORD_TOO_LARGE, "snapshot byte ceiling exceeded")
    frame_payloads = {}
    from coordinator_core.canvas_harvest.lift import _export_root

    runtime_root = _export_root()
    for frame, source, target in zip(frames, sources, frame_targets):
        try:
            export = runtime_root if runtime_root and source.is_relative_to(runtime_root / "claude") else None
            data = bounded_bytes(source, min(_MAX_FILE_BYTES, _MAX_TOTAL_BYTES - total), export_root=export)
        except OSError:
            raise model.HarvestError(model.FRAME_SOURCE_MISSING, str(frame.saved_to)) from None
        if hashlib.sha256(data).hexdigest() != frame.sha256:
            raise model.HarvestError(model.FRAME_SHA_MISMATCH, frame.path)
        total += len(data)
        frame_payloads[target] = data
    return {**frame_payloads, **payloads}


def write_record(lifted: model.Lifted, out_dir, now: datetime, *, account: str | None = None,
                 reader_agent_id: str | None = None) -> model.RecordWrite:
    """Write the bounded snapshot and its manifest, carrying verified session/reader provenance."""
    out_dir = Path(out_dir)
    payloads = snapshot_payloads(lifted, out_dir)
    read = lifted.artifact_read
    threads = lifted.comments.threads if lifted.comments else []
    _check_prior_record(out_dir, read.artifact_id)
    deleted = _stale(out_dir / "frames", set(payloads), "**/*") + _stale(out_dir / "threads", set(payloads), "*.json")

    harvest = {
        "schema": model.SCHEMA,
        "artifact": {
            "url": f"claude.ai/artifact/{read.artifact_id}",
            "id": read.artifact_id,
            "title": read.title,
            "type": read.type,
        },
        "harvest": {
            "harvested_at": model.utc_string(now),
            "account": account,
            "version": read.version,
            "thread_ids": model.thread_ids(threads),
            "latest_comment_at": model.latest_comment_at(threads),
            "frames": [{"path": f.path, "sha256": f.sha256} for f in read.frames],
            "snapshot_sha256": snapshot_digest(payloads, out_dir),
        },
    }
    if lifted.session_id:
        harvest["harvest"]["provenance"] = {"session_id": lifted.session_id, "reader_agent_id": reader_agent_id}

    manifest = model.dump_json(harvest)
    if len(manifest) > 256 * 1024:
        raise model.HarvestError(model.RECORD_TOO_LARGE, "manifest byte ceiling exceeded")
    written = [replace_bytes(target, data) for target, data in payloads.items()]

    for path in deleted:
        path.unlink()

    written.append(replace_bytes(out_dir / "harvest.json", manifest))
    return model.RecordWrite(written=tuple(written), deleted=tuple(deleted))
