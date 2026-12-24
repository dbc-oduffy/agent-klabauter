#!/usr/bin/env python3
"""Codex SessionStart hook: bind this Codex thread to a stable peer name in peers.json.

Reads the hook payload on stdin ({"session_id": <thread id>, "cwd": ...}). Fires on every thread
start, resume, clear and fork, so each one rebinds the thread's peer name (kept while its checkout
is unchanged) to the current thread id; the router rescans peers.json, so no Codex restart is needed
and nothing depends on the id staying put.

Versioned addresses are allocated only by the engine's external session registry and projected
unchanged here. Older sessions keep the checkout/suffix fallback. A default refresh cannot replace
an owned address, and a name belonging to another target is refused. Prints a systemMessage so
registration shows in the TUI. Standard-launch model verification failures exit nonzero;
peer-registration failures remain advisory.

register_peer() is the shared registration helper: it takes the vendor and target, so another
vendor's SessionStart hook differs only in payload field names and vendor.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import sys
import time
import socket
import functools
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

try:
    import fcntl
except ImportError:
    fcntl = None

HERE = Path(__file__).resolve().parent
VENDOR = "codex"
HOOK = "unimatrix-codex-hook-sessionstart"
NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


_SIBLINGS: dict = {}


def load_sibling(name) -> "ModuleType":
    cached = _SIBLINGS.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _SIBLINGS[name] = mod
    return mod


@functools.lru_cache(maxsize=None)
def _peer_contract():
    return load_sibling("unimatrix-peer-contract")


def checkout_name(cwd) -> str:
    """Basename of the checkout holding cwd (nearest ancestor with .git), else of cwd itself."""
    path = Path(cwd)
    root = next((p for p in (path, *path.parents) if (p / ".git").exists()), path)
    return NAME_RE.sub("-", root.name).strip("-")


def peer_base(payload):
    """Repo part of the peer name from the session's own payload cwd; "codex" when there is none.

    UNIMATRIX_PEER_NAME is deliberately not read: it names the launching shell's own peer, and a
    Codex started from that shell inherits it.
    """
    cwd = payload.get("cwd")
    return (checkout_name(cwd) if isinstance(cwd, str) and cwd else "") or VENDOR


def codex_holder(pid=None):
    """{codexPid, codexProcStart} of pid (default: this hook's parent, the Codex process); {} when unreadable.

    codexProcStart is omitted when the start cannot be read: a pid alone still lets liveness decide."""
    pid = os.getppid() if pid is None else pid
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return {}
    holder = {"codexPid": pid}
    try:
        holder["codexProcStart"] = load_sibling("unimatrix-liveness").proc_start(pid)
    except Exception:  # a hook must never break the session
        pass
    return holder


def codex_cli_ancestor(pid) -> "int | None":
    """Pid of the nearest codex CLI/TUI strictly above pid; None when there is none or ancestry is unreadable."""
    try:
        import psutil
        is_cli = load_sibling("unimatrix-liveness").codex_cli_process
        return next((p.pid for p in psutil.Process(pid).parents() if is_cli(p.pid)), None)
    except Exception:
        return None


def _session_server() -> "ModuleType | None":
    """The private session-server module, or None when the engine is not importable."""
    try:
        from coordinator_core.codex_status import session_server
        return session_server
    except Exception:  # a hook must never break the session
        return None


def _parent_argv() -> "list[str]":
    """argv of this hook's parent process; empty when unreadable."""
    try:
        return load_sibling("unimatrix-liveness")._process_argv(os.getppid()) or []
    except Exception:
        return []


def hosted_by_session_server() -> "tuple | None":
    """(session_server, sock, host pid) when this hook's parent is the process serving the private socket in the environment.

    trap: a nested embedded codex or a shared daemon inherits the env but its argv lacks the socket path."""
    server = _session_server()
    sock = os.environ.get(server.SOCK_ENV) if server else None
    try:
        host = int(os.environ.get(server.HOST_PID_ENV, "")) if server else 0
    except ValueError:
        return None
    if not sock or host <= 0 or not any(sock in arg for arg in _parent_argv()):
        return None
    return server, sock, host


def recorded_holder(thread) -> dict:
    """Holder to record for thread: the parent if a codex CLI/TUI, else the private server's host TUI, else its nearest codex ancestor, else the logged writer, else the parent.

    trap: a resumed thread's newest log row can name its previous, dead process, so the log is read after the ancestors."""
    first = codex_holder()
    try:
        liveness = load_sibling("unimatrix-liveness")
        pid = first.get("codexPid")
        if pid and liveness.codex_cli_process(pid):
            return first
        hosted = hosted_by_session_server()
        if hosted and liveness.codex_cli_process(hosted[2]):
            return codex_holder(hosted[2])
        ancestor = codex_cli_ancestor(pid) if pid else None
        if ancestor:
            return codex_holder(ancestor)
        logged = liveness.codex_thread_holder(liveness.codex_locks_dir().parent, thread)
        if logged:
            return logged
    except Exception:
        pass
    return first


@contextlib.contextmanager
def _peers_lock(peers_file, *, wait=True):
    """Hold the exclusive peers.json writer lock (flock; msvcrt byte zero with a 15s deadline on Windows)."""
    peers_file = Path(peers_file)
    peers_file.parent.mkdir(parents=True, exist_ok=True)
    lock = open(f"{peers_file}.lock", "a+b")
    try:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            import errno
            import msvcrt
            # Every writer locks byte zero of the same permanent sidecar. Atomic replace
            # protects readers, but only this lock protects concurrent hook registrations.
            lock.seek(0, os.SEEK_END)
            if not lock.tell():
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            deadline = time.monotonic() + 15
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if not wait:
                        raise BlockingIOError(exc.errno, str(exc)) from exc
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"peer registration lock timed out: {peers_file}") from exc
                    time.sleep(0.02)
        yield
    finally:
        lock.close()


