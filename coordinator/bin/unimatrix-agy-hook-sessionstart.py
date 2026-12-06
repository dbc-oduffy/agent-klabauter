#!/usr/bin/env python3
"""agy SessionStart hook: register the conversation's leg at boot.

agy's SessionStart env carries only ANTIGRAVITY_CONVERSATION_ID, not ANTIGRAVITY_CSRF_TOKEN. The leg
comes up live through the declared agy sidecar (unimatrix-agy-sidecar.py): this hook hands it the
conversation id (never a token), and the sidecar starts the leg with the credentials agy gave it, whose
drain delivers the spool. Without credentials or a live sidecar, the verified Agy process owns a
pending record. The router queues messages on disk for PreInvocation or a subsequent sidecar upgrade.

Reads the payload's `conversationId`, takes the agy pid from the nearest agy.exe ancestor of this hook
(agy launches hooks through a short-lived intermediate process, so getppid() is never used; none found
records no agy pid), takes the leg cwd from `workspacePaths[0]` else the payload `cwd` (never a dir under the agy config home), and runs unimatrix-agy-hook-launch.py's start() in-process; start() spawns the leg detached and writes
the leg record, then the conversation is upserted into peers.json (register_peer, as the Codex hook
does). Where the env does carry the address and token the leg starts live here.

Always exits 0. Prints one JSON object: a plain systemMessage noting registration when a leg record exists afterwards, else `{}`.

unimatrix-agy-hook-launch.py and unimatrix-roster.py are resolved beside this file.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENDOR = "agy"
NOTE = "Registered with the unimatrix peer router: Claude/Codex peers can message this session."
_LOOK_UP_PID = object()


def load_sibling(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def under_config_home(path) -> bool:
    """True when `path` is the agy config home (~/.gemini) or inside it: agy runs hooks there, so it is no launch dir."""
    return load_sibling("unimatrix-agy-hook-launch").under_config_home(path)


def payload_cwd(payload) -> "str | None":
    """The launch dir: `workspacePaths[0]` when a non-empty string, else payload `cwd`, else None.

    A candidate inside the agy config home is not a launch dir and is skipped (agy 1.5.17 reports its
    config dir as `cwd`)."""
    paths = payload.get("workspacePaths")
    first = paths[0] if isinstance(paths, list) and paths else None
    for cand in (first, payload.get("cwd")):
        if isinstance(cand, str) and cand and not under_config_home(cand):
            return cand
    return None


def record_sidecar_miss(home, conv, agy_pid, reason, sidecar=None) -> None:
    """Append one {ts, conversationId, agy_pid, reason} line to <home>/unimatrix/agy-sidecar-misses.log, trimmed by the sidecar's trace cap. Never raises."""
    try:
        max_bytes = getattr(sidecar, "TRACE_MAX_BYTES", 64 * 1024)
        keep_lines = getattr(sidecar, "TRACE_KEEP", 200)
        path = Path(home) / "unimatrix" / "agy-sidecar-misses.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": time.time(), "conversationId": conv, "agy_pid": agy_pid, "reason": reason}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        if path.stat().st_size > max_bytes:
            keep = path.read_text(encoding="utf-8", errors="replace").splitlines()[-keep_lines:]
            tmp = Path(f"{path}.{os.getpid()}.tmp")
            tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
            os.replace(tmp, path)
    except Exception:
        pass


def _child_session(payload, engine_root):
    if (os.environ.get("COORDINATOR_AGENT_WORKER", "").lower() in ("1", "true", "yes")
            or os.environ.get("COORDINATOR_PARENT_SESSION_ID", "").strip()
            or os.environ.get("COORDINATOR_AGENT_ROLE", "").strip() not in ("", "em")
            or any(isinstance(payload.get(k), str) and payload[k].strip() for k in ("agentId", "agent_id"))):
        return True
    conv = payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if not isinstance(conv, str) or not conv:
        return False
    root = _resolve_engine_root(engine_root)
    if root is None or not (root / "coordinator_core" / "host_hooks" / "agy_adapter.py").is_file():
        return False
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from coordinator_core.host_hooks.agy_adapter import is_subagent_conversation
    return is_subagent_conversation(conv)


