#!/usr/bin/env python3
"""Poll the far relay's roster and reconcile its routes with the local router.

Usage:
  unimatrix-roster.py <log> [<skip-far-socket> ...] --remote <lan-ssh-alias> [--tunnel-remote <ssh-alias>] [--key <path>]

--remote is tried first; --tunnel-remote (or $UNIMATRIX_TUNNEL_REMOTE) is used only while
--remote does not answer. Without it the tunnel is never involved.

Skipped sockets have hand-run bridges. A mirror the harness will use, idle notices
included, needs: an endpoint named cc-msg-<32 hex>, procStart as the bridge's raw
process-start stamp (a string), and a key file named <pid>.<sha256(endpoint)>.key
(the endpoint lowercased on Windows).

This module also carries the process and registry helpers that unimatrix-mirror-all.py
and unimatrix-reshape.py share; they are importable without side effects.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
import re
import signal
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOPBACK_SOCKS = os.environ.get("UNIMATRIX_LOOPBACK_SOCKS") or "/tmp/cc-socks"  # override: tests only, never a live dir
# Registry field the mirror entries carry for the far session's real socket.
FAR_SOCKET_FIELD = "macSocketPath"
STILL_ACTIVE = 259
POLL_SECONDS = 30
STOP_POLL_SECONDS = 0.5
PROBE_SECONDS = 3
FAR_ADDRESS_BUDGET_SECONDS = 8
FAR_ADDRESSES_TRIED = 2
# Names the far box's off-network (tunnel) ssh alias; the --remote alias is always tried first.
TUNNEL_ENV = "UNIMATRIX_TUNNEL_REMOTE"


def sessions_dir():
    """Claude Code's session registry: `$CLAUDE_CONFIG_DIR/sessions`, else `~/.claude/sessions`.

    It belongs to the Claude config dir, never the settings home: settings homes on one box share it
    (plan row C0-R, 2026-11-20)."""
    config = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return os.path.join(config, "sessions") if config else os.path.expanduser("~/.claude/sessions")


SETTINGS_HOME_KEY = "COORDINATOR_SETTINGS_HOME"


class MissingSettingsError(RuntimeError):
    """The settings-home key is unset or empty: no output root is guessed."""


class MissingRelayKeyError(RuntimeError):
    """No relay key resolves for an ordinary roster invocation; raised before any supervisor startup."""


def _override_home(env: str) -> Path:
    """`env` verbatim, except `<home>/.coordinator-claude-settings` while `<home>/.agent-coordinator-settings` exists."""
    base = Path.home()
    new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
    stale = new.exists() and os.path.normcase(os.path.normpath(env)) == os.path.normcase(os.path.normpath(str(legacy)))
    return new if stale else Path(env)


def settings_home() -> Path:
    """The settings home named by $COORDINATOR_SETTINGS_HOME, else the one this installed script lives under; raises MissingSettingsError otherwise."""
    env = os.environ.get(SETTINGS_HOME_KEY)
    if not env or not env.strip():
        installed = _core_module("hook_roots").installed_settings_home(__file__)
        if installed:
            return installed
        raise MissingSettingsError(f"missing-settings: {SETTINGS_HOME_KEY} is unset; set it to the settings home")
    return _override_home(env)


def delivery_settings_home() -> Path:
    """The settings home for a delivery leg: $COORDINATOR_SETTINGS_HOME, else ~/.agent-coordinator-settings (the legacy directory while only it exists); never raises.

    An sshd forced command and a supervisor-spawned bridge or router carry no env, so every helper
    reachable from a relay delivery or a bridge send uses this form. Ordinary roster callers use settings_home()."""
    env = os.environ.get(SETTINGS_HOME_KEY)
    if env and env.strip():
        return _override_home(env)
    base = Path.home()
    new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
    return legacy if legacy.exists() and not new.exists() else new


def export_settings_home() -> None:
    """Pin the resolved delivery settings home into this process's environment so every child it spawns (bridge, router, relay) inherits it."""
    os.environ[SETTINGS_HOME_KEY] = str(delivery_settings_home())


def default_key() -> str:
    """The Unimatrix-Zero key: the settings home's, else the group-em home's; first candidate when neither exists.

    Resolves the home with delivery_settings_home(): an in-process caller (autolink, a delivery helper) carries no env.
    parse_args still refuses a missing home before it reaches here."""
    home = delivery_settings_home()
    cands = [home / ".secrets" / "ssh" / "unimatrix-zero", home / "group-em" / ".secrets" / "ssh" / "unimatrix-zero"]
    key = str(next((c for c in cands if c.is_file()), cands[0]))
    refuse_real("key_path", key)
    return key


_TEST_HOME = []


