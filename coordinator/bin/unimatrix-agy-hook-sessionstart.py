#!/usr/bin/env python3
"""agy SessionStart hook: register the conversation's leg at boot.

agy's SessionStart env carries only ANTIGRAVITY_CONVERSATION_ID, not ANTIGRAVITY_CSRF_TOKEN. The leg
comes up live through the declared agy sidecar (unimatrix-agy-sidecar.py): this hook hands it the
conversation id (never a token), and the sidecar starts the leg with the credentials agy gave it, whose
drain delivers the spool. Without credentials or a live sidecar, the verified Agy process owns a
pending record. The router queues messages on disk for PreInvocation or a subsequent sidecar upgrade.

Reads the payload's `conversationId`, takes the agy pid from the nearest agy.exe ancestor of this hook
(agy launches hooks through a short-lived intermediate process, so getppid() is never used), and skips
enrollment if the ancestor is missing. It takes the leg cwd from `workspacePaths[0]` else the payload `cwd` (never a dir under the agy config home), and runs unimatrix-agy-hook-launch.py's start() in-process; start() spawns the leg detached and writes
the leg record, then the conversation is upserted into peers.json (register_peer, as the Codex hook
does). Where the env does carry the address and token the leg starts live here.

Also writes example-retrieval-repo by-pid session markers for the agy pid and its direct child pids (write_rag_markers),
so example-retrieval-repo resolves the repo of the Language Server connection.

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
INSTALL_CLASS = True
VENDOR = "agy"
NOTE = "Registered with the unimatrix peer router: Claude/Codex peers can message this session."
HEADLESS_EM_NOTE = (
    "Headless EM grant: the prompt is a PM ask; do it yourself. Engine-ask is opt-in: write "
    "{\"ask\": <prompt verbatim>, \"ask_source\": \"pm\"} to .coordinator-local/em-submit.json, run "
    "coordinator-invoke engine_ask.submit --params-file <that file>, then coordinator-invoke "
    "workflow.fire_wait with its fire_id."
)
_LOOK_UP_PID = object()
_SIBLINGS: dict = {}


def load_sibling(name):
    cached = _SIBLINGS.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _SIBLINGS[name] = mod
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
    conv = payload.get("conversationId")
    if isinstance(conv, str) and conv:
        try:
            if str(HERE) not in sys.path:
                sys.path.insert(0, str(HERE))
            from _unimatrix.session_role import agy_workspace_cwd
            found = agy_workspace_cwd(conv)
            if isinstance(found, str) and found and not under_config_home(found):
                return found
        except Exception:
            pass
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


def _child_session(payload, engine_root=None) -> bool:
    """True unless session_role proves the conversation an EM; a child, or one the store cannot yet prove, never enrolls."""
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from _unimatrix.session_role import may_enroll
        return not may_enroll("agy", payload)
    except Exception:
        return True


def _guidance_role(payload) -> tuple[bool, bool]:
    """Return (suppress repo guidance, proven EM) from one store-evidence read."""
    if not isinstance(payload, dict):
        return True, False
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from _unimatrix.session_role import _is_child, _worker_marks, classify, evidence_for
        if _is_child(_worker_marks(payload, os.environ)):
            return True, False
        evidence = evidence_for("agy", payload)
        return _is_child(evidence), classify("agy", evidence) == "em"
    except Exception:
        return False, False


def _marker_git_root(cwd) -> "str | None":
    """Nearest ancestor of `cwd` (inclusive) holding a `.git`, in example-retrieval-repo's marker form (forward slashes, no trailing slash, lower-cased on Windows); None when there is none."""
    cur = Path(cwd).resolve()
    root = next((p for p in (cur, *cur.parents) if (p / ".git").exists()), None)
    if root is None:
        return None
    text = str(root).replace("\\", "/").rstrip("/") or "/"
    return text.lower() if os.name == "nt" else text