def register(payload, agy_pid=_LOOK_UP_PID, engine_root=None) -> bool:
    """Start the leg for payload's conversation; True when a leg record for it exists afterwards."""
    if not isinstance(payload, dict) or _child_session(payload, engine_root):
        return False
    if agy_pid is _LOOK_UP_PID:
        agy_pid = load_sibling("unimatrix-agy-hook-pretool").agy_ancestor_pid()
    launch = load_sibling("unimatrix-agy-hook-launch")
    roster = launch.load_sibling("unimatrix-roster")
    conv = payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    state = roster.settings_home() / "unimatrix" / "agy-legs"
    cwd = payload_cwd(payload)
    handed = False
    if isinstance(agy_pid, int) and isinstance(conv, str) and launch.CONV_RE.match(conv):
        sidecar = None
        try:
            sidecar = load_sibling("unimatrix-agy-sidecar")
            why = sidecar.handoff_why(conv, cwd, agy_pid, roster.settings_home(), roster.pid_alive)
        except FileNotFoundError:  # no sidecar module beside this hook: the pending-leg belt applies
            why = "no-module"
        handed = why is None
        if why is not None:
            record_sidecar_miss(roster.settings_home(), conv, agy_pid, why, sidecar)
        if why == "owned-by-other-gui":
            return False
    if not handed:  # the sidecar was not up: a pending leg, made live later by the sidecar
        if launch.start({"conversationId": conv, "agyPid": agy_pid, "cwd": cwd}, roster, state):
            return False
    registered = isinstance(conv, str) and bool(launch.CONV_RE.match(conv)) and (state / f"{conv}.json").is_file()
    if registered:
        record_path = state / f"{conv}.json"
        bind_peer(conv, record_path)
        register_external_session(conv, cwd, record_path, engine_root=engine_root)
    return registered


def _resolve_engine_root(engine_root=None) -> "Path | None":
    """Return an absolute Path to the stamped engine root, or None when unavailable."""
    if engine_root:
        root = Path(engine_root)
        if root.is_absolute() and root.is_dir():
            return root
    env_root = os.environ.get("COORDINATOR_ENGINE_ROOT")
    if env_root:
        root = Path(env_root)
        if root.is_absolute():
            return root
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from _unimatrix.hook_roots import hook_engine_root
        return hook_engine_root(__file__)
    except Exception:
        pass
    try:
        lib_dir = str(HERE / "lib")
        if lib_dir not in sys.path:
            sys.path.insert(0, lib_dir)
        from cc_invoke import resolve_colocated_agent_klabauter_root
        found = resolve_colocated_agent_klabauter_root(str(Path(__file__).resolve()))
        if found:
            root = Path(found)
            if root.is_absolute():
                return root
    except Exception:
        pass
    return None


def register_external_session(conv, cwd, record, engine_root=None) -> bool:
    """Register this Agy session in the engine's external_registry so session.whoami_live,
    session.peer_roster, and EM identity checks observe it. Never raises."""
    try:
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            return False
        root = _resolve_engine_root(engine_root)
        if root is None or not (root / "coordinator_core" / "_engine_stamp").read_bytes():
            return False
        name = None
        try:
            router = load_sibling("unimatrix-peer-router")
            rec_cwd = json.loads(Path(record).read_text(encoding="utf-8")).get("cwd") or cwd
            name = router.readable_peer_name(VENDOR, conv, rec_cwd)
        except Exception:
            name = None
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from coordinator_core.session import external_registry
        payload = {
            "session_id": conv,
            "cwd": cwd,
            "provider": VENDOR,
            "hook_event_name": "SessionStart",
            "source": "startup",
        }
        if isinstance(name, str) and name:
            payload["name"] = name
        external_registry.register_current(payload)
        return True
    except Exception:
        return False


def bind_peer(conv, record) -> "str | None":
    """Upsert this conversation into peers.json as an agy peer, named as the router names a leg record.

    Never raises: the leg record already registers the peer with the router, so a peers.json
    failure (lock timeout, conflicting alias) only loses the durable row.
    """
    try:
        router = load_sibling("unimatrix-peer-router")
        cwd = json.loads(record.read_text(encoding="utf-8")).get("cwd")
        name = router.readable_peer_name(VENDOR, conv, cwd)
        hook = load_sibling("unimatrix-codex-hook-sessionstart")
        status = hook.register_peer(router.default_peers_file(), name, VENDOR, conv)
        reap_dead_peers(hook, router.default_peers_file(), keep=conv)
        return status
    except Exception:
        return None


def reap_dead_peers(hook, peers_file, keep=None) -> list:
    """Drop agy peers.json rows whose leg record is absent or whose leg pid is dead or replaced.

    `keep` is a target never dropped (the row just bound: its leg may not be observable yet).
    Never raises; returns the dropped row names. Non-agy rows are never touched."""
    try:
        orphans = load_sibling("unimatrix-liveness").agy_peer_rows_orphaned()
        targets = {t for _, t in orphans if t != keep}
        return hook.drop_peer_rows(peers_file, targets) if targets else []
    except Exception:
        return []


