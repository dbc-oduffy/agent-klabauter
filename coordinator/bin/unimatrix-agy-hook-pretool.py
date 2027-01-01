#!/usr/bin/env python3
"""agy PreToolUse hook: the Klabauter guard's answer, never a command rewrite.

Order: unimatrix-host-guard.py (loaded as a sibling; `--engine-root <path>` selects the engine) answers
first and its answer is returned as is: the hook never rewrites a command. A peer reply (a run_command that is exactly this interpreter and the installed
unimatrix-send.py beside this hook, plain arguments, no shell operator or expansion; mirrors the Codex
unimatrix.rules send rule) answers "allow". A missing guard answer gets one bounded backstop check.
Without a refusal, the allow keeps "guard did not run". An "ask" has no approver in a subagent
conversation and reads as a hook failure (DR-402).

A pending CLI leg is served by the PreInvocation spool below. agy fails closed on a non-zero exit,
invalid JSON, or a reply without `decision`, so every path emits one JSON object with `decision`.

`--event PreInvocation` runs the same script as the PreInvocation hook: it drains the advisories the
adapter stashed at PreToolUse (agy documents no `injectSteps` on a PreToolUse answer) and emits them as
`systemMessage` steps; stash format is `coordinator_core/host_hooks/agy_adapter.py :: stash_advisory`.

PreInvocation also drains a pending leg's `<conv>.queue.jsonl` (the leg's spool, claimed by atomic rename
before emit and deleted after) into the same `injectSteps`, each message with its sender's reply command;
a live leg's spool is left to the leg. Each id the reply emits gets one receiver-written `seen` receipt
(`observed_state.write_seen`); the doorbell's claim writes none, ringing is `queued`. Every hook invocation appends one `hook <event>` line to `<conv>.log`.

Leg record (STATE/<conversationId>.json, written by the launcher, read here and by the router):
  {"pid": <leg pid>, "conversation": <id>, "endpoint": <leg socket>, "ls_address": "host:port",
   "agy_pid": <agy pid>, "mode": "pending" | "live"}   (mode absent reads as live)
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

HOOK_WALL_SECS = 1.0
_hard_exit = os._exit
HERE = Path(__file__).resolve().parent
FAIL_OPEN_REASON = "coordinator: guard did not run, allowing"
PASS = {"decision": "allow", "reason": FAIL_OPEN_REASON}
CONV_RE = re.compile(r"^[A-Za-z0-9_-]+$")
HEADLESS_EM_NOTE = (
    "Headless EM grant: the prompt is a PM ask. Before reading code: write {\"ask\": <prompt verbatim>, "
    "\"ask_source\": \"pm\"} to .coordinator-local/em-submit.json, run coordinator-invoke engine_ask.submit "
    "--params-file <it>, then workflow.fire_wait. By hand only if the PM says so or a halt is terminal."
)


def settings_home() -> Path:
    env, base = os.environ.get("COORDINATOR_SETTINGS_HOME"), Path.home()
    if not env:
        try:
            installed = load_sibling("unimatrix-host-guard")._hook_roots().installed_settings_home(__file__)
        except Exception:
            installed = None
        if installed:
            return installed
    new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
    if env:
        stale = new.exists() and os.path.normcase(os.path.normpath(env)) == os.path.normcase(os.path.normpath(str(legacy)))
        return new if stale else Path(env)
    return legacy if legacy.exists() and not new.exists() else new


def state_dir():
    return settings_home() / "unimatrix" / "agy-legs"


AGY_EXE_NAMES = ("agy.exe", "agy")
MAX_ANCESTOR_DEPTH = 8


def _nt_process_table():
    """{pid: (parent pid, lowercase exe name)} from one CreateToolhelp32Snapshot walk; {} on failure. No subprocess."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    table = {}
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ProcessEntry)]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if snap in (None, ctypes.c_void_p(-1).value):
            return {}
        try:
            entry = ProcessEntry()
            entry.dwSize = ctypes.sizeof(ProcessEntry)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                table[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile.lower())
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
    except (OSError, AttributeError, ValueError):
        return {}
    return table