def _agy_child_pids(agy_pid) -> list:
    """Pids of the direct children of `agy_pid` (the Language Server owns the :8767 connection); [] when psutil cannot say."""
    try:
        import psutil
        return [c.pid for c in psutil.Process(agy_pid).children()]
    except Exception:
        return []


def write_rag_markers(payload, agy_pid) -> list:
    """Write a example-retrieval-repo by-pid marker for `agy_pid` and each direct child of it; returns the pids written.

    Marker keys are cwd (from `payload_cwd`), git_root, machine, timestamp and pid, written tmp-then-rename under
    <settings-home>/example-retrieval-repo/sessions/by-pid. No agy pid or no launch dir writes nothing. Never raises:
    a failed write loses only that marker."""
    written = []
    try:
        cwd = payload_cwd(payload)
        if not isinstance(agy_pid, int) or isinstance(agy_pid, bool) or not cwd:
            return written
        import socket
        target_dir = load_sibling("unimatrix-roster").settings_home() / "project-rag" / "sessions" / "by-pid"
        target_dir.mkdir(parents=True, exist_ok=True)
        base = {"cwd": cwd, "git_root": _marker_git_root(cwd), "machine": socket.gethostname(), "timestamp": int(time.time())}
        for pid in dict.fromkeys([agy_pid, *_agy_child_pids(agy_pid)]):
            tmp = None
            try:
                target = target_dir / f"{pid}.json"
                tmp = target_dir / f"{pid}.json.{os.getpid()}.tmp"
                tmp.write_text(json.dumps({**base, "pid": pid}), encoding="utf-8", newline="")
                for attempt in range(5):
                    try:
                        os.replace(tmp, target)
                        break
                    except PermissionError:  # trap: Windows refuses os.replace while a reader holds the target open
                        if attempt == 4:
                            raise
                        time.sleep(0.01)
                tmp = None
                written.append(pid)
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
    return written


def register(payload, agy_pid=_LOOK_UP_PID, engine_root=None) -> bool:
    """Start the leg for payload's conversation; True when a leg record for it exists afterwards."""
    if not isinstance(payload, dict) or _child_session(payload, engine_root):
        return False
    if agy_pid is _LOOK_UP_PID:
        agy_pid = load_sibling("unimatrix-agy-hook-pretool").agy_ancestor_pid()
    if not isinstance(agy_pid, int) or isinstance(agy_pid, bool):
        return False
    write_rag_markers(payload, agy_pid)
    launch = load_sibling("unimatrix-agy-hook-launch")
    roster = launch.load_sibling("unimatrix-roster")
    conv = payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    state = roster.settings_home() / "unimatrix" / "agy-legs"
    cwd = payload_cwd(payload)
    handed = False
    if isinstance(conv, str) and launch.CONV_RE.match(conv):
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
        register_external_session(conv, cwd, record_path, engine_root=engine_root)
        try:
            bind_peer(conv, record_path, payload)
        except TypeError:
            bind_peer(conv, record_path)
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