def _repo_claude_md(cwd, max_bytes=24000) -> str | None:
    """Collect standing repo conventions (CLAUDE.md, else AGENTS.md) from nearest .git root down to cwd, capped cleanly at max_bytes."""
    if not isinstance(cwd, str) or not cwd:
        return None
    cur = Path(cwd).resolve()
    if not cur.is_dir():
        return None
    chain = [cur, *cur.parents]
    git_idx = next((i for i, p in enumerate(chain) if (p / ".git").exists()), None)
    dirs = list(reversed(chain[: git_idx + 1])) if git_idx is not None else [cur]
    seen = set()
    sections = []
    for d in dirs:
        candidate = next((p for p in (d / "CLAUDE.md", d / "AGENTS.md") if p.is_file()), None)
        if candidate is None:
            continue
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        content = candidate.read_text(encoding="utf-8", errors="replace").strip()
        if content:
            sections.append(f"[Project standing conventions: {resolved}]\n{content}")
    if not sections:
        return None
    text = "\n\n".join(sections)
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    kept = []
    used = 0
    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        if used + line_bytes > max_bytes:
            break
        kept.append(line)
        used += line_bytes
    if kept:
        return "".join(kept).rstrip("\r\n")
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip("\r\n") or None


def reply(registered, worker_pointer=None, failure=None, repo_doctrine=None) -> dict:
    # Trap: agy (observed 2026-11-04) panics "cannot convert string to message" on a SessionStart
    # systemMessage carrying metadata.user_markdown, despite its own docs; notes go as plain text.
    notes = ([NOTE] if registered else []) + [n for n in (worker_pointer, failure, repo_doctrine) if n]
    return {"injectSteps": [{"systemMessage": {"systemMessage": n}} for n in notes]} if notes else {}


def _refresh_vendored(here, engine_root) -> int:
    """Replace each file vendored under `here` whose engine copy (`<engine_root>/coordinator/bin/<rel>`) differs.

    Each replace is temp file + os.replace in the same directory, so a concurrent reader sees the whole
    old or whole new file. A file with no engine counterpart is left alone; the set is `here`'s own
    contents, never the installer's closure. Never raises and never spawns; returns the count replaced.

    A failed replace is named on stderr (never stdout, which carries the hook reply) so a permanently
    failing refresh is visible in the agy hook log. Cost: one size stat per file plus a full read of
    same-size files; process time over the real vendored tree is pinned in test_unimatrix_agy_hook.py.
    A vendored hook that predates this function never refreshes itself: one installer run seeds it.
    """
    refreshed = 0
    try:
        if not engine_root:
            return 0
        src_root = Path(engine_root) / "coordinator" / "bin"
        if not src_root.is_dir():
            return 0
        here = Path(here)
        for dirpath, dirnames, filenames in os.walk(here):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for fname in filenames:
                tmp = None
                try:
                    dest = Path(dirpath) / fname
                    rel = dest.relative_to(here)
                    src = src_root / rel
                    if rel.parts == ("lib", "host_registry.py"):
                        canonical = Path(engine_root) / "coordinator_core" / "install" / fname
                        if canonical.is_file():
                            src = canonical
                    if not src.is_file():
                        continue
                    new = src.read_bytes()
                    if dest.stat().st_size == len(new) and dest.read_bytes() == new:
                        continue
                    tmp = dest.with_name(f".{fname}.{os.getpid()}.refresh")
                    tmp.write_bytes(new)
                    try:
                        os.chmod(tmp, dest.stat().st_mode & 0o7777)
                    except OSError:
                        pass
                    os.replace(tmp, dest)
                    tmp = None
                    refreshed += 1
                except Exception as exc:
                    try:
                        print(f"unimatrix: vendored refresh of {fname} failed: {exc}", file=sys.stderr)
                    except Exception:
                        pass
                finally:
                    if tmp is not None:
                        try:
                            tmp.unlink()
                        except OSError:
                            pass
    except Exception:
        pass
    return refreshed


def main(argv=None) -> int:
    out = {}
    try:
        args = list(sys.argv[1:] if argv is None else argv)
        root = args[args.index("--engine-root") + 1] if "--engine-root" in args[:-1] else None
        resolved = _resolve_engine_root(root)
        root = str(resolved) if resolved else root
        _refresh_vendored(HERE, root)
        payload = json.load(sys.stdin)
        try:
            pointer = load_sibling("unimatrix-codex-hook-sessionstart").worker_pointer()
        except Exception:
            pointer = None
        failure = None
        try:
            repo_doctrine = _repo_claude_md(payload_cwd(payload))
        except Exception:
            repo_doctrine = None
        failure = None
        if resolved is None:
            try:
                from _unimatrix.hook_roots import hook_engine_root
                hook_engine_root(__file__)
            except Exception as exc:
                failure = f"unimatrix: engine root unresolved: {type(exc).__name__}: {exc}"
        try:
            registered = register(payload, _LOOK_UP_PID, root) if root is not None else register(payload)
        except Exception as exc:  # the session still starts; the cause rides as a note, as the Codex hook does
            registered, failure = False, f"unimatrix: peer registration failed: {exc}"
        out = reply(registered, pointer, failure, repo_doctrine)
    except Exception:
        out = {}
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    from _unimatrix.off_switch import is_off as _unimatrix_off
    if _unimatrix_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    if any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        print("usage: unimatrix-agy-hook-sessionstart [-h]\nAntigravity SessionStart hook body; reads hook JSON on stdin, emits JSON")
        raise SystemExit(0)
    sys.exit(main())
