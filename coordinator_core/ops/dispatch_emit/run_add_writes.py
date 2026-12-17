"""Witnessed add_writes record: out-of-footprint paths an EM admitted to a chunk of a fired run.

Invariant: an admission lives only in a run's record dir (beside ``notes.jsonl``) and carries the
resolved session id of the admitting EM. Stdlib plus read-only owner lookups; spawns no process.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.session.declared_writes import declare_write
from coordinator_core.session.record_homes import home_dir

ADD_WRITES_FILE = "add_writes.jsonl"
WIDEN_ROW_FILE = "widen_row.jsonl"
MAX_ENTRIES = 64
REASON_CAP = 500
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DRIVE = re.compile(r"^[A-Za-z]:")
_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_RECORD_PREFIX = Path(home_dir("", "warp")).as_posix() + "/"


def validate(entries: object, verb: str = "add_writes") -> list[dict]:
    """Normalise ``[{chunk, path, reason}]``; raise ``ValueError`` naming the first bad entry.

    ``verb`` labels every refusal message (``add_writes`` or ``widen_row``). Paths are normalised
    backslash to slash with ``./`` stripped.
    """
    from coordinator_core.ops.dispatch_emit.run_artifacts import _norm_rel

    if not isinstance(entries, (list, tuple)):
        raise ValueError(f"{verb} must be a list of {{chunk, path, reason}}")
    if len(entries) > MAX_ENTRIES:
        raise ValueError(f"{verb} holds {len(entries)} entries; the cap is {MAX_ENTRIES}")
    out: list[dict] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"{verb}[{i}] is not an object with chunk, path and reason")
        chunk = entry.get("chunk")
        chunk = chunk.strip() if isinstance(chunk, str) else ""
        if not chunk:
            raise ValueError(f"{verb}[{i}].chunk is empty")
        raw_path = entry.get("path")
        external = verb == "widen_row" and _is_absolute(raw_path)
        if external:
            path = _external_path(raw_path, verb, i)
        else:
            path = _norm_rel(raw_path)
            if path is None:
                raise ValueError(f"{verb}[{i}].path {raw_path!r} is not a clean repo-relative path")
            if path.startswith(_RECORD_PREFIX):
                raise ValueError(f"{verb}[{i}].path {path!r} is under {_RECORD_PREFIX}; the record dir lands with the run")
        reason = entry.get("reason")
        reason = reason.strip() if isinstance(reason, str) else ""
        if not reason:
            raise ValueError(f"{verb}[{i}].reason is empty")
        item = {"chunk": chunk, "path": path, "reason": reason[:REASON_CAP]}
        if external:
            item["scope"] = "external"
            item["receipt"] = "ext-" + hashlib.sha256(f"{chunk}|{path}|{item['reason']}".encode("utf-8")).hexdigest()[:16]
        _validate_author(entry, item, verb, i)
        _validate_scope(entry, item, verb, i)
        out.append(item)
    return out


def _is_absolute(raw_path: object) -> bool:
    if not isinstance(raw_path, str):
        return False
    text = raw_path.strip().replace("\\", "/")
    return text.startswith("/") or bool(_DRIVE.match(text))


def _external_path(raw_path: str, verb: str, i: int) -> str:
    """The posix absolute path of ``raw_path`` when strictly under ``paths.scratch_root``; else raise ``ValueError`` naming the key.

    Containment (``..`` refusal, symlink escape) is ``scratch_outputs.resolve`` on the root-relative remainder."""
    from coordinator_core import machine_resolver
    from coordinator_core.ops.dispatch_emit import scratch_outputs as so

    label = f"{verb}[{i}].path {raw_path!r}"
    try:
        root_raw = machine_resolver.registry_get(so.SCRATCH_ROOT_KEY)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"{label}: cannot read {so.SCRATCH_ROOT_KEY}: {exc}") from exc
    if not isinstance(root_raw, str) or not root_raw.strip():
        raise ValueError(f"{label}: {so.SCRATCH_ROOT_KEY} is unset; an absolute path needs it")
    root = root_raw.strip().replace("\\", "/").rstrip("/")
    text = raw_path.strip().replace("\\", "/")
    drive = bool(_DRIVE.match(root))
    probe, base = (text.casefold(), root.casefold()) if drive else (text, root)
    if not probe.startswith(base + "/") or len(text) <= len(root) + 1:
        raise ValueError(f"{label} is not strictly under {so.SCRATCH_ROOT_KEY} ({root})")
    rel = text[len(root) + 1:]
    try:
        so.resolve(so.parse(f"{verb}[{i}]", [f"scratch_root:{rel}"])[0], run_dir=Path("."), get=lambda _k: root_raw.strip())
    except (so.ScratchOutputError, OSError, RuntimeError) as exc:
        raise ValueError(f"{label} escapes {so.SCRATCH_ROOT_KEY} ({root}): {exc}") from exc
    return text


def _validate_author(entry: dict, item: dict, verb: str, i: int) -> None:
    """Copy a non-empty ``author`` agent type onto ``item``; only ``widen_row`` accepts one."""
    if "author" not in entry:
        return
    if verb != "widen_row":
        raise ValueError(f"{verb}[{i}] carries author; only widen_row binds an author")
    author = entry["author"]
    author = author.strip() if isinstance(author, str) else ""
    if not author:
        raise ValueError(f"{verb}[{i}].author must be a non-empty agent type string")
    item["author"] = author


def _validate_scope(entry: dict, item: dict, verb: str, i: int) -> None:
    """Copy a well-formed ``hunks`` / ``patch_sha`` of ``entry`` onto ``item``; only ``add_writes`` accepts them."""
    has_hunks, has_sha = "hunks" in entry, "patch_sha" in entry
    if not (has_hunks or has_sha):
        return
    if verb != "add_writes":
        raise ValueError(f"{verb}[{i}] carries hunks or patch_sha; only add_writes admits part of a file")
    if has_hunks:
        hunks = entry["hunks"]
        if not isinstance(hunks, (list, tuple)) or not hunks:
            raise ValueError(f"{verb}[{i}].hunks must be a non-empty list of '@@ -a,b +c,d @@' headers")
        headers = []
        for h in hunks:
            parsed = parse_header(h)
            if parsed is None:
                raise ValueError(f"{verb}[{i}].hunks entry {h!r} is not a '@@ -a,b +c,d @@' header")
            headers.append(format_header(*parsed))
        item["hunks"] = list(dict.fromkeys(headers))
    if has_sha:
        sha = entry["patch_sha"]
        if not isinstance(sha, str) or not _SHA256.match(sha.strip().lower()):
            raise ValueError(f"{verb}[{i}].patch_sha {sha!r} is not a 64-hex sha256")
        item["patch_sha"] = sha.strip().lower()


def parse_header(text: object) -> Optional[tuple[int, int, int, int]]:
    """``(old_start, old_len, new_start, new_len)`` of a ``@@ -a[,b] +c[,d] @@`` header (omitted length is 1); None when malformed."""
    m = _HEADER.match(text.strip()) if isinstance(text, str) else None
    if not m:
        return None
    os_, ol, ns, nl = m.groups()
    return int(os_), 1 if ol is None else int(ol), int(ns), 1 if nl is None else int(nl)


def format_header(old_start: int, old_len: int, new_start: int, new_len: int) -> str:
    """The canonical ``@@ -a,b +c,d @@`` header with both lengths explicit."""
    return f"@@ -{old_start},{old_len} +{new_start},{new_len} @@"


def live_hunks(diff_text: str) -> list[dict]:
    """Hunks of one path's ``git diff -U0`` text in file order: ``{header, old_start, old_len, new_start, new_len, sha, text}``.

    ``text`` is the canonical hunk (normalised header plus body lines, LF, each line newline-terminated);
    ``sha`` is its sha256. Pure; a non-string yields ``[]``."""
    if not isinstance(diff_text, str):
        return []
    hunks: list[dict] = []
    cur: Optional[tuple[tuple[int, int, int, int], list[str]]] = None
    for line in diff_text.replace("\r\n", "\n").split("\n"):
        if line.startswith("@@"):
            parsed = parse_header(line)
            if cur is not None:
                hunks.append(_seal(*cur))
            cur = (parsed, []) if parsed is not None else None
        elif line.startswith("diff --git "):
            if cur is not None:
                hunks.append(_seal(*cur))
            cur = None
        elif cur is not None and line[:1] in ("+", "-", "\\"):
            cur[1].append(line)
    if cur is not None:
        hunks.append(_seal(*cur))
    return hunks


def _seal(nums: tuple[int, int, int, int], body: list[str]) -> dict:
    header = format_header(*nums)
    text = header + "\n" + "".join(b + "\n" for b in body)
    return {
        "header": header, "old_start": nums[0], "old_len": nums[1], "new_start": nums[2], "new_len": nums[3],
        "sha": hashlib.sha256(text.encode("utf-8")).hexdigest(), "text": text,
    }


def patch_digest(hunks: Iterable[dict]) -> str:
    """sha256 over the canonical text of ``hunks`` in the order given (file order)."""
    return hashlib.sha256("".join(h["text"] for h in hunks).encode("utf-8")).hexdigest()


def resolve_scope(root, entries: list[dict]) -> list[dict]:
    """``entries`` with each hunk-scoped one resolved against the live ``git diff HEAD`` and pinned.

    A pinned entry carries ``hunks`` as ``[{header, old_start, old_len, new_start, new_len, sha}]`` and
    ``patch_sha`` (the canonical hash of the selected set). Whole-path entries pass through untouched and
    spawn nothing. Raises ``ValueError`` naming the header or the expected and actual hash on a mismatch."""
    return [_resolve_one(root, e) if ("hunks" in e or "patch_sha" in e) else e for e in entries]


def _resolve_one(root, entry: dict) -> dict:
    from coordinator_core.git.run import run_git

    path = entry["path"]
    res = run_git(["diff", "-U0", "--no-color", "--no-ext-diff", "HEAD", "--", path], cwd=str(root))
    if res.returncode:
        raise ValueError(f"add_writes {path}: cannot read the live diff against HEAD")
    live = live_hunks(res.stdout)
    if not live:
        raise ValueError(f"add_writes {path}: has no hunk differing from HEAD to adopt")
    wanted = entry.get("hunks")
    if wanted is None:
        selected = live
    else:
        by_header = {h["header"]: h for h in live}
        missing = [h for h in wanted if h not in by_header]
        if missing:
            raise ValueError(
                f"add_writes {path}: hunk {missing[0]} is not a live hunk; live hunks are "
                + ", ".join(by_header)
            )
        picked = set(wanted)
        selected = [h for h in live if h["header"] in picked]
    actual = patch_digest(selected)
    expected = entry.get("patch_sha")
    if expected is not None and expected != actual:
        raise ValueError(f"add_writes {path}: patch_sha mismatch: expected {expected}, live hunks hash to {actual}")
    pins = [{k: h[k] for k in ("header", "old_start", "old_len", "new_start", "new_len", "sha")} for h in selected]
    return {**entry, "hunks": pins, "patch_sha": actual}


def witness(root) -> Optional[str]:
    """The resolved session id of the admitting caller, or None on any failure."""
    try:
        from coordinator_core.session import core as session_core

        sid = session_core.resolve_session_id(str(root))
    except Exception:  # noqa: BLE001 -- an unresolvable witness is a refusal upstream, never a raise
        return None
    return sid if isinstance(sid, str) and sid.strip() else None


def foreign_owned(root, run_id: str, paths: Iterable[str]) -> dict[str, str]:
    """``{path: owning_run_id}`` for paths another live run claims; this run's own id is dropped."""
    from coordinator_core.authoring_leaks import run_owner

    owners = run_owner.owning_runs(root, list(paths))
    return {p: r for p, r in owners.items() if r and r != run_id}