def _proc_reader():
    """pid -> (parent pid, lowercase name) or None; Windows snapshot, macOS libproc, else /proc. None reader: no process table here."""
    if os.name == "nt":
        table = _nt_process_table()
        return table.get if table else None
    if sys.platform == "darwin":
        import ctypes
        import ctypes.util
        import struct
        try:
            lib = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)
        except OSError:
            return None

        def read(pid):
            buf = ctypes.create_string_buffer(136)
            if lib.proc_pidinfo(ctypes.c_int(pid), ctypes.c_int(3), ctypes.c_uint64(0), buf, ctypes.c_int(136)) != 136:
                return None
            ppid = struct.unpack_from("<I", buf.raw, 16)[0]
            nbuf = ctypes.create_string_buffer(256)
            nlen = lib.proc_name(ctypes.c_int(pid), nbuf, ctypes.c_uint32(256))
            name = nbuf.raw[:nlen].decode("utf-8", "replace").lower() if nlen > 0 else ""
            return (ppid, name) if name else None
        return read
    if not Path("/proc/self/stat").exists():
        return None

    def read(pid):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            name = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip().lower()
            return int(stat[stat.rindex(")") + 2:].split()[1]), name
        except (OSError, ValueError, IndexError):
            return None
    return read


def _is_agy_name(name) -> bool:
    """True for the agy CLI exe or its daemon (`agy-*`, `agy_*`, `antigravity*`)."""
    n = str(name).lower()
    return n in AGY_EXE_NAMES or n.startswith(("agy-", "agy_", "antigravity"))


def agy_ancestor_pid(read=None, start=None, max_depth=MAX_ANCESTOR_DEPTH) -> int | None:
    """Pid of the nearest ancestor of `start` (default: this process) whose exe is agy, else None.

    The hook's direct parent is an intermediate launcher that exits with the hook, so getppid() is
    never taken. `read(pid)` returns (parent pid, name) or None; it is the supplied process table.
    An ancestor whose exe is the agy CLI (AGY_EXE_NAMES) wins over a nearer daemon; a daemon-named
    ancestor (agy-*, agy_*, antigravity*) is the fallback when no CLI ancestor exists within max_depth.
    No agy ancestor within max_depth, or no table: None, silently; stderr stays empty on every path.
    """
    read = read or _proc_reader()
    pid = os.getpid() if start is None else start
    seen = {pid}
    daemon = None
    for _ in range(max_depth):
        row = read(pid) if read else None
        if not row:
            break
        pid = row[0]
        if not isinstance(pid, int) or pid <= 0 or pid in seen:
            break
        seen.add(pid)
        parent = read(pid)
        if parent and _is_agy_name(parent[1]):
            if str(parent[1]).lower() in AGY_EXE_NAMES:
                return pid
            daemon = daemon or pid
    return daemon


