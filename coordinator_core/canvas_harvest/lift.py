"""canvas_harvest.lift - one sequential transcript read yields a session's main-loop reads of one artifact.

Reads each transcript once in binary, parses only lines that hold an artifact tool name or a
tool-use id already seen, skips sidechain records (except those of the one named
`reader_agent_id`) and a final line with no newline (a record mid-write), and never spawns.
The result is whole or a named model.HarvestError.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Optional
from uuid import UUID

from coordinator_core.canvas_harvest import model

_TOOL_NAMES = ("Artifact", "ArtifactComments")
_MCP_PREFIX = "mcp__claude-artifacts__"
_MCP_PREFIX_BYTES = _MCP_PREFIX.encode()
_MCP_READS = {
    "list_files": ("Artifact", "list"),
    "read_artifact": ("Artifact", "read"),
    "read_file": ("Artifact", "read"),
    "read_comments": ("ArtifactComments", "read"),
    "read_all_comments": ("ArtifactComments", "read"),
}
_READ_ACTIONS = frozenset(  # actions that read; any other action is a write and is skipped
{"read", "list", "files", "get", "view", "comments"})
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_MAX_RESOURCE_BYTES = 8 * 1024 * 1024
_MAX_TOTAL_RESOURCE_BYTES = 16 * 1024 * 1024
_MISSING_SHOWN = 8
_MAX_TRANSCRIPT_BYTES = 32 * 1024 * 1024
_RESOURCE = re.compile(
    r"\[Resource from claude-artifacts at ([^\]\r\n]+)\] Binary content \(([^,\r\n]+), (\d{1,8}(?:\.\d{1,3})?)(B|KB|MB)\) saved to ([^\r\n]+)"
)


_UNITS = {"B": 1, "KB": 1024, "MB": 1024 * 1024}


def _size_agrees(shown: str, unit: str, size: int) -> bool:
    # The server prints a rounded size ("4.4KB"); exact size is bound later by stat and sha256.
    if unit == "B" and "." not in shown:
        return int(shown) == size
    decimals = len(shown.partition(".")[2])
    return abs(size / _UNITS[unit] - float(shown)) <= 0.5 * 10 ** -decimals + 1e-9


def _mcp_slug(artifact_id: str) -> str | None:
    # The provider's short URL encodes the UUID as a base58btc integer.
    if not artifact_id or len(artifact_id) > 22 or (len(artifact_id) > 1 and artifact_id.startswith("1")):
        return None
    value = 0
    for char in artifact_id:
        digit = _BASE58.find(char)
        if digit < 0:
            return None
        value = value * 58 + digit
    return str(UUID(int=value)) if value < 1 << 128 else None


def _export_root() -> Path | None:
    root = Path(tempfile.gettempdir()).resolve()
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if not local or not root.is_relative_to(Path(local).resolve()):
            return None
    return root


def _owned(info, directory: bool) -> bool:
    return (
        (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        and (os.name == "nt" or (info.st_uid == os.getuid() and not info.st_mode & 0o022))
    )


def _session_export_root(transcript: Path, sid: str, agent: str | None) -> Path | None:
    from coordinator_core.group_em.human_entry import _projects_root

    projects = _projects_root().resolve()
    path = transcript.absolute()
    parts = path.relative_to(projects).parts
    suffix = (sid, "subagents", f"agent-{agent}.jsonl") if agent else (f"{sid}.jsonl",)
    if len(parts) != len(suffix) + 1 or parts[1:] != suffix or model._part_refusal(parts[0]):
        return None
    current = projects
    for index, part in enumerate(parts):
        current /= part
        if not _owned(current.lstat(), index < len(parts) - 1):
            return None
    temp = _export_root()
    # The runtime names the folder under claude/ by a hash of the project, not by the projects-dir name.
    return temp / "claude" if temp else None


def _exported_file(saved: str, transcript: Path, sid: str, agent: str | None, slug: str,
                   name: str, size: int, digest: str) -> Path | None:
    if any(model._part_refusal(part) for part in name.split("/")):
        return None
    try:
        root = _export_root()
        exports = _session_export_root(transcript, sid, agent)
        source = Path(saved)
        if root is None or exports is None or not source.is_absolute():
            return None
        # On macOS the runtime can spell the system temp root through /var.
        temp_spelling = Path(tempfile.gettempdir())
        if source.is_relative_to(temp_spelling):
            source = root / source.relative_to(temp_spelling)
        shape = (sid, "scratchpad", "artifact-files", slug, *name.split("/"))
        under = source.relative_to(exports).parts
        if not under or under[0] in (".", "..") or under[1:] != shape:
            return None
        parts = source.relative_to(root).parts
        current = root
        checked = []
        for index, part in enumerate(parts):
            current /= part
            info = current.lstat()
            last = index == len(parts) - 1
            if not _owned(info, not last):
                return None
            checked.append((current, info))
        if info.st_nlink != 1 or info.st_size != size:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(_open_export(root, parts, checked, flags), "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not os.path.samestat(info, opened) or not _owned(opened, False) or opened.st_size != size:
                return None
            if any(not os.path.samestat(before, path.lstat()) for path, before in checked):
                return None
            data = handle.read(size + 1)
        if len(data) == size and hashlib.sha256(data).hexdigest() == digest:
            return source
    except (OSError, ValueError, RuntimeError):
        return None
    return None


def _open_export(root: Path, parts: tuple, checked: list, flags: int) -> int:
    if os.name == "nt":
        # On Windows verify the opened handle's actual target before reading.
        import ctypes
        import msvcrt
        from ctypes import wintypes

        fd = os.open(root.joinpath(*parts), flags)
        try:
            final = ctypes.windll.kernel32.GetFinalPathNameByHandleW
            final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
            final.restype = wintypes.DWORD
            buffer = ctypes.create_unicode_buffer(32768)
            count = final(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)
            if not 0 < count < len(buffer) or Path(buffer.value.removeprefix("\\\\?\\")) != root.joinpath(*parts):
                raise OSError("export handle outside expected path")
            return fd
        except BaseException:
            os.close(fd)
            raise
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, directory_flags)
    try:
        for part, (_, before) in zip(parts[:-1], checked[:-1]):
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
            if not os.path.samestat(before, os.fstat(directory)):
                raise OSError("export directory changed")
        return os.open(parts[-1], flags, dir_fd=directory)
    finally:
        os.close(directory)


def _mcp_context(entry: dict) -> tuple:
    return entry.get("sessionId"), entry.get("isSidechain") is True, entry.get("agentId")


def _mcp_result_matches(call: dict, block: dict, entry: dict) -> bool:
    if not call["uuid"] or entry.get("sourceToolAssistantUUID") != call["uuid"]:
        return False
    if "toolUseResult" not in entry or entry["toolUseResult"] != block.get("content"):
        return False
    meta = entry.get("mcpMeta")
    fields = meta.get("_meta") if isinstance(meta, dict) else None
    server = fields.get("io.modelcontextprotocol/serverInfo") if isinstance(fields, dict) else None
    return isinstance(server, dict) and server.get("name") == "artifacts"


def _mcp_json(text: str):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _mcp_comments(payload, slug: str) -> bool:
    if not isinstance(payload, dict) or payload.get("slug", slug) != slug:
        return False
    threads = payload.get("threads")
    return isinstance(threads, list) and all(
        isinstance(thread, dict) and isinstance(thread.get("id"), str)
        and isinstance(thread.get("comments"), list)
        and all(isinstance(comment, dict) for comment in thread["comments"])
        for thread in threads
    )


def _mcp_frames(state: _State, payload: dict, paths, texts: list, sid: str, slug: str,
                transcript: Path, agent: str | None) -> list:
    files = payload["files"]
    if (
        not isinstance(paths, list) or not all(isinstance(path, str) for path in paths)
        or len(files) > model.MAX_RECORD_FILES or not state.mcp_listing
    ):
        return []
    resources: dict = {}
    for text in texts:
        match = _RESOURCE.fullmatch(text)
        if match:
            uri, content_type, shown, unit, saved = match.groups()
            if uri in resources:
                return []
            resources[uri] = content_type, shown, unit, saved
    candidates = []
    seen = set()
    for item in files:
        if not isinstance(item, dict):
            return []
        name = item.get("path")
        if not model.is_project_file(name):
            continue
        if name not in paths or name in seen:
            return []
        seen.add(name)
        uri = f"artifact://{slug}/{name}"
        content_type, size, digest = (item.get(key) for key in ("content_type", "size", "sha256"))
        resource = resources.get(uri)
        if (
            item.get("uri") != uri or item.get("slug", slug) != slug
            or item.get("version", payload["version"]) != payload["version"]
            or not isinstance(content_type, str) or type(size) is not int
            or not 0 <= size <= _MAX_RESOURCE_BYTES
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or state.mcp_listing.get(name) != (content_type, size, digest)
            or resource is None or resource[0] != content_type
            or not _size_agrees(resource[1], resource[2], size)
        ):
            return []
        candidates.append((name, size, digest, resource[3]))
    # Preflight the whole call before opening any exported resource, including repeated reads.
    state.resource_bytes += sum(size for _, size, _, _ in candidates)
    if state.resource_bytes > _MAX_TOTAL_RESOURCE_BYTES:
        raise model.HarvestError(model.RECORD_TOO_LARGE, "aggregate MCP resource bytes exceed ceiling")
    frames = []
    for name, size, digest, saved in candidates:
        source = _exported_file(saved, transcript, sid, agent, slug, name, size, digest)
        if source is None:
            return []
        frames.append({"path": name, "sha256": digest, "saved_to": str(source)})
    return frames


_INLINE_DOC = re.compile(r"<(untrusted-document-[0-9a-f]{6,64})>(.*)</\1>", re.S)


def _stage_inline(data: bytes, transcript: Path, sid: str, agent: str | None, slug: str, name: str,
                  digest: str) -> Path | None:
    """Place inline-read bytes where `_exported_file` accepts them, then return its verified path."""
    if any(model._part_refusal(part) for part in name.split("/")):
        return None
    root = _export_root()
    if root is None:
        return None
    target = root / "claude" / "canvas-harvest-inline" / sid / "scratchpad" / "artifact-files" / slug
    target = target.joinpath(*name.split("/"))
    try:
        current = root
        for part in target.relative_to(root).parts[:-1]:
            current /= part
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                pass
        scratch = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(scratch, target)
    except OSError:
        return None
    return _exported_file(str(target), transcript, sid, agent, slug, name, len(data), digest)


def _on_inline_read(state: _State, call: dict, texts: list, context: tuple, at: str, directory: Path) -> None:
    """A main-loop read_file {slug, path}: the document comes back inline, bound by the listing's sha256."""
    inp = call["input"]
    slug, name = state.mcp_slug, inp.get("path")
    summaries = [v for text in texts if text.startswith("{") and isinstance(v := _mcp_json(text), dict)]
    documents = [text for text in texts if text.startswith("<untrusted-document-")]
    if len(summaries) != 1 or len(documents) != 1 or "files" in summaries[0] or not model.is_project_file(name):
        return
    payload = summaries[0]
    version = payload.get("version")
    reported_url = payload.get("url")
    wrapped = _INLINE_DOC.fullmatch(documents[0])
    if (
        payload.get("slug") != slug or payload.get("path") != name or not isinstance(version, str) or not version
        or not isinstance(reported_url, str) or model.artifact_id_from_url(reported_url) != state.artifact_id
        or wrapped is None or not isinstance(payload.get("notice"), str) or wrapped[1] not in payload["notice"]
    ):
        return
    state.note_version(version, at)
    listed = state.mcp_listing.get(name)
    content_type = payload.get("content_type")
    size = payload.get("size")
    if listed is None or listed[0] != content_type or listed[1] != size:
        return
    try:
        data = wrapped[2].encode("utf-8")
    except UnicodeEncodeError:
        return
    if len(data) != size or hashlib.sha256(data).hexdigest() != listed[2]:
        return
    state.resource_bytes += size
    if state.resource_bytes > _MAX_TOTAL_RESOURCE_BYTES:
        raise model.HarvestError(model.RECORD_TOO_LARGE, "aggregate MCP resource bytes exceed ceiling")
    source = _stage_inline(data, call["transcript"], context[0], context[2] if context[1] else None, slug, name, listed[2])
    if source is None:
        return
    state.mcp_context = context
    state.bound({"sessionId": context[0]}, directory)
    normalized = {**payload, "ver": version, "url": f"https://claude.ai/artifact/{state.artifact_id}"}
    state.on_files(normalized, [{"path": name, "sha256": listed[2], "saved_to": str(source)}], at, directory)


