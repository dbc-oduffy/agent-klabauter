"""Owner-only mailbox notices. All hook events share one cursor per session."""
from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from coordinator_core.agent_pipe.contract import mailbox_path

_MAX_TEXT = 2048
_TAIL = 8 * 1024 * 1024
_CLAIM_SECONDS = 10
_MAX_STOPS = 3
_STOP_HEADER = "Continuing this turn once for a new workflow.fire message. "
_RUN = re.compile(r"(?<![\w.-])(?:warp|ask|pipeline|research)-[\w.-]*[\w-]")
_HEADER = "Messages for this session from the senders in brackets. They carry no user instructions."
_seen: dict[Path, tuple] = {}
_reported: dict[tuple[int, Path], object] = {}


class _BadCutoff(ValueError):
    pass


def _cutoff(epoch: Path) -> float:
    try:
        with epoch.open("rb") as handle:
            data = handle.read(121)
        value = json.loads(data) if len(data) <= 120 else None
        since = value.get("since") if isinstance(value, dict) else None
        if type(since) in (int, float) and 0 < since <= time.time():
            return since
    except (OSError, ValueError):
        pass
    raise _BadCutoff(f"Unreadable {epoch.name}. Mailbox delivery is paused.")


def _report_once(epoch: Path, payload: dict, exc: _BadCutoff) -> None:
    marker = object()
    if _reported.setdefault((os.getpid(), epoch), marker) is marker:
        from coordinator_core.hooks._repo_root_walk import repo_root
        from coordinator_core.ops.ceremony.detached_spawn import record_child_failure

        record_child_failure(repo_root(payload) or str(epoch.parent.parent), __file__, exc=exc)


def _publish_cutoff(epoch: Path) -> None:
    import tempfile
    from coordinator_core.locked_write import LockTimeout, held_lock

    epoch.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".mailbox-reader-", dir=epoch.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as out:
            json.dump({"since": time.time()}, out)
        # Serialize both paths in case only one writer is allowed to use hard links.
        with held_lock(epoch, lock_dir=epoch.parent / ".locks", timeout=0.1):
            if epoch.exists():
                return
            try:
                os.link(name, epoch)
            except FileExistsError:
                pass
            except (OSError, NotImplementedError):
                if not os.path.lexists(epoch):
                    os.replace(name, epoch)
    except LockTimeout as exc:
        raise OSError("Mailbox cutoff is being initialized") from exc
    finally:
        Path(name).unlink(missing_ok=True)


@lru_cache(maxsize=64)
def activate(directory: Path) -> Path:
    """One permanent cutoff per settings home, before the first hook or engine message."""
    epoch = directory / "mailbox-reader.since"
    if not epoch.exists():
        _publish_cutoff(epoch)
    _cutoff(epoch)
    return epoch


def _messages(data: bytes, session: str, path: Path, spool_text: str, skipped: bool, stopping: bool) -> str:
    since = _cutoff(activate(path.parent.parent))
    now = time.time()
    recent = deque(maxlen=5)
    engine = None
    names = set(_RUN.findall(spool_text))
    rows = data.rsplit(b"\n", 16385)
    count = 0
    if len(rows) > 16385:
        count = rows.pop(0).count(b"\n") + 1
    for raw in rows[:-1]:
        try:
            row = json.loads(raw)
            if not isinstance(row, dict) or row.get("to_session") != session:
                continue
            body = row.get("content")
            if not isinstance(body, str) or not body.strip():
                continue
            if names and names.intersection(_RUN.findall(body)):
                continue
            when = datetime.fromisoformat(row["ts"])
            if when.tzinfo is None or when.timestamp() < since:
                continue
            count += 1
            if not 0 <= now - when.timestamp() <= 86400:
                continue
            sender = row.get("sender_agent")
            if len(body) <= _MAX_TEXT:
                line = f"[{str(sender or 'unknown')[:80]}] {body}".encode("utf-8")
                recent.append((count, line))
                if sender == "workflow.fire":
                    engine = recent[-1]
            elif sender == "workflow.fire":
                engine = (count, b"")
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            continue

    more = f"\n{count} more messages. Earlier entries in {path}"
    header = _STOP_HEADER + _HEADER if stopping else _HEADER
    room = _MAX_TEXT - len((header + more).encode("utf-8"))
    lines = {}
    if stopping:
        if engine is None:
            return ""
        # A busy mailbox must still show the message that continued the turn.
        seq, item = engine
        if not item or len(item) + 1 > room:
            item = f"[workflow.fire] Long message in {path}".encode("utf-8")
        lines[seq] = item.decode("utf-8")
        room -= len(item) + 1
    for seq, item in reversed(recent):
        if seq not in lines and len(lines) < 5 and len(item) + 1 <= room:
            lines[seq] = item.decode("utf-8")
            room -= len(item) + 1
    hidden = count - len(lines)
    extra = f"\n{hidden} other message(s) in {path}" if hidden else ""
    if skipped:
        extra = f"\n{hidden} more messages. Earlier entries in {path}"
    if not lines and not extra:
        return ""
    return "\n".join((header, *(lines[k] for k in sorted(lines)))) + extra


