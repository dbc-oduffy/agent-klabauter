"""Private provenance and bounded admission for compiled default S plan scripts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import time
from contextvars import ContextVar
from pathlib import Path
from secrets import token_hex

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_dir
from coordinator_core.ops.dispatch_emit.small_ask_lane import S_PLAN_AUTHOR_SITE_MARKER, S_PLAN_AUTHOR_SITES

MAX_SCRIPT_BYTES = 524288
MAX_RECORD_BYTES = 1024
TTL_SECONDS = 86400
_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}")
_COMPOSITION = ContextVar("script_tier_composition", default=None)


class _Compiled(str):
    """Process-local compiler output, carrying only the two internal selection sites."""

    def __new__(cls, text, issuer, marker, delivered=False):
        result = super().__new__(cls, text)
        object.__setattr__(result, "issuer", issuer)
        object.__setattr__(result, "marker", marker)
        object.__setattr__(result, "delivered", delivered)
        return result

    def __setattr__(self, name, value):
        raise AttributeError("compiled script provenance is immutable")


def begin_compose(repo, run):
    return _COMPOSITION.set((Path(repo).absolute(), run, f"/*{token_hex(16)}*/"))


def end_compose(token):
    _COMPOSITION.reset(token)


def site_marker():
    scope = _COMPOSITION.get()
    return scope[2] if scope else S_PLAN_AUTHOR_SITE_MARKER


def compiled_source(text):
    scope = _COMPOSITION.get()
    if scope is None or text.count(scope[2]) != len(S_PLAN_AUTHOR_SITES):
        return text
    repo, run, marker = scope
    return _Compiled(text.replace(marker, S_PLAN_AUTHOR_SITE_MARKER), (repo, run), S_PLAN_AUTHOR_SITE_MARKER)


def carry(source, text):
    if isinstance(source, _Compiled):
        if source.delivered:
            return source if source == text else str(text)
        return _Compiled(text, source.issuer, source.marker)
    return text


def compiler_marker(source):
    return source.marker if isinstance(source, _Compiled) and not source.delivered else None


def is_delivered(source):
    return isinstance(source, _Compiled) and source.delivered


def delivered_source(source, text, sites):
    if isinstance(source, _Compiled) and sites == S_PLAN_AUTHOR_SITES:
        return _Compiled(text, source.issuer, source.marker, True)
    return text


def repo_for(path):
    p = Path(path).absolute()
    return next((parent for parent in (p, *p.parents) if (parent / ".git").exists()), None)


def _normalized(path):
    return os.path.normcase(os.path.abspath(path))


def _slot(repo, path):
    home = engine_record_dir(Path(repo))
    if home is None:
        return None
    key = hashlib.sha256(_normalized(path).encode()).hexdigest()[:3]
    return home / "script-tier-admission" / key[0] / (key[1:] + ".json")


def _safe_path(repo, path):
    return (Path(_normalized(path)).is_relative_to(Path(_normalized(repo)))
            and repo_for(Path(path).parent) == Path(repo).absolute()
            and _normalized(path) == _normalized(Path(path).resolve()))


def _issuer_in_bytes(run, content):
    if not isinstance(run, str) or not _RUN.fullmatch(run):
        return False
    from coordinator_core.ops.dispatch_emit.run_record_dir import RECORD_DIR_ROOT

    prefix = b"// coordinator:ask-run-manifest v1 "
    marker = prefix + f"{RECORD_DIR_ROOT}/{run}/manifest.json\n".encode()
    at = content.find(prefix)
    return at >= 0 and content.startswith(marker, at)


def invalidate(path):
    """Remove approval before replacing a published script, including a raw overwrite."""
    try:
        repo = repo_for(Path(path).parent)
        slot = _slot(repo, path) if repo else None
        if slot is not None:
            record = _read_record(slot)
            if record is not None and record.get("path") == _normalized(path):
                slot.unlink(missing_ok=True)
    except (OSError, ValueError, RuntimeError):
        pass


def _read_record(slot):
    raw = _read_regular(slot, MAX_RECORD_BYTES)
    if len(raw) > MAX_RECORD_BYTES:
        return None
    value = json.loads(raw)
    return value if isinstance(value, dict) else None


def _read_regular(path, maximum):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("script admission requires a regular file")
        return stream.read(maximum + 1)


def publish(path, delivered, content):
    """Issue only after an atomic write of the exact compiler-produced bytes."""
    if not isinstance(delivered, _Compiled) or not delivered.delivered:
        return
    repo, run = delivered.issuer
    try:
        if (content != delivered.encode() or len(content) > MAX_SCRIPT_BYTES
                or not _safe_path(repo, path) or not _issuer_in_bytes(run, content)):
            return
        slot = _slot(repo, path)
        if slot is None:
            return
        record = json.dumps(dict(path=_normalized(path), repo=_normalized(repo), run=run,
                                 sha256=hashlib.sha256(content).hexdigest(), issued=time.time(),
                                 sites=sorted(S_PLAN_AUTHOR_SITES)), separators=(",", ":")).encode()
        if len(record) <= MAX_RECORD_BYTES:
            slot.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write_bytes(slot, record, preserve_mode=False)
    except (OSError, ValueError, RuntimeError):
        pass


def admitted_content(repo, path, *, on_fallback=None):
    """Return one immutable byte snapshot only for a current matching private record."""
    try:
        if not _safe_path(repo, path):
            return None
        slot = _slot(repo, path)
        if slot is None:
            return None
        record = _read_record(slot)
        if record is None:
            return None
        if record["path"] != _normalized(path):
            if on_fallback is not None:
                on_fallback("slot collision")
            return None
        if record["repo"] != _normalized(repo) or record["sites"] != sorted(S_PLAN_AUTHOR_SITES):
            return None
        age = time.time() - record["issued"]
        if not 0 <= age <= TTL_SECONDS:
            if age > TTL_SECONDS and on_fallback is not None:
                on_fallback("expired")
            return None
        content = _read_regular(path, MAX_SCRIPT_BYTES)
        if (len(content) <= MAX_SCRIPT_BYTES and _issuer_in_bytes(record["run"], content)
                and record["sha256"] == hashlib.sha256(content).hexdigest()):
            # Invalidation or publication may have raced the script read.
            latest = _read_record(slot)
            if latest == record:
                if time.time() - record["issued"] <= TTL_SECONDS:
                    return content
                if on_fallback is not None:
                    on_fallback("expired")
            if latest is not None and latest.get("path") != _normalized(path) and on_fallback is not None:
                on_fallback("slot collision")
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError):
        pass
    return None


def admitted_snapshot(params, repo_root=None, *, fallbacks=None):
    """Freeze admitted bytes; expired or colliding records fall back with one diagnostic."""
    from coordinator_core.hooks.allow_emitted_workflow_fire import ReceiptScriptSnapshot, resolve_script_path

    if params.get("tool_name") != "Workflow":
        return None
    tool_input = params.get("tool_input")
    if not isinstance(tool_input, dict) or tool_input.get("script"):
        return None
    script_path = tool_input.get("scriptPath")
    if not isinstance(script_path, str) or not script_path:
        return None
    try:
        path = Path(script_path)
        cwd = params.get("cwd")
        repo = Path(repo_root) if repo_root else repo_for(cwd or (path.parent if path.is_absolute() else Path.cwd()))
        if repo is None:
            return None
        if not path.is_absolute():
            path = resolve_script_path(script_path, cwd or str(repo))
        path = Path(_normalized(path))
        def note_fallback(reason):
            if fallbacks is not None:
                fallbacks.append(reason)
            print(f"[script_tier_admission] {reason}; using definition tiers", file=sys.stderr)

        content = admitted_content(repo, path, on_fallback=note_fallback)
        if content is not None:
            return ReceiptScriptSnapshot(path, content)
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    return None