def _registered_agy_name(conv, settings_dir: Path) -> "str | None":
    if not isinstance(conv, str) or not conv or "/" in conv or "\\" in conv or ".." in conv:
        return None
    try:
        row = json.loads((Path(settings_dir) / "host-sessions" / VENDOR / f"{conv}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if (isinstance(row, dict) and row.get("provider") == VENDOR
            and row.get("address_version") == 1 and "ended_at" not in row
            and isinstance(row.get("name"), str) and row["name"]):
        return row["name"]
    return None


def bind_peer(conv, record, payload=None) -> "str | None":
    """Upsert this conversation into peers.json as an agy peer, named as the router names a leg record.

    Never raises: the leg record already registers the peer with the router, so a peers.json
    failure (lock timeout, conflicting alias) only loses the durable row.
    """
    try:
        router = load_sibling("unimatrix-peer-router")
        roster = load_sibling("unimatrix-roster")
        cwd = json.loads(record.read_text(encoding="utf-8")).get("cwd")
        name = _registered_agy_name(conv, roster.settings_home()) or router.readable_peer_name(VENDOR, conv, cwd)
        hook = load_sibling("unimatrix-codex-hook-sessionstart")
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from _unimatrix import session_role
        status = hook.register_peer(router.default_peers_file(), name, VENDOR, conv,
                                    role=session_role.peer_role(VENDOR, payload or {"conversationId": conv}))
        reap_dead_peers(hook, router.default_peers_file(), keep=conv)
        return status
    except Exception:
        return None


def reap_dead_peers(hook, peers_file, keep=None) -> list:
    """Drop agy peers.json rows whose leg record is absent or whose leg pid is dead or replaced.

    `keep` is a target never dropped (the row just bound: its leg may not be observable yet).
    Never raises; returns the dropped row names. Non-agy rows are never touched."""
    try:
        from _unimatrix.adapters.agy import reap_child_legs
        children = set(reap_child_legs())
        orphans = load_sibling("unimatrix-liveness").agy_peer_rows_orphaned()
        targets = {t for _, t in orphans if t != keep} | (children - {keep})
        return hook.drop_peer_rows(peers_file, targets) if targets else []
    except Exception:
        return []


def _agy_settings_path() -> Path:
    """Return Agy's settings path without loading the engine."""
    env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if env:
        return Path(env) / "settings.json"
    try:
        from _unimatrix import paths as _upaths
        home = getattr(_upaths, "real_home", Path.home)()
    except ImportError:
        home = Path.home()
    return Path(home) / ".gemini" / "antigravity-cli" / "settings.json"


def _trusted_workspaces() -> "list[Path] | None":
    """Resolved `trustedWorkspaces` from agy settings; None when the settings are unreadable or malformed."""
    try:
        raw = json.loads(_agy_settings_path().read_text(encoding="utf-8")).get("trustedWorkspaces")
        if isinstance(raw, dict):
            raw = list(raw)
        if not isinstance(raw, list):
            return None
        return [Path(w).resolve() for w in raw if isinstance(w, str) and w]
    except Exception:
        return None


def _repo_claude_md(cwd, max_bytes=16000) -> str | None:
    """Collect standing repo conventions (CLAUDE.md, else AGENTS.md) from nearest .git root down to cwd, with overflow pointers within max_bytes.

    An AGENTS.md section is skipped when cwd or an ancestor is in agy's `trustedWorkspaces`: agy loads it natively there.
    CLAUDE.md sections always stay; unreadable settings keep every section."""
    if not isinstance(cwd, str) or not cwd:
        return None
    cur = Path(cwd).resolve()
    if not cur.is_dir():
        return None
    trusted = _trusted_workspaces()
    agy_loads_agents = bool(trusted) and any(t == cur or t in cur.parents for t in trusted)
    chain = [cur, *cur.parents]
    git_idx = next((i for i, p in enumerate(chain) if (p / ".git").exists()), None)
    dirs = list(reversed(chain[: git_idx + 1])) if git_idx is not None else [cur]
    seen = set()
    sections = []
    sources = []
    truncated = False
    for d in dirs:
        candidate = next((p for p in (d / "CLAUDE.md", d / "AGENTS.md") if p.is_file()), None)
        if candidate is None or (agy_loads_agents and candidate.name == "AGENTS.md"):
            continue
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        with candidate.open(encoding="utf-8", errors="replace") as stream:
            raw = stream.read(max_bytes + 1)
        source_truncated = len(raw) > max_bytes
        truncated = truncated or source_truncated
        content = raw.strip()
        if content or source_truncated:
            sources.append((candidate, resolved))
            sections.append(f"[Project standing conventions: {resolved}]\n{content}")
    if not sections:
        return None
    text = "\n\n".join(sections)
    encoded = text.encode("utf-8")
    if not truncated and len(encoded) <= max_bytes:
        return text
    footer = "\n\nTruncated project conventions. Read complete sources:\n" + "\n".join(str(resolved) for _, resolved in sources)
    if len(footer.encode("utf-8")) > max_bytes:
        depths = {"CLAUDE.md": [], "AGENTS.md": []}
        for candidate, _ in sources:
            depths[candidate.name].append(str(len(cur.relative_to(candidate.parent).parts)))
        footer = "\n\nTruncated project conventions. Read these files at ancestor depths (0=launch cwd, 1=parent):\n"
        footer += "\n".join(f"{name}: {', '.join(values)}" for name, values in depths.items() if values)
    if len(footer.encode("utf-8")) > max_bytes:
        footer = "\n\nTruncated. Read CLAUDE.md or AGENTS.md at cwd and each ancestor through the project root."
    available = max_bytes - len(footer.encode("utf-8"))
    kept = []
    used = 0
    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        if used + line_bytes > available:
            break
        kept.append(line)
        used += line_bytes
    return ("".join(kept).rstrip("\r\n") + footer).strip().encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")


def reply(
    registered,
    worker_pointer=None,
    failure=None,
    repo_doctrine=None,
    headless_em_note=None,
) -> dict:
    # Trap: agy (observed 2026-11-04) panics "cannot convert string to message" on a SessionStart
    # systemMessage carrying metadata.user_markdown, despite its own docs; notes go as plain text.
    if registered and headless_em_note:
        lead = [f"{NOTE}\n{headless_em_note}"]
    elif registered:
        lead = [NOTE]
    elif headless_em_note:
        lead = [headless_em_note]
    else:
        lead = []
    notes = lead + [n for n in (worker_pointer, failure, repo_doctrine) if n]
    return {"injectSteps": [{"systemMessage": {"systemMessage": n}} for n in notes]} if notes else {}


def _refresh_vendored(here: str | Path, engine_root: str | Path | None) -> int:
    """Replace each file vendored under `here` whose engine copy (`<engine_root>/coordinator/bin/<rel>`) differs.

    Each replace is temp file + os.replace in the same directory, so a concurrent reader sees the whole
    old or whole new file. A file with no engine counterpart is left alone; the set is `here`'s own
    contents, never the installer's closure. Never raises and never spawns; returns the count replaced.

    A failed replace is named on stderr (never stdout, which carries the hook reply) so a permanently
    failing refresh is visible in the agy hook log. Cost: one size stat per file plus a full read of
    same-size files; process time over the real vendored tree is pinned in test_unimatrix_agy_hook.py.
    A vendored hook that predates this function never refreshes itself: one installer run seeds it.
    invariant: a `here` inside an engine tree (`<tree>/coordinator/bin` beside `coordinator_core`) is source, not a
    vendored copy, and is never written.
    """
    refreshed = 0
    try:
        if not engine_root or (Path(here).resolve().parents[1] / "coordinator_core").is_dir():
            return 0
        src_root = Path(engine_root) / "coordinator" / "bin"
        if not src_root.is_dir():
            return 0
        here = Path(here)
        skip_dirs = {"__pycache__", "agy-legs", "router", "muse-legs", "vibe-advisories", "agy-advisories"}
        for dirpath, dirnames, filenames in os.walk(here):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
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
        payload = json.load(sys.stdin)
        is_child, proven_em = _guidance_role(payload)
        if not is_child:
            _refresh_vendored(HERE, root)
        try:
            pointer = load_sibling("unimatrix-codex-hook-sessionstart").worker_pointer(payload=payload)
        except Exception:
            pointer = None
        failure = None
        repo_doctrine = None
        if not is_child:
            try:
                repo_doctrine = _repo_claude_md(payload_cwd(payload))
            except Exception:
                repo_doctrine = None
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
        headless_em_note = None
        if proven_em and os.environ.get("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "").strip():
            try:
                headless_em_note = load_sibling("unimatrix-agy-hook-pretool").claim_headless_em_note(payload, root, proven_em=proven_em)
            except Exception:
                pass
        out = reply(registered, pointer, failure, repo_doctrine, headless_em_note=headless_em_note)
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