def legacy_row_is_em(row) -> bool:
    """True when a role-less peers row's session record, `<delivery_settings_home>/host-sessions/<vendor>/<target>.json`, names an EM.

    An absent, unreadable or non-EM record, or one carrying a `session_role.WORKER_MARKS` mark, is False."""
    if not isinstance(row, dict):
        return False
    vendor, target = row.get("vendor"), row.get("target")
    if not all(isinstance(v, str) and v and not any(bad in v for bad in ("/", "\\", ".."))
               for v in (vendor, target)):
        return False
    try:
        record = json.loads((load_sibling("unimatrix-roster").delivery_settings_home()
                             / "host-sessions" / vendor / f"{target}.json").read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return False
    from _unimatrix.session_role import WORKER_MARKS
    return (isinstance(record, dict) and record.get("role") == "em" and "ended_at" not in record
            and not any(record.get(k) for k in WORKER_MARKS))


def register_peer(peers_file, name, vendor, target, address=None, holder=None, *, role, recovery=False) -> str:
    """Upsert {name, vendor, target, role} into peers_file atomically; return "added", "rebound", "present" or "not-em".

    role must be "em": any other value returns "not-em" before the lock is taken and leaves peers_file untouched.
    name may be a callable taking the current rows and returning the name, so it is chosen under the lock.
    holder ({codexPid, codexProcStart}) is written onto the row and refreshes a prior one on rebind.

    Other rows remain unchanged. A same-target legacy name becomes an alias when an engine
    address is projected. Conflicts, unreadable JSON and non-list files raise ValueError without
    writing the peers file.
    """
    if role != "em":
        return "not-em"
    peers_file = Path(peers_file)
    with (_peers_lock(peers_file, wait=False) if recovery else _peers_lock(peers_file)):
        if recovery and (peers_file.parent / "DISABLED").exists():
            return "disabled"
        data, rows = None, []
        if peers_file.exists():
            try:
                data = json.loads(peers_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError(f"{peers_file} is not parseable JSON: {exc}") from exc
            rows = data.get("peers") if isinstance(data, dict) else data
            if not isinstance(rows, list):
                raise ValueError(f"{peers_file}: expected a list of peers or {{\"peers\": [...]}}")
        contract = _peer_contract()
        address = contract.owned_codex_address(address, target) if address is not None else None
        if address is not None and vendor != 'codex':
            raise ValueError('engine-owned Codex address requires vendor codex')
        owned = [contract.owned_codex_address(r, target) for r in rows if isinstance(r, dict)
                 and r.get('vendor') == vendor and r.get('target') == target and 'address_version' in r]
        if owned:
            if any(r['name'] != owned[0]['name'] for r in owned) or (address and address['name'] != owned[0]['name']):
                raise ValueError(f'immutable engine address changed for {target}')
            address = owned[0]
        if callable(name):
            name = name(rows)
        if address:
            name = address['name']
        row = {"name": name, "vendor": vendor, "target": target, "role": "em"}
        if holder:
            row.update(holder)
        if address:
            row.update(address)
            aliases = []
            for prior in rows:
                if isinstance(prior, dict) and prior.get('vendor') == vendor and prior.get('target') == target:
                    aliases.extend([prior.get('name'), *prior.get('aliases', [])])
            aliases = list(dict.fromkeys(alias for alias in aliases if alias != name and contract.safe_alias(alias)))
            if aliases:
                row['aliases'] = aliases
        for prior in rows:
            if not isinstance(prior, dict) or (prior.get('vendor') == vendor and prior.get('target') == target):
                continue
            prior_names = [prior.get('name'), *prior.get('aliases', [])]
            if any(alias in prior_names for alias in [name, *row.get('aliases', [])]):
                raise ValueError(f'peer alias conflict: {name!r} is owned by another target')
        stale = [r for r in rows if isinstance(r, dict) and r.get("name") != name
                 and r.get("vendor") == vendor and r.get("target") == target]
        rows = [r for r in rows if not any(r is s for s in stale)]
        status = "added"
        for i, existing in enumerate(rows):
            if isinstance(existing, dict) and existing.get("name") == name:
                if existing.get("vendor") == vendor and existing.get("target") == target:
                    merged = {**existing, **row}
                    if holder and "codexProcStart" not in holder:
                        merged.pop("codexProcStart", None)
                    if not stale and merged == existing:
                        return "present"
                    rows[i] = merged
                    status = "rebound"
                    break
                raise ValueError(f'peer alias conflict: {name!r} is owned by another target')
        else:
            rows.append(row)
            status = "rebound" if stale else "added"
        out = {**data, "peers": rows} if isinstance(data, dict) else rows
        tmp = Path(f"{peers_file}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, peers_file)
        return status


def drop_peer_rows(peers_file, targets):
    """Remove agy rows whose target is in targets under the peers lock; return the dropped names.

    Container shape (list or {"peers": [...]}) and every other row are preserved. A missing,
    unparseable or non-list file returns [] and is never written; nothing matching writes nothing.
    """
    peers_file = Path(peers_file)
    targets = set(targets)
    with _peers_lock(peers_file):
        try:
            data = json.loads(peers_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        rows = data.get("peers") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            return []
        dropped = [r for r in rows if isinstance(r, dict) and r.get("vendor") == "agy"
                   and r.get("target") in targets]
        if not dropped:
            return []
        kept = [r for r in rows if not any(r is d for d in dropped)]
        out = {**data, "peers": kept} if isinstance(data, dict) else kept
        tmp = Path(f"{peers_file}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, peers_file)
        return [d.get("name") for d in dropped]


WORKER_POINTER = (
    "Worker mode: you were launched as an autonomous stage worker. "
    "Doctrine: coordinator/docs/wiki/non-claude-workers/worker-mode.md — stay within declared scope and never call engine_ask.submit."
)


def worker_env_name():
    """The worker env marker's name, read from agent_pipe/worker_mode.py beside this repo's bin/."""
    path = HERE.parent.parent / "coordinator_core" / "agent_pipe" / "worker_mode.py"
    try:
        spec = importlib.util.spec_from_file_location("worker_mode", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.WORKER_ENV
    except Exception:  # a hook must never break the session
        return "COORDINATOR_AGENT_WORKER"


def worker_pointer(env=None, payload=None):
    """WORKER_POINTER when an explicit worker flag or agent identity is present, else None."""
    env = os.environ if env is None else env
    payload = payload if isinstance(payload, dict) else {}
    flag = str(env.get(worker_env_name()) or "").strip().lower()
    identity = any(isinstance(payload.get(key), str) and payload[key].strip() for key in ("agent_id", "agentId"))
    return WORKER_POINTER if flag not in ("", "0", "false", "no") or identity else None


def resolve_engine_root(explicit) -> tuple:
    """(engine root, None): an old --engine-root while it exists, else registry repos.agent_klabauter; (None, error text) on a miss."""
    try:
        bin_dir = str(Path(__file__).resolve().parent)
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
        from _unimatrix.hook_roots import effective_engine_root
        return str(effective_engine_root(__file__, explicit)), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def allocate_engine_address(payload, engine_root) -> dict | None:
    """Run the published engine's registration for a root thread so its address exists before publishing.

    Idempotent: a thread with a retained address keeps it. Never raises; the reader then reports
    the thread unbound as before. Subagent starts and a missing/unstamped engine do nothing.
    """
    try:
        root = Path(engine_root)
        if payload.get("agent_id") or not root.is_absolute() or _not_em(payload):
            return
        if not (root / "coordinator_core" / "_engine_stamp").read_bytes():
            return
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from coordinator_core.session import external_registry
        return external_registry.register_current({**payload, "hook_event_name": "SessionStart"})
    except Exception:  # a hook must never break the session
        pass


class StartupModelError(RuntimeError):
    """Native startup metadata did not verify the standard launch's selected model."""


def verify_startup_model(payload):
    """Verify native current-turn evidence; defer when the hook precedes that evidence."""
    expected = os.environ.get("COORDINATOR_CODEX_EXPECTED_MODEL")
    if payload.get("agent_id"):
        return None
    observed = payload.get("model")
    transcript = payload.get("transcript_path")
    turn_id = payload.get("turn_id")
    session_id = payload.get("session_id")
    if not expected and not session_id and not observed:
        return None
    if not observed and transcript and turn_id and session_id:
        try:
            with open(transcript, "rb") as stream:
                limit = 1024 * 1024
                header = json.loads(stream.readline(limit))
                if header.get("type") == "session_meta" and header.get("payload", {}).get("id") == session_id:
                    end = stream.seek(0, os.SEEK_END)
                    start = max(0, end - limit)
                    stream.seek(start)
                    if start:
                        stream.readline(limit)  # discard a partial row at the tail boundary
                    tail = stream.read(limit)
                    # An in-progress final row is not native evidence yet.
                    for line in tail.split(b"\n")[:-1]:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        metadata = row.get("payload", {})
                        if row.get("type") == "turn_context" and metadata.get("turn_id") == turn_id:
                            observed = metadata.get("model") or observed
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    if not observed:
        return "unimatrix: startup model verification deferred; awaiting native current-turn model metadata"
    if not expected:
        return f"unimatrix: observed {observed} in native startup metadata; launch expectation unavailable"
    if observed != expected:
        raise StartupModelError(f"startup model {observed or 'unknown'}; required {expected}; "
                           "run `codex login`, then relaunch with `unimatrix-codex-launch.py`")
    return f"unimatrix: observed {observed} in native startup metadata"


_WORKER_ROLES = ("worker", "workflow-agent", "reviewer")


def _worker_binding(row, sid):
    return (isinstance(row, dict) and row.get("schema_version") == 1
            and row.get("provider") == VENDOR and row.get("session_id") == sid
            and "ended_at" not in row
            and (row.get("role") in _WORKER_ROLES or row.get("agent_id") or row.get("parent_session_id")))


def _retained_worker(sid, registry_dir):
    """A retained worker identity excludes publication even when the launcher markers are gone."""
    from uuid import UUID
    if not isinstance(sid, str):
        return False
    try:
        if str(UUID(sid)) != sid:
            return False
        directory = registry_dir or (load_sibling("unimatrix-roster").delivery_settings_home()
                                     / "host-sessions" / VENDOR)
        row = json.loads((Path(directory) / f"{sid}.json").read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return False
    return _worker_binding(row, sid)


def _is_child(payload, registry_dir=None, pointer=None, launched=False) -> bool:
    """True for a worker, subagent or retained-worker session, which never registers."""
    sid = payload.get("session_id")
    return bool(pointer or payload.get("agent_id") or payload.get("agent_transcript_path")
                or payload.get("parent_session_id") or os.environ.get("COORDINATOR_PARENT_SESSION_ID")
                or os.environ.get("COORDINATOR_AGENT_ROLE") in _WORKER_ROLES or _retained_worker(sid, registry_dir)
                or _not_em(payload, launched))


def _not_em(payload, launched=False) -> bool:
    """True unless session_role proves the thread an EM (a root thread the human launched); no evidence is not an EM.

    `launched` is the launcher's own word that it started this thread, which stands in for the launch source."""
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from _unimatrix.session_role import may_enroll
        return not may_enroll("codex", payload, **({"thread_source": "cli"} if launched else {}))
    except Exception:
        return True


def _publish_session_record(sid) -> None:
    """Record the private socket for sid when this hook runs under it, so the title refresh reaches the right server."""
    hosted = hosted_by_session_server()
    if not hosted or not isinstance(sid, str):
        return
    server, sock, host = hosted
    start = codex_holder(host).get("codexProcStart")
    if start:
        try:
            server.write_record(sid, sock, host, start)
        except (OSError, ValueError):
            pass


def run(payload, peers_file=None, registry_dir=None, engine_root=None) -> "dict | None":
    """Register the payload's thread; return the hook's stdout object, or None when nothing applies.

    A set worker env marker adds the doctrine pointer as hookSpecificOutput.additionalContext.
    With engine_root the engine allocates the thread's address first, so publishing is never unbound.
    """
    model_status = verify_startup_model(payload)
    pointer = worker_pointer(payload=payload)
    sid = payload.get("session_id")
    child = _is_child(payload, registry_dir, pointer)
    out = None
    if not child:
        _publish_session_record(sid)
        binding = allocate_engine_address(payload, engine_root) if engine_root else None
        if not _worker_binding(binding, sid):
            out = _register(payload, peers_file, registry_dir, binding=binding)
    if model_status:
        out = {**(out or {}), "systemMessage": "\n".join(filter(None, [(out or {}).get("systemMessage"), model_status]))}
    if pointer:
        out = {**(out or {}), "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": pointer}}
    return out


def bind_thread(payload, holder, engine_root=None, peers_file=None, registry_dir=None) -> "dict | None":
    """Register a root thread at launch with an explicit holder; the model check is the SessionStart hook's.

    Applies run()'s child and worker exclusion; engine_root defaults to the registry's engine."""
    if engine_root is None:
        engine_root, _ = resolve_engine_root(None)
    if _is_child(payload, registry_dir, worker_pointer(payload=payload), launched=True):
        return None
    sid = payload.get("session_id")
    binding = allocate_engine_address({**payload, "thread_source": "cli"}, engine_root) if engine_root else None
    if _worker_binding(binding, sid):
        return None
    return _register(payload, peers_file, registry_dir, binding=binding, holder=holder)


def _register(payload, peers_file=None, registry_dir=None, *, binding=None, holder=None) -> "dict | None":
    """Register the payload's thread; return the hook's stdout object, or None when nothing applies."""
    thread = payload.get("session_id")
    if not isinstance(thread, str) or not thread.strip():
        return None
    if peers_file is None:
        peers_file = load_sibling("unimatrix-peer-router").default_peers_file()
    if registry_dir is None:
        registry_dir = load_sibling('unimatrix-roster').settings_home() / 'host-sessions' / 'codex'
    try:  # this hook runs on codex's PATH; the delivery leg may not
        load_sibling('unimatrix-peer-codex').record_binary(registry_dir)
    except Exception:  # a hook must never break the session
        pass
    address = load_sibling('unimatrix-peer-contract').read_codex_address(registry_dir, thread, socket.gethostname())
    if not address:
        return {"systemMessage": f"{HOOK}: degraded: Unbound: Codex thread {thread} is unbound: no engine address"}
    chosen = []

    def pick(rows):
        chosen.append(address['name'])
        return chosen[0]

    status = register_peer(peers_file, pick, VENDOR, thread, address=address,
                           holder=holder if holder is not None else recorded_holder(thread), role="em")
    if (isinstance(binding, dict) and binding.get("role") == "em"
            and binding.get("session_id") == thread and binding.get("name") == chosen[0]):
        try:
            from coordinator_core.host_hooks.codex_lifecycle import refresh_status
            refresh_status(payload, "SessionStart")
        except Exception as exc:
            print(f"{HOOK}: startup title refresh failed: {exc}", file=sys.stderr)
    return {"systemMessage": f"unimatrix: peer {chosen[0]} bound to Codex thread {thread} ({status})"}


def recover_bound_peer(thread: str, caller_pid: int) -> None:
    """Project an existing live local EM binding through the ordinary peer writer."""
    import psutil
    from coordinator_core.locked_write import LockTimeout, held_lock
    from coordinator_core.session import external_registry

    registry = external_registry.registry_dir()
    peers_file = registry.parents[1] / "unimatrix" / "peers.json"
    if (peers_file.parent / "DISABLED").exists():
        return
    row = external_registry.lookup(thread, registry)
    if not row or row.get("provider") != VENDOR or row.get("role") != "em" or _worker_binding(row, thread):
        return
    host = socket.gethostname()
    if str(row.get("box", "")).casefold() != host.casefold():
        return
    contract = _peer_contract()
    address = contract.owned_codex_address(row, thread, host)
    if not address:
        return
    pid = row["pid"]
    server = _session_server()
    record = server.read_record(thread) if server else None
    holder = codex_holder(record["host_pid"] if record else pid)
    if not holder.get("codexProcStart"):
        return
    try:
        peers = contract.load_peers(peers_file, unsupported=[])
    except FileNotFoundError:
        peers = []
    if any(peer["vendor"] == VENDOR and peer["target"] == thread
           and all(peer.get(key) == value for key, value in address.items())
           and all(peer.get(key) == value for key, value in holder.items()) for peer in peers):
        return
    try:
        if not any(parent.pid == pid for parent in psutil.Process(caller_pid).parents()):
            return
        # Match the registry writer's lock order so SessionEnd and resume cannot race publication.
        with held_lock(registry / f"{thread}.json", timeout=0, holder_label="external-registry-peer-recovery"):
            if external_registry.lookup(thread, registry) != row:
                return
            role = "agent" if _is_child({"session_id": thread}, registry, launched=True) else "em"
            register_peer(peers_file, address["name"], VENDOR, thread, address, holder, role=role, recovery=True)
    except (LockTimeout, BlockingIOError, psutil.NoSuchProcess, psutil.AccessDenied):
        return  # The next prompt retries a contended write.


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        argv = sys.argv[1:]
        root = argv[argv.index("--engine-root") + 1] if "--engine-root" in argv[:-1] else None
        root, root_error = resolve_engine_root(root)
        if not isinstance(payload, dict):
            raise ValueError("hook payload must be an object")
        out = run(payload, engine_root=root)
        if root_error:
            note = f"{HOOK}: engine root unresolved: {root_error}"
            out = {**(out or {}), "systemMessage": "\n".join(filter(None, [(out or {}).get("systemMessage"), note]))}
        if out:
            print(json.dumps(out))
    except StartupModelError as exc:
        print(json.dumps({"systemMessage": f"unimatrix: setup failed: {exc}"}))
        return 1
    except BaseException as exc:  # a hook must never break the session
        try:
            print(json.dumps({"systemMessage": f"{HOOK}: degraded: {type(exc).__name__}: {exc}"}))
        except BaseException:
            pass
    return 0


if __name__ == "__main__":
    from _unimatrix.off_switch import is_off as _unimatrix_off
    if _unimatrix_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    if any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        print("usage: unimatrix-codex-hook-sessionstart [-h]\nCodex SessionStart hook body; reads hook JSON on stdin, emits JSON")
        raise SystemExit(0)
    sys.exit(main())