def refuse_real(kind, value):
    """Raise unimatrix_test_home.TestHomeRefusal when a test settings home would reach a real `kind`
    (key_path, far_box, run_key); a no-op outside the test-home marker or without the guard module."""
    if not os.environ.get("UNIMATRIX_TEST_HOME"):
        return
    if not _TEST_HOME:
        path = HERE / "lib" / "unimatrix_test_home.py"
        if not path.is_file():
            return
        spec = importlib.util.spec_from_file_location("unimatrix_test_home", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _TEST_HOME.append(mod)
    _TEST_HOME[0].refuse_real(kind, value)


def _is_win(platform=None):
    return (platform or sys.platform) == "win32"


def no_window():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


_PYTHON_INTERP = []


def console_python():
    """A real console CPython for a child argv (never a forwarder or pythonw exe); OSError when none resolves."""
    if not _PYTHON_INTERP:
        spec = importlib.util.spec_from_file_location("unimatrix_roster_python_interp", HERE / "lib" / "python_interp.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _PYTHON_INTERP.append(mod)
    found = _PYTHON_INTERP[0].resolve_console_python()
    if not found:
        raise FileNotFoundError("no console Python interpreter resolvable")
    return found


def spawn(cmd, stderr=None):
    """Start a child that can be tree-killed later: its own process group off Windows."""
    if sys.platform == "win32":
        return subprocess.Popen(cmd, stderr=stderr, creationflags=no_window())
    return subprocess.Popen(cmd, stderr=stderr, start_new_session=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


TASKKILL_ARGV_BUDGET = 8000


def argv_chunks(items, budget=TASKKILL_ARGV_BUDGET):
    """Split string `items` into lists whose joined length stays under `budget` characters."""
    chunk, size = [], 0
    for item in items:
        if chunk and size + len(item) + 1 > budget:
            yield chunk
            chunk, size = [], 0
        chunk.append(item)
        size += len(item) + 1
    if chunk:
        yield chunk


def _own_tree(root):
    """`root` and its true descendants, oldest first, as psutil processes.

    trap: Windows keeps a dead parent's number on its children and gives that number out again, so a
    detached service looks like a child of any later process with it. A true child is never older than its parent."""
    import psutil
    tree = {root.pid: root.create_time()}
    found = [root]
    rest = []
    for child in root.children(recursive=True):
        try:
            rest.append((child.create_time(), child.ppid(), child))
        except psutil.Error:
            continue
    for born, parent, child in sorted(rest, key=lambda row: row[0]):
        if parent in tree and tree[parent] <= born:
            tree[child.pid] = born
            found.append(child)
    return found


def _win_tree_kill(pids):
    """Stop each pid and its true descendants; False when psutil is missing."""
    try:
        import psutil
    except ImportError:
        return False
    for pid in pids:
        try:
            tree = _own_tree(psutil.Process(pid))
        except psutil.Error:
            continue
        for proc in reversed(tree):
            try:
                proc.kill()
            except psutil.Error:
                continue
    return True


def tree_kill_many(pids):
    """Stop every pid and its descendants: by birth time on Windows, by process group elsewhere."""
    pids = list(pids)
    if not pids:
        return
    if sys.platform == "win32":
        if _win_tree_kill(pids):
            return
        # Without psutil only the named pids: taskkill /T would take a stranger's service with them.
        for chunk in argv_chunks(str(p) for p in pids):
            subprocess.run(["taskkill", "/F", *[a for p in chunk for a in ("/PID", p)]],
                           capture_output=True, creationflags=no_window())
        return
    live = {}
    for pid in pids:
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            continue
        # trap: a kernel thread is in group 0, and killpg(0) signals the caller's own group.
        if pgid <= 1:
            continue
        # A pid that shares our own group would take this process down with it.
        if pgid == os.getpgrp():
            _signal_pid(pid, signal.SIGKILL)
            continue
        live[pid] = pgid
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in list(live):
            try:
                os.killpg(live[pid], sig)
            except (ProcessLookupError, PermissionError):
                # Darwin answers EPERM, not ESRCH, once only zombies remain in the group; these are our own children.
                del live[pid]
        if not live:
            return
        time.sleep(0.2)


def tree_kill(pid):
    tree_kill_many([pid])


def _signal_pid(pid, sig):
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def _core_module(subname):
    bin_dir = os.path.dirname(os.path.abspath(__file__))
    if "_unimatrix" not in sys.modules and os.path.isdir(os.path.join(bin_dir, "_unimatrix")):
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
    import importlib
    return importlib.import_module(f"_unimatrix.{subname}")


def pid_alive(pid):
    return _core_module("proc").pid_alive(pid)


def _liveness():
    return _core_module("proc")


_CODEX_HOOK = []


def _codex_hook():
    if not _CODEX_HOOK:
        spec = importlib.util.spec_from_file_location(
            "unimatrix_codex_hook_sessionstart", HERE / "unimatrix-codex-hook-sessionstart.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _CODEX_HOOK.append(mod)
    return _CODEX_HOOK[0]


def entry_live(d):
    """The entry's pid is alive and, when it records a procStart, is still that process."""
    return _liveness().entry_live(d)


def mirror_orphaned(d):
    """True for a roster-made mirror (it carries the far-socket field) whose recorded roster
    supervisor is not live; an entry that records no supervisor counts as orphaned."""
    if not isinstance(d, dict) or not d.get(FAR_SOCKET_FIELD):
        return False
    return not _liveness().supervisor_live(
        {"pid": d.get("unimatrixRosterPid"), "procStart": d.get("unimatrixRosterProcStart")})


FAR_SEEN_FIELD = "unimatrixFarSeen"
# external-constraint: the far link is a jittery LAN (ping 25-150ms) whose roster fetch has taken 3-7s and, on a
# bad stretch, failed several polls running; a mirror keeps its last-known route this long after the last poll
# that confirmed it, so a send in that stretch still resolves the name. A successful poll re-stamps every live
# row each POLL_SECONDS and drops an ended session's mirror at once, so the window only outlasts failed fetches.
FAR_SEEN_MAX_AGE_SECONDS = 40 * POLL_SECONDS
AGY_FACE_GRACE_SECONDS = 5 * POLL_SECONDS


def far_session_verdict(d) -> bool | None:
    """True/False when the far box's published peer_roster snapshot holds / lacks the far session behind mirror row `d`.

    None when no verdict exists: the row names no box, the snapshot is absent or unreachable, or it cannot be read.
    A row is matched by sessionId when it has one, else by name."""
    box = d.get("box") if isinstance(d, dict) else None
    if not isinstance(box, str) or not box:
        return None
    try:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import require_colocated_engine_on_path

        require_colocated_engine_on_path(__file__)
        from coordinator_core.group_em import box_registry, remote_roster
        snap = remote_roster.read_snapshot(box_registry._group_em_dir()).get(box)
    except Exception:
        return None
    if not isinstance(snap, dict) or not snap.get("reachable"):
        return None
    sessions = [s for s in snap.get("sessions") or [] if isinstance(s, dict)]
    sid, name = d.get("sessionId"), d.get("name")
    if isinstance(sid, str) and sid:
        return any(s.get("session_id") == sid for s in sessions)
    if isinstance(name, str) and name:
        return any(s.get("name") == name for s in sessions)
    return None


def mirror_unbacked(d) -> bool:
    """True for a bridge-relay mirror whose far row the roster supervisor has not confirmed lately.

    When the far box publishes a peer_roster snapshot, its verdict on the far session decides instead of the stamp.

    The bridge process alone proves nothing about the far session: each poll that still sees the far
    row stamps `unimatrixFarSeen`, and a mirror without a fresh stamp has no session behind it. A
    hand-started relay row (it names its far box in `unimatrixRemote` but has no far-socket field) is
    held to the same stamp: only a roster poll can vouch for the session behind it."""
    if not isinstance(d, dict) or not (d.get(FAR_SOCKET_FIELD) or d.get("unimatrixRemote")):
        return False
    verdict = far_session_verdict(d)
    if verdict is not None:
        return not verdict
    return not _liveness().stamp_fresh(d, FAR_SEEN_FIELD, FAR_SEEN_MAX_AGE_SECONDS)


def claude_worker(d, *, remote=False):
    return _liveness().claude_worker(d, remote=remote)


def entry_listed(d):
    """A session entry worth listing: its pid is still its process, no dead roster owns it and,
    for a mirror, its far session was seen on a recent poll and, for an agy router face, its agy
    process is still alive. `unimatrixStale` is a log marker only: a router face is written once and
    never rewritten, so a flag set while its holder was briefly unproven would otherwise hide a live
    session from every remote box for good."""
    return (entry_live(d) and not claude_worker(d) and not mirror_orphaned(d) and not mirror_unbacked(d)
            and not local_agy_face_unbacked(d) and not _liveness().codex_face_unbacked(d))


def local_agy_face_unbacked(d) -> bool:
    """True for an agy router face on this box whose agy process is gone. A far mirror copies the far
    face's vendor and router pid but has no peers.json row here, so it is never this box's face: its
    far session's liveness is `mirror_unbacked`'s question."""
    if isinstance(d, dict) and (d.get(FAR_SOCKET_FIELD) or d.get("unimatrixMirror")):
        return False
    if pending_agy_face_backed(d):
        return False
    return _liveness().agy_face_unbacked(d)


def pending_agy_face_backed(d) -> bool:
    """True for a `leg_mode: pending` agy face whose conversation still has a pending leg record
    (`agy-legs/<conversation>.json`, `mode: pending`) held by its stamped process, with an agy
    session that does not read dead. The face's name carries `sha256(conversation)[:10]`."""
    name = d.get("name") if isinstance(d, dict) else None
    if not isinstance(name, str) or d.get("leg_mode") != "pending" or d.get("vendor") != "agy":
        return False
    liveness = _liveness()
    for conv, rec in _pending_leg_records(delivery_settings_home() / "unimatrix" / "agy-legs"):
        if (f"-{hashlib.sha256(conv.encode()).hexdigest()[:10]}-on-" not in name
                or not _pending_leg_holder_live(rec)):
            continue
        if liveness.agy_session_state(conv, rec) != "dead":
            return True
    return False


_LEG_RECORDS = {}


def _pending_leg_records(legs):
    """[(conversation, record)] for every `mode: pending` leg record under `legs`, sorted by file name.

    Trap: this runs once per listed row, and a listing's far-duplicate scan makes that once per row
    pair, so an uncached read of every leg file per call spun the router and roster at ~25 MB/s on a
    309-file agy-legs dir. One scandir per call; a file is re-parsed when its stamp
    changes or it was last read before it settled (`_record_settled`). Only `.json` records are read: the `.log` files beside them are never records."""
    try:
        entries = sorted((e for e in os.scandir(legs) if e.name.endswith(".json")), key=lambda e: e.name)
    except OSError:
        return []
    out, seen = [], set()
    for e in entries:
        path = e.path
        seen.add(path)
        try:
            st = e.stat()
        except OSError:
            continue
        # DirEntry.stat() carries no file id on Windows
        key, settled = (st.st_mtime_ns, st.st_size), _record_settled(st)
        hit = _LEG_RECORDS.get(path)
        if hit is None or hit[0] != key or not hit[2]:
            try:
                with open(path, encoding="utf-8") as fh:
                    rec = json.load(fh)
            except (OSError, ValueError):
                rec = None
            hit = (key, rec, settled)
            _LEG_RECORDS[path] = hit
        rec = hit[1]
        conv = rec.get("conversation") if isinstance(rec, dict) else None
        if isinstance(conv, str) and conv and rec.get("mode") == "pending":
            out.append((conv, rec))
    for path in [p for p in _LEG_RECORDS if p not in seen and os.path.dirname(p) == os.fspath(legs)]:
        del _LEG_RECORDS[path]
    return out


def _pending_leg_holder_live(rec) -> bool:
    """True when a pending leg record's pid is its process: the `procStart` stamp matches, or, for a
    leg that never stamped one (the router lists it pending on the same rule), the pid is alive and
    its POSIX unix-socket endpoint still exists. A stamp-less record on Windows is never live."""
    pending = _liveness().agy_pending_owner_state(rec)
    if pending is not None:
        return pending == "live"
    stamp = rec.get("procStart")
    if isinstance(stamp, str) and stamp:
        return entry_live(rec)
    ep = rec.get("endpoint")
    return (not _is_win() and type(rec.get("pid")) is int and pid_alive(rec["pid"])
            and isinstance(ep, str) and os.path.isabs(ep) and os.path.exists(ep))


def far_codex_unbacked(entry):
    """True for a far Codex peer row whose box reported no live holder (`codexHolder`, stamped by
    `session_identity` on the far box), or reported none, once it is past the face grace."""
    return _liveness().far_codex_row_unbacked(entry)


def transport_row(d):
    """True for a Unimatrix transport face: infrastructure, never a peer."""
    if not isinstance(d, dict):
        return False
    if d.get("vendor") == "transport" or d.get("unimatrixTransport"):
        return True
    for field in ("name", "unimatrixMirrorName"):
        name = d.get(field)
        if isinstance(name, str) and name.startswith("unimatrix-transport-"):
            return True
    for field in ("sessionId", "session_id"):
        session_id = d.get(field)
        if isinstance(session_id, str) and session_id.startswith("peer-unimatrix-transport-"):
            return True
    return False


_FACE_FROM_NAME = re.compile(r'from-name="unimatrix-transport-[^"]*"')
_VIA_TRANSPORT = re.compile(r"\[([^\]\s]+) via Unimatrix transport\]")


def far_sender_name(frame) -> "str | None":
    """The originating session of a frame whose `from-name` is a transport face, else None."""
    msg = frame.get("message") if isinstance(frame, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, str) or not _FACE_FROM_NAME.search(content):
        return None
    prov = frame.get("provenance")
    name = prov.get("target") if isinstance(prov, dict) and prov.get("vendor") == "transport" else None
    if not isinstance(name, str) or not name:
        found = _VIA_TRANSPORT.search(content)
        name = found.group(1) if found else None
    if not isinstance(name, str) or name in ("", "cli") or name.startswith("unimatrix-transport-"):
        return None
    return name


def far_duplicate(d, rows):
    """True when a lower alias of this mirror's box lists the same far session among `rows`."""
    remote, sock = d.get("unimatrixRemote"), d.get(FAR_SOCKET_FIELD)
    if not remote or not sock:
        return False
    scan = [(None, mirror_scan_key(r.get("unimatrixRemote"), r.get(FAR_SOCKET_FIELD)))
            for r in rows if r is not d and isinstance(r, dict) and entry_listed(r)]
    return alias_duplicate(remote, sock, scan)


def mirror_ghost(d, rows):
    """True for a mirror the listing never shows: a transport face (bar a reply inbox, which must stay
    mirrored), a far Codex row without a live holder, or the higher alias of one far session mirrored
    under two aliases of one box."""
    return bool(d.get(FAR_SOCKET_FIELD) or d.get("unimatrixRemote")) and (
        (transport_row(d) and not d.get("unimatrixReplyInbox")) or far_codex_unbacked(d) or far_duplicate(d, rows))


_SUPERSEDED_TTL_SECONDS = 1.0
_SUPERSEDED = None


def codex_superseded_faces(rows) -> dict:
    """{id(face): surviving face} over `rows`, computed once per listing and memoized on the rows' shape.

    The memo expires after `_SUPERSEDED_TTL_SECONDS`: holder liveness changes without the rows changing, so a
    caller reusing one rows list must not read a stale survivor map."""
    global _SUPERSEDED
    sig = tuple((id(r), r.get("startedAt"), r.get("pid"), r.get("target")) for r in rows if isinstance(r, dict))
    memo = _SUPERSEDED
    now = time.monotonic()
    if memo is None or memo[0] != sig or memo[1] is not rows or now - memo[3] > _SUPERSEDED_TTL_SECONDS:
        memo = (sig, rows, _liveness().codex_superseded_faces([r for r in rows if isinstance(r, dict)]), now)
        _SUPERSEDED = memo
    return memo[2]


def codex_superseded(d, rows) -> bool:
    """True for a local Codex face another face of the same holder (pid+start, else thread) outranks."""
    return isinstance(d, dict) and d.get("vendor") == "codex" and id(d) in codex_superseded_faces(rows)


def listed_row(d, rows=()) -> bool:
    """The one listing predicate: a live peer shown once. `rows` is every session entry the listing covers."""
    return (entry_listed(d) and not transport_row(d) and not mirror_ghost(d, rows)
            and not codex_superseded(d, rows) and not _contract().origin_unverified(d))


def _local_router_peer(d, vendor) -> "tuple[Path, dict, str] | None":
    """(unimatrix state dir, peers.json row, target) of a local router face of `vendor`, else None."""
    if not isinstance(d, dict) or d.get("vendor") != vendor or not d.get("unimatrixRouterPid"):
        return None
    if d.get(FAR_SOCKET_FIELD) or d.get("unimatrixMirror") or d.get("unimatrixRemote"):
        return None
    base = delivery_settings_home() / "unimatrix"
    try:
        peers = json.loads((base / "peers.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    peers = peers.get("peers") if isinstance(peers, dict) else peers
    row = next((p for p in peers if isinstance(p, dict) and p.get("name") == d.get("name")), None) \
        if isinstance(peers, list) else None
    target = row.get("target") if row else None
    if not isinstance(target, str) or not target or "/" in target or "\\" in target:
        return None
    return base, row, target


def grok_listening(d) -> bool | None:
    """False when a local grok face has no accepting agent-mail listener, True when it has, None for no verdict."""
    found = _local_router_peer(d, "grok")
    if found is None:
        if (isinstance(d, dict) and d.get("vendor") == "grok" and not d.get("unimatrixRouterPid")
                and not (d.get(FAR_SOCKET_FIELD) or d.get("unimatrixMirror") or d.get("unimatrixRemote"))):
            return grok_name_listening(d.get("name"))
        return None
    _, row, target = found
    grok = _core_module("adapters.grok")
    return grok.listening_root(row.get("grok_home") or grok.grok_home(), target) is not None


def grok_name_listening(name) -> bool | None:
    """True/False: a live Grok registry session named `name` has/lacks an accepting listener; None when none carries the name."""
    if not isinstance(name, str) or not name:
        return None
    grok = _core_module("adapters.grok")
    home = grok.grok_home()
    try:
        peers = grok.discover_peers(home, pid_alive)
    except Exception:
        return None
    peer = next((p for p in peers if name == p.get("name") or name in (p.get("aliases") or ())), None)
    if peer is None:
        return None
    return grok.listening_root(home, peer["target"]) is not None


def agy_leg_listening(d) -> bool | None:
    """False when a local agy router face's leg record shows no live leg process, True when one holds
    it, None when the registration cannot be read (no verdict)."""
    found = _local_router_peer(d, "agy")
    if found is None:
        return None
    base, _, target = found
    try:
        rec = json.loads((base / "agy-legs" / f"{target}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return None
    pending = _liveness().agy_pending_owner_state(rec)
    if pending is not None:
        return pending == "live"
    return entry_live(rec) if isinstance(rec, dict) else None


def receive_state(d) -> tuple[bool, str | None]:
    """(canReceive, receiveReason) for a listed row, from facts the poll already holds.

    A false verdict is a mark, never a withdrawal: an inferred fact (no leg process on the record) must
    not hide a row the harness may still reach. Withdrawal stays with the observed facts `listed_row`
    and `sync` already act on (registry entry gone, dead holder, deaf bridge). A far box's own false
    mark with a known reason passes through."""
    reasons = _core_module("delivery_reason").REASONS
    if isinstance(d, dict) and d.get("canReceive") is False and d.get("receiveReason") in reasons:
        return False, d["receiveReason"]
    if agy_leg_listening(d) is False:
        return False, "no_leg_listening"
    if grok_listening(d) is False:
        return False, "no_listener"
    return True, None


def far_seen_fields():
    return {FAR_SEEN_FIELD: int(time.time() * 1000)}


def far_live_fields(d, origin=None) -> dict:
    """The origin-liveness stamp to carry onto a far row of a vendor that needs one: the far entry's own stamp, never a roster sighting."""
    c = _contract()
    stamp = origin.get(c.FAR_LIVE_AT_FIELD) if isinstance(origin, dict) else None
    if d.get("vendor") in c.ORIGIN_STAMPED_VENDORS and isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        return {c.FAR_LIVE_AT_FIELD: stamp}
    return {}


def supervisor_fields():
    """Registry fields naming this process as the roster supervisor of the mirrors it writes."""
    pid = os.getpid()
    return {"unimatrixRosterPid": pid, "unimatrixRosterProcStart": proc_start(pid)}


def _contract():
    """The peer contract module (box_id, BOX_FIELD), loaded via _unimatrix.protocol."""
    return _core_module("protocol")


def _ps_lstart(pid):
    # The harness compares this string byte for byte with ps's own output, which pads a
    # one-digit day ("Nov  4"); collapsing the whitespace hides the entry on days 1-9.
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                          capture_output=True, text=True, check=True,
                          creationflags=no_window()).stdout.strip()


def proc_start(pid, platform=None):
    """Raw process-start stamp the harness compares as a string.

    Read without a spawn through the liveness module; `ps` only when that read raises OSError off Windows."""
    try:
        return _liveness().proc_start(pid, platform)
    except OSError:
        if _is_win(platform):
            raise
        return _ps_lstart(pid)


def linux_pid_domain(read=None):
    """The Linux harness's pidDomain: `linux:<machine-id>:<pid namespace link>` (e.g. `linux:ab12..:pid:[4026531836]`).

    `read` is (path) -> text, for tests. Falls back to the bare `linux` label when either part is unreadable."""
    def default(path):
        if path.startswith("/proc/"):
            return os.readlink(path)
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    read = read or default
    try:
        return f"linux:{read('/etc/machine-id').strip()}:{read('/proc/self/ns/pid').strip()}"
    except OSError:
        return "linux"


def pid_domain(platform=None):
    plat = platform or sys.platform
    if plat == "win32":
        return f"win32:{socket.gethostname().lower()}"
    if plat == "darwin":
        return "darwin"
    return linux_pid_domain() if platform is None else "linux"


def local_endpoint(far_socket, platform=None):
    """Local endpoint for the mirror of `far_socket`: a harness-shaped cc-msg-<32 hex> name."""
    hexname = hashlib.md5(f"unimatrix-{far_socket}".encode()).hexdigest()
    if _is_win(platform):
        return "\\\\.\\pipe\\LOCAL\\cc-msg-" + hexname
    return f"{LOOPBACK_SOCKS}/cc-msg-{hexname}.sock"


def key_name(pid, endpoint, platform=None):
    """Key file name the harness expects for a session registered on `endpoint`."""
    if _is_win(platform):
        endpoint = endpoint.lower()
    return f"{pid}.{hashlib.sha256(endpoint.encode()).hexdigest()}.key"


def local_peer_key(raw, process_start, domain, platform=None):
    """Build a native key for the local process, preserving only a valid peer token."""
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        parsed = raw
    token = parsed.get("peerToken") if isinstance(parsed, dict) else parsed
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        token = secrets.token_hex(16)
    field = "procStartFt" if (platform or sys.platform) == "win32" else "procStart"
    return {"peerToken": token, field: process_start, "pidDomain": domain}


def write_peer_key(path, data):
    """Replace credentials atomically, with 0600 permissions from creation on POSIX."""
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"))
            fh.write("\n")
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def refresh_mirror_key(entry, fallback_raw):
    """Repair legacy or far-process key envelopes without rotating a valid local token."""
    if not isinstance(entry.get("procStart"), str) or not isinstance(entry.get("pidDomain"), str):
        return
    path = os.path.join(sessions_dir(), key_name(entry["pid"], entry["messagingSocketPath"]))
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raw = fallback_raw
    normalized = local_peer_key(raw, entry["procStart"], entry["pidDomain"])
    try:
        current = json.loads(raw)
    except (ValueError, TypeError):
        current = None
    if current != normalized:
        write_peer_key(path, normalized)


def recipient_token(endpoint, directory=None):
    """Read a live destination's peer key internally; credentials never cross argv or logs."""
    directory = Path(directory or sessions_dir())
    wanted = endpoint.lower() if sys.platform == "win32" else endpoint
    for path in directory.glob("*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        address, pid = entry.get("messagingSocketPath"), entry.get("pid")
        if not isinstance(address, str) or not isinstance(pid, int):
            continue
        actual = address.lower() if sys.platform == "win32" else address
        if actual != wanted or not pid_alive(pid):
            continue
        key = directory / key_name(pid, address)
        try:
            raw = key.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            if sys.platform == "win32":
                raise
            return None  # Unix receivers also support unauthenticated legacy sessions
        try:
            parsed = json.loads(raw)
        except ValueError:
            token = raw  # legacy peers wrote the token without a JSON envelope
        else:
            token = parsed.get("peerToken") if isinstance(parsed, dict) else None
        if not isinstance(token, str) or not token:
            raise ValueError("recipient key has no peerToken")
        return token
    return None



def authenticated_data(endpoint, data, directory=None):
    """Authenticate for the local recipient, replacing a far endpoint's stale auth header."""
    token = recipient_token(endpoint, directory)
    if not token:
        return data
    lines = data.splitlines(keepends=True)
    while lines:
        try:
            first = json.loads(lines[0])
        except ValueError:
            break
        if not isinstance(first, dict) or first.get("type") != "auth":
            break
        lines.pop(0)
    header = (json.dumps({"type": "auth", "token": token}) + "\n").encode("utf-8")
    return header + b"".join(lines)


def bridge_cmd(endpoint, log, remote, key, return_port=None, inbox=None, tunnel_remote=None, supervisor=None):
    """Bridge argv; `supervisor` is the roster pid the bridge exits with (its start stamp is read from the mirror entry)."""
    cmd = [console_python(), str(HERE / "unimatrix-bridge.py"), endpoint, "relay", log]
    if return_port is not None and inbox:
        cmd += [str(return_port), inbox]
    cmd += ["--remote", remote, "--key", key]
    if tunnel_remote:
        cmd += ["--tunnel-remote", tunnel_remote]
    if supervisor is not None:
        cmd += ["--supervisor", str(supervisor)]
    return cmd


def default_tunnel():
    return os.environ.get(TUNNEL_ENV) or None


SSH_INCLUDE_DEPTH = 16
_SSH_FIELDS = {}
_REACHED: set = set()
UNREACHED_ANSWER_TTL_SECONDS = 300.0


def _ssh_config_stamp() -> tuple:
    """(path, mtime_ns, size) of each config file ssh reads: the user and system files and every `Include`."""
    home = Path(os.path.expanduser("~/.ssh"))
    if os.name == "nt":
        system = Path(os.environ.get("ProgramData") or os.environ.get("SystemDrive", "C:") + os.sep + "ProgramData") / "ssh"
    else:
        system = Path("/etc/ssh")
    stamp, seen = [], set()

    def walk(path: Path, base: Path, depth: int) -> None:
        if path in seen:
            return
        seen.add(path)
        try:
            st = path.stat()
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            stamp.append((str(path), None, None))
            return
        stamp.append((str(path), st.st_mtime_ns, st.st_size))
        if depth >= SSH_INCLUDE_DEPTH:
            return
        for line in text.splitlines():
            m = re.match(r"\s*include(?:\s*=\s*|\s+)(.+)", line, re.IGNORECASE)
            if not m:
                continue
            for pattern in re.findall(r'"([^"]*)"|(\S+)', m.group(1).split("#", 1)[0]):
                target = Path(os.path.expanduser(os.path.expandvars(pattern[0] or pattern[1])))
                if not target.is_absolute():
                    target = base / target
                try:
                    found = sorted(Path(target.anchor).glob(str(target.relative_to(target.anchor))))
                except (OSError, ValueError, NotImplementedError):
                    continue
                for included in found:
                    walk(included, base, depth + 1)

    walk(home / "config", home, 0)
    walk(system / "ssh_config", system, 0)
    return tuple(stamp)


def ssh_fields(alias: str, clock=time.monotonic) -> dict:
    """`ssh -G` output for `alias` as a lowercase-key dict, asked again after an ssh config file changes, and
    for a name not currently reached also after `UNREACHED_ANSWER_TTL_SECONDS`.

    An answer with no hostname (ssh failed) is not kept. A `Match exec` result is not re-run."""
    stamp = _ssh_config_stamp()
    hit = _SSH_FIELDS.get(alias)
    if hit is not None and hit[0] == stamp and (alias in _REACHED or clock() - hit[2] < UNREACHED_ANSWER_TTL_SECONDS):
        return dict(hit[1])
    r = subprocess.run(["ssh", "-G", "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", alias],
                       capture_output=True, timeout=10, creationflags=no_window())
    fields = {}
    for line in r.stdout.decode(errors="replace").splitlines():
        k, _, v = line.partition(" ")
        fields.setdefault(k, v.strip())
    if fields.get("hostname"):
        _SSH_FIELDS[alias] = (stamp, dict(fields), clock())
    return fields


_ENDPOINTS = {}


def ssh_endpoint(alias: str) -> "tuple | None":
    """(host, port) that ssh dials for `alias`; None when `ssh -G` prints neither.

    A failed connect drops the entry (`_dial`), so the next call reads `ssh_fields` again."""
    if alias in _ENDPOINTS:
        return _ENDPOINTS[alias]
    fields = ssh_fields(alias)
    if not fields.get("hostname"):
        return None
    _ENDPOINTS[alias] = (fields["hostname"], int(fields.get("port") or 22))
    return _ENDPOINTS[alias]


def _far_dial(address, timeout=None) -> socket.socket:
    return _box_mux()._far_addresses().dial(address, timeout)


def _dial(alias, resolve, connect):
    """(ok, reason): one TCP connect to `alias`'s ssh endpoint; after a failure the endpoint is re-resolved
    once and dialled again only if it moved."""
    tried, reason = None, f"{alias}: no ssh endpoint"
    for _ in range(2):
        try:
            ep = resolve(alias)
            if ep is None or ep == tried:
                break
            tried = ep
            connect(ep, timeout=PROBE_SECONDS).close()
            _REACHED.add(alias)
            return True, ""
        except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as ex:
            where = f" {tried[0]}:{tried[1]}" if tried else ""
            reason = f"{alias}{where}: {type(ex).__name__}: {ex}"
            _ENDPOINTS.pop(alias, None)
            # A name that answered may have moved, so ask now; any other answer expires on its own.
            if alias in _REACHED:
                _REACHED.discard(alias)
                _SSH_FIELDS.pop(alias, None)
    return False, reason


def lan_reachable(alias, resolve=None, connect=None):
    """True when a TCP connection to the alias's ssh endpoint opens within PROBE_SECONDS."""
    return _dial(alias, resolve or ssh_endpoint, connect or _far_dial)[0]


def alias_route(alias, key=None) -> "str | None":
    """The ssh target of a host-key-verified address route to `alias`'s box, for a caller that has just seen the
    alias fail; None when there is none. With no `key`: `unimatrix.keys.<alias>`, else the alias's own identity, else
    the default key. A box with no address list resolves no key."""
    try:
        mux = _box_mux()
        box = mux.resolve_remote(alias)[1]
        if not mux._far_addresses().box_addresses(box, mux.machine_local_value):
            return None
        if not key:
            recorded = mux.machine_local_value(f"unimatrix.keys.{alias}")
            key = os.path.expanduser(recorded) if recorded else alias_identity(alias, ssh_fields) or default_key()
        return mux.verified_route(alias, key=key, alias_answers=lambda _h: False)
    except (MissingSettingsError, OSError, ValueError, subprocess.SubprocessError):
        return None


_CLOUD_LINK = {"last": (True, "")}  # how the last roster over the door ended: a probe of its own would cost a request


def link_probe(remote, tunnel_remote=None, resolve=None, connect=None, key=None, route=None) -> tuple:
    """(ok, reason): the link is up when the LAN alias accepts a TCP connect within PROBE_SECONDS, else has a
    verified route (`route`, default `alias_route`; the reason names it), else the tunnel alias accepts one.
    Spawns nothing while the cached endpoint answers; independent of the roster."""
    if _core_module("cloud_door").serves(remote):
        return _CLOUD_LINK["last"]
    reasons = []
    for alias in dict.fromkeys(a for a in (remote, tunnel_remote) if a):
        ok, why = _dial(alias, resolve or ssh_endpoint, connect or _far_dial)
        if ok:
            return True, ""
        reasons.append(why)
        if alias == remote:
            target = (route or alias_route)(remote, key)
            if target:
                return True, f"via verified route {target}"
    return False, "; ".join(reasons)


def alias_identity(alias, read_fields):
    """The alias's own `ssh -G` IdentityFile when it exists on disk and is not a stock id_* key, else None:
    the relay key a per-box alias pins (the shared default key is refused by such a box)."""
    try:
        path = Path(os.path.expanduser(read_fields(alias).get("identityfile", "")))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return str(path) if path.name and not path.name.startswith("id_") and path.is_file() else None


def stable_remote(alias, reachable=None, fields=None, connect=None, read_key=None, verify=None, tcp=None, key=None) -> str | None:
    """First stable name of this far box that answers now, else None: `<box>-lan` alias, then the
    first host-key-verified address in the box's machine-local far-address list, then `<box>.local`.

    For when the alias's own pinned HostName has gone stale. Costs one `ssh -G` (on the `-lan`
    alias, shared by all legs) plus a TCP wait per leg, so call it only after the alias itself
    failed. At most FAR_ADDRESSES_TRIED listed addresses are tried within FAR_ADDRESS_BUDGET_SECONDS in all
    (the verify ssh timeout shrinks to the time left). Listed addresses and `.local` are dialled on the default port as `<user>@<name>`, the only
    shape a single ssh host token can carry; the user is the alias's own, else the one ssh resolves.
    An address that answers returns `user@<address>`; the caller keeps the box id for HostKeyAlias."""
    user, at, host = alias.rpartition("@")
    lan = f"{user}{at}{host}-lan"
    base = alias if host.endswith("-lan") else lan
    memo = []

    def get_fields():
        if not memo:
            memo.append((fields or ssh_fields)(base))
        return memo[0]

    def endpoint(_):
        f = get_fields()
        return (f["hostname"], int(f.get("port") or 22)) if f.get("hostname") else None

    try:
        if not host.endswith("-lan"):
            up = reachable(lan) if reachable else lan_reachable(lan, resolve=endpoint, connect=connect)
            if up and lan_verified(lan, verify=verify, read_key=read_key, key=key):
                return lan
        f = get_fields()
        port = int(f.get("port") or 22)
        name = f"{host}.local"
        if port != 22:
            return None
        who = user or f.get("user")
        mux = _box_mux()
        far = mux._far_addresses()
        box = mux.box_of(host)
        addresses = far.box_addresses(box, read_key or mux.machine_local_value)
        if addresses:
            deadline = time.monotonic() + FAR_ADDRESS_BUDGET_SECONDS
            dial = tcp or far.tcp_connect
            vkey = key or alias_identity(alias, fields or ssh_fields) or default_key()

            def within(address):
                return time.monotonic() < deadline and dial(address)

            def bounded(target):
                left = max(1, int(deadline - time.monotonic()))
                return far.make_verify(box, vkey, timeout=left)(target)

            address, _skipped = far.first_answering(
                box, who, addresses[:FAR_ADDRESSES_TRIED], connect=within, verify=verify or bounded)
            if address:
                return far.target_for(who, address)
        (connect or _far_dial)((name, port), timeout=PROBE_SECONDS).close()
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        return None
    return f"{who}@{name}" if who else name


_LAN_VERIFIED = {}
LAN_VERIFIED_TTL_SECONDS = 60


def lan_verified(alias, verify=None, read_key=None, key=None) -> bool:
    """True when the box behind LAN `alias` proved its identity, so a TCP connect alone never selects the LAN route.

    `verify(alias) -> (status, detail)` decides when injected. Otherwise a box with a pinned host key
    (`unimatrix.hostkey.<box>`) must pass one strict `roster` ssh probe, remembered LAN_VERIFIED_TTL_SECONDS;
    a box with no pinned identity has nothing to verify against and stays on the TCP prefilter (the
    unmodified `test_unimatrix_mirror_roster.py` LAN cases require it)."""
    far = _box_mux()._far_addresses()
    box = _box_mux().box_of(alias)
    if verify is None:
        try:
            pinned = far.pinned_hostkey(box, read_key or _box_mux().machine_local_value)
        except Exception:  # unreadable machine-local config: nothing pinned to check against
            return True
        if not pinned:
            return True
        seen = _LAN_VERIFIED.get(alias)
        if seen is not None and time.monotonic() - seen < LAN_VERIFIED_TTL_SECONDS:
            return True
        try:
            key = key or default_key()
        except MissingSettingsError:
            key = None
        verify = far.make_verify(box, key)
    ok = verify(alias)[0] == far.OK
    if ok:
        _LAN_VERIFIED[alias] = time.monotonic()
    else:
        _LAN_VERIFIED.pop(alias, None)
    return ok


def pick_remote(lan, tunnel=None, reachable=None, verify=None, key=None, route=None) -> str:
    """The far box's ssh alias to use now: the LAN alias when it answers and proves the box's identity, or does not
    answer but has a verified route (`route`, default `alias_route`), else the tunnel alias.

    With no tunnel alias configured the LAN alias is returned unprobed, so nothing here
    ever requires the tunnel to exist or be up. A LAN alias whose host key fails verification is never
    chosen; the tunnel alias is the independently authenticated fallback.
    """
    if not tunnel or tunnel == lan:
        return lan
    if not (reachable or lan_reachable)(lan):
        return lan if (route or alias_route)(lan, key) else tunnel
    return lan if lan_verified(lan, verify=verify, key=key) else tunnel


def stamp_supervisor(remote, role=None) -> None:
    """Write this process's `supervisor-<pid>.json` stamp, the autolink reaper's evidence of a live supervisor.

    Self-written so a supervisor started outside autolink (install, by hand) is still reapable when no
    record names it. `role` ("bridge" or "inbox") is recorded when given, so a stamp-only supervisor can
    be addressed by request_stop. A stamp that cannot be written never stops the supervisor."""
    pid = os.getpid()
    try:
        stamp = {"pid": pid, "procStart": proc_start(pid), "remote": remote}
        if role:
            stamp["role"] = role
        write_json_atomic(str(delivery_settings_home() / "unimatrix" / f"supervisor-{pid}.json"), stamp)
    except (OSError, subprocess.SubprocessError):
        pass


def stop_request_path(pid) -> Path:
    return delivery_settings_home() / "unimatrix" / f"stop-{pid}.json"


def request_stop(pid, proc_start_value, role, remote, *, replacement=None) -> None:
    """Ask the supervisor identified by (pid, procStart) to exit on its own; the request is inert to any other process."""
    path = stop_request_path(pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"pid": pid, "procStart": proc_start_value, "role": role, "remote": remote,
              "requestedAt": time.time()}
    if replacement is not None:
        record["replacement"] = replacement
    write_json_atomic(str(path), record)


def stop_requested(own_proc_start) -> bool:
    """True only when stop-<own pid>.json exists and names `own_proc_start`.

    The caller reads its own procStart once at startup: reading it here could spawn `ps` per poll slice."""
    try:
        with open(stop_request_path(os.getpid()), encoding="utf-8") as fh:
            return json.load(fh).get("procStart") == own_proc_start
    except (OSError, ValueError, AttributeError):
        return False


def clear_stop(pid) -> None:
    """Remove `pid`'s stop request and supervisor stamp; absent files are fine."""
    for path in (stop_request_path(pid), repull_request_path(pid),
                 delivery_settings_home() / "unimatrix" / f"supervisor-{pid}.json"):
        try:
            os.remove(path)
        except OSError:
            pass


def repull_request_path(pid) -> Path:
    return delivery_settings_home() / "unimatrix" / f"repull-{pid}.json"


def request_repull(pid, proc_start_value) -> None:
    """Ask the roster supervisor identified by (pid, procStart) to run one mirror pass now; inert to any other process.

    The supervisor removes the request when that pass ends, so a vanished file is the acknowledgement."""
    path = repull_request_path(pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(str(path), {"pid": pid, "procStart": proc_start_value, "requestedAt": time.time()})


def repull_pending(pid, proc_start_value) -> bool:
    """True while `request_repull` for exactly (pid, procStart) has not been acknowledged."""
    try:
        with open(repull_request_path(pid), encoding="utf-8") as fh:
            return json.load(fh).get("procStart") == proc_start_value
    except (OSError, ValueError, AttributeError):
        return False


def clear_repull(pid) -> None:
    try:
        os.remove(repull_request_path(pid))
    except OSError:
        pass


def wait_or_stop(seconds, own_proc_start, sleep=None) -> bool:
    """Sleep `seconds` in STOP_POLL_SECONDS slices; True as soon as a stop is requested for this process.

    A pending repull request ends the wait early with False, so the poll loop runs its mirror pass now."""
    sleep = sleep or time.sleep
    for _ in range(max(1, round(seconds / STOP_POLL_SECONDS))):
        if stop_requested(own_proc_start):
            return True
        if repull_pending(os.getpid(), own_proc_start):
            return False
        sleep(STOP_POLL_SECONDS)
    return stop_requested(own_proc_start)


REPLACE_ATTEMPTS = 8
REPLACE_BACKOFF_SECONDS = 0.005


def write_json_atomic(path, data) -> None:
    """Write `data` as JSON to `path` via a tmp file and `os.replace`.

    On Windows a reader holding `path` open makes `os.replace` raise PermissionError transiently; that is
    retried up to REPLACE_ATTEMPTS times with a doubling backoff (sleeps total about 0.35s), then re-raised
    so the caller's next poll redoes the write."""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"))
    delay = REPLACE_BACKOFF_SECONDS
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.1)


def parse_args(argv) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="unimatrix-roster.py")
    p.add_argument("log")
    p.add_argument("skip", nargs="*", help="far socket paths whose bridges are run by hand")
    p.add_argument("--remote", required=True, help="ssh alias of the far box on the LAN (tried first)")
    p.add_argument("--tunnel-remote", default=None, help=f"ssh alias over the tunnel, used only when --remote does not answer (default: ${TUNNEL_ENV})")
    p.add_argument("--key", default=None)
    p.add_argument("--supervisor", type=int, default=None,
                   help="pid this roster exits with; unset, the roster outlives its launcher (autolink detaches it)")
    a = p.parse_args(argv)
    if _core_module("cloud_door").serves(a.remote):
        a.key, a.key_defaulted, a.tunnel_remote = "", False, None
        return a
    a.key_defaulted = not a.key
    if not a.key:
        settings_home()  # the ordinary roster CLI refuses a missing home before any side effect; default_key() itself defaults
        a.key = default_key()
    a.tunnel_remote = a.tunnel_remote or default_tunnel()
    return a


LABEL_SEP = "."


def bare_name(name):
    """The session name without its box label (everything from the first dot); non-strings pass through.

    A dot, not an at sign: SendMessage refuses any `@` in a recipient. Session names carry hyphens,
    never dots, and the box label may itself hold dots (an IP), so the first dot is the cut."""
    return name.partition(LABEL_SEP)[0] if isinstance(name, str) else name


def box_label(remote):
    """Which box a mirror is on: the ssh alias without any `user@` prefix."""
    return str(remote).rpartition("@")[2]


def stable_label(remote):
    """`box_label` without a trailing mDNS `.local`, the label a mirror name carries.

    Trap: the ssh alias differs by supervisor generation (`box.local`, then `box`); a name built
    from the raw alias changes on every box restart and breaks each cached address."""
    label = box_label(remote)
    return label[:-len(".local")] if label.lower().endswith(".local") and len(label) > len(".local") else label


def is_address(label) -> bool:
    """True for an IPv4 address or an IPv6 literal (colons)."""
    host = str(label).lower()
    return ":" in host or bool(re.fullmatch(r"\d+(?:\.\d+){3}", host))


_ADDRESS_BOXES = {}


def far_box(entry) -> str:
    """The far row's own box id (its stamp), or '' when it carries none or only an address."""
    stamp = entry.get(_contract().BOX_FIELD) if isinstance(entry, dict) else None
    return stamp if isinstance(stamp, str) and stamp and not is_address(stamp) else ""


def learn_address_box(remote, entries) -> None:
    """Remember which box an address alias reaches, from its far rows' stamps.

    Learned only when every stamped row agrees on one box id; a split set forgets what was learned
    (the address was re-leased), and an empty set teaches nothing."""
    host = box_label(remote).lower()
    if not is_address(host):
        return
    boxes = {far_box(e) for e in entries}
    boxes.discard("")
    if len(boxes) == 1:
        _ADDRESS_BOXES[host] = boxes.pop().lower()
    elif boxes:
        _ADDRESS_BOXES.pop(host, None)


def box_key(remote) -> str:
    """Identity of the box behind an ssh alias: `box_label` lower-cased, cut at its first dot and
    stripped of a trailing `-lan`, so `machine-b`, `Machine-b.local` and `machine-b-lan` are one box
    (the same normalisation as the peer contract's `box_id`). An address (IPv4, or IPv6 with colons)
    stays whole until `learn_address_box` has seen the box id its far rows stamp; then it is that id."""
    host = box_label(remote).lower()
    if is_address(host):
        return _ADDRESS_BOXES.get(host, host)
    label = host.partition(LABEL_SEP)[0] or host
    return label[:-4] if label.endswith("-lan") and len(label) > 4 else label


def alias_duplicate(remote, far_sock, scan):
    """True when another alias of this box already holds a live mirror of `far_sock`; the lowest alias
    keeps it, so two roster supervisors for one box never list the one far session twice."""
    want = box_key(remote)
    for key in {s for _, s in scan if isinstance(s, str) and "\0" in s}:
        other, _, sock = key.partition("\0")
        if sock == far_sock and other != remote and box_key(other) == want and other < remote:
            return True
    return False


def labelled(name, remote, box=""):
    """The name, a dot, then the box, for a mirror's session name; idempotent, so a re-mirror never stacks labels.

    The far row's own box id (`box`) wins over an alias that names another box (an address, or an ssh
    alias reaching the session through a different host); an alias of the same box keeps its spelling."""
    if not isinstance(name, str) or not name:
        return name
    label = stable_label(remote)
    if box and (is_address(label) or _contract().box_id(label) != _contract().box_id(box)):
        label = box
    return f"{bare_name(name)}{LABEL_SEP}{label}"


def mirror_scan_key(remote, far_sock):
    """A remote socket belongs to one box; legacy entries without a box retain their old key."""
    return f"{remote}\0{far_sock}" if remote and far_sock else far_sock


def same_scan_target(left, right):
    """Compare box-qualified targets while still recognizing old unqualified self entries."""
    if left == right:
        return True
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    if "\0" in left and "\0" not in right:
        return left.partition("\0")[2] == right
    if "\0" in right and "\0" not in left:
        return right.partition("\0")[2] == left
    return False


def live_sessions():
    """(bare name, box-qualified far socket or None) for every live local or mirrored session."""
    rows = session_entries()
    live = [d for d in rows if entry_listed(d)]
    for remote in {d.get("unimatrixRemote") for d in live if isinstance(d.get("unimatrixRemote"), str)}:
        learn_address_box(remote, [d for d in live if d.get("unimatrixRemote") == remote])
    aliases = {}
    for d in live:
        remote, sock = d.get("unimatrixRemote"), d.get(FAR_SOCKET_FIELD)
        if isinstance(remote, str) and isinstance(sock, str) and remote and sock:
            slot = box_key(remote), sock
            aliases[slot] = min(remote, aliases.get(slot, remote))
    superseded = codex_superseded_faces(rows) if any(d.get("vendor") == "codex" for d in live) else {}
    result = []
    for d in live:
        name, remote, sock = d.get("name"), d.get("unimatrixRemote"), d.get(FAR_SOCKET_FIELD)
        if (not isinstance(name, str) or transport_row(d)
                or (d.get("vendor") == "codex" and id(d) in superseded)
                or ((remote or sock) and far_codex_unbacked(d))
                or (isinstance(remote, str) and isinstance(sock, str) and remote and sock
                    and remote != aliases[box_key(remote), sock])):
            continue
        result.append((bare_name(name), mirror_scan_key(remote, sock)))
    return result


class PeerBindingError(ValueError):
    """A named peer denotes zero or several live peers, so it binds to none."""


def _scan_peer_box(sock) -> str:
    """The box key of a `live_sessions` row's far socket; '' for a local session."""
    return box_key(sock.partition("\0")[0]) if isinstance(sock, str) and "\0" in sock else ""


def resolve_peer_binding(name, scan=None) -> dict:
    """Bind a plan/falsifier's named peer to the one live peer it denotes: {"peer", "bare", "box"}.

    `peer` is the box-qualified name (`<bare>.<box>`; the bare name for a local session) and `box` its
    box key ('' when local). A bare name binds to its sole live holder wherever that box is; a qualified
    name binds to the live peer on that box. Zero or several matches raise PeerBindingError."""
    if not isinstance(name, str) or not name:
        raise PeerBindingError(f"no peer named {name!r}")
    if scan is None:
        scan = live_sessions()
    bare, _, label = name.partition(LABEL_SEP)
    matches = {(n, _scan_peer_box(s)) for n, s in scan if n == bare}
    if label:
        matches = {m for m in matches if m[1] and m[1] == box_key(label)}
    if len(matches) != 1:
        raise PeerBindingError(f"{name!r} matches {len(matches)} live peers: "
                               f"{sorted(f'{n}{LABEL_SEP}{b}' if b else n for n, b in matches)}")
    (n, box), = matches
    return {"peer": f"{n}{LABEL_SEP}{box}" if box else n, "bare": n, "box": box}


def reply_from_bound_peer(binding, sender) -> bool:
    """True when `sender` is the peer `binding` resolved, on whatever box it lives.

    A bare sender matches by name alone: binding already proved that name has one live holder."""
    if not isinstance(sender, str) or not isinstance(binding, dict):
        return False
    bare, _, label = sender.partition(LABEL_SEP)
    return bare == binding.get("bare") and (not label or box_key(label) == binding.get("box"))


def session_entries() -> list:
    """Every readable session entry on this box: the scan set `listed_row` collapses duplicates over."""
    sess = sessions_dir()
    try:
        files = os.listdir(sess)
    except OSError:
        return []
    rows = []
    for f in files:
        if not f.endswith(".json"):
            continue
        try:
            d = read_session_json(os.path.join(sess, f))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            rows.append(d)
    return rows


def live_bare_names(except_far_sock=None, scan=None):
    """Bare names of the live sessions; `scan` is a `live_sessions()` result reused across one sync pass.

    An entry mirroring `except_far_sock` is left out: it is the earlier mirror of the session being
    named, not a competitor for its name."""
    if scan is None:
        scan = live_sessions()
    return {n for n, sock in scan if not (except_far_sock and same_scan_target(sock, except_far_sock))}


def mirror_name(name, remote, far_sock=None, scan=None):
    """The mirror's name before listing: the bare name, or the box-labelled form when a live session
    already holds that bare name. Its sole caller, mirror_entry_name, labels the result (or uses the
    `-on-<box>` alias), so the bare form never reaches a listing.

    A far name with a dot that is not this box's label is dotted-to-hyphen first: the dot is the
    label separator, so a raw dotted name would be cut at its first dot and collide."""
    if not isinstance(name, str) or not name:
        return name
    if LABEL_SEP in name and not name.endswith((LABEL_SEP + box_label(remote), LABEL_SEP + stable_label(remote))):
        name = name.replace(LABEL_SEP, "-")
    bare = bare_name(name)
    if scan is None:
        scan = live_sessions()
    want = box_key(remote)
    # A same-named entry on this box is the face's own earlier entry (another alias, or a pre-restart socket).
    rivals = [(n, s) for n, s in scan
              if not (n == bare and isinstance(s, str) and "\0" in s and box_key(s.partition("\0")[0]) == want)]
    if bare in live_bare_names(far_sock, rivals):
        return labelled(name, remote)
    return bare_name(name)


def inbound_names() -> set:
    """Names a far box already reaches us by: live local entries its own relay holds (`unimatrixMirror`).

    The far box's inbox relay already gives such a session a local socket, so mirroring it again
    from here would list the one far session twice under one name. An inbox mirror with no peer key
    is not listable by the harness, so it never stands in for the far roster row."""
    return {bare_name(d.get("name")) for d in _inbound_mirrors()}


def _inbound_mirrors() -> list:
    """The listable relay-pushed mirror entries on this box: live, listed and keyed."""
    rows = session_entries()
    sess = sessions_dir()
    return [d for d in rows if d.get("unimatrixMirror") and listed_row(d, rows) and _has_peer_key(sess, d)]


def pushed_from_other_box(d, remote) -> bool:
    """True when pushed mirror `d` is positively attributed to a box other than `remote`: a differing box
    stamp, else a differing `<bare>.<box>` label. An entry naming no box is never foreign."""
    box = d.get(_contract().BOX_FIELD)
    if box:
        return box != _contract().box_id(remote)
    label = str(d.get("name") or "").partition(LABEL_SEP)[2]
    return bool(label) and not pushed_from(d, remote)


def other_box_only_names(remote) -> set:
    """Bare names that only pushed mirrors from boxes other than `remote` hold.

    Trap: session names are numbered per box, so another box's pushed mirror can carry the same bare
    name as one of `remote`'s sessions; it must not shadow that session's own far row."""
    held = _inbound_mirrors()
    mine = {bare_name(d.get("name")) for d in held if not pushed_from_other_box(d, remote)}
    return {bare_name(d.get("name")) for d in held if pushed_from_other_box(d, remote)} - mine


def _has_peer_key(sess, d) -> bool:
    """False only when entry `d` names a socket and has no `.key` file beside it in `sess`."""
    pid, path = d.get("pid"), d.get("messagingSocketPath")
    if not isinstance(pid, int) or not isinstance(path, str):
        return True
    return os.path.exists(os.path.join(sess, key_name(pid, path)))


def pushed_from(d, remote):
    """True when pushed mirror entry `d` was registered by `remote`'s own client: its box stamp, else its `<bare>.<box>` label."""
    box = d.get(_contract().BOX_FIELD)
    if box:
        return box == _contract().box_id(remote)
    return any(str(d.get("name") or "").endswith(LABEL_SEP + re.sub(r"[^A-Za-z0-9_-]+", "-", lab).strip("-"))
               for lab in {box_label(remote), stable_label(remote)})


def superseded_inbound(far_rows, remote) -> list:
    """(entry path, entry) of each pushed mirror from `remote` whose far session has been replaced under its name.

    Superseded means the far roster lists the entry's bare name only under other session ids; an entry
    without a session id, or whose session the roster still lists, is current."""
    live = {}
    for r in far_rows:
        e = r["entry"]
        sid = e.get("sessionId")
        if isinstance(sid, str) and sid and isinstance(e.get("name"), str):
            live.setdefault(bare_name(e["name"]), set()).add(sid)
    stale = []
    if not live:
        return stale
    sess = sessions_dir()
    try:
        files = os.listdir(sess)
    except OSError:
        return stale
    for f in files:
        path = os.path.join(sess, f)
        try:
            d = read_session_json(path)
        except (OSError, ValueError):
            continue
        if not (f.endswith(".json") and isinstance(d, dict) and d.get("unimatrixMirror")) or d.get(FAR_SOCKET_FIELD):
            continue
        sid, sids = d.get("sessionId"), live.get(bare_name(d.get("unimatrixMirrorName") or d.get("name")))
        if sids and isinstance(sid, str) and sid and sid not in sids and pushed_from(d, remote):
            stale.append((path, d))
    return stale


def prune_superseded_inbound(far_rows, remote, say):
    """Drop the registry entry and key of each superseded pushed mirror, so its name stops shadowing the live far row."""
    for path, d in superseded_inbound(far_rows, remote):
        keys = [os.path.join(os.path.dirname(path), key_name(d["pid"], d["messagingSocketPath"]))] \
            if isinstance(d.get("pid"), int) and isinstance(d.get("messagingSocketPath"), str) else []
        for p in [path, *keys]:
            try:
                os.remove(p)
            except OSError:
                pass
        say(f"unlist pushed mirror {d.get('name')} session {d.get('sessionId')}: the far box lists another session under that name")


def child_inbound_mirrors() -> list:
    """(entry path, entry) of each pushed mirror on this box that `claude_worker` proves is a child session.

    Only relay-pushed mirrors (`unimatrixMirror`, no far-socket field) are ours to drop; a harness-written
    `<pid>.json` never carries `unimatrixMirror`, so a child's own entry is never touched here."""
    sess = sessions_dir()
    try:
        files = os.listdir(sess)
    except OSError:
        return []
    found = []
    for f in files:
        path = os.path.join(sess, f)
        try:
            d = read_session_json(path)
        except (OSError, ValueError):
            continue
        if (f.endswith(".json") and isinstance(d, dict) and d.get("unimatrixMirror") is True
                and not d.get(FAR_SOCKET_FIELD) and not d.get("unimatrixReplyInbox")
                and claude_worker(d, remote=True)):
            found.append((path, d))
    return found


def prune_child_inbound_mirrors(say) -> None:
    """Drop the registry entry and key of each pushed mirror of a child session, so no listing reads it; `say` logs each drop."""
    for path, d in child_inbound_mirrors():
        keys = [os.path.join(os.path.dirname(path), key_name(d["pid"], d["messagingSocketPath"]))] \
            if isinstance(d.get("pid"), int) and isinstance(d.get("messagingSocketPath"), str) else []
        for p in [path, *keys]:
            try:
                os.remove(p)
            except OSError:
                pass
        say(f"unlist pushed mirror {d.get('name')} session {d.get('sessionId')}: a child session is never a peer.")


def far_rows(fetched, remote, skip, say, keep=()) -> dict:
    """The far rows worth mirroring after the superseded pushed mirrors of this box are dropped."""
    prune_superseded_inbound(fetched, remote, say)
    prune_child_inbound_mirrors(say)  # a pushed mirror of a child session is never kept
    inbound = inbound_names() - other_box_only_names(remote)
    return mirrorable(fetched, skip, inbound, keep, remote)


def foreign_box_row(entry, remote) -> bool:
    """True when far row `entry` carries a box stamp other than `remote`'s own: it is another box's session
    that `remote` mirrors and re-lists, never a native session of `remote`. An unstamped row is native."""
    stamp = entry.get(_contract().BOX_FIELD)
    if not isinstance(stamp, str) or not stamp:
        return False
    own = {_contract().box_id(remote), box_key(remote)}
    return stamp not in own and _contract().box_id(stamp) not in own


def mirrorable(rows, skip, inbound, keep=(), remote=None) -> dict:
    """far socket -> row for the far rows worth mirroring: true far sessions only.

    A far relay older than its re-export filter still lists its own mirrors of our sessions
    (`unimatrixMirror`, or the far-socket field); mirroring those back loops every name into a
    duplicate. `inbound` is `inbound_names()`, computed once per poll by the caller.

    Trap: `inbound` only stops a NEW mirror. A far socket in `keep` (the caller's live bridges) stays in
    the result though a relay-pushed mirror now holds its name: `sync` unmirrors a bridge whose row is
    missing, so dropping it here killed the bridge of a session the far roster still lists."""
    out = {}
    for r in rows:
        entry = r["entry"]
        sock = entry["messagingSocketPath"]
        if (sock in skip or (transport_row(entry) and not entry.get("unimatrixReplyInbox"))
                or claude_worker(entry, remote=True)
                or entry.get("unimatrixMirror") or entry.get(FAR_SOCKET_FIELD)
                or far_codex_unbacked(entry)
                or (remote is not None and foreign_box_row(entry, remote))
                or (bare_name(entry.get("name")) in inbound and sock not in keep)):
            continue
        held = out.get(sock)
        if held is None or not _staler(entry, held["entry"]):
            out[sock] = r
    return out


def _staler(entry, other) -> bool:
    """True when `entry` is an older registration of the same far socket than `other`: after a far router
    restart the roster can still list the dead pid's row beside the live one, and only the live row may bind."""
    a, b = entry.get("updatedAt"), other.get("updatedAt")
    try:
        return a is not None and b is not None and a < b
    except TypeError:
        return False


_AGENT_OK = {}
AGENT_RECHECK_SECONDS = 60


def ensure_key_loaded(key, now=None):
    """OSError naming the wait when the encrypted `key` cannot be loaded into the agent; a loaded or
    unencrypted verdict is cached so a poll loop does not respawn ssh-add -l."""
    if _core_module("cloud_door").configured():
        return
    clock = time.time() if now is None else now
    if clock - _AGENT_OK.get(key, -AGENT_RECHECK_SECONDS) < AGENT_RECHECK_SECONDS:
        return
    import importlib.util
    try:
        spec = importlib.util.spec_from_file_location("unimatrix_passphrase_roster", HERE / "unimatrix-passphrase.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        verdict = mod.ensure_agent(key)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return
    if verdict == "locked":
        raise OSError("waiting: 1Password locked")
    if verdict == "missing":
        raise OSError("passphrase_source_missing: op CLI or unimatrix.passphrase_vault unavailable")
    _AGENT_OK[key] = clock


CONTROL_PERSIST_SECONDS = 4 * POLL_SECONDS
# Windows OpenSSH has no ControlMaster: the poll dials at most once per this many seconds per far box.
WINDOWS_DIAL_MIN_SECONDS = 2 * POLL_SECONDS
_DIALS = {}


def _now():
    return time.monotonic()


def control_path(remote, home=None, key=None) -> Path:
    """Mux socket path for far `remote` and identity `key`, under <settings home>/unimatrix/ctl; short, since
    unix socket paths cap near 104 bytes.

    Trap: ssh ignores `-i` when a master already exists at ControlPath, so a path shared across keys sends
    every caller through the first caller's key, and the far authorized_keys line for that key picks the
    command (a roster key answered `send-session` with a roster dump)."""
    tag = hashlib.sha1(f"{remote}\0{key or ''}".encode("utf-8")).hexdigest()[:10]
    return (Path(home) if home else delivery_settings_home()) / "unimatrix" / "ctl" / f"r-{tag}"


def mux_options(remote, key=None):
    """ssh options that reuse one master connection across poll ticks; empty off POSIX or when the socket dir cannot be made."""
    if _is_win():
        return []
    path = control_path(remote, key=key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return []
    return ["-o", "ControlMaster=auto", "-o", f"ControlPath={path}", "-o", f"ControlPersist={CONTROL_PERSIST_SECONDS}"]


def _box_mux():
    directory = str(HERE / "lib")
    if directory not in sys.path:
        sys.path.insert(0, directory)
    return importlib.import_module("unimatrix_box_mux")



class RosterRefused(OSError):
    """The far relay answered the `roster` verb with a non-zero rc; `.verb` and `.rc` feed the roster-state record."""

    verb = "roster"

    def __init__(self, rc, detail="") -> None:
        self.rc = rc
        self.detail = detail
        super().__init__(f"roster rc={rc}" + (f": {detail}" if detail else ""))


# external-constraint: the far `roster` verb answers in 3-7s over the LAN link (ping 25-150ms) and the sshd banner
# can lag past 5s on a jittery stretch; the connect budget covers the worst observed banner (15s) and the
# subprocess budget sits above the worst observed round trip (7s) plus one redial (15s), with margin.
ROSTER_CONNECT_TIMEOUT_SECONDS = 15
ROSTER_RUN_TIMEOUT_SECONDS = 30


def _roster_once(remote, key, tunnel_remote) -> list:
    ensure_key_loaded(key)
    peer, remote = remote, pick_remote(remote, tunnel_remote, key=key)
    # Direct: the poll keeps its own Windows redial cap (`_capped_fetch`); POSIX shares the box's ControlMaster.
    r = _box_mux().for_remote(remote, key=key, peer=peer, direct=True, mux_options=lambda h: mux_options(h, key),
                              extra=["-o", f"ConnectTimeout={ROSTER_CONNECT_TIMEOUT_SECONDS}", "-o", "ServerAliveInterval=5",
                                     "-o", "ServerAliveCountMax=2"]).run("roster", timeout=ROSTER_RUN_TIMEOUT_SECONDS)
    if _core_module("cloud_door").serves(remote):
        _CLOUD_LINK["last"] = (not r.returncode, r.stderr.decode("utf-8", "replace").strip()[-200:] if r.returncode else "")
    if r.returncode:
        err = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RosterRefused(r.returncode, err[-1][:200] if err else "")
    return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]


RESET_TRIES = 3
RESET_BACKOFF_SECONDS = (1.0, 3.0)
_RESET_MARKERS = ("rc=255", "connection reset", "kex_exchange_identification")


def _is_reset(ex):
    text = str(ex).lower()
    return isinstance(ex, OSError) and any(m in text for m in _RESET_MARKERS) and "timed out" not in text


def _roster_with_reset_retry(remote, key, tunnel_remote):
    """`_roster_once`, retried on a connection reset (sshd MaxStartups drop) with jittered backoff, RESET_TRIES
    tries in ~20s at most; any other failure raises at once."""
    for attempt in range(RESET_TRIES):
        try:
            return _roster_once(remote, key, tunnel_remote)
        except OSError as ex:
            if not _is_reset(ex) or attempt == RESET_TRIES - 1:
                raise
            time.sleep(RESET_BACKOFF_SECONDS[attempt] * (1 + secrets.randbelow(100) / 100))


def fetch_roster(remote, key, tunnel_remote=None):
    """The far roster rows. A transient LAN stall (connect timeout, hung session) is retried once
    with the endpoint re-picked, so one dropped SYN is not a LINK-DOWN; a second failure raises.
    Off POSIX there is no mux: a dial inside WINDOWS_DIAL_MIN_SECONDS of the last one replays that
    outcome (rows or error) instead of dialling, and a failure is not retried."""
    if _is_win():
        return _capped_fetch(remote, key, tunnel_remote)
    try:
        return _roster_with_reset_retry(remote, key, tunnel_remote)
    except (OSError, subprocess.TimeoutExpired) as ex:
        if _is_reset(ex):
            raise
        return _roster_once(remote, key, tunnel_remote)


def _capped_fetch(remote, key, tunnel_remote):
    last = _DIALS.get(remote)
    if last and _now() - last[0] < WINDOWS_DIAL_MIN_SECONDS:
        if last[2]:
            raise OSError(last[2])
        return copy.deepcopy(last[1])
    try:
        rows = _roster_with_reset_retry(remote, key, tunnel_remote)
    except (OSError, subprocess.TimeoutExpired) as ex:
        _DIALS[remote] = (_now(), None, str(ex) or type(ex).__name__)
        raise
    _DIALS[remote] = (_now(), rows, "")
    return copy.deepcopy(rows)


def drop_session_files(pid):
    sess = sessions_dir()
    for f in os.listdir(sess):
        if f.startswith(f"{pid}."):
            try:
                os.remove(os.path.join(sess, f))
            except FileNotFoundError:
                pass  # the killed bridge removes its own file on exit


def unmirror(pid):
    tree_kill(pid)
    drop_session_files(pid)


_SESSION_JSON = {}
_SESSION_JSON_MAX = 4096
RECORD_SETTLE_NS = 2_000_000_000  # above any file clock tick
_SHARING_RETRY_ATTEMPTS = 5
_SHARING_RETRY_SLEEP = 0.02


def _record_settled(st) -> bool:
    """False while a record is so fresh that a same-length rewrite could keep its mtime: its parse is not reusable."""
    return time.time_ns() - st.st_mtime_ns > RECORD_SETTLE_NS


def read_session_json(path) -> object:
    """Parsed JSON of a registry file, re-read when its file id, mtime or size changed or it was last read before it
    settled (`_record_settled`): an idle poll reads no byte.

    A Windows sharing violation (winerror 32/33) is retried a bounded number of times; every other error raises
    unchanged, as does a violation that outlasts the retries. Callers treat the result as read-only."""
    st = os.stat(path)
    stamp, settled = (st.st_ino, st.st_mtime_ns, st.st_size), _record_settled(st)
    hit = _SESSION_JSON.get(path)
    if hit and hit[0] == stamp and hit[2]:
        return hit[1]
    for attempt in range(_SHARING_RETRY_ATTEMPTS):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            break
        except OSError as e:
            if getattr(e, "winerror", None) not in (32, 33) or attempt == _SHARING_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(_SHARING_RETRY_SLEEP)
    if len(_SESSION_JSON) >= _SESSION_JSON_MAX:
        _SESSION_JSON.clear()
    _SESSION_JSON[path] = (stamp, data, settled)
    return data


def reap_orphaned_mirrors(remote, say, unbacked=False, keep=(), bridges=None):
    """Remove this far box's mirrors whose roster supervisor is gone, stopping a bridge that is still its process.

    With `unbacked`, a mirror whose far row went unconfirmed (`mirror_unbacked`) or that the listing never
    shows (`mirror_ghost`) is reaped too: the session registry lists a file by its live bridge pid, so an
    unlisted-but-present mirror still shows.
    Pids in `keep` (the caller's own bridges) are never reaped: pass it only after a poll that refreshed
    their stamps. A failed poll passes none, so a link that stays down reaps the mirrors it can no longer vouch for.
    A bridge is killed only when its entry records a procStart it still matches: a recycled pid is never signalled.
    A bridge that outlives the group signal is SIGKILLed, and a `bridges` Popen of a reaped pid is waited on, so no
    survivor or zombie keeps the far session looking held.
    Returns the reaped (pid, name) pairs: the caller owes each far session a prompt re-mirror."""
    try:
        files = os.listdir(sessions_dir())
    except OSError:
        return []
    reaped, to_kill, owners, readable, entries = [], [], [], True, []
    for f in files:
        m = re.fullmatch(r"(\d+)(?:\.([0-9a-f]{16}))?\.json", f)
        if not m:
            continue
        path = os.path.join(sessions_dir(), f)
        try:
            d = read_session_json(path)
        except (OSError, ValueError):
            readable = False
            continue
        pid = int(m.group(1))
        if isinstance(d, dict):
            owners.append((path, pid, d))
            entries.append(d)
    for path, pid, d in owners:
        if (os.path.basename(path) != f"{pid}.json" or d.get("pid") != pid or pid in keep
                or not (mirror_orphaned(d) or (unbacked and (mirror_unbacked(d) or mirror_ghost(d, entries))))
                or stable_label(d.get("unimatrixRemote") or "") != stable_label(remote)):
            continue
        if isinstance(d.get("procStart"), str) and d["procStart"] and entry_live(d):
            to_kill.append(pid)
        reaped.append((pid, d.get("name")))
    tree_kill_many(to_kill)
    for pid in to_kill:
        if not _is_win() and pid_alive(pid):
            _signal_pid(pid, signal.SIGKILL)
    for b in (bridges or {}).values():
        if b.pid in to_kill:
            b.poll()
    for pid, name in reaped:
        drop_session_files(pid)
        say(f"reaped orphaned mirror {name} bridge {pid}")
    gone = {pid for pid, _ in reaped}
    reap_stale_sockets([o for o in owners if o[1] not in gone], keep, readable, say)
    return reaped


SOCKET_GRACE_SECONDS = 2 * POLL_SECONDS
STALE_FIELD = "unimatrixStale"
LOOPBACK_SOCK_RE = re.compile(r"cc-msg-[0-9a-f]{32}\.sock")
PIPE_PREFIX = "\\\\.\\pipe\\"


def liveness_unknown(d):
    """True when the entry records no usable pid, so neither liveness nor death can be shown."""
    pid = d.get("pid")
    return not isinstance(pid, int) or isinstance(pid, bool)


def process_holds(d):
    """True when the entry's own live process still holds its socket; the roster that owns that process
    reaps it, so no other roster's sweep unlinks the socket out from under it."""
    return not d.get(STALE_FIELD) and entry_live(d)


def live_agy_leg_sockets():
    """Basenames of the adapter endpoints named by agy-legs records whose leg or agy process is alive.

    An agy leg's adapter socket is recorded only in `agy-legs/<conversation>.json`, apart from any
    session entry's `messagingSocketPath`, so a sweep keyed on session entries alone reads it as
    ownerless. None when a leg record is unreadable: a possible owner suspends every unlink."""
    try:
        legs = _liveness().state_dir() / "agy-legs"
        names = sorted(legs.glob("*.json")) if legs.is_dir() else []
    except OSError:
        return None
    owned = set()
    for leg in names:
        try:
            rec = json.loads(leg.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None
        if not isinstance(rec, dict) or not isinstance(rec.get("endpoint"), str):
            continue
        pids = [p for p in (rec.get("pid"), rec.get("agy_pid")) if isinstance(p, int) and not isinstance(p, bool)]
        if any(p > 0 and pid_alive(p) for p in pids):
            owned.add(os.path.basename(rec["endpoint"]))
    return owned


def mark_stale(path, d, say):
    """Record `unimatrixStale` on the entry at `path` so `entry_listed` drops it; the entry is never deleted."""
    if d.get(STALE_FIELD):
        return
    write_json_atomic(path, {**d, STALE_FIELD: True})
    say(f"marked stale {d.get('name')} ({d.get('messagingSocketPath')})")


def _non_session_held_sockets():
    """Loopback socket paths owned by live non-session processes (agy legs and the peer router)."""
    held = set()
    uni = settings_home() / "unimatrix"
    legs_dir = uni / "agy-legs"
    try:
        for path in legs_dir.glob("*.json"):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if (isinstance(rec, dict) and isinstance(rec.get("pid"), int) and pid_alive(rec["pid"])
                    and isinstance(rec.get("endpoint"), str) and rec["endpoint"]):
                held.add(rec["endpoint"])
                held.add(os.path.join(LOOPBACK_SOCKS, os.path.basename(rec["endpoint"])))
    except OSError:
        pass
    try:
        rrec = json.loads((uni / "router" / "router.pid.json").read_text(encoding="utf-8"))
        if isinstance(rrec, dict) and isinstance(rrec.get("pid"), int) and pid_alive(rrec["pid"]):
            held.add(os.path.join(LOOPBACK_SOCKS, os.path.basename(local_endpoint("unimatrix-peer-router"))))
    except (OSError, ValueError, TypeError):
        pass
    return held


def reap_stale_sockets(owners, keep, readable, say):
    """Unlink loopback cc-msg-*.sock files no listed entry owns; mark ownerless win32 pipe entries stale.

    `owners` is (entry path, pid, entry) for every readable session file. A win32 pipe cannot be
    unlinked, so its dead owner's entry is marked stale instead. An owner whose liveness is unknown is
    marked stale and its socket kept. A socket younger than `SOCKET_GRACE_SECONDS` is spared (its entry may
    not be written yet), and an unreadable session file (a possible owner) suspends every unlink."""
    listed = {d.get("messagingSocketPath") for _, pid, d in owners if pid in keep or entry_listed(d)}
    for path, pid, d in owners:
        endpoint = d.get("messagingSocketPath")
        if not isinstance(endpoint, str) or endpoint in listed or d.get(STALE_FIELD):
            continue
        if liveness_unknown(d) or endpoint.startswith(PIPE_PREFIX):
            mark_stale(path, d, say)
    if _is_win() or not readable:
        return
    try:
        socks = os.listdir(LOOPBACK_SOCKS)
    except OSError:
        return
    held = {d.get("messagingSocketPath") for _, _, d in owners if liveness_unknown(d) or process_holds(d)}
    legs = live_agy_leg_sockets()
    if legs is None:
        return
    held |= _non_session_held_sockets()
    for f in socks:
        full = os.path.join(LOOPBACK_SOCKS, f)
        if not LOOPBACK_SOCK_RE.fullmatch(f) or full in listed or full in held or f in legs:
            continue
        try:
            if time.time() - os.stat(full).st_mtime < SOCKET_GRACE_SECONDS:
                continue
            if _core_module("transport")._remove_stale_socket(full, probe_timeout=0):
                say(f"unlinked stale socket {full}")
        except OSError:
            continue


def reap_child_agy_legs(say) -> None:
    """Remove the agy leg record of every conversation the agy store proves an invoke_subagent child (subagents never register)."""
    for conv in _core_module("adapters.agy").reap_child_legs(delivery_settings_home() / "unimatrix" / "agy-legs"):
        say(f"reaped agy child leg {conv}")


def reap_unbacked_agy_faces(say) -> None:
    """Remove the local registry rows of agy router faces whose agy process is gone.

    The registry lists a file by its live face pid, so an unlisted-but-present face still shows in
    ListAgents. A face younger than `AGY_FACE_GRACE_SECONDS` is spared (its leg record may not exist
    yet) unless its leg record proves both the leg pid and the agy session dead; the face process
    is signalled only while it is still the process its entry recorded."""
    try:
        files = os.listdir(sessions_dir())
    except OSError:
        return
    liveness = _liveness()
    reaped, to_kill = [], []
    for f in files:
        m = re.fullmatch(r"(\d+)\.json", f)
        if not m:
            continue
        try:
            d = read_session_json(os.path.join(sessions_dir(), f))
        except (OSError, ValueError):
            continue
        pid = int(m.group(1))
        if not isinstance(d, dict) or d.get("pid") != pid or not local_agy_face_unbacked(d):
            continue
        if (liveness.stamp_fresh(d, "startedAt", AGY_FACE_GRACE_SECONDS)
                and not liveness.agy_face_registration_dead(d)):
            continue
        if isinstance(d.get("procStart"), str) and d["procStart"] and entry_live(d):
            to_kill.append(pid)
        reaped.append((pid, d.get("name")))
    tree_kill_many(to_kill)
    for pid, name in reaped:
        drop_session_files(pid)
        say(f"reaped unbacked agy face {name} pid {pid}")
    try:
        orphans = liveness.agy_peer_rows_orphaned()
        if orphans:
            hook = _codex_hook()
            dropped = set(hook.drop_peer_rows(delivery_settings_home() / "unimatrix" / "peers.json",
                                              {t for _, t in orphans}))
            for name, target in orphans:
                if name in dropped:
                    say(f"reaped orphaned agy peer row {name} (target {target})")
    except Exception as e:
        say(f"orphaned agy peer row reap failed: {e}")


def log_label(entry):
    """Log-file label from a far-supplied entry: the name only when it is path-safe, else the pid."""
    name = entry.get("name")
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name) and not name.startswith("."):
        return name
    return str(entry["pid"])


ENGINE_FIELDS = ("engine_sha", "engine_checkout_sha", "engine_freshness")


def engine_fields(row):
    """The far box's engine identity fields present on a roster row; nothing else is passed."""
    return {k: row[k] for k in ENGINE_FIELDS if k in row}


def muse_session_registered(entry) -> bool:
    """True when a vendorless sessions entry carries the session id of a Muse root in the host-sessions registry."""
    sid = entry.get("sessionId")
    if entry.get("vendor") or not isinstance(sid, str) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]{0,127}", sid):
        return False
    path = delivery_settings_home() / "host-sessions" / "muse" / f"{sid}.json"
    if not path.is_file():  # a stat, not an open: nearly every session has no Muse record, and a scan asks per record
        return False
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(row, dict) and row.get("provider") == "muse" and row.get("session_id") == sid


def session_identity(entry, box=None) -> dict:
    """Add display metadata without changing the address owned by the harness."""
    vendor = entry.get("vendor")
    if vendor not in ("claude", "transport") and vendor not in _contract().VENDORS:
        sid = entry.get("sessionId") or ""
        if muse_session_registered(entry):
            vendor = "muse"
        elif isinstance(sid, str) and sid.startswith("peer-codex-"):
            vendor = "codex"
        elif isinstance(sid, str) and sid.startswith("peer-agy-"):
            vendor = "agy"
        elif (isinstance(entry.get("version"), str)
              and re.fullmatch(r"\d+\.\d+\.\d+(?:[-+].*)?", entry["version"])
              and not str(sid).startswith("peer-")):
            vendor = "claude"
        else:
            vendor = "unknown"
    far = entry.get(FAR_SOCKET_FIELD) or entry.get("unimatrixMirror")
    origin = entry.get("box") or box or ("unknown" if far else _contract().local_box())
    out = {"vendor": vendor, "box": str(origin), "cwd": entry.get("cwd") or ""}
    if entry.get("leg_mode") == "pending":
        out["leg_mode"] = "pending"
    out["canReceive"], reason = receive_state(entry)
    if reason:
        out["receiveReason"] = reason
    holder = _liveness().codex_face_holder(entry) if box is None and vendor == "codex" else None
    if holder:
        out["codexHolder"] = holder
    return out


def mirror_identity(entry, remote) -> dict:
    out = session_identity(entry, stable_label(remote))
    if out.get("vendor") == "grok":
        # A Grok listener lives on its own box; this box's verdict about it is never evidence, so only the far entry's own stamp is carried.
        out.pop("canReceive", None)
        out.pop("receiveReason", None)
        if isinstance(entry.get("canReceive"), bool):
            out["canReceive"] = entry["canReceive"]
            if isinstance(entry.get("receiveReason"), str):
                out["receiveReason"] = entry["receiveReason"]
    if entry.get("pidDomain"):
        out["farPidDomain"] = entry["pidDomain"]
    return out


def remote_mirrors(entries, remote=None):
    """Select one box's mirrors before resolving a socket that other boxes can also use."""
    entries = list(entries)
    if not remote:
        return entries
    want = stable_label(remote)
    matches = [entry for entry in entries
               if stable_label(entry.get("unimatrixRemote") or entry.get(_contract().BOX_FIELD)
                            or entry.get("box") or "") == want]
    if matches:
        return matches
    # Truly legacy records lack both remote fields. Callers still refuse ambiguous results.
    return [entry for entry in entries if not entry.get("unimatrixRemote") and not entry.get("box")]


def mirror_entry_name(entry, remote, far_sock=None, scan=None):
    """A far session's local name: always carrying its box, so no peer listing hides which host it runs on.

    Strict legacy UUID peers get a readable alias already ending `-on-<box>`; every other name takes
    the `labelled()` form."""
    name = entry.get("name")
    legacy = re.fullmatch(r"(codex|agy)-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", str(name), re.I)
    aliased = bool(legacy) and session_identity(entry)["vendor"] != "claude"
    if aliased:
        vendor, target = legacy.groups()
        cwd = str(entry.get("cwd") or "").replace("\\", "/").rstrip("/")
        repo = re.sub(r"[^A-Za-z0-9_-]+", "-", cwd.rsplit("/", 1)[-1]).strip("-") or "session"
        box = re.sub(r"[^A-Za-z0-9_-]+", "-", str(entry.get("box") or stable_label(remote))).strip("-").lower()
        short = hashlib.sha256(target.lower().encode()).hexdigest()[:10]
        name = f"{vendor.lower()}-{repo}-{short}-on-{box or 'unknown'}"
    name = mirror_name(name, remote, mirror_scan_key(remote, far_sock), scan)
    return name if aliased else labelled(name, remote, far_box(entry))


REMOTE_IP_FIELD = "unimatrixRemoteIp"
_remote_ips = {}
REMOTE_IP_TTL_S = 300.0
REMOTE_IP_FAIL_TTL_S = 30.0


def remote_ip(remote) -> str:
    """The far box's IP, cached per remote (300s; a failed lookup 30s); '' when it does not resolve.

    Resolves the host `ssh -G` says ssh dials, not the alias: an ssh alias may name no host at all, or
    one that resolves only link-local. The relay matches ssh client addresses against this recorded value
    and never resolves names itself.
    """
    remote = str(remote or "")
    if _core_module("cloud_door").serves(remote):
        return ""
    now = time.monotonic()
    hit = _remote_ips.get(remote)
    if hit is not None and now < hit[1]:
        return hit[0]
    host = remote.rpartition("@")[2]
    try:
        host = ssh_fields(remote).get("hostname") or host
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # no usable ssh: the bare name is all there is
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        infos.sort(key=lambda i: i[0] != socket.AF_INET)
        ip, ttl = infos[0][4][0], REMOTE_IP_TTL_S
    except (OSError, IndexError, UnicodeError):
        ip, ttl = "", REMOTE_IP_FAIL_TTL_S
    _remote_ips[remote] = (ip, now + ttl)
    return ip


BOUND_SINCE = {}  # bridge pid -> spawn time; a bridge unknown here is never judged deaf


def bridge_deaf(pid, endpoint):
    """True when a bridge this process spawned outlived `SOCKET_GRACE_SECONDS` yet its socket file is gone."""
    since = BOUND_SINCE.get(pid)
    return (since is not None and not _is_win() and time.time() - since >= SOCKET_GRACE_SECONDS
            and not os.path.exists(endpoint))


def bridge_unlisted(pid):
    """True when bridge `pid` has no registry entry: the reap dropped it, so the roster must not count it as holding the far session."""
    return not os.path.exists(os.path.join(sessions_dir(), f"{pid}.json"))


def mirror_record(row, cfg, scan, owner, ip) -> dict:
    e = row["entry"]
    far_sock = e["messagingSocketPath"]
    d = {k: v for k, v in e.items() if k not in ("pid", "procStart", "pidDomain", "messagingSocketPath")}
    if "name" in d:
        d["name"] = mirror_entry_name(e, cfg.remote, far_sock, scan)
        d["unimatrixFarName"] = e["name"]
    d.update(mirror_identity(e, cfg.remote))
    c = _contract()
    d[c.BOX_FIELD] = d.get(c.BOX_FIELD) or c.box_id(cfg.remote)
    d.pop(REMOTE_IP_FIELD, None)
    if ip:
        d[REMOTE_IP_FIELD] = ip
    d.update(farPid=e["pid"], unimatrixRemote=cfg.remote,
             **{FAR_SOCKET_FIELD: far_sock}, **owner, **far_seen_fields(), **far_live_fields(d, e), **engine_fields(row))
    role = _core_module("sender_role")
    if d.get(role.ROLE_FIELD) not in role.ROLES:
        d.pop(role.ROLE_FIELD, None)
    return d


def mirror(row, cfg, say, scan=None):
    e = row["entry"]
    far_sock = e["messagingSocketPath"]
    endpoint = local_endpoint(f"{cfg.remote}:{far_sock}")
    if not _is_win():
        os.makedirs(os.path.dirname(endpoint), mode=0o700, exist_ok=True)
    b = spawn(bridge_cmd(endpoint, os.path.join(os.path.dirname(os.path.abspath(cfg.log)),
                                                f"unimatrix-bridge-{log_label(e)}.log"),
                         cfg.remote, cfg.key, tunnel_remote=cfg.tunnel_remote, supervisor=os.getpid()))
    BOUND_SINCE[b.pid] = time.time()
    time.sleep(1)
    d = mirror_record(row, cfg, scan, supervisor_fields(), remote_ip(cfg.remote))
    d.update(pid=b.pid, procStart=proc_start(b.pid), pidDomain=pid_domain(), messagingSocketPath=endpoint)
    b.unimatrix_bridge_start = d["procStart"]
    b.unimatrix_retirement = None
    sess = sessions_dir()
    write_json_atomic(os.path.join(sess, f"{b.pid}.json"), d)
    write_peer_key(os.path.join(sess, key_name(b.pid, endpoint)),
                   local_peer_key("", d["procStart"], d["pidDomain"]))  # a far key is never adopted
    say(f"mirror {e.get('name')} {far_sock} -> bridge {b.pid} {endpoint}")
    return b


FAR_LIVENESS_FIELDS = ("updatedAt", "statusUpdatedAt", "status")  # the far session's activity, never the face's


def far_identity_crossed(d, row, sock):
    """True when mirror record `d`, bridged under far socket `sock`, holds another far session's name or socket than `row` shows.

    The far name a mirror was built for may follow a rename only while the far session id vouches for it
    (both sides carry the same non-empty id); without that, the pipe now answers as a different session."""
    held = d.get(FAR_SOCKET_FIELD)
    if isinstance(held, str) and held and held != sock:
        return True
    far_name, now = d.get("unimatrixFarName"), row["entry"].get("name")
    if not (isinstance(far_name, str) and far_name and isinstance(now, str) and now) or far_name == now:
        return False
    sid = d.get("sessionId")
    return not (isinstance(sid, str) and sid and sid == row["entry"].get("sessionId"))


def far_face_restarted(d, row, sock) -> bool:
    """True when mirror record `d` is the same far face under a new far pid: socket and name unchanged, pid moved.

    A face keeps its far socket and name across a router restart and mints a new pid and session id; a
    different session on that socket shows as another name or socket (`far_identity_crossed`)."""
    far_pid = row["entry"].get("pid")
    return (isinstance(far_pid, int) and far_pid > 0 and d.get("farPid") != far_pid
            and not far_identity_crossed(d, row, sock))


def rename_live_mirror(pid, sock, row, cfg, say, scan=None, adopt_restart=False) -> None:
    """Refresh a live bridge's far identity when its stable remote socket is reused.

    The bridge's local pid/process identity stays its own. The relay destination must
    follow the remote process, which may restart without changing its socket or name.
    Writes `sessionId` only with `adopt_restart` and only for a restarted face (`far_face_restarted`);
    otherwise a changed far session is crossed (`crossed_mirrors`) and rebuilt.
    """
    name = row["entry"].get("name")
    path = os.path.join(sessions_dir(), f"{pid}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(d, dict):
        return
    refresh_mirror_key(d, "")
    updates = {}
    if d.get("unimatrixRemote") != cfg.remote:
        updates["unimatrixRemote"] = cfg.remote
    ip = remote_ip(cfg.remote)
    if ip and d.get(REMOTE_IP_FIELD) != ip:
        updates[REMOTE_IP_FIELD] = ip
    elif not ip and REMOTE_IP_FIELD in d and "unimatrixRemote" in updates:
        d.pop(REMOTE_IP_FIELD)
    identity = mirror_identity(row["entry"], cfg.remote)
    for field, value in identity.items():
        if field == "cwd" and not value:
            continue
        if d.get(field) != value:
            updates[field] = value
    state_dropped = False
    if identity.get("vendor") == "grok":
        for field in ("canReceive", "receiveReason"):
            if field not in identity and field in d:
                d.pop(field)
                state_dropped = True
    left_pending = "leg_mode" in d and "leg_mode" not in identity  # promoted to live: the stamp must not outlive it
    if left_pending:
        d.pop("leg_mode")
    contract = _contract()
    if not d.get(contract.BOX_FIELD):
        updates[contract.BOX_FIELD] = contract.box_id(cfg.remote)
    for field in FAR_LIVENESS_FIELDS:
        if field in row["entry"] and d.get(field) != row["entry"][field]:
            updates[field] = row["entry"][field]
    far_pid = row["entry"].get("pid")
    if adopt_restart and far_face_restarted(d, row, sock):
        far_sid = row["entry"].get("sessionId")
        if isinstance(far_sid, str) and far_sid and d.get("sessionId") != far_sid:
            updates["sessionId"] = d["sessionId"] = far_sid
    if isinstance(far_pid, int) and far_pid > 0 and d.get("farPid") != far_pid:
        updates["farPid"] = far_pid
    for field, value in supervisor_fields().items():
        if d.get(field) != value:
            updates[field] = value
    if not _liveness().stamp_fresh(d, FAR_SEEN_FIELD, POLL_SECONDS):
        updates.update(far_seen_fields())
    updates.update({k: v for k, v in far_live_fields(d, row["entry"]).items() if d.get(k) != v})
    crossed = far_identity_crossed(d, row, sock)
    if isinstance(name, str) and name and not crossed:
        want = mirror_entry_name(row["entry"], cfg.remote, sock, scan)
        if d.get("unimatrixFarName") != name:
            updates["unimatrixFarName"] = name
        if d.get("name") != want:
            updates["name"] = want
    projection_cleared = False
    if not crossed:
        for field in ("target", "aliases"):
            if field in row["entry"]:
                if d.get(field) != row["entry"][field]:
                    updates[field] = row["entry"][field]
            elif field in d:
                d.pop(field)
                projection_cleared = True
    role = _core_module("sender_role")
    far_role = row["entry"].get(role.ROLE_FIELD)
    role_dropped = False
    if crossed or far_role not in role.ROLES:
        role_dropped = d.pop(role.ROLE_FIELD, None) is not None
    elif d.get(role.ROLE_FIELD) != far_role:
        updates[role.ROLE_FIELD] = far_role
    if updates or left_pending or role_dropped or projection_cleared or state_dropped:
        d.update(updates)
        write_json_atomic(path, d)
        if left_pending or set(updates) != {FAR_SEEN_FIELD}:
            say(f"refresh mirror {sock} -> {d.get('name')} far pid {d.get('farPid')}")


def crossed_mirrors(bridges, rows):
    """Far sockets whose live mirror can reach the wrong session: (mirror name, far socket) pairs.

    Crossed means the bridge left a `<pid>.misroute` marker (the far end answered as another session),
    the mirror's `farPid` is not its row's pid (checked after the refresh), the mirror's `sessionId`
    differs from (or, for a legacy mirror, is missing against) its row's non-empty one, it holds another
    far session's name or socket than its row (`far_identity_crossed`; the refresh never rebinds those), or another
    live mirror of this remote carries the identical session name for a different far socket. Names
    compare in full: a box-labelled twin of a bare name is the intended disambiguation, not a crossing."""
    seen, by_name, crossed = {}, {}, set()
    for sock, row in rows.items():
        b = bridges.get(sock)
        if not b or b.poll() is not None:
            continue
        try:
            with open(os.path.join(sessions_dir(), f"{b.pid}.json"), encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        name = d.get("name") if isinstance(d.get("name"), str) else row["entry"].get("name")
        seen[sock] = name
        far_pid = row["entry"].get("pid")
        if isinstance(far_pid, int) and far_pid > 0 and d.get("farPid") != far_pid:
            crossed.add(sock)
        far_sid = row["entry"].get("sessionId")
        if isinstance(far_sid, str) and far_sid and d.get("sessionId") != far_sid:
            crossed.add(sock)
        if far_identity_crossed(d, row, sock) or os.path.exists(os.path.join(sessions_dir(), f"{b.pid}.misroute")):
            crossed.add(sock)
        if isinstance(d.get("name"), str) and d["name"]:
            by_name.setdefault(d["name"], []).append(sock)
    for socks in by_name.values():
        if len(socks) > 1:
            crossed.update(socks)
    return [(seen[s], s) for s in rows if s in crossed]


def renamed_muse_target(entry, rows) -> bool:
    """True when Muse `entry` (a far row or a mirror record) names a session that a live far row in `rows`
    lists under another name: its registry row was rewritten, and the new row carries the old address as an alias."""
    if not isinstance(entry, dict) or entry.get("vendor") != "muse":
        return False
    target = entry.get("target")
    if not isinstance(target, str) or not target:
        return False
    name = bare_name(entry.get("unimatrixFarName") or entry.get("name"))
    return any(r["entry"].get("target") == target and bare_name(r["entry"].get("name")) != name
               for r in rows.values())


def replaced_by_live_row(pid, far_sids, rows=None) -> bool:
    """True when mirror `pid`'s far session has been replaced: `far_sids` (bare far name -> live session ids)
    lists its far name only under other session ids, so no re-registration gap can bring it back.
    A Muse mirror whose session `rows` list under a rewritten name is replaced too (`renamed_muse_target`)."""
    try:
        with open(os.path.join(sessions_dir(), f"{pid}.json"), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return False
    if rows and isinstance(d, dict) and renamed_muse_target(d, rows):
        return True
    live = far_sids.get(bare_name(d.get("unimatrixFarName"))) if isinstance(d, dict) else None
    sid = d.get("sessionId") if isinstance(d, dict) else None
    return bool(live) and isinstance(sid, str) and bool(sid) and sid not in live and None not in live


ABSENT_POLLS_BEFORE_UNMIRROR = 2
_ABSENT = {}  # far socket -> consecutive polls its row was missing from the far roster


def far_inventory(fetched):
    """Exact identifiers from a successful export, before any local alias or mirror filtering."""
    identities = set()
    for row in fetched:
        entry = row["entry"]
        ids = [entry.get(key) for key in ("target", "sessionId") if entry.get(key)]
        if not ids or not all(isinstance(value, str) for value in ids):
            return None
        identities.update(ids)
    return sorted(identities)


def mirror_request(rows, cfg, owner, scan, inventory=None):
    """Build one local control request for a far roster, including its hidden reply routes."""
    ip = remote_ip(cfg.remote) if rows else None
    learn_address_box(cfg.remote, [r["entry"] for r in rows.values()])
    scan = list(scan)
    records = []
    for sock, row in rows.items():
        if claude_worker(row["entry"], remote=True):
            continue
        if alias_duplicate(cfg.remote, sock, scan):
            continue
        record = mirror_record(row, cfg, scan, owner, ip)
        records.append(record)
        if record.get("name"):
            scan.append((bare_name(record["name"]), mirror_scan_key(cfg.remote, sock)))
    request = {"op": "sync-mirrors", "remote": cfg.remote, "key": cfg.key,
               "tunnel_remote": cfg.tunnel_remote, "owner": owner, "routes": records}
    if inventory is not None:
        request["far_inventory"] = inventory
    return request


def _mirror_control(req):
    # Import by path only in the roster supervisor. The router imports these registry helpers.
    mod = sys.modules.get("unimatrix_roster_router")
    if mod is None:
        spec = importlib.util.spec_from_file_location("unimatrix_roster_router", HERE / "unimatrix-peer-router.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules[spec.name] = mod
    return mod.request_line(mod.endpoint_path(mod.ROUTER_ENDPOINT_SEED), req, 3)


def sync_shared(bridges, current, rows, cfg, owner, say) -> bool:
    """Publish hub routes while retaining legacy endpoints for replies already in flight."""
    far_ids = {}
    for row in rows.values():
        entry = row["entry"]
        far_ids.setdefault(bare_name(entry.get("name")), set()).add(entry.get("sessionId"))
    previous_misses = getattr(cfg, "mirror_misses", {})
    kept, misses = dict(rows), {}
    for sock in current.keys() - rows.keys():
        prior = current[sock]["entry"]
        live_ids = far_ids.get(bare_name(prior.get("name")), ())
        replaced = (live_ids and prior.get("sessionId") and prior["sessionId"] not in live_ids and None not in live_ids
                    or renamed_muse_target(prior, rows))
        missed = previous_misses.get(sock, 0) + 1
        if not replaced and missed < ABSENT_POLLS_BEFORE_UNMIRROR:
            kept[sock], misses[sock] = current[sock], missed
    try:
        request = mirror_request(kept, cfg, owner, live_sessions() if kept else (),
                                 inventory=getattr(cfg, "far_inventory", None))
        response = _mirror_control(request)
    except (OSError, ValueError):
        return False
    if not response.get("ok"):
        return False
    generation = {"pid": response.get("pid"), "procStart": response.get("procStart")}
    if not _liveness().supervisor_live(generation):
        return False
    expected = {(d[FAR_SOCKET_FIELD], d.get("sessionId"), d["farPid"]) for d in request["routes"]}
    confirmed = response.get("routes")
    if not isinstance(confirmed, list) or sorted(confirmed) != sorted(sock for sock, _, _ in expected):
        return False
    published = {(d[FAR_SOCKET_FIELD], d.get("sessionId"), d.get("farPid"))
                 for d in session_entries() if d.get("unimatrixSharedMirror")
                 and d.get("pid") == generation["pid"] and d.get("procStart") == generation["procStart"]
                 and d.get("unimatrixRemote") == cfg.remote and d.get(FAR_SOCKET_FIELD)
                 and all(d.get(field) == value for field, value in owner.items())}
    if published != expected:
        return False
    # Older bridges can acknowledge custody before SSH completes. Only ask versions we launched
    # with cooperative retirement to stop, and keep them tracked until their process exits.
    current_sockets = {sock for sock, _, _ in expected}
    for sock, bridge in list(bridges.items()):
        if bridge.poll() is not None:
            BOUND_SINCE.pop(bridge.pid, None)
            del bridges[sock]
            continue
        start = getattr(bridge, "unimatrix_bridge_start", None)
        if sock not in current_sockets:
            misses[sock] = min(previous_misses.get(sock, 0) + 1, ABSENT_POLLS_BEFORE_UNMIRROR)
            if misses[sock] < ABSENT_POLLS_BEFORE_UNMIRROR:
                continue
        if start and bridge.unimatrix_retirement != generation:
            try:
                request_stop(bridge.pid, start, "mirror-bridge", cfg.remote, replacement=generation)
            except OSError as exc:
                say(f"bridge {bridge.pid} retirement request failed: {exc}")
            else:
                bridge.unimatrix_retirement = generation
    cfg.mirror_generation = generation
    cfg.mirror_misses = misses
    current.clear()
    current.update((sock, kept[sock]) for sock in confirmed)
    return True


def reconcile_mirrors(bridges, current, rows, cfg, owner, say):
    if sync_shared(bridges, current, rows, cfg, owner, say):
        return
    generation = getattr(cfg, "mirror_generation", None)
    if generation and _liveness().supervisor_live(generation):
        return
    cfg.mirror_generation = None
    current.clear()
    guarded(say, "sync", sync, bridges, rows, cfg, say)


def sync(bridges, rows, cfg, say) -> None:
    """One reconcile pass: `rows` is far socket -> roster row; `bridges` far socket -> Popen.

    A live bridge whose row is missing is kept for `ABSENT_POLLS_BEFORE_UNMIRROR` polls in a row: a far
    router or engine respawn re-registers its sessions within seconds, and one poll landing in that gap
    must not drop a peer's mirror."""
    scan = live_sessions()
    if rows:
        learn_address_box(cfg.remote, [r["entry"] for r in rows.values()])
    for sock in rows:
        _ABSENT.pop(sock, None)
    for sock, row in rows.items():
        b = bridges.get(sock)
        if alias_duplicate(cfg.remote, sock, scan):
            if b:
                unmirror(bridges.pop(sock).pid)
                say(f"unmirror {sock}: another alias of this box mirrors it")
            continue
        deaf = b and b.poll() is None and (bridge_deaf(b.pid, local_endpoint(f"{cfg.remote}:{sock}"))
                                           or bridge_unlisted(b.pid))
        if b and b.poll() is None and not deaf:
            try:
                rename_live_mirror(b.pid, sock, row, cfg, say, scan, adopt_restart=True)
            except Exception as exc:  # one row's refresh must not starve the other mirrors' rebind
                say(f"refresh mirror {sock} failed ({exc!r}); retried next poll")
            continue
        if deaf:
            say(f"bridge {b.pid} for {sock} lost its socket or registry entry; re-mirror")
        elif b:
            say(f"bridge {b.pid} for {sock} exited rc={b.poll()}; re-mirror")
        if b:
            BOUND_SINCE.pop(b.pid, None)
            unmirror(b.pid)
            scan = [(n, s) for n, s in scan if not same_scan_target(s, mirror_scan_key(cfg.remote, sock))]
        bridges[sock] = mirror(row, cfg, say, scan)
        nm = mirror_entry_name(row["entry"], cfg.remote, sock, scan)
        if isinstance(nm, str) and nm:
            scan.append((bare_name(nm), mirror_scan_key(cfg.remote, sock)))
    for name, sock in crossed_mirrors(bridges, rows):
        say(f"MISROUTE {name} {sock}")
        unmirror(bridges.pop(sock).pid)
    far_sids = {}
    for row in rows.values():
        if isinstance(row["entry"].get("name"), str):
            far_sids.setdefault(bare_name(row["entry"]["name"]), set()).add(row["entry"].get("sessionId"))
    for sock in [s for s in bridges if s not in rows]:
        missed = _ABSENT[sock] = _ABSENT.get(sock, 0) + 1
        if (missed < ABSENT_POLLS_BEFORE_UNMIRROR and bridges[sock].poll() is None
                and not replaced_by_live_row(bridges[sock].pid, far_sids, rows)):
            say(f"row for {sock} absent ({missed}/{ABSENT_POLLS_BEFORE_UNMIRROR}); mirror kept")
            continue
        _ABSENT.pop(sock, None)
        unmirror(bridges.pop(sock).pid)
        say(f"unmirror {sock}")
    for sock in [s for s in _ABSENT if s not in bridges]:
        del _ABSENT[sock]


def link_state_path(alias, home=None) -> Path:
    """Link-state record path for far `alias`: <settings home>/unimatrix/link-state/<alias, path-safe>.json."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", alias)
    return (Path(home) if home else delivery_settings_home()) / "unimatrix" / "link-state" / f"{safe}.json"


def read_link_state(path):
    """The recorded state ("up"|"down") at `path`; "up" when absent or unreadable."""
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return "down" if isinstance(d, dict) and d.get("state") == "down" else "up"
    except (OSError, ValueError):
        return "up"


def note_link(prev, ok, alias, reason, say, path):
    """Return the link state after one poll; on a change only, write the record and log one line.

    Record contract (read by coordinator_core/group_em/watch.py): one JSON file per far alias at
    `link_state_path(alias)` holding {"alias", "state": "up"|"down", "since": UTC ISO-8601, "reason"}.
    A failed record write is logged and never raised."""
    state = "up" if ok else "down"
    if state == prev:
        return state
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    say(f"LINK-{state.upper()} {alias}" + (f": {reason}" if reason else ""))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(str(path), {"alias": alias, "state": state, "since": since, "reason": reason or ""})
    except (OSError, ValueError, TypeError) as ex:
        say(f"link-state write failed: {ex}")
    return state


def roster_state_path(alias, home=None) -> Path:
    """Roster-failure record path for far `alias`: <settings home>/unimatrix/roster-state/<alias, path-safe>.json."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", alias)
    return (Path(home) if home else delivery_settings_home()) / "unimatrix" / "roster-state" / f"{safe}.json"


def _read_json_dict(path) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def note_roster_failure(alias, ex, say, path) -> None:
    """Record that `alias`'s last roster fetch failed.

    Record contract (read by the router list/send surfaces and unimatrix-doctor through `read_roster_failures`):
    one JSON file per far alias at `roster_state_path(alias)` holding {"alias", "box" (`box_key`), "verb",
    "rc" (int, null for a non-rc error), "reason", "since" (UTC ISO-8601 of the first failure with this rc and
    reason), "pid" (the writing supervisor)}. Written only when rc, reason or writer changed; a failed write is
    logged and never raised."""
    rc = getattr(ex, "rc", None)
    rc = rc if isinstance(rc, int) and not isinstance(rc, bool) else None
    reason = getattr(ex, "detail", None) if isinstance(ex, RosterRefused) else (str(ex) or type(ex).__name__)
    reason = (reason or "")[:200]
    pid = os.getpid()
    prev = _read_json_dict(path)
    if prev and prev.get("rc") == rc and prev.get("reason") == reason and prev.get("pid") == pid:
        return
    same = bool(prev) and prev.get("rc") == rc and prev.get("reason") == reason
    since = prev.get("since") if same and prev.get("since") else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(str(path), {"alias": alias, "box": box_key(alias), "verb": getattr(ex, "verb", "roster"),
                                      "rc": rc, "reason": reason, "since": since, "pid": pid})
    except (OSError, ValueError, TypeError) as werr:
        say(f"roster-state write failed: {werr}")


def clear_roster_failure(path) -> None:
    """Remove the roster-failure record at `path`; absent or undeletable is not an error."""
    try:
        os.remove(path)
    except OSError:
        pass


def read_roster_failures(home=None) -> list:
    """Every current roster-failure record under `home`'s roster-state dir, ordered by alias.

    Skips an unreadable or malformed record and one whose writer `pid` is recorded and not alive (a killed
    supervisor's record is not a current failure); a record without a pid is kept."""
    out = []
    directory = roster_state_path("x", home).parent
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        rec = _read_json_dict(directory / name)
        if not rec or not isinstance(rec.get("alias"), str) or not isinstance(rec.get("box"), str):
            continue
        pid = rec.get("pid")
        if pid is not None and not pid_alive(pid):
            continue
        out.append(rec)
    return out


LINK_FLIP_POLLS = 2


def link_verdict(run, ok):
    """(run, verdict): `run` is (last probe result, consecutive count). `verdict` is that result once
    LINK_FLIP_POLLS consecutive probes agree, else None, so one dropped SYN never flips the record."""
    last, n = run
    n = n + 1 if ok == last else 1
    return (ok, n), (ok if n >= LINK_FLIP_POLLS else None)


BACKOFF_CAP_SECONDS = 4 * POLL_SECONDS


def backoff_seconds(failures):
    """Sleep after `failures` consecutive failed polls: POLL_SECONDS doubling, capped at BACKOFF_CAP_SECONDS."""
    return min(POLL_SECONDS * 2 ** max(failures - 1, 0), BACKOFF_CAP_SECONDS)


def guarded(say, what, fn, *args, default=None, **kwargs):
    """Call `fn`; a raise is logged and swallowed so no single step ends the supervisor loop."""
    try:
        return fn(*args, **kwargs)
    except Exception as ex:
        say(f"{what} failed: {type(ex).__name__}: {ex}")
        return default


def require_relay_key(cfg) -> None:
    """Raise MissingRelayKeyError when the defaulted relay key is not a file: refused before any startup side effect."""
    if getattr(cfg, "key_defaulted", False) and not Path(cfg.key).is_file():
        raise MissingRelayKeyError(f"missing-relay-key: no unimatrix-zero relay key at {cfg.key}; install it or pass --key")


def supervisor_record(pid, say) -> dict | None:
    """`{pid, procStart}` for the `--supervisor` pid, read once at startup; None when none was named.

    A named pid whose start cannot be read records no procStart, so `supervisor_live` reads it as gone."""
    if pid is None:
        return None
    start = guarded(say, "supervisor start", proc_start, pid, default=None)
    return {"pid": pid, "procStart": start}


def bind_peer_cli(argv, scan=None) -> int:
    """`bind-peer NAME [--reply-from SENDER]`: the verification-target binder entry.

    Prints the box-qualified binding as one JSON line. Exit 0 when NAME binds (and SENDER, when given,
    is that peer); 1 when SENDER is not the bound peer; 2 when NAME denotes zero or several live peers."""
    p = argparse.ArgumentParser(prog="unimatrix-roster.py bind-peer")
    p.add_argument("name")
    p.add_argument("--reply-from", default=None, help="sender of the verifying reply to check against the binding")
    a = p.parse_args(argv)
    try:
        binding = resolve_peer_binding(a.name, scan)
    except PeerBindingError as ex:
        print(json.dumps({"bound": False, "error": str(ex)}))
        return 2
    accepted = a.reply_from is None or reply_from_bound_peer(binding, a.reply_from)
    print(json.dumps({"bound": True, **binding, "reply_accepted": accepted}))
    return 0 if accepted else 1


def main(argv=None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["bind-peer"]:
        raise SystemExit(bind_peer_cli(argv[1:]))
    cfg = parse_args(argv)
    require_relay_key(cfg)
    lock = _core_module("singleton").hold("roster", cfg.remote)
    try:
        _serve(cfg)
    finally:
        lock.close()


def _serve(cfg) -> None:
    skip = set(cfg.skip)
    log = open(cfg.log, "a", encoding="utf-8", buffering=1)

    def say(msg):
        log.write(f"{time.strftime('%H:%M:%SZ', time.gmtime())} {msg}\n")

    if sys.platform != "win32":
        # A stop is never silent: a clean 0 would read as "nothing to mirror" while every mirror drops.
        def stopped(signum, _frame):
            say(f"stopped by signal {signum}; mirrors drop until relaunched")
            sys.exit(128 + signum)
        signal.signal(signal.SIGTERM, stopped)
    export_settings_home()
    stamp_supervisor(cfg.remote, "bridge")
    own_start = guarded(say, "own start", proc_start, os.getpid(), default=None)
    sup = supervisor_record(cfg.supervisor, say)
    bridges, shared = {}, {}
    owner = {"unimatrixRosterPid": os.getpid(), "unimatrixRosterProcStart": own_start}
    link_path = link_state_path(cfg.remote)
    roster_path = roster_state_path(cfg.remote)
    # No record yet: None, so the first poll writes one and the G-EM watch sees a new box's first state.
    link = read_link_state(link_path) if os.path.exists(link_path) else None
    failures, stale, next_fetch, run = 0, False, 0.0, (None, 0)
    try:
        guarded(say, "startup reap", reap_orphaned_mirrors, cfg.remote, say)
        while True:
            if own_start is not None and stop_requested(own_start):
                say("STOPPED-BY-REQUEST")
                clear_stop(os.getpid())
                break
            if sup is not None and not _liveness().supervisor_live(sup):
                say(f"SUPERVISOR-GONE pid {sup['pid']}; exiting")
                _core_module("singleton").log_owner_gone(sup["pid"], "roster")
                clear_stop(os.getpid())
                break
            ok, why = guarded(say, "link probe", link_probe, cfg.remote, cfg.tunnel_remote, None, None, cfg.key,
                              default=(False, "probe error"))
            run, verdict = link_verdict(run, ok)
            if verdict is not None:
                link = guarded(say, "link-state note", note_link, link, verdict, cfg.remote, why, say, link_path,
                               default=link)
            repulling = own_start is not None and repull_pending(os.getpid(), own_start)
            if repulling:
                _DIALS.pop(cfg.remote, None)
            if repulling or _now() >= next_fetch:
                try:
                    fetched = fetch_roster(cfg.remote, cfg.key, cfg.tunnel_remote)
                    rows = far_rows(fetched, cfg.remote, skip, say, keep=bridges.keys() | shared.keys())
                    cfg.far_inventory = far_inventory(fetched)
                except Exception as ex:
                    failures += 1
                    if not stale:
                        say(f"ROSTER-STALE {cfg.remote}: {ex}")
                    stale = True
                    guarded(say, "roster-state note", note_roster_failure, cfg.remote, ex, say, roster_path)
                    next_fetch = _now() + backoff_seconds(failures)
                    retained = {b.pid for b in bridges.values()} if getattr(cfg, "mirror_generation", None) else ()
                    reaped = guarded(say, "reap", reap_orphaned_mirrors, cfg.remote, say, unbacked=True,
                                     bridges=bridges, keep=retained)
                    if reaped:
                        # A reset that reaps a live far session's mirror must not also leave it dark for the
                        # backoff: redial next tick, past the Windows replay cap. Nothing left to reap, so a
                        # link that stays down returns to the normal backoff on the following failure.
                        next_fetch = 0.0
                        _DIALS.pop(cfg.remote, None)
                else:
                    failures, stale, next_fetch = 0, False, 0.0
                    clear_roster_failure(roster_path)
                    reconcile_mirrors(bridges, shared, rows, cfg, owner, say)
                    guarded(say, "reap", reap_orphaned_mirrors, cfg.remote, say, unbacked=True,
                            keep={b.pid for b in bridges.values()})
                    guarded(say, "agy reap", reap_unbacked_agy_faces, say)
            if repulling:
                clear_repull(os.getpid())
            guarded(say, "agy child reap", reap_child_agy_legs, say)
            if own_start is None:
                time.sleep(POLL_SECONDS)
            elif wait_or_stop(POLL_SECONDS, own_start):
                say("STOPPED-BY-REQUEST")
                clear_stop(os.getpid())
                break
    finally:
        clear_roster_failure(roster_path)
        if shared:
            guarded(say, "drop shared routes", _mirror_control, mirror_request({}, cfg, owner, []))
        tree_kill_many([b.pid for b in bridges.values()])


if __name__ == "__main__":
    from _unimatrix.off_switch import is_off as _unimatrix_off
    if _unimatrix_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    main()