def _console_python():
    """A real console CPython; the running image only when no resolver is beside this script (the hook never raises)."""
    try:
        spec = importlib.util.spec_from_file_location("unimatrix_pretool_python_interp", HERE / "lib" / "python_interp.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        found = mod.resolve_console_python()
    except (OSError, ImportError, AttributeError):
        found = None
    return found or sys.executable


_SIBLINGS = {}


def load_sibling(name):
    """The sibling script as a module, executed once per process and cached."""
    mod = _SIBLINGS.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SIBLINGS[name] = mod
    return mod


def _miss(raw, engine_root, cause) -> dict:
    """The wrapper wall says nothing about which guards ran."""
    try:
        answer, _ = load_sibling("unimatrix-host-guard")._degrade(
            "agy", cause, HOOK_WALL_SECS, stdin_text=raw, engine_root=engine_root)
        if answer.get("decision") == "deny":
            return answer
    except Exception:
        pass
    return dict(PASS)


def run_guard(raw, engine_root) -> dict:
    """The host guard's agy answer for the raw payload text."""
    try:
        answer, _state = load_sibling("unimatrix-host-guard").guard("agy", raw, engine_root)
    except Exception:
        return _miss(raw, engine_root, "run_error")
    if isinstance(answer, dict) and isinstance(answer.get("decision"), str):
        return answer
    return _miss(raw, engine_root, "invalid_answer")


SEND_SCRIPT = HERE / "unimatrix-send.py"
UNSAFE_SHELL_TEXT = ("$", "`", "\n", "\r", "%", "^")


SHELL_SYNTAX_OUTSIDE_QUOTES = set("();<>|&{}@#,")


def quote_aware_tokens(cmd):
    """Split a Windows command line on unquoted whitespace, keeping backslashes literal and dropping the
    quote marks. None on an unterminated quote or on shell syntax outside quotes."""
    tokens, cur, quote, has = [], [], None, False
    for c in cmd:
        if quote:
            if c == quote:
                quote = None
            else:
                cur.append(c)
        elif c in "'\"":
            quote, has = c, True
        elif c.isspace():
            if has or cur:
                tokens.append("".join(cur))
            cur, has = [], False
        elif c in SHELL_SYNTAX_OUTSIDE_QUOTES:
            return None
        else:
            cur.append(c)
    if quote:
        return None
    if has or cur:
        tokens.append("".join(cur))
    return tokens


def is_peer_reply(payload):
    """True only for a run_command that is the interpreter, then the installed send script, then plain
    arguments: the shape of the Codex exec rule's argv. Any shell operator, expansion, other interpreter
    or other script path is False."""
    call = payload.get("toolCall")
    call = call if isinstance(call, dict) else {}
    args = call.get("args")
    cmd = args.get("CommandLine") if isinstance(args, dict) else None
    if call.get("name") != "run_command" or not isinstance(cmd, str) or any(c in cmd for c in UNSAFE_SHELL_TEXT):
        return False
    if os.name == "nt":
        tokens = quote_aware_tokens(cmd)
        if tokens is None:
            return False
    else:
        try:
            lexer = shlex.shlex(cmd, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            return False
    if len(tokens) < 2 or tokens[0] not in (sys.executable, _console_python()) or tokens[1] != str(SEND_SCRIPT):
        return False
    return os.name == "nt" or not any(t and set(t) <= set("();<>|&") for t in tokens)


def decide(payload, agy_pid, engine_root=None, raw=None) -> dict:
    """The guard's answer for `payload`, never a rewrite: deny as is, a peer reply's ask turned allow, no verdict an allow."""
    if not isinstance(payload, dict):
        return dict(PASS)
    guard = run_guard(json.dumps(payload) if raw is None else raw, engine_root)
    decision = guard.get("decision")
    if decision == "deny":
        return guard
    if decision == "ask" and is_peer_reply(payload):
        return {**guard, "decision": "allow"}
    return guard


def engine_root_arg(argv) -> str | None:
    """An old config's --engine-root while it exists, else the registry's engine root; the stated value on a miss."""
    explicit = None
    if "--engine-root" in argv:
        i = argv.index("--engine-root")
        if i + 1 < len(argv):
            explicit = argv[i + 1]
    try:
        return load_sibling("unimatrix-host-guard")._resolve_engine_root(explicit)[0]
    except Exception:
        return explicit


def advisory_dir() -> Path:
    return settings_home() / "unimatrix" / "agy-advisories"


CLAIM_STALE_SECS = 30
SENDER_RE = re.compile(r"^(?:\[from ([A-Za-z0-9_.@-]+) on |\[([A-Za-z0-9_.@-]+)\] )")
_CLAIM_SEQ = 0
_CLAIMS = []  # claimed spool files already emitted by this process, unlinked by release_claims() after the reply is written
_MARKERS = {}
RUNG_TTL_SECS = 6 * 3600


_ROWS = {}  # invariant: claimed path -> {"conv", "state", "rows": [{"id", "line", "marker", "outcome"}]}; outcome: unemitted | emitted | skip-printed | invalid


def _leg_module() -> "types.ModuleType":
    """The leg script, loaded once on its own cache so the log writer never depends on `load_sibling`."""
    mod = _SIBLINGS.get("_leg-log-writer")
    if mod is None:
        spec = importlib.util.spec_from_file_location("unimatrix_agy_leg_log_writer", HERE / "unimatrix-agy-leg.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SIBLINGS["_leg-log-writer"] = mod
    return mod


def log_hook(conv, event, state=None) -> None:
    """One `HH:MM:SS hook <event>` line in the conversation's leg log; never raises.

    The append goes through the leg's `append_log`: the same flock and the same LOG_MAX_BYTES hard cap
    (the 1 MiB spool cap), so a log over the cap, legacy files included, resets on its next append.

    Spool lines: `drain <n> ids=<id>:<emitted|skip-printed|unemitted>,... bytes=<reply bytes>`,
    `drop <id> reason=<why>` (one per row not emitted) and `owner-refused <reason>`."""
    try:
        if isinstance(conv, str) and CONV_RE.match(conv):
            folder = state or state_dir()
            folder.mkdir(parents=True, exist_ok=True)
            _leg_module().append_log(
                folder / f"{conv}.log", f"hook {event}", allow_create=lambda: not _proven_child(conv),
            )
    except Exception:
        pass


def _leg_pending(conv, state) -> bool:
    try:
        return json.loads((state / f"{conv}.json").read_text(encoding="utf-8")).get("mode") == "pending"
    except (OSError, ValueError, AttributeError):
        return False


def _claim_path(state, conv) -> Path:
    """A claim name no earlier claim in this process shares: time_ns alone repeats within one clock tick on Windows, and a repeat would overwrite a live claim."""
    global _CLAIM_SEQ
    _CLAIM_SEQ += 1
    return state / f"{conv}.queue.claimed.{time.time_ns()}-{os.getpid()}-{_CLAIM_SEQ}.jsonl"


def claim_spool(conv, state=None) -> list:
    """Claimed spool files for `conv`: stale claims left by a crash, plus the spool itself when the leg record reads pending.

    The spool (`<conv>.queue.jsonl`, the leg's own rule and line format) is renamed to a unique
    `<conv>.queue.claimed.<ns>-<pid>.jsonl` before anything is emitted, so a second hook finds nothing to take.
    A live leg owns its spool: it is never claimed here. A claim younger than CLAIM_STALE_SECS belongs to a
    hook still emitting it."""
    state = state or state_dir()
    claimed = []
    try:
        record = json.loads((state / f"{conv}.json").read_bytes())
        if isinstance(record, dict) and record.get("spooled") and "agy_pid" in record:
            leg = load_sibling("unimatrix-agy-leg")
            refusal = None
            if record.get("conversation") != conv:
                refusal = "conversation-mismatch"
            elif (owner := leg._liveness().agy_pending_owner_state(record)) != "live":
                refusal = f"owner-state={owner}"
            elif agy_ancestor_pid() != record["agy_pid"]:
                refusal = "agy-ancestor-mismatch"
            if refusal:
                try:
                    if (state / f"{conv}.queue.jsonl").stat().st_size:
                        log_hook(conv, f"owner-refused {refusal}", state)
                except OSError:
                    pass
                return []
    except (OSError, ValueError):
        pass
    try:
        for old in state.glob(f"{conv}.queue.claimed.*.jsonl"):
            try:
                if time.time() - old.stat().st_mtime < CLAIM_STALE_SECS:
                    continue
                mine = _claim_path(state, conv)
                os.replace(old, mine)
                claimed.append(mine)
            except OSError:
                continue
    except OSError:
        pass
    spool = state / f"{conv}.queue.jsonl"
    wake = state / f"{conv}.queue.wake"
    if not spool.exists() or not (wake.is_file() or _leg_pending(conv, state)):
        return claimed
    mine = _claim_path(state, conv)
    try:
        if os.name == "nt":
            with load_sibling("unimatrix-agy-leg").nt_spool_lock(str(spool)):
                os.replace(spool, mine)
                os.close(os.open(spool, os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600))
        else:
            import fcntl
            fd = os.open(spool, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)  # an enqueue waiting on this lock reopens onto the fresh spool below
                os.replace(spool, mine)
                os.close(os.open(spool, os.O_WRONLY | os.O_CREAT, 0o600))
            finally:
                os.close(fd)
        claimed.append(mine)
        wake.unlink(missing_ok=True)
    except (OSError, TimeoutError):
        pass
    return claimed


def reply_hint(sender) -> str:
    """The run_command that answers `sender` (the installed unimatrix-send.py, plain arguments)."""
    prefix = [_console_python(), str(SEND_SCRIPT), "--to", sender]
    quoted = subprocess.list2cmdline(prefix) if os.name == "nt" else " ".join(shlex.quote(a) for a in prefix)
    return f"Reply to {sender}: run `{quoted} <your reply words>`"


def reply_target(sender, text) -> str | None:
    """The person a queued message's reply hint names, else None: workflow and bridge-relayed notices get no hint; `sender` is the row's `from`, falling back to the text's `[from X on ` header."""
    if not isinstance(sender, str) or not re.fullmatch(r"[A-Za-z0-9_.@-]+", sender):
        match = SENDER_RE.match(text)
        sender = (match.group(1) or match.group(2)) if match else None
    if (sender and sender != "workflow.fire" and "(unknown) via bridge]" not in text.partition("\n")[0]
            and not text.startswith(f"[{sender}] ")):
        return sender
    return None


def _row_id(line) -> str:
    """The safe `id` of one spool line, `-` when absent or unparseable."""
    try:
        msg_id = json.loads(line).get("id")
    except (ValueError, AttributeError):
        return "-"
    return msg_id if isinstance(msg_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", msg_id) else "-"


def spool_steps(conv, state=None) -> list:
    """`injectSteps` entries for a pending leg's queued messages, each naming the sender's reply command; claims are released after the reply is written."""
    steps = []
    state = state or state_dir()
    delivery = load_sibling("unimatrix-agy-leg")._delivery()
    for path in claim_spool(conv, state):
        try:
            lines = path.read_bytes().splitlines()
        except OSError:
            continue
        _CLAIMS.append(path)
        entries = _ROWS.setdefault(path, {"conv": conv, "state": state, "rows": []})["rows"]
        entries.extend({"id": _row_id(line), "line": line, "marker": None, "outcome": "unemitted"} for line in lines)
        for entry in entries[-len(lines):] if lines else []:
            try:
                row = json.loads(entry["line"])
                text = row["text"]
            except (ValueError, KeyError, TypeError):
                entry["outcome"] = "invalid"
                continue
            if not isinstance(text, str) or not text.strip():
                entry["outcome"] = "invalid"
                continue
            marker = delivery.delivery_marker(state / f"{conv}.doorbell", row)
            entry["marker"] = marker
            if marker is not None:
                _MARKERS.setdefault(path, []).append(marker)
            if delivery.already_delivered(marker):
                entry["outcome"] = "skip-printed"
                continue
            entry["outcome"] = "emitted"
            sender = reply_target(row.get("from"), text)
            if sender:
                text = f"{text}\n{reply_hint(sender)}"
            steps.append({"systemMessage": {"systemMessage": text}})
    return steps


def _unstage() -> None:
    """Rows staged as emitted whose reply never left this process are unemitted again."""
    for claim in _ROWS.values():
        for entry in claim["rows"]:
            if entry["outcome"] == "emitted":
                entry["outcome"] = "unemitted"


def _restore_rows(conv, state, lines) -> bool:
    """Append `lines` back to `<conv>.queue.jsonl` under the spool lock the claim uses and re-arm the wake file; False when it could not."""
    spool = state / f"{conv}.queue.jsonl"
    blob = b"".join(line.rstrip(b"\r\n") + b"\n" for line in lines)
    try:
        if os.name == "nt":
            with load_sibling("unimatrix-agy-leg").nt_spool_lock(str(spool)):
                with open(spool, "ab") as f:
                    f.write(blob)
        else:
            import fcntl
            fd = os.open(spool, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                os.lseek(fd, 0, os.SEEK_END)
                os.write(fd, blob)
            finally:
                os.close(fd)
        os.close(os.open(state / f"{conv}.queue.wake", os.O_WRONLY | os.O_CREAT, 0o600))
        return True
    except (OSError, TimeoutError):
        return False


def _write_seen_receipts(entries, conv, state) -> None:
    """One `observed_state.write_seen` row per emitted entry with a spool id; never raises."""
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from _unimatrix import observed_state
        home = state.parent.parent if state is not None else None
        for e in entries:
            if e["id"] != "-":
                observed_state.write_seen(e["id"], "agy", conv, home)
    except Exception:
        pass


def release_claims(emitted=True, reply_bytes=0) -> None:
    """Retire the claimed spool files this process handled; a crash before this leaves them for the next hook.

    A claim is deleted only when every row in it was emitted, was already printed, or is unparseable
    (logged `drop <id> reason=invalid-row`). With `emitted=False` (the reply was never written to stdout) or for a row
    never emitted, the row goes back to `<conv>.queue.jsonl` and is logged `drop <id> reason=not-emitted`;
    a claim whose rows cannot be restored is kept for the stale-claim recovery. Each row emitted in a reply that
    was written gets one seen receipt. Logs one `drain` line per claim."""
    if not emitted:
        _unstage()
    while _CLAIMS:
        path = _CLAIMS.pop()
        meta = _ROWS.pop(path, None) or {"conv": None, "state": None, "rows": []}
        _MARKERS.pop(path, None)
        delivery = load_sibling("unimatrix-agy-leg")._delivery()
        rows, conv, state = meta["rows"], meta["conv"], meta["state"]
        done = [e for e in rows if e["outcome"] in ("emitted", "skip-printed", "invalid")]
        undone = [e for e in rows if e["outcome"] == "unemitted"]
        try:
            if undone and not _restore_rows(conv, state, [e["line"] for e in undone]):
                for e in undone:
                    log_hook(conv, f"drop {e['id']} reason=restore-failed-claim-kept", state)
                continue
            _write_seen_receipts([e for e in done if e["outcome"] == "emitted"], conv, state)
            markers = [e["marker"] for e in done if e["marker"] is not None]
            for e in done:
                if e["marker"] is not None and e["outcome"] == "emitted":
                    delivery.finish_delivery(e["marker"])
            path.unlink()
            if markers:
                delivery.retire_deliveries(markers[0].parent, markers)
        except OSError:
            pass
        if conv:
            counted = [e for e in rows if e["outcome"] != "invalid"]
            if counted:
                ids = ",".join(f"{e['id']}:{e['outcome']}" for e in counted)
                log_hook(conv, f"drain {len(counted)} ids={ids} bytes={reply_bytes if emitted else 0}", state)
            for e in rows:
                if e["outcome"] == "invalid":
                    log_hook(conv, f"drop {e['id']} reason=invalid-row", state)
                elif e["outcome"] == "unemitted":
                    log_hook(conv, f"drop {e['id']} reason=not-emitted", state)


def _proven_child(conv) -> bool:
    """True only when session_role evidence shows `conv` an invoke_subagent child (a parent_cascade_id); an unreadable store or any error is not proof, so an EM still receives."""
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from _unimatrix.session_role import classify, evidence_for
        evidence = evidence_for("agy", {"conversationId": conv})
        return bool(evidence.get("parent_cascade_id")) and classify("agy", evidence) == "agent"
    except Exception:
        return False


def _deferred_enroll(payload, conv) -> None:
    """Enroll a proven top-level conversation with a launch directory and owner PID."""
    try:
        try:
            record = json.loads((state_dir() / f"{conv}.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        else:
            if record.get("mode") != "pending" or record.get("conversation") != conv:
                return
            owner = record.get("agy_pid")
            cwd = record.get("cwd")
            if type(owner) is int and owner > 0 and isinstance(cwd, str) and cwd.strip():
                return
        sess = load_sibling("unimatrix-agy-hook-sessionstart")
        if sess.payload_cwd(payload) is None or sess._child_session(payload):
            return
        pid = agy_ancestor_pid()
        if type(pid) is not int or pid <= 0:
            log_hook(conv, "deferred-enroll refused no-pid")
            return
        ok = sess.register(payload, pid)
        log_hook(conv, "deferred-enroll " + ("ok" if ok else "refused"))
    except Exception:
        pass


def _heal_em_enrollment(payload, engine_root=None) -> None:
    try:
        conv = payload.get("conversationId") if isinstance(payload, dict) else None
        if not isinstance(conv, str) or not CONV_RE.match(conv):
            return
        host_row = settings_home() / "host-sessions" / "agy" / f"{conv}.json"
        leg_path = state_dir() / f"{conv}.json"
        leg_data = None
        if leg_path.is_file():
            try:
                leg_data = json.loads(leg_path.read_text(encoding="utf-8"))
            except Exception:
                leg_data = None
        leg_has_cwd = isinstance(leg_data, dict) and isinstance(leg_data.get("cwd"), str) and bool(leg_data["cwd"])
        if host_row.is_file() and (not leg_path.is_file() or leg_has_cwd):
            return
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from _unimatrix.session_role import may_enroll
        if not may_enroll("agy", payload):
            return
        sess = load_sibling("unimatrix-agy-hook-sessionstart")
        cwd = sess.payload_cwd(payload)
        if not (isinstance(cwd, str) and Path(cwd).is_absolute()):
            return
        if isinstance(leg_data, dict) and not leg_has_cwd and "pid" in leg_data:
            tmp = leg_path.with_name(f"{conv}.json.{os.getpid()}.tmp")
            try:
                tmp.write_text(json.dumps({**leg_data, "cwd": cwd}), encoding="utf-8")
                os.replace(tmp, leg_path)
            except Exception:
                tmp.unlink(missing_ok=True)
        if not host_row.is_file():
            if sess.register_external_session(conv, cwd, leg_path, engine_root=engine_root) and leg_path.is_file():
                sess.bind_peer(conv, leg_path)
    except Exception as exc:
        try:
            log_hook(payload.get("conversationId") if isinstance(payload, dict) else None,
                     f"heal-enrollment-failed {type(exc).__name__}")
        except Exception:
            pass


def engine_free_turn(payload, conv, engine_root=None) -> bool:
    """True when the conversation's current prompt names a skill that works without the engine; False on any doubt."""
    try:
        root = engine_root or os.environ.get("COORDINATOR_ENGINE_ROOT")
        cwd = load_sibling("unimatrix-agy-hook-sessionstart").payload_cwd(payload)
        if not root or not Path(root).is_absolute() or not cwd:
            return False
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from coordinator_core.session import skill_engine_role as role

        # A missing turn id makes the normal scanner clear its flag across a gap.
        # Only offer a note if the bounded tail establishes an ordinary turn.
        transcript = role._host_transcript(conv)
        cap = role.etc.READ_CAP
        if transcript and os.path.getsize(transcript) > cap:
            with open(transcript, "rb") as stream:
                stream.seek(-cap - 1, os.SEEK_END)
                rows = stream.read(cap + 1).split(b"\n")[1:-1]
            defer = True
            for row in rows:
                defer = role._fold(row, defer)
            return defer
        return role.engine_free_in_force(cwd, conv)
    except Exception:
        return False


def claim_headless_em_note(payload, engine_root=None, *, proven_em=None) -> str | None:
    """Both hooks claim the same conversation marker only after eligibility is established."""
    if not isinstance(payload, dict):
        return None
    conv = payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if not isinstance(conv, str) or not CONV_RE.fullmatch(conv):
        return None
    if not os.environ.get("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "").strip():
        return None
    try:
        marker = advisory_dir() / f"{conv}.headless-em-noted"
        if marker.exists():
            return None
        if proven_em is None:
            if str(HERE) not in sys.path:
                sys.path.insert(0, str(HERE))
            from _unimatrix.session_role import may_enroll
            proven_em = may_enroll("agy", payload)
        if not proven_em or engine_free_turn(payload, conv, engine_root):
            return None
        marker.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(fd)
        return HEADLESS_EM_NOTE
    except Exception:
        return None


def pre_invocation_reply(payload, engine_root=None) -> dict:
    """`injectSteps` for a pending leg's queued messages, then each distinct stashed advisory for the payload's conversation, all drained; {} when none."""
    conv = payload.get("conversationId") if isinstance(payload, dict) else None
    if not isinstance(conv, str) or not CONV_RE.match(conv):
        return {}
    log_hook(conv, "PreInvocation")
    if _proven_child(conv):
        log_hook(conv, f"child-refused {conv}")
        return {}
    _deferred_enroll(payload, conv)
    _heal_em_enrollment(payload, engine_root)
    headless_steps = []
    note = claim_headless_em_note(payload, engine_root)
    if note:
        headless_steps.append({"systemMessage": {"systemMessage": note}})
    try:
        queued = spool_steps(conv)
    except Exception:
        queued = []
        _unstage()
    reply = _advisory_reply(conv)
    steps = headless_steps + queued + reply.get("injectSteps", [])
    if steps:
        reply = {"injectSteps": steps}
    return reply


def _advisory_reply(conv) -> dict:
    folder = advisory_dir() / conv
    texts = []
    try:
        for path in sorted(folder.glob("*.txt")):
            try:
                text = path.read_text(encoding="utf-8").strip()
                path.unlink()
            except OSError:
                continue
            if text and text not in texts:
                texts.append(text)
    except OSError:
        return {}
    return {"injectSteps": [{"systemMessage": {"systemMessage": t}} for t in texts]} if texts else {}


def _lifecycle_reply(event: str, payload, engine_root=None) -> dict:
    """Adapt an agy PostToolUse/Stop payload onto `codex_lifecycle.handle`, stashing advisories for PreInvocation."""
    if not isinstance(payload, dict):
        return {}
    conv = payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or ""
    root = None
    if engine_root:
        cand = Path(engine_root)
        if cand.is_absolute():
            root = cand
    if root is None:
        env_root = os.environ.get("COORDINATOR_ENGINE_ROOT")
        if env_root and Path(env_root).is_absolute():
            root = Path(env_root)
    if root is None or not (root / "coordinator_core").is_dir():
        return {}
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from coordinator_core.host_hooks.agy_adapter import AgyAdapter, stash_advisory
        from coordinator_core.host_hooks.codex_lifecycle import handle

        host_event = AgyAdapter().adapt_event(payload, event=event)
        engine_payload = {
            **dict(host_event.metadata),
            "hook_event_name": event,
            "session_id": host_event.session_id or conv or None,
            "cwd": host_event.cwd or None,
            "tool_name": host_event.tool_name,
            "tool_input": dict(host_event.tool_input),
        }
        if event == "Stop":
            for key in ("last_assistant_message", "lastAssistantMessage", "response", "text"):
                val = payload.get(key)
                if isinstance(val, str) and val.strip():
                    engine_payload["last_assistant_message"] = val
                    break
            if payload.get("continuationActive") or payload.get("stop_hook_active") or payload.get("stopHookActive"):
                engine_payload["stop_hook_active"] = True
        verdict = handle(engine_payload, dict(os.environ))
        if not isinstance(verdict, dict) or not verdict:
            return {}
        if event == "Stop" and verdict.get("decision") == "block" and verdict.get("reason"):
            return {"decision": "continue", "reason": str(verdict["reason"])}
        nested = verdict.get("hookSpecificOutput") if isinstance(verdict.get("hookSpecificOutput"), dict) else {}
        text = nested.get("additionalContext") or verdict.get("additionalContext") or verdict.get("systemMessage") or ""
        if isinstance(text, str) and text.strip() and isinstance(conv, str) and CONV_RE.match(conv):
            stash_advisory(conv, text.strip())
    except Exception:
        return {}
    return {}


def _lifecycle_main(event: str, argv) -> int:
    try:
        payload = json.loads(sys.stdin.read())
        if isinstance(payload, dict):
            log_hook(payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"), event)
        out = _lifecycle_reply(event, payload, engine_root_arg(argv))
    except Exception:
        out = {}
    print(json.dumps(out))
    sys.stdout.flush()
    return 0


def _pre_invocation_main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
    except Exception:
        payload = {}
    conv = payload.get("conversationId") if isinstance(payload, dict) else None
    if not isinstance(conv, str) or not CONV_RE.fullmatch(conv):
        print("{}")
        return 0
    state = state_dir()
    if state.exists():
        lock = load_sibling("unimatrix-agy-leg")._delivery().delivery_lock(state / f"{conv}.doorbell")
    else:
        from contextlib import nullcontext
        lock = nullcontext()
    with lock:
        out = pre_invocation_reply(payload, engine_root_arg(sys.argv[1:]))
        body = json.dumps(out)
        try:
            print(body, flush=True)
            written = True
        except (OSError, ValueError):
            written = False
        release_claims(written, len(body.encode("utf-8")))
    return 0


def _answer(argv, result) -> None:
    """Save this request for the outer deadline before invoking the guard."""
    try:
        raw = result["raw"] = sys.stdin.read()
        payload = json.loads(raw)
        if isinstance(payload, dict):
            log_hook(payload.get("conversationId"), "PreToolUse")
        result["root"] = engine_root_arg(argv)
        result["out"] = decide(payload, agy_ancestor_pid(), result["root"], raw)
    except Exception:
        result["out"] = _miss(result.get("raw"), result.get("root"), "run_error")


def main(argv=None):
    """One JSON object with `decision` on stdout and exit 0, whatever stdin or the checks do.

    decide() runs on a daemon thread joined at HOOK_WALL_SECS. After a timeout the bounded
    fallback answers and the process exits hard so a stuck worker cannot hold it open."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:2] == ["--event", "PreInvocation"]:
        return _pre_invocation_main()
    if len(argv) >= 2 and argv[0] == "--event" and argv[1] in ("PostToolUse", "Stop"):
        return _lifecycle_main(argv[1], argv)
    result = {}
    worker = threading.Thread(target=_answer, args=(argv, result), daemon=True)
    worker.start()
    worker.join(HOOK_WALL_SECS)
    expired = worker.is_alive()
    out = _miss(result.get("raw"), result.get("root"), "hook_wall") if expired else result.get("out", dict(PASS))
    print(json.dumps(out))
    sys.stdout.flush()
    sys.stderr.flush()
    if expired:
        _hard_exit(0)
    return 0


if __name__ == "__main__":
    if any(_a in ("-h", "--help") for _a in sys.argv[1:]):
        print("usage: unimatrix-agy-hook-pretool [-h]\nAntigravity PreToolUse hook body; reads hook JSON on stdin, emits a JSON decision")
        raise SystemExit(0)
    sys.exit(main())