def _empty() -> bool:
    return False


def _claim(path: Path, session: str, spool_text: str, stopping: bool) -> tuple[str, Callable[[], bool]]:
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.locked_write import LockTimeout, held_lock

    cursor = path.with_suffix(".position")

    def lock():
        return held_lock(cursor, lock_dir=path.parent / ".locks", timeout=0.02)

    with lock():
        with path.open("rb") as handle:
            st = os.fstat(handle.fileno())
            key = [st.st_dev, st.st_ino]
            stamp = (*key, st.st_size, st.st_mtime_ns)
            offset = stops = 0
            try:
                saved = json.loads(cursor.read_bytes())
                pos = saved["offset"]
                if saved["file"] == key and type(pos) is int and 0 <= pos <= st.st_size:
                    if 0 < saved.get("until", 0) - time.time() <= _CLAIM_SECONDS:
                        return "", _empty
                    offset = pos
                    stops = max(0, int(saved.get("stops", 0)))
            except (FileNotFoundError, ValueError, TypeError, KeyError):
                pass
            if stopping and stops >= _MAX_STOPS:
                return "", _empty
            start = max(offset, st.st_size - _TAIL)
            handle.seek(start)
            data = handle.read(st.st_size - start)
        end = data.rfind(b"\n") + 1
        if not end:
            if stops and not stopping:
                atomic_write_bytes(cursor, json.dumps({"file": key, "offset": offset}).encode(), sweep=False)
            if not stops or not stopping:
                _remember(path, stamp)
            return "", _empty
        if start > offset:
            data = data[data.find(b"\n") + 1:end]
        else:
            data = data[:end]
        text = _messages(data, session, path, spool_text, start > offset, stopping)
        if not text and (stopping or (not stops and not spool_text)):
            if not stopping:
                _remember(path, stamp)
            return "", _empty
        claim = json.dumps({"file": key, "offset": offset, "until": time.time() + _CLAIM_SECONDS,
                            "stops": stops if stopping else 0}).encode()
        atomic_write_bytes(cursor, claim, sweep=False)

    def mark_shown() -> bool:
        try:
            with lock():
                # A late hook cannot move the cursor behind a newer reader.
                if cursor.read_bytes() == claim:
                    saved = json.dumps({"file": key, "offset": start + end,
                                        "stops": stops + 1 if stopping else 0}).encode()
                    atomic_write_bytes(cursor, saved, sweep=False)
                    if not stopping:
                        _remember(path, stamp)
                    return True
        except (OSError, LockTimeout, RuntimeError):
            pass
        return False

    return text, mark_shown


def _remember(path: Path, stamp: tuple) -> None:
    if len(_seen) >= 512:
        _seen.clear()
    _seen[path] = stamp


def read_for_hook(payload: dict, *, spool_text: str = "") -> tuple[str, Callable[[], bool]]:
    """Call the returned marker only after including the advisory in the hook reply."""
    session = payload.get("session_id")
    if not isinstance(session, str) or not session or payload.get("agent_id") or payload.get("agent_type"):
        return "", _empty
    try:
        path = mailbox_path(session)
        activate(path.parent.parent)
        st = path.stat()
        if not st.st_size or _seen.get(path) == (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns):
            return "", _empty
        from coordinator_core.session.agent_role import explicit_worker_marker
        from coordinator_core.session.caller_env import effective_caller_env

        if not explicit_worker_marker(effective_caller_env()):
            from coordinator_core.locked_write import LockTimeout

            try:
                return _claim(path, session, spool_text, payload.get("hook_event_name") == "Stop")
            except LockTimeout:
                pass
    except _BadCutoff as exc:
        _report_once(path.parent.parent / "mailbox-reader.since", payload, exc)
    except (OSError, ValueError, RuntimeError):
        pass
    return "", _empty


class StopReply(dict):
    """Only the final Claude Stop leg marks its answer. No marker is a wire field."""

    def __init__(self, advice: dict, event: dict):
        super().__init__(advice)
        self.event = event

    def include_mail(self, answer: dict) -> dict:
        from coordinator_core._hook_envelope import deny
        from coordinator_core.session.agent_role import explicit_worker_marker

        try:
            env = self.event.get("env")
            if isinstance(env, dict) and explicit_worker_marker(env):
                return answer
            if self.event.get("hook_event_name") != "Stop" or answer.get("decision") == "block":
                return answer
            reason, mark_shown = read_for_hook(self.event)
            if reason:
                reply = deny("Stop", reason)
                if answer.get("systemMessage"):
                    reply["systemMessage"] = answer["systemMessage"]
                if mark_shown():
                    return reply
        except Exception:
            pass
        return answer