def _on_mcp_result(state: _State, call: dict, block: dict, entry: dict, at: str, directory: Path) -> None:
    context = _mcp_context(entry)
    sid = context[0]
    inp = call["input"]
    slug = state.mcp_slug
    if (
        not slug or inp.get("slug") != slug or call["context"] != context
        or not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid)
        or state.mcp_context not in (None, context)
        or ("url" in inp and not call["by_input"])
        or not _mcp_result_matches(call, block, entry)
    ):
        return
    content = block.get("content")
    if block.get("is_error") is True:
        text = _text_of(content)
        state.bound(entry, directory)
        state.error = model.ReadError(kind=model.classify_error(text), first_line=text.split("\n", 1)[0], at=at)
        return
    tool = call["mcp"]
    if tool in ("read_comments", "read_all_comments"):
        payload = _mcp_json(content) if isinstance(content, str) else None
        if _mcp_comments(payload, slug):
            state.mcp_context = context
            state.bound(entry, directory)
            state.on_comments(call, payload, content, at)
        return
    if tool not in ("list_files", "read_file") or not isinstance(content, list):
        return
    texts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text"
             and isinstance(b.get("text"), str)]
    if tool == "read_file" and isinstance(inp.get("path"), str) and "paths" not in inp:
        _on_inline_read(state, call, texts, context, at, directory)
        return
    summaries = [value for text in texts if isinstance(value := _mcp_json(text), dict) and "files" in value]
    if len(summaries) != 1:
        return
    payload = summaries[0]
    version = payload.get("version")
    url = f"https://claude.ai/artifact/{state.artifact_id}"
    reported_url = payload.get("url", url)
    if (
        payload.get("slug") != slug or not isinstance(version, str) or not version
        or not isinstance(reported_url, str) or model.artifact_id_from_url(reported_url) != state.artifact_id
        or not isinstance(payload["files"], list)
    ):
        return
    state.mcp_context = context
    state.bound(entry, directory)
    normalized = {**payload, "ver": version, "url": url}
    if tool == "list_files":
        listed = [item for item in payload["files"] if isinstance(item, dict) and item.get("of_type") is not True]
        project_names = [item["path"] for item in listed if model.is_project_file(item.get("path"))]
        if len(set(project_names)) != len(project_names) or len(project_names) > model.MAX_RECORD_FILES:
            state.reads = {}
            state.mcp_listing = {}
            state.listing = None
            return
        state.on_listing({**normalized, "files": listed}, at)
        state.mcp_listing = {
            item["path"]: tuple(item.get(key) for key in ("content_type", "size", "sha256"))
            for item in listed if model.is_project_file(item.get("path"))
        }
        sizes = [fields[1] for fields in state.mcp_listing.values()]
        if any(type(size) is not int or not 0 <= size <= _MAX_RESOURCE_BYTES for size in sizes):
            state.reads = {}
            state.mcp_listing = {}
            return
        if sum(sizes) > _MAX_TOTAL_RESOURCE_BYTES:
            raise model.HarvestError(model.RECORD_TOO_LARGE, "aggregate listed resource bytes exceed ceiling")
        frames = state.reads.get("frames")
        if frames:
            for name in tuple(frames):
                if name not in state.mcp_listing or state.mcp_listing[name][2] != frames[name].sha256:
                    del frames[name]
        state.error = None
    else:
        state.note_version(version, at)
        frames = _mcp_frames(state, payload, inp.get("paths"), texts, sid, slug,
                             call["transcript"], context[2] if context[1] else None)
        if frames:
            state.on_files(normalized, frames, at, directory)
        else:
            state.reads = {}


