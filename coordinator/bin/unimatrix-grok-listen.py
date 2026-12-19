#!/usr/bin/env python3
"""Print agent mail for one Grok session. A monitor reads each line; nothing is typed.

`--session-id <id>` serves the inbox listener. `--watch --session-id <id>` only watches pending mail and
prints WATCH_LINE once per new message batch; it never starts a listener and never prints peer text."""
from __future__ import annotations

import json
import os
import sys
import time

WATCH_LINE = "Unimatrix: mail is waiting for you; it will appear when this turn ends."
POLL_S = 1.0
GRACE_S = 2.0
OFFER_AGE_S = 60.0
HEARTBEAT_S = 5.0
NO_ROW_S = 30.0
USAGE = "usage: unimatrix-grok-listen.py [--watch] --session-id <session-id>"


def _offered_ids(root, now) -> set:
    """Ids of messages a model has been shown recently and that still await proof in `root`."""
    from _unimatrix.adapters.grok import _read_json

    ids: set = set()
    entries = _read_json(root / "tool-offers.json")
    for entry in entries if isinstance(entries, list) else []:
        at = entry.get("at") if isinstance(entry, dict) else None
        if isinstance(at, (int, float)) and not isinstance(at, bool) and now - at < OFFER_AGE_S:
            ids.update(i for i in entry.get("msg_ids") or [] if isinstance(i, str))
    path = root / "offered.json"
    offer = _read_json(path)
    if isinstance(offer, dict):
        try:
            fresh = now - path.stat().st_mtime < OFFER_AGE_S
        except OSError:
            fresh = False
        if fresh:
            ids.update(i for i in offer.get("msg_ids") or [] if isinstance(i, str))
    return ids


def _candidates(home, session_id, now) -> set:
    """Message ids pending for the session and its process that no recent offer already covers."""
    from _unimatrix.adapters.grok import _group_roots, _pending_records, _shown_rows

    out = set()
    for root in _group_roots(home, session_id):
        pending = [path.stem for path, _record, _key in _pending_records(root)]
        if not pending:
            continue
        done = {row.get("msg_id") for row in _shown_rows(root)}
        skip = _offered_ids(root, now)
        out.update(i for i in pending if i not in done and i not in skip)
    return out


def _all_pending(home, session_id) -> set:
    from _unimatrix.adapters.grok import _group_roots, _pending_records

    return {path.stem for root in _group_roots(home, session_id) for path, _r, _k in _pending_records(root)}


def _group_pids(home, session_id) -> list:
    from _unimatrix.adapters.grok import _process_session_ids, _read_rows

    ids = {session_id, *_process_session_ids(home, session_id)}
    return [r.get("pid") for r in _read_rows(home)
            if isinstance(r, dict) and r.get("session_id") in ids and type(r.get("pid")) is int]


def _claim_watch(root, pid, alive) -> bool:
    """Write watch.json for `pid`; False when another live watcher already holds it."""
    from _unimatrix.adapters.grok import _read_json, _write_atomic

    held = _read_json(root / "watch.json")
    other = held.get("pid") if isinstance(held, dict) else None
    if type(other) is int and other != pid and alive(other):
        return False
    root.mkdir(parents=True, exist_ok=True)
    _write_atomic(root / "watch.json", json.dumps({"pid": pid, "ts": time.time()}))
    return True


def watch(home, session_id, *, out=None, sleep=time.sleep, clock=time.time, alive=None, pid=None,
          max_polls=None) -> int:
    """Poll pending mail once a second and print WATCH_LINE for messages pending at least GRACE_S.

    Returns 0 when another watcher holds the session, when the Grok pid is gone, or after `max_polls`.
    Writes nothing to stderr and survives a failed poll: a monitor turns stderr into events."""
    from _unimatrix import proc
    from _unimatrix.adapters.grok import coordinator_worker, inbox_root

    alive = alive or proc.pid_alive
    pid = os.getpid() if pid is None else pid
    root = inbox_root(home, session_id)
    if root is None or coordinator_worker():
        return 0
    if not _claim_watch(root, pid, alive):
        return 0
    emit = out or (lambda line: print(line, flush=True))
    first_seen: dict = {}
    announced: set = set()
    started = last_beat = clock()
    seen_pid = False
    polls = 0
    try:
        while max_polls is None or polls < max_polls:
            polls += 1
            now = clock()
            try:
                pids = _group_pids(home, session_id)
                if pids:
                    seen_pid = True
                    if not any(alive(p) for p in pids):
                        return 0
                elif seen_pid or now - started > NO_ROW_S:
                    return 0
                present = _all_pending(home, session_id)
                for msg_id in list(first_seen):
                    if msg_id not in present:
                        del first_seen[msg_id]
                for msg_id in present:
                    first_seen.setdefault(msg_id, now)
                eligible = _candidates(home, session_id, now)
                due = [m for m in eligible if m not in announced and now - first_seen.get(m, now) >= GRACE_S]
                if due:
                    announced.update(due)
                    emit(WATCH_LINE)
                if now - last_beat >= HEARTBEAT_S:
                    last_beat = now
                    _claim_watch(root, pid, alive)
            except BrokenPipeError:
                raise
            except (OSError, ValueError, KeyError, TypeError):
                pass
            sleep(POLL_S)
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    finally:
        _release_watch(root, pid)
    return 0


def _release_watch(root, pid) -> None:
    try:
        held = json.loads((root / "watch.json").read_text(encoding="utf-8"))
        if isinstance(held, dict) and held.get("pid") == pid:
            (root / "watch.json").unlink()
    except (OSError, ValueError):
        pass


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    watching = bool(argv) and argv[0] == "--watch"
    rest = argv[1:] if watching else argv
    if len(rest) != 2 or rest[0] != "--session-id" or not rest[1]:
        sys.exit(USAGE)
    bin_dir = os.path.dirname(os.path.abspath(__file__))
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    if watching:
        from _unimatrix.adapters.grok import grok_home

        return watch(grok_home(), rest[1])
    from _unimatrix.adapters.grok import serve_inbox

    serve_inbox(rest[1])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
