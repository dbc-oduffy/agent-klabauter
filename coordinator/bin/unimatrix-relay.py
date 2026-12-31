#!/usr/bin/env python3
"""Forced command for the unimatrix key on the receiving box: the ONLY thing that key
can run. It moves Claude Code cross-session messages between boxes and nothing else. File put/get
belongs to a separate key and forced command (unimatrix-file-relay.py); this one refuses both.

authorized_keys line (restrict = no pty, no forwarding of any kind; key body elided). The exact
line for a box, with absolute interpreter and relay paths, is printed by `unimatrix-install.py --install`:
  restrict,command="/opt/homebrew/bin/python3 /Users/me/.agent-coordinator-settings/unimatrix/unimatrix-relay.py" ssh-ed25519 <key-body> unimatrix

Modes, read from SSH_ORIGINAL_COMMAND:
  roster            print one JSON line per live local session: its registry entry, so the
                    far box can mirror it and SendMessage it. Never a key: `key` is
                    always empty and `key_name` is only a file name.
  roster --mirrors  also print each mirror row the export skips, entry only and no key (diagnosis).
  send <pid>        read one message line on stdin and deliver it to that live
                    session's socket.
  send-batch <pid>  deliver every stdin line to that session; prints one JSON result
                    line ({"ok": true} or {"ok": false, "error": ...}) per message line.
  send-to <pid> <digest>
                    send-batch, but only when the pid's live endpoint hashes to <digest>
                    (first 16 hex of sha256 of the socket path); else exits `target mismatch`
                    before reading any line.
  send-named <pid> <digest> <name-digest>
                    send-to, and also refuses (`target mismatch`, `ambiguous`) unless the pid's
                    exported name hashes to <name-digest> and no other live local session
                    exports that name; checked before reading any line.
  send-session <pid> <digest> <name-digest> <session-id>
                    send-named, and also refuses (`target mismatch`) unless the pid's entry
                    carries exactly that sessionId; checked before reading any line.
  inbox <name>      register <name> as a session living on this box (entry + key on
                    stdin, two lines), listen on /tmp/cc-socks/unimatrix-<name>.sock, and
                    write each message delivered there to stdout as one line, so the
                    far box can hand it to the real session. Runs until ssh drops
                    (stdin EOF), then removes only the socket it bound. Local-only:
                    ordinary inbox mirrors are never advertised through roster.
  reply-inbox <name>
                    same lifetime and wire format as inbox, but explicitly advertise
                    this temporary transport endpoint to directly connected boxes.
                    Downstream mirrors are never re-exported.
  mirror-stale <name> <backoff|dead> <until-epoch> <box>
                    mark the sending box's mirror of <name> stale until that epoch; the router's
                    agent listing shows it as stale. `inbox <name>` clears the mark.
  source            print this file, so far boxes can vendor the current relay.
  receipts <id> <since>
                    print {"ok": true, "rows": [...]}: this box's delivery receipts (session, sha256
                    digest of the line, at/ts) for the session since that epoch. <id> is any id the
                    roster prints for the session: session id, name, `<name>.<box>` ref, or pid.
                    `send-session` appends one per line it wrote; the message text is never stored.
                    A row for the message is the receiver's proof it was enqueued.
  grant <grantee> <note> <ttl> <repo>
                    read the issuer's signed grant envelope (one JSON line on stdin) and hand
                    it to suite_grant.receive_relayed_grant; prints its JSON reply, exit 0 only
                    when accepted. Argv must restate the envelope or the grant is refused; refused
                    `no_peer` without the forced command's `--peer`.
  revoke <box>:<session>
                    read the issuer's signed suite-grant-revoke envelope (one JSON line on stdin) and
                    hand it to relayed_grant_peer.receive_relayed_revoke; exit 0 only when revoked; refused
                    `no_peer` without `--peer`.
  keypin <box_id>   read {"box_id", "key_b64"} (one JSON line on stdin) and pin that key through
                    relayed_grant_peer.receive_key_pin; refused `no_peer` without the forced command's
                    `--peer`, `issuer_not_peer` unless box_id is that peer or an opaque id accepted for it (below).
  roll-call-reply   read one roll-call reply (a JSON object on stdin) and hand it to the engine's
                    groupem.roll_call_reply with `forwarded_by` set to the forced command's `--peer`
                    (any `forwarded_by` or `origin_box` in the payload is dropped); refused `no_peer`
                    without `--peer`, `bad_payload` for a non-object; prints the reply, exit 0 only when ok.
  freshness         print {"ok": true, "box_id", "result"}: this box's klabauter clone freshness from the
                    engine (fetching, and advancing the clone when the engine's freshness pass does);
                    {"ok": false, "reason"} and exit 1 when the engine cannot run.
  grant, revoke and keypin accept an issuer box that is the pinned member's name, or the opaque
  `issuer_box_id` (`box-<hex>`) the signed membership row binds in its `box_id` to the member the
  pinned key belongs to. An opaque id no row binds is accepted for a `--peer` that is itself a member's name and
  whose row binds no id: the login already proves that member. Any other issuer is refused `issuer_not_peer`.
  membership get    print the held signed membership snapshot (canonical JSON line, then its
                    base64 signature line); exit 1 when none is held.
  membership put    read the snapshot line and base64 signature line (and an optional signer
                    pin line, honoured only by a receiver holding no pin, and only when the
                    snapshot verifies against it) on stdin, verify against
                    the pinned signer key and the held epoch, adopt, and reconcile the
                    relay-managed authorized_keys lines (from= and --peer pins generated);
                    prints a JSON reply, exit 0 only when adopted. The relay never signs.

Wire facts this relies on (Claude Code 2.1.3xx, peerProtocol 1): a message is one
JSON line per connection, sender writes and closes, receiver sends nothing back.
A receiver only accepts a socket listed in ~/.claude/sessions with a key file.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import select
import shlex
import signal
import socket
import stat
import subprocess
import sys
from datetime import datetime, timezone
import functools
from collections import Counter
from pathlib import Path

SESS = "~/.claude/sessions"
SOCKS = os.environ.get("UNIMATRIX_LOOPBACK_SOCKS") or "/tmp/cc-socks"  # override: tests only, never a live dir
INBOX_NAME_RE = re.compile(r"[A-Za-z0-9_-](?:[A-Za-z0-9_.-]{0,62}[A-Za-z0-9_-])?")


DIGEST_RE = re.compile(r"[0-9a-f]{16}")
GRANTEE_TOKEN_RE = re.compile(r"[A-Za-z0-9._:@-]{1,260}")
SESSION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")


def socket_digest(path):
    """First 16 hex chars of the sha256 of a session endpoint path: the identity `send-to` verifies."""
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]


def name_digest(name):
    """First 16 hex chars of the sha256 of a session name: the identity `send-named` verifies."""
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]


def valid_inbox_name(name):
    """1-64 ASCII routing characters, no edge dots or consecutive dots/path traversal."""
    return isinstance(name, str) and ".." not in name and INBOX_NAME_RE.fullmatch(name) is not None
# Remote-supplied registry fields a mirror entry passes through; pid, socket path and
# procStart are set locally so the far box cannot point a mirror at a local socket.
MIRROR_FIELDS = {"cwd", "entrypoint", "kind", "nameSince", "nameSource", "peerFeatures",
                 "peerProtocol", "sessionId", "startedAt", "status", "statusUpdatedAt",
                 "updatedAt", "version"}


STALE_STATES = ("backoff", "dead")
STALE_SUFFIX = ".stale.json"


def stale_marker_path(name):
    return f"{SOCKS}/unimatrix-{name}{STALE_SUFFIX}"


def mark_stale(name, state, until, box):
    """Record that the sending box's mirror of `name` is down until epoch `until`.

    The far router's agent listing reads this marker, so a sender here sees the name as stale
    instead of not at all. `inbox` clears it when the mirror registers again. The marker is filed under
    the registered name but lists under the sender-box label the live mirror row carries."""
    os.makedirs(SOCKS, mode=0o700, exist_ok=True)
    path = stale_marker_path(name)
    tmp = f"{path}.tmp{os.getpid()}"
    label = client_box(client_address())[1]
    shown = f"{name.partition('.')[0]}.{label}" if label else name
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"name": shown, "state": state, "until": until, "box": box}, fh)
    os.replace(tmp, path)
    return {"ok": True}


# Every verb parse_mode accepts; a sender probes this list instead of guessing a far mirror's version.
CAPABILITIES = ["send-mux-v1", "roster", "source", "specs", "capabilities", "send", "send-batch", "send-to", "send-named",
                "send-session", "receipts", "inbox-mux", "inbox", "reply-inbox", "mirror-stale",
                "membership", "grant", "revoke", "keypin", "roster-mirrors", "freshness", "reap-scratch", "inbox-pipe",
                "admission-spool", "roll-call-reply"]


def parse_mode(original_command) -> "tuple | None":
    """Map an SSH_ORIGINAL_COMMAND string to (mode, arg) or None when it is not allowed."""
    cmd = (original_command or "").split()
    if cmd == ["send-mux-v1"]:
        return "send-mux-v1", None
    if cmd == ["capabilities"]:
        return "capabilities", None
    if cmd == ["roster"]:
        return "roster", None
    if cmd == ["roster", "--mirrors"]:
        return "roster", "mirrors"
    if cmd == ["source"]:
        return "source", None
    if cmd == ["specs"]:
        return "specs", None
    if cmd == ["freshness"]:
        return "freshness", None
    if cmd == ["reap-scratch"]:
        return "reap-scratch", None
    if cmd == ["roll-call-reply"]:
        return "roll-call-reply", None
    if len(cmd) == 2 and cmd[0] == "admission-spool" and cmd[1].isascii() and cmd[1].isdigit():
        return "admission-spool", int(cmd[1])
    if len(cmd) == 2 and cmd[0] == "send" and cmd[1].isdigit():
        return "send", int(cmd[1])
    if len(cmd) == 2 and cmd[0] == "send-batch" and cmd[1].isdigit():
        return "send-batch", int(cmd[1])
    if len(cmd) == 3 and cmd[0] == "send-to" and cmd[1].isdigit() and DIGEST_RE.fullmatch(cmd[2]):
        return "send-to", (int(cmd[1]), cmd[2])
    if (len(cmd) == 4 and cmd[0] == "send-named" and cmd[1].isdigit()
            and DIGEST_RE.fullmatch(cmd[2]) and DIGEST_RE.fullmatch(cmd[3])):
        return "send-named", (int(cmd[1]), cmd[2], cmd[3])
    if (len(cmd) == 5 and cmd[0] == "send-session" and cmd[1].isdigit()
            and DIGEST_RE.fullmatch(cmd[2]) and DIGEST_RE.fullmatch(cmd[3])
            and SESSION_ID_RE.fullmatch(cmd[4])):
        return "send-session", (int(cmd[1]), cmd[2], cmd[3], cmd[4])
    if (len(cmd) == 3 and cmd[0] == "receipts" and SESSION_ID_RE.fullmatch(cmd[1])
            and RECEIPT_SINCE_RE.fullmatch(cmd[2])):
        return "receipts", (cmd[1], float(cmd[2]))
    if cmd == ["inbox-mux"]:
        return "inbox-mux", None
    if (len(cmd) == 2 and cmd[0] in ("inbox", "reply-inbox") and valid_inbox_name(cmd[1])
            and original_command == f"{cmd[0]} {cmd[1]}"):
        return cmd[0], cmd[1]
    if (len(cmd) == 5 and cmd[0] == "mirror-stale" and valid_inbox_name(cmd[1]) and cmd[2] in STALE_STATES
            and cmd[3].isdigit() and valid_inbox_name(cmd[4])):
        return "mirror-stale", (cmd[1], cmd[2], int(cmd[3]), cmd[4])
    if cmd == ["membership", "get"] or cmd == ["membership", "put"]:
        return "membership", cmd[1]
    if cmd and cmd[0] == "grant":
        return grant_args(original_command)
    if len(cmd) == 2 and cmd[0] == "revoke" and GRANTEE_TOKEN_RE.fullmatch(cmd[1]):
        return "revoke", {"grantee": cmd[1]}
    if len(cmd) == 2 and cmd[0] == "keypin" and valid_inbox_name(cmd[1]):
        return "keypin", {"box_id": cmd[1]}
    return None


def grant_args(original_command):
    """`grant <grantee> <note> <ttl> <repo>` (shell-quoted note; repo `-` = none) -> ("grant", dict) or None."""
    try:
        parts = shlex.split(original_command)
    except ValueError:
        return None
    if len(parts) != 5 or not parts[3].isdigit() or int(parts[3]) <= 0:
        return None
    _, grantee, note, ttl, repo = parts
    if not grantee or not note or not repo:
        return None
    return "grant", {"grantee": grantee, "note": note, "ttl": int(ttl),
                     "repo": None if repo == "-" else repo}


# Prefix-only containment: the registry entry is a local file owned by the harness.
PIPE_PREFIX = "\\\\.\\pipe\\"
TARGET_MISMATCH = "target mismatch"  # the bridge unmirrors a row on this refusal prefix


def endpoint_kind(platform=None):
    """Local-session endpoint family: named pipe on win32, unix socket on darwin/linux."""
    return "pipe" if (platform or sys.platform) == "win32" else "socket"


def alive(pid):
    if sys.platform == "win32":
        # os.kill(pid, 0) terminates the process on Windows; probe with OpenProcess instead.
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
        return bool(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _core_module(subname):
    bin_dir = os.path.dirname(os.path.abspath(__file__))
    if "_unimatrix" not in sys.modules and os.path.isdir(os.path.join(bin_dir, "_unimatrix")):
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
    import importlib
    return importlib.import_module(f"_unimatrix.{subname}")


def _liveness():
    """The spawn-free liveness module, loaded via _unimatrix.proc."""
    return _core_module("proc")


def mirror_orphaned(d):
    """True for a roster-made mirror (it carries the far-socket field) whose recorded roster
    supervisor is not live; an entry that records no supervisor counts as orphaned."""
    if not isinstance(d, dict) or not d.get("macSocketPath"):
        return False
    return not _liveness().supervisor_live(
        {"pid": d.get("unimatrixRosterPid"), "procStart": d.get("unimatrixRosterProcStart")})


def _default_settings_home(env=None) -> Path:
    """The settings home, by two rules.

    `env` set: use it, except that the legacy home path becomes the new home once the new home exists.
    `env` unset: use the legacy home only while the new home does not exist, else the new home."""
    base = Path.home()
    new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
    if env:
        stale = new.exists() and os.path.normcase(os.path.normpath(env)) == os.path.normcase(os.path.normpath(str(legacy)))
        return new if stale else Path(env)
    return legacy if legacy.exists() and not new.exists() else new


def _peers_file() -> Path:
    return _default_settings_home(os.environ.get("COORDINATOR_SETTINGS_HOME")) / "unimatrix" / "peers.json"


def codex_holder_dead(d, holders):
    """True for a Codex face entry whose peers-file row records a holder that is dead or reused.

    `holders` is a one-slot cache of {target: peer row}. No recorded holder is unknown, not dead."""
    target = d.get("target")
    if d.get("vendor") != "codex" or d.get("unimatrixMirror") or not isinstance(target, str):
        return False
    if not holders:
        holders.append({str(r.get("target")): r for r in _liveness()._peer_rows(_peers_file())
                        if r.get("vendor") == "codex"})
    row = holders[0].get(target)
    return row is not None and _liveness().codex_holder_live(row) is False


def entries():
    holders = []
    base = os.path.expanduser(SESS)
    try:
        files = os.listdir(base)
    except FileNotFoundError:
        return
    keys_by_pid = {}
    for f in files:
        if f.endswith(".key"):
            keys_by_pid.setdefault(f.partition(".")[0], []).append(f)
    for f in files:
        m = re.fullmatch(r"(\d+)(?:\.([0-9a-f]{16}))?\.json", f)
        if not m:
            continue
        pid = int(m.group(1))
        tag = m.group(2)
        try:
            with open(os.path.join(base, f), encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict) or d.get("pid") != pid or not _liveness().entry_live(d) or mirror_orphaned(d):
            continue
        if codex_holder_dead(d, holders):
            continue
        if _liveness().claude_worker(d):
            continue
        if tag is not None:
            # Multiple registrations under one pid still require the exact endpoint's key.
            sock = d.get("messagingSocketPath")
            if not isinstance(sock, str):
                continue
            key = (load_roster().key_name(pid, sock) if d.get("unimatrixSharedMirror") or d.get("unimatrixRouterPid")
                   else key_file_name(pid, sock))
            expected = socket_digest(sock) if key and d.get("unimatrixSharedMirror") else name_digest(
                str(d.get(MIRROR_NAME_FIELD) or d.get("name")))
            if tag != expected or not os.path.isfile(os.path.join(base, key)):
                continue
            yield pid, d, key
            continue
        keys = keys_by_pid.get(str(pid), [])
        if len(keys) != 1:
            continue
        yield pid, d, keys[0]


def _engine_roots():
    """Candidate engine roots: env locators first, then the checkout this copy sits in."""
    for var in ("COORDINATOR_ENGINE_SOURCE_ROOT", "COORDINATOR_ENGINE_ROOT"):
        if os.environ.get(var):
            yield Path(os.environ[var])
    yield Path(__file__).resolve().parents[2]


def _read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None


def _head_sha(root):
    """Checkout HEAD sha read from .git files (no git spawn); None when unresolvable."""
    git = Path(root) / ".git"
    if git.is_file():
        ptr = _read_text(git) or ""
        if not ptr.startswith("gitdir:"):
            return None
        git = (Path(root) / ptr[7:].strip()).resolve()
    head = _read_text(git / "HEAD")
    if not head:
        return None
    if not head.startswith("ref:"):
        return head
    ref = head[4:].strip()
    sha = _read_text(git / ref)
    if sha:
        return sha
    packed = _read_text(git / "packed-refs") or ""
    for ln in packed.splitlines():
        parts = ln.split()
        if len(parts) == 2 and parts[1] == ref:
            return parts[0]
    return None


def engine_fields():
    """engine_sha (published `_engine_stamp`), engine_checkout_sha and, when a surfaced record
    exists, engine_freshness. Standalone: reads files only, no coordinator_core import."""
    sha = checkout = None
    for root in _engine_roots():
        if sha is None:
            sha = _read_text(root / "coordinator_core" / "_engine_stamp")
        if checkout is None:
            checkout = _head_sha(root)
    out = {"engine_sha": sha, "engine_checkout_sha": checkout}
    home = _default_settings_home(os.environ.get("COORDINATOR_SETTINGS_HOME"))
    try:
        rec = json.loads((home / "coordinator" / "klabauter-freshness.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rec = None
    if isinstance(rec, dict) and rec:
        out["engine_freshness"] = rec
    return out


def _load_sibling(filename, modname):
    import importlib.util
    spec = importlib.util.spec_from_file_location(modname, Path(__file__).resolve().parent / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_CONTRACT = []


def local_box():
    """This box's id via the peer contract's one normaliser, loaded once."""
    if not _CONTRACT:
        _CONTRACT.append(_load_sibling("unimatrix-peer-contract.py", "unimatrix_relay_peer_contract"))
    return _CONTRACT[0].local_box()


def _console_python():
    """A real console CPython for a child argv; OSError when none resolves."""
    found = _load_sibling("lib/python_interp.py", "unimatrix_relay_python_interp").resolve_console_python()
    if not found:
        raise FileNotFoundError("no console Python interpreter resolvable")
    return found


def codex_export_refused(d, cache):
    """True for a local Codex face whose thread is not an independently sendable root (state DB)
    or has no addressable rollout (absent, or a sub-agent's session_meta): far boxes must not
    list what a send to it would fail on. `cache` holds the scan's modules, metadata and rollout index."""
    target = d.get("target")
    if d.get("vendor") != "codex" or d.get("unimatrixMirror"):
        return False
    if not isinstance(target, str) or not target.strip():
        return True
    if not cache:
        router = _load_sibling("unimatrix-peer-router.py", "unimatrix_peer_router")
        codex = _load_sibling("unimatrix-peer-codex.py", "unimatrix_peer_codex")
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        cache.update(router=router, codex=codex, home=home,
                     metadata=router.codex_thread_metadata(home), index=codex.rollout_index(home))
    if not cache["router"].codex_is_sendable_root(cache["metadata"].get(target, {})):
        return True
    return not cache["codex"].thread_addressable(target, cache["home"], cache["index"])


def relay_sha():
    """First 12 hex of the sha256 of this script with CRLF folded to LF (so a Windows checkout and a
    macOS one of the same revision agree); None when the file is unreadable. `unimatrix doctor` compares it across boxes."""
    try:
        return hashlib.sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:12]
    except OSError:
        return None