def record(dir_: Path, entries: list[dict], witness: str) -> Path:
    """Append one ``{chunk, path, reason, witness, at}`` JSON line per entry to ``dir_/add_writes.jsonl``."""
    return _append_lines(dir_, ADD_WRITES_FILE, entries, witness)


def record_widen_row(dir_: Path, entries: list[dict], witness: str) -> Path:
    """Append one ``{chunk, path, reason, witness, at}`` JSON line per entry to ``dir_/widen_row.jsonl``; never touches ``add_writes.jsonl``."""
    return _append_lines(dir_, WIDEN_ROW_FILE, entries, witness)


def _append_lines(dir_: Path, name: str, entries: list[dict], witness: str) -> Path:
    from coordinator_core.atomic_append import append_line

    sink = Path(dir_) / name
    sink.parent.mkdir(parents=True, exist_ok=True)
    at = datetime.now(timezone.utc).isoformat()
    for e in entries:
        obj = {"chunk": e["chunk"], "path": e["path"], "reason": e["reason"], "witness": witness, "at": at}
        for key in ("hunks", "patch_sha", "scope", "receipt", "author"):
            if e.get(key):
                obj[key] = e[key]
        line = json.dumps(obj, ensure_ascii=False)
        append_line(sink, (line + "\n").encode("utf-8"))
    declare_write(sink)
    return sink