def _loads(line: bytes):
    try:
        return json.loads(line)
    except ValueError:
        return None


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block.get("text", "") for block in content if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return ""


def _input_binds(inp: dict, artifact_id: str) -> bool:
    url = inp.get("url")
    if isinstance(url, str) and model.artifact_id_from_url(url) == artifact_id:
        return True
    return inp.get("artifact_id") == artifact_id


def _is_read_call(name: str, inp: dict) -> bool:
    if name == "ArtifactComments":
        return inp.get("action", "read") in _READ_ACTIONS
    action = inp.get("action")
    if isinstance(action, str):
        return action in _READ_ACTIONS
    return "paths" in inp or "path" in inp


_BEGIN_MARK = "=== BEGIN ARTIFACT COMMENTS "
_END_MARK = "=== END ARTIFACT COMMENTS"
_TOOL_ROWS = ("[on page]", "[location]", "[anchor detail]", "[presence when sent]")


def _is_attribution(row: str) -> bool:
    if not row.startswith("["):
        return False
    return not (row.startswith(_TOOL_ROWS) or "size cap" in row or "could not be read" in row)


def _rendered_texts(text: str) -> dict:
    """Per thread id, the comment texts one rendered comments result carries, in comment order.

    Keyed on the `Thread <id>` header, the BEGIN marker's nonce and `<nonce>| ` lines; a result with no
    nonce marker yields {}.
    """
    start = text.find(_BEGIN_MARK)
    if start < 0:
        return {}
    tail = text[start + len(_BEGIN_MARK):].split(None, 1)
    if not tail:
        return {}
    nonce = tail[0]
    prefix = nonce + "|"
    out: dict = {}
    comments = None
    cur = None
    for raw in text[start:].splitlines():
        if raw.startswith("Thread ") and len(raw.split()) == 2:
            comments = out.setdefault(raw.split()[1], [])
            cur = None
            continue
        if comments is None:
            continue
        if raw.startswith(_END_MARK):
            comments = None
            continue
        row = raw.strip()
        if row.startswith(prefix):
            if cur is not None:
                body = row[len(prefix):]
                cur.append(body[1:] if body.startswith(" ") else body)
        elif _is_attribution(row):
            cur = []
            comments.append(cur)
    return {tid: ["\n".join(lines).rstrip("\n") for lines in blocks] for tid, blocks in out.items()}