_SEAT_FACE_FIELDS = ("name", "sessionId", "pid", "messagingSocketPath", "unimatrixRouterPid", "unimatrixRouterStart")


def _codex_seat_proof(session_id) -> dict:
    """The router's registration record for the one face it owns for the native Codex `session_id`, or {} when no router proves it."""
    try:
        result = _router_request({"op": "codex-seat-face", "session_id": session_id}, 0.15)
    except (OSError, ValueError, ImportError):
        return {}
    face = result.get("face") if isinstance(result, dict) and result.get("ok") is True else None
    return face if isinstance(face, dict) and all(face.get(key) for key in _SEAT_FACE_FIELDS) else {}


def _attest_rows(exported_rows, inbox_ids, daemon_ids=frozenset()) -> None:
    """Set `unimatrixSenderRole` on every exported row from the engine's box holder, read once and only
    when a non-inbox row exists. A reply-inbox row is "none": its sessionId came from the pushing client.
    An unreadable holder is "unknown". Codex rows need a router-owned face or daemon roster proof.
    Any existing role on a row is overwritten."""
    if not exported_rows:
        return
    module = _core_module("sender_role")
    holder, read, proof = None, False, None
    for exported in exported_rows:
        if id(exported) in inbox_ids:
            role = "none"
        else:
            if not read:
                read = True
                try:
                    from coordinator_core.group_em import nomination
                    holder = nomination.box_holder() or {}
                except Exception:  # noqa: BLE001 - an unreadable holder is "could not verify", not "no role"
                    holder = None
            if holder is None:
                role = "unknown"
            elif exported.get("vendor") != "codex" or id(exported) in daemon_ids:
                role = module.attest(exported.get("sessionId"), holder)["role"]
            else:
                role = "none"
                sid = holder.get("session_id") if isinstance(holder, dict) and holder.get("live") is True else None
                if isinstance(sid, str) and sid and exported.get("target") == sid and exported.get("unimatrixRouterPid"):
                    if proof is None:
                        proof = _codex_seat_proof(sid)
                    if proof and all(exported.get(key) == proof[key] for key in _SEAT_FACE_FIELDS):
                        role = module.attest(sid, holder)["role"]
        exported[module.ROLE_FIELD] = role


def _minted_memo() -> dict:
    """The router's sessionId -> derived-name memo; {} when the settings home or memo is unreadable."""
    try:
        protocol = _core_module("protocol")
        return protocol.read_minted_memo(protocol.router_state_dir())
    except Exception:
        return {}


def _with_minted_name(exported, memo):
    """`exported` with a non-derived Claude name replaced by its minted roster name, the name `roster` publishes.

    invariant: `roster` and `_exported_name` share this, so a far send's name digest matches the entry it addresses."""
    if exported.get("nameSource") in (None, "derived"):
        return exported
    minted = _core_module("protocol").minted_name(exported, memo if memo is not None else _minted_memo())
    return {**exported, "name": minted, "nameSource": "derived"} if minted and minted != exported.get("name") else exported


def relayed_from_third_box(d) -> bool:
    """True for a reply-inbox row whose recorded origin box is neither the polling peer nor this box.

    contract: a row with no recorded origin (`unimatrixBox`) or a roster poll with no `--peer` proves
    nothing and stays exported."""
    origin, peer = d.get("unimatrixBox"), _PEER.get("box")
    if not isinstance(origin, str) or not origin or not peer:
        return False

    def ident(box) -> str:
        try:
            return _core_module("protocol").box_id(box)
        except Exception:  # noqa: BLE001 - the forced command can run with no engine
            return fold_box_id(box)

    return ident(origin) not in (ident(peer), ident(local_box()))


def roster(mirrors=False) -> None:
    """Print one JSON row per exportable local session. `mirrors` (read-only diagnosis) also lists the
    mirror rows, unmodified, that the export skips."""
    fields = {**engine_fields(), "relay_sha": relay_sha(), "capabilities": CAPABILITIES}
    helpers = load_roster()
    codex_cache = {}
    rows = []
    inbox_rows = set()
    memo = None
    for pid, d, key in entries():
        reply_inbox = d.get("unimatrixMirror") is True and d.get("unimatrixReplyInbox") is True
        if mirrors and d.get("unimatrixMirror") and not reply_inbox:
            print(json.dumps({"entry": d, "key_name": key, **fields}))  # no key body: diagnosis only
            continue
        if d.get("macSocketPath") or (d.get("unimatrixMirror") and not reply_inbox):
            continue  # never re-export a far session we are only mirroring, whichever OS made the entry
        if reply_inbox and relayed_from_third_box(d):
            continue
        if codex_export_refused(d, codex_cache):
            continue
        exported = {**d, **helpers.session_identity(d)}
        if not reply_inbox:
            memo = _minted_memo() if memo is None and exported.get("nameSource") not in (None, "derived") else memo
            exported = _with_minted_name(exported, memo)
        if reply_inbox:
            # Advertise the hosted endpoint, not a remotely supplied mirror. Leaving
            # mirror markers would suppress its downstream mirror on the next poll.
            for field in ("unimatrixMirror", "unimatrixRemoteSocket", "unimatrixClient"):
                exported.pop(field, None)
            exported.update(vendor="transport", box=local_box())
            inbox_rows.add(id(exported))
        # `key` stays as an empty string for one release so an old receiver indexing row["key"] mints a
        # local token instead of KeyError-ing; a key body never leaves this box.
        rows.append((pid, exported, {"entry": exported, "key_name": key, "key": "", **fields}))
    daemon_rows = _daemon_entries([e for _, e, _ in rows])
    for entry in daemon_rows:
        rows.append((entry["pid"], entry, {"entry": entry, "key_name": "", "key": "", **fields}))
    _attest_rows([exported for _, exported, _ in rows], inbox_rows, {id(entry) for entry in daemon_rows})
    holders = {}
    for pid, exported, _ in rows:
        if exported.get("messagingSocketPath") is not None:
            holders.setdefault(exported["messagingSocketPath"], []).append(pid)
    for sock_path, pids in holders.items():
        if len(pids) > 1:
            print(f"ambiguous socket {sock_path}: pids {','.join(map(str, pids))}", file=sys.stderr)
    for _, exported, line in rows:
        if len(holders.get(exported.get("messagingSocketPath"), ())) <= 1:
            print(json.dumps(line))


DOOR_LABEL_ENV = "UNIMATRIX_DOOR_LABEL"  # set by the HTTPS door: `<token name>-<vm>` of the cloud session it serves
CLOUD_FIELD = "unimatrixCloud"  # the label of the cloud session a mirror stands for; set here, never from its payload
MIRROR_NAME_FIELD = "unimatrixMirrorName"  # the unlabelled name a pushed mirror was registered under
_BOX_FIELDS = ("unimatrixClient", "unimatrixRemote", "unimatrixBox", "box")


def _row_names_a_box(d):
    return any(d.get(f) for f in _BOX_FIELDS)


def _row_is_from(d, client):
    """Does this roster row's far box identify the ssh client the frame came from?

    A pure string compare of the client address: the row's recorded client, else the IP the roster
    mirror recorded for the far box (`unimatrixRemoteIp`), else a remote that is itself that address.
    No name resolution happens here.
    """
    if d.get("unimatrixClient"):
        return d["unimatrixClient"] == client
    remote = str(d.get("unimatrixRemote") or "")
    return client in (d.get("unimatrixRemoteIp"), remote.rpartition("@")[2])


def door_sender(frame, address, label):
    """The line of a cloud session's message with what the HTTPS door cannot put in, since it keeps the sender's bytes.

    `address` reaches the sender's own mirror; without one the address reaches nobody, because the one given can be
    the socket of a session on this box. A message that names no box (Claude's own) gets the sender's."""
    given = frame.get("from")
    if given is not None:
        frame["from"] = address or f"uds:/nowhere/{label}"
    msg = frame.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
        head, end, rest = msg["content"].partition(">")
        if given is not None:
            head = head.replace(f' from="{given}"', f' from="{frame["from"]}"', 1)
        if "from-box" not in dict(re.findall(r' ([a-z-]+)="([^"]*)"', head)):  # a title can hold the word
            head = re.sub(r' from-name="([^"]*)"',
                          lambda m: f' from-name="{m[1].removesuffix("." + label).replace(".", "-")}.{label}"', head, count=1)
            head += f' from-box="{label}"'
        # The receiver's own harness speaks in these tags.
        rest = re.sub(r"<(?=\s*/?\s*(?:system-reminder|task-notification)(?![\w-]))", "&lt;", rest, flags=re.I)
        msg["content"] = head + end + rest
    return json.dumps(frame).encode() + b"\n"


def local_reply_address(line):
    """Swap a far sender's `from` for the local mirror socket that reaches it.

    Relay-inbox mirrors match by unimatrixRemoteSocket; with none, a roster mirror matches by
    macSocketPath and the sending box (the client address against the row's box fields). Anything
    but exactly one candidate leaves the frame unchanged.

    A notify_when_idle frame names its sender's reply address in `from`; the receiver drops
    any address outside its own namespace. A message frame also repeats it as a `from="..."`
    attribute in its content, which is the address the receiving agent replies to.
    """
    try:
        frame = json.loads(line)
    except ValueError:
        return line
    label = os.environ.get(DOOR_LABEL_ENV)
    if label and client_address() == label and isinstance(frame, dict) and not isinstance(frame.get("from"), str):
        return door_sender(frame, None, label)
    if not isinstance(frame, dict) or not isinstance(frame.get("from"), str):
        return line
    addr = frame["from"]
    scheme = "uds:" if addr.startswith("uds:") else ""
    candidates = [d for _, d, _ in entries()
                  if d.get("unimatrixMirror") and d.get("unimatrixRemoteSocket") == addr[len(scheme):]]
    client = client_address()
    if client:
        qualified = [d for d in candidates if d.get("unimatrixClient") == client]
        candidates = qualified or [d for d in candidates if not d.get("unimatrixClient")]
    if not candidates:
        # A roster mirror holds the far socket in macSocketPath; its messagingSocketPath is key-vouched locally.
        # Another far box can hold the same socket path: a row naming its box (unimatrixRemote / unimatrixBox,
        # as roster mirrors carry) or client address matches only the sending client; a row naming none is the
        # legacy fallback.
        by_socket = [d for _, d, _ in entries()
                     if d.get("macSocketPath") == addr[len(scheme):] and d.get("messagingSocketPath")]
        candidates = [d for d in by_socket if client and _row_is_from(d, client)] \
            or [d for d in by_socket if not _row_names_a_box(d)]
    if not candidates and client:
        # The sender has no mirror here (its socket is another box's local pipe): hand the receiver
        # the sending box's reply-inbox endpoint, the one address that routes back to that box.
        candidates = [d for _, d, _ in entries()
                      if d.get("unimatrixReplyInbox") is True and d.get("unimatrixMirror")
                      and d.get("messagingSocketPath") and d.get("unimatrixClient") == client]
    if len(candidates) > 1:
        shared = [d for d in candidates if d.get("unimatrixSharedMirror")]
        identity = ("unimatrixRemote", "macSocketPath", "farPid", "sessionId")
        if len(shared) == 1 and all(all(d.get(field) == shared[0].get(field) for field in identity)
                                    for d in candidates):
            candidates = shared
    if label and client == label:
        own = [d["messagingSocketPath"] for d in candidates if d.get("unimatrixClient") == client]
        return door_sender(frame, scheme + own[0] if len(own) == 1 else None, client)
    if len(candidates) == 1:
        d = candidates[0]
        frame["from"] = scheme + d["messagingSocketPath"]
        msg = frame.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            msg["content"] = msg["content"].replace(
                f'from="{addr}"', f'from="{frame["from"]}"', 1)
        return json.dumps(frame).encode() + b"\n"

    return line


_ROSTER = []  # [(path, st_mtime_ns, st_size), module]


