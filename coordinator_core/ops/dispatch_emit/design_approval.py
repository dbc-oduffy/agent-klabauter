"""The design_approval writer: records a canvas board link and the PM's approval into the sizing's design_route block.

The single writer of `design_route.board_url` and `design_route.approval`; ask_gate routes its
`design_approval` record kind here. Spawns no process.
"""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from coordinator_core.canvas_harvest import model
from coordinator_core.design_registry import ARTIFACT_URL_RE
from coordinator_core.frontmatter.primitives import write_fm_nested_field
from coordinator_core.frontmatter.schema_validate import format_validation_errors, validate_frontmatter
from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.ops.dispatch_emit import design_route
from coordinator_core.session import record_homes

_SIZING_SCHEMA_PATH = (
    Path(__file__).resolve().parent.parent.parent / "frontmatter" / "schemas" / "sizing-object.schema.json"
)
_BOARD_URL = re.compile("https://" + ARTIFACT_URL_RE.pattern)
_MAX_MANIFEST_BYTES = 256 * 1024
_TAIL_WINDOW_BYTES = 8 * 1024 * 1024
_SHA256 = re.compile("[0-9a-f]{64}")


def _err(message: str) -> dict:
    return {"exit_code": 1, "error": message}


def _published_manifest(root: Path, harvest: str, board_id: str) -> tuple[dict, datetime]:
    path = contained_path(root / harvest, [root])
    if path is None:
        raise MutateAbort("design_approval: harvest.json escapes the repository")
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("expected a regular file")
        with path.open("rb") as stream:
            data = stream.read(_MAX_MANIFEST_BYTES + 1)
            written_at = datetime.fromtimestamp(os.fstat(stream.fileno()).st_mtime, timezone.utc)
        if len(data) > _MAX_MANIFEST_BYTES:
            raise ValueError("size limit exceeded")
        manifest = json.loads(data.decode("utf-8"))
        artifact, evidence = manifest["artifact"], manifest["harvest"]
        if manifest["schema"] != model.SCHEMA or not isinstance(evidence, dict):
            raise ValueError("invalid harvest record")
        if not isinstance(artifact["id"], str) or not isinstance(artifact["url"], str):
            raise ValueError("invalid artifact identity")
        harvested_at = model._instant(evidence["harvested_at"])
        if harvested_at is None:
            raise ValueError("invalid publication time")
        published_by = min(written_at, harvested_at + timedelta(seconds=1))
    except FileNotFoundError:
        raise MutateAbort(f"design_approval: {harvest} is missing; harvest the board first") from None
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise MutateAbort(f"design_approval: invalid harvest.json: {exc}") from None
    if artifact["id"] != board_id or artifact["url"] != f"claude.ai/artifact/{board_id}":
        raise MutateAbort("design_approval: harvest.json belongs to a different board")
    return evidence, published_by


def _current_reads(paths: list[Path], board_id: str, session_id: str, *, window: int | None) -> dict:
    """The board's current reads as harvest.json evidence; `window` bytes from each transcript's tail, None for the whole stream."""
    from coordinator_core.canvas_harvest.lift import lift

    before = [path.stat() for path in paths]
    if any(not stat.S_ISREG(info.st_mode) for info in before):
        raise ValueError("expected regular session transcripts")
    current = lift(paths, board_id, tail_bytes=window, unbounded=window is None)
    after = [path.stat() for path in paths]
    if any(
        (old.st_mtime_ns, old.st_size, old.st_ino) != (new.st_mtime_ns, new.st_size, new.st_ino)
        for old, new in zip(before, after)
    ):
        raise ValueError("session transcripts changed during validation")
    read, comments = current.artifact_read, current.comments
    if current.error or not read or not read.version or comments is None:
        raise ValueError("a versioned frame read and complete comments read are required")
    if current.session_id and current.session_id != session_id:
        raise ValueError("session identity mismatch")
    comments_read_at = model._instant(comments.read_at)
    if comments_read_at is None:
        raise ValueError("comments read has no timestamp")
    frames = [{"path": frame.path, "sha256": frame.sha256} for frame in read.frames]
    if any(_SHA256.fullmatch(frame["sha256"]) is None for frame in frames):
        raise ValueError("invalid frame digest")
    thread_ids = model.thread_ids(comments.threads)
    if any(not isinstance(thread_id, str) or not thread_id for thread_id in thread_ids):
        raise ValueError("invalid comment thread identity")
    return {
        "read_at": comments_read_at,
        "version": read.version,
        "frames": frames,
        "thread_ids": thread_ids,
        "latest_comment_at": model.latest_comment_at(comments.threads),
    }