def _text_score(texts: list) -> tuple:
    return (sum(1 for t in texts if t), len(texts))


class _State:
    def __init__(self, artifact_id: str) -> None:
        self.artifact_id = artifact_id
        self.version: Optional[str] = None
        self.version_at = ""
        self.reads: dict = {}
        self.listing: Optional[dict] = None
        self.chain: Optional[dict] = None
        self.comments_seen = False
        self.error: Optional[model.ReadError] = None
        self.session_id: Optional[str] = None
        self.read_dir: Optional[Path] = None
        self.last_dir: Optional[Path] = None
        self.rendered: list = []
        self.texts: dict = {}
        self.mcp_slug = _mcp_slug(artifact_id)
        self.mcp_context: tuple | None = None
        self.mcp_listing: dict = {}
        self.resource_bytes = 0

    def bound(self, entry: dict, directory: Path) -> None:
        sid = entry.get("sessionId")
        if isinstance(sid, str) and sid:
            self.session_id = sid
        self.last_dir = directory

    def note_version(self, ver, at: str) -> None:
        if not isinstance(ver, str) or not ver:
            return
        if ver != self.version:
            if self.version is not None and self.mcp_context is not None:
                self.chain = None
                self.comments_seen = False
                self.rendered = []
                self.texts = {}
            self.version = ver
            self.reads = {}
            self.listing = None
            self.mcp_listing = {}
        self.version_at = at

    def on_files(self, payload: dict, files: list, at: str, directory: Path) -> None:
        ver = payload.get("ver")
        self.note_version(ver, at)
        if ver != self.version:
            return
        slot = self.reads.setdefault("frames", {})
        for item in files:
            if isinstance(item, dict) and model.is_project_file(item.get("path")):
                slot[item["path"]] = model.FrameSource(
                    path=item["path"],
                    saved_to=str(item.get("saved_to", "")),
                    sha256=str(item.get("sha256", "")),
                )
        info = {"url": str(payload.get("url", "")), "title": str(payload.get("title", "")), "at": at}
        kind = payload.get("type")
        info["type"] = str(kind.get("title", "")) if isinstance(kind, dict) else ""
        self.reads["info"] = info
        self.read_dir = directory

    def on_listing(self, payload: dict, at: str) -> None:
        ver = payload.get("ver")
        self.note_version(ver, at)
        if ver != self.version:
            return
        kind = payload.get("type")
        self.listing = {
            "paths": [
                f["path"] for f in payload.get("files", ()) if isinstance(f, dict) and model.is_project_file(f.get("path"))
            ],
            "type": str(kind.get("title", "")) if isinstance(kind, dict) else "",
        }

    def on_comments(self, call: dict, result: dict, text: str, at: str) -> None:
        self.comments_seen = True
        inp = call["input"]
        threads = result.get("threads")
        if not isinstance(threads, list):
            return
        if text not in self.rendered:
            self.rendered.append(text)
        for tid, texts in _rendered_texts(text).items():
            old = self.texts.get(tid)
            if old is None or _text_score(texts) > _text_score(old):
                self.texts[tid] = texts
        cursor = result.get("cursor")
        cursor = cursor if isinstance(cursor, str) and cursor else None
        if inp.get("thread_id") or "thread_filter" in result:
            return
        if inp.get("cursor"):
            chain = self.chain
            if chain is not None and chain["next"] == inp["cursor"]:
                chain["threads"].extend(threads)
                chain["next"] = cursor
                chain["at"] = at
            return
        self.chain = {"threads": list(threads), "next": cursor, "at": at}