def read(dirs: Iterable[Path]) -> list[str]:
    """Admitted paths across the dirs, first-seen order, deduplicated; never raises. Excludes widen_row lines."""
    return _read_paths(dirs, ADD_WRITES_FILE)


def read_widen_row(dirs: Iterable[Path]) -> list[str]:
    """Widened paths from ``widen_row.jsonl`` across the dirs, first-seen order, deduplicated; never raises. Audit-trail reader only: row stamping rides the ``widened`` path, so no engine step consumes this file."""
    return _read_paths(dirs, WIDEN_ROW_FILE)


def _read_paths(dirs: Iterable[Path], name: str) -> list[str]:
    seen: dict[str, None] = {}
    for d in dirs:
        try:
            text = (Path(d) / name).read_text(encoding="utf-8")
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


def read_hunk_pins(dirs: Iterable[Path]) -> dict[str, list[dict]]:
    """``{path: [pin]}`` for paths admitted by hunk, across the dirs, first-seen order, pins deduplicated by sha and old range; never raises.

    A pin is ``{header, old_start, old_len, new_start, new_len, sha}``. A path any line of which admits it
    whole (no ``hunks``) is whole-adopted and absent here. ``read()`` still lists every admitted path."""
    pins: dict[str, list[dict]] = {}
    whole: set[str] = set()
    for d in dirs:
        try:
            text = (Path(d) / ADD_WRITES_FILE).read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        for line in text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            path = obj.get("path") if isinstance(obj, dict) else None
            if not (isinstance(path, str) and path):
                continue
            hunks = obj.get("hunks")
            if not isinstance(hunks, list) or not hunks:
                whole.add(path)
                continue
            bucket = pins.setdefault(path, [])
            for h in hunks:
                if isinstance(h, dict) and isinstance(h.get("sha"), str) and not any(
                    p["sha"] == h["sha"] and p.get("old_start") == h.get("old_start") and p.get("old_len") == h.get("old_len")
                    for p in bucket
                ):
                    bucket.append(h)
    return {p: v for p, v in pins.items() if p not in whole and v}


def add_writes_call(run_id: str, entries: list[dict]) -> str:
    """The ``coordinator-invoke workflow.revise`` call text that admits ``entries`` to ``run_id``; a ``'`` in the JSON is shell-escaped as ``'\\''``.

    A hunk-scoped entry carries ``hunks`` (header strings) and ``patch_sha``."""
    items = []
    for e in entries:
        item = {"chunk": e["chunk"], "path": e["path"], "reason": e["reason"]}
        if e.get("hunks"):
            item["hunks"] = [h if isinstance(h, str) else h["header"] for h in e["hunks"]]
        if e.get("patch_sha"):
            item["patch_sha"] = e["patch_sha"]
        items.append(item)
    payload = {"run_id": run_id, "add_writes": items}
    body = json.dumps(payload, ensure_ascii=False).replace("'", "'\\''")
    return "coordinator-invoke workflow.revise '" + body + "'"