def _require_current_evidence(board_id: str, evidence: dict, published_by: datetime) -> None:
    from coordinator_core.group_em.human_entry import transcript_paths
    from coordinator_core.ops.session_context import resolve_current_session_id

    session_id = resolve_current_session_id()
    paths = transcript_paths(session_id) if session_id else []
    # The newest reads sit at the tail; a tail that lacks them (frames read earlier) widens to the whole stream.
    try:
        sizes = sum(path.stat().st_size for path in paths)
        windows = [_TAIL_WINDOW_BYTES, None] if sizes > _TAIL_WINDOW_BYTES else [None]
    except OSError as exc:
        raise MutateAbort(f"design_approval: current main-loop evidence unavailable: {exc}") from None
    expected = None
    for window in windows:
        try:
            found = _current_reads(paths, board_id, session_id, window=window)
        except (model.HarvestError, OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError) as exc:
            if window is None:
                raise MutateAbort(f"design_approval: current main-loop evidence unavailable: {exc}") from None
            continue
        comments_read_at = found.pop("read_at")
        if all(key in evidence and evidence[key] == value for key, value in found.items()) and comments_read_at <= published_by:
            return
        expected = found
    if expected is not None and any(key not in evidence for key in expected):
        raise MutateAbort("design_approval: harvest.json is missing revision or comment evidence")
    raise MutateAbort("design_approval: harvest.json is stale or invalid; harvest the current board reads")


def record(repo_root, sizing_rel: str, *, board_url: str) -> dict:
    """Write board_url and approval {by: pm, at: now} into the sizing's design_route; `{"exit_code": 0}` or `{"exit_code": 1, "error"}`.

    Refuses, leaving the sizing bytes unchanged: a non-canvas or malformed block, an already-approved
    sizing, a blank board_url, a board_url that is not exactly `https://claude.ai/artifact/<id>`, and a
    missing, invalid or stale `<harvest>/harvest.json`. The stored approval is `{by, at}` only: the PM's verbatim
    ruling is not persisted here."""
    root = Path(repo_root)
    if not isinstance(board_url, str) or not board_url.strip():
        return _err("design_approval: board_url must be a non-empty string")
    url = board_url.strip()
    if _BOARD_URL.fullmatch(url) is None:
        return _err("design_approval: board_url must be exactly https://claude.ai/artifact/<id>")
    board_id = model.artifact_id_from_url(url)
    path = Path(sizing_rel)
    if not path.is_absolute():
        path = root / path
    path = contained_path(path, [Path(record_homes.home_dir(str(root), "sizings"))])
    if path is None:
        return _err(f"design_approval: sizing escapes the sizings home: {sizing_rel!r}")
    if not path.is_file():
        return _err(f"design_approval: sizing not found: {sizing_rel}")

    def mutate(old_text: str) -> str:
        try:
            doc = yaml.safe_load(old_text) or {}
        except Exception as exc:  # noqa: BLE001
            raise MutateAbort(f"design_approval: YAML parse error: {exc}") from exc
        if not isinstance(doc, dict):
            raise MutateAbort("design_approval: sizing is not a YAML mapping")
        raw = doc.get(design_route.DESIGN_ROUTE_KEY)
        if raw is None:
            raise MutateAbort("design_approval: the sizing records no design_route; only a canvas route takes an approval")
        errors = design_route.block_errors(raw)
        if errors:
            raise MutateAbort("design_approval: " + "; ".join(errors))
        block = design_route.wrap(raw)
        if block["route"] != "canvas":
            raise MutateAbort(f"design_approval: route is {block['route']}; only a canvas route takes an approval")
        if block["approval"] is not None:
            raise MutateAbort("design_approval: the canvas is already approved")
        if block["board_url"] is not None and block["board_url"] != url:
            raise MutateAbort("design_approval: the sizing names a different board")
        harvest = design_route.board_paths(doc, sizing_rel)["harvest"] + "harvest.json"
        evidence, published_by = _published_manifest(root, harvest, board_id)
        _require_current_evidence(board_id, evidence, published_by)
        block["board_url"] = url
        block["approval"] = {"by": "pm", "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        dumped = yaml.safe_dump(block, default_flow_style=False, sort_keys=False, allow_unicode=True, width=100000)
        text = write_fm_nested_field(old_text, design_route.DESIGN_ROUTE_KEY, "".join(f"  {line}\n" for line in dumped.splitlines()))
        try:
            new_doc = yaml.safe_load(text) or {}
        except Exception as exc:  # noqa: BLE001
            raise MutateAbort(f"design_approval: post-write YAML parse error: {exc}") from exc
        problems = validate_frontmatter(new_doc, _SIZING_SCHEMA_PATH)
        if problems:
            raise MutateAbort(f"design_approval: schema validation failed: {format_validation_errors(problems)}")
        return text

    try:
        locked_rmw(path, mutate, repo_root=root)
    except FileNotFoundError:
        return _err(f"design_approval: sizing disappeared: {sizing_rel}")
    except LockTimeout as exc:
        return _err(f"design_approval: timed out waiting for the file lock: {exc}")
    except MutateAbort as exc:
        return _err(str(exc.args[0]) if exc.args else "design_approval: mutation aborted")
    except Exception as exc:  # noqa: BLE001
        return _err(f"design_approval: {type(exc).__name__}: {exc}")
    return {"exit_code": 0}