def lift(
    transcripts, artifact_id: str, *, reader_agent_id: Optional[str] = None, require_frames: bool = True,
    tail_bytes: Optional[int] = None, unbounded: bool = False,
) -> model.Lifted:
    """The main-loop reads of `artifact_id` found in `transcripts`, in order; raises HarvestError when partial or absent.

    `reader_agent_id` admits sidechain records whose `agentId` equals it; every other sidechain stays skipped.
    `require_frames=False` skips the listed-paths-all-read refusal (probe needs only version and comments).
    `tail_bytes` reads only the last that-many bytes of each transcript, from its first whole line;
    `unbounded` streams every transcript whole with no byte ceiling. Either lifts the default ceiling.
    """
    paths = [Path(p) for p in transcripts]
    if not paths:
        raise model.HarvestError(model.NO_TRANSCRIPT, "no transcript given")
    state = _State(artifact_id)
    opened = False
    total = 0
    for path in paths:
        try:
            total += path.stat().st_size
        except OSError:
            continue
    ceiling = 1 << 62 if unbounded or tail_bytes is not None else _MAX_TRANSCRIPT_BYTES
    if total > ceiling:
        raise model.HarvestError(model.RECORD_TOO_LARGE, "aggregate transcript bytes exceed ceiling")
    remaining = ceiling
    for path in paths:
        pending: dict = {}
        try:
            handle = path.open("rb")
        except OSError:
            continue
        opened = True
        directory = path.parent
        with handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise model.HarvestError(model.UNSAFE_PATH, "transcript is not a regular file")
            if tail_bytes is not None:
                start = max(0, os.fstat(handle.fileno()).st_size - tail_bytes)
                if start:
                    handle.seek(start - 1)
                    if handle.read(1) != b"\n":
                        handle.readline()
            while line := handle.readline(remaining + 1):
                remaining -= len(line)
                if remaining < 0:
                    raise model.HarvestError(model.RECORD_TOO_LARGE, "aggregate transcript bytes exceed ceiling")
                if not line.endswith(b"\n"):
                    break
                has_call = (b"Artifact" in line or _MCP_PREFIX_BYTES in line) and b'"tool_use"' in line
                if not has_call and not (pending and any(tid in line for tid in pending)):
                    continue
                entry = _loads(line)
                if not isinstance(entry, dict):
                    continue
                if reader_agent_id is not None:
                    if entry.get("isSidechain") is not True or entry.get("agentId") != reader_agent_id:
                        continue
                elif entry.get("isSidechain") is True:
                    continue
                message = entry.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if not isinstance(content, list):
                    continue
                at = str(entry.get("timestamp", ""))
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        name = block.get("name")
                        tool_id = block.get("id")
                        if not isinstance(name, str) or not isinstance(tool_id, str) or not tool_id:
                            continue
                        inp = block.get("input")
                        inp = inp if isinstance(inp, dict) else {}
                        mcp_tool = None
                        if name not in _TOOL_NAMES:
                            mcp_tool = name.removeprefix(_MCP_PREFIX) if name.startswith(_MCP_PREFIX) else None
                            mcp_read = _MCP_READS.get(mcp_tool)
                            if mcp_read is None:
                                continue
                            name, action = mcp_read
                            inp = {**inp, "action": action}
                        pending[tool_id.encode("utf-8")] = {
                            "name": name,
                            "input": inp,
                            "by_input": _input_binds(inp, artifact_id),
                            "mcp": mcp_tool,
                            "context": _mcp_context(entry),
                            "uuid": entry.get("uuid"),
                            "transcript": path,
                        }
                    elif block.get("type") == "tool_result":
                        call = pending.pop(str(block.get("tool_use_id", "")).encode("utf-8"), None)
                        if call is not None:
                            _on_result(state, call, block, entry, at, directory)
    if not opened:
        raise model.HarvestError(model.NO_TRANSCRIPT, "no transcript could be opened")
    return _finish(state, require_frames)