def load_roster():
    """The sibling registry/auth helpers, imported only for local delivery; loaded once per version of the file,
    since `entries` asks per row and an inbox-mux scans the rows per offered name."""
    import importlib.util
    path = Path(__file__).resolve().parent / "unimatrix-roster.py"
    st = os.stat(path)
    stamp = (str(path), st.st_mtime_ns, st.st_size)
    if _ROSTER and _ROSTER[0] == stamp:
        return _ROSTER[1]
    spec = importlib.util.spec_from_file_location("unimatrix_roster", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.settings_home = settings_home  # an sshd forced command carries no env: this copy defaults, ordinary roster callers still refuse
    _ROSTER[:] = [stamp, mod]
    return mod


def _exported_name(d):
    """The name a sender addresses `d` by; a pushed mirror keeps its registered (unlabelled) name."""
    return d.get(MIRROR_NAME_FIELD) or _with_minted_name({**d, **load_roster().session_identity(d)}, None).get("name")


def shown_ref(name):
    """The `<bare>.<own box label>` address a far box shows for local session `name`; None for a non-name."""
    label = _own_box()
    return f"{name.partition('.')[0]}.{label}" if isinstance(name, str) and name and label else None


def _name_matches(name, digest):
    """True when `digest` is the name digest of `name` or of its shown `<bare>.<own box label>` address."""
    if not isinstance(name, str):
        return name_digest("") == digest
    return digest in (name_digest(name), name_digest(shown_ref(name) or name))


@functools.lru_cache(maxsize=1)
def _peer_router():
    return _load_sibling("unimatrix-peer-router.py", "unimatrix_relay_peer_router")


def _router_request(request, timeout):
    router = _peer_router()
    ctl = router.endpoint_path(router.ROUTER_ENDPOINT_SEED)
    return router.request_line(ctl, request, timeout)


def _daemon_endpoint(sid):
    return f"unimatrix-codex://{sid}"


def _daemon_entries(physical):
    if not _PEER.get("box"):
        return []
    try:
        answer = _router_request({"op": "daemon-roster"}, 2)
    except (OSError, ValueError, ImportError):
        return []
    if not isinstance(answer, dict) or answer.get("ok") is not True:
        return []
    pid, peers = answer.get("pid"), answer.get("peers")
    if type(pid) is not int or pid <= 0 or not isinstance(peers, list):
        return []
    names = {r.get("name") for r in physical if isinstance(r.get("name"), str)}
    targets = {r[k] for r in physical for k in ("target", "sessionId") if isinstance(r.get(k), str)}
    rows = []
    seen_names, seen_targets = set(), set()
    box = local_box()
    for peer in peers:
        if not isinstance(peer, dict) or peer.get("vendor") != "codex" or peer.get("box") != box:
            continue
        name, sid = peer.get("name"), peer.get("target")
        if not valid_inbox_name(name) or not _core_module("protocol").canonical_session_uuid(sid):
            continue
        if name in seen_names:
            names.add(name)
        if sid in seen_targets:
            targets.add(sid)
        seen_names.add(name)
        seen_targets.add(sid)
        row = {"vendor": "codex", "name": name, "target": sid, "box": box, "pid": pid, "sessionId": sid,
               "messagingSocketPath": _daemon_endpoint(sid), "codexHolder": "live", "canReceive": True}
        if peer.get("dormant") is True:
            row.update(codexHolder="unknown", canReceive=False, receiveReason="session_gone")
        rows.append(row)
    return [r for r in rows if r["name"] not in names and r["target"] not in targets]


def _router_resolve(name):
    """The peer router's `resolve` answer for the session `name`; None when no router answers on this box."""
    try:
        answer = _router_request({"op": "resolve", "name": name}, 2)
    except Exception:  # no router, an older router without the op, or an unreadable answer: local checks stand
        return None
    if not isinstance(answer, dict) or "ok" not in answer or answer.get("error") == "unknown op":
        return None
    return answer


def session_sock_dirs():
    """Realpaths of the directories a live session's messaging socket may sit in.

    Claude Code binds under $XDG_RUNTIME_DIR/cc-socks on Linux; a relay spawned by sshd may carry no
    XDG_RUNTIME_DIR, so /run/user/<uid>/cc-socks is accepted too. The inbox listener binds under SOCKS and
    the mirror entry advertises that path, so the listener needs no change."""
    dirs = {os.path.realpath(SOCKS)}
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        dirs.add(os.path.realpath(os.path.join(xdg, "cc-socks")))
    if hasattr(os, "getuid"):
        dirs.add(os.path.realpath(f"/run/user/{os.getuid()}/cc-socks"))
    return dirs


def _live_holder(name_digest_, session_id) -> "tuple[int | None, int]":
    """`(pid, 0)` for the live non-mirror session now holding `session_id`, else the unique one answering to the name digest.

    `(None, n)` when n > 1 sessions answer to the name (ambiguous), `(None, 0)` when none does (name gone)."""
    live = [(p, d) for p, d, _ in entries() if not (d.get("macSocketPath") or d.get("unimatrixMirror"))]
    by_session = {p for p, d in live if d.get("sessionId") == session_id}
    if len(by_session) == 1:
        return by_session.pop(), 0
    by_name = {p for p, d in live if _name_matches(_exported_name(d), name_digest_)}
    return (by_name.pop(), 0) if len(by_name) == 1 else (None, len(by_name))


def _session_path(pid, expected_digest=None, expected_name_digest=None, expected_session_id=None) -> str:
    """The live session's messaging endpoint for `pid`; exits when it is absent or not a session endpoint.

    With `expected_digest`, the endpoint must hash to it: a pid that now holds another session
    exits `target mismatch` before any message is read. With `expected_session_id`, the entry's
    sessionId must equal it (an absent sessionId is a mismatch). With `expected_name_digest`, the exported
    name must hash to it (else `target mismatch`) and no other live non-mirror session may
    export that name (else `ambiguous`).

    With both `expected_session_id` and `expected_name_digest` (`send-session`), a pid that holds no entry of the
    addressed session is re-resolved to the live session now holding that sessionId (a rename keeps it), else
    the unique live session answering to the name; neither exits `name gone: <name-digest>`. A sessionId
    match under another name is refused (`target mismatch`) while another live session holds the addressed name.
    """
    def refuse(message):
        record_delivery({"ok": False, "pid": pid, "session": expected_session_id, "error": message})
        sys.exit(message)

    held = [d for p, d, _ in entries() if p == pid]
    moved = False
    if expected_session_id is not None and expected_name_digest is not None:
        if held and not any(d.get("sessionId") == expected_session_id for d in held):
            holder, found = _live_holder(expected_name_digest, expected_session_id)
            if holder is None:
                refuse(f"ambiguous: {found} live sessions answer to the addressed name" if found
                       else f"name gone: {expected_name_digest}")
            pid, moved = holder, True
            held = [d for p, d, _ in entries() if p == pid]
    if len(held) > 1:  # an inbox-mux process owns many names under one pid: the addressed identity picks the entry
        if expected_session_id is not None:  # the session is the identity; a name or socket may be shared or stale
            by_session = [d for d in held if d.get("sessionId") == expected_session_id]
            if not by_session:
                found = ",".join(str(d.get("sessionId")) for d in held)
                refuse(f"{TARGET_MISMATCH}: pid {pid} holds sessions {found}, not addressed session {expected_session_id}")
            held = by_session
    if len(held) > 1:
        if expected_digest is not None:
            held = [d for d in held if socket_digest(str(d.get("messagingSocketPath"))) == expected_digest]
        if expected_name_digest is not None:
            held = [d for d in held if _name_matches(_exported_name(d), expected_name_digest)]
        if len(held) != 1:
            refuse(f"{TARGET_MISMATCH}: pid {pid} holds several sessions, none uniquely the addressed one")
    target = held[0] if held else None
    if not target:
        refuse(f"no live session with pid {pid}")
    path = target["messagingSocketPath"]
    if expected_digest is not None and not moved and socket_digest(path) != expected_digest:
        refuse(f"{TARGET_MISMATCH}: pid {pid} holds {target.get('name')}")
    if expected_session_id is not None and not moved and target.get("sessionId") != expected_session_id:
        found = target.get("sessionId")
        refuse(f"{TARGET_MISMATCH}: pid {pid} holds session {found} ({target.get('name')}), "
               f"not addressed session {expected_session_id}")
    if expected_name_digest is not None:
        name = _exported_name(target)
        same = []
        for p, d, _ in entries():
            n = _exported_name(d)
            if (not (d.get("macSocketPath") or d.get("unimatrixMirror"))
                    and _name_matches(n, expected_name_digest)):
                same.append(p)
        # A sessionId match under another name is a rename only while nothing else answers to the addressed one.
        renamed = (expected_session_id is not None and target.get("sessionId") == expected_session_id
                   and not _name_matches(name, expected_name_digest))
        if renamed and same:
            refuse(f"{TARGET_MISMATCH}: session {expected_session_id} is now {name}, and pid "
                   f"{','.join(map(str, same))} holds the addressed name")
        if not renamed and not _name_matches(name, expected_name_digest):
            refuse(f"{TARGET_MISMATCH}: pid {pid} holds {name}, not the addressed session")
        if len(same) > 1:
            refuse(f"ambiguous: {len(same)} live sessions named {name} (pids {','.join(map(str, same))})")
    if expected_name_digest is not None:
        answer = _router_resolve(name) if isinstance(name, str) else None
        if answer is not None and not answer.get("ok"):
            refuse(f"router refused target {name}: {answer.get('error')}")
        if answer is not None and answer.get("endpoint") != path:
            refuse(f"{TARGET_MISMATCH}: router resolves {name} to another endpoint")
    if endpoint_kind() == "pipe":
        if not path.lower().startswith(PIPE_PREFIX.lower()):
            refuse(f"refusing non-session pipe {path}")
    elif os.path.realpath(os.path.dirname(path)) not in session_sock_dirs() or not stat.S_ISSOCK(os.stat(path).st_mode):
        refuse(f"refusing non-session socket {path}")
    name = _exported_name(target)
    _REACHED.update(pid=pid, name=name if isinstance(name, str) else None, session=target.get("sessionId"),
                    router_face=bool(target.get("unimatrixRouterPid")), host_pid=_host_pid(target))
    return path


def _host_pid(entry) -> "int | None":
    """The pid the journal reports as injected into: a Grok leg's real `hostPid` when the row carries one, else the row `pid`."""
    host = entry.get("hostPid") if isinstance(entry, dict) else None
    return host if type(host) is int and host > 0 else (entry.get("pid") if isinstance(entry, dict) else None)


#: The session the last `_session_path` resolved (pid, exported name, sessionId); send-* replies name it.
_REACHED = {}

#: The forced command's `--peer` box ({"box": ...}); every relay-in row names it as sender_box.
_PEER = {}


def deliveries_path():
    return settings_home() / "unimatrix" / "deliveries.jsonl"


def record_delivery(row, now=None) -> None:
    """Append one inbound outcome (delivered or refused; never message text) to deliveries.jsonl.

    Best effort: an unwritable record never fails or reorders a delivery."""
    import time
    stamp = time.time() if now is None else now
    entry = {"side": "relay-in", "at": stamp, **row}
    entry.setdefault("box", _own_box())
    entry.setdefault("sender_box", _PEER.get("box"))
    entry.setdefault("sender_name", None)
    try:
        _core_module("journal").append(deliveries_path(), entry)
    except OSError:
        pass


PIPE_FLUSH_DEADLINE_S = 0.3


def _flush_bounded(flush, deadline=None):
    """Run `flush` (FlushFileBuffers blocks until the pipe reader drains it, forever on a
    reader that never reads) on a worker thread; raise TimeoutError past the deadline.

    On expiry the blocked synchronous I/O is cancelled (Windows CancelSynchronousIo) so the
    worker does not outlive the handle the caller closes next."""
    import threading
    box = {}

    def work():
        try:
            flush()
        except BaseException as e:  # re-raised on the caller's thread
            box["err"] = e

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(PIPE_FLUSH_DEADLINE_S if deadline is None else deadline)
    if t.is_alive():
        _cancel_thread_io(t)
        t.join(0.05)
        raise TimeoutError("pipe flush: no live reader drained the write")
    if "err" in box:
        raise box["err"]


def _cancel_thread_io(thread):
    if os.name != "nt":
        return
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.OpenThread.restype = ctypes.c_void_p
    h = k32.OpenThread(0x0001, False, thread.native_id)  # THREAD_TERMINATE, required by CancelSynchronousIo
    if h:
        k32.CancelSynchronousIo(ctypes.c_void_p(h))
        k32.CloseHandle(ctypes.c_void_p(h))


class TargetMismatch(Exception):
    """The process serving an endpoint is not the pid the registry entry addressed."""


def _pipe_server_pid(handle):
    """The pid serving the pipe behind client `handle`; None when the OS cannot say."""
    try:
        import ctypes
        pid = ctypes.c_ulong(0)
        if ctypes.windll.kernel32.GetNamedPipeServerProcessId(ctypes.c_void_p(int(handle)), ctypes.byref(pid)):
            return pid.value
    except Exception:  # no ctypes.windll, or a handle that is not an OS handle
        pass
    return None


def _socket_peer_pid(sock):
    """The pid of the process on the far end of connected unix socket `sock`; None when the OS cannot say."""
    import struct
    try:
        if sys.platform == "darwin":
            return sock.getsockopt(0, 2)  # SOL_LOCAL, LOCAL_PEERPID
        return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[0]
    except (OSError, AttributeError, struct.error):
        return None


def _confirm_server(server_pid):
    """Refuse before any byte is written when the endpoint's server is not the pid `_session_path` resolved.

    The registry entry names a pid; a recycled pipe name or reused socket path can be bound by another
    process. An unanswerable OS query (None) confirms nothing and refuses nothing."""
    expected = _REACHED.get("pid")
    if expected is not None and server_pid is not None and server_pid != expected:
        served = next((d.get("sessionId") for p, d, _ in entries() if p == server_pid), None)
        addressed = _REACHED.get("session")
        raise TargetMismatch(
            f"{TARGET_MISMATCH}: endpoint is served by pid {server_pid}"
            + (f" (session {served})" if served else "") + f", not addressed pid {expected}"
            + (f" (session {addressed})" if addressed else ""))


FLUSH_UNCONFIRMED = "flush-unconfirmed"

#: Margin over the face's own router request (unimatrix-peer-router.py FACE_ROUTER_REQUEST_S = 15s), so a
#: router timeout reaches the sender as the face's ok:false line, never as a relay-side expiry.
FACE_ROUTER_REQUEST_S = 15
FACE_ACK_MARGIN_S = 5
FACE_ACK_DEADLINE_S = FACE_ROUTER_REQUEST_S + FACE_ACK_MARGIN_S


class FaceRefused(Exception):
    """A router face answered ok:false, or gave no ack line, for a delivered frame."""


def _face_ack(raw: bytes) -> None:
    """Raise FaceRefused unless `raw` holds a first line that is the face's {"ok": true}."""
    first = raw.split(b"\n", 1)[0].strip()
    if not first:
        raise FaceRefused("router face closed without an ack line: frame not confirmed queued")
    try:
        ack = json.loads(first)
    except ValueError:
        raise FaceRefused(f"router face ack is not JSON: {first[:120]!r}") from None
    if not isinstance(ack, dict) or ack.get("ok") is not True:
        raise FaceRefused(str(ack.get("error") or "router face refused the frame") if isinstance(ack, dict)
                          else "router face ack is not an object")


def _read_ack_socket(s) -> bytes:
    """Half-close `s`, then read to the first newline or EOF within FACE_ACK_DEADLINE_S."""
    import time
    s.shutdown(socket.SHUT_WR)
    end = time.monotonic() + FACE_ACK_DEADLINE_S
    buf = b""
    while b"\n" not in buf:
        left = end - time.monotonic()
        if left <= 0:
            raise FaceRefused(f"router face gave no ack within {FACE_ACK_DEADLINE_S}s")
        s.settimeout(left)
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            raise FaceRefused(f"router face gave no ack within {FACE_ACK_DEADLINE_S}s") from None
        if not chunk:
            break
        buf += chunk
    return buf


def _read_ack_pipe(win32file, h) -> bytes:
    """Read the face's ack from byte-mode pipe `h` (no message end: stop at a newline, EOF, or the deadline)."""
    import threading
    box = {"buf": b""}

    def work() -> None:
        try:
            while b"\n" not in box["buf"]:
                _, data = win32file.ReadFile(h, 65536)
                if not data:
                    break
                box["buf"] += bytes(data)
        except BaseException as e:  # a broken pipe is the face's EOF; a short buf then fails _face_ack
            box["err"] = e

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(FACE_ACK_DEADLINE_S)
    if t.is_alive():
        _cancel_thread_io(t)
        t.join(0.05)
        raise FaceRefused(f"router face gave no ack within {FACE_ACK_DEADLINE_S}s")
    return box["buf"]


_ROLE_CLAIM_RE = re.compile(r"(?<!unverified-)(from-role|role-box|role-status|role-reason)", re.I)


_LOOKALIKE_TAG_RE = re.compile(r"<(?=/?cross-session-message(?![\w-])[^>]*>)", re.I)
_LOOKALIKE_VERDICT_RE = re.compile(r"\[(?=[ \t]*Unimatrix[ \t]+sender[ \t]+role[ \t]*:[^\]\r\n]*\])", re.I)
_WRAPPER_HEAD_RE = re.compile(r"""^\s*<cross-session-message(?:"[^"]*"|'[^']*'|[^>"'])*>""", re.I)
_WRAPPER_TAIL_RE = re.compile(r"</cross-session-message[ \t]*>\s*\Z", re.I)


def _escape_lookalikes(value, wrapped=True) -> object:
    """`value` with every string in it escaped as `sender_role.escape_body` does, keeping a string's leading
    wrapper header and its one closing tag. Standalone: it must run where the role code cannot."""
    if isinstance(value, list):
        return [_escape_lookalikes(v, False) for v in value]
    if isinstance(value, dict):
        return {k: _escape_lookalikes(v, False) for k, v in value.items()}
    if not isinstance(value, str):
        return value
    head = _WRAPPER_HEAD_RE.match(value) if wrapped else None
    head = head.group(0) if head else ""
    rest = value[len(head):]
    tail = _WRAPPER_TAIL_RE.search(rest) if head else None
    cut = tail.start() if tail else len(rest)
    body = _LOOKALIKE_VERDICT_RE.sub("&#91;", _LOOKALIKE_TAG_RE.sub("&lt;", rest[:cut]))
    return head + body + rest[cut:]


def drop_role_claim(frame) -> bytes:
    """`frame` as a line with no usable role claim, for when the role code cannot run: the `senderRole`
    field is dropped, every role attribute name in the frame is prefixed `unverified-` and look-alike
    wrapper tags and verdict lines in the message content are escaped."""
    out = {k: v for k, v in frame.items() if k.lower() != "senderrole"}
    message = out.get("message")
    if isinstance(message, dict) and "content" in message:
        out["message"] = {**message, "content": _escape_lookalikes(message["content"])}
    return _ROLE_CLAIM_RE.sub(r"unverified-\1", json.dumps(out)).encode() + b"\n"


def annotate_sender_role(line) -> bytes:
    """`line` with any sender-supplied role removed and this relay's verdict on the authenticated peer
    (`_PEER["box"]`) written in. A verdict fault strips the claim; a module-load or annotate fault
    delivers `drop_role_claim`. A delivery is never refused for want of the annotation."""
    try:
        frame = json.loads(line)
    except ValueError:
        return line
    if not isinstance(frame, dict):
        return line
    try:
        module = _core_module("sender_role")
    except Exception:  # noqa: BLE001 - a delivery is never refused for want of the annotation
        return drop_role_claim(frame)
    try:
        result = module.sender_role(frame, [d for _, d, _ in entries()], _PEER.get("box"))
    except Exception:  # noqa: BLE001
        result = None
    try:
        out = module.annotate(frame, result)
    except Exception:  # noqa: BLE001
        return drop_role_claim(frame)
    return line if out is frame else json.dumps(out).encode() + b"\n"


UNFRAMED_REFUSAL = "refused: stdin is not a framed message (a JSON object with a `message` object); send with unimatrix-send.py --to <name> <text>"


def require_framed(line) -> None:
    """Raise FaceRefused(UNFRAMED_REFUSAL) unless `line` is a JSON object carrying a `message` object,
    the frame unimatrix-send.py emits."""
    try:
        frame = json.loads(line)
    except ValueError:
        frame = None
    if not isinstance(frame, dict) or not isinstance(frame.get("message"), dict):
        raise FaceRefused(UNFRAMED_REFUSAL)


GATE_PROBE_RE = re.compile(r"inbound-gate-probe from \S+ [0-9a-f]{12}")
_TRANSPORT_HOP_RE = re.compile(r"^\s*\[[^\]\s]+ via Unimatrix transport\]\s*")


def is_gate_probe(line) -> bool:
    """True when `line` is a frame whose whole message body is one `unimatrix-inbound-gate.py` probe
    (`new_probe`'s text, optionally inside the sender's cross-session wrapper). Such a line is receipted,
    never delivered; any body with more than the probe text is a real message."""
    try:
        frame = json.loads(line)
        message = frame.get("message") if isinstance(frame, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            return False
        head = _WRAPPER_HEAD_RE.match(content)
        tail = _WRAPPER_TAIL_RE.search(content, head.end()) if head else None
        body = content[head.end():tail.start()] if head and tail else content
        # trap: a router-face transport prefixes the body with its hop marker (unimatrix-peer-router's send).
        body = _TRANSPORT_HOP_RE.sub("", body, count=1)
        return GATE_PROBE_RE.fullmatch(body.strip()) is not None
    except (ValueError, TypeError, AttributeError):
        return False


def _write_line(path, line) -> "str | None":
    """Deliver one message line to the session endpoint `path` (pipe on Windows, unix socket elsewhere).

    Returns FLUSH_UNCONFIRMED when the write completed but the reader had not drained within the flush
    deadline (delivered, unconfirmed); None otherwise. A failed write raises. When the endpoint is a
    router face (`_REACHED["router_face"]`), the face's one ack line is read before returning and anything
    but {"ok": true} raises FaceRefused; any other endpoint is write-only."""
    line = local_reply_address(line)
    face = bool(_REACHED.get("router_face"))
    # Both transports authenticate: a POSIX router face refuses a frame with no auth header, and
    # `recipient_token` returns None for a legacy Unix session with no key, which stays unauthenticated.
    line = load_roster().authenticated_data(path, line, os.path.expanduser(SESS))
    if endpoint_kind() == "pipe":
        import win32file
        h = win32file.CreateFile(path, win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                                 0, None, win32file.OPEN_EXISTING, 0, None)
        try:
            _confirm_server(_pipe_server_pid(h))
            win32file.WriteFile(h, line)
            try:
                _flush_bounded(lambda: win32file.FlushFileBuffers(h))
            except TimeoutError:
                # The write completed; a busy reader just has not drained. Failing here invites a duplicate resend.
                if not face:
                    return FLUSH_UNCONFIRMED
            if face:
                _face_ack(_read_ack_pipe(win32file, h))
        finally:
            win32file.CloseHandle(h)
        return None
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(path)
        _confirm_server(_socket_peer_pid(s))
        s.sendall(line)
        if face:
            _face_ack(_read_ack_socket(s))
    finally:
        s.close()
    return None


def _own_box():
    """This box's id for receipt rows and replies; None when it cannot be derived."""
    try:
        return local_box()
    except Exception:  # a row without a box is better than a delivery without a row
        return None


def _live_inbox_took(path, expected_session_id, reached_session) -> bool:
    """trap: a write to a path the live roster row no longer advertises (stale or sibling endpoint) is not injection evidence."""
    if not expected_session_id or not reached_session:  # `reached_session` may be a re-resolved successor of the addressed id
        return False
    return any(d.get("sessionId") == reached_session and d.get("messagingSocketPath") == path
               for _, d, _ in entries())


def send(pid) -> None:
    path = _session_path(pid)
    line = sys.stdin.buffer.readline()
    try:
        require_framed(line)
    except FaceRefused as e:
        sys.exit(str(e))
    _write_line(path, annotate_sender_role(line))


def send_batch(pid, expected_digest=None, expected_name_digest=None, expected_session_id=None, *,
               lines=None, emit=None) -> None:
    """Deliver every stdin line to `pid`, replying one JSON result line per message line.

    A per-line fault (a blank line included, so replies stay index-aligned with the input) is
    that line's error reply and the loop continues; only a target-level refusal exits, before
    any line is read.
    """
    _REACHED.clear()
    daemon = expected_session_id is not None and expected_digest == socket_digest(_daemon_endpoint(expected_session_id))
    if daemon:
        physical = [d for _, d, _ in entries() if not (d.get("macSocketPath") or d.get("unimatrixMirror"))]
        target = next((d for d in _daemon_entries(physical) if d["pid"] == pid
                       and d["target"] == expected_session_id and name_digest(d["name"]) == expected_name_digest), None)
        if target is None:
            error = f"{TARGET_MISMATCH}: no authenticated daemon route for addressed session {expected_session_id}"
            record_delivery({"ok": False, "pid": pid, "session": expected_session_id, "error": error})
            sys.exit(error)
        _REACHED.update(pid=pid, name=target["name"], session=expected_session_id)
    else:
        path = _session_path(pid, expected_digest, expected_name_digest, expected_session_id)
    reached = dict(_REACHED)
    for line in sys.stdin.buffer if lines is None else lines:
        try:
            if not line.strip():
                raise ValueError("empty message line")
            advisory = None
            if daemon:
                frame = json.loads(local_reply_address(annotate_sender_role(line)))
                if not isinstance(frame, dict) or not isinstance(frame.get("message"), dict):
                    raise FaceRefused("invalid inbound message")
                protocol = _core_module("protocol")
                claimed = protocol.inbound_box(frame)
                if claimed and protocol.box_id(claimed) != protocol.box_id(_PEER["box"]):
                    raise FaceRefused("sender box differs from authenticated peer")
                if expected_session_id and is_gate_probe(line):
                    reply = {"ok": True, "written": True, "injected": False, "absorbed": True}
                else:
                    ack = _router_request({"op": "daemon-inbound", "name": reached["name"],
                                           "router_pid": pid, "session_id": expected_session_id,
                                           "frame": frame}, FACE_ACK_DEADLINE_S)
                    if (not isinstance(ack, dict) or ack.get("ok") is not True or ack.get("queued") is not True
                            or not isinstance(ack.get("msg_id"), str) or not ack["msg_id"].strip()):
                        raise FaceRefused(str(ack.get("error") or "native queue receipt missing")
                                          if isinstance(ack, dict) else "native queue receipt missing")
                    reply = {"ok": True, "written": True, "queued": True, "injected": False, "msg_id": ack["msg_id"]}
                    if ack.get("held") is True:
                        reply["held"], reply["hold_expires_at"] = True, ack.get("hold_expires_at")
            else:
                require_framed(line)
                if expected_session_id and is_gate_probe(line):
                    reply = {"ok": True, "written": True, "injected": False, "absorbed": True}
                else:
                    advisory = _write_line(path, annotate_sender_role(line))
                    reply = {"ok": True, "written": True,
                             "injected": _live_inbox_took(path, expected_session_id, reached.get("session"))}
            if advisory == FLUSH_UNCONFIRMED:
                reply["advisory"] = (_core_module("observed_state").render("queued")
                                     + ": write completed, reader had not drained within the flush deadline")
            if expected_session_id:
                if reached:
                    reply.update(reached=reached["name"], reached_session=reached["session"], reached_pid=pid,
                                 reached_box=_own_box(), reached_ref=shown_ref(reached["name"]))
                reply["digest"] = record_receipt(expected_session_id, line)
        except (TargetMismatch, FaceRefused) as e:
            reply = {"ok": False, "error": str(e)}
        except Exception as e:  # pywintypes.error is not an OSError subclass
            reply = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        reply["observed"] = "not_handed" if reply.get("ok") is False else "queued" if reply.get("queued") else "handed"
        record_delivery({**reply, "pid": reached.get("host_pid") or pid, "session": reached.get("session") or expected_session_id,
                         "name": reached.get("name"), "ref": shown_ref(reached.get("name"))})
        if emit is None:
            print(json.dumps(reply), flush=True)
        else:
            emit(json.dumps(reply))


class _PipeReadDeadline:
    """One idle watchdog per Windows SSH receiver. Only an incomplete input frame can expire."""

    def __init__(self, expire):
        import threading
        from time import monotonic
        self.clock = monotonic
        self.expire = expire
        self.condition = threading.Condition()
        self.deadline = None
        self.closed = False
        self.thread = threading.Thread(target=self._watch, daemon=True)
        self.thread.start()

    def _watch(self):
        with self.condition:
            while not self.closed:
                delay = self.deadline - self.clock() if self.deadline is not None else None
                if delay is not None and delay <= 0:
                    self.expire(0)
                    return
                self.condition.wait(delay)

    def arm(self, seconds):
        with self.condition:
            self.deadline = self.clock() + seconds if seconds else None
            self.condition.notify()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.thread.join()


HANDOVER_DIR = "relay-handover"  # external-constraint: lib/unimatrix_relay_sessions.MARKER_DIR, under <settings home>/unimatrix
HANDOVER_STATE_ENV = "UNIMATRIX_RELAY_STATE"
HANDOVER_SUPERVISED_ENV = "UNIMATRIX_RELAY_SUPERVISED"
HANDOVER_EXIT = 75
HANDOVER_RETRY_S = 60
PREFLIGHT_TIMEOUT_S = 15


class Handover:
    """One long-lived relay's move to a replaced copy of its own file, between two requests.

    Call `due()` once per request before executing it, and `hand_over(state)` when it is true, with no
    alarm or watchdog armed and no read outstanding on stdin. `state` is a JSON object; the new code
    gets it from `take_state()`. POSIX replaces the process image (same pid and descriptors). Windows
    cannot, so the first relay supervises one child at a time on its own stdin and stdout.
    """

    def __init__(self, path=None, clock=None) -> None:
        from time import monotonic
        self.path = os.path.abspath(path or __file__)
        self.clock = clock or monotonic
        self.dir = settings_home() / "unimatrix" / HANDOVER_DIR
        self.state_file = os.environ.pop(HANDOVER_STATE_ENV, None)
        self.supervised = os.environ.pop(HANDOVER_SUPERVISED_ENV, None) == "1"
        self.seen = self._stat()
        self.digest = self._digest()
        self.failed = None

    def _stat(self) -> "tuple | None":
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    def _digest(self) -> "str | None":
        try:
            with open(self.path, "rb") as fh:
                return hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            return None

    def mark(self) -> None:
        """Tell the installer's reap this pid picks up replaced code itself."""
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / str(os.getpid())).touch()
        except OSError as exc:
            print(f"unimatrix-relay: no handover marker: {exc}", file=sys.stderr, flush=True)

    def unmark(self) -> None:
        try:
            (self.dir / str(os.getpid())).unlink()
        except OSError:
            pass

    def take_state(self) -> dict:
        """The state the previous code passed on ({} at a first start); its file is deleted."""
        return self._read_state(self.state_file) if self.state_file else {}

    @staticmethod
    def _read_state(path) -> dict:
        try:
            with open(path, "rb") as fh:
                state = json.loads(fh.read())
        except (OSError, ValueError):
            return {}
        try:
            os.unlink(path)
        except OSError:
            try:
                os.truncate(path, 0)  # invariant: state still on disk means nobody has taken it
            except OSError:
                pass
        return state if isinstance(state, dict) else {}

    def due(self) -> bool:
        """True when the file holds new code that passed its preflight. One stat when unchanged."""
        stat_now = self._stat()
        if self.digest is None or stat_now is None or stat_now == self.seen:
            return False
        waiting = self.failed is not None and self.clock() - self.failed[2] < HANDOVER_RETRY_S
        if waiting and stat_now == self.failed[0]:
            return False
        digest = self._digest()
        if digest is None:
            return False
        if digest == self.digest:
            self.seen = stat_now
            return False
        if waiting and digest == self.failed[1]:
            return False
        reason = self._preflight()
        if reason:
            self._refuse(reason, stat_now, digest)
            return False
        return True

    def _refuse(self, reason, stat_now=None, digest=None) -> None:
        self.failed = (stat_now or self._stat(), digest or self._digest(), self.clock())
        print(f"unimatrix-relay: keeping the running code: {reason}", file=sys.stderr, flush=True)

    def _argv(self) -> list:
        return [sys.executable, self.path, *sys.argv[1:]]

    def _preflight(self) -> "str | None":
        env = dict(os.environ, SSH_ORIGINAL_COMMAND="capabilities")
        try:
            done = subprocess.run(self._argv(), env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                  timeout=PREFLIGHT_TIMEOUT_S,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError) as exc:
            return f"new file preflight failed: {type(exc).__name__}"
        if done.returncode != 0:
            return f"new file preflight exited {done.returncode}"
        try:
            reply = json.loads(done.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return "new file preflight gave no reply"
        if not isinstance(reply, dict) or reply.get("handover") != 1:
            return "new file cannot take a handover"
        return None

    def hand_over(self, state: dict) -> dict:
        """Give `state` to the new code; does not return when that works (the supervisor exits with its
        last child's code). A return means this code keeps serving, from the returned state."""
        path = self.state_file if self.supervised else str(self.dir / f"state-{os.getpid()}.json")
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            if self.supervised:
                sys.exit(HANDOVER_EXIT)
            if os.name == "nt":
                return self._supervise(path, state)
            sys.stdout.flush()
            sys.stderr.flush()
            os.environ[HANDOVER_STATE_ENV] = path
            os.execv(sys.executable, self._argv())
        except OSError as exc:
            os.environ.pop(HANDOVER_STATE_ENV, None)
            try:
                os.unlink(path)
            except OSError:
                pass
            self._refuse(f"handover failed: {exc}")
        return state

    def _supervise(self, path, state) -> dict:
        env = dict(os.environ)
        env.update({HANDOVER_STATE_ENV: path, HANDOVER_SUPERVISED_ENV: "1"})
        while True:
            try:
                child = subprocess.Popen(self._argv(), env=env, stdin=0, stdout=1, stderr=2,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError as exc:
                self._refuse(f"cannot start the new relay: {exc}")
                return self._read_state(path) or state
            rc = child.wait()
            if rc == HANDOVER_EXIT and os.path.exists(path):
                continue
            untaken = self._read_state(path)
            if not untaken:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                sys.exit(rc)
            self._refuse(f"the new relay exited {rc} before it took over")
            return untaken


class _LineReader:
    """`readline` over a buffer this process owns, so bytes read ahead can be handed to new code."""

    def __init__(self, stream, pending=b"") -> None:
        self.read = getattr(stream, "read1", stream.read)
        self.buffer = bytearray(pending)

    def readline(self, limit) -> bytes:
        while True:
            end = self.buffer.find(b"\n", 0, limit)
            if end >= 0:
                cut = end + 1
                break
            if len(self.buffer) >= limit:
                cut = limit
                break
            chunk = self.read(65536)
            if not chunk:
                cut = len(self.buffer)
                break
            self.buffer += chunk
        line = bytes(self.buffer[:cut])
        del self.buffer[:cut]
        return line


def send_mux(stdin, stdout) -> None:
    handover = Handover()
    pending = base64.b64decode(handover.take_state().get("pending", ""))
    handover.mark()
    try:
        if os.name == "nt":
            watchdog = _PipeReadDeadline(os._exit)
            try:
                return _serve_send_mux(stdin, stdout, watchdog.arm, handover, pending)
            finally:
                watchdog.close()
        return _serve_send_mux(stdin, stdout, signal.alarm, handover, pending)
    finally:
        handover.unmark()


SEND_MUX_IDLE_WATCHDOG_SECONDS = 120


def _switched_off() -> bool:
    try:
        from _unimatrix.off_switch import is_off
    except ImportError:  # a lone copy of the relay runs without the package
        return False
    return is_off()


def _serve_send_mux(stdin, stdout, arm, handover=None, pending=b"") -> None:
    """One SSH forced command, with the normal named send checks on every request."""
    reader = _LineReader(stdin, pending)
    while True:
        arm(SEND_MUX_IDLE_WATCHDOG_SECONDS)
        try:
            line = reader.readline(512 * 1024 + 1)
        finally:
            arm(0)
        if not line or len(line) > 512 * 1024 or not line.endswith(b"\n") or _switched_off():
            return
        if handover is not None and handover.due():
            unread = base64.b64encode(line + bytes(reader.buffer)).decode()
            state = handover.hand_over({"pending": unread})
            reader.buffer = bytearray(base64.b64decode(state.get("pending", unread)))
            continue
        request_id = None
        try:
            req = json.loads(line)
            if not isinstance(req, dict) or type(req.get("id")) is not int or req["id"] <= 0:
                raise ValueError("invalid request id")
            request_id = req["id"]
            cmd = req.get("cmd")
            parsed = parse_mode(cmd) if isinstance(cmd, str) and len(cmd) <= 256 else None
            if not parsed or parsed[0] != "send-session":
                raise ValueError("send-mux-v1 accepts only send-session")
            data = base64.b64decode(req["data"], validate=True)
            if len(data) > 256 * 1024 or not data.endswith(b"\n") or data.count(b"\n") > 64:
                raise ValueError("invalid send batch")
            replies = []
            send_batch(*parsed[1], lines=io.BytesIO(data), emit=replies.append)
            output = ("\n".join(replies) + "\n").encode()
            result = {"rc": 0, "stdout": base64.b64encode(output).decode(), "stderr": ""}
        except (ValueError, TypeError, KeyError, SystemExit, OSError) as exc:
            result = {"rc": 1, "stdout": "", "stderr": base64.b64encode(str(exc)[:512].encode()).decode()}
        stdout.write(json.dumps({"id": request_id, **result}).encode() + b"\n")
        stdout.flush()


RECEIPT_KEEP = 500
RECEIPT_SINCE_RE = re.compile(r"\d{1,12}(?:\.\d{1,6})?")


def receipts_path():
    return settings_home() / "unimatrix" / "receipts.jsonl"


def record_receipt(session_id, line, now=None, sender_box=None) -> str:
    """Record the receipt before acknowledging the delivered line."""
    import time
    stamp = time.time() if now is None else now
    digest = hashlib.sha256(line.rstrip(b"\n")).hexdigest()
    row = {"session": session_id, "digest": digest, "at": stamp, "box": _own_box(), "sender_box": sender_box or _PEER.get("box"),
           "ref": shown_ref(_REACHED.get("name")), "name": _REACHED.get("name"), "pid": _REACHED.get("pid"),
           "ts": datetime.fromtimestamp(stamp, timezone.utc).astimezone().isoformat(timespec="seconds")}
    _core_module("journal").append(receipts_path(), row, RECEIPT_KEEP)
    return digest


def record_inbound_receipt(entry, line, sender_remote, now=None) -> object:
    """Receipt one frame the near mux/inbox client delivered into the local session `entry`; never raises.

    The relay-in path receipts its own writes; a frame a mirror pushes in over the inbox client never
    passes it. `entry` is the local session's registry entry (sessionId, name, pid), `sender_remote`
    the far ssh alias (normalised to the sender's box id, the form `sender_box` carries). Returns the
    digest, or None when the entry names no session or the row could not be written."""
    try:
        if not isinstance(entry, dict):
            return None
        if not _CONTRACT:
            _CONTRACT.append(_load_sibling("unimatrix-peer-contract.py", "unimatrix_relay_peer_contract"))
        name = entry.get("name") if isinstance(entry.get("name"), str) else None
        session = entry.get("sessionId") or name
        if not session:
            return None
        _REACHED.clear()
        _REACHED.update(pid=entry.get("pid"), name=name, session=entry.get("sessionId"))
        box = _CONTRACT[0].box_id(sender_remote) if sender_remote else None
        return record_receipt(session, line if isinstance(line, bytes) else str(line).encode("utf-8"),
                              now=now, sender_box=box)
    except Exception:  # a failed receipt never fails a delivery that already happened
        return None
    finally:
        _REACHED.clear()


def receipts(session_id, since) -> dict:
    """`receipts <id> <since>`: this box's receipt rows at or after epoch `since` for `id`.

    `id` is any identifier the roster prints for the session: its session id, its name, its shown
    `<name>.<box>` ref, or its pid. Rows written before name and pid were recorded match by session or ref."""
    try:
        lines = receipts_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    rows = []
    for raw in lines:
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict) or (row.get("at") or 0) < since:
            continue
        pid = row.get("pid")
        if session_id in (row.get("session"), row.get("name"), row.get("ref")) or (
                isinstance(pid, int) and session_id == str(pid)):
            rows.append(row)
    return {"ok": True, "rows": rows}


def pid_domain():
    return "darwin" if sys.platform == "darwin" else _liveness().linux_pid_domain()


def proc_start(pid):
    """Process-start stamp of `pid` read without a spawn; None when it cannot be read."""
    try:
        return _liveness().proc_start(pid)
    except OSError:
        return None


def stale_holder(pid, d):
    """Is this mirror entry a corpse: its pid is live only because the OS recycled it?

    A hard reset leaves mirror entries behind; a recycled pid passes `alive` and would
    hold the name forever. A mirror records the start stamp it was born with, so a
    different stamp on that pid means another process. No recorded stamp, or ps unable
    to answer, is never proof of staleness.
    """
    recorded = d.get("procStart")
    if not isinstance(recorded, str) or not recorded:
        return False
    actual = proc_start(pid)
    return actual is not None and actual != recorded


def client_address():
    """Who drives this relay: the ssh client's source address, or the label the HTTPS door gave a cloud session;
    '' under neither."""
    parts = os.environ.get("SSH_CONNECTION", "").split()
    return parts[0] if parts else os.environ.get(DOOR_LABEL_ENV, "")


def superseded_holder(d, client):
    """Is this live mirror relay held open by a dead connection of the same near box?

    A near box that hard-resets leaves its old `inbox` relay alive on a half-open ssh; the
    restarted client (one per name per near box) asks for the same name from the same
    address, so the old relay can only be that client's own ghost. No recorded or current
    address, or a different one, never proves it.
    """
    recorded = d.get("unimatrixClient")
    return bool(client) and isinstance(recorded, str) and recorded == client


def check_name_free(name, client="", own_pid=None):
    """Exit unless `name` is neither a live local session nor held by a live mirror relay.

    Returns (pid, key file, kill) for each mirror holder of `name` that does not count as a
    holder: a recycled-pid corpse (kill False) or a live relay superseded by `client`'s own
    reconnect (kill True). `own_pid` (the inbox-mux process) never counts as another holder.
    """
    live = list(entries())
    if any(d.get("name") == name and not (d.get("unimatrixMirror") or d.get("macSocketPath")) for _, d, _ in live):
        sys.exit(f"name {name} belongs to a live local session")
    # A second live mirror would duplicate the name, and its bind would orphan the older
    # relay on an unlinked socket; the caller stops the old one first.
    mirrors = [(p, d, k) for p, d, k in live
               if (d.get(MIRROR_NAME_FIELD) or d.get("name")) == name and d.get("unimatrixMirror") and p != own_pid]
    freed = [(p, k, False) for p, d, k in mirrors if stale_holder(p, d)]
    freed += [(p, k, True) for p, d, k in mirrors
              if p not in {f[0] for f in freed} and superseded_holder(d, client)]
    held = [p for p, _, _ in mirrors if p not in {f[0] for f in freed}]
    if held:
        sys.exit(f"name {name} already mirrored by live relay pid {held[0]}")
    return freed


def drop_stale(freed):
    """Stop each superseded relay, then remove the registry entry and key of every freed holder."""
    base = os.path.expanduser(SESS)
    for pid, key, kill in freed:
        if kill:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        mux_entries = [f for f in os.listdir(base) if re.fullmatch(rf"{pid}\.[0-9a-f]{{16}}\.json", f)]
        for f in (f"{pid}.json", key, *mux_entries):
            try:
                os.unlink(os.path.join(base, f))
            except OSError:
                pass


def superseded_transports(name, client, own_pid):
    """Live reply-inbox transports of the same near box under another name: (pid, entry, key file).

    One box has one reply endpoint, so a transport under a newer name supersedes the rest."""
    if not client:
        return []
    return [(p, d, k) for p, d, k in entries()
            if d.get("unimatrixMirror") is True and d.get("unimatrixReplyInbox") is True and p != own_pid
            and d.get("unimatrixClient") == client and (d.get(MIRROR_NAME_FIELD) or d.get("name")) != name]


def reap_transports(stale):
    """SIGTERM each superseded transport, then unlink its registry files and only the socket inode it bound."""
    base = os.path.expanduser(SESS)
    for pid, d, key in stale:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        sock = d.get("messagingSocketPath")
        others = [os.path.join(base, f"{pid}.json"), os.path.join(base, key)]
        if isinstance(sock, str) and isinstance(d.get("unimatrixSocketIno"), int):
            release(sock, d["unimatrixSocketIno"], others)
        else:
            release("", None, others)


def release_on_sigterm():
    """Turn SIGTERM into a normal exit so the serving loop's `finally` releases the bound socket."""
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    except ValueError:
        pass  # not the main thread


def _nonlocal_bind_enabled(version) -> bool:
    """True when the Linux `ip_nonlocal_bind` sysctl for this IP version is set, making a bind probe prove nothing."""
    name = "ipv6" if version == 6 else "ipv4"
    try:
        with open(f"/proc/sys/net/{name}/ip_nonlocal_bind") as f:
            return f.read().strip() == "1"
    except OSError:
        return False


def _is_own_address(client) -> bool:
    """True when the IP literal `client` binds locally (a bind probe; no name resolution). Trap: a Linux `ip_nonlocal_bind` sysctl lets a foreign IP bind, so with it set only loopback and this host's own resolved addresses count."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(str(client).split("%")[0])
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if _nonlocal_bind_enabled(ip.version):
        try:
            own = {a[4][0].split("%")[0] for a in socket.getaddrinfo(socket.gethostname(), None)}
        except OSError:
            return False
        return str(ip) in own
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.bind((str(client), 0))
        return True
    except OSError:
        return False


def client_box(client) -> "tuple[str | None, str | None]":
    """(box id, label) of the far box the authenticated ssh `client` address belongs to, or (None, None).

    Read from this box's own roster rows that name `client` as their far box; never from the pushed
    payload, which any client can write. A client that is one of this box's own addresses is this box.
    With no such row the label is the sanitized client address (box unknown), so a push never
    registers under a bare name another box's session could share."""
    if not client:
        return None, None
    if _is_own_address(client):
        own = local_box()
        return own, own
    for _, d, _ in entries():
        if d.get("unimatrixMirror") or not _row_is_from(d, client):
            continue
        box = d.get("unimatrixBox") or None
        host = str(d.get("unimatrixRemote") or box or "").rpartition("@")[2]
        # Trap: strip the mDNS `.local` before sanitising (roster `stable_label`), else `machine-a.local` becomes `machine-a-local`.
        host = host[:-len(".local")] if host.lower().endswith(".local") and len(host) > len(".local") else host
        label = re.sub(r"[^A-Za-z0-9_-]+", "-", host).strip("-")
        if label:
            return box, label
    return None, re.sub(r"[^A-Za-z0-9_-]+", "-", client).strip("-") or None


def mirror_entry(raw, name, box=None, label=None):
    """Registry entry for a mirror: allowlisted remote fields plus the far socket for the `from` swap.

    With a sender `label` the row is named `<bare>.<label>` (the roster pull's labelled() form, so a
    re-mirror never stacks labels), keeps the registered name in MIRROR_NAME_FIELD and carries `box`."""
    entry = {k: v for k, v in raw.items() if k in MIRROR_FIELDS}
    entry["name"] = name
    if label:
        entry["name"] = f"{name.partition('.')[0]}.{label}"
        entry[MIRROR_NAME_FIELD] = name
        if box:
            entry["unimatrixBox"] = box
    if isinstance(raw.get("messagingSocketPath"), str):
        entry["unimatrixRemoteSocket"] = raw["messagingSocketPath"]
    return entry


def key_file_name(pid, socket_path):
    """Claude Code finds a peer's key by sha256 of that peer's own socket path."""
    return f"{pid}.{hashlib.sha256(socket_path.encode()).hexdigest()}.key"


def release(sock_path, our_ino, others):
    """Unlink `others`, and the socket only when it is still the inode this relay bound."""
    try:
        mine = our_ino is not None and os.stat(sock_path).st_ino == our_ino
    except OSError:
        mine = False
    for p in ([sock_path] if mine else []) + list(others):
        try:
            os.unlink(p)
        except OSError:
            pass


# The near client sends `PING_LINE` every HEARTBEAT_SECONDS. A relay that has seen one holds its mirrors only
# while the stream stays fresh: a dead TCP path (sleep, cable, crash) never delivers stdin EOF, and an
# unreaped mirror socket accepts a send whose message nobody will read. A near client that never pings
# (older code) is never leased out.
PING_LINE = b'{"op":"ping"}\n'
LEASE_SECONDS = 90


def _lease_timeout(last, lease, clock):
    return None if last is None else max(0.0, last + lease - clock())


def _heartbeat_seen(chunk, last, clock):
    """New lease stamp after a stdin chunk: armed by a ping, refreshed by any traffic once armed."""
    return clock() if (last is not None or b'"ping"' in chunk) else None


def record_mirror_forward(name, line, frame, error=None):
    """Record the forwarded frame without retaining message content or auth tokens."""
    if not isinstance(frame, dict) or frame.get("type") == "auth":
        return
    row = {"side": "mirror-out", "ok": error is None, "written": error is None, "reached": name,
           "digest": hashlib.sha256(line).hexdigest()}
    if isinstance(frame.get("msg_id"), str):
        row["msg_id"] = frame["msg_id"]
    if error is not None:
        row["error"] = str(error)
        row["unconfirmed"] = True
    record_delivery(row)


def _raw_emit(out, name) -> "callable":
    """Emitter that writes each delivered buffer to `out` and records every frame it carried."""
    def emit(buf) -> None:
        error = None
        try:
            out.write(buf)
            out.flush()
        except OSError as exc:
            error = exc
            raise
        finally:
            for line in buf.splitlines():
                try:
                    frame = json.loads(line)
                except (UnicodeError, ValueError):
                    continue
                record_mirror_forward(name, line, frame, error)
    return emit


def serve(srv, stdin_fd, out, name=None, lease=LEASE_SECONDS, clock=None, mirror=None, wall=None,
          handover=None, state=None) -> "dict | None":
    """Forward each message delivered to `srv` to `out`; return when stdin hits EOF or the lease lapses.

    Each heartbeat re-stamps far-liveness on `mirror` (`wall` is epoch seconds). When `handover` is
    due at a stdin chunk, returns the state for the new code; `state` is such a return."""
    import time
    clock = clock or time.monotonic
    wall = wall or time.time
    state = state or {}
    restored = base64.b64decode(state.get("pending", ""))
    last = clock() if state.get("armed") else None
    emit = _raw_emit(out, name)
    while True:
        if restored:
            chunk, restored = restored, b""
        else:
            ready, _, _ = select.select([srv, stdin_fd], [], [], _lease_timeout(last, lease, clock))
            if not ready:
                return None
            if stdin_fd not in ready:
                forward_one(srv, emit)
                continue
            chunk = os.read(stdin_fd, 4096)
            if not chunk:
                return None
            if handover is not None and handover.due():
                return _inbox_state(chunk, last, [])
        beat = _heartbeat_seen(chunk, last, clock)
        last = beat or last
        if beat is not None and mirror is not None:
            mirror.refresh_far_liveness(wall())


def forward_one(srv, emit):
    """Accept one connection on `srv`, drain it, and pass the newline-terminated payload to `emit`."""
    c, _ = srv.accept()
    buf = b""
    while chunk := c.recv(65536):
        buf += chunk
    c.close()
    if buf.strip():
        emit(buf.rstrip(b"\n") + b"\n")


UNSUPPORTED_HOST_RC = 3  # unimatrix-inbox.py and unimatrix-mirror-all.py match this exit code


def pipe_host_ready() -> bool:
    """True when this interpreter can serve named pipes (pywin32 plus the transport module)."""
    try:
        import win32api, win32file, win32pipe, win32security  # noqa: F401,E401
        _core_module("transport")
    except ImportError:
        return False
    return True


def check_inbox_host(mode) -> None:
    """Exit UNSUPPORTED_HOST_RC where mirror sessions cannot be hosted: a pipe endpoint without pywin32."""
    if endpoint_kind() == "pipe" and not pipe_host_ready():
        print(f"{mode}: mirror sessions on a pipe endpoint need pywin32 and _unimatrix/transport.py", file=sys.stderr)
        sys.exit(UNSUPPORTED_HOST_RC)


def pipe_handler(emit) -> "callable":
    """Pipe-server handler that drains one delivery into `emit`.

    trap: the transport consumes the leading auth frame, so it is re-prepended from `reader.auth_token`."""
    async def handle(reader, writer) -> None:
        buf = await reader.read()
        token = getattr(reader, "auth_token", None)
        if buf.strip():
            if token:
                buf = json.dumps({"type": "auth", "token": token}).encode() + b"\n" + buf
            emit(buf.rstrip(b"\n") + b"\n")
    return handle


STALE_MARK = "unimatrixStale"  # external-constraint: unimatrix-roster.py STALE_FIELD


class Mirror:
    """One registered inbox name: its bound socket and the registry files it owns."""

    def __init__(self, srv, path, our_ino, entry_path, key_path, entry=None, key_payload=None, key_writer=None) -> None:
        self.srv, self.path, self.our_ino = srv, path, our_ino
        self.entry_path, self.key_path = entry_path, key_path
        self.entry = entry
        self.key_payload, self.key_writer = key_payload, key_writer
        self.released = False

    def restore_key(self) -> bool:
        """Rewrite the peer key from the registered payload when its file is gone; True when it wrote one.

        invariant: a released mirror, or one whose entry file is gone too, never gets a key back."""
        if (self.released or self.key_payload is None or self.key_writer is None
                or os.path.exists(self.key_path) or not os.path.exists(self.entry_path)):
            return False
        try:
            self.key_writer(self.key_path, self.key_payload)
        except OSError as exc:
            print(f"FACE-REKEY-FAILED {os.path.basename(self.key_path)} {exc}", file=sys.stderr, flush=True)
            return False
        name = (self.entry or {}).get("name") or os.path.basename(self.entry_path)
        print(f"FACE-REKEYED {name}", file=sys.stderr, flush=True)
        return True

    def refresh_far_liveness(self, now) -> None:
        """Restore a missing key file, then re-stamp the entry file by atomic replace when its stamp is older than LEASE_SECONDS / 2.

        invariant: a `unimatrixStale` mark the roster wrote on disk is carried, never erased (erasing it
        made the roster re-mark and re-log every flagged face on every pass)."""
        self.restore_key()
        field = _core_module("protocol").FAR_LIVE_AT_FIELD
        if self.entry is None or now - self.entry.get(field, 0) <= LEASE_SECONDS / 2:
            return
        stamped = {**self.entry, field: now}
        try:
            with open(self.entry_path, encoding="utf-8") as fh:
                if json.load(fh).get(STALE_MARK) is True:
                    stamped[STALE_MARK] = True
        except (OSError, ValueError, AttributeError):
            pass
        tmp = self.entry_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(stamped, fh)
            os.replace(tmp, self.entry_path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return
        self.entry = stamped

    def release(self) -> None:
        self.released = True
        release(self.path, self.our_ino, [self.entry_path, self.key_path])

    def retire(self):
        """Release, and close the listening socket: a mux process outlives each name it hosts."""
        self.release()
        self.srv.close()


def register_name(name, raw, key_body, export_reply=False, mux=False, now=None, emit=None) -> "Mirror":
    """Register mirror `name`: free-check, stale-marker clear, endpoint, registry entry and peer key.

    Both `inbox` (one name per process) and `inbox-mux` (many) run exactly this. `mux` names the
    entry `{pid}.{name digest}.json` so several entries can share the process pid. On a pipe endpoint
    the name is bound as a named pipe on the running asyncio loop and each delivery goes to `emit`.
    """
    if not isinstance(raw, dict):
        sys.exit("inbox: refused: entry is not a JSON object")
    if raw.get("name") not in (None, name):
        sys.exit(f"inbox: refused: entry names {raw.get('name')!r} not {name!r}")
    pid = os.getpid()
    client = client_address()
    drop_stale(check_name_free(name, client, own_pid=pid) if mux else check_name_free(name, client))
    if export_reply and not mux:
        reap_transports(superseded_transports(name, client, pid))
    try:
        os.unlink(stale_marker_path(name))
    except OSError:
        pass
    entry = mirror_entry(raw, name, *client_box(client))
    pipe = endpoint_kind() == "pipe"
    helpers = load_roster()
    if pipe:
        path = helpers.local_endpoint(f"unimatrix-mirror:{name}", "win32")
        srv = _core_module("transport").PipeServer(path, pipe_handler(emit or (lambda buf: None)))
    else:
        os.makedirs(SOCKS, mode=0o700, exist_ok=True)
        path = f"{SOCKS}/unimatrix-{name}.sock"
        if os.path.exists(path):
            os.unlink(path)
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        os.chmod(path, 0o600)  # bind honours umask; other local users must not reach the far session
    entry_path = key_path = None
    try:
        our_ino = None
        if pipe:
            ps, domain = proc_start(pid), helpers.pid_domain("win32")
            if ps is None:
                raise OSError(f"cannot read the process start of pid {pid}")
            key_name = helpers.key_name(pid, path, "win32")
        else:
            our_ino = os.stat(path).st_ino
            srv.listen(8)
            # The harness compares procStart byte for byte: /proc ticks on Linux, padded-day lstart on macOS.
            ps = proc_start(pid)
            if ps is None:
                ps = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                                    capture_output=True, text=True, check=True,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
            domain, key_name = pid_domain(), key_file_name(pid, path)
        entry.update(pid=pid, procStart=ps, pidDomain=domain,
                     messagingSocketPath=path, unimatrixMirror=True, unimatrixClient=client)
        if our_ino is not None:
            entry["unimatrixSocketIno"] = our_ino
        if not os.environ.get("SSH_CONNECTION") and os.environ.get(DOOR_LABEL_ENV):
            entry[CLOUD_FIELD] = entry["unimatrixBox"] = client
        if export_reply:
            # This field is intentionally absent from MIRROR_FIELDS: only explicit mode
            # selection can opt in, never an untrusted registration payload.
            entry["unimatrixReplyInbox"] = True
        import time
        entry[_core_module("protocol").FAR_LIVE_AT_FIELD] = time.time() if now is None else now
        base = os.path.expanduser(SESS)
        entry_path = os.path.join(base, f"{pid}.{name_digest(name)}.json" if mux else f"{pid}.json")
        key_path = os.path.join(base, key_name)
        with open(entry_path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(entry, fh)
        key_payload = helpers.local_peer_key(
            key_body, entry["procStart"], entry["pidDomain"], *(("win32",) if pipe else ()))
        helpers.write_peer_key(key_path, key_payload)
    except BaseException:
        srv.close()
        for leaked in (path, entry_path, key_path):
            try:
                if leaked:
                    os.unlink(leaked)
            except OSError:
                pass
        raise
    m = Mirror(srv, path, our_ino, entry_path, key_path, entry, key_payload, helpers.write_peer_key)
    m.frame = {"name": name, "entry": raw, "key": key_body}
    return m


def _host_with_handover(serve_once) -> None:
    """Run `serve_once(handover, state)` until it returns None, handing each returned state to the new code."""
    handover = Handover()
    state = handover.take_state()
    handover.mark()
    try:
        while True:
            state = serve_once(handover, state)
            if state is None:
                return
            state = handover.hand_over(state)
    finally:
        handover.unmark()


def _inbox_state(pending, last, mirrors) -> dict:
    return {"pending": base64.b64encode(pending).decode(), "armed": last is not None, "mirrors": mirrors}


def _mirror_state(name, m) -> dict:
    """A socket mirror as JSON; its listening socket is detached and left open across an exec."""
    fd = m.srv.detach()
    os.set_inheritable(fd, True)
    return {"name": name, "fd": fd, "path": m.path, "ino": m.our_ino, "entry_path": m.entry_path,
            "key_path": m.key_path, "entry": m.entry, "key": m.key_payload}


def _restore_mirror(saved) -> "Mirror":
    """The `Mirror` around the same socket, entry file and key file; nothing is registered again."""
    srv = socket.socket(fileno=saved["fd"])
    srv.set_inheritable(False)
    return Mirror(srv, saved["path"], saved["ino"], saved["entry_path"], saved["key_path"], saved["entry"],
                  saved["key"], load_roster().write_peer_key)


HANDOVER_SETTLE_S = 0.05
HANDOVER_DRAIN_S = 5


async def _retire_for_handover(mirrors) -> None:
    """Retire pipe mirrors, waiting for the deliveries they already accepted."""
    import asyncio
    for m in mirrors:
        m.release()
    await asyncio.sleep(HANDOVER_SETTLE_S)  # trap: a just-completed accept has no task until the loop runs it
    for m in mirrors:
        m.srv.close()
    accepted = asyncio.all_tasks() - {asyncio.current_task()}
    if accepted:
        await asyncio.wait(accepted, timeout=HANDOVER_DRAIN_S)


def inbox(name, export_reply=False):
    if not valid_inbox_name(name):
        sys.exit("inbox: name must use 1-64 ASCII letters, digits, '_', '-', or interior single dots")
    check_inbox_host("inbox")
    release_on_sigterm()
    out = sys.stdout.buffer

    def header(state) -> tuple:
        if state.get("mirrors"):
            return None, None
        raw = json.loads(sys.stdin.readline())
        return raw, sys.stdin.readline().rstrip("\n")

    if endpoint_kind() == "pipe":
        import asyncio
        _host_with_handover(lambda handover, state: asyncio.run(serve_inbox_pipe(
            name, *header(state), sys.stdin.fileno(), out, export_reply, handover=handover, state=state)))
        return

    def once(handover, state) -> "dict | None":
        raw, key_body = header(state)
        m = (_restore_mirror(state["mirrors"][0]) if state.get("mirrors")
             else register_name(name, raw, key_body, export_reply=export_reply))
        try:
            after = serve(m.srv, sys.stdin.fileno(), out, name=name, mirror=m, handover=handover, state=state)
            if after is not None:
                after["mirrors"] = [_mirror_state(name, m)]
                m = None
            return after
        finally:
            if m is not None:
                m.release()

    _host_with_handover(once)


def _stdin_queue(stdin_fd, read=os.read):
    """Chunks of `stdin_fd` from a daemon thread (select cannot wait on a Windows pipe); b"" is EOF.

    The thread reads only while a `get()` is pending, so no read is outstanding at a handover."""
    import asyncio
    import threading
    loop, queue = asyncio.get_running_loop(), asyncio.Queue()
    asked = threading.Semaphore(0)

    def pump() -> None:
        while True:
            asked.acquire()
            try:
                chunk = read(stdin_fd, 65536)
            except OSError:
                chunk = b""
            loop.call_soon_threadsafe(queue.put_nowait, chunk)
            if not chunk:
                return
    threading.Thread(target=pump, daemon=True).start()

    class Feed:
        outstanding = False

        async def get(self) -> bytes:
            if not self.outstanding:
                self.outstanding = True
                asked.release()
            chunk = await queue.get()
            self.outstanding = False
            return chunk
    return Feed()


async def _next_chunk(queue, timeout) -> "bytes | None":
    """Next stdin chunk; None when `timeout` seconds pass first."""
    import asyncio
    try:
        return await asyncio.wait_for(queue.get(), timeout)
    except asyncio.TimeoutError:
        return None


async def serve_inbox_pipe(name, raw, key_body, stdin_fd, out, export_reply=False, lease=LEASE_SECONDS,
                           clock=None, read=os.read, handover=None, state=None) -> "dict | None":
    """`inbox` on a pipe endpoint: host one name until stdin EOF or the lease lapses.

    A handover retires the name once its accepted deliveries finish and returns the add frame the new
    code registers again (`raw` and `key_body` are then unused). A sender connecting in that gap gets a
    connect error, never a false success."""
    import time
    clock = clock or time.monotonic
    queue = _stdin_queue(stdin_fd, read)
    state = state or {}
    if state.get("mirrors"):
        raw, key_body = state["mirrors"][0]["entry"], state["mirrors"][0]["key"]
    m = register_name(name, raw, key_body, export_reply=export_reply, emit=_raw_emit(out, name))
    restored = base64.b64decode(state.get("pending", ""))
    last = clock() if state.get("armed") else None
    try:
        while True:
            if restored:
                chunk, restored = restored, b""
            else:
                chunk = await _next_chunk(queue, _lease_timeout(last, lease, clock))
                if not chunk:
                    return None
                if handover is not None and handover.due():
                    await _retire_for_handover([m])
                    return _inbox_state(chunk, last, [m.frame])
            beat = _heartbeat_seen(chunk, last, clock)
            last = beat or last
            if beat is not None:
                m.refresh_far_liveness(time.time())
    finally:
        m.retire()


def _emit_frame(out, name, frame=None, error=None):
    obj = {"name": name, "frame": frame} if error is None else {"name": name, "error": error}
    out.write(json.dumps(obj).encode() + b"\n")
    out.flush()


def _mux_apply(frame, mirrors, out, now=None):
    """Apply one add/drop/data frame from the near client to the `mirrors` table; an add stamps far-liveness."""
    if not isinstance(frame, dict):
        return
    op, name = frame.get("op"), frame.get("name")
    if op not in ("add", "drop", "data") or not valid_inbox_name(name):
        return
    if op == "data":
        return  # the near side has nothing to deliver to a mirror; inbox ignores stdin the same way
    if name in mirrors:
        mirrors.pop(name).retire()
    if op == "drop":
        return
    try:
        mirrors[name] = register_name(name, frame.get("entry"), str(frame.get("key") or ""), mux=True, now=now,
                                      emit=_wrap_line(name, out))
    except SystemExit as e:
        _emit_frame(out, name, error=str(e.code))
    except Exception as e:  # one name's bind/ps/write failure must not end the process hosting every name
        _emit_frame(out, name, error=f"{type(e).__name__}: {e}")


def _wrap_line(name, out):
    def emit(buf):
        for line in buf.splitlines():
            try:
                frame = json.loads(line)
            except ValueError:
                frame = line.decode("utf-8", "replace")
            try:
                _emit_frame(out, name, frame=frame)
            except OSError as exc:
                record_mirror_forward(name, line, frame, exc)
                raise
            record_mirror_forward(name, line, frame)
    return emit


def serve_mux(stdin_fd, out, lease=LEASE_SECONDS, clock=None, wall=None, handover=None,
              state=None) -> "dict | None":
    """Serve every registered name's socket and the add/drop frame stream; return at stdin EOF or lease lapse.

    Each heartbeat re-stamps far-liveness on every held mirror (`wall` is epoch seconds).
    Single-threaded: a sender that holds a connection open stalls every name and the frame stream.
    When `handover` is due at a stdin chunk, returns the state for the new code with every listening
    socket left open; `state` is such a return, and its chunk is applied before anything is read."""
    import time
    clock = clock or time.monotonic
    wall = wall or time.time
    state = state or {}
    mirrors = {s["name"]: _restore_mirror(s) for s in state.get("mirrors", [])}
    restored = base64.b64decode(state.get("pending", ""))
    pending, last = b"", clock() if state.get("armed") else None
    try:
        while True:
            socks = {m.srv: n for n, m in mirrors.items()}
            if restored:
                chunk, restored = restored, b""
            else:
                ready, _, _ = select.select([*socks, stdin_fd], [], [], _lease_timeout(last, lease, clock))
                if not ready:
                    return None
                if stdin_fd not in ready:
                    for srv in ready:
                        if srv in socks:
                            forward_one(srv, _wrap_line(socks[srv], out))
                    continue
                chunk = os.read(stdin_fd, 65536)
                if not chunk:
                    return None
                if handover is not None and handover.due():
                    held = [_mirror_state(n, m) for n, m in mirrors.items()]
                    mirrors.clear()
                    return _inbox_state(pending + chunk, last, held)
            beat = _heartbeat_seen(chunk, last, clock)
            last = beat or last
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for line in lines:
                try:
                    _mux_apply(json.loads(line), mirrors, out, now=wall())
                except ValueError:
                    continue
            if beat is not None:
                now = wall()
                for m in mirrors.values():
                    m.refresh_far_liveness(now)
    finally:
        for m in mirrors.values():
            m.retire()


async def serve_mux_pipe(stdin_fd, out, lease=LEASE_SECONDS, clock=None, wall=None, read=os.read,
                         handover=None, state=None) -> "dict | None":
    """`serve_mux` on a pipe endpoint: add/drop frames and pipe deliveries share one asyncio loop.

    A named pipe cannot move to another process and the pid in each entry changes, so a handover lets
    accepted deliveries finish, retires every name and returns the add frames for the new code to
    register again. A sender connecting in that gap gets a connect error, never a false success.

    trap: select cannot wait on a Windows pipe or stdin, so stdin is read on a thread and applied on the loop."""
    import time
    clock = clock or time.monotonic
    wall = wall or time.time
    queue = _stdin_queue(stdin_fd, read)
    state = state or {}
    restored = base64.b64decode(state.get("pending", ""))
    mirrors, pending, last = {}, b"", clock() if state.get("armed") else None
    try:
        for frame in state.get("mirrors", []):
            _mux_apply({"op": "add", **frame}, mirrors, out, now=wall())
        while True:
            if restored:
                chunk, restored = restored, b""
            else:
                chunk = await _next_chunk(queue, _lease_timeout(last, lease, clock))
                if not chunk:
                    return None
                if handover is not None and handover.due():
                    held = [m.frame for m in mirrors.values()]
                    await _retire_for_handover(list(mirrors.values()))
                    mirrors.clear()
                    return _inbox_state(pending + chunk, last, held)
            beat = _heartbeat_seen(chunk, last, clock)
            last = beat or last
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for line in lines:
                try:
                    _mux_apply(json.loads(line), mirrors, out, now=wall())
                except ValueError:
                    continue
            if beat is not None:
                now = wall()
                for m in mirrors.values():
                    m.refresh_far_liveness(now)
    finally:
        for m in mirrors.values():
            m.retire()


def inbox_mux() -> None:
    check_inbox_host("inbox-mux")
    release_on_sigterm()
    if endpoint_kind() == "pipe":
        import asyncio
        _host_with_handover(lambda handover, state: asyncio.run(serve_mux_pipe(
            sys.stdin.fileno(), sys.stdout.buffer, handover=handover, state=state)))
        return
    _host_with_handover(lambda handover, state: serve_mux(
        sys.stdin.fileno(), sys.stdout.buffer, handover=handover, state=state))


def receive_grant():
    """The engine's arrival check for a relayed grant; the engine is resolved lazily."""
    try:
        from coordinator_core.group_em import suite_grant
    except ImportError:
        return lambda env, peer: _receive_via_door({"envelope": env, "peer": peer}, wrap=False)
    return lambda env, peer: suite_grant.receive_relayed_grant(env, peer=peer)


def admission_spool(offset, read=None) -> dict:
    """The `admission-spool <offset>` mode's reply: this box's admission-spool lines past ``offset``.

    Same reply as the ``groupem.admission_spool_read`` op (``{"ok", "lines", "next_offset"}``); read-only.
    Never raises; ``{"ok": False, "reason"}`` when the engine cannot run.
    """
    try:
        if read is None:
            from coordinator_core.group_em.admission_spool import read_since as read
    except ImportError:
        return {"ok": False, "reason": "engine_unavailable"}
    try:
        return read(int(offset))
    except Exception as exc:
        return {"ok": False, "reason": f"admission_spool_failed:{type(exc).__name__}"}


def freshness(run=None, box_id=None) -> dict:
    """The `freshness` mode's reply: this box's klabauter clone freshness from the engine, resolved lazily.

    Runs ``run_freshness(do_fetch=True)``, whose ``apply_freshness`` may advance the clone: the verb
    widens the relay key past message delivery, like ``grant``/``revoke``/``keypin``, which also
    mutate far state. Never raises; ``{"ok": False, "reason"}`` when the engine cannot run, and
    ``{"ok": False, "reason": "refresh_failed", "result"}`` when an installer failed or verify did.
    """
    try:
        if run is None:
            from coordinator_core.ops.fleet.klabauter_freshness import run_freshness as run
        if box_id is None:
            from coordinator_core.group_em.box_registry import local_box_id
            box_id = local_box_id()
    except ImportError:
        return {"ok": False, "reason": "engine_unavailable"}
    try:
        result = run(do_fetch=True)
        verify = result.get("verify") if isinstance(result, dict) else None
        failed = bool(result.get("installer_errors")) if isinstance(result, dict) else False
        if failed or (isinstance(verify, dict) and verify.get("ok") is False):
            return {"ok": False, "reason": "refresh_failed", "result": result}
        return {"ok": True, "box_id": box_id, "result": result}
    except Exception as exc:
        return {"ok": False, "reason": f"freshness_failed:{type(exc).__name__}"}


def _scratch_roots() -> "list[Path]":
    """This checkout's scratch/ plus machine-local paths.scratch_root/<repo name> when that key is set."""
    repo = Path(__file__).resolve().parents[2]
    roots = [repo / "scratch"]
    try:
        from coordinator_core import machine_resolver
        configured = machine_resolver.registry_get("paths.scratch_root")
    except Exception:
        configured = None
    if configured:
        roots.append(Path(configured) / repo.name)
    return roots


def _codex_legs(root) -> "list[Path]":
    """Leg dirs under `root`: the parent of each `home` dir holding `codex` or `.codex`, at any depth."""
    legs = []
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            entries = [e for e in os.scandir(cur) if e.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for e in entries:
            if e.name == "home" and any(os.path.isdir(os.path.join(e.path, n)) for n in ("codex", ".codex")):
                if Path(cur) != root:
                    legs.append(Path(cur))
            elif e.name not in (".git", "node_modules"):
                stack.append(e.path)
    return legs


def reap_scratch(roots=None, reap=None, alive_under=None, remove=None) -> dict:
    """The `reap-scratch` mode's reply: {"ok", "killed", "removed"}; takes no caller input.

    Reaps codex processes under each codex-home leg dir in the scratch roots and removes a leg dir only when
    it killed something and no matching process survives. Never raises.
    """
    try:
        if reap is None:
            reap = _core_module("codex_reap").reap_codex_home
        alive_under = alive_under or _core_module("codex_reap").alive_under
        if remove is None:
            import shutil
            remove = shutil.rmtree
    except Exception as exc:
        return {"ok": False, "reason": f"reaper_unavailable:{type(exc).__name__}"}
    killed, removed, seen = [], [], set()
    try:
        for root in (_scratch_roots() if roots is None else roots):
            for leg in _codex_legs(Path(os.path.realpath(root))):
                if leg in seen:
                    continue
                seen.add(leg)
                gone = reap(leg)
                killed.extend(gone)
                if gone and not alive_under(leg):
                    remove(leg, ignore_errors=True)
                    if not leg.exists():
                        removed.append(str(leg))
    except Exception as exc:
        return {"ok": False, "reason": f"reap_failed:{type(exc).__name__}", "killed": killed, "removed": removed}
    return {"ok": True, "killed": killed, "removed": removed}


def receive_revoke():
    """The engine's arrival check for a relayed revoke; the engine is resolved lazily."""
    try:
        from coordinator_core.group_em import relayed_grant_peer
    except ImportError:
        return lambda env, peer: _receive_via_door(
            {"envelope": env, "peer": peer}, "groupem.suite_grant_revoke_receive", wrap=False)
    return lambda env, peer: relayed_grant_peer.receive_relayed_revoke(env, peer=peer)


def receive_keypin():
    """The engine's first-contact pin check, ``(box_id, key_b64, peer)``; resolved lazily."""
    try:
        from coordinator_core.group_em import relayed_grant_peer
    except ImportError:
        return lambda box_id, key_b64, peer: _receive_via_door(
            {"box_id": box_id, "key_b64": key_b64, "peer": peer}, "groupem.box_key_pin_from_peer", wrap=False)
    return relayed_grant_peer.receive_key_pin


def _receive_via_door(env, op="groupem.suite_grant_receive", wrap=True) -> dict:
    """Arrival check through the settings-home door; never raises.

    The forced command can run under a system python with no engine and no lib/ beside this copy.
    """
    try:
        home = _default_settings_home(os.environ.get("COORDINATOR_SETTINGS_HOME"))
        exe = home / "bin" / ("coordinator-invoke.exe" if os.name == "nt" else "coordinator-invoke")
        proc = subprocess.run([str(exe), op, json.dumps({"envelope": env} if wrap else env)],
                              capture_output=True, text=True, timeout=30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as exc:
        return {"ok": False, "reason": f"door_unavailable:{type(exc).__name__}"}
    try:
        data = json.loads(proc.stdout or "")
    except Exception:
        return {"ok": False, "reason": "door_bad_reply"}
    result = data.get("result") if isinstance(data, dict) else None
    return result if isinstance(result, dict) else {"ok": False, "reason": "door_bad_reply"}


def peer_arg(argv):
    """The box named by a leading `--peer <box>` argv pair of the forced command, or None."""
    return argv[1] if len(argv) >= 2 and argv[0] == "--peer" and valid_inbox_name(argv[1]) else None


def fold_box_id(name):
    """The box-identity fold of `box_registry.fold_box_id`, inlined: the forced command can run with no engine."""
    folded = name.lower()
    for suffix in (".local", "-lan"):
        if folded.endswith(suffix) and len(folded) > len(suffix):
            folded = folded[: -len(suffix)]
    return folded


_OPAQUE_ID_RE = re.compile(r"box-[0-9a-f]{8}")
_PEER_TAIL_RE = re.compile(r"\s--peer\s+(\S+)\s*$")


def _pinned_key_bodies(pin, path):
    """Key bodies of the managed `authorized_keys` lines at `path` whose forced command ends `--peer <pin>`."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return set()
    bodies = set()
    for raw in text.splitlines():
        body = managed_key_body(raw)
        cmd = _COMMAND_RE.search(raw) if body else None
        tail = _PEER_TAIL_RE.search(cmd.group(1)) if cmd else None
        if tail and tail.group(1) == pin:
            bodies.add(body)
    return bodies


def resolve_peer(peer, issuer_box, home=None, authorized_keys=None, run=None) -> "str | None":
    """The member box name `issuer_box` (a name or an opaque id) is accepted as under the `--peer` pin, else None.

    An opaque id that no signed row binds adds no claim to the login, so it reads as `peer` when `peer` is a
    member's name and that row binds no id of its own; the tag must still verify under that member's pinned key."""
    if not isinstance(peer, str) or not isinstance(issuer_box, str) or not issuer_box:
        return None
    if fold_box_id(peer) == fold_box_id(issuer_box):
        return peer
    try:
        path = authorized_keys or effective_authorized_keys(Path.home() / ".ssh" / "authorized_keys")[0]
        pinned = _pinned_key_bodies(peer, path)
        membership = load_membership()
        if membership is None:
            return None
        members = membership.verified_members(Path(home) if home is not None else settings_home(),
                                              **({"run": run} if run is not None else {}))
        row = membership.member_for_box_id(members, issuer_box)
        if row is None and _OPAQUE_ID_RE.fullmatch(issuer_box.lower()):
            own = next((m for m in members if fold_box_id(m["box"]) == fold_box_id(peer)), None)
            return own["box"] if own is not None and not own.get("box_id") else None
        if row is not None and pinned & set(membership.member_key_bodies(row)):
            return row["box"]
    except Exception:  # noqa: BLE001 -- an unreadable or unverifiable membership refuses
        pass
    return None


def peer_accepts(peer, issuer_box, home=None, authorized_keys=None, run=None):
    """True when `issuer_box` is accepted under the forced command's `--peer` pin; see `resolve_peer`."""
    return resolve_peer(peer, issuer_box, home, authorized_keys, run) is not None


def _read_envelope(line):
    try:
        env = json.loads(line)
    except ValueError:
        return None
    return env if isinstance(env, dict) else None


def revoke(args, line, receive=None, peer=None):
    """Hand the signed revoke envelope on `line` to the arrival check; return its reply dict.

    Refused before the engine sees it without a `peer` (`no_peer`), or when the argv grantee or the issuer
    box disagrees with the envelope."""
    if peer is None:
        return {"ok": False, "reason": "no_peer"}
    env = _read_envelope(line)
    if env is None:
        return {"ok": False, "reason": "bad_envelope"}
    member = resolve_peer(peer, env.get("issuer_box_id"))
    if member is None:
        return {"ok": False, "reason": "issuer_not_peer"}
    sid = str(env.get("grantee_session_id", ""))
    if args["grantee"] not in (sid, f'{env.get("grantee_box_id")}:{sid}'):
        return {"ok": False, "reason": "argv_mismatch:grantee"}
    return (receive or receive_revoke())(env, member)


def keypin(args, line, peer=None, receive=None) -> dict:
    """Pin the key on `line` (``{"box_id", "key_b64"}``) for the forced command's `peer`.

    Fails closed: no `peer` is `no_peer`; a claimed box the peer pin does not accept is `issuer_not_peer`.
    The key is pinned under the accepted member's box name, never the claimed one."""
    if peer is None:
        return {"ok": False, "reason": "no_peer"}
    body = _read_envelope(line)
    if body is None:
        return {"ok": False, "reason": "bad_envelope"}
    member = resolve_peer(peer, body.get("box_id"))
    if member is None:
        return {"ok": False, "reason": "issuer_not_peer"}
    claimed = fold_box_id(args["box_id"])
    if claimed != fold_box_id(member) and claimed != fold_box_id(body["box_id"]):
        return {"ok": False, "reason": "argv_mismatch:box_id"}
    return (receive or receive_keypin())(member, body.get("key_b64"), member)


def _receive_roll_call_reply() -> object:
    """The engine's ``groupem.roll_call_reply`` handler taking the params dict; resolved lazily."""
    try:
        from coordinator_core.ops.group_em_roll_call import _groupem_roll_call_reply
    except ImportError:
        return lambda params: _receive_via_door(params, "groupem.roll_call_reply", wrap=False)
    return _groupem_roll_call_reply


def roll_call_reply(line, peer=None, receive=None) -> dict:
    """Hand the roll-call reply object on `line` to the roll-call reply op; return its reply dict.

    Never raises. `forwarded_by` is always the forced command's `peer`: a payload's own `forwarded_by`
    and `origin_box` are dropped, so a member cannot route or sign the reply as another box."""
    if peer is None:
        return {"ok": False, "reason": "no_peer"}
    params = _read_envelope(line)
    if params is None:
        return {"ok": False, "reason": "bad_payload"}
    params = {k: v for k, v in params.items() if k not in ("forwarded_by", "origin_box")}
    params["forwarded_by"] = peer
    try:
        reply = (receive or _receive_roll_call_reply())(params)
    except Exception as exc:  # noqa: BLE001 -- contract: never raises
        return {"ok": False, "reason": f"roll_call_reply_failed:{type(exc).__name__}"}
    return reply if isinstance(reply, dict) else {"ok": False, "reason": "roll_call_reply_failed:bad_reply"}


def grant(args, line, receive=None, peer=None):
    """Hand the signed envelope on `line` to the arrival check; return its reply dict.

    The argv fields only restate the envelope: any disagreement is refused before the
    engine sees it, so argv can never widen what the issuer signed. The envelope's issuer box must be
    the forced command's `peer`; without one the grant is refused `no_peer`: the signature alone cannot
    tell two members apart.
    """
    if peer is None:
        return {"ok": False, "reason": "no_peer"}
    try:
        env = json.loads(line)
    except ValueError:
        env = None
    if not isinstance(env, dict):
        return {"ok": False, "reason": "bad_envelope"}
    member = resolve_peer(peer, env.get("issuer_box_id"))
    if member is None:
        return {"ok": False, "reason": "issuer_not_peer"}
    sid = str(env.get("grantee_session_id", ""))
    if args["grantee"] not in (sid, f'{env.get("grantee_box_id")}:{sid}'):
        return {"ok": False, "reason": "argv_mismatch:grantee"}
    if str(env.get("note", "")) != args["note"].strip():
        return {"ok": False, "reason": "argv_mismatch:note"}
    if args["repo"] is not None and env.get("scope_root") != args["repo"]:
        return {"ok": False, "reason": "argv_mismatch:repo"}
    try:
        issued = datetime.fromisoformat(str(env["issued_at"]).replace("Z", "+00:00"))
        expires = datetime.fromisoformat(str(env["expires_at"]).replace("Z", "+00:00"))
        if round((expires - issued).total_seconds()) != args["ttl"] * 60:
            return {"ok": False, "reason": "argv_mismatch:ttl"}
    except (KeyError, ValueError, TypeError):
        return {"ok": False, "reason": "bad_ttl"}
    return (receive or receive_grant())(env, member)


def settings_home() -> Path:
    env = os.environ.get("COORDINATOR_SETTINGS_HOME")
    return _default_settings_home(env if env and env.strip() else None)


MANIFEST = "MANIFEST.sha256"
MAX_DROP_BYTES = 8 << 30  # total member bytes one put may land; larger is refused too_large
MAX_DROP_FILES = 100000  # non-manifest members (files and dirs) one put may land; more is refused too_many_files
_MANIFEST_LINE_RE = re.compile(r"([0-9a-f]{64})  (.+)")


class DropError(Exception):
    """A put/get refusal; `args[0]` is the reason code in the reply."""


def _skipped(name):
    """AppleDouble sidecars, Finder metadata and the resource-fork tree never travel."""
    return name.startswith("._") or name == ".DS_Store" or name == "__MACOSX"


def _safe_rel(rel):
    """True for a relative, forward-slash path with no empty, dot or `..` component and no skipped name."""
    parts = rel.split("/")
    return bool(rel) and not rel.startswith("/") and "\\" not in rel and "\x00" not in rel and all(
        p not in ("", ".", "..") and not _skipped(p) for p in parts)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest_bytes(manifest):
    """The manifest text for {relpath: sha256}: one "<sha256>  <relpath>" line per file, sorted."""
    return "".join(f"{sha}  {rel}\n" for rel, sha in sorted(manifest.items())).encode("utf-8")


def iter_tree(src):
    """Yield ("dir"|"file", relpath, path) for everything pack sends from `src`; pack and the client's
    cap pre-check both walk through this, so they cannot diverge. Regular files and dirs only;
    AppleDouble, symlinks and a file named MANIFEST.sha256 are skipped."""
    src = Path(src)
    if src.is_file():
        yield "file", src.name, src
        return
    for root, dnames, fnames in os.walk(src):
        dnames[:] = sorted(d for d in dnames if not _skipped(d) and not os.path.islink(os.path.join(root, d)))
        rel_root = Path(root).relative_to(src).as_posix()
        for d in dnames:
            yield "dir", d if rel_root == "." else f"{rel_root}/{d}", Path(root, d)
        for f in sorted(fnames):
            path = Path(root, f)
            rel = f if rel_root == "." else f"{rel_root}/{f}"
            if _skipped(f) or rel == MANIFEST or path.is_symlink() or not path.is_file():
                continue
            yield "file", rel, path


def pack(src, out_fp):
    """Write `src` (a file, or a folder's contents) to `out_fp` as one uncompressed tar whose first
    member is MANIFEST.sha256. Regular files and dirs only; AppleDouble/.DS_Store/__MACOSX are
    skipped. Returns the {relpath: sha256} manifest."""
    import io
    import tarfile
    src = Path(src)
    files, dirs = [], []
    for kind, rel, path in iter_tree(src):
        (dirs if kind == "dir" else files).append(rel if kind == "dir" else (rel, path))
    manifest = {rel: _sha256_file(path) for rel, path in files}
    text = manifest_bytes(manifest)
    with tarfile.open(fileobj=out_fp, mode="w|") as tf:
        info = tarfile.TarInfo(MANIFEST)
        info.size = len(text)
        info.mtime = 0
        tf.addfile(info, io.BytesIO(text))
        for rel in dirs:
            tf.add(src / rel, arcname=rel, recursive=False)
        for rel, path in files:
            tf.add(path, arcname=rel, recursive=False)
    return manifest


def _parse_manifest(data):
    manifest = {}
    for line in data.decode("utf-8", "replace").splitlines():
        m = _MANIFEST_LINE_RE.fullmatch(line)
        if not m or not _safe_rel(m.group(2)) or m.group(2) == MANIFEST or m.group(2) in manifest:
            raise DropError("bad_manifest")
        manifest[m.group(2)] = m.group(1)
        if len(manifest) > MAX_DROP_FILES:
            raise DropError("too_many_files")
    return manifest


def _need_filter():
    """Python 3.11.0-3.11.3 has no tarfile.data_filter: refuse rather than extract unfiltered."""
    import tarfile
    if not hasattr(tarfile, "data_filter"):
        raise DropError("tarfile_filter_unavailable")


def unpack(in_fp, dest):
    """Extract the tar on `in_fp` into the new dir `dest` and verify it against its MANIFEST.sha256.

    Refuses (DropError) any member that is not a regular file or dir, an unsafe or AppleDouble name,
    a file absent from the manifest, a manifest line with no member, or a sha mismatch. Returns the
    manifest. The caller owns removing `dest` on failure."""
    import tarfile
    _need_filter()
    dest = Path(dest)
    manifest, seen, total = None, set(), 0
    try:
        tf = tarfile.open(fileobj=in_fp, mode="r|")
    except tarfile.TarError:
        raise DropError("bad_tar") from None
    with tf:
        try:
            for member in tf:
                if manifest is None:
                    if member.name != MANIFEST or not member.isreg() or member.size > 64 << 20:
                        raise DropError("manifest_not_first")
                    raw = tf.extractfile(member).read()
                    manifest = _parse_manifest(raw)
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / MANIFEST).write_bytes(raw)
                    continue
                if not (member.isreg() or member.isdir()):
                    raise DropError("bad_member_type")
                if not _safe_rel(member.name) or member.name in seen:
                    raise DropError("bad_member_name")
                if member.isreg() and member.name not in manifest:
                    raise DropError("extra_file")
                total += member.size if member.isreg() else 0
                if total > MAX_DROP_BYTES:
                    raise DropError("too_large")
                if len(seen) >= MAX_DROP_FILES:
                    raise DropError("too_many_files")
                seen.add(member.name)
                tf.extract(member, dest, filter="data")
        except tarfile.TarError:
            raise DropError("bad_tar") from None
    if manifest is None:
        raise DropError("manifest_not_first")
    if not manifest:
        raise DropError("empty_drop")
    for rel, sha in manifest.items():
        path = dest / rel
        if rel not in seen or path.is_symlink() or not path.is_file():
            raise DropError("missing_file")
        if _sha256_file(path) != sha:
            raise DropError("sha_mismatch")
    return manifest


def _drop_reply(root, manifest):
    return {"ok": True, "files": len(manifest), "bytes": sum(os.path.getsize(root / rel) for rel in manifest),
            "manifest_sha256": hashlib.sha256(manifest_bytes(manifest)).hexdigest()}


def load_membership():
    """The membership library beside this relay, loaded by path; None when it is not vendored here."""
    import importlib.util
    path = Path(__file__).with_name("unimatrix-membership.py")
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("unimatrix_membership", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_KEY_TYPES = r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-\S+|sk-\S+)"
_COMMAND_RE = re.compile(r'command="((?:[^"\\]|\\.)*)"')
_KEY_RE = re.compile(rf"\s{_KEY_TYPES}\s+(\S+)")


def managed_key_body(line):
    """Key body of an authorized_keys line whose forced command names this relay; None for any other line."""
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    cmd = _COMMAND_RE.search(text)
    if not cmd or not any(s in cmd.group(1) for s in ("unimatrix-relay.py", "unimatrix-file-relay.py")):
        return None
    key = _KEY_RE.search(text, cmd.end())
    return key.group(1) if key else None


HOMEBREW_PYTHONS = ("/opt/homebrew/bin/python3", "/usr/local/bin/python3")  # literal: the relay must run without lib/ beside it
PIN_KEY = "unimatrix.python"
_PIN_UNREAD = object()
_PIN_CACHE = {}


def _place_engine() -> None:
    """Put the engine on sys.path when lib/ sits beside this script; callers fall back when it does not."""
    try:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import ensure_engine_on_path
    except ImportError:
        return
    ensure_engine_on_path(__file__)


def _pin_value():
    """The machine-local `unimatrix.python` value when it names a file, else None; one read per settings home."""
    home = str(settings_home())
    if home not in _PIN_CACHE:
        reader = settings_home() / "bin" / "_machine_local.py"
        val = None
        if reader.is_file():
            _place_engine()
            try:
                from coordinator_core import machine_local_spawn

                raw, ok = machine_local_spawn.get(str(reader), PIN_KEY)
                val = os.path.expanduser(raw.strip()) if ok and raw and raw.strip() else None
            except Exception:  # no engine on this box: the pin reads as unset
                val = None
        _PIN_CACHE[home] = val if val and os.path.isfile(val) else None
    return _PIN_CACHE[home]


def forced_command_interpreter(pin_value=_PIN_UNREAD):
    """The interpreter the forced command runs: the `unimatrix.python` pin, else a Homebrew python3 on
    darwin (sshd's PATH python3 there is the CLT stub), else the console python; `sys.executable` last."""
    if pin_value is _PIN_UNREAD:
        pin_value = _pin_value()
    lib = Path(__file__).resolve().parent / "lib" / "python_interp.py"
    if lib.is_file():
        found = _load_sibling("lib/python_interp.py", "unimatrix_relay_python_interp").unimatrix_python(
            pin_value, homebrew=HOMEBREW_PYTHONS)
    elif pin_value:
        found = pin_value
    elif sys.platform == "darwin":
        found = next((p for p in HOMEBREW_PYTHONS if os.path.isfile(p) and (os.name == "nt" or os.access(p, os.X_OK))), None)
    else:
        found = None
    return found or sys.executable


def relay_line(key_body, box, pin_value=_PIN_UNREAD):
    """The restrict line for `key_body` with this copy's interpreter and path, quoted as the installer does.

    `--peer <box>` pins the calling member into the forced command."""
    interp = forced_command_interpreter(pin_value)
    parts = [f'\\"{p}\\"' if " " in p else p for p in (interp, str(Path(__file__).resolve()))]
    parts += ["--peer", box]
    return f'restrict,command="{" ".join(parts)}" ssh-ed25519 {key_body} unimatrix'


def load_file_relay_line():
    """`file_line` of the file-relay script beside this relay; None when it is not vendored here."""
    import importlib.util
    path = Path(__file__).with_name("unimatrix-file-relay.py")
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("unimatrix_file_relay_lines", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.file_line


def windows_admin() -> bool:
    """True when this process is elevated: the only state that can write the administrators file."""
    if sys.platform != "win32":
        return False
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def windows_admin_member() -> bool:
    """True when the account is in Administrators, elevated or not.

    sshd's `Match Group administrators` keys off membership; IsUserAnAdmin is False for the filtered token
    of a non-elevated administrator, so the TokenElevationType (3 = limited) is read as well."""
    if windows_admin():
        return True
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes
    k32, adv = ctypes.windll.kernel32, ctypes.windll.advapi32
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    token = wintypes.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        return False
    kind, size = wintypes.DWORD(), wintypes.DWORD()
    ok = adv.GetTokenInformation(token, 18, ctypes.byref(kind), ctypes.sizeof(kind), ctypes.byref(size))  # TokenElevationType
    k32.CloseHandle(token)
    return bool(ok) and kind.value == 3


def default_programdata() -> Path:
    return Path(os.environ.get("ProgramData") or Path(os.environ.get("SystemDrive", "C:") + os.sep) / "ProgramData")


def sshd_admin_keys_file(sshd_config=None, programdata=None) -> Path | None:
    """The AuthorizedKeysFile of an active `Match Group administrators` block of sshd_config; None when absent.

    sshd takes the first value of a keyword, so the first AuthorizedKeysFile inside the block wins;
    `__PROGRAMDATA__` expands to `programdata`. A relative path is ignored (sshd resolves it against the home)."""
    programdata = Path(programdata) if programdata else default_programdata()
    sshd_config = Path(sshd_config) if sshd_config else programdata / "ssh" / "sshd_config"
    try:
        lines = sshd_config.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    in_block = False
    for raw in lines:
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        key, _, rest = text.replace("=", " ", 1).partition(" ") if "=" in text.split()[0] else text.partition(" ")
        key, rest = key.lower(), rest.strip()
        if key == "match":
            crit = rest.split(None, 2)
            in_block = len(crit) == 2 and crit[0].lower() == "group" and "administrators" in crit[1].lower().split(",")
        elif in_block and key == "authorizedkeysfile" and rest:
            value = rest.split('"')[1] if rest.startswith('"') and rest.count('"') >= 2 else rest.split()[0]
            value = value.replace("__PROGRAMDATA__", str(programdata))
            return Path(value) if Path(value).is_absolute() or value[:1] in "/\\" or value[1:2] == ":" else None
    return None


def effective_authorized_keys(user_file, is_admin=windows_admin_member, sshd_config=None, programdata=None) -> tuple[Path, bool]:
    """(path, is_admin_file): the file sshd reads for this account.

    An administrator whose sshd_config carries an active `Match Group administrators` AuthorizedKeysFile
    is served that file and never `user_file`; everyone else is served `user_file`."""
    if is_admin():
        admin = sshd_admin_keys_file(sshd_config, programdata)
        if admin is not None:
            return admin, True
    return Path(user_file), False


def lock_admin_keys_acl(path) -> None:
    """Protected DACL of SYSTEM and Administrators only, via advapi32; sshd ignores the file otherwise. Windows only."""
    import ctypes
    from ctypes import wintypes
    adv, k32 = ctypes.windll.advapi32, ctypes.windll.kernel32
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    adv.GetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
                                              ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    adv.SetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
                                          ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    adv.SetNamedSecurityInfoW.restype = wintypes.DWORD
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    sd = ctypes.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:P(A;;FA;;;SY)(A;;FA;;;BA)", 1, ctypes.byref(sd), None):
        raise ctypes.WinError()
    try:
        present, defaulted, dacl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
        if not adv.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
            raise ctypes.WinError()
        # SE_FILE_OBJECT, DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
        err = adv.SetNamedSecurityInfoW(str(path), 1, 0x00000004 | 0x80000000, None, None, dacl, None)
        if err:
            raise ctypes.WinError(err)
    finally:
        k32.LocalFree(sd)


def admin_keys_remediation() -> str:
    """The command that finishes the admin-file reconcile once run from an elevated shell."""
    return f'"{sys.executable}" "{Path(__file__).resolve()}" reconcile-keys'


def reconcile_authorized_keys(members, path, membership, is_admin=windows_admin_member, listed=frozenset(),
                              unenrolled=None, sshd_config=None, programdata=None, acl_lock=None, report=None) -> str:
    """Make the relay-managed lines of the file sshd reads equal the generated lines for `members`.

    That file is `path`, or for an administrator under `Match Group administrators` the AuthorizedKeysFile
    of sshd_config (`effective_authorized_keys`); `report["keys_file"]` names it when it is the administrators file.
    Only lines whose forced command names unimatrix-relay.py are touched; every other line keeps its
    exact bytes. A managed line already equal to its generated line stays in place; a stale pin of a
    member key is regenerated; a line for a key in `listed` (key bodies a prior snapshot listed) that
    `members` omits is dropped (a revocation). A managed line for any other key was never enrolled: it
    is kept byte-for-byte and its key body is appended to `unenrolled` when given.
    The administrators file is rewritten in place, never replaced, so its ACL survives; a file created
    here gets `acl_lock` (SYSTEM and Administrators only) before any key lands in it.
    Returns unchanged | updated | admin_keys_unwritable (not elevated: nothing written). On updated,
    `report["changed"]` is `key_file_changes` of the file, plus its path as `file`.
    """
    path, via_admin = effective_authorized_keys(path, is_admin, sshd_config, programdata)
    if report is not None and via_admin:
        report["keys_file"] = str(path)
    try:
        return _reconcile_file(members, path, membership, listed, unenrolled, via_admin, acl_lock, report)
    except OSError:
        if via_admin:
            return "admin_keys_unwritable"
        raise


def key_file_changes(old, new) -> dict:
    """{"boxes", "added", "removed"} from `old` to `new` of an authorized_keys file.

    Lines are counted as a multiset without line ends; `boxes` are the sorted `--peer` names of the relay-managed
    lines among those added or removed. No part of a key is returned."""
    before, after = Counter(old.splitlines()), Counter(new.splitlines())
    added, removed = after - before, before - after
    boxes = set()
    for line in (*added, *removed):
        tail = _PEER_TAIL_RE.search(_COMMAND_RE.search(line).group(1)) if managed_key_body(line) else None
        if tail:
            boxes.add(tail.group(1))
    return {"boxes": sorted(boxes), "added": sum(added.values()), "removed": sum(removed.values())}


def key_file_detail(changes) -> str:
    """The one sentence of an `authorized_keys` event for a reader."""
    added = changes["added"]
    text = f"{added} {'line' if added == 1 else 'lines'} added, {changes['removed']} removed"
    return text + (f" for {', '.join(changes['boxes'])}" if changes["boxes"] else "")


def _tell_key_file(home, notifier, epoch, report) -> None:
    """One `authorized_keys` event when the reconcile that filled `report` changed the file."""
    changed = report.get("changed")
    if not changed:
        return
    try:
        notifier(home, {"kind": "authorized_keys", "epoch": epoch, **changed, "detail": key_file_detail(changed)})
    except OSError as ex:  # the file is written: a log that cannot be must not fail the sync
        print(f"unimatrix-relay: authorized_keys changed and the event was not logged: {ex}", file=sys.stderr)


def _reconcile_file(members, path, membership, listed, unenrolled, via_admin, acl_lock, report=None) -> str:
    want = {}
    for body, line in membership.member_lines(members, relay_line, load_file_relay_line()):
        want[body] = line
    path = Path(path)
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    out, kept = [], set()
    for raw in old.splitlines(keepends=True):
        body = managed_key_body(raw)
        if body is None:
            out.append(raw)
        elif body not in want and body not in listed:
            out.append(raw)
            if unenrolled is not None and body not in unenrolled:
                unenrolled.append(body)
        elif body in want and body not in kept and raw.rstrip("\r\n") == want[body]:
            kept.add(body)
            out.append(raw)
    if out and not out[-1].endswith("\n"):
        out[-1] += "\n"
    out += [line + "\n" for body, line in want.items() if body not in kept]
    new = "".join(out)
    if new == old:
        return "unchanged"
    if via_admin:
        # os.replace would swap the protected SYSTEM+Administrators DACL for the temp file's inherited one.
        if not path.exists():
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
            try:
                (acl_lock or lock_admin_keys_acl)(path)
            except OSError:
                path.unlink(missing_ok=True)
                raise
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(new)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(new, encoding="utf-8", newline="\n")
            if os.name == "posix":
                os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    if report is not None:
        report["changed"] = {**key_file_changes(old, new), "file": str(path)}
    return "updated"


def membership_get(home, membership):
    """(snapshot line, base64 sig line) of the held snapshot, or None when none is held. Never verifies or signs."""
    snap, sig = membership.load_snapshot(home)
    if snap is None:
        return None
    return membership.canonical_bytes(snap).decode("ascii"), base64.b64encode(sig).decode("ascii")


def _pin_pinless_receiver(home, snap, sig, pin_line, membership, notifier, run):
    """Write the pushed pin only when this box holds none and `snap` verifies against it; else do nothing.

    Verification precedes the write, so a snapshot the pushed pin does not vouch for leaves no pin file.
    Raises MembershipError (after a `refused` event) when the pushed pin cannot vouch for `snap`."""
    if not pin_line.strip() or membership.load_pin(home) is not None:
        return
    try:
        held, _ = membership.load_snapshot(home)
        membership.verify_snapshot(snap, sig, pin_line.strip(), held=held, run=run)
        fp = membership.fingerprint(pin_line)
    except membership.MembershipError as ex:
        notifier(home, {"kind": "refused", "epoch": snap.get("epoch"), "detail": f"pushed pin: {ex}"[:160]})
        raise
    membership.write_pin(home, pin_line)
    notifier(home, {"kind": "pinned", "epoch": snap.get("epoch"), "detail": f"signer pin {fp} adopted from a verified push"})


def membership_put(home, snapshot_line, sig_line, membership, authorized_keys, notifier=None,
                   is_admin=windows_admin_member, run=subprocess.run, pin_line="", sshd_config=None,
                   programdata=None, acl_lock=None):
    """Verify and adopt a pushed snapshot, then reconcile authorized_keys; return the reply dict.

    The pin and the epoch gate inside `membership.adopt` are the only defence: a refusal (bad
    signature, replayed epoch, fork, no pin, malformed input) appends one `refused` event and changes
    nothing. A non-empty `pin_line` pins a pinless receiver, and only when the snapshot verifies
    against it; a receiver already holding a pin ignores it. The relay never signs."""
    notifier = notifier or membership.notify
    try:
        snap = json.loads(snapshot_line)
        sig = base64.b64decode(sig_line.strip(), validate=True)
        if not isinstance(snap, dict) or not sig:
            raise ValueError("snapshot or signature empty")
    except ValueError as ex:
        notifier(home, {"kind": "refused", "detail": f"malformed push: {type(ex).__name__}"})
        return {"ok": False, "reason": "malformed"}
    try:
        prior, _ = membership.load_snapshot(home)
        try:
            listed = ({b for m in prior["members"]
                       for b in (*membership.member_key_bodies(m), *([m["file_pub"].split()[1]] if "file_pub" in m else []))}
                      if prior else set())
        except (KeyError, IndexError, TypeError, AttributeError):
            listed = set()
        _pin_pinless_receiver(home, snap, sig, pin_line, membership, notifier, run)
        members = membership.adopt(home, snap, sig, notifier=notifier, run=run)
    except membership.MembershipError as ex:
        return {"ok": False, "reason": f"refused: {ex}"[:200]}
    unenrolled = []
    report = {}
    result = reconcile_authorized_keys(members, authorized_keys, membership, is_admin, listed, unenrolled,
                                       sshd_config, programdata, acl_lock, report)
    _tell_key_file(home, notifier, snap["epoch"], report)
    for body in unenrolled:
        notifier(home, {"kind": "unenrolled", "epoch": snap["epoch"], "detail": f"relay line kept, key {body[:24]} not in any snapshot"})
    return _reconcile_reply(home, notifier, snap["epoch"], result, report)


def _reconcile_reply(home, notifier, epoch, result, report):
    """The put reply; an unwritable administrators file is logged and named with its remediation, never silent."""
    reply = {"ok": True, "epoch": epoch, "authorized_keys": result}
    if "keys_file" in report:
        reply["keys_file"] = report["keys_file"]
    if result == "admin_keys_unwritable":
        reply["admin_keys_unwritable"] = {"path": report.get("keys_file"), "remediation": admin_keys_remediation()}
        notifier(home, {"kind": "admin_keys_unwritable", "epoch": epoch,
                        "detail": f"{report.get('keys_file')} not writable; elevated shell: {admin_keys_remediation()}"[:200]})
    return reply


def reconcile_keys_cli(home, membership, authorized_keys, notifier=None, **kw):
    """`reconcile-keys`: reconcile the effective keys file from the held snapshot; run elevated to write the administrators file."""
    notifier = notifier or membership.notify
    snap, _ = membership.load_snapshot(home)
    if snap is None:
        return {"ok": False, "reason": "no membership snapshot held"}
    report = {}
    result = reconcile_authorized_keys(membership.verified_members(home), authorized_keys, membership,
                                       report=report, **kw)
    _tell_key_file(home, notifier, snap["epoch"], report)
    return _reconcile_reply(home, notifier, snap["epoch"], result, report)


GIB = 1024 ** 3


def _ram_windows():
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(MemoryStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None, None
    return status.ullTotalPhys, status.ullAvailPhys


def _ram_linux():
    fields = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            fields[key] = int(parts[0]) * 1024
    total = fields.get("MemTotal")
    return total, fields.get("MemAvailable", fields.get("MemFree"))


def _ram_darwin() -> tuple:
    total = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True,
                               timeout=3, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip())
    vm = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=3,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    page = re.search(r"page size of (\d+) bytes", vm)
    size = int(page.group(1)) if page else 4096
    pages = 0
    # What a program can have without compressing another's memory, as `host_sampler._darwin_avail_pages`.
    for label in ("Pages free", "File-backed pages", "Pages purgeable"):
        match = re.search(rf"{label}:\s+(\d+)", vm)
        pages += int(match.group(1)) if match else 0
    return total, pages * size


def _gpu_cmd(argv):
    out = subprocess.run(argv, capture_output=True, text=True, timeout=3,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return out.stdout if out.returncode == 0 else ""


def _gpu_windows():
    out = _gpu_cmd(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
    return out.splitlines()[0].strip() if out.strip() else None


def _gpu_darwin():
    for line in _gpu_cmd(["system_profiler", "SPDisplaysDataType"]).splitlines():
        if "Chipset Model:" in line:
            return line.split(":", 1)[1].strip()
    return None


def _gpu_linux():
    out = _gpu_cmd(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
    if out.strip():
        return out.splitlines()[0].strip()
    for line in _gpu_cmd(["lspci"]).splitlines():
        if re.search(r"VGA compatible|3D controller|Display controller", line):
            return line.split(": ", 1)[-1].strip()
    return None


def _safe(probe):
    try:
        return probe()
    except Exception:
        return None


_TOP_CPU_N = 5
_PS_TIMEOUT_S = 5
_WIN_SAMPLE_GAP_S = 0.1
_WIN_SAMPLE_REUSE_S = 5.0
_win_last = {"at": 0.0, "value": None}


def _win_cpu_times() -> tuple:
    """(idle, total) 100ns ticks across all cores via GetSystemTimes."""
    import ctypes
    from ctypes import wintypes
    idle, kern, user = (wintypes.FILETIME() for _ in range(3))
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
        raise OSError("GetSystemTimes failed")

    def ticks(ft) -> int:
        return (ft.dwHighDateTime << 32) | ft.dwLowDateTime
    return ticks(idle), ticks(kern) + ticks(user)


def _win_proc_times() -> dict:
    """{pid: (exe name, kernel+user 100ns ticks)} via a Toolhelp snapshot and GetProcessTimes."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    out = {}
    if snap in (None, ctypes.c_void_p(-1).value):
        return out
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(entry))
        while ok:
            handle = k32.OpenProcess(0x1000, False, entry.th32ProcessID)
            if handle:
                try:
                    c, e, kern, user = (wintypes.FILETIME() for _ in range(4))
                    if k32.GetProcessTimes(handle, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kern), ctypes.byref(user)):
                        used = ((kern.dwHighDateTime << 32) | kern.dwLowDateTime) + ((user.dwHighDateTime << 32) | user.dwLowDateTime)
                        out[entry.th32ProcessID] = (entry.szExeFile, used)
                finally:
                    k32.CloseHandle(handle)
            ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(entry))
    finally:
        k32.CloseHandle(ctypes.c_void_p(snap))
    return out


def _win_load(cpu_times=None, proc_times=None, sleep=None, now=None) -> dict:
    """Two samples over one short gap: {cpu_pct, top_cpu}. Reused for a few seconds so both readers share one gap."""
    import time
    clock = now or time.monotonic
    if _win_last["value"] is not None and clock() - _win_last["at"] < _WIN_SAMPLE_REUSE_S:
        return _win_last["value"]
    cpu_times, proc_times = cpu_times or _win_cpu_times, proc_times or _win_proc_times
    idle0, total0 = cpu_times()
    procs0 = proc_times()
    (sleep or time.sleep)(_WIN_SAMPLE_GAP_S)
    idle1, total1 = cpu_times()
    procs1 = proc_times()
    span = total1 - total0
    cpu_pct = round(max(0.0, min(100.0, (1 - (idle1 - idle0) / span) * 100.0)), 1) if span > 0 else None
    cores = os.cpu_count() or 1
    rows = []
    for pid, (comm, used) in procs1.items():
        before = procs0.get(pid)
        if before and span > 0:
            rows.append({"pid": pid, "comm": comm, "pcpu": round((used - before[1]) / span * cores * 100.0, 1),
                         "session": None, "repo": None})
    top = sorted(rows, key=lambda r: r["pcpu"], reverse=True)[:_TOP_CPU_N]
    value = {"cpu_pct": cpu_pct, "top_cpu": top}
    _win_last.update(at=clock(), value=value)
    return value


def _read_cpu_pct() -> float | None:
    _place_engine()
    try:
        from coordinator_core.group_em import capacity_probe
    except ImportError:
        if sys.platform == "win32":
            return _win_load()["cpu_pct"]
        if not hasattr(os, "getloadavg"):
            return None
        return round(min(os.getloadavg()[0] / (os.cpu_count() or 1), 1.0) * 100.0, 1)
    return capacity_probe.read_cpu_pct()


def _read_load5() -> float | None:
    _place_engine()
    try:
        from coordinator_core.group_em import box_load
    except ImportError:
        return round(os.getloadavg()[1], 2) if hasattr(os, "getloadavg") else None
    return box_load.read_load5()


def _ps_top_cpu(out: str) -> list:
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            rows.append({"pid": int(parts[0]), "comm": parts[3].strip(), "pcpu": float(parts[2]),
                         "session": None, "repo": None})
        except ValueError:
            continue
    return sorted(rows, key=lambda r: r["pcpu"], reverse=True)[:_TOP_CPU_N]


def _read_top_cpu() -> list:
    _place_engine()
    try:
        from coordinator_core.group_em import capacity_probe
    except ImportError:
        if sys.platform == "win32":
            return _win_load()["top_cpu"]
        proc = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pcpu=,comm="], capture_output=True, text=True,
                              timeout=_PS_TIMEOUT_S, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return _ps_top_cpu(proc.stdout)
    return capacity_probe._top_cpu()


def _read_engine_sample() -> dict:
    """trap: raises (ImportError on a box without the engine) so the caller can report the cause."""
    _place_engine()
    from coordinator_core.group_em import fleet_live
    return fleet_live.sample_local()


_SAMPLE_ERROR_MAX = 200


def _engine_sample_error(row: dict, exc: "Exception | None") -> "str | None":
    if exc is not None:
        lines = (_safe(lambda: str(exc)) or "").splitlines()
        message = f"{type(exc).__name__}: {lines[0] if lines else ''}"
    else:
        missing = [name for name in ("ability", "growth") if row.get(name) is None]
        if not missing:
            return None
        message = f"engine sample lacks {', '.join(missing)}"
    sha = _safe(lambda: engine_fields()["engine_sha"])
    engine = f" (engine {sha[:12]})" if sha else ""
    return message[:_SAMPLE_ERROR_MAX - len(engine)] + engine


def probe_specs(platform=None) -> dict:
    """This box's RAM, CPU, GPU and load as one record; any field the OS will not give is None (top_cpu: []).
    ``gpus``, ``growth`` and ``ability`` come from the engine and are None without it."""
    platform = platform or sys.platform
    ram = {"win32": _ram_windows, "darwin": _ram_darwin}.get(platform, _ram_linux)
    gpu = {"win32": _gpu_windows, "darwin": _gpu_darwin}.get(platform, _gpu_linux)
    failure = None
    try:
        row = _read_engine_sample()
    except Exception as exc:  # noqa: BLE001 - the cause is reported, the rest of the reply stands
        row, failure = None, exc
    row = row if isinstance(row, dict) else {}
    if row.get("ram_total_mb") and row.get("ram_free_mb") is not None:
        total, available = row["ram_total_mb"] * GIB / 1024, row["ram_free_mb"] * GIB / 1024
    else:
        total, available = _safe(ram) or (None, None)
    return {
        "box": local_box(),
        "os": {"win32": "Windows", "darwin": "Darwin"}.get(platform, "Linux"),
        "ram_gb": round(total / GIB, 1) if total else None,
        "ram_available_gb": round(available / GIB, 1) if available else None,
        "cpu_cores": os.cpu_count(),
        "cpu_pct": _safe(_read_cpu_pct),
        "load5": _safe(_read_load5),
        # The row already holds the one process listing; a second would start another `ps`.
        "top_cpu": (row["top_cpu"] if "top_cpu" in row else _safe(_read_top_cpu)) or [],
        "gpu": _safe(gpu),
        "gpus": row.get("gpus"),
        "growth": row.get("growth"),
        "ability": row.get("ability"),
        "engine_sample_error": _engine_sample_error(row, failure),
        "sampled_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def main() -> None:
    # An sshd forced command may start with no env at all (administrators_authorized_keys, cmd.exe
    # default shell): pin the settings home before any roster helper or child reads it strictly.
    os.environ.setdefault("COORDINATOR_SETTINGS_HOME", str(settings_home()))
    try:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import ensure_engine_on_path

        ensure_engine_on_path(__file__)
    except ImportError:  # a receiving-box copy carries no lib/; the engine resolves lazily
        pass
    if sys.argv[1:] == ["reconcile-keys"] and not os.environ.get("SSH_ORIGINAL_COMMAND"):
        membership = load_membership()
        if membership is None:
            sys.exit("membership library not vendored beside the relay")
        reply = reconcile_keys_cli(settings_home(), membership, Path.home() / ".ssh" / "authorized_keys")
        print(json.dumps(reply))
        sys.exit(0 if reply.get("ok") is True and reply.get("authorized_keys") != "admin_keys_unwritable" else 1)
    parsed = parse_mode(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    if parsed is None:
        sys.exit("usage: roster | capabilities | specs | send <pid> | send-batch <pid> | send-to <pid> <digest> | send-named <pid> <digest> <name-digest> | send-session <pid> <digest> <name-digest> <session-id> | receipts <session-id|name|ref|pid> <since> | inbox <name> | inbox-mux | reply-inbox <name> | source | "
                 "grant <grantee> <note> <ttl> <repo> | revoke <grantee> | keypin <box_id> | roll-call-reply | freshness | reap-scratch | admission-spool <offset> | membership get | membership put; the verb comes from SSH_ORIGINAL_COMMAND")
    mode, arg = parsed
    _PEER["box"] = peer_arg(sys.argv[1:])
    if mode == "membership":
        membership = load_membership()
        if membership is None:
            sys.exit("membership library not vendored beside the relay")
        home = settings_home()
        if arg == "get":
            held = membership_get(home, membership)
            if held is None:
                sys.exit("no membership snapshot held")
            print(held[0])
            print(held[1])
            return
        reply = membership_put(home, sys.stdin.readline(), sys.stdin.readline(), membership,
                               Path.home() / ".ssh" / "authorized_keys", pin_line=sys.stdin.readline())
        print(json.dumps(reply))
        sys.exit(0 if reply.get("ok") is True else 1)
    if mode in ("grant", "revoke", "keypin"):
        peer = peer_arg(sys.argv[1:])
        line = sys.stdin.readline()
        if mode == "grant":
            reply = grant(arg, line, peer=peer)
        elif mode == "revoke":
            reply = revoke(arg, line, peer=peer)
        else:
            reply = keypin(arg, line, peer=peer)
        print(json.dumps(reply))
        sys.exit(0 if reply.get("ok") is True else 1)
    if mode == "roll-call-reply":
        reply = roll_call_reply(sys.stdin.readline(), peer=peer_arg(sys.argv[1:]))
        print(json.dumps(reply))
        sys.exit(0 if reply.get("ok") is True else 1)
    if mode == "freshness":
        reply = freshness()
        print(json.dumps(reply))
        sys.exit(0 if reply.get("ok") is True else 1)
    if mode == "admission-spool":
        reply = admission_spool(arg)
        print(json.dumps(reply))
        sys.exit(0 if reply.get("ok") is True else 1)
    if mode == "reap-scratch":
        reply = reap_scratch()
        print(json.dumps(reply))
        sys.exit(0 if reply.get("ok") is True else 1)
    if mode == "mirror-stale":
        print(json.dumps(mark_stale(*arg)))
    elif mode == "send-mux-v1":
        send_mux(sys.stdin.buffer, sys.stdout.buffer)
    elif mode == "capabilities":
        print(json.dumps({"ok": True, "capabilities": CAPABILITIES, "relay_sha": relay_sha(), "handover": 1}))
    elif mode == "roster":
        roster(mirrors=arg == "mirrors")
    elif mode == "specs":
        print(json.dumps(probe_specs()))
    elif mode == "receipts":
        print(json.dumps(receipts(*arg)))
    elif mode == "send":
        send(arg)
    elif mode == "send-batch":
        send_batch(arg)
    elif mode in ("send-to", "send-named", "send-session"):
        send_batch(*arg)
    elif mode == "source":
        # Far boxes vendor this relay; serving our own text keeps syncs off the full-shell key.
        sys.stdout.buffer.write(Path(__file__).read_bytes())
    elif mode == "inbox-mux":
        inbox_mux()
    else:
        inbox(arg, export_reply=mode == "reply-inbox")


if __name__ == "__main__":
    if _switched_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    if any(_a in ("-h", "--help") for _a in sys.argv[1:]):
        print("usage: unimatrix-relay [-h]\nunimatrix relay daemon")
        raise SystemExit(0)
    main()