def _on_result(state: _State, call: dict, block: dict, entry: dict, at: str, directory: Path) -> None:
    if call["mcp"] and "slug" in call["input"]:
        _on_mcp_result(state, call, block, entry, at, directory)
        return
    result = entry.get("toolUseResult")
    text = _text_of(block.get("content"))
    if block.get("is_error") is True:
        if call["by_input"] and _is_read_call(call["name"], call["input"]):
            state.bound(entry, directory)
            if not text and isinstance(result, str):
                text = result
            first = text.lstrip().split("\n", 1)[0]
            state.error = model.ReadError(kind=model.classify_error(text), first_line=first, at=at)
        return
    if not isinstance(result, dict):
        return
    for key in ("files_read", "file_read", "file_list"):
        payload = result.get(key)
        if isinstance(payload, dict):
            break
    else:
        payload = None
        key = None
    page = result.get("read")
    page_url = page.get("url") if isinstance(page, dict) else None
    result_url = payload.get("url") if payload else (result.get("url") or page_url)
    by_result = isinstance(result_url, str) and model.artifact_id_from_url(result_url) == state.artifact_id
    if not (call["by_input"] or by_result):
        return
    if key is None and not isinstance(result.get("threads"), list):
        # An `Artifact` action:read carries its version only as `artifactRead.ver`.
        seen = result.get("artifactRead")
        if (
            call["name"] == "Artifact"
            and _is_read_call(call["name"], call["input"])
            and isinstance(seen, dict)
            and isinstance(seen.get("ver"), str)
        ):
            state.bound(entry, directory)
            state.error = None
            state.note_version(seen["ver"], at)
        return
    state.bound(entry, directory)
    state.error = None
    if key == "files_read":
        files = payload.get("files")
        state.on_files(payload, files if isinstance(files, list) else [], at, directory)
    elif key == "file_read":
        state.on_files(payload, [payload], at, directory)
    elif key == "file_list":
        state.on_listing(payload, at)
    else:
        state.on_comments(call, result, text, at)


def _finish(state: _State, require_frames: bool) -> model.Lifted:
    artifact_read = None
    frames = state.reads.get("frames")
    if frames:
        info = state.reads["info"]
        listing = state.listing
        kind = (listing["type"] if listing and listing["type"] else info["type"]) or ""
        artifact_read = model.ArtifactRead(
            url=info["url"],
            artifact_id=state.artifact_id,
            title=info["title"],
            type=kind,
            version=state.version,
            frames=tuple(frames.values()),
            read_at=info["at"],
        )
    if require_frames and state.listing and state.listing["paths"]:
        missing = [p for p in state.listing["paths"] if p not in (frames or {})]
        if missing:
            shown = ", ".join(missing[:_MISSING_SHOWN])
            more = f" (+{len(missing) - _MISSING_SHOWN} more)" if len(missing) > _MISSING_SHOWN else ""
            raise model.HarvestError(
                model.FRAMES_READ_INCOMPLETE,
                f"{len(missing)} listed path(s) not read at version {state.version}: {shown}{more}",
            )
    if require_frames and frames and state.mcp_context and state.chain is None and state.error is None:
        raise model.HarvestError(model.COMMENTS_READ_INCOMPLETE, "no complete MCP comments read")
    comments = None
    chain = state.chain
    if chain is not None:
        if chain["next"] is not None:
            raise model.HarvestError(model.COMMENTS_READ_INCOMPLETE, "cursor chain does not end")
        threads, empty, first = [], 0, ""
        for entry in chain["threads"]:
            rendered = state.texts.get(entry.get("id")) if isinstance(entry, dict) else None
            items = entry.get("comments") if isinstance(entry, dict) else None
            if isinstance(items, list):
                filled = []
                fits = rendered is not None and len(rendered) == len(items)
                for i, item in enumerate(items):
                    if isinstance(item, dict) and not item.get("text") and fits and rendered[i]:
                        item = {**item, "text": rendered[i]}
                    if not (isinstance(item, dict) and item.get("text")):
                        empty += 1
                        first = first or str(entry.get("id"))
                    filled.append(item)
                entry = {**entry, "comments": filled}
            threads.append(entry)
        if empty:
            raise model.HarvestError(
                model.COMMENTS_TEXT_MISSING, f"{empty} comment(s) with no text; first in thread {first}"
            )
        comments = model.CommentsRead(
            threads=threads, rendered_text="\n".join(state.rendered), read_at=chain["at"]
        )
    elif state.comments_seen and state.error is None:
        raise model.HarvestError(model.COMMENTS_READ_INCOMPLETE, "no unfiltered comments read")
    version = model.VersionRead(version=state.version, read_at=state.version_at) if state.version else None
    if artifact_read is None and comments is None and version is None and state.error is None:
        raise model.HarvestError(model.NO_MAIN_LOOP_READ, f"no main-loop read of {state.artifact_id}")
    return model.Lifted(
        artifact_read=artifact_read,
        comments=comments,
        version=version,
        error=state.error,
        transcript_dir=state.read_dir or state.last_dir,
        session_id=state.session_id,
    )
