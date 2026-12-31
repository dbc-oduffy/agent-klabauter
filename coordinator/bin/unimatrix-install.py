#!/usr/bin/env python3
"""Unimatrix installer: Claude Code version-range gate plus copy of the vendored scripts.

Default mode checks `claude --version` against VERIFIED_RANGE; `--install` copies
VENDORED_SCRIPTS into <settings home>/unimatrix. Outside the range the gate refuses;
`--force` downgrades the refusal to a warning. Stdlib only, portable across
macOS, Windows and Linux.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import importlib.util
import ipaddress
import json
import ntpath
import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

MIN_PYTHON = (3, 11)
HOMEBREW_PYTHONS = ("/opt/homebrew/bin/python3", "/usr/local/bin/python3")  # literal: the installer must import without lib/ beside it
_REEXEC_ENV = "UNIMATRIX_INSTALL_REEXEC"


def _gate_pin():
    """The `unimatrix.python` pin when it names a file, else None; best-effort, any failure reads as unset.
    Loads the sibling scripts by path: lib/ need not be importable and this interpreter is the old one."""
    try:
        here = os.path.dirname(os.path.abspath(__file__))

        def load(script):
            spec = importlib.util.spec_from_file_location("unimatrix_gate_" + script[9:-3].replace("-", "_"),
                                                          os.path.join(here, script))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        val = load("unimatrix-autolink.py").pin_key_value(load("unimatrix-roster.py"))
        return val if val and os.path.isfile(val) else None
    except Exception:
        return None


def _runs_modern(exe):
    """True when *exe* starts and reports a version of at least MIN_PYTHON."""
    code = "import sys;sys.exit(0 if sys.version_info>=%r else 1)" % (MIN_PYTHON,)
    try:
        return subprocess.call([exe, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _descriptor_or_devnull(stream) -> int:
    try:
        return stream.fileno()
    except (AttributeError, OSError, ValueError):
        return subprocess.DEVNULL


def _reexec(exe, argv) -> None:
    """Replace this process with *exe* running *argv*; Windows has no true exec, so it relays the exit code."""
    if sys.platform == "win32":
        code = subprocess.call(
            [exe, *argv],
            stdout=_descriptor_or_devnull(sys.stdout),
            stderr=_descriptor_or_devnull(sys.stderr),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raise SystemExit(code)
    os.execv(exe, [exe, *argv])


def ensure_modern_python(version_info=None, platform=None, env=None, pin=None, probe=None, reexec=None, argv=None):
    """Before tomllib is imported: on an interpreter older than MIN_PYTHON, re-exec the same argv under the
    `unimatrix.python` pin, else (darwin) the first HOMEBREW_PYTHONS candidate, that runs MIN_PYTHON or newer;
    none qualifies (or this is already the re-exec) is a SystemExit naming the required version. A no-op otherwise."""
    if tuple(version_info or sys.version_info)[:2] >= MIN_PYTHON:
        return
    env = os.environ if env is None else env
    need = "%d.%d" % MIN_PYTHON
    ran = "%s (%s)" % (sys.executable, ".".join(str(p) for p in tuple(version_info or sys.version_info)[:3]))
    if env.get(_REEXEC_ENV):
        raise SystemExit("unimatrix-install requires Python %s or newer; the re-exec under %s is still older" % (need, ran))
    probe = probe or _runs_modern
    candidates = []
    pinned = (pin or _gate_pin)()
    if pinned:
        candidates.append(pinned)
    if (platform or sys.platform) == "darwin":
        candidates.extend(c for c in HOMEBREW_PYTHONS if os.path.isfile(c) and (os.name == "nt" or os.access(c, os.X_OK)))
    for exe in candidates:
        if probe(exe):
            env[_REEXEC_ENV] = "1"
            (reexec or _reexec)(exe, list(sys.argv if argv is None else argv))
            return
    raise SystemExit("unimatrix-install requires Python %s or newer; running under %s and no pinned or Homebrew "
                     "Python %s was found (set machine-local unimatrix.python to one)" % (need, ran, need))


ensure_modern_python()

import tomllib
import tempfile
import types
from collections import namedtuple
from pathlib import Path

INSTALL_CLASS = True  # copies vendored scripts into the settings home; see door_install.declared_install_class

# Half-open: lower bound inclusive, upper bound exclusive.
VERIFIED_RANGE = ((2, 1, 300), (2, 2, 0))

VENDORED_SCRIPTS = (
    "unimatrix-bridge.py",
    "unimatrix-relay.py",
    "unimatrix-rekey.py",
    "unimatrix-inbox.py",
    "unimatrix-roster.py",
    "unimatrix-peer-contract.py",
    "unimatrix-local-transport.py",
    "unimatrix-peer-codex.py",
    "unimatrix-codex-launch.py",
    "unimatrix-peer-agy.py",
    "unimatrix-peer-grok.py",
    "unimatrix-grok-session-claim.py",
    "unimatrix-agy-leg.py",
    "unimatrix-agy-doorbell.py",
    "unimatrix-agy-sidecar.py",
    "unimatrix-peer-router.py",
    "unimatrix-agy-hook-pretool.py",
    "unimatrix-agy-hook-launch.py",
    "unimatrix-agy-hook-sessionstart.py",
    "unimatrix-codex-hook-sessionstart.py",
    "unimatrix-vibe-hook-sessionstart.py",
    "vibe-status-companion.py",
    "unimatrix-host-guard.py",
    "unimatrix-hook-run.py",
    "coordinator-external-session.py",
    "unimatrix-codex-hook-mcp.py",
    "unimatrix-doctrine-seed.py",
    "unimatrix-autolink.py",
    "unimatrix-inbound-gate.py",
    "unimatrix-liveness.py",
    "unimatrix-mirror-all.py",
    "unimatrix-reshape.py",
    "unimatrix-membership.py",
    "unimatrix-doctor.py",
    "unimatrix-pair.py",
    "unimatrix-install.py",
    "unimatrix-file.py",
    "unimatrix-file-relay.py",
    "unimatrix-passphrase.py",
    "unimatrix-control.py",
    "unimatrix-tui-status-launch.py",
    "headless-em-launch.py",
)

AUTOLINK_SCRIPT = "unimatrix-autolink.py"
_SCRIPT_REF = re.compile(r"unimatrix-[a-z0-9-]+\.py")

AGY_HOOK_KEY = "unimatrix-agy-leg"
AGY_HOOK_SCRIPT = "unimatrix-agy-hook-pretool.py"
AGY_SESSIONSTART_SCRIPT = "unimatrix-agy-hook-sessionstart.py"
AGY_SIDECAR_SCRIPT = "unimatrix-agy-sidecar.py"
AGY_SIDECAR_ID = "unimatrix-agy-leg"
CODEX_SESSIONSTART_SCRIPT = "unimatrix-codex-hook-sessionstart.py"
GUARD_SCRIPT = "unimatrix-host-guard.py"
EXTERNAL_SESSION_SCRIPT = "coordinator-external-session.py"
HOOK_RUNNER_SCRIPT = "unimatrix-hook-run.py"
CODEX_HOOK_MCP_SCRIPT = "unimatrix-codex-hook-mcp.py"
CODEX_HOOK_MCP_SERVER = "coordinator-hooks"
CODEX_HOOK_MCP_TOOL = "hook"
# external-constraint: an mcp_tool input template fails the hook on a missing field, so each names only the
# fields Codex's command input schema marks required (codex-rs/hooks/schema, rust-v0.177.4).
_CODEX_BASE_FIELDS = ("cwd", "hook_event_name", "model", "permission_mode", "session_id", "transcript_path", "turn_id")
CODEX_MCP_EVENT_FIELDS = {
    "PreToolUse": _CODEX_BASE_FIELDS + ("tool_input", "tool_name", "tool_use_id"),
    "PostToolUse": _CODEX_BASE_FIELDS + ("tool_input", "tool_name", "tool_response", "tool_use_id"),
    "UserPromptSubmit": _CODEX_BASE_FIELDS + ("prompt",),
    "Stop": _CODEX_BASE_FIELDS + ("last_assistant_message", "stop_hook_active"),
}
CODEX_HOOK_MCP_ENV_VARS = ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_SESSION_ID",
                           "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_PROVIDER", "COORDINATOR_AGENT_VENDOR",
                           "COORDINATOR_SETTINGS_HOME", "CLAUDE_HOME", "CODEX_HOME")
CODEX_HOOK_MCP_BEGIN = f"# >>> coordinator-managed mcp_servers.{CODEX_HOOK_MCP_SERVER} >>>"
CODEX_HOOK_MCP_END = f"# <<< coordinator-managed mcp_servers.{CODEX_HOOK_MCP_SERVER} <<<"
DOCTRINE_SEED_SCRIPT = "unimatrix-doctrine-seed.py"
PLUGIN_GEN_SCRIPT = "unimatrix-plugin-gen.py"
AGY_PLUGIN_TREE_DIR = "agy-plugin"
# trap: Codex wraps every command hook in `pwsh -NoProfile -Command` (~0.5s CPU each); a ".*" tool matcher on a command hook paid that on every tool call box-wide (2026-12-15). PostToolUse is an mcp_tool handler, so ".*" is affordable there only.
CODEX_SHELL_MATCHER = "Bash|shell|exec_command|apply_patch|Edit|Write|spawn_agent|Agent"
CODEX_POST_TOOL_MATCHER = ".*"
GROK_TOOL_MATCHER = ("Bash|bash|shell|run_command|run_shell_command|"
                     "Edit|Write|MultiEdit|NotebookEdit|edit_file|write_file|"
                     "run_terminal_command|run_terminal_cmd|Shell|search_replace|hashline_edit|"
                     "StrReplace|EditNotebook|Delete|write|"
                     "spawn_subagent")
MUSE_TOOL_MATCHER = "bash|write_file|edit_file|apply_patch|spawn_agent|subagent|subagent_spawn|send_session_message|list_peer_sessions"
VIBE_TOOL_MATCHER = "re:bash|write_file|edit|agents\\.spawn"
GROK_HOOKS_FILE = "coordinator.json"
# agy shell plus every edit tool the engine agy adapter maps to a write guard
# (coordinator_core/host_hooks/agy_adapter.py `_EDIT_TOOLS`); a tool missing here never reaches the guard.
AGY_TOOL_MATCHER = ("run_command|write_file|write_to_file|edit_file|replace_file_content|"
                    "multi_replace_file_content|sed_file|notebook_edit|invoke_subagent")

_BIN_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = _BIN_DIR.parent
SKILLS_ROOT = PLUGIN_ROOT / "skills"

HOST_REGISTRY_REL = ("coordinator_core", "install", "host_registry.py")
DEFERRED_HOSTS_FILE = "deferred-hosts.json"
# Per-host replay the CLI's arrival owes: the steps that need the CLI and so are never run while it is absent.
DEFERRED_ACTIONS = {"codex": ["codex-hook-trust"], "agy": ["agy-plugin-install"], "grok": []}


class HostRegistryUnavailable(RuntimeError):
    """host_registry.py is beside neither this script (lib/) nor the engine source tree."""


def _load_host_registry() -> types.ModuleType:
    """The one host declaration, loaded by file path: the copy installed beside this script (lib/), else the engine
    source tree, else the resolved engine root (an installed plugin copy carries neither beside it).
    HostRegistryUnavailable naming the paths tried when none loads; there is no fallback host list."""
    tried = [_BIN_DIR / "lib" / HOST_REGISTRY_REL[-1], _BIN_DIR.parent.parent.joinpath(*HOST_REGISTRY_REL)]
    for path in tried + [None]:
        if path is None:
            engine, _ = resolve_engine_root()
            if not engine:
                break
            path = Path(engine).joinpath(*HOST_REGISTRY_REL)
            tried.append(path)
        if path.is_file():
            spec = importlib.util.spec_from_file_location("unimatrix_host_registry", path)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod  # dataclass resolution needs the module registered
            try:
                spec.loader.exec_module(mod)
            except Exception:
                sys.modules.pop(spec.name, None)
                raise
            return mod
    raise HostRegistryUnavailable(f"host_registry.py not found; looked in {', '.join(str(p) for p in tried)}")


def __getattr__(name) -> tuple:
    """`HOST_NAMES` is the registry's ids, read at first use: import (--help) never needs the registry."""
    if name == "HOST_NAMES":
        return tuple(_load_host_registry().ids())
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Copied when present beside this installer; the peer doctrine names its installed path.
MUSE_DRAIN = "unimatrix-muse-hook-drain.py"
MUSE_COORDINATOR = "muse-coordinator.py"
VIBE_DRAIN = "unimatrix-vibe-hook-preagent-drain.py"
VIBE_SESSIONSTART_SCRIPT = "unimatrix-vibe-hook-sessionstart.py"
VIBE_WAKE_SCRIPT = "unimatrix-peer-vibe.py"
VIBE_BOOT = "unimatrix-vibe-hook-boot.py"
STATUS_COPY_SCRIPTS = ("statusline-copy.py", "statusline-copy.cmd")
CODEX_HELD_DRAIN = "unimatrix-codex-held-drain.py"
OPTIONAL_SCRIPTS = ("unimatrix-send.py", MUSE_DRAIN, CODEX_HELD_DRAIN, MUSE_COORDINATOR, VIBE_DRAIN, VIBE_WAKE_SCRIPT, VIBE_BOOT, *STATUS_COPY_SCRIPTS)
SEND_SCRIPT = "unimatrix-send.py"

PEER_DOCTRINE_TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "unimatrix" / "peer-doctrine.md"
DOCTRINE_BEGIN = "<!-- BEGIN unimatrix-peer-doctrine (managed by unimatrix-install; edits inside are overwritten) -->"
DOCTRINE_END = "<!-- END unimatrix-peer-doctrine -->"

SEMVER = re.compile(r"\b(\d+)\.(\d+)\.(\d+)\b")

NATIVE_RC_NOTICE = (
    "NOTE: the native same-account /rc route is the first choice for cross-box SendMessage; "
    "Unimatrix is the option for cross-account boxes."
)


def parse_version(text):
    """Return (major, minor, patch) from `claude --version` output; RuntimeError if none."""
    m = SEMVER.search(text or "")
    if not m:
        raise RuntimeError(f"no semver in `claude --version` output: {text!r}")
    return tuple(int(g) for g in m.groups())


def _fmt(v):
    return ".".join(str(p) for p in v)


def check_version(text, force=False):
    """Return ("ok"|"warn"|"refuse", message). `force` turns a refusal into a warning."""
    version = parse_version(text)
    lo, hi = VERIFIED_RANGE
    rng = f">={_fmt(lo)},<{_fmt(hi)}"
    if lo <= version < hi:
        return "ok", f"claude {_fmt(version)} in verified range ({rng})"
    msg = f"claude {_fmt(version)} outside verified range ({rng})"
    if force:
        return "warn", f"WARN: {msg}; continuing because --force"
    return "refuse", f"REFUSE: {msg}; pass --force to override"


def resolve_claude():
    """PATH first, then the default install dirs a non-login ssh PATH lacks; None if absent."""
    exe = shutil.which("claude")
    if exe:
        return exe
    home = Path.home()
    names = ("claude.exe", "claude.cmd") if sys.platform == "win32" else ("claude",)
    dirs = [home / ".local" / "bin", home / ".claude" / "local", home / ".npm-global" / "bin",
            home / ".bun" / "bin", home / ".volta" / "bin"]
    if sys.platform == "win32":
        dirs.append(Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "npm")
    else:
        dirs += [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    for d in dirs:
        for n in names:
            cand = d / n
            if cand.is_file() and _is_executable(cand):
                return str(cand)
    return None


def _is_executable(path):
    """Windows has no exec bit: any file counts; POSIX asks the mode."""
    return sys.platform == "win32" or os.access(path, os.X_OK)


def probe_claude_version():
    """Run `claude --version`; shutil.which resolves claude.cmd on Windows."""
    exe = resolve_claude()
    if not exe:
        raise RuntimeError("claude not found on PATH or in default install dirs; cannot read the harness version")
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30, **kwargs)
    return out.stdout or ""


_UM_PATHS = None


def _um_paths():
    global _UM_PATHS
    if _UM_PATHS is None:
        bin_dir = os.path.dirname(os.path.abspath(__file__))
        has_pkg = "_unimatrix" in sys.modules or os.path.isdir(os.path.join(bin_dir, "_unimatrix"))
        if "_unimatrix" not in sys.modules and os.path.isdir(os.path.join(bin_dir, "_unimatrix")):
            if bin_dir not in sys.path:
                sys.path.insert(0, bin_dir)
        if has_pkg:
            if bin_dir not in sys.path:
                sys.path.insert(0, bin_dir)
            import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
            import _unimatrix.paths as mod  # noqa: E402
            _UM_PATHS = mod
        else:
            _UM_PATHS = False
    return _UM_PATHS or None


def settings_home():
    mod = _um_paths()
    if mod is not None:
        return mod.settings_home()
    env, base = os.environ.get("COORDINATOR_SETTINGS_HOME"), Path.home()
    return Path(env) if env else base / ".agent-coordinator-settings"


def script_closure(src_dir, root=AUTOLINK_SCRIPT):
    """Every unimatrix-*.py script named, transitively, from `root` in src_dir (root included)."""
    # Trap: the scan is textual, so any vendored script whose prose names this installer would drag the
    # installer and everything it names (plugin-gen) into the runtime closure; the installer is never one.
    seen, todo = set(), [root]
    while todo:
        name = todo.pop()
        if name in seen or name == Path(__file__).name:
            continue
        seen.add(name)
        path = Path(src_dir) / name
        if path.is_file():
            todo.extend(_SCRIPT_REF.findall(path.read_text(encoding="utf-8")))
    return seen


ROUTER_SCRIPT = "unimatrix-peer-router.py"
PIPE_MARKER = "PipeServer"
ROUTER_RESTART_REFUSED_RC = 8


def router_closure_digest(src_dir) -> "str | None":
    """sha256 over the sorted (name, bytes) of the router's script closure and lib/*.py in src_dir; None without the
    router script. The router records the same digest of its own directory as `codeDigest` in router.pid.json."""
    root = Path(src_dir)
    if not (root / ROUTER_SCRIPT).is_file():
        return None
    names = sorted(script_closure(root, ROUTER_SCRIPT)) + [f"lib/{p.name}" for p in sorted((root / "lib").glob("*.py"))]
    names += sorted(p.relative_to(root).as_posix() for p in (root / "_unimatrix").rglob("*.py") if "__pycache__" not in p.parts)
    h = hashlib.sha256()
    for name in sorted(names):
        try:
            data = (root / name).read_bytes()
        except OSError:
            continue
        h.update(name.encode("utf-8") + b"\0" + data + b"\0")
    return h.hexdigest()


def router_runs_stale_code(dest):
    """True when the live router's recorded `codeDigest` is absent or differs from the installed closure digest."""
    want = router_closure_digest(dest)
    if want is None:
        return False
    try:
        rec = json.loads((Path(dest) / "router" / "router.pid.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    return not isinstance(rec, dict) or rec.get("codeDigest") != want


def _installed_autolink(dest):
    """The INSTALLED unimatrix-autolink module, so a restart spawns the installed router; None when absent."""
    path = Path(dest) / AUTOLINK_SCRIPT
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("unimatrix_autolink_installed", path)
    mod = importlib.util.module_from_spec(spec)
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = keep
    return mod


def router_is_live(dest):
    """True while a router holds the lease under `dest` (the installed autolink's own check)."""
    try:
        mod = _installed_autolink(dest)
        check = getattr(mod, "router_lock_held", None)
        return bool(check and check(Path(dest)))
    except Exception:
        return False


def installed_router_holder(dest) -> dict:
    """{"pid", "program", "ours"} of whoever routes the box, by the installed autolink's `router_holder`; {} when it cannot say."""
    mod = _installed_autolink(dest)
    ask = getattr(mod, "router_holder", None)
    if ask is None or mod._core_module("paths").native_router(Path(dest)):
        return {}
    holder = ask(mod._roster(), Path(dest))
    return {**holder, "ours": holder["program"] == mod.ROUTER_SCRIPT}


def restart_installed_router(dest, say):
    """Hand the box over to the installed router through the installed autolink's `restart_router`."""
    mod = _installed_autolink(dest)
    restart = getattr(mod, "restart_router", None)
    if restart is None:
        raise RuntimeError(f"installed {AUTOLINK_SCRIPT} has no restart_router")
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        return restart(mod._roster(), Path(dest), say)
    finally:
        sys.dont_write_bytecode = keep


SUPERVISOR_SCRIPTS = ("unimatrix-roster.py", "unimatrix-mirror-all.py")


def converge_installed_supervisors(dest, code_since, say) -> dict:
    """Bring the bridge supervisors onto the installed code through the installed autolink's `converge_supervisors`:
    `{"stopped": [pids], "started": [aliases], "duplicates": [pids]}`. `code_since` is the epoch seconds of this
    install's first copy of a supervisor-closure file, None when it copied none."""
    mod = _installed_autolink(dest)
    converge = getattr(mod, "converge_supervisors", None)
    if converge is None:
        raise RuntimeError(f"installed {AUTOLINK_SCRIPT} has no converge_supervisors")
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        roster = mod._roster()
        return converge(roster, mod.state_dir(roster), say, code_since)
    finally:
        sys.dont_write_bytecode = keep


def refresh_installed_copy(src_dir, dest, say, router_live=None, restart_router=None) -> dict:
    """Copy the changed vendored scripts into `dest`, then restart a live router that runs code other than the
    installed closure: {"copied": [paths], "router": restart result or None}. Unchanged files are untouched.
    Raises what install_scripts or the router restart raises; the caller owns the refusal line."""
    digest_before = router_closure_digest(dest)
    copied = []
    install_scripts(src_dir, dest, copied.append)
    router = None
    if (router_live or router_is_live)(dest) and (digest_before != router_closure_digest(dest) or router_runs_stale_code(dest)):
        router = (restart_router or restart_installed_router)(dest, say) or {}
    return {"copied": copied, "router": router}


INSTALLER_NAME = "unimatrix-install.py"
LAUNCHER_PROVENANCE_SUFFIX = ".provenance.json"


def _launcher_stamp_stale(engine_root) -> "str | None":
    """Why the installed coordinator-invoke launcher was built from other than `engine_root`'s stamp; None when it
    matches or either stamp is unreadable. The reference is the source tree's stamp, never the launcher's own sidecar."""
    try:
        want = (Path(engine_root) / "coordinator_core" / "_engine_stamp").read_text(encoding="utf-8").strip()
        record = json.loads(Path(invoke_launcher_path() + LAUNCHER_PROVENANCE_SUFFIX).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    have = record.get("engine_stamp") if isinstance(record, dict) else None
    # Mirrors door_install.normalize_engine_stamp: drop the `+restart` suffix before comparing.
    have = str(have).strip().split("+", 1)[0] if have else have
    want = want.split("+", 1)[0]
    if not want or not have or have == want:
        return None
    return f"launcher built from engine stamp {str(have)[:12]}, source ships {want[:12]}"


def _installer_copies(dest) -> list:
    """The paths a copy of this installer may sit at: beside the vendored scripts and under the Vibe home."""
    registry = _load_host_registry()
    return [Path(dest) / INSTALLER_NAME, registry.home(registry.spec("mistral")) / "coordinator" / INSTALLER_NAME]


def _engine_run_git() -> "object | None":
    """`coordinator_core.git.run.run_git` with the engine on sys.path, or None when no engine resolves."""
    try:
        from coordinator_core.git.run import run_git
        return run_git
    except ImportError:
        pass
    try:
        if str(_BIN_DIR) not in sys.path:
            sys.path.insert(0, str(_BIN_DIR))
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import ensure_engine_on_path

        ensure_engine_on_path(str(_BIN_DIR / "unimatrix-install.py"))
        from coordinator_core.git.run import run_git
        return run_git
    except Exception:
        return None


def _engine_holds_blob(src_dir, data: bytes) -> bool:
    """True when the engine checkout holding `src_dir` has `data` (raw or CRLF folded to LF) as a git blob: a
    revision this installer's lineage shipped, agent-klabauter's own history or the published mirror's alike."""
    ids = {hashlib.sha1(b"blob %d\0" % len(v) + v).hexdigest() for v in (data, data.replace(b"\r\n", b"\n"))}
    run_git = _engine_run_git()
    if run_git is None:
        return False
    res = run_git(["-C", str(src_dir), "cat-file", "--batch-check"], input=("\n".join(ids) + "\n").encode("ascii"),
                  timeout=10)
    return any(line.split()[1:2] == ["blob"] for line in res.stdout.splitlines())


def installer_copy_is_upgradable(copy, own_bytes: bytes, src_dir) -> bool:
    """True when the installer copy at `copy` equals the engine source or is a blob the engine checkout holds;
    a copy matching neither was edited locally."""
    try:
        data = Path(copy).read_bytes()
    except OSError:
        return False
    if data.replace(b"\r\n", b"\n") == own_bytes.replace(b"\r\n", b"\n"):
        return True
    return _engine_holds_blob(src_dir, data)


def upgrade_installer_copies(src_dir, dest) -> list:
    """Overwrite each existing installer copy that is an unmodified shipped revision and differs from `src_dir`'s
    installer; never creates a copy, never overwrites a locally edited one. Returns the upgraded paths."""
    own = Path(src_dir) / INSTALLER_NAME
    done = []
    if own.is_file():
        own_bytes = own.read_bytes()
        for copy in _installer_copies(dest):
            if copy.is_file() and installer_copy_is_upgradable(copy, own_bytes, src_dir):
                _copy_if_changed(own, copy, done.append)
    return done


def installed_freshness(src_dir, dest, engine_root=None, interpreter=None) -> list:
    """Every installed copy that differs from what this installer ships, as [(path, reason)]; writes nothing.
    Covers the vendored scripts under `dest` (a `dest` that does not exist yet has nothing stale), a copy of this
    installer beside them or under the Vibe home, the Vibe user hooks.toml's stale register-session row, the plugin
    hooks.toml against the generated rows, and the launcher's engine stamp against `engine_root`'s.
    Raises what install_scripts raises for an unusable `src_dir`."""
    stale, src_dir, dest = [], Path(src_dir), Path(dest)
    if dest.is_dir():
        install_scripts(src_dir, dest, lambda p: stale.append(
            (str(p), "differs from source" if Path(p).exists() else "missing")), check=True)
    registry = _load_host_registry()
    own = src_dir / INSTALLER_NAME
    if own.is_file():
        for copy in _installer_copies(dest):
            if copy.is_file() and copy.read_bytes() != own.read_bytes():
                edited = "" if installer_copy_is_upgradable(copy, own.read_bytes(), src_dir) else " and matches no shipped revision (edited locally)"
                stale.append((str(copy), f"installer copy differs from {own}{edited}"))
    if _vibe_stale_state(True) == "updated":
        stale.append((str(_vibe_user_hooks_path()),
                      f"row {VIBE_STALE_ROW} runs {VIBE_STALE_SCRIPT}, which this install no longer ships"))
    hook = vibe_plugin_root() / "ai.mistral.vibe" / "hooks.toml"
    if hook.is_file():
        try:
            want = _vibe_generated_hooks(dest, engine_root, interpreter or _hook_interpreter(True)) \
                + _vibe_split_hooks(hook, hook.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            want = None
        if want is not None and _vibe_state(hook, want) != "present":
            stale.append((str(hook), "plugin hooks differ from the rows this installer generates"))
    reason = _launcher_stamp_stale(engine_root) if engine_root else None
    if reason:
        stale.append((invoke_launcher_path(), reason))
    return stale


class PipeCapabilityRefused(Exception):
    """A win32 install that would ship or keep a router without the Win32 named-pipe transport."""


def _has_pipe_marker(path):
    try:
        return PIPE_MARKER in Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def check_win32_pipe_capability(src_dir, dest_dir):
    """On win32, refuse a source router lacking the pipe transport (which also covers downgrading an
    installed pipe-capable router). No-op elsewhere."""
    if sys.platform != "win32":
        return
    if _has_pipe_marker(Path(src_dir) / ROUTER_SCRIPT):
        return
    installed = _has_pipe_marker(Path(dest_dir) / ROUTER_SCRIPT)
    what = "would downgrade the installed pipe-capable router" if installed else "carries no pipe transport"
    raise PipeCapabilityRefused(
        f"source {ROUTER_SCRIPT} {what}: missing Win32 named-pipe capability ({PIPE_MARKER}); "
        f"install from the klabauter published mirror tree")


def install_scripts(src_dir, dest_dir, on_copy=None, check=False) -> list:
    """Copy VENDORED_SCRIPTS plus the autolink closure from src_dir into dest_dir; return the copied names.
    Raises PipeCapabilityRefused on win32 before any copy when the source router lacks the pipe transport.
    `check` writes nothing: `on_copy` still names each file that would change."""
    _um_paths()
    wanted = list(VENDORED_SCRIPTS) + sorted(script_closure(src_dir) - set(VENDORED_SCRIPTS))
    missing = [n for n in wanted if not (Path(src_dir) / n).is_file()]
    if missing:
        raise FileNotFoundError(f"vendored scripts missing in {src_dir}: {', '.join(missing)}")
    check_win32_pipe_capability(src_dir, dest_dir)
    dest = Path(dest_dir)
    mkdir = (lambda p: None) if check else _mkdir_0755
    mkdir(dest)
    for name in wanted:
        _copy_if_changed(Path(src_dir) / name, dest / name, on_copy, check)
    for name in VENDORED_LIB:
        if (Path(src_dir) / "lib" / name).is_file():
            mkdir(dest / "lib")
            _copy_if_changed(Path(src_dir) / "lib" / name, dest / "lib" / name, on_copy, check)
    registry_src = next((p for p in (Path(src_dir).parent.parent.joinpath(*HOST_REGISTRY_REL),
                                     Path(src_dir) / "lib" / HOST_REGISTRY_REL[-1]) if p.is_file()), None)
    if registry_src:  # the one host declaration ships beside the scripts; _load_host_registry reads dest/lib first
        mkdir(dest / "lib")
        _copy_if_changed(registry_src, dest / "lib" / HOST_REGISTRY_REL[-1], on_copy, check)
    core_pkg = Path(src_dir) / "_unimatrix"
    if core_pkg.is_dir():
        for src_py in sorted(core_pkg.rglob("*.py")):
            if "__pycache__" in src_py.parts:
                continue
            rel = src_py.relative_to(src_dir)
            mkdir((dest / rel).parent)
            _copy_if_changed(src_py, dest / rel, on_copy, check)
    extra = [n for n in OPTIONAL_SCRIPTS if n not in wanted and (Path(src_dir) / n).is_file()]
    for name in extra:
        _copy_if_changed(Path(src_dir) / name, dest / name, on_copy, check)
    if all(name in extra for name in STATUS_COPY_SCRIPTS):
        _install_status_copy_command(dest.resolve(), on_copy, check)
    _install_https_program(Path(src_dir), dest, on_copy, check)
    return wanted + extra


def _install_https_program(src_dir, dest, on_copy, check) -> None:
    """Put this platform's `unimatrix-https` in place; nothing on a platform it is not built for."""
    package = src_dir.parent.parent / "coordinator_core" / "unimatrix_https"
    if not (package / "program.py").is_file():
        return
    spec = importlib.util.spec_from_file_location("unimatrix_https_program", package / "program.py")
    program = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(program)
    placed = program.install(dest / "bin", check)
    if placed and on_copy:
        on_copy(placed)


def _install_status_copy_command(dest, on_copy, check):
    directory = settings_home() / "bin"
    if os.name == "nt":
        target = dest / "statusline-copy.cmd"
        command = directory / target.name
        managed = '@rem Unimatrix statusline-copy\r\n'
        quoted = str(target).replace("%", "%%")
        content = (managed + f'@"{quoted}" %*\r\n').encode("utf-8")
        if command.exists():
            current = command.read_bytes()
            if current == content or not current.startswith(managed.encode("ascii")):
                return
        if not check:
            _mkdir_0755(directory)
            _footer_write(command, content.decode("utf-8"))
    else:
        target = dest / "statusline-copy.py"
        command = directory / "statusline-copy"
        ready = target.is_file() and os.access(target, os.X_OK)
        linked = command.is_symlink() and command.readlink() == target
        if (linked and ready) or (not linked and (command.exists() or command.is_symlink())):
            return
        if not check:
            _mkdir_0755(directory)
            if not ready:
                target.chmod(target.stat().st_mode | 0o111)
            if not linked:
                command.symlink_to(target)
    if on_copy is not None:
        on_copy(command)


def _mkdir_0755(path):
    """Create `path` and each missing ancestor, forcing 0755 on every directory this call creates so a
    restrictive umask cannot leave a directory the session user cannot traverse. Existing directories keep their mode."""
    missing = []
    for p in (path, *path.parents):
        if p.exists():
            break
        missing.append(p)
    for p in reversed(missing):
        try:
            p.mkdir()
        except FileExistsError:
            continue
        if os.name != "nt":
            os.chmod(p, 0o755)


def untraversable_path_dirs(path_env=None):
    """PATH entries that exist as directories but the current user cannot list or traverse (POSIX only; [] on Windows)."""
    if os.name == "nt":
        return []
    bad = []
    for d in (os.environ.get("PATH", "") if path_env is None else path_env).split(os.pathsep):
        if d and d not in bad and os.path.isdir(d) and not os.access(d, os.R_OK | os.X_OK):
            bad.append(d)
    return bad


def _copy_if_changed(src, dst, on_copy=None, check=False) -> None:
    """copy2 unless dst already holds the same bytes: an unchanged script keeps its st_ctime, which the
    relay reap reads as the moment the code last changed."""
    try:
        if dst.read_bytes() == src.read_bytes():
            return
    except OSError:
        pass
    if not check:
        shutil.copy2(src, dst)
    if on_copy is not None:
        on_copy(dst)


VENDORED_LIB = ("python_interp.py", "unimatrix_box_mux.py", "unimatrix_relay_sessions.py", "session_detach.py",
                "unimatrix_pair_contract.py", "cc_invoke.py", "engine_bootstrap.py", "engine_failure.py",
                "machine_local_impl_resolve.py", "unimatrix_far_addresses.py", "unimatrix_capabilities.py", "__init__.py")  # sibling lib/ modules the installed scripts load by path or import; __init__ makes `import lib` put lib/ on sys.path
UNSHIPPED_LIB = ("unimatrix_test_home.py",)  # loaded by path only under UNIMATRIX_TEST_HOME; absent from installs by design


def _lib(name):
    """A sibling lib/ module loaded once by path (the installed layout has no package)."""
    if name not in _LIBS:
        spec = importlib.util.spec_from_file_location(f"unimatrix_lib_{name}", _BIN_DIR / "lib" / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _LIBS[name] = mod
    return _LIBS[name]


_LIBS = {}


def _console_python():
    """A real console CPython for a child argv or a rendered command; OSError when none resolves."""
    found = _lib("python_interp").resolve_console_python()
    if not found:
        raise FileNotFoundError("no console Python interpreter resolvable")
    return found


def _machine_local_spawn():
    """`coordinator_core.machine_local_spawn` with the engine on sys.path, or None when no engine resolves."""
    try:
        from coordinator_core import machine_local_spawn
        return machine_local_spawn
    except ImportError:
        pass
    try:
        sys.path.insert(0, str(_BIN_DIR))
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import ensure_engine_on_path

        ensure_engine_on_path(str(_BIN_DIR / "unimatrix-install.py"))
        from coordinator_core import machine_local_spawn
        return machine_local_spawn
    except Exception:
        return None


def _machine_local_run(run, argv):
    """Run a machine-local reader argv: the injected `run` when a caller supplied one, else the bounded helper.

    A helper that is absent, fails to start or outlives its ceiling reads as exit 2 with a stderr line."""
    if run is not subprocess.run:
        return run(argv, capture_output=True, text=True, timeout=30, creationflags=_sibling("unimatrix-roster.py").no_window())
    helper = _machine_local_spawn()
    done = helper.run_bounded(argv) if helper else None
    return done or subprocess.CompletedProcess(argv, 2, "", "machine-local spawn unavailable, failed or timed out")


_PIN_UNREAD = object()
PYTHON_PIN_KEY = "unimatrix.python"
_PIN_CACHE = {}


def _pin_value():
    """The machine-local `unimatrix.python` value autolink reads, when it names a file; else None. One read per settings home."""
    # Trap: a non-login ssh session carries no env, and the roster's settings_home() is strict.
    os.environ.setdefault("COORDINATOR_SETTINGS_HOME", str(settings_home()))
    roster = _sibling("unimatrix-roster.py")
    home = str(roster.settings_home())
    if home not in _PIN_CACHE:
        try:
            val = _sibling(AUTOLINK_SCRIPT).pin_key_value(roster)
        except (OSError, subprocess.SubprocessError):
            val = None
        _PIN_CACHE[home] = val if val and os.path.isfile(val) else None
    return _PIN_CACHE[home]


def forced_command_interpreter(pin_value=_PIN_UNREAD):
    """Absolute interpreter for the forced command: the one autolink's mirror-all runs (`unimatrix.python`
    pin, else a Homebrew python3 on macOS where sshd's PATH python3 is the CLT stub, else the console python)."""
    if pin_value is _PIN_UNREAD:
        pin_value = _pin_value()
    return _lib("python_interp").unimatrix_python(pin_value, homebrew=HOMEBREW_PYTHONS) or sys.executable


def _hook_interpreter(check=False) -> str:
    """The pinned install interpreter a host hook command runs: `unimatrix.python`, recorded first when unset
    (never under `check`), so a rerun from another Python leaves the written bytes unchanged."""
    if not check:
        record_python_pin()
    return forced_command_interpreter()


def far_path_join(plat) -> "collections.abc.Callable[..., str]":
    """The path join of the far box's platform: ntpath for `win32`, posixpath otherwise (never the host's)."""
    return ntpath.join if plat == "win32" else posixpath.join


def authorized_keys_line(dest_dir, interpreter=None, key_body="<key-body>", file_peer=None, plat=None, from_cidrs=None) -> str:
    """Paste-ready `restrict,command=...` authorized_keys line; `key_body` defaults to the <key-body> placeholder.
    A path with a space is quoted inside the command and each inner quote escaped for sshd.
    `file_peer` (the calling box) makes it the file key's line: the separate unimatrix-file-relay.py
    forced command with a fixed `--peer <box>`. `plat` is the far box's `sys.platform` (default: this host's);
    it picks the path module that joins the script onto `dest_dir`. `from_cidrs` prefixes `from="<cidrs>",`."""
    interp = interpreter or forced_command_interpreter()
    script = "unimatrix-file-relay.py" if file_peer is not None else "unimatrix-relay.py"
    join = far_path_join(plat or sys.platform)
    parts = [f'\\"{p}\\"' if " " in p else p for p in (interp, join(str(dest_dir), script))]
    if file_peer is not None:
        parts += ["--peer", file_peer]
    pin = f'from="{",".join(from_cidrs)}",' if from_cidrs else ""
    return f'{pin}restrict,command="{" ".join(parts)}" ssh-ed25519 {key_body} unimatrix'


def control_authorized_keys_line(key_body, from_cidrs):
    """The control key's full-admin line: pinned only by `from=`, no `command=`, no `restrict`."""
    return f'from="{",".join(from_cidrs)}" ssh-ed25519 {key_body} unimatrix-control'


FAR_DEST_DIR = "~/.agent-coordinator-settings/unimatrix"
FAR_INTERPRETER = "python3"
FROM_CIDRS_PLACEHOLDER = "<from-cidrs>"
_ALIAS_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_SIBLINGS = {}


def _sibling(script):
    """A sibling unimatrix script loaded once from beside this file."""
    if script not in _SIBLINGS:
        spec = importlib.util.spec_from_file_location("unimatrix_" + script[9:-3].replace("-", "_"), _BIN_DIR / script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SIBLINGS[script] = mod
    return _SIBLINGS[script]


def _pub_body(pub_path):
    """The base64 body of an ssh public key file; ValueError when it is not an ssh-ed25519 line."""
    fields = Path(pub_path).read_text(encoding="utf-8").split()
    if len(fields) < 2 or fields[0] != "ssh-ed25519":
        raise ValueError(f"{pub_path} is not an ssh-ed25519 public key")
    return fields[1]


def _mint(priv, comment, run, remint, on_mint=None) -> None:
    """Mint an unencrypted ed25519 key at `priv` with `ssh-keygen -N ""`; `on_mint()` runs once the key is in place.
    A `remint` writes the new key to a sibling path first and replaces the superseded files only after it exists
    (public half first, private half last); a failure before the replace leaves the superseded key untouched.
    Windows: OpenSSH ssh-keygen writes the private key owner-only, so no icacls call is made here (external
    constraint: the ACL is set by ssh-keygen, not this script)."""
    roster = _sibling("unimatrix-roster.py")
    target = Path(str(priv) + ".new") if remint else priv
    side = [target, Path(str(target) + ".pub")]
    if remint:
        for stale in side:
            stale.unlink(missing_ok=True)
    priv.parent.mkdir(parents=True, exist_ok=True)
    try:
        kg = run(["ssh-keygen", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(target)],
                 capture_output=True, text=True, timeout=30, creationflags=roster.no_window())
        if kg.returncode or not target.is_file():
            raise RuntimeError(f"ssh-keygen failed: {(kg.stderr or kg.stdout or '').strip()[:200]}")
    except BaseException:
        if remint:
            for stale in side:
                stale.unlink(missing_ok=True)
        raise
    if remint:
        for part in reversed(side):
            os.replace(part, priv if part == side[0] else Path(str(priv) + ".pub"))
    if on_mint:
        on_mint()


def pair_key(alias, run=subprocess.run, remint=False, on_mint=None, adopt_only=False) -> tuple:
    """Return (private key path, public key body) for this box's pair with `alias`. Reads the key autolink's
    resolve_key finds when it is alias-specific and present; otherwise mints (or adopts an unrecorded file at)
    <settings home>/.secrets/ssh/unimatrix-<alias> and records unimatrix.keys.<alias>. Never overwrites a key
    except under `remint`, which replaces the old pair. The mint is unencrypted; `on_mint()` runs after a mint.
    `adopt_only` returns the found key and otherwise raises RuntimeError naming the alias: it never mints, never
    writes the machine-local record, and refuses `remint` (ValueError).
    RuntimeError when the alias reduces to nothing, the mint fails, or the machine-local record cannot be made."""
    if adopt_only and remint:
        raise ValueError("adopt_only and remint are mutually exclusive")
    autolink, roster = _sibling(AUTOLINK_SCRIPT), _sibling("unimatrix-roster.py")
    found = autolink.resolve_key(
        roster, alias,
        local_fn=autolink.machine_local_key,
        ssh_fn=lambda r, a: autolink.ssh_identity_file(r, a, run=run))
    alias_key = found != roster.default_key() and Path(found).is_file()
    if adopt_only and not alias_key:
        raise RuntimeError(f"no recorded pair key for {alias}: {autolink.KEYS_PREFIX}{alias} is unset or its file is missing")
    if alias_key and not remint:
        priv = Path(found)
    else:
        safe = _ALIAS_UNSAFE.sub("-", alias)
        if not safe.strip("-"):
            raise RuntimeError(f"alias {alias!r} has no usable characters for a key file name")
        priv = Path(found) if alias_key else roster.settings_home() / ".secrets" / "ssh" / f"unimatrix-{safe}"
        reader = roster.settings_home() / "bin" / "_machine_local.py"
        if not reader.is_file():
            raise RuntimeError(f"{reader} is missing; an unrecorded pair key would not be found next run")
        if remint or not priv.is_file():
            _mint(priv, "unimatrix", run, remint, on_mint)
        rec = _machine_local_run(run, [_console_python(), str(reader), "set", f"{autolink.KEYS_PREFIX}{alias}", str(priv)])
        if rec.returncode:
            raise RuntimeError(f"recording {autolink.KEYS_PREFIX}{alias} failed: "
                               f"{(rec.stderr or rec.stdout or '').strip()[:200]}")
    pub = Path(str(priv) + ".pub")
    if not pub.is_file():
        raise RuntimeError(f"{pub} is missing; cannot read the public key of {priv}")
    return priv, _pub_body(pub)


def recorded_pair_keys(run=subprocess.run, peers=None) -> dict:
    """{peer alias: (private key path, public key body)} for each peer in the machine-local `unimatrix.far_boxes`
    registry plus `peers` (member box names the caller asks about), keyed as the box's links key them: the
    `unimatrix.keys.<alias>` record, else the ssh-config IdentityFile `ssh -G <alias>` gives, whose private and
    public key files exist. A record for an alias in neither set (a stray) is never listed. Never mints or
    writes a record. RuntimeError when the reader is missing or the registry read fails, or when a requested
    peer's key file has no `.pub` beside it (a registry-only peer in that state is skipped)."""
    autolink, roster = _sibling(AUTOLINK_SCRIPT), _sibling("unimatrix-roster.py")
    reader = roster.settings_home() / "bin" / "_machine_local.py"
    if not reader.is_file():
        raise RuntimeError(f"{reader} is missing; recorded pair keys cannot be listed")
    r = _machine_local_run(run, [_console_python(), str(reader), "get", autolink.REGISTRY_KEY])
    if r.returncode not in (0, 1):
        raise RuntimeError(f"reading {autolink.REGISTRY_KEY} failed: {(r.stderr or r.stdout or '').strip()[:200]}")
    asked = {t for t in (peers or ()) if autolink.ALIAS_RE.fullmatch(t)}
    aliases = sorted({t for t in re.split(r"[,\s]+", (r.stdout or "") if not r.returncode else "")
                      if t and autolink.ALIAS_RE.fullmatch(t)} | asked)
    out = {}
    for alias in aliases:
        found = autolink.resolve_key(
            roster, alias,
            local_fn=autolink.machine_local_key,
            ssh_fn=lambda ro, a: autolink.ssh_identity_file(ro, a, run=run))
        priv = Path(found)
        pub = Path(str(priv) + ".pub")
        if found == roster.default_key() or not priv.is_file():
            continue
        if not pub.is_file():
            if alias in asked:
                raise RuntimeError(f"pair key for {alias}: {priv} has no public key {pub}; nothing is minted")
            continue
        out[alias] = (priv, _pub_body(pub))
    return out


FILE_KEY_NAME = "unimatrix-file"


def file_key(run=subprocess.run, remint=False, on_mint=None) -> tuple:
    """(private key path, public key line, fingerprint) of this box's file-transfer key, minted at
    <settings home>/.secrets/ssh/unimatrix-file when absent; never overwrites (bar `remint`, which replaces the old
    pair) and never touches the relay key. The mint is unencrypted; `on_mint()` runs after a mint.
    RuntimeError when the mint fails or the minted key does not read back as ssh-ed25519."""
    roster = _sibling("unimatrix-roster.py")
    priv = roster.settings_home() / ".secrets" / "ssh" / FILE_KEY_NAME
    pub = Path(str(priv) + ".pub")
    if remint or not priv.is_file():
        _mint(priv, "unimatrix-file", run, remint, on_mint)
    if not pub.is_file():
        raise RuntimeError(f"{pub} is missing; cannot read the public key of {priv}")
    body = _pub_body(pub)
    fp = run(["ssh-keygen", "-lf", str(pub)], capture_output=True, text=True, timeout=30,
             creationflags=roster.no_window())
    if fp.returncode or not (fp.stdout or "").strip():
        raise RuntimeError(f"ssh-keygen -lf failed: {(fp.stderr or fp.stdout or '').strip()[:200]}")
    return priv, f"ssh-ed25519 {body}", fp.stdout.split()[1]


CONTROL_ALIAS_PREFIX = "unimatrix-control-"


def control_key(box, run=subprocess.run, remint=False) -> tuple:
    """(private key path, public key body) of this box's control key for far box `box`, minted at
    ~/.ssh/unimatrix_control_<box> when absent; never overwrites (bar `remint`) and never touches the relay or file key.
    The mint is always unencrypted: the launch path is `ssh -i` under BatchMode with no agent, so it cannot answer a
    passphrase. RuntimeError when `box` has no usable characters, the mint fails, or the public key is unreadable."""
    safe = _ALIAS_UNSAFE.sub("-", box)
    if not safe.strip("-"):
        raise RuntimeError(f"box {box!r} has no usable characters for a key file name")
    priv = Path.home() / ".ssh" / f"unimatrix_control_{safe}"
    if remint or not priv.is_file():
        _mint(priv, "unimatrix-control", run, remint)
    pub = Path(str(priv) + ".pub")
    if not pub.is_file():
        raise RuntimeError(f"{pub} is missing; cannot read the public key of {priv}")
    return priv, _pub_body(pub)


def peer_ssh_options(box, run=subprocess.run):
    """{"hostkeyalias": ..., "user": ...} that `ssh -G` resolves for the existing `Host` entry of `box`; a value
    ssh did not take from config (no hostkeyalias line, or the default local user) is omitted, never invented."""
    try:
        r = run(["ssh", "-G", "--", box], capture_output=True, text=True, timeout=10,
                creationflags=_sibling("unimatrix-roster.py").no_window())
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode or not isinstance(r.stdout, str):
        return {}
    fields = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition(" ")
        fields.setdefault(k.lower(), v.strip())
    out = {k: fields[k] for k in ("hostkeyalias", "user") if fields.get(k)}
    try:
        if out.get("user") == getpass.getuser():
            del out["user"]
    except (OSError, KeyError, ImportError):
        pass
    return out


def render_ssh_config_block(alias, key_path, host_alias=None, peer_options=None):
    """The near-side `~/.ssh/config` block for the pair; printed, never written. The peer is named by
    hostname (`<name>.local` unless the name is already dotted), never an IP literal. `host_alias` names the
    `Host` entry when it differs from the peer (the control key's `unimatrix-control-<box>`). `peer_options`
    (`peer_ssh_options`) adds the peer's HostKeyAlias and User lines when present."""
    name = alias.rsplit("@", 1)[-1]
    host = name if "." in name else f"{name}.local"
    return (f"Host {host_alias or alias}\n"
            f"    HostName {host}\n"
            f"    AddressFamily inet\n"
            + "".join(f"    {n} {peer_options[k]}\n" for k, n in (("hostkeyalias", "HostKeyAlias"), ("user", "User"))
                      if peer_options and peer_options.get(k))
            + f"    IdentityFile {Path(key_path).as_posix()}\n"
            f"    IdentitiesOnly yes\n")


_PROBE_PROGRAM = (
    "import os, sys\n"
    "h = os.environ.get('COORDINATOR_SETTINGS_HOME')\n"
    "b = os.path.expanduser('~')\n"
    "new, old = os.path.join(b, '.agent-coordinator-settings'), os.path.join(b, '.coordinator-claude-settings')\n"
    "n = lambda p: os.path.normcase(os.path.normpath(p))\n"
    "if h:\n"
    "    h = new if os.path.exists(new) and n(h) == n(old) else h\n"
    "else:\n"
    "    h = old if os.path.exists(old) and not os.path.exists(new) else new\n"
    "print(sys.platform, sys.executable, h, sep='\\t')\n")

_APPEND_PROGRAM = '''import os, sys
body, line = {body!r}, {line!r}
if sys.platform == "win32":
    import ctypes
    if ctypes.windll.shell32.IsUserAnAdmin():
        print("admin")
        raise SystemExit(0)
ssh = os.path.join(os.path.expanduser("~"), ".ssh")
path = os.path.join(ssh, "authorized_keys")
if not os.path.isdir(ssh):
    os.makedirs(ssh)
    if os.name == "posix":
        os.chmod(ssh, 0o700)
text = open(path, encoding="utf-8").read() if os.path.isfile(path) else ""
if any(body in l.split() for l in text.splitlines()):
    print("present")
else:
    with open(path, "a", encoding="utf-8") as f:
        f.write(("" if not text or text.endswith("\\n") else "\\n") + line + "\\n")
    if os.name == "posix":
        os.chmod(path, 0o600)
    print("added")
'''


def _ssh_batch(alias, interp, program, run):
    """Run `interp -` on the far box with `program` on stdin, over the user's own credentials only."""
    return run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", alias, interp, "-"],
               input=program, capture_output=True, text=True, timeout=30,
               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def probe_far(alias, run=subprocess.run):
    """(interpreter name that answered, platform, absolute interpreter, far settings home), or None when no
    authorized link answers with that triple (a relay key's forced command answers with something else)."""
    for py in ("python3", "python"):
        try:
            r = _ssh_batch(alias, py, _PROBE_PROGRAM, run)
        except (OSError, subprocess.SubprocessError):
            continue
        lines = (r.stdout or "").strip().splitlines()
        fields = lines[-1].split("\t") if r.returncode == 0 and lines else []
        if len(fields) == 3 and all(f.strip() for f in fields) and " " not in fields[0]:
            return py, fields[0], fields[1], fields[2]
    return None


_SHELL_PROGRAM = (
    "import winreg\n"
    "try:\n"
    "    print(winreg.QueryValueEx(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\\OpenSSH'), 'DefaultShell')[0])\n"
    "except OSError:\n"
    "    print('')\n")


def far_shell(py, plat, alias, run):
    """The far sshd's command shell: `posix` off win32; on win32 `powershell` when the OpenSSH DefaultShell
    names powershell or pwsh, else `cmd` (also when the registry read fails)."""
    if plat != "win32":
        return "posix"
    try:
        r = _ssh_batch(alias, py, _SHELL_PROGRAM, run)
    except (OSError, subprocess.SubprocessError):
        return "cmd"
    lines = (r.stdout or "").strip().splitlines() if r.returncode == 0 else []
    base = ntpath.basename(lines[-1].strip()).lower() if lines else ""
    return "powershell" if "powershell" in base or "pwsh" in base else "cmd"


def control_far_record_path(box):
    """Where the far invocation record for `box` lives: <settings home>/unimatrix/control-far/<box>.json."""
    return settings_home() / "unimatrix" / "control-far" / f"{_ALIAS_UNSAFE.sub('-', box)}.json"


def write_control_far_record(box, py, plat, interp, home, run=subprocess.run):
    """Atomically write the far invocation record the control client reads: the far platform, absolute interpreter,
    absolute unimatrix-control.py and command shell, all from a successful probe. Returns the record's path."""
    join = ntpath.join if plat == "win32" else posixpath.join
    record = {"platform": plat, "interpreter": interp, "script": join(home, "unimatrix", "unimatrix-control.py"),
              "shell": far_shell(py, plat, box, run)}
    path = control_far_record_path(box)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(record), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def control_from_cidrs(explicit):
    """The `from=` pin for a control key: the `--from-cidr` values, else this box's verified membership
    `from_cidrs`. ValueError naming `--from-cidr` when neither yields a non-empty list or a value is not a CIDR."""
    cidrs = list(explicit or [])
    if not cidrs:
        membership = _sibling("unimatrix-membership.py")
        try:
            members = membership.verified_members(_sibling("unimatrix-roster.py").settings_home())
        except (membership.MembershipError, OSError, ValueError, subprocess.SubprocessError):
            members = []
        me = _sibling("unimatrix-peer-contract.py").local_box()
        cidrs = next((list(m["from_cidrs"]) for m in members if m.get("box") == me and m.get("from_cidrs")), [])
    if not cidrs:
        raise ValueError("no from= pin: pass --from-cidr CIDR (this box's verified membership has no from_cidrs)")
    for c in cidrs:
        try:
            ipaddress.ip_network(c, strict=False)
        except (ValueError, TypeError):
            raise ValueError(f"--from-cidr {c!r} is not a CIDR") from None
    return cidrs


def install_over_link(alias, body, run=subprocess.run, control=False, from_cidrs=None, file_peer=None) -> "tuple[str, str | None]":
    """Append the pair's authorized_keys line on the far box over an already-authorized BatchMode link.
    Returns (status, line): status is added | present | admin | no-link | failed; `line` is the line with the far
    box's own interpreter and relay directory, joined with the far platform's path module (None for no-link);
    `control` makes it the control key's full-admin `from_cidrs`-pinned line and records the probed far invocation
    for the control client. A relay or file-key (`file_peer`) line carries `from=` from `from_cidrs`, else this
    box's verified membership `from_cidrs`, else none.
    Never prompts, never sudo, never the relay key."""
    far = probe_far(alias, run)
    if far is None:
        return "no-link", None
    py, plat, interp, home = far
    if control:
        write_control_far_record(alias, py, plat, interp, home, run)
        line = control_authorized_keys_line(body, from_cidrs)
    else:
        try:
            pin = control_from_cidrs(from_cidrs)
        except (ValueError, OSError):
            if from_cidrs:
                raise
            pin = None
        line = authorized_keys_line(far_path_join(plat)(home, "unimatrix"), interp, body, file_peer=file_peer,
                                    plat=plat, from_cidrs=pin)
    try:
        r = _ssh_batch(alias, py, _APPEND_PROGRAM.format(body=body, line=line), run)
    except (OSError, subprocess.SubprocessError):
        return "failed", line
    out = (r.stdout or "").strip().splitlines()
    status = out[-1] if r.returncode == 0 and out else ""
    return (status if status in ("added", "present", "admin") else "failed"), line


_RELAY_FORCED_SCRIPT = "unimatrix-relay.py"
_FORCED_COMMAND = re.compile(r'command="((?:\\"|[^"])*)"')
_FORCED_INTERP = re.compile(r'^(\s*)(\\"(.*?)\\"|\S+)')


def _same_interpreter(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def rewrite_forced_interpreters(path, interpreter):
    """Rewrite, in the local authorized_keys at `path`, the absolute interpreter of every uncommented line forcing
    unimatrix-relay.py that names a different interpreter than `interpreter` (compared by realpath + normcase).
    Key body, options, other lines, line endings and file mode are untouched; a bare interpreter is never judged.
    Returns the number of lines rewritten (0 when the file is absent or unreadable)."""
    path = Path(path).resolve()
    try:
        text = path.read_bytes().decode("utf-8")  # read_text(newline=) is 3.13+; bytes keep CRLF as-is
    except OSError:
        return 0
    token = f'\\"{interpreter}\\"' if " " in interpreter else interpreter
    changed = 0
    lines = []
    for line in text.splitlines(keepends=True):
        m = _FORCED_COMMAND.search(line)
        if m and not line.lstrip().startswith("#") and _RELAY_FORCED_SCRIPT in line:
            im = _FORCED_INTERP.match(m.group(1))
            old = im and (im.group(3) if im.group(3) is not None else im.group(2))
            if old and (os.path.isabs(old) or old.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", old)) \
                    and not _same_interpreter(old, interpreter):
                inner = m.group(1)[:im.start(2)] + token + m.group(1)[im.end(2):]
                line = line[:m.start(1)] + inner + line[m.end(1):]
                changed += 1
        lines.append(line)
    if changed:
        tmp = path.with_name(path.name + ".unimatrix-tmp")
        tmp.write_text("".join(lines), encoding="utf-8", newline="")
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    return changed


_FORCED_RELAY_PATH = re.compile(r'\\"([^"]*?)(unimatrix-(?:file-)?relay\.py)\\"|(\S*?)(unimatrix-(?:file-)?relay\.py)')


def rewrite_forced_relay_paths(path, dest_dir) -> int:
    """Point every uncommented forced command that runs unimatrix-relay.py or unimatrix-file-relay.py out of a klabauter checkout
    (`.../coordinator/bin/`) at the installed copy in `dest_dir`, which --install refreshes; the checkout is never
    updated by an install, so the far relay otherwise drifts. Lines naming any other directory are left alone.
    Returns the number of lines rewritten (0 when the file is absent or unreadable)."""
    path = Path(path).resolve()
    try:
        text = path.read_bytes().decode("utf-8")  # read_text(newline=) is 3.13+; bytes keep CRLF as-is
    except OSError:
        return 0
    changed = 0
    lines = []
    for line in text.splitlines(keepends=True):
        m = _FORCED_COMMAND.search(line)
        if m and not line.lstrip().startswith("#"):
            inner = m.group(1)
            rm = _FORCED_RELAY_PATH.search(inner)
            folder = rm and (rm.group(1) if rm.group(1) is not None else rm.group(3))
            if folder and folder.replace("\\", "/").rstrip("/").lower().endswith("/coordinator/bin"):
                target = str(Path(dest_dir) / (rm.group(2) or rm.group(4)))
                token = f'\\"{target}\\"' if " " in target else target
                line = line[:m.start(1)] + inner[:rm.start()] + token + inner[rm.end():] + line[m.end(1):]
                changed += 1
        lines.append(line)
    if changed:
        tmp = path.with_name(path.name + ".unimatrix-tmp")
        tmp.write_text("".join(lines), encoding="utf-8", newline="")
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    return changed


def agy_hooks_path():
    """agy's global hook discovery file."""
    return Path.home() / ".gemini" / "config" / "hooks.json"


def agy_plugins_path():
    """agy's global plugin registration file (sibling of hooks.json)."""
    return agy_hooks_path().with_name("plugins.json")


def _plugin_entry_matches(entry, tree):
    if not isinstance(entry, dict) or entry.get("include_only") != [tree.name]:
        return False
    return os.path.normcase(os.path.normpath(str(entry.get("path", "")))) == os.path.normcase(os.path.normpath(str(tree.parent)))


def seed_agy_plugin(path, tree) -> str:
    """Register the generated agy plugin tree in agy's plugins.json; return "created", "added", "pruned" or "present".

    agy scans each `entries` path one level deep, so the entry names the tree's parent and
    `include_only` narrows it to the tree. Entries whose path is absent or under another user profile
    are dropped; other entries and keys are preserved; a re-run changes nothing.
    """
    path, tree = Path(path), Path(tree)
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8") or "{}")
        except ValueError as exc:
            raise ValueError(f"{path} is not valid JSON ({exc}); fix or remove it") from exc
        if not isinstance(data, dict) or not isinstance(data.get("entries", []), list):
            raise ValueError(f"{path} has an unexpected shape (want an object with an `entries` list)")
    entries = data.setdefault("entries", [])
    live = _seed().prune_dead_entries(entries)
    pruned = len(live) != len(entries)
    has = any(_plugin_entry_matches(e, tree) for e in live)
    if has and not pruned:
        return "present"
    if not has:
        live.append({"path": str(tree.parent), "include_only": [tree.name]})
    data["entries"] = live
    existed = path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return "pruned" if has else ("added" if existed else "created")


def unseed_agy_plugin(path, tree):
    """Remove only our registration from plugins.json; return "removed" or "absent"."""
    path, tree = Path(path), Path(tree)
    if not path.exists():
        return "absent"
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc}); fix or remove it") from exc
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return "absent"
    kept = [e for e in entries if not _plugin_entry_matches(e, tree)]
    if len(kept) == len(entries):
        return "absent"
    data["entries"] = kept
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return "removed"


def uninstall_agy_plugin_tree(config_dir) -> str:
    """Delete agy's installed copy of our plugin, `<config_dir>/plugins/coordinator`; return "removed <path>" or "absent".

    `config_dir` is the directory holding plugins.json. A symlink at the tree path is unlinked, never followed.
    """
    tree = Path(config_dir) / "plugins" / "coordinator"
    if tree.is_symlink():
        tree.unlink()
    elif tree.is_dir():
        shutil.rmtree(tree)
    else:
        return "absent"
    return f"removed {tree}"


def _host_install_agy(engine_root=None) -> types.ModuleType:
    """`coordinator_core.install.host_install_agy`, loaded from `engine_root` (else the resolved engine root)."""
    root = engine_root or resolve_engine_root()[0]
    if root:
        return _engine_install_module(root, "host_install_agy")
    return importlib.import_module("coordinator_core.install.host_install_agy")


def register_agy_plugin(tree, plugins_json, out, *, check=False, label="agy plugin", engine_root=None) -> "object | None":
    """Register the staged agy tree natively; return the PluginRegistration (None for an unstaged tree under check).

    invariant: our plugins.json path entry exists only while the native CLI is absent (status deferred) and is
    removed once the native registration is effective, so agy never loads the tree twice.
    """
    host_install_agy = _host_install_agy(engine_root)
    tree = Path(tree)
    if check and not (tree / "plugin.json").is_file():
        print(f"{label}: not staged; nothing to register", file=out)
        return None
    reg = host_install_agy.register_plugin(tree, check=check)
    print(f"{label}: native registration {reg.status}" + "".join(f"; {note}" for note in reg.notes), file=out)
    if check or not reg.ok:
        return reg
    if reg.status == host_install_agy.PLUGIN_DEFERRED:
        print(f"{label}: path entry {seed_agy_plugin(plugins_json, tree)} in {plugins_json}", file=out)
    else:
        unseeded = unseed_agy_plugin(plugins_json, tree)
        if unseeded != "absent":
            print(f"{label}: path entry {unseeded} from {plugins_json}", file=out)
    return reg


def agy_registration_effective(reg, engine_root=None) -> bool:
    host_install_agy = _host_install_agy(engine_root)
    return reg is not None and reg.status in (
        host_install_agy.PLUGIN_REGISTERED, host_install_agy.PLUGIN_UPDATED, host_install_agy.PLUGIN_CURRENT)


def agy_sidecars_dir() -> Path:
    """agy's user sidecar root: one `<sidecar-id>/sidecar.json` folder per sidecar, watched live by agy."""
    return agy_hooks_path().with_name("sidecars")


def agy_sidecar_declaration(dest_dir) -> dict:
    """The agy sidecar.json that launches the installed leg bring-up script.

    agy runs `command` with `args` as an argv (no shell), so the interpreter and script paths need no
    OS quoting: json.dumps escapes backslashes and a space in a path is one argument. snake_case keys and
    a lowercase restart_policy are agy's declared schema.
    """
    return {
        "command": str(_console_python()),
        "args": [str(Path(dest_dir) / AGY_SIDECAR_SCRIPT)],
        "restart_policy": "always",
        "display_name": "Unimatrix agy leg",
        "description": "Brings each agy conversation's unimatrix leg up live at session start, from the credentials agy gives its sidecars.",
    }


def seed_agy_sidecar(root, dest_dir) -> str:
    """Write our sidecar declaration under `root`; return "created", "updated" or "present". Other sidecars are untouched."""
    path = Path(root) / AGY_SIDECAR_ID / "sidecar.json"
    text = json.dumps(agy_sidecar_declaration(dest_dir), indent=2) + "\n"
    existed = path.is_file()
    if existed and path.read_text(encoding="utf-8") == text:
        return "present"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return "updated" if existed else "created"


def unseed_agy_sidecar(root) -> str:
    """Remove only our sidecar folder; return "removed" or "absent"."""
    folder = Path(root) / AGY_SIDECAR_ID
    if not (folder / "sidecar.json").is_file():
        return "absent"
    (folder / "sidecar.json").unlink()
    try:
        folder.rmdir()
    except OSError:
        pass
    return "removed"


def agy_config_path() -> Path:
    """agy's global config.json (sibling of hooks.json); its `sidecars.<id>.enabled` key switches a declared sidecar on."""
    return agy_hooks_path().with_name("config.json")


def _read_agy_config(path) -> dict:
    """The parsed config.json object, `{}` when absent; ValueError (file untouched) when it is not a JSON object."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc}); fix or remove it") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} has an unexpected shape (want a JSON object)")
    return data


def _write_agy_config(path, data) -> None:
    """Atomic temp-file + os.replace write, keeping the existing file's mode (new files are 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".unimatrix-tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if path.exists():
        shutil.copymode(path, tmp)
    else:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def seed_agy_sidecar_enabled(path) -> str:
    """Set `sidecars.<AGY_SIDECAR_ID>.enabled: true` in config.json; return "created", "enabled" or "present".

    Every other key is preserved; a malformed file raises ValueError and is left untouched.
    """
    path = Path(path)
    data = _read_agy_config(path)
    sidecars = data.get("sidecars", {})
    if not isinstance(sidecars, dict):
        raise ValueError(f"{path} has an unexpected `sidecars` shape (want an object)")
    entry = sidecars.get(AGY_SIDECAR_ID)
    if isinstance(entry, dict) and entry.get("enabled") is True:
        return "present"
    existed = path.exists()
    entry = dict(entry) if isinstance(entry, dict) else {}
    entry["enabled"] = True
    data["sidecars"] = {**sidecars, AGY_SIDECAR_ID: entry}
    _write_agy_config(path, data)
    return "enabled" if existed else "created"


def unseed_agy_sidecar_enabled(path) -> str:
    """Remove only our `sidecars.<AGY_SIDECAR_ID>` key (and a `sidecars` object it leaves empty); "removed" or "absent"."""
    path = Path(path)
    data = _read_agy_config(path)
    sidecars = data.get("sidecars")
    if not isinstance(sidecars, dict) or AGY_SIDECAR_ID not in sidecars:
        return "absent"
    del sidecars[AGY_SIDECAR_ID]
    if not sidecars:
        del data["sidecars"]
    _write_agy_config(path, data)
    return "removed"


def codex_hooks_path():
    """Codex's user hook discovery file: $CODEX_HOME/hooks.json, default ~/.codex."""
    env = os.environ.get("CODEX_HOME")
    return (Path(env) if env else Path.home() / ".codex") / "hooks.json"


def _quote_argv(argv):
    return subprocess.list2cmdline(argv) if os.name == "nt" else " ".join(shlex.quote(a) for a in argv)


_NEUTRAL_BARE = re.compile(r"[A-Za-z0-9_@%+=:,./~-]+")


def _neutral_arg(arg) -> str:
    """One argument as a word bash and pwsh parse identically: forward slashes, single-quoted."""
    arg = str(arg).replace("\\", "/")
    if "'" not in arg:
        return f"'{arg}'"
    if not any(c in arg for c in '"$`'):
        return f'"{arg}"'
    raise ValueError(f"cannot quote {arg!r} for both bash and pwsh")


def _short_path(exe) -> str:
    """The Windows 8.3 form of an existing path (no spaces), else the path unchanged."""
    if os.name != "nt":
        return exe
    import ctypes
    buf = ctypes.create_unicode_buffer(32768)
    n = ctypes.windll.kernel32.GetShortPathNameW(exe, buf, 32768)
    return buf.value if 0 < n < 32768 else exe


def _neutral_exe(exe) -> str:
    """The interpreter word as _neutral_command emits it: 8.3 short form when the path needs quoting."""
    exe = str(exe).replace("\\", "/")
    if not _NEUTRAL_BARE.fullmatch(exe):
        exe = _short_path(exe).replace("\\", "/")
    if not _NEUTRAL_BARE.fullmatch(exe) and any(c in exe for c in '"$`'):
        raise ValueError(f"cannot quote interpreter {exe!r} for bash")
    return exe


def _neutral_command(argv) -> str:
    """argv as a command line bash and pwsh both run: a quoted first word is an expression in pwsh,
    so the interpreter stays bare when it can: a path with a space takes its 8.3 short form, and
    only when none exists is it double-quoted (bash-only)."""
    exe, *rest = (str(a).replace("\\", "/") for a in argv)
    exe = _neutral_exe(exe)
    head = exe if _NEUTRAL_BARE.fullmatch(exe) else f'"{exe}"'
    return " ".join([head, *(_neutral_arg(a) for a in rest)])


def _cmd_safe_command(argv) -> str:
    """argv as a command line `cmd /c` splits back into argv: a bare (or 8.3 short) interpreter word,
    every argument double-quoted, forward slashes, no single quote. A quoted interpreter head puts the
    whole line in one more pair of quotes: `cmd /c` strips the outer pair of a line that opens with a quote."""
    exe, *rest = (str(a).replace("\\", "/") for a in argv)
    if any('"' in a for a in rest):
        raise ValueError(f"cannot double-quote {rest!r} for cmd")
    exe = _neutral_exe(exe)
    line = " ".join([exe if _NEUTRAL_BARE.fullmatch(exe) else f'"{exe}"', *(f'"{a}"' for a in rest)])
    return line if _NEUTRAL_BARE.fullmatch(exe) else f'"{line}"'


def _hook_command(dest_dir, script_name, *args, interpreter=None, cmd_safe=False) -> str:
    argv = [interpreter or _console_python(), Path(dest_dir) / script_name, *args]
    if cmd_safe:
        return _cmd_safe_command(argv)
    if os.name == "nt" and script_name in (AGY_HOOK_SCRIPT, AGY_SESSIONSTART_SCRIPT):
        return _quote_argv([str(value).replace("\\", "/") for value in argv])
    return _neutral_command(argv)


def _engine_args(engine_root) -> tuple:
    """invariant: an installed hook command names no engine path; each hook script resolves the engine at run time
    from the settings home (`_unimatrix/hook_roots.py`). `engine_root` stays in the signature for old callers."""
    return ()


def _hook_handler(dest_dir, script_name, *args, interpreter=None, cmd_safe=False) -> dict:
    return {"type": "command",
            "command": _hook_command(dest_dir, script_name, *args, interpreter=interpreter, cmd_safe=cmd_safe),
            "timeout": 10}


def _hook_group(dest_dir, script_name, matcher=None, args=(), interpreter=None, cmd_safe=False) -> dict:
    group = {"hooks": [_hook_handler(dest_dir, script_name, *args, interpreter=interpreter, cmd_safe=cmd_safe)]}
    if matcher:
        group = {"matcher": matcher, **group}
    return group


def agy_hook_entry(dest_dir, engine_root=None, interpreter=None) -> dict:
    """Our hooks.json value: PreToolUse, SessionStart, PreInvocation, and Stop hooks running installed scripts.

    agy groups only tool events (PreToolUse, PostToolUse) under matcher/hooks; non-tool events
    (SessionStart, PreInvocation, Stop) take bare handlers, and agy rejects the whole file
    ("command hook must specify 'command'") when a non-tool event is grouped.
    `interpreter` overrides the console python the commands name. agy runs a hook with `cmd /c` on
    Windows, where a single quote is no delimiter, so there the commands are double-quoted.
    """
    eng = _engine_args(engine_root)
    py = interpreter
    cs = os.name == "nt"
    return {
        "PreToolUse": [_hook_group(dest_dir, AGY_HOOK_SCRIPT, AGY_TOOL_MATCHER, eng, py, cmd_safe=cs)],
        "SessionStart": [_hook_handler(dest_dir, AGY_SESSIONSTART_SCRIPT, *eng, interpreter=py, cmd_safe=cs)],
        "PreInvocation": [_hook_handler(dest_dir, AGY_HOOK_SCRIPT, "--event", "PreInvocation", interpreter=py,
                                        cmd_safe=cs)],
        "Stop": [_hook_handler(dest_dir, AGY_HOOK_SCRIPT, "--event", "Stop", *eng, interpreter=py, cmd_safe=cs)],
    }


def _agy_legacy_quotes(words):
    return os.name == "nt" and any(word.startswith("'") for word in words)


def _command_words(command, *, reject_agy_legacy_quotes=False):
    """A hook command's words, quotes stripped and separators forward-slashed; None when unparseable."""
    try:
        words = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        return None
    if reject_agy_legacy_quotes and _agy_legacy_quotes(words):
        return None
    return [w.strip("\"'").replace("\\", "/") for w in words]


def _entry_shape(value):
    """Reduce runnable commands to their argv after the interpreter word."""
    if isinstance(value, dict):
        shape = {}
        for key, member in value.items():
            if key == "command" and isinstance(member, str):
                words = _command_words(member, reject_agy_legacy_quotes=True)
                shape[key] = ("argv", tuple(words[1:])) if words else member
            else:
                shape[key] = _entry_shape(member)
        return shape
    if isinstance(value, list):
        return [_entry_shape(v) for v in value]
    return value


def _interpreter_dead(word) -> bool:
    """True when a hook command's interpreter word names a path that no longer exists (a bare name is never dead)."""
    return "/" in word and not os.path.exists(word)


def _single_quoted(value) -> bool:
    """True when any hook `command` string in `value` carries a single quote."""
    if isinstance(value, dict):
        return any(_single_quoted(v) if k != "command" else isinstance(v, str) and "'" in v for k, v in value.items())
    if isinstance(value, list):
        return any(_single_quoted(v) for v in value)
    return False


def _agy_entry_current(existing, want) -> bool:
    """True when `existing` runs the same events and argv as `want`, whatever interpreter or quoting it uses;
    on Windows a single-quoted command is stale, since `cmd /c` hands python the quotes."""
    if os.name == "nt" and _single_quoted(existing):
        return False
    return _entry_shape(existing) == _entry_shape(want)


def _first_command(value):
    if isinstance(value, dict):
        if isinstance(value.get("command"), str):
            return value["command"]
        value = list(value.values())
    if isinstance(value, list):
        for v in value:
            found = _first_command(v)
            if found:
                return found
    return None


def _restyle_command(old, new, pinned):
    """`new` re-rendered in `old`'s quoting form: unchanged words and the interpreter keep their raw
    old text (the interpreter is `new`'s when a pin chose it); changed words take old's quote style."""
    if old is None:
        return new
    try:
        old_raw = shlex.split(old, posix=False)
        new_raw = shlex.split(new, posix=False)
    except ValueError:
        return new
    if _agy_legacy_quotes(old_raw):
        return new
    old_words, new_words = _command_words(old), _command_words(new)
    if old_words is not None and old_words[1:] == new_words[1:]:
        return new if pinned else old
    if len(old_raw) != len(new_raw):
        return new if pinned else " ".join([old_raw[0], *new_raw[1:]])
    out = [new_raw[0] if pinned else old_raw[0]]
    for o_raw, o_word, n_raw, n_word in zip(old_raw[1:], old_words[1:], new_raw[1:], new_words[1:]):
        if o_word == n_word:
            out.append(o_raw)
        elif o_raw[:1] in ("'", '"') and o_raw[:1] not in n_word and not any(c in n_word for c in '$`'):
            out.append(f"{o_raw[0]}{n_word}{o_raw[0]}")
        else:
            out.append(n_raw)
    return " ".join(out)


def _restyle_entry(existing, want, pinned):
    if isinstance(want, dict):
        old = existing if isinstance(existing, dict) else {}
        return {k: (_restyle_command(old.get(k) if isinstance(old.get(k), str) else None, v, pinned)
                    if k == "command" and isinstance(v, str) else _restyle_entry(old.get(k), v, pinned))
                for k, v in want.items()}
    if isinstance(want, list):
        old = existing if isinstance(existing, list) else []
        return [_restyle_entry(old[i] if i < len(old) else None, v, pinned) for i, v in enumerate(want)]
    return want


def is_engine_failure(exc) -> bool:
    """True when `exc` is an engine-route cause rather than an op's own error."""
    if str(_BIN_DIR) not in sys.path:
        sys.path.insert(0, str(_BIN_DIR))
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    import engine_failure

    return engine_failure.is_engine_failure(exc)


def _engine_failure_line(exc, effect, cause=None) -> str:
    """One-line `engine_failure.message` for an engine that could not be reached or imported."""
    if str(_BIN_DIR) not in sys.path:
        sys.path.insert(0, str(_BIN_DIR))
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    import engine_failure

    return " ".join(engine_failure.message("unimatrix-install", exc, effect=effect, cause=cause).split())


def external_session_capability(engine_root) -> "tuple[bool, str]":
    """Check the published lifecycle surface without importing ambient engine code."""
    if not engine_root:
        return False, "published engine root unresolved"
    root = Path(engine_root)
    try:
        if not (root / "coordinator_core" / "_engine_stamp").read_bytes():
            return False, "published engine stamp is empty"
        module = root / "coordinator_core" / "session" / "external_registry.py"
        if not module.is_file():
            return False, "published engine lacks session.external_registry; update the engine"
    except OSError as exc:
        return False, _engine_failure_line(exc, "The session capability was not confirmed; nothing was changed.")
    if not (root / "coordinator_core" / "host_hooks" / "session_context.py").is_file():
        return False, "published engine lacks Codex session context; update the engine"
    if not (root / "coordinator_core" / "host_hooks" / "codex_lifecycle.py").is_file():
        return False, "published engine lacks Codex advisory lifecycle; update the engine"
    if not (root / "coordinator_core" / "codex_status" / "hook.py").is_file():
        return False, "published engine lacks Codex usage lifecycle; update the engine"
    return True, "published registration, context, advisory and usage lifecycle present"


def _codex_handler(dest_dir, event, script_name, *args, timeout=10, interpreter=None) -> dict:
    """Codex-only handler: the body runs inside the failure-receipt runner (still one process)."""
    body = (Path(dest_dir) / script_name).as_posix()
    return {"type": "command", "command": _hook_command(
        dest_dir, HOOK_RUNNER_SCRIPT, "--event", event, "--source", "user", "--", body, *args,
        interpreter=interpreter),
        "timeout": timeout}


def _codex_mcp_handler(event, timeout) -> dict:
    """A call on the per-session hook server: no shell, interpreter or console per firing."""
    return {"type": "mcp_tool", "server": CODEX_HOOK_MCP_SERVER, "tool": CODEX_HOOK_MCP_TOOL,
            "input": {"event": {field: "${" + field + "}" for field in CODEX_MCP_EVENT_FIELDS[event]}},
            "timeout": timeout}


def render_codex_hook_mcp_block(dest_dir, interpreter=None) -> str:
    def lit(value) -> str:
        text = str(value).replace("\\", "/")
        # trap: json.dumps escapes non-BMP characters as surrogate pairs, which TOML rejects; a literal string takes them as is.
        return f"'{text}'" if "'" not in text and "\n" not in text else json.dumps(text, ensure_ascii=False)
    return "\n".join((
        CODEX_HOOK_MCP_BEGIN,
        f"[mcp_servers.{CODEX_HOOK_MCP_SERVER}]",
        f"command = {lit(interpreter or _console_python())}",
        f"args = [{lit(Path(dest_dir) / CODEX_HOOK_MCP_SCRIPT)}]",
        "env_vars = [" + ", ".join(json.dumps(name) for name in CODEX_HOOK_MCP_ENV_VARS) + "]",
        CODEX_HOOK_MCP_END, ""))


def seed_codex_hook_mcp(config_path, dest_dir=None, interpreter=None, *, uninstall=False) -> str:
    """Own the managed [mcp_servers.coordinator-hooks] block; returns 'updated', 'present', 'removed' or 'absent'."""
    path = Path(config_path)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    begin, end = text.find(CODEX_HOOK_MCP_BEGIN), text.find(CODEX_HOOK_MCP_END)
    found = begin >= 0 and end > begin
    if found:
        stop = text.find("\n", end)
        head, tail = text[:begin], (text[stop + 1:] if stop >= 0 else "")
    else:
        head, tail = text, ""
    rest = head + tail
    if uninstall:
        if not found:
            return "absent"
        _footer_write(path, rest)
        return "removed"
    block = render_codex_hook_mcp_block(dest_dir, interpreter)
    # invariant: an existing block is replaced where it stands, so a rerun leaves other managed blocks in place.
    wanted = head + block + tail if found else head + ("" if not head or head.endswith("\n") else "\n") + block
    if wanted == text:
        return "present"
    if tomllib.loads(rest).get("mcp_servers", {}).get(CODEX_HOOK_MCP_SERVER) is not None:
        raise ValueError(f"{path} holds an unmanaged [mcp_servers.{CODEX_HOOK_MCP_SERVER}] entry")
    tomllib.loads(wanted)
    path.parent.mkdir(parents=True, exist_ok=True)
    _footer_write(path, wanted)
    return "updated"


def codex_hook_events(dest_dir, engine_root=None, interpreter=None) -> dict:
    """Transport discovery plus engine lifecycle registration and shell guard; every command runs via the runner."""
    extra = _engine_args(engine_root)
    interp = {"interpreter": interpreter}
    start = {"hooks": [_codex_handler(dest_dir, "SessionStart", CODEX_SESSIONSTART_SCRIPT, *extra, **interp),
                       _codex_handler(dest_dir, "SessionStart", EXTERNAL_SESSION_SCRIPT,
                                      "--event", "SessionStart", *extra, timeout=3, **interp)]}
    events = {
        "SessionStart": start,
        "SessionEnd": {"hooks": [_codex_handler(dest_dir, "SessionEnd", EXTERNAL_SESSION_SCRIPT,
                                                "--event", "SessionEnd", *extra, timeout=3, **interp)]},
        "SubagentStart": {"hooks": [_codex_handler(dest_dir, "SubagentStart", EXTERNAL_SESSION_SCRIPT,
                                                   "--event", "SubagentStart", *extra, timeout=3, **interp)]},
        "PreToolUse": {"matcher": CODEX_SHELL_MATCHER, "hooks": [_codex_mcp_handler("PreToolUse", 10)]},
    }
    for event in ("UserPromptSubmit", "PostToolUse", "Stop"):
        events[event] = {"hooks": [_codex_mcp_handler(event, 3)]}
    for event in ("SubagentStop", "PreCompact", "PostCompact"):
        events[event] = {"hooks": [_codex_handler(dest_dir, event, EXTERNAL_SESSION_SCRIPT,
                                                  "--event", event, *extra, timeout=3, **interp)]}
    events["PostToolUse"] = {"matcher": CODEX_POST_TOOL_MATCHER, **events["PostToolUse"]}
    return events



def _load_hooks(path):
    """Return the parsed hooks.json object ({} when absent); ValueError when unreadable or not an object."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path} is not parseable JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def seed_agy_hook(hooks_path, dest_dir, engine_root=None) -> str:
    """Point our key at this install; return "created", "added", "updated" or "present".

    A value we wrote earlier (it carries PreToolUse or SessionStart) is replaced only when its argv
    differs (a missing event, a script path or an older engine root) or Windows cannot
    parse its quoting; a working
    entry is never re-rendered for its interpreter or quoting. A re-render keeps the existing entry's
    interpreter while that file exists (neither the `unimatrix.python` pin nor PATH moves it) and its
    quoting form; a fresh install, or a dead existing interpreter, takes the running console python.
    A hand-customised value and every other key in the file are left byte-identical.
    """
    _refuse_temporary_scripts(hooks_path, dest_dir)
    path = Path(hooks_path)
    existed = path.exists()
    data = _load_hooks(path)
    if AGY_HOOK_KEY in data:
        entry = data[AGY_HOOK_KEY]
        ours = isinstance(entry, dict) and ("PreToolUse" in entry or "SessionStart" in entry)
        if not ours:
            return "present"
        first = _first_command(entry)
        old_words = _command_words(first) if first else None
        dead = bool(old_words) and _interpreter_dead(old_words[0])
        want = agy_hook_entry(dest_dir, engine_root, None if dead else old_words[0] if old_words else None)
        if not dead and _agy_entry_current(entry, want):
            return "present"
        data[AGY_HOOK_KEY] = want if os.name == "nt" and _single_quoted(entry) else _restyle_entry(entry, want, dead)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return "updated"
    data[AGY_HOOK_KEY] = agy_hook_entry(dest_dir, engine_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return "added" if existed else "created"


def unseed_agy_hook(hooks_path):
    """Remove only our key; return "removed" or "absent"."""
    path = Path(hooks_path)
    data = _load_hooks(path)
    if AGY_HOOK_KEY not in data:
        return "absent"
    del data[AGY_HOOK_KEY]
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return "removed"


_CODEX_OWNED_SCRIPTS = (CODEX_SESSIONSTART_SCRIPT, GUARD_SCRIPT, EXTERNAL_SESSION_SCRIPT)


def _codex_ours(group, dest_dir=None):
    """True for a group holding a handler that runs the SessionStart script or the guard."""
    return isinstance(group, dict) and any(
        _codex_owned_handler(h, dest_dir)
        for h in group.get("hooks") or []
    )


def _codex_events(data, path, event="SessionStart"):
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{path} has a non-object `hooks` value")
    events = hooks.setdefault(event, [])
    if not isinstance(events, list):
        raise ValueError(f"{path} has a non-list `hooks.{event}` value")
    return events


def _codex_owned_handler(handler, dest_dir=None):
    return _codex_handler_script(handler, dest_dir) is not None


def _codex_handler_identity(handler) -> str:
    """What `hooks/list` names a handler by: its command, or `mcp:<server>/<tool>` for an mcp_tool handler."""
    if isinstance(handler, dict) and handler.get("type", handler.get("handlerType")) in ("mcp_tool", "mcpTool"):
        return f"mcp:{handler.get('server')}/{handler.get('tool')}"
    return str(handler.get("command", "")) if isinstance(handler, dict) else ""


def _same_settings_dirs(target) -> list:
    """`target` as text, plus the same folder under the other settings-home name when one is a link to the other."""
    target = Path(target)
    names = (SETTINGS_DIRNAME, LEGACY_SETTINGS_DIRNAME)
    found = [target]
    if target.parent.name in names:
        other = target.parent.with_name(names[target.parent.name == names[0]]) / target.name
        if os.path.realpath(other) == os.path.realpath(target):
            found.append(other)
    return [str(d).replace("\\", "/") for d in found]


def _owned_hook_script(handler, dest_dir, scripts) -> "str | None":
    if not isinstance(handler, dict) or not isinstance(handler.get("command"), str):
        return None
    command = handler["command"]
    try:
        argv = [arg.strip("\"'") for arg in shlex.split(command, posix="\\" not in command)]
    except ValueError:
        return None
    if not argv:
        return None
    executable = Path(argv[0].replace("\\", "/")).name
    if re.fullmatch(r"(?:python(?:w|\d+(?:\.\d+)*)?|py)(?:\.exe)?", executable, re.IGNORECASE):
        argv = argv[1:]
        while argv and argv[0] in ("-u", "-B", "-E", "-I", "-s", "-S"):
            argv = argv[1:]
    if not argv:
        return None
    if Path(argv[0].replace("\\", "/")).name == HOOK_RUNNER_SCRIPT and "--" in argv:
        argv = argv[argv.index("--") + 1:]
        if not argv:
            return None
    script_path = argv[0].replace("\\", "/")
    target = dest_dir if dest_dir is not None else settings_home() / "unimatrix"
    directories = _same_settings_dirs(target)
    windows_path = os.name == "nt" or str(target).startswith("\\\\") or re.match(r"^[a-zA-Z]:/", directories[0])
    if windows_path:
        script_path = script_path.casefold()
    script_name = Path(script_path).name
    in_legacy_home = ".coordinator-claude-settings/unimatrix/" in (
        script_path if windows_path else argv[0].replace("\\", "/")
    )
    for script in scripts:
        if in_legacy_home and script_name == (script.casefold() if windows_path else script):
            return script
        for directory in directories:
            wanted = (Path(directory) / script).as_posix()
            if script_path == (wanted.casefold() if windows_path else wanted):
                return script
    return None


def _codex_handler_script(handler, dest_dir=None):
    if _codex_handler_identity(handler) == f"mcp:{CODEX_HOOK_MCP_SERVER}/{CODEX_HOOK_MCP_TOOL}":
        return CODEX_HOOK_MCP_SCRIPT
    return _owned_hook_script(handler, dest_dir, _CODEX_OWNED_SCRIPTS)


def muse_settings_path():
    registry = _load_host_registry()
    return registry.home(registry.spec("muse")) / "settings.json"


def seed_muse_hooks(path, dest, *, uninstall=False, check=False, interpreter=None) -> str:
    path, dest = Path(path), Path(dest).resolve()
    baseline = path.read_bytes() if path.exists() else None
    if baseline is None and uninstall:
        return "absent"
    data = _load_hooks(path)
    before = json.dumps(data)
    if not uninstall:
        _refuse_temporary_scripts(path, dest)
    if not uninstall and not check and not (dest / MUSE_DRAIN).is_file():
        raise ValueError(f"Muse receive hook missing from {dest}")
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{path} has a non-object hooks value")
    if not uninstall:
        interpreter = interpreter or _hook_interpreter(check)

        def muse_command(script, *args) -> str:
            if sys.platform == "win32":
                return subprocess.list2cmdline([str(interpreter), str(dest / script), *args])
            return _hook_command(dest, script, *args, interpreter=interpreter)

        drain = {"matcher": "", "hooks": [{"type": "command", "command": muse_command(
            MUSE_DRAIN, "--settings-home", str(settings_home().resolve()))}]}
        guard = {"matcher": MUSE_TOOL_MATCHER, "hooks": [{"type": "command", "command": muse_command(
            GUARD_SCRIPT, "--host", "muse")}]}
        wanted_by_event = {"SessionStart": drain, "UserPromptSubmit": drain, "PostToolUse": drain, "PreLLMCall": drain,
                           "SessionEnd": drain, "PreToolUse": guard}
    else:
        wanted_by_event = dict.fromkeys(("SessionStart", "UserPromptSubmit", "PostToolUse", "PreLLMCall", "SessionEnd",
                                         "PreToolUse"))
    for event, wanted in wanted_by_event.items():
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"{path} has a non-list hooks.{event}")
        retained = []
        installed = False
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list):
                retained.append(group)
                continue
            other = [h for h in handlers if _owned_hook_script(h, dest, (MUSE_DRAIN, GUARD_SCRIPT)) is None]
            if len(other) == len(handlers):
                retained.append(group)
            else:
                if other:
                    retained.append({**group, "hooks": other})
                if not uninstall and not installed:
                    retained.append(wanted)
                    installed = True
        if not uninstall and not installed:
            retained.append(wanted)
        if retained:
            hooks[event] = retained
        elif groups:
            del hooks[event]
    if hooks:
        data["hooks"] = hooks
    elif "hooks" in data and before != json.dumps(data):
        del data["hooks"]
    if before == json.dumps(data):
        return "absent" if uninstall else "present"
    if check:
        return "removed" if uninstall else "written"
    _write_codex_hooks(path, data, baseline)
    return "removed" if uninstall else "written"


def _write_codex_hooks(path, data, baseline):
    if (path.read_bytes() if path.exists() else None) != baseline:
        raise ValueError(f"{path}: retryable drift during hook merge; rerun enrollment")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _without_codex_handlers(group, dest_dir=None):
    if not _codex_ours(group, dest_dir):
        return group
    foreign = [handler for handler in group.get("hooks") or [] if not _codex_owned_handler(handler, dest_dir)]
    return {**group, "hooks": foreign} if foreign else None


def seed_codex_hook(hooks_path, dest_dir, engine_root=None, interpreter=None):
    """Install owned handlers idempotently, retaining every foreign handler/group."""
    _refuse_temporary_scripts(hooks_path, dest_dir)
    path = Path(hooks_path)
    existed = path.exists()
    baseline = path.read_bytes() if existed else None
    data = _load_hooks(path)
    changed = False
    added = False
    for event, want in codex_hook_events(dest_dir, engine_root, interpreter).items():
        events = _codex_events(data, path, event)
        found = False
        had_owned = any(_codex_ours(group, dest_dir) for group in events)
        updated = []
        for group in events:
            if group == want and not found:
                updated.append(group)
                found = True
            else:
                cleaned = _without_codex_handlers(group, dest_dir)
                if cleaned is not None:
                    updated.append(cleaned)
        if not found:
            updated.append(want)
            added = added or not had_owned
        if events != updated:
            events[:] = updated
            changed = True
    if not changed:
        return "present"
    _write_codex_hooks(path, data, baseline)
    return "created" if not existed else "added" if added else "updated"


def unseed_codex_hook(hooks_path, dest_dir=None):
    """Remove owned handlers individually; mixed foreign groups retain their data."""
    path = Path(hooks_path)
    baseline = path.read_bytes() if path.exists() else None
    data = _load_hooks(path)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return "absent"
    removed = False
    for event in tuple(hooks):
        events = hooks[event]
        if not isinstance(events, list) or not any(_codex_ours(group, dest_dir) for group in events):
            continue
        removed = True
        events[:] = [cleaned for group in events if (cleaned := _without_codex_handlers(group, dest_dir)) is not None]
        if not events:
            del hooks[event]
    if not removed:
        return "absent"
    if not hooks:
        del data["hooks"]
    _write_codex_hooks(path, data, baseline)
    return "removed"


def _event_id(name):
    """Event name normalised so `preToolUse`, `PreToolUse` and `pre_tool_use` compare equal."""
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _codex_expected_handlers(hooks_path, dest_dir=None):
    """Exact (event, command) identities; multiple owned handlers may share an event."""
    hooks = _load_hooks(hooks_path).get("hooks")
    expected = {}
    required = {
        ("SessionStart", CODEX_SESSIONSTART_SCRIPT): 1,
        ("SessionStart", EXTERNAL_SESSION_SCRIPT): 1,
        ("SessionEnd", EXTERNAL_SESSION_SCRIPT): 1,
        ("SubagentStart", EXTERNAL_SESSION_SCRIPT): 1,
        ("PreToolUse", CODEX_HOOK_MCP_SCRIPT): 1,
    }
    required.update({(event, CODEX_HOOK_MCP_SCRIPT): 1 for event in ("UserPromptSubmit", "PostToolUse", "Stop")})
    required.update({(event, EXTERNAL_SESSION_SCRIPT): 1 for event in ("SubagentStop", "PreCompact", "PostCompact")})
    found = dict.fromkeys(required, 0)
    for event, groups in (hooks.items() if isinstance(hooks, dict) else ()):
        for group in groups if isinstance(groups, list) else ():
            for handler in (group.get("hooks") or []) if isinstance(group, dict) else ():
                if not _codex_owned_handler(handler, dest_dir):
                    continue
                command = _codex_handler_identity(handler)
                script = _codex_handler_script(handler, dest_dir)
                identity = (event, script)
                if identity not in required:
                    raise ValueError(f"{script} is on the wrong event {event}")
                found[identity] += 1
                expected[(_event_id(event), command)] = command
    if found != required:
        raise ValueError("hooks.json must hold exactly one owned transport, guard, SessionStart registration and SessionEnd unregister handler")
    return expected


def _put_bin_dir_on_path():
    # trap: a spec-loaded import (tests, the installer run from another cwd) has no script dir on sys.path.
    if "_unimatrix" not in sys.modules and str(_BIN_DIR) not in sys.path:
        sys.path.insert(0, str(_BIN_DIR))


_put_bin_dir_on_path()
from _unimatrix.install_toml import (  # noqa: E402, F401
    _STATUS_DEFAULT,
    _footer_state,
    _footer_write,
    _status_edit,
    _status_profile,
    _toml_chunks,
    _toml_inline,
    seed_codex_status_line,
)
from _unimatrix.codex_reap import reap_codex_home  # noqa: E402
from _unimatrix.off_switch import is_off as _unimatrix_off  # noqa: E402


def _tui_field_edit(text, value, field) -> str:
    """`text` with global tui.<field> set to `value` (removed when None); every other byte is kept."""
    scope = ()
    tui_header = None
    for start, end, chunk, parsed in _toml_chunks(text):
        if chunk.lstrip().startswith("["):
            scope = ()
            branch = parsed
            while isinstance(branch, dict) and len(branch) == 1:
                key, branch = next(iter(branch.items()))
                scope += (key,)
            if scope == ("tui",):
                tui_header = end
            continue
        if scope == ("tui",) and field in parsed:
            replacement = "" if value is None else field + " = " + _toml_inline(value) + "\n"
            return text[:start] + replacement + text[end:]
        if not scope and isinstance(parsed.get("tui"), dict):
            fields = dict(parsed["tui"])
            inline = chunk.split("=", 1)[0].strip() in ("tui", '"tui"', "'tui'")
            if field in fields or inline:
                if value is None:
                    fields.pop(field, None)
                else:
                    fields[field] = value
                prefix = "tui = " if inline else "tui." + field + " = "
                replacement = (prefix + _toml_inline(fields if inline else value) + "\n") if fields else ""
                return text[:start] + replacement + text[end:]
    if value is None:
        return text
    assignment = field + " = " + _toml_inline(value) + "\n"
    return text[:tui_header] + assignment + text[tui_header:] if tui_header is not None else "tui." + assignment + text


def _title_profile(current) -> list:
    """Terminal-title entries the user listed stay in order; thread-name is appended only when absent."""
    if current is None:
        return list(_STATUS_DEFAULT)
    if not isinstance(current, list) or not all(isinstance(item, str) for item in current):
        raise ValueError("tui.terminal_title must be a string array")
    return list(current) if "thread-name" in current else [*current, "thread-name"]


def seed_codex_terminal_title(config_path, *, uninstall=False) -> str:
    """Own only tui.terminal_title; ownership record and restore rule match seed_codex_status_line.
    Returns 'updated', 'present', 'restored', 'retained-customized' or 'absent'."""
    field = "terminal_title"
    path = Path(config_path)
    state_path = path.with_name(".coordinator-terminal-title.json")
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    tui = tomllib.loads(text).get("tui", {})
    if not isinstance(tui, dict):
        raise ValueError("tui must be a table")
    present = field in tui
    current = tui.get(field)
    if uninstall:
        if not state_path.exists():
            return "absent"
        state = _footer_state(state_path)
        if current != state["managed"]:
            return "retained-customized"
        replacement = _tui_field_edit(text, state["original"] if state["present"] else None, field)
        tomllib.loads(replacement)
        _footer_write(path, replacement)
        state_path.unlink()
        return "restored"
    prior = None
    if state_path.exists():
        try:
            prior = _footer_state(state_path)
        except ValueError:
            prior = None
    base = prior["original"] if prior is not None and current == prior["managed"] else current
    if prior is not None and current != prior["managed"] and isinstance(current, list):
        seeded = set(prior["managed"]) - set(prior["original"] or []) - set(_STATUS_DEFAULT)
        base = [item for item in current if item not in seeded]
    wanted = _title_profile(base)
    if wanted == current:
        return "present"
    replacement = _tui_field_edit(text, wanted, field)
    if tomllib.loads(replacement).get("tui", {}).get(field) != wanted:
        raise ValueError(f"terminal title edit did not address global tui.{field}")
    state = _footer_state(state_path) if state_path.exists() else None
    if not isinstance(state, dict) or state.get("version") != 1 or current != state.get("managed"):
        state = {"version": 1, "present": present, "original": base}
    state["managed"] = wanted
    path.parent.mkdir(parents=True, exist_ok=True)
    _footer_write(state_path, json.dumps(state, ensure_ascii=False) + "\n")
    _footer_write(path, replacement)
    return "updated"


def agy_settings_path() -> Path:
    """agy's user settings file, where the `statusLine` command lives."""
    env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    return (Path(env) if env else Path.home() / ".gemini" / "antigravity-cli") / "settings.json"


def grok_config_path():
    """Grok's user config: $GROK_HOME/config.toml, default ~/.grok."""
    env = os.environ.get("GROK_HOME")
    return (Path(env) if env else Path.home() / ".grok") / "config.toml"


def grok_rules_path():
    """Grok's managed peer-doctrine file: $GROK_HOME/rules/unimatrix-peer-doctrine.md (grok loads every *.md there)."""
    return grok_config_path().parent / "rules" / "unimatrix-peer-doctrine.md"


def grok_skills_path() -> Path:
    """Grok's user skills directory: $GROK_HOME/skills, default ~/.grok/skills (one <name>/SKILL.md per skill)."""
    return grok_config_path().parent / "skills"


def grok_present() -> bool:
    """True when grok is on PATH; a leftover $GROK_HOME (default ~/.grok) alone is not presence."""
    # Trap: Path.is_file() swallows only not-found errors; an unreadable PATH entry (EACCES on /usr/local/bin/grok
    # on the Mini) raises and aborted the install, so every probe reads an OSError as absent.
    def _is(probe):
        try:
            return probe()
        except OSError:
            return False

    return any(_is((Path(d.strip('"')) / n).is_file) for d in os.environ.get("PATH", "").split(os.pathsep) if d.strip('"')
               for n in ("grok", "grok.exe", "grok.cmd"))


GROK_SYSTEM_BIN = Path("/usr/local/bin")
GROK_BIN_HINTS = (Path("/opt/homebrew/bin"), Path("~/.grok/bin"), Path("~/.npm-global/bin"), Path("~/.bun/bin"))  # literal: user prefixes grok installs land in, none needing root


def _grok_source(home, path_env, system_bin):
    """An installed grok executable the user can read: PATH first, then the user-prefix hints; never the link target itself."""
    local = home / ".local" / "bin"
    dirs = [Path(d) for d in path_env.split(os.pathsep) if d]
    dirs += [Path(str(h).replace("~", str(home), 1)) if str(h).startswith("~") else h for h in GROK_BIN_HINTS]
    for d in dirs:
        if d in (local, system_bin):
            continue
        cand = d / "grok"
        if cand.is_file() and (os.name == "nt" or os.access(cand, os.X_OK)):
            return cand
    return None


def link_grok_local_bin(home=None, path_env=None, system_bin=None):
    """Symlink an installed grok into ~/.local/bin (0755, created if absent) when `system_bin` (/usr/local/bin) is not
    writable. Returns 'linked', 'present', 'skipped' (system_bin writable or non-POSIX) or 'absent' (no grok found).
    Never invokes sudo; never replaces a non-symlink ~/.local/bin/grok."""
    if os.name == "nt":
        return "skipped"
    home = Path.home() if home is None else Path(home)
    system_bin = GROK_SYSTEM_BIN if system_bin is None else Path(system_bin)
    if os.access(system_bin, os.W_OK | os.X_OK):
        return "skipped"
    link = home / ".local" / "bin" / "grok"
    src = _grok_source(home, os.environ.get("PATH", "") if path_env is None else path_env, system_bin)
    if link.exists():
        return "present"
    if src is None:
        return "absent"
    _mkdir_0755(link.parent)
    if link.is_symlink():
        link.unlink()
    link.symlink_to(src)
    return "linked"


def _on_path(names):
    return any((Path(d) / n).is_file() for d in os.environ.get("PATH", "").split(os.pathsep) if d for n in names)


def host_present(host) -> bool:
    """True when `host` is present: codex and grok only when on PATH, agy on PATH or (POSIX)
    in ~/.local/bin; a leftover home directory is not presence. A presence predicate only: an absent host is still staged (see main), and what
    needs its CLI is deferred."""
    if host == "grok":
        return grok_present()
    if host == "codex":
        return _on_path(("codex", "codex.exe", "codex.cmd"))
    if host == "agy":
        return _on_path(("agy", "agy.exe", "agy.cmd")) or (os.name != "nt" and (Path.home() / ".local" / "bin" / "agy").is_file())
    try:
        return _on_path(_load_host_registry().spec(host).binaries)
    except (HostRegistryUnavailable, KeyError, ValueError, AttributeError):
        return True


def deferred_hosts_path(dest) -> Path:
    """The marker naming hosts staged while their CLI was absent: <dest>/deferred-hosts.json (dest is
    <settings home>/unimatrix by default)."""
    return Path(dest) / DEFERRED_HOSTS_FILE


def read_deferred_hosts(dest) -> dict:
    """{host: {"actions": [...]}} from the marker; {} when absent or unreadable."""
    try:
        data = json.loads(deferred_hosts_path(dest).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    hosts = data.get("hosts") if isinstance(data, dict) else None
    return {h: v for h, v in hosts.items() if isinstance(v, dict)} if isinstance(hosts, dict) else {}


def write_deferred_hosts(dest, hosts) -> str:
    """Write the marker atomically (deleted when `hosts` is empty); returns 'written', 'removed' or 'absent'."""
    path = deferred_hosts_path(dest)
    if not hosts:
        try:
            path.unlink()
        except FileNotFoundError:
            return "absent"
        return "removed"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"version": 1, "hosts": hosts}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return "written"


def record_deferred_hosts(dest, deferred, cleared=(), actions=None) -> str:
    """Add each host in `deferred` (with its `actions` entry, else its DEFERRED_ACTIONS) to the marker and drop
    each in `cleared`; entries for other hosts are kept."""
    current = read_deferred_hosts(dest)
    for h in cleared:
        current.pop(h, None)
    for h in deferred:
        current[h] = {"actions": list((actions or {}).get(h) or DEFERRED_ACTIONS.get(h, []))}
    return write_deferred_hosts(dest, current)


def _is_windowsapps(path):
    return "windowsapps" in str(path).replace("/", "\\").lower().split("\\")


def pwsh_alias_remedy(environ=None, platform=None):
    """On win32, the install-time warning when the first `pwsh` on PATH is the Store/MSIX alias (it cannot run DISM
    cmdlets and a codex sandbox cannot launch it); None otherwise."""
    environ = os.environ if environ is None else environ
    if (platform or sys.platform) != "win32":
        return None
    for entry in (environ.get("PATH") or environ.get("Path") or "").split(os.pathsep):
        if entry and (Path(entry) / "pwsh.exe").is_file():
            if not _is_windowsapps(entry):
                return None
            return (f"pwsh resolves first to the Store/MSIX alias {Path(entry) / 'pwsh.exe'}; remedy: "
                    "winget install Microsoft.PowerShell --scope machine --installer-type wix (elevated), "
                    "which installs %ProgramFiles%\\PowerShell\\7, and put that directory ahead of WindowsApps in PATH")
    return None


def powershell_host(environ=None, platform=None):
    """The PowerShell host to drive Windows setup scripts: MSI pwsh, else a non-WindowsApps pwsh on PATH, else
    Windows PowerShell 5.1; never the MSIX alias. None off Windows or when none exists."""
    environ = os.environ if environ is None else environ
    if (platform or sys.platform) != "win32":
        return None
    base = environ.get("ProgramFiles")
    if base and (Path(base) / "PowerShell" / "7" / "pwsh.exe").is_file():
        return str(Path(base) / "PowerShell" / "7" / "pwsh.exe")
    path = environ.get("PATH") or environ.get("Path") or ""
    for entry in path.split(os.pathsep):
        if entry and not _is_windowsapps(entry) and (Path(entry) / "pwsh.exe").is_file():
            return str(Path(entry) / "pwsh.exe")
    root = environ.get("SystemRoot")
    if root and (Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe").is_file():
        return str(Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    return None


OPENSSH_NEEDS_ADMIN_RC = 3
OPENSSH_FIREWALL_RULE = "OpenSSH-Server-In-TCP"
OPENSSH_STATE_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
$svc = Get-Service sshd
$exe = Join-Path $env:SystemRoot 'System32\OpenSSH\sshd.exe'
$fw = @(Get-NetFirewallRule -Direction Inbound -Action Allow -Enabled True | Get-NetFirewallPortFilter |
        Where-Object { $_.Protocol -eq 'TCP' -and ($_.LocalPort -contains '22') }).Count -gt 0
$f = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
$exists = Test-Path $f
$acl = $null
if ($exists) { $acl = Get-Acl $f }
$sids = @()
if ($acl) { $sids = @($acl.Access | ForEach-Object { $_.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } | Sort-Object -Unique) }
[pscustomobject]@{
  installed = [bool]($svc -or (Test-Path $exe))
  running = [bool]($svc -and $svc.Status -eq 'Running')
  automatic = [bool]($svc -and $svc.StartType -eq 'Automatic')
  firewall22 = $fw
  keys_exists = $exists
  keys_protected = [bool]($acl -and $acl.AreAccessRulesProtected)
  keys_sids = $sids
} | ConvertTo-Json -Compress
"""
OPENSSH_APPLY_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$p = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { Write-Output 'NEEDS_ADMIN'; exit 3 }
if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) { Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0' | Out-Null }
Set-Service -Name sshd -StartupType Automatic
if ((Get-Service sshd).Status -ne 'Running') { Start-Service sshd }
if (-not (Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -DisplayName 'OpenSSH Server (sshd)' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 | Out-Null
}
$f = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
if (-not (Test-Path $f)) { New-Item -ItemType File -Path $f -Force | Out-Null }
& icacls.exe $f /inheritance:r /grant '*S-1-5-32-544:F' '*S-1-5-18:F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw "icacls exited $LASTEXITCODE" }
Write-Output 'OK'
"""
_ADMIN_SIDS = ["S-1-5-18", "S-1-5-32-544"]


def _run_powershell(script, run=subprocess.run, host=None, timeout=120):
    exe = host or powershell_host()
    if exe is None:
        raise OSError("no PowerShell host: neither MSI pwsh nor Windows PowerShell 5.1 found (the Store/MSIX pwsh alias is never used)")
    return run([exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
               capture_output=True, text=True, timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def openssh_state(run=subprocess.run, host=None):
    """The OpenSSH Server receive-side state as a dict (installed, running, automatic, firewall22, keys_*)."""
    done = _run_powershell(OPENSSH_STATE_SCRIPT, run, host, timeout=60)
    if done.returncode != 0:
        raise OSError(f"OpenSSH state query exited {done.returncode}: {(done.stderr or done.stdout or '').strip()[:200]}")
    return json.loads(done.stdout.strip().splitlines()[-1])


def openssh_problems(state):
    """(finding name, text) for each receive-side requirement `state` does not meet; empty when complete."""
    out = []
    if not state.get("installed"):
        out.append(("openssh-server-installed", "OpenSSH Server (sshd) is not installed"))
    if not state.get("running"):
        out.append(("openssh-sshd-running", "the sshd service is not running"))
    if not state.get("automatic"):
        out.append(("openssh-sshd-automatic", "the sshd service start type is not Automatic"))
    if not state.get("firewall22"):
        out.append(("openssh-firewall-22", "no enabled inbound allow rule for TCP 22"))
    sids = sorted(state.get("keys_sids") or [])
    if not state.get("keys_exists"):
        out.append(("openssh-admin-keys-acl", "administrators_authorized_keys does not exist"))
    elif sids != _ADMIN_SIDS or not state.get("keys_protected"):
        out.append(("openssh-admin-keys-acl", "administrators_authorized_keys ACL is not Administrators+SYSTEM with inheritance removed"))
    return out


def apply_openssh_receive(run=subprocess.run, host=None):
    """Install, start and wire OpenSSH Server for receiving (service automatic, firewall 22, admin keys file ACL).

    Returns (rc, output); rc OPENSSH_NEEDS_ADMIN_RC means the shell was not elevated and nothing changed."""
    done = _run_powershell(OPENSSH_APPLY_SCRIPT, run, host, timeout=600)
    return done.returncode, ((done.stdout or "") + (done.stderr or "")).strip()


def openssh_receive_report(out, run=subprocess.run, apply=False, host=None):
    """Print the receive-side status (and, with `apply`, the repair); returns 0 when complete, else 1."""
    try:
        problems = openssh_problems(openssh_state(run, host))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"WARN: openssh receive side not checked: {exc}", file=out)
        return 1
    if problems and apply:
        try:
            rc, text = apply_openssh_receive(run, host)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"WARN: openssh receive side not repaired: {exc}", file=out)
            return 1
        if rc == OPENSSH_NEEDS_ADMIN_RC:
            print("openssh receive side needs an elevated shell: re-run `unimatrix-install.py --openssh-receive` as Administrator", file=out)
            return 1
        if rc != 0:
            print(f"WARN: openssh receive side repair exited {rc}: {text[:300]}", file=out)
            return 1
        try:
            problems = openssh_problems(openssh_state(run, host))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"WARN: openssh receive side not re-checked: {exc}", file=out)
            return 1
    if problems:
        print("openssh receive side incomplete: " + "; ".join(f"{n}: {t}" for n, t in problems)
              + "; remedy: run `unimatrix-install.py --openssh-receive` in an elevated shell", file=out)
        return 1
    print("openssh receive side complete: sshd installed, running, automatic; firewall 22; administrators_authorized_keys ACL", file=out)
    return 0


def grok_hooks_path():
    """Grok's hook registration file: $GROK_HOME/hooks/coordinator.json; grok loads hooks/*.json, never a bare hooks.json."""
    return grok_config_path().parent / "hooks" / GROK_HOOKS_FILE


def grok_hook_entry(dest_dir, engine_root=None):
    """Our grok PreToolUse group: the host guard with `--host grok` over the shell and edit tools."""
    return _hook_group(dest_dir, GUARD_SCRIPT, GROK_TOOL_MATCHER, ("--host", "grok", *_engine_args(engine_root)),
                       interpreter=forced_command_interpreter())


_GROK_SESSIONSTART = "grok-session-start.py"


def _grok_sessionstart_entry():
    """Return the matcher-free SessionStart group when the package has both scripts."""
    script = PLUGIN_ROOT / "hooks" / "scripts" / _GROK_SESSIONSTART
    if not script.is_file() or not script.with_name("grok-session-context.py").is_file():
        return None
    return {"hooks": [{"type": "command", "command": _hook_command(script.parent, script.name, interpreter=forced_command_interpreter()), "timeout": 15}]}


def _grok_owned_handler(handler, event):
    command = str(handler.get("command", "")) if isinstance(handler, dict) else ""
    if event == "SessionStart":
        if not isinstance(handler, dict) or handler.get("type") != "command":
            return False
        try:
            argv = shlex.split(command.replace("\\", "/"))
        except ValueError:
            return False
        return len(argv) == 2 and argv[1].endswith(f"/hooks/scripts/{_GROK_SESSIONSTART}")
    return GUARD_SCRIPT in command and "--host grok" in command.replace("'", "").replace('"', "")


def _grok_group_ours(group):
    return isinstance(group, dict) and any(_grok_owned_handler(h, "PreToolUse") for h in group.get("hooks") or [])


def _grok_pretool(data, path):
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{path} has a non-object `hooks` value")
    events = hooks.setdefault("PreToolUse", [])
    if not isinstance(events, list):
        raise ValueError(f"{path} has a non-list `hooks.PreToolUse` value")
    return events


def _grok_groups_with_entry(groups, event, want):
    """Keep foreign handlers and at most one current owned group."""
    updated, found = [], False
    had_owned = False
    for group in groups:
        handlers = group.get("hooks") if isinstance(group, dict) else None
        foreign = [h for h in handlers if not _grok_owned_handler(h, event)] if isinstance(handlers, list) else handlers
        had_owned |= foreign != handlers
        if want is not None and group == want and not found:
            updated.append(group)
            found = True
        elif foreign == handlers:
            updated.append(group)
        elif foreign:
            updated.append({**group, "hooks": foreign})
    if want is not None and not found:
        updated.append(want)
    return updated, had_owned


def seed_grok_hook(hooks_path, dest_dir, engine_root=None):
    """Install the Grok guard and any available SessionStart hook, preserving foreign registrations."""
    _refuse_temporary_scripts(hooks_path, dest_dir)
    path = Path(hooks_path)
    existed = path.exists()
    data = _load_hooks(path)
    _grok_pretool(data, path)
    hooks = data["hooks"]
    changed = had_owned = False
    for event, want in (("PreToolUse", grok_hook_entry(dest_dir, engine_root)),
                        ("SessionStart", _grok_sessionstart_entry())):
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            continue
        updated, event_owned = _grok_groups_with_entry(groups, event, want)
        had_owned |= event_owned
        if groups != updated:
            changed = True
            if updated:
                hooks[event] = updated
            else:
                del hooks[event]
    if not changed:
        if path.parent.name == "hooks" and (path.parent.parent / "hooks.json").is_file():
            unseed_grok_hook(path.parent.parent / "hooks.json")
        return "present"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if path.parent.name == "hooks" and (path.parent.parent / "hooks.json").is_file():
        unseed_grok_hook(path.parent.parent / "hooks.json")
    return "created" if not existed else "updated" if had_owned else "added"


def refresh_grok_hook(hooks_path, dest_dir, engine_root=None) -> str:
    """Bring an installed Grok group to current emitter output; return "absent", "present" or "updated".

    One small JSON read and no spawn. Creates nothing: a file with no owned group is "absent" and stays
    untouched, and a current file is not rewritten. An unresolved engine root is "absent" too, so a
    working `--engine-root` is never rendered away."""
    path = Path(hooks_path)
    if engine_root is None or not path.is_file():
        return "absent"
    hooks = _load_hooks(path).get("hooks")
    events = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    if not isinstance(events, list) or not any(_grok_group_ours(g) for g in events):
        return "absent"
    return seed_grok_hook(path, dest_dir, engine_root)


def unseed_grok_hook(hooks_path):
    """Remove owned Grok guard and SessionStart handlers; return "removed" or "absent"."""
    path = Path(hooks_path)
    data = _load_hooks(path)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return "absent"
    changed = False
    for event in ("PreToolUse", "SessionStart"):
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        updated, _ = _grok_groups_with_entry(groups, event, None)
        if groups == updated:
            continue
        changed = True
        if updated:
            hooks[event] = updated
        else:
            del hooks[event]
    if not changed:
        return "absent"
    if not hooks:
        del data["hooks"]
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return "removed"


#: The one installed status-line entrypoint every host runs as `<settings-home>/bin/statusline <host>`.
STATUS_LINE_DOOR = "statusline"
# Forms earlier installs wrote; recognised only so a re-install replaces them.
_LEGACY_TUI_STATUS_MODULE = "coordinator_core.tui_status"
_LEGACY_TUI_STATUS_LAUNCHER = "unimatrix-tui-status-launch.py"
_LEGACY_TUI_STATUS_BOOT = ("import runpy,sys;sys.path.insert(0,sys.argv.pop(1));"
                           f"runpy.run_module('{_LEGACY_TUI_STATUS_MODULE}',run_name='__main__')")


# Trap: Grok on Windows spawns `command` as one process image (a quote in it is error 123). A `.ps1`
# image is error 193 ("not a valid Win32 application"); a `.cmd` is the one script form a direct
# spawn runs, since the spawner routes `.cmd`/`.bat` through cmd.exe.
GROK_STATUS_SCRIPT = "coordinator-statusline.cmd"
# Earlier installs wrote these; still ours, so a re-install replaces the value and deletes the file.
GROK_LEGACY_STATUS_SCRIPTS = ("coordinator-statusline.ps1",)


def _grok_cmd_form(host, platform=None) -> bool:
    """True when this host's status line is a path-only script: Grok on Windows starts `command` as one process image."""
    return host == "grok" and (platform or os.name) == "nt"


def status_line_door(platform=None) -> str:
    """`<settings-home>/bin/statusline` (`statusline.exe` on Windows), forward slashes, 8.3-shortened when spaced."""
    door = settings_home() / "bin" / (f"{STATUS_LINE_DOOR}.exe" if (platform or os.name) == "nt" else STATUS_LINE_DOOR)
    text = str(door)
    return (_short_path(text) if " " in text else text).replace("\\", "/")


def _grok_status_script_text(platform=None) -> str:
    """The `.cmd` body: the installed door with the host argument; stdin is inherited."""
    return f'@echo off\r\n"{status_line_door(platform).replace("%", "%%")}" grok\r\n'


def _tui_status_command(host, config_dir=None, platform=None) -> str:
    """The host's status-line command: the installed door and the host name, with no interpreter or engine path.

    Grok on Windows (with a `config_dir`) gets only the path of the `.cmd` that runs the door.
    """
    if config_dir and _grok_cmd_form(host, platform):
        script = Path(config_dir) / GROK_STATUS_SCRIPT
        return (_short_path(str(script)) if " " in str(script) and script.exists() else str(script)).replace("\\", "/")
    return _quote_argv([status_line_door(platform), host])


def _status_command_ours(value, host) -> bool:
    """True when a host's status-line value is one this installer wrote, in any engine root or form."""
    cmd = value.get("command") if isinstance(value, dict) else None
    if not isinstance(cmd, str):
        return False
    try:
        argv = shlex.split(cmd, posix=os.name != "nt")
    except ValueError:
        return False
    argv = [a.strip('"') for a in argv]
    name = lambda a: Path(a.replace("\\", "/")).name
    if len(argv) == 1 and host == "grok" and name(argv[0]) in (GROK_STATUS_SCRIPT, *GROK_LEGACY_STATUS_SCRIPTS):
        return True
    if len(argv) == 2 and name(argv[0]) in (STATUS_LINE_DOOR, f"{STATUS_LINE_DOOR}.exe") and argv[1] == host:
        return True
    if argv[-3:] == ["-m", _LEGACY_TUI_STATUS_MODULE, host]:
        return True
    if len(argv) == 4 and name(argv[1]) == _LEGACY_TUI_STATUS_LAUNCHER and argv[3] == host:
        return True
    return len(argv) == 5 and argv[1] == "-c" and argv[2] == _LEGACY_TUI_STATUS_BOOT and argv[4] == host


def _agy_status_norm(value):
    """agy's statusLine with a `type` key of `""` or `"command"` dropped.

    Trap: agy turns an untyped `{"command": ...}` into `{"type": "", "command": ...}`; compared raw, our
    own value never reads as present and the post-edit check refuses every re-install.
    """
    if isinstance(value, dict) and value.get("type") in ("", "command"):
        return {k: v for k, v in value.items() if k != "type"}
    return value


def _host_status_value(host, text, command):
    """(current status-line value or None, the value we install) for one host's config text."""
    if host == "agy":
        data = json.loads(text or "{}")
        if not isinstance(data, dict):
            raise ValueError("agy settings must be a JSON object")
        return _agy_status_norm(data.get("statusLine")), {"command": command}
    ui_table = tomllib.loads(text or "").get("ui", {})
    if not isinstance(ui_table, dict):
        raise ValueError("ui must be a table")
    return ui_table.get("status_line"), {"type": "command", "command": command}


def _host_status_apply(host, base, command):
    if host == "agy":
        data = json.loads(base or "{}")
        data["statusLine"] = {"command": command}
        return json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    head = base if not base or base.endswith("\n") else base + "\n"
    sep = "\n" if head and not head.endswith("\n\n") else ""
    return head + sep + "[ui.status_line]\ntype = \"command\"\ncommand = " + json.dumps(command, ensure_ascii=False) + "\n"


def _host_status_state(path):
    state = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(state, dict) or state.get("version") != 1 or type(state.get("existed")) is not bool or
            not isinstance(state.get("before"), str) or not isinstance(state.get("after"), str) or
            not isinstance(state.get("managed"), dict)):
        raise ValueError("invalid status-line ownership record")
    return state


def _refresh_grok_status_script(script: Path) -> bool:
    """Write the Windows Grok `.cmd` when its body is not the door call; True when it changed.

    trap: the `.cmd` path is the config value, so a stale body (an old interpreter or engine root)
    reads as `present` unless the body itself is compared.
    """
    body = _grok_status_script_text("nt")
    try:
        if script.read_bytes().decode("utf-8") == body:
            return False
    except (OSError, UnicodeDecodeError):
        pass
    _footer_write(script, body)
    for name in GROK_LEGACY_STATUS_SCRIPTS:
        script.with_name(name).unlink(missing_ok=True)
    return True


def _norm_prefix(path) -> str:
    return re.sub(r"/{2,}", "/", os.path.abspath(os.fspath(path)).replace("\\", "/")).rstrip("/").lower()


def _is_temp_dir_root(path) -> bool:
    roots = [
        tempfile.gettempdir(),
        os.path.realpath(tempfile.gettempdir()),
        "/tmp",
        "/private/tmp",
        "/var/folders",
        "/private/var/folders",
    ]
    for var in ("TMPDIR", "TEMP", "TMP"):
        val = os.environ.get(var)
        if val:
            roots.extend((val, os.path.realpath(val)))
    candidates = (_norm_prefix(path), _norm_prefix(os.path.realpath(os.fspath(path))))
    for root in roots:
        r = _norm_prefix(root)
        if r and any(c == r or c.startswith(r + "/") for c in candidates):
            return True
    return False


def _refuse_temporary_scripts(target, dest) -> None:
    """trap: a test with a settings home of its own, but the real HOME, pointed a box's live hooks at its folder; once that
    was gone, the host ran without a guard. Both in a temporary folder is a sandbox, and fine."""
    if _is_temp_dir_root(dest) and not _is_temp_dir_root(target):
        raise ValueError(f"{target} would start scripts from a temporary folder ({dest})")


def _is_ephemeral_temp_path(path) -> bool:
    if _is_temp_dir_root(path):
        return True
    home_env = os.environ.get("HOME")
    if home_env and _is_temp_dir_root(home_env):
        candidates = (_norm_prefix(path), _norm_prefix(os.path.realpath(os.fspath(path))))
        for hr in (home_env, os.path.realpath(home_env)):
            r = _norm_prefix(hr)
            if r and any(c == r or c.startswith(r + "/") for c in candidates):
                return True
    return False


def _refuse_ephemeral_settings_into_real_config(config_path: Path) -> None:
    if _is_ephemeral_temp_path(config_path):
        return
    sh = settings_home()
    candidates = (_norm_prefix(config_path), _norm_prefix(os.path.realpath(os.fspath(config_path))))
    sh_roots = (_norm_prefix(sh), _norm_prefix(os.path.realpath(os.fspath(sh))))
    inside_settings = any(r and (c == r or c.startswith(r + "/")) for c in candidates for r in sh_roots)
    if not inside_settings and _is_ephemeral_temp_path(sh):
        raise RuntimeError(
            f"refusing to write ephemeral settings-home path ({sh}) into non-ephemeral host config {config_path}"
        )
    refused = _machine_mutation_refusal(config_path, "host config write")
    if refused:
        raise RuntimeError(refused)


def seed_host_status_line(config_path, host, *, uninstall=False) -> str:
    """Own only the agy `statusLine` / Grok `[ui.status_line]` value; restore only while it remains our exact value.

    The ownership record keeps the pre-install text, so an untouched file returns byte for byte; a file
    edited since is repaired structurally. A status line the user set is never overwritten.
    """
    path = Path(config_path)
    if not uninstall:
        _refuse_ephemeral_settings_into_real_config(path)
    state_path = path.with_name(f".coordinator-status-line-{host}.json")
    text = path.read_bytes().decode("utf-8") if path.exists() else None
    command = _tui_status_command(host, path.parent)
    script = path.with_name(GROK_STATUS_SCRIPT)
    if uninstall:
        if not state_path.exists():
            return "absent"
        state = _host_status_state(state_path)
        if text is None:
            state_path.unlink()
            return "absent"
        if text == state["after"]:
            if state["existed"]:
                _footer_write(path, state["before"])
            else:
                path.unlink()
        elif host == "agy":
            data = json.loads(text)
            if not isinstance(data, dict) or _agy_status_norm(data.get("statusLine")) != state["managed"]:
                return "retained-customized"
            original = json.loads(state["before"] or "{}").get("statusLine")
            if original is None:
                data.pop("statusLine")
            else:
                data["statusLine"] = original
            _footer_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        else:
            appended = state["after"][len(state["before"]):] if state["after"].startswith(state["before"]) else ""
            if not appended or appended not in text:
                return "retained-customized"
            replacement = text.replace(appended, "", 1)
            tomllib.loads(replacement)
            _footer_write(path, replacement)
        state_path.unlink()
        for name in (GROK_STATUS_SCRIPT, *GROK_LEGACY_STATUS_SCRIPTS):
            path.with_name(name).unlink(missing_ok=True)
        return "restored"
    current, wanted = _host_status_value(host, text, command)
    if current == wanted:
        return "updated" if _grok_cmd_form(host) and _refresh_grok_status_script(script) else "present"
    state = _host_status_state(state_path) if state_path.exists() else None
    if current is not None and _status_command_ours(current, host) and (state is None or text != state["after"]):
        # Our own older value (another engine root, or the bare `-m` form) in an edited file: swap
        # only the command literal so the user's other edits survive.
        old_cmd = current["command"]
        base = state["before"] if state else text
        existed = state["existed"] if state else True
        if host == "agy":
            data = json.loads(text)
            data["statusLine"] = wanted
            replacement = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        else:
            old_literal = next((lit for lit in (json.dumps(old_cmd, ensure_ascii=False), f"'''{old_cmd}'''", f"'{old_cmd}'")
                                if lit in text), None)
            if old_literal is None:
                return "retained-customized"
            replacement = text.replace(old_literal, json.dumps(command, ensure_ascii=False), 1)
    elif current is not None:
        if state is None or text != state["after"]:
            return "retained-customized"
        base, existed = state["before"], state["existed"]
        replacement = _host_status_apply(host, base, command)
    else:
        base, existed = text or "", text is not None
        replacement = _host_status_apply(host, base, command)
    if _host_status_value(host, replacement, command)[0] != wanted:
        raise ValueError("status-line edit did not address the host's status line")
    path.parent.mkdir(parents=True, exist_ok=True)
    if _grok_cmd_form(host):
        _refresh_grok_status_script(script)
    record = {"version": 1, "host": host, "existed": existed, "before": base, "after": replacement, "managed": wanted}
    _footer_write(state_path, json.dumps(record, ensure_ascii=False) + "\n")
    _footer_write(path, replacement)
    return "updated" if text is not None else "created"


AGY_ALLOW_RULE = "command(coordinator-invoke engine_ask.submit)"
AGY_LEGACY_ALLOW_RULE = "command(coordinator-invoke *)"
AGY_PRIOR_ALLOW_RULE = "command(coordinator-invoke engine_ask.submit --params-file .coordinator-local/em-submit.json)"
AGY_ENGINE_OPS = (
    "engine_ask.submit",
    "workflow.fire",
    "workflow.fire_status",
    "workflow.fire_wait",
    "workflow.revise",
)


def invoke_launcher_path():
    """The box's absolute settings-home coordinator-invoke launcher; hosts that refuse a PATH-resolved executable need it spelled out."""
    return str(settings_home() / "bin" / ("coordinator-invoke.exe" if sys.platform == "win32" else "coordinator-invoke"))


def safe_commit_launcher_path():
    """The box's absolute settings-home coordinator-safe-commit launcher."""
    return str(settings_home() / "bin" / ("coordinator-safe-commit.exe" if sys.platform == "win32" else "coordinator-safe-commit"))


def agy_absolute_allow_rule():
    """The submit grant naming coordinator-invoke by its settings-home path, for hosts where the bare name does not resolve."""
    exe = invoke_launcher_path()
    return AGY_ALLOW_RULE.replace("command(coordinator-invoke ", f"command({exe} ", 1)


AGY_MCP_ALLOW_RULE = "mcp(project-rag/*)"
#: That rule and one per server example-retrieval-repo is split into; `index-builder` stays ungranted.
AGY_MCP_ALLOW_RULES = (AGY_MCP_ALLOW_RULE, "mcp(this-repo/*)", "mcp(reference-library/*)")
AGY_BARE_SAFE_COMMIT_RULE = "command(coordinator-safe-commit *)"


def agy_absolute_allow_rules(dest_dir=None, sac_blocked=False) -> list[str]:
    """Full coordinator allowlist for agy `permissions.allow`: engine ops, safe-commit, unimatrix-send, bare doors and project-rag MCP.

    `sac_blocked` swaps the Windows `.exe` launchers, which cannot run, for their `.cmd` siblings; every other rule is unchanged.
    """
    exe, safe_commit = invoke_launcher_path(), safe_commit_launcher_path()
    if sac_blocked and sys.platform == "win32":
        exe, safe_commit = exe.removesuffix(".exe") + ".cmd", safe_commit.removesuffix(".exe") + ".cmd"
    send_script = (Path(dest_dir) if dest_dir else settings_home() / "unimatrix") / SEND_SCRIPT
    rules = [f"command({exe} {op})" for op in AGY_ENGINE_OPS]
    rules.append(f"command({safe_commit})")
    rules.append(f"command({forced_command_interpreter()} {send_script})")
    rules.extend(f"command(coordinator-invoke {op})" for op in AGY_ENGINE_OPS)
    rules.extend([AGY_BARE_SAFE_COMMIT_RULE, *AGY_MCP_ALLOW_RULES])
    return rules


def launcher_sac_blocked() -> bool:
    """True when the Windows `.exe` launcher an allow rule names cannot run: Smart App Control enforcing or evaluating, or the `py` forwarder route.

    Reads one registry value and one machine-local key; no process is spawned. Off Windows, or on an unreadable value, False.
    """
    if sys.platform != "win32":
        return False
    try:
        from coordinator_core.install import door_install
        if door_install.read_forwarder_route() == door_install.ROUTE_PY:
            return True
    except ImportError:
        pass
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\CI\Policy") as key:
            return winreg.QueryValueEx(key, "VerifiedAndReputablePolicyState")[0] in (1, 2)
    except (OSError, ImportError):
        return False


AGY_TOOL_PERMISSION_KEY = "toolPermission"
AGY_BYPASS_VALUE = "always-proceed"


def _is_coordinator_owned_agy_allow_entry(entry: str) -> bool:
    if not isinstance(entry, str) or not (entry.startswith("command(") and entry.endswith(")")):
        return False
    inner = entry[len("command("):-1].strip().replace("\\", "/")
    m = re.match(r'^[\'"]?.+?/bin/coordinator-invoke(?:\.(?:exe|cmd))?[\'"]?\s+(\S+)$', inner)
    if m and m.group(1) in AGY_ENGINE_OPS:
        return True
    if re.match(r'^[\'"]?.+?/bin/coordinator-safe-commit(?:\.(?:exe|cmd))?[\'"]?$', inner):
        return True
    return bool(re.match(r'^.+/unimatrix-send\.py[\'"]?$', inner))


def seed_agy_allow_rule(config_path, *, uninstall=False, rule=None, rules=None) -> str:
    """Own coordinator entries in agy's `permissions.allow`, so a headless `agy --print` can run coordinator doors.

    When `rules` is given, own that list; else when `rule` is given, own `[rule]`; else default to
    `agy_absolute_allow_rules()`. Every legacy single-rule form this installer has written is also
    recognized as owned and migrated or removed; operator entries are never touched. A
    `toolPermission: always-proceed` value is removed and its prior value kept in the ownership record
    for uninstall to restore.
    """
    path = Path(config_path)
    if not uninstall:
        _refuse_ephemeral_settings_into_real_config(path)
    if rules is not None:
        target_rules = list(dict.fromkeys(rules))
    elif rule is not None:
        target_rules = [rule]
    else:
        target_rules = agy_absolute_allow_rules()
    state_path = path.with_name(".coordinator-allow-rule-agy.json")
    prior_state = _host_status_state(state_path) if state_path.exists() else None
    prior_managed = []
    if isinstance(prior_state, dict):
        prev_allow = (prior_state.get("managed") or {}).get("allow")
        if isinstance(prev_allow, list):
            prior_managed = [r for r in prev_allow if isinstance(r, str)]
        elif isinstance(prev_allow, str):
            prior_managed = [prev_allow]
    owned = list(dict.fromkeys([
        AGY_ALLOW_RULE,
        agy_absolute_allow_rule(),
        AGY_LEGACY_ALLOW_RULE,
        AGY_PRIOR_ALLOW_RULE,
        AGY_PRIOR_ALLOW_RULE.replace("command(coordinator-invoke ", f"command({invoke_launcher_path()} ", 1),
        *prior_managed,
        *target_rules,
    ]))
    owned_set = set(owned)
    target_set = set(target_rules)
    text = path.read_bytes().decode("utf-8") if path.exists() else None
    if uninstall:
        if not state_path.exists():
            return "absent"
        state = prior_state or _host_status_state(state_path)
        if text is None:
            state_path.unlink()
            return "absent"
        if text == state["after"]:
            if state["existed"]:
                _footer_write(path, state["before"])
            else:
                path.unlink()
        else:
            data = json.loads(text)
            perms = data.get("permissions") if isinstance(data, dict) else None
            allow = perms.get("allow") if isinstance(perms, dict) else None
            if not isinstance(allow, list) or not any(r in allow for r in owned_set):
                state_path.unlink()
                return "absent"
            allow[:] = [r for r in allow if r not in owned_set]
            if not allow:
                del perms["allow"]
            if not perms:
                del data["permissions"]
            prior = state["managed"].get(AGY_TOOL_PERMISSION_KEY)
            if prior is not None and AGY_TOOL_PERMISSION_KEY not in data:
                data[AGY_TOOL_PERMISSION_KEY] = prior
            _footer_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        state_path.unlink()
        return "restored"
    data = json.loads(text or "{}")
    if not isinstance(data, dict):
        raise ValueError("agy settings must be a JSON object")
    perms = data.setdefault("permissions", {})
    if not isinstance(perms, dict):
        raise ValueError("agy settings permissions must be an object")
    allow = perms.setdefault("allow", [])
    if not isinstance(allow, list):
        raise ValueError("agy settings permissions.allow must be a list")
    dynamic_owned = {r for r in allow if _is_coordinator_owned_agy_allow_entry(r)}
    owned_set.update(dynamic_owned)
    prune_set = owned_set if state_path.exists() else dynamic_owned
    stale = any(r in allow for r in prune_set if r not in target_set)
    missing_rules = any(r not in allow for r in target_rules)
    bypass = data.get(AGY_TOOL_PERMISSION_KEY) == AGY_BYPASS_VALUE
    if not missing_rules and not stale and not bypass:
        return "present"
    if stale:
        allow[:] = [r for r in allow if r not in prune_set or r in target_set]
    for r in target_rules:
        if r not in allow:
            allow.append(r)
    if bypass:
        del data[AGY_TOOL_PERMISSION_KEY]
    replacement = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"version": 1, "host": "agy", "existed": text is not None, "before": text or "",
              "after": replacement, "managed": {"allow": target_rules}}
    if bypass:
        record["managed"][AGY_TOOL_PERMISSION_KEY] = AGY_BYPASS_VALUE
    if state_path.exists() and (stale or bypass or missing_rules):
        prior = prior_state or _host_status_state(state_path)
        record["existed"], record["before"] = prior["existed"], prior["before"]
        carried = prior["managed"].get(AGY_TOOL_PERMISSION_KEY)
        if carried is not None:
            record["managed"][AGY_TOOL_PERMISSION_KEY] = carried
    _footer_write(state_path, json.dumps(record, ensure_ascii=False) + "\n")
    _footer_write(path, replacement)
    return "updated" if text is not None else "created"


def codex_rules_path():
    """Codex prefers a readable, nonblank global override."""
    default = codex_hooks_path().with_name("AGENTS.md")
    override = default.with_name("AGENTS.override.md")
    try:
        if override.is_file() and override.read_text(encoding="utf-8", errors="replace").strip():
            return override
    except OSError:
        pass
    return default


def agy_rules_path():
    """agy's global rules file (agy 1.4.12 loads ~/.gemini/GEMINI.md and ~/.gemini/AGENTS.md)."""
    return Path.home() / ".gemini" / "GEMINI.md"


def codex_exec_rule_path():
    """Our Codex execpolicy file: $CODEX_HOME/rules/unimatrix.rules."""
    return codex_hooks_path().parent / "rules" / "unimatrix.rules"


def render_codex_exec_rule(dest_dir) -> str:
    """An allow rule for the send command alone, so a Codex reply to a peer needs no approval prompt."""
    argv = [_neutral_exe(forced_command_interpreter()), str(Path(dest_dir) / SEND_SCRIPT).replace("\\", "/")]
    return ("# unimatrix: lets Codex answer a peer agent with the send command, without an approval prompt.\n"
            "# Only this one script. Written by unimatrix-install.py --install, removed by --uninstall.\n"
            f"prefix_rule(pattern={json.dumps(argv)}, decision=\"allow\")\n")


def seed_file(path, text):
    """Write a whole file we own; return "created", "updated" or "present"."""
    path = Path(path)
    if path.exists():
        if path.read_text(encoding="utf-8") == text:
            return "present"
        path.write_text(text, encoding="utf-8")
        return "updated"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return "created"


VIBE_PLUGIN_NAME = "unimatrix-receive"
VIBE_HOOK_ROWS = ("unimatrix-receive", "unimatrix-session-start", "unimatrix-status", "unimatrix-receive-tool",
                  "unimatrix-guard")
VIBE_PRIOR_ROW_SETS = (("unimatrix-receive", "unimatrix-session-start"),
                       ("unimatrix-receive", "unimatrix-session-start", "unimatrix-status"),
                       ("unimatrix-receive", "unimatrix-session-start", "unimatrix-status", "unimatrix-guard"))
VIBE_HOOKS_MARKER = "# Generated by unimatrix-install for Mistral Vibe."
VIBE_HOOKS_END = "# End of unimatrix-install generated hooks."


def vibe_plugin_root() -> Path:
    """The receiver plugin directory under the effective VIBE_HOME (else <home>/.vibe)."""
    registry = _load_host_registry()
    return registry.home(registry.spec("mistral")) / "plugins" / VIBE_PLUGIN_NAME


def vibe_registration_root(engine_root) -> "str | None":
    """engine_root when it is a stamped engine carrying session.external_registry, else None."""
    if not engine_root:
        return None
    root = Path(engine_root)
    try:
        if (root / "coordinator_core" / "_engine_stamp").read_bytes() \
                and (root / "coordinator_core" / "session" / "external_registry.py").is_file():
            return str(root)
    except OSError:
        pass
    return None


def _vibe_generated_hooks(dest, engine_root=None, interpreter=None) -> str:
    interpreter = interpreter or _hook_interpreter()

    def booted(script, *args) -> str:
        """invariant: every generated row runs through VIBE_BOOT, which exits 0 when the script is absent."""
        return json.dumps(_hook_command(dest, VIBE_BOOT, Path(dest) / script, *args, interpreter=interpreter),
                          ensure_ascii=False)

    pre_agent = booted(VIBE_DRAIN)
    start = booted(VIBE_SESSIONSTART_SCRIPT)
    status = booted(VIBE_SESSIONSTART_SCRIPT, "--status")
    guard = booted(GUARD_SCRIPT, "--host", "mistral")
    return (f'{VIBE_HOOKS_MARKER}\n[[hooks]]\nname = "unimatrix-receive"\ntype = "pre_agent"\ncommand = {pre_agent}\n\n'
            f'[[hooks]]\nname = "unimatrix-session-start"\ntype = "session_start"\ncommand = {start}\n\n'
            f'[[hooks]]\nname = "unimatrix-status"\ntype = "pre_agent"\ncommand = {status}\n\n'
            f'[[hooks]]\nname = "unimatrix-receive-tool"\ntype = "post_tool"\ncommand = {pre_agent}\n\n'
            f'[[hooks]]\nname = "unimatrix-guard"\ntype = "pre_tool"\nmatch = {json.dumps(VIBE_TOOL_MATCHER)}\ncommand = {guard}\n'
            f'{VIBE_HOOKS_END}\n')


def _vibe_split_hooks(hook, existing) -> str:
    """invariant: a legacy file (no end marker) is the lone pre_agent row with no tail; ValueError when foreign."""
    if not existing.startswith(VIBE_HOOKS_MARKER + "\n"):
        rows = [r.get("name") for r in tomllib.loads(existing).get("hooks", []) if isinstance(r, dict)]
        if any(name in VIBE_HOOK_ROWS for name in rows):
            raise ValueError(f"foreign hooks in {hook}")
        return existing
    end = existing.find("\n" + VIBE_HOOKS_END + "\n")
    if end < 0:
        owned, tail, wanted = existing, "", ("unimatrix-receive",)
    else:
        cut = end + len(VIBE_HOOKS_END) + 2
        owned, tail, wanted = existing[:cut], existing[cut:], VIBE_HOOK_ROWS
    names = [row.get("name") for row in tomllib.loads(owned).get("hooks", []) if isinstance(row, dict)]
    tail_names = [row.get("name") for row in tomllib.loads(tail).get("hooks", []) if isinstance(row, dict)]
    known = (tuple(wanted), *VIBE_PRIOR_ROW_SETS) if end >= 0 else (tuple(wanted),)
    if tuple(names) not in known or any(name in VIBE_HOOK_ROWS for name in tail_names):
        raise ValueError(f"foreign hooks in {hook}")
    return tail


VIBE_STALE_ROW = "unimatrix-register-session"
VIBE_STALE_SCRIPT = "vibe-register-session.py"


def _vibe_user_hooks_path() -> Path:
    registry = _load_host_registry()
    return registry.home(registry.spec("mistral")) / "hooks.toml"


def _vibe_strip_stale_rows(text) -> str:
    """`text` without the [[hooks]] rows this installer once left pointing at a dev checkout's
    vibe-register-session.py; every other row and table is kept byte for byte."""
    kept = []
    for part in re.split(r"(?m)^(?=\[\[hooks\]\][ \t]*$)", text):
        if not part.startswith("[[hooks]]"):
            kept.append(part)
            continue
        head, _, rest = part.partition("\n")
        end = re.search(r"(?m)^\[", rest)
        body, after = (rest, "") if end is None else (rest[:end.start()], rest[end.start():])
        try:
            row = tomllib.loads(head + "\n" + body)["hooks"][0]
        except (tomllib.TOMLDecodeError, KeyError, IndexError):
            kept.append(part)
            continue
        stale = row.get("name") == VIBE_STALE_ROW and VIBE_STALE_SCRIPT in str(row.get("command", ""))
        kept.append(after if stale else part)
    return "".join(kept)


def _vibe_stale_state(check) -> str:
    """Drop the stale register-session row from the user's hooks.toml (or, under `check`, only report it)."""
    path = _vibe_user_hooks_path()
    if not path.is_file():
        return "present"
    text = path.read_text(encoding="utf-8")
    stripped = _vibe_strip_stale_rows(text)
    if stripped == text:
        return "present"
    if not check:
        path.write_text(stripped, encoding="utf-8")
    return "updated"


def _vibe_spool_state(check) -> str:
    """Create `<settings home>/unimatrix/vibe-legs/`, the directory the drain hook reads the session spool from."""
    legs = settings_home() / "unimatrix" / "vibe-legs"
    if legs.is_dir():
        return "present"
    if not check:
        legs.mkdir(parents=True, exist_ok=True, mode=0o700)
    return "created"


def seed_vibe_receive_plugin(dest, *, uninstall=False, engine_root=None, check=False, interpreter=None) -> str:
    """Install or remove the receiver plugin's pre_agent and session_start rows, replace the user-level
    session_start row that names a dev checkout, and create the vibe-legs spool directory; `check` raises
    every refusal and reports the outcome without writing or requiring the copied scripts."""
    root = vibe_plugin_root()
    manifest = root / "plugin.json"
    hook = root / "ai.mistral.vibe" / "hooks.toml"
    metadata = {"$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": VIBE_PLUGIN_NAME, "version": "1.0.0",
                "extensions": {"ai.mistral.vibe": {"schemaVersion": 1}}}
    if manifest.exists() and json.loads(manifest.read_bytes()) != metadata:
        raise ValueError(f"foreign plugin manifest in {root}")
    tail = _vibe_split_hooks(hook, hook.read_text(encoding="utf-8")) if hook.exists() else ""
    if uninstall:
        if not manifest.exists() and not hook.exists():
            return "absent"
        if check:
            return "removed"
        if tail.strip():
            hook.write_text(tail.lstrip("\n"), encoding="utf-8")
        else:
            unseed_file(manifest)
            unseed_file(hook)
            for directory in (hook.parent, root):
                if directory.is_dir() and not any(directory.iterdir()):
                    directory.rmdir()
        return "removed"
    _refuse_temporary_scripts(hook, dest)
    if not check:
        for script in (VIBE_BOOT, VIBE_DRAIN, VIBE_SESSIONSTART_SCRIPT):
            if not (Path(dest) / script).is_file():
                raise ValueError(f"Vibe receive hook {script} missing from {dest}")
    text = _vibe_generated_hooks(Path(dest), engine_root, interpreter or _hook_interpreter(check)) + tail
    manifest_text = json.dumps(metadata, indent=2) + "\n"
    state = [_vibe_state(hook, text), _vibe_state(manifest, manifest_text)]
    if check:
        base = state[0] if state[0] != "present" else state[1]
        extra = [_vibe_stale_state(True), _vibe_spool_state(True)]
        return base if base != "present" else next((s for s in extra if s != "present"), base)
    results = [seed_file(hook, text), seed_file(manifest, manifest_text)]
    base = results[0] if results[0] != "present" or results[1] == "present" else "updated"
    extra = [_vibe_stale_state(False), _vibe_spool_state(False)]
    return base if base != "present" else next((s for s in extra if s != "present"), base)


def _receiver_refusals(dest, source_bin, engine_root, want_vibe, muse_path) -> list:
    """The REFUSE lines apply would print for the Vibe plugin and Muse hooks, found before any script copy or write."""
    refusals = []
    if want_vibe:
        try:
            for script in (VIBE_BOOT, VIBE_DRAIN):
                if not (Path(source_bin) / script).is_file():
                    raise ValueError(f"Vibe receive hook missing from engine source: {script}")
            seed_vibe_receive_plugin(dest, engine_root=engine_root, check=True)
        except (OSError, ValueError) as exc:
            refusals.append(f"REFUSE: {exc}; Vibe receive plugin not installed")
    if muse_path is not None:
        try:
            if not (Path(source_bin) / MUSE_DRAIN).is_file():
                raise ValueError(f"Muse drain hook missing from engine source: {MUSE_DRAIN}")
            seed_muse_hooks(muse_path, dest, check=True)
        except (ValueError, OSError) as exc:
            refusals.append(f"REFUSE: {exc}; Muse hooks not installed")
    return refusals


def _vibe_state(path, text) -> str:
    if not path.exists():
        return "created"
    return "present" if path.read_text(encoding="utf-8") == text else "updated"


def unseed_file(path):
    path = Path(path)
    if not path.exists():
        return "absent"
    path.unlink()
    return "removed"


LOGIN_AGENT_LABEL = "com.unimatrix.autolink"
LOGIN_AGENT_INTERVAL_S = 60
LOGIN_TASK_NAME = "UnimatrixAutolink"
LOGIN_UNIT = "unimatrix-autolink.service"
LOGIN_TIMER = "unimatrix-autolink.timer"


def run_schtasks(*args):
    """Run schtasks.exe; None when it cannot launch."""
    try:
        return subprocess.run(["schtasks.exe", *args], capture_output=True, text=True, timeout=30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None


def _agent_python(agent_dir=None):
    """The interpreter the installed macOS login agent runs, when that file exists; else None."""
    if sys.platform != "darwin":
        return None
    root = Path(agent_dir) if agent_dir else login_agent_dir()
    try:
        import plistlib
        exe = plistlib.loads(_login_agent_paths(root)[0].read_bytes())["ProgramArguments"][0]
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None
    return exe if isinstance(exe, str) and os.path.isfile(exe) else None


def _pin_raw():
    """The `unimatrix.python` value as stored, existing file or not; None when unset."""
    return _sibling(AUTOLINK_SCRIPT).pin_key_value(_sibling("unimatrix-roster.py"))


def _pin_file_present() -> bool:
    """True when `unimatrix.python` is set and names an existing file; `--check` compares against it, never `sys.executable`."""
    try:
        raw = _pin_raw()
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(raw) and os.path.isfile(raw)


def _write_pin(interp):
    """Record `unimatrix.python` = *interp* in machine-local; True when recorded."""
    roster = _sibling("unimatrix-roster.py")
    reader = roster.settings_home() / "bin" / "_machine_local.py"
    if not reader.is_file():
        return False
    try:
        rec = _machine_local_run(subprocess.run, [_console_python(), str(reader), "set", PYTHON_PIN_KEY, interp])
    except OSError:
        return False
    return rec.returncode == 0


def record_python_pin(agent_dir=None) -> str | None:
    """Pin `unimatrix.python` when unset or when the pinned file is absent; return the recorded interpreter,
    else None (a pin naming an existing file is never overwritten). The pin is the interpreter the login agent
    already runs (it holds the macOS Local Network grant), else this installer's: later reinstalls from
    another python keep that binary."""
    try:
        raw = _pin_raw()
        if raw and os.path.isfile(raw):
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    interp = _agent_python(agent_dir) or sys.executable
    if not _write_pin(interp):
        return None
    _PIN_CACHE.clear()
    return interp


def login_agent_dir():
    """Where this OS reads user login agents; None on a platform with none."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents"
    if sys.platform.startswith("linux"):
        return Path.home() / ".config" / "systemd" / "user"
    return None


def _autolink_argv(dest_dir):
    # The `unimatrix.python` pin before the installing interpreter: a reinstall from another python must not
    # repoint the login agent at a binary without the Local Network grant (a silent link loss on macOS).
    return [_pin_value() or sys.executable, str(Path(dest_dir) / AUTOLINK_SCRIPT)]


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _winreg():
    import winreg
    return winreg


def _windows_run_command(dest_dir):
    """Autolink command line for the HKCU Run value; pythonw.exe beside the interpreter keeps it windowless."""
    argv = _autolink_argv(dest_dir)
    pythonw = Path(argv[0]).with_name("pythonw.exe")
    if pythonw.is_file():
        argv[0] = str(pythonw)
    return subprocess.list2cmdline(argv)


def login_startup_dir() -> "Path | None":
    """The per-user Startup folder, resolved from the user's environment (APPDATA, else the account home); None when neither exists."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata)
    elif _REAL_HOME is not None:
        base = _REAL_HOME / "AppData" / "Roaming"
    else:
        return None
    return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _startup_launcher(startup_dir) -> Path:
    return Path(startup_dir) / f"{LOGIN_TASK_NAME}.cmd"


def _startup_launcher_text(dest_dir) -> str:
    return f'@echo off\r\nstart "" /B {_windows_run_command(dest_dir)}\r\n'


def _refuse_real_startup_dir(root) -> None:
    """Under a test settings home, refuse the real account's Startup folder (a test points APPDATA or agent_dir at a tmp dir)."""
    guard = _test_home() if os.environ.get("UNIMATRIX_TEST_HOME") else None
    if guard is None or _REAL_HOME is None:
        return
    real = _REAL_HOME / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    if os.path.normcase(os.path.abspath(os.fspath(root))) == os.path.normcase(os.path.abspath(os.fspath(real))):
        raise guard.TestHomeRefusal("startup_dir", root)


def _write_startup_launcher(dest_dir, agent_dir=None) -> Path:
    """Write the Startup-folder launcher; return its path. Raises OSError when the folder is unavailable or unwritable."""
    root = Path(agent_dir) if agent_dir else login_startup_dir()
    if root is None:
        raise OSError("no per-user Startup folder (APPDATA unset and no account home)")
    _refuse_real_startup_dir(root)
    target = _startup_launcher(root)
    root.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_startup_launcher_text(dest_dir).encode("utf-8"))
    return target


def _delete_startup_launcher(agent_dir=None) -> bool:
    """Delete the Startup-folder launcher; True when one was there."""
    root = Path(agent_dir) if agent_dir else login_startup_dir()
    if root is None:
        return False
    _refuse_real_startup_dir(root)
    target = _startup_launcher(root)
    if not target.exists():
        return False
    target.unlink()
    return True


def _delete_run_value():
    """Delete the HKCU Run value; True when one was there."""
    wr = _winreg()
    _refuse_real_run_key(wr)
    try:
        with wr.OpenKey(wr.HKEY_CURRENT_USER, RUN_KEY, 0, wr.KEY_SET_VALUE) as key:
            wr.DeleteValue(key, LOGIN_TASK_NAME)
    except FileNotFoundError:
        return False
    return True


def _delete_login_task(schtasks=None, strict=False):
    """Delete a legacy scheduled task of the old registration; True when one was removed.

    Best effort unless strict, where a found task that will not delete raises OSError.
    """
    run = schtasks or run_schtasks
    found = run("/Query", "/TN", LOGIN_TASK_NAME)
    if found is None or found.returncode != 0:
        return False
    proc = run("/Delete", "/TN", LOGIN_TASK_NAME, "/F")
    if proc is None or proc.returncode != 0:
        if strict:
            raise OSError(f"schtasks /Delete {LOGIN_TASK_NAME} failed")
        return False
    return True


def _login_agent_text(dest_dir):
    """Bytes of the login-agent file for this OS: a RunAtLoad plist that launchd re-runs every
    LOGIN_AGENT_INTERVAL_S (autolink's healthy path reads records and spawns nothing; a dead supervisor is
    relinked), or a oneshot systemd unit that a sibling timer (``_login_timer_text``) re-runs on the same
    interval. AbandonProcessGroup keeps launchd's job-exit cleanup from reaping the supervisors autolink
    spawned; KillMode=process is systemd's analogue -- the default control-group mode reaps every process
    left in the oneshot's cgroup when ExecStart exits, killing the link at every login."""
    argv = _autolink_argv(dest_dir)
    if sys.platform == "darwin":
        import plistlib
        return plistlib.dumps({"Label": LOGIN_AGENT_LABEL, "ProgramArguments": argv, "RunAtLoad": True,
                               "StartInterval": LOGIN_AGENT_INTERVAL_S, "AbandonProcessGroup": True,
                               "ProcessType": "Standard", "Nice": 0})
    return ("[Unit]\nDescription=Unimatrix autolink at login\nWants=network-online.target\n"
            "After=network-online.target\n\n[Service]\nType=oneshot\nKillMode=process\n"
            f"ExecStart={' '.join(shlex.quote(a) for a in argv)}\n\n[Install]\nWantedBy=default.target\n"
            ).encode("utf-8")


def _login_timer_text() -> bytes:
    """The Linux relink timer: launchd's StartInterval for the oneshot unit, so a dead supervisor is
    relinked within LOGIN_AGENT_INTERVAL_S of dying, not at the next login."""
    return ("[Unit]\nDescription=Unimatrix autolink relink\n\n[Timer]\nOnBootSec=30\n"
            f"OnUnitInactiveSec={LOGIN_AGENT_INTERVAL_S}\nUnit={LOGIN_UNIT}\n\n"
            "[Install]\nWantedBy=timers.target\n").encode("utf-8")


def _login_timer_paths(agent_dir) -> tuple:
    return Path(agent_dir) / LOGIN_TIMER, Path(agent_dir) / "timers.target.wants" / LOGIN_TIMER


def _login_agent_paths(agent_dir):
    name = f"{LOGIN_AGENT_LABEL}.plist" if sys.platform == "darwin" else LOGIN_UNIT
    return Path(agent_dir) / name, Path(agent_dir) / "default.target.wants" / LOGIN_UNIT


_TEST_HOME = []
try:
    _REAL_HOME = Path.home()
except RuntimeError:
    _REAL_HOME = None


def _test_home():
    """The test-home guard module (lib/unimatrix_test_home.py), loaded once; None when it is not shipped."""
    if not _TEST_HOME:
        path = _BIN_DIR / "lib" / "unimatrix_test_home.py"
        if not path.is_file():
            return None
        spec = importlib.util.spec_from_file_location("unimatrix_test_home", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _TEST_HOME.append(mod)
    return _TEST_HOME[0]


def _refuse_real_run_key(wr):
    """Under a test settings home, refuse a registry module that is the real `winreg`; a stand-in object passes."""
    guard = _test_home() if os.environ.get("UNIMATRIX_TEST_HOME") else None
    if guard is not None and isinstance(wr, types.ModuleType):
        guard.refuse_real("run_key", f"HKCU\\{RUN_KEY}\\{LOGIN_TASK_NAME}")


def _refuse_real_agent_dir(root):
    """Under a test settings home, refuse the default plist/systemd dir of the account home captured at
    import (a test that redirects HOME afterwards resolves elsewhere) unless it is inside the settings home."""
    guard = _test_home() if os.environ.get("UNIMATRIX_TEST_HOME") else None
    if guard is None or _REAL_HOME is None:
        return
    here = os.path.normcase(os.path.abspath(os.fspath(root)))
    real_dirs = (_REAL_HOME / "Library" / "LaunchAgents", _REAL_HOME / ".config" / "systemd" / "user")
    if here not in {os.path.normcase(os.path.abspath(os.fspath(d))) for d in real_dirs}:
        return
    try:
        guard.refuse_real("key_path", root)
    except guard.TestHomeRefusal:
        raise guard.TestHomeRefusal("login_agent_dir", root) from None


_NO_LOGIN_AGENT = "no login agent for platform"


def register_login_agent(dest_dir, agent_dir=None, schtasks=None, launchctl=None, uid=None) -> tuple:
    """Register one run-once-at-login agent for the installed autolink; return (state, where).

    state is "created", "updated" or "present" (plist / systemd unit), "registered" (Windows HKCU Run value,
    needs no elevation; overwritten in place and any legacy scheduled task removed; falls back to a per-user
    Startup-folder launcher when the Run write fails, `where` naming the route), or "skipped"
    (no login-agent mechanism here, or every Windows route failed, `where` naming the remedy).
    Plain file writes on macOS and Linux, picked up at next login. On macOS an "updated" plist whose label is
    loaded is booted out and bootstrapped again: launchd keeps running the old ProgramArguments until logout,
    and an interpreter swap there leaves the job on a binary without the Local Network grant ("No route to
    host" from the agent while every ssh-session context links).
    A present DISABLED marker arms nothing: the result is "skipped".
    """
    if _unimatrix_off():
        return "skipped", "Unimatrix is switched off (DISABLED marker present)"
    if sys.platform == "win32":
        wr = _winreg()
        _refuse_real_run_key(wr)
        try:
            with wr.CreateKeyEx(wr.HKEY_CURRENT_USER, RUN_KEY, 0, wr.KEY_SET_VALUE) as key:
                wr.SetValueEx(key, LOGIN_TASK_NAME, 0, wr.REG_SZ, _windows_run_command(dest_dir))
            run_error = None
        except OSError as exc:
            run_error = exc
        try:
            _delete_login_task(schtasks)
        except OSError:
            pass
        if run_error is None:
            try:
                _delete_startup_launcher(agent_dir)
            except OSError:
                pass
            return "registered", f"HKCU Run value {LOGIN_TASK_NAME}"
        try:
            launcher = _write_startup_launcher(dest_dir, agent_dir)
        except OSError as exc:
            return "skipped", (f"HKCU Run value write failed: {run_error}; Startup-folder launcher write failed: {exc}; "
                               "remedy: re-run --enroll-device as a user whose HKCU Run key or Startup folder is writable, "
                               f"or place a launcher for {AUTOLINK_SCRIPT} in the Startup folder by hand")
        return "registered", f"Startup-folder launcher {launcher} (HKCU Run value write failed: {run_error})"
    root = Path(agent_dir) if agent_dir else login_agent_dir()
    if root is None:
        return "skipped", f"{_NO_LOGIN_AGENT} {sys.platform!r}"
    if not agent_dir:
        _refuse_real_agent_dir(root)
    target, link = _login_agent_paths(root)
    data = _login_agent_text(dest_dir)
    state = "created"
    if target.exists():
        state = "present" if target.read_bytes() == data else "updated"
    if state != "present":
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    if sys.platform != "darwin":
        if not link.is_symlink():
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(f"../{LOGIN_UNIT}")
        timer, timer_link = _login_timer_paths(root)
        timer_data = _login_timer_text()
        if not timer.exists() or timer.read_bytes() != timer_data:
            timer.write_bytes(timer_data)
            if state == "present":
                state = "updated"
        if not timer_link.is_symlink():
            timer_link.parent.mkdir(parents=True, exist_ok=True)
            timer_link.symlink_to(f"../{LOGIN_TIMER}")
    # A caller-chosen agent_dir with the real launchctl would boot out this box's live agent: reload only
    # the OS agent dir, or under an injected launchctl.
    if sys.platform == "darwin" and state == "updated" and (launchctl or not agent_dir):
        state = _reload_login_agent(target, launchctl, uid)
    return state, str(target)


def login_agent_state(dest_dir, agent_dir=None) -> str:
    """Read-only twin of register_login_agent: "absent", "current", "drift" or "unsupported"."""
    if sys.platform == "win32":
        wr = _winreg()
        _refuse_real_run_key(wr)
        try:
            with wr.OpenKey(wr.HKEY_CURRENT_USER, RUN_KEY) as key:
                value = wr.QueryValueEx(key, LOGIN_TASK_NAME)[0]
        except FileNotFoundError:
            root = Path(agent_dir) if agent_dir else login_startup_dir()
            if root is None:
                return "absent"
            _refuse_real_startup_dir(root)
            launcher = _startup_launcher(root)
            if not launcher.exists():
                return "absent"
            try:
                return "current" if launcher.read_bytes() == _startup_launcher_text(dest_dir).encode("utf-8") else "drift"
            except OSError:
                return "drift"
        return "current" if value == _windows_run_command(dest_dir) else "drift"
    root = Path(agent_dir) if agent_dir else login_agent_dir()
    if root is None:
        return "unsupported"
    target, _ = _login_agent_paths(root)
    if not target.exists():
        return "absent"
    wanted = [(target, _login_agent_text(dest_dir))]
    if sys.platform != "darwin":
        wanted.append((_login_timer_paths(root)[0], _login_timer_text()))
    for path, data in wanted:
        try:
            if path.read_bytes() != data:
                return "drift"
        except OSError:
            return "drift"
    return "current"


BOOTSTRAP_TRIES = 10


def _bootstrap_login_agent(run, domain, target, sleep=time.sleep) -> bool:
    """Load the agent; True once launchd holds it.

    trap: launchd refuses a bootstrap while the job's bootout is still finishing, and a job left out stays out until
    the next login with nothing linking the boxes."""
    for attempt in range(BOOTSTRAP_TRIES):
        if attempt:
            sleep(0.5)
        boot = run("bootstrap", domain, str(target))
        if boot is None:
            return False
        if boot.returncode == 0:
            return True
        held = run("print", f"{domain}/{LOGIN_AGENT_LABEL}")
        if attempt and held is not None and held.returncode == 0:
            return True
    return False


def ensure_login_agent_loaded(dest_dir, launchctl=None, uid=None, agent_dir=None, sleep=time.sleep) -> "str | None":
    """Load this install's macOS login agent when its plist is on disk but launchd does not hold it.

    Returns "present", "loaded", "load FAILED", or None where there is nothing to load: another platform, no plist,
    a plist of another install, a DISABLED marker, a label the user disabled, or machine mutation switched off."""
    if sys.platform != "darwin" or _unimatrix_off():
        return None
    root = Path(agent_dir) if agent_dir else login_agent_dir()
    if not agent_dir:
        _refuse_real_agent_dir(root)
    target, _ = _login_agent_paths(root)
    try:
        if str(Path(dest_dir) / AUTOLINK_SCRIPT).encode("utf-8") not in target.read_bytes():
            return None
    except OSError:
        return None
    run = launchctl or run_launchctl
    domain = f"gui/{uid if uid is not None else os.getuid()}"
    held = run("print", f"{domain}/{LOGIN_AGENT_LABEL}")
    if held is None:
        return "load FAILED"
    if held.returncode == 0:
        return "present"
    off = run("print-disabled", domain)
    if off is not None and re.search(rf'"{re.escape(LOGIN_AGENT_LABEL)}" => (disabled|true)', off.stdout or ""):
        return None
    if _machine_mutation_refusal(target, "launchd autolink bootstrap"):
        return None
    return "loaded" if _bootstrap_login_agent(run, domain, target, sleep) else "load FAILED"


def _reload_login_agent(target, launchctl=None, uid=None):
    """Reload a loaded agent so launchd runs the plist now on disk; "updated" when nothing was loaded."""
    run = launchctl or run_launchctl
    domain = f"gui/{uid if uid is not None else os.getuid()}"
    loaded = run("print", f"{domain}/{LOGIN_AGENT_LABEL}")
    if loaded is None or loaded.returncode != 0:
        return "updated"
    run("bootout", f"{domain}/{LOGIN_AGENT_LABEL}")
    return "updated and reloaded" if _bootstrap_login_agent(run, domain, target) else "updated, reload FAILED"


PS_NICE_ARGV = ["ps", "-axo", "pid,ppid,nice,command"]
BOUNCE_DRAIN_SECONDS = 20


class BounceRefusal(RuntimeError):
    """The bounce cannot run: names the missing key or platform."""


def _tenant_priority():
    """`coordinator_core.tenant_priority` with the engine on sys.path, or None when no engine resolves."""
    try:
        from coordinator_core import tenant_priority
        return tenant_priority
    except ImportError:
        pass
    try:
        sys.path.insert(0, str(_BIN_DIR))
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import ensure_engine_on_path

        ensure_engine_on_path(str(_BIN_DIR / "unimatrix-install.py"))
        from coordinator_core import tenant_priority
        return tenant_priority
    except Exception:
        return None


def ps_nice_snapshot(run=subprocess.run):
    """One `ps` argv exec (no shell); empty text on failure."""
    try:
        res = run(PS_NICE_ARGV, capture_output=True, text=True, timeout=10,
                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout if res.returncode == 0 else ""


def parse_ps_nice(text):
    """[(pid, ppid, nice, command)] from `ps -axo pid,ppid,nice,command` text; header and unparseable rows are skipped."""
    rows = []
    for line in str(text).splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3]))
        except ValueError:
            continue
    return rows


def select_bounce_targets(rows, prefix, is_serve, keep_pids=()):
    """Pids whose command carries the settings-home `prefix` and whose nice is not 0, one `ps` table in.

    A serve-lineage process (`is_serve(command)`) and every descendant of one is never a target, nor is a
    pid in `keep_pids` (this process and its parent)."""
    serve = {pid for pid, _, _, cmd in rows if is_serve(cmd)}
    grew = True
    while grew:
        grew = False
        for pid, ppid, _, _ in rows:
            if ppid in serve and pid not in serve:
                serve.add(pid)
                grew = True
    return [pid for pid, _, nice, cmd in rows
            if nice != 0 and prefix in cmd.replace("\\", "/") and pid not in serve and pid not in keep_pids]


def _bounce_agent(target, launchctl, uid):
    """Boot the login agent out and back in whether or not it is loaded; the state string names the outcome."""
    run = launchctl or run_launchctl
    domain = f"gui/{uid if uid is not None else os.getuid()}"
    run("bootout", f"{domain}/{LOGIN_AGENT_LABEL}")
    return "bounced" if _bootstrap_login_agent(run, domain, target) else "bounce FAILED"


def bounce_messaging(roster, ps=None, term=None, kill=None, alive=None, launchctl=None, uid=None,
                     agent_dir=None, sleep=time.sleep, drain_seconds=BOUNCE_DRAIN_SECONDS) -> dict:
    """Relaunch the messaging set at nice 0 under launchd, draining first; no sudo.

    `roster` is the live roster (session names) taken as input and echoed in the result. Targets are every
    settings-home-prefix process with nice != 0 from one `ps` read, minus the example-retrieval-repo serve lineage. Drain
    is the supervisors' own SIGTERM stop (`stopped` / `release_on_sigterm`, which log and release the bound
    sockets); the pids are polled for `drain_seconds` and only a straggler past that is SIGKILLed. Then the
    autolink agent is booted out and bootstrapped, so autolink relinks each box with nice-0 children.
    Returns {"roster", "targets", "drained", "killed", "agent"}; raises BounceRefusal when the settings-home
    key or launchd is unavailable."""
    if sys.platform != "darwin":
        raise BounceRefusal(f"bounce relaunches through launchd; platform {sys.platform!r} has none")
    tp = _tenant_priority()
    if tp is None:
        raise BounceRefusal(
            _engine_failure_line(
                ImportError("coordinator_core.tenant_priority"),
                "No agent was bounced.",
                cause="not_found",
            )
        )
    try:
        prefix = tp.settings_home_prefix()
    except tp.SettingsHomeKeyMissing as exc:
        raise BounceRefusal(str(exc)) from None
    rows = parse_ps_nice((ps or ps_nice_snapshot)())
    targets = select_bounce_targets(rows, prefix, tp.is_serve_lineage, keep_pids=(os.getpid(), os.getppid()))
    term = term or (lambda pid: os.kill(pid, signal.SIGTERM))
    kill = kill or (lambda pid: os.kill(pid, signal.SIGKILL))
    alive = alive or _pid_alive
    for pid in targets:
        try:
            term(pid)
        except OSError:
            pass
    waited = 0.0
    while waited < drain_seconds and any(alive(p) for p in targets):
        sleep(0.5)
        waited += 0.5
    stragglers = [p for p in targets if alive(p)]
    for pid in stragglers:
        try:
            kill(pid)
        except OSError:
            pass
    root = Path(agent_dir) if agent_dir else login_agent_dir()
    target_plist, _ = _login_agent_paths(root)
    agent = _bounce_agent(target_plist, launchctl, uid)
    return {"roster": list(roster), "targets": targets,
            "drained": [p for p in targets if p not in stragglers], "killed": stragglers, "agent": agent}


def unregister_login_agent(agent_dir=None, schtasks=None):
    """Remove the login agent; return "removed" or "absent" (absence is not an error)."""
    if sys.platform == "win32":
        value = _delete_run_value()
        launcher = _delete_startup_launcher(agent_dir)
        task = _delete_login_task(schtasks, strict=True)
        return "removed" if value or launcher or task else "absent"
    root = Path(agent_dir) if agent_dir else login_agent_dir()
    if root is None:
        return "absent"
    removed = False
    paths = (*_login_agent_paths(root), *(() if sys.platform == "darwin" else _login_timer_paths(root)))
    for path in paths:
        if path.is_symlink() or path.exists():
            path.unlink()
            removed = True
    return "removed" if removed else "absent"


def _machine_mutation_refusal(path, what) -> "str | None":
    """The substrate's refusal reason for a real-machine mutation, else None; the bare env switch when the engine is unimportable."""
    root = resolve_engine_root()[0]
    try:
        substrate = _engine_install_module(root, "substrate")
    except ImportError:
        return f"{what} refused: COORDINATOR_DISABLE_MACHINE_MUTATION=1" if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION") == "1" else None
    return substrate._refuse_machine_mutation(str(path), what=what, check_temp_path=False)


def remove_login_agent(launchctl=None, uid=None, agent_dir=None) -> str:
    """Boot the autolink login agent out of `gui/<uid>` and unlink its plist; macOS only, else "absent".

    Returns "removed" or "absent". When the machine-mutation switch refuses the bootout, the plist is still
    unlinked and the return is "cannot-reverse-safely: run `launchctl bootout gui/<uid>/<label>`".
    """
    if sys.platform != "darwin":
        return "absent"
    run = launchctl or run_launchctl
    root = Path(agent_dir) if agent_dir else login_agent_dir()
    plist = root / f"{LOGIN_AGENT_LABEL}.plist"
    target = f"gui/{uid if uid is not None else os.getuid()}/{LOGIN_AGENT_LABEL}"
    did, refused = False, _machine_mutation_refusal(plist, "launchd autolink bootout")
    if not refused:
        loaded = run("print", target)
        if loaded is not None and loaded.returncode == 0:
            booted = run("bootout", target)
            did = booted is not None and booted.returncode == 0
    if plist.is_symlink() or plist.exists():
        plist.unlink()
        did = True
    if refused:
        return f"cannot-reverse-safely: run `launchctl bootout {target}`"
    return "removed" if did else "absent"


LEGACY_LOGIN_AGENT_LABELS = ("com.coordinator.unimatrix-autolink",)


def run_launchctl(*args):
    """Run launchctl; None when it cannot launch."""
    try:
        return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None


def remove_legacy_login_agents(agent_dir=None, launchctl=None, uid=None):
    """Boot out and delete the prior-era autolink labels so one supervisor remains; macOS only.

    Returns the labels removed: a loaded label is booted out of `gui/<uid>`, its plist unlinked.
    A label neither loaded nor on disk is a no-op, so a rerun returns [].
    """
    if sys.platform != "darwin":
        return []
    run = launchctl or run_launchctl
    root = Path(agent_dir) if agent_dir else login_agent_dir()
    if not agent_dir:
        _refuse_real_agent_dir(root)
    domain = f"gui/{uid if uid is not None else os.getuid()}"
    removed = []
    for label in LEGACY_LOGIN_AGENT_LABELS:
        plist = root / f"{label}.plist"
        loaded = run("print", f"{domain}/{label}")
        did = False
        if loaded is not None and loaded.returncode == 0:
            booted = run("bootout", f"{domain}/{label}")
            did = booted is not None and booted.returncode == 0
        if plist.is_symlink() or plist.exists():
            plist.unlink()
            did = True
        if did:
            removed.append(label)
    return removed


def _pid_alive(pid):
    """True when `pid` exists (a pid we may not signal still exists)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


DAEMON_SCRIPTS = ("unimatrix-roster.py", "unimatrix-peer-router.py", "warm/supervisor.py")
SETTINGS_DIRNAME = ".agent-coordinator-settings"
LEGACY_SETTINGS_DIRNAME = ".coordinator-claude-settings"


def _daemon_script(command):
    """(script path, DAEMON_SCRIPTS name) of a `ps` command line that runs one of our daemons, else None."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    for word in words[1:3]:
        norm = word.replace("\\", "/")
        for name in DAEMON_SCRIPTS:
            if norm.endswith("/" + name) or norm == name:
                return word, name
    return None


def select_orphan_daemons(rows, keep_pids=(), exists=os.path.exists, is_serve=None) -> list:
    """Pids of our daemons (roster, peer router, warm supervisor) whose script file is gone or sits under the legacy settings home.

    invariant: selection is by the script path in argv[1] only; never by port, parent or process tree, and a
    serve-lineage command is never a target."""
    out = []
    for pid, _, _, cmd in rows:
        found = _daemon_script(cmd)
        if found is None or pid in keep_pids or (is_serve and is_serve(cmd)):
            continue
        path = found[0]
        if not exists(path) or LEGACY_SETTINGS_DIRNAME in path.replace("\\", "/").split("/"):
            out.append(pid)
    return out


def reap_orphan_daemons(ps=None, term=None, kill=None, exists=os.path.exists, alive=None, sleep=time.sleep, drain_seconds=5):
    """SIGTERM orphaned daemons (see select_orphan_daemons), SIGKILL stragglers after `drain_seconds`; POSIX only.

    Returns (terminated, killed) pid lists."""
    if sys.platform == "win32":
        return [], []
    tp = _tenant_priority()
    rows = parse_ps_nice((ps or ps_nice_snapshot)())
    targets = select_orphan_daemons(rows, (os.getpid(), os.getppid()), exists, tp.is_serve_lineage if tp else None)
    term = term or (lambda pid: os.kill(pid, signal.SIGTERM))
    kill = kill or (lambda pid: os.kill(pid, signal.SIGKILL))
    alive = alive or _pid_alive
    for pid in targets:
        try:
            term(pid)
        except OSError:
            pass
    waited = 0.0
    while waited < drain_seconds and any(alive(p) for p in targets):
        sleep(0.5)
        waited += 0.5
    stragglers = [p for p in targets if alive(p)]
    for pid in stragglers:
        try:
            kill(pid)
        except OSError:
            pass
    return targets, stragglers


def _orphan_daemon_state(ps, kill) -> str:
    terminated, _ = reap_orphan_daemons(ps, kill, kill)
    return f"stopped pid {', '.join(map(str, terminated))}" if terminated else "absent"


def reap_stale_relays(dest_dir, ps=None, kill=None):
    """SIGTERM relay sessions that are orphaned (sshd parent gone) or older than the installed relay
    script's st_ctime; a live current session is kept, as is one on replaced code that hands over itself.
    POSIX only. Returns (stale, mismatched, failed) pid lists."""
    if sys.platform == "win32":
        return [], [], []
    rs = _lib("unimatrix_relay_sessions")
    sessions = rs.list_relay_sessions((ps or rs.ps_snapshot)())
    dest = Path(dest_dir).resolve()

    def belongs_to_install(session):
        argv = session.command.split()
        script = Path(argv[0])
        if script.name != session.script:
            if len(argv) < 2:
                return False
            script = Path(argv[1])
        return script.is_absolute() and script.resolve() == dest / session.script

    sessions = [session for session in sessions if belongs_to_install(session)]
    stamps = {}
    for name in rs.RELAY_SCRIPTS:
        try:
            stamps[name] = (Path(dest_dir) / name).stat().st_ctime
        except OSError:
            continue
    groups = rs.classify_relay_sessions(sessions, stamps, _pid_alive)
    groups[rs.MISMATCHED] = [s for s in groups[rs.MISMATCHED] if not rs.hands_over(s, dest)]
    victims = groups[rs.STALE] + groups[rs.MISMATCHED]
    _, failed = rs.reap(victims, kill)
    return [s.pid for s in groups[rs.STALE]], [s.pid for s in groups[rs.MISMATCHED]], failed


def _peer_doctrine_template(plugin_root=None, *, optional=False) -> "Path | None":
    """The peer-doctrine template under `plugin_root` (else CLAUDE_PLUGIN_ROOT); None names the packaged template.

    `optional`: a plugin root that ships no such file also yields None (the packaged template) instead of the absent path."""
    selected = plugin_root or os.environ.get("CLAUDE_PLUGIN_ROOT")
    template = Path(selected) / "templates" / "unimatrix" / "peer-doctrine.md" if selected else None
    return None if optional and template is not None and not template.is_file() else template


_HOST_SECTION = re.compile(r"^<!-- host:(?P<id>[a-z0-9_-]+) -->\n(?P<text>.*?)^<!-- /host -->\n?", re.DOTALL | re.MULTILINE)


def _filter_host_sections(body, host) -> str:
    """Keep untagged text plus the `<!-- host:<id> -->` ... `<!-- /host -->` sections of `host`; strip every tag."""
    return _HOST_SECTION.sub(lambda m: m.group("text") if m.group("id") == host else "", body)


def render_peer_doctrine(dest_dir, template=None, skills_root=None, host=None) -> str:
    """Return the managed block: the doctrine template with {SEND}, {INVOKE} and {SKILLS_ROOT} bound.

    {SKILLS_ROOT} is the installed plugin skills tree (the module SKILLS_ROOT when `skills_root` is None).
    `host` is a host_registry id: its tagged template sections are kept, every other host's dropped; None keeps common text only.

    invariant: {SEND} names the pinned hook interpreter, read-only, never the caller's, so every caller renders the same bytes."""
    body = _filter_host_sections(Path(template or PEER_DOCTRINE_TEMPLATE).read_text(encoding="utf-8"), host).strip("\n")
    body = body.replace("{SEND}", _hook_command(dest_dir, SEND_SCRIPT, interpreter=forced_command_interpreter())).replace("{INVOKE}", _quote_argv([invoke_launcher_path()])).replace("{SKILLS_ROOT}", str(Path(skills_root or SKILLS_ROOT)))
    return f"{DOCTRINE_BEGIN}\n{body}\n{DOCTRINE_END}\n"


_SEED_MODULE = None


def _seed():
    """The doctrine-seed module (marker-parameterised block helpers, skills seeders), loaded once from beside this file."""
    global _SEED_MODULE
    if _SEED_MODULE is None:
        spec = importlib.util.spec_from_file_location("unimatrix_doctrine_seed", _BIN_DIR / DOCTRINE_SEED_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SEED_MODULE = mod
    return _SEED_MODULE


DOCTRINE_SLOTS_REL = ("coordinator_core", "install", "host_doctrine_slots.py")
_DOCTRINE_SLOTS_MODULE = None


def _importable_doctrine_slots() -> "Path | None":
    """The module file inside an already-importable coordinator_core, or None."""
    try:
        spec = importlib.util.find_spec("coordinator_core.install.host_doctrine_slots")
    except ImportError:
        return None
    return Path(spec.origin) if spec and spec.origin else None


def _doctrine_slots() -> types.ModuleType:
    """The shared host-doctrine-slot module, loaded by file path from the resolved engine root, else the source tree,
    else the importable coordinator_core. OSError naming the paths tried when none carries it."""
    global _DOCTRINE_SLOTS_MODULE
    if _DOCTRINE_SLOTS_MODULE is None:
        engine, _ = resolve_engine_root()
        tried = ([Path(engine).joinpath(*DOCTRINE_SLOTS_REL)] if engine else []) + [_BIN_DIR.parent.parent.joinpath(*DOCTRINE_SLOTS_REL)]
        path = next((p for p in tried if p.is_file()), None) or _importable_doctrine_slots()
        if path is None:
            raise OSError(f"host_doctrine_slots.py not found; looked in {', '.join(str(p) for p in tried)}")
        if engine and importlib.util.find_spec("coordinator_core") is None:
            sys.path.insert(0, str(engine))
        spec = importlib.util.spec_from_file_location("unimatrix_host_doctrine_slots", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod  # invariant: dataclass resolution needs the module registered
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(spec.name, None)
            raise
        _DOCTRINE_SLOTS_MODULE = mod
    return _DOCTRINE_SLOTS_MODULE


def _doctrine_slot_context(hooks_path) -> dict:
    """Where the live copy and the slots land: the real settings home and host homes, or, when `hooks_path` is
    overridden, siblings of it (an empty env keeps every host home inside them)."""
    if hooks_path is None:
        return {"settings_home": settings_home(), "home": None, "env": None, "paths": {}, "skills": None}
    sib = Path(hooks_path)
    return {"settings_home": sib.with_name("doctrine-settings-home"), "home": sib.with_name("doctrine-home"), "env": {},
            "paths": {GROK_HOST: sib.with_name("grok-global-doctrine.md"), MISTRAL_HOST: sib.with_name("mistral-AGENTS.md"),
                      MUSE_HOST: sib.with_name("muse-AGENTS.md")},
            "skills": {host: sib.with_name(f"{host}-skills") for host in (MISTRAL_HOST, MUSE_HOST)}}


CODEX_HOST, AGY_HOST, GROK_HOST, MISTRAL_HOST, MUSE_HOST = "codex", "agy", "grok", "mistral", "muse"


def _host_skill_dirs() -> dict:
    """Each skills-only host's own user-level skills directory: Vibe `<VIBE_HOME>/skills`, Muse `<config dir>/skills`."""
    registry = _load_host_registry()
    return {host: registry.home(registry.spec(host)) / "skills" for host in (MISTRAL_HOST, MUSE_HOST)}


def _remove_doctrine_slot(host, ctx) -> str:
    """Remove `host`'s doctrine slot through the shared module: its status, or OSError/ValueError when it could not."""
    res = _doctrine_slots().remove_slots([host], ctx["settings_home"], home=ctx["home"], env=ctx["env"], paths=ctx["paths"])[0]
    if res.status in ("refused", "error"):
        raise OSError(f"{host} doctrine slot {res.path}: {res.note}")
    if res.status == "half-marker":
        raise ValueError(f"{host} doctrine slot {res.path}: {res.note}")
    return res.status


def _plugin_gen():
    """The plugin-tree generator module, loaded from beside this file."""
    spec = importlib.util.spec_from_file_location("unimatrix_plugin_gen", _BIN_DIR / PLUGIN_GEN_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _resolve_agy_plugin_root(explicit_plugin_root=None):
    """Resolve the Claude plugin source root for agy-plugin generation:
    explicit --plugin-root -> PLUGIN_ROOT (if it already carries .claude-plugin/plugin.json or is absent) ->
    CLAUDE_PLUGIN_ROOT -> content-root pointer (coordinator-content-repo/coordinator or flat published agent-coordinator) ->
    PLUGIN_ROOT fallback."""
    if explicit_plugin_root:
        return Path(explicit_plugin_root)
    if not PLUGIN_ROOT.is_dir() or (PLUGIN_ROOT / ".claude-plugin" / "plugin.json").is_file():
        return PLUGIN_ROOT
    env_root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if env_root:
        cand = Path(env_root)
        if cand.is_dir() and (cand / ".claude-plugin" / "plugin.json").is_file():
            return cand
    pointer, _ = _content_root_pointer()
    if pointer:
        ptr = Path(pointer)
        for cand in (ptr / "coordinator", ptr):
            if (cand / ".claude-plugin" / "plugin.json").is_file():
                return cand
    return PLUGIN_ROOT


def _write_agy_plugin_tree(args, out, dest=None):
    """Generate the agy plugin tree from --plugin-root (or resolved content root) into --out (or <dest>/agy-plugin).

    `dest` defaults to <settings home>/unimatrix. True when written; a generator OSError/ValueError
    prints WARN and returns False, never raises.
    """
    plugin_root = _resolve_agy_plugin_root(getattr(args, "plugin_root", None))
    tree = Path(args.out) if getattr(args, "out", None) else (dest or settings_home() / "unimatrix") / AGY_PLUGIN_TREE_DIR
    if not getattr(args, "out", None) and not plugin_root.is_dir():
        print(f"NOTE: agy plugin tree skipped: plugin root {plugin_root} not found (name one with --plugin-root)", file=out)
        return True
    if not (plugin_root / ".claude-plugin" / "plugin.json").is_file():
        print(f"NOTE: agy plugin source {plugin_root} has no .claude-plugin/plugin.json; "
              f"pass --plugin-root <DoE/coordinator> for a strict-valid plugin", file=out)
    try:
        report = _plugin_gen().generate(plugin_root, tree, "agy")
    except (OSError, ValueError) as exc:
        print(f"WARN: agy plugin tree not written: {exc}", file=out)
        return False
    print(f"agy plugin tree written {len(report['written'])} files in {tree}; "
          f"unmapped {len(report['unmapped'])} (see {tree / 'UNMAPPED.json'})", file=out)
    return True


def _split_block(text):
    """Return (before, after) around our peer-doctrine block, or None when absent."""
    return _seed().split_block(text, DOCTRINE_BEGIN, DOCTRINE_END)


def seed_peer_doctrine(path, block):
    """Write our managed block into a rules file; return "created", "added", "updated" or "present".

    Text outside the markers is never touched. A re-install with identical text changes nothing.
    """
    return _seed().seed_block(path, block, DOCTRINE_BEGIN, DOCTRINE_END)


def unseed_peer_doctrine(path):
    """Remove only our managed block (deleting a file left empty); return "removed" or "absent"."""
    return _seed().unseed_block(path, DOCTRINE_BEGIN, DOCTRINE_END)


def _content_root_pointer():
    """(pointer value or "", the pointer files consulted), read by the shared spawn-free resolver."""
    try:
        mod = _lib("machine_local_impl_resolve")
        value = mod.read_content_root_pointer()
        names = (mod._CONTENT_ROOT_POINTER, mod._LEGACY_ROOT_POINTER)
        dirs = (os.path.join(mod.settings_home(), "machine-local"), mod.claude_home())
    except (OSError, AttributeError):
        return "", ["<content-root pointer unreadable: lib/machine_local_impl_resolve.py missing>"]
    return value, [os.path.join(d, n) for n in names for d in dirs]


def _doctrine_file(base) -> "Path | None":
    """The doctrine source under `<base>/global-doctrine/`: the seed's SOURCE_NAMES order (AGENTS.md, then legacy CLAUDE.md); None when neither is a file."""
    for name in _seed().SOURCE_NAMES:
        cand = Path(base) / "global-doctrine" / name
        if cand.is_file():
            return cand
    return None


def resolve_doctrine(plugin_root=None) -> tuple:
    """Return (root or None, rung, detail): where global-doctrine/ resolved, which rung, what was read.

    Rungs in order: the DoE content-root pointer, then the base beside this install, where a flat
    published checkout keeps the tree under `templates/`. A named `plugin_root` is an explicit override:
    it replaces both the pointer and this script's location. On a miss `rung` is None and `detail`
    names the pointer files read and the beside-install candidates.
    """
    pointer, pointer_files = ("", []) if plugin_root else _content_root_pointer()
    if pointer and _doctrine_file(pointer):
        return Path(pointer), "DoE root pointer", pointer
    if pointer and _doctrine_file(Path(pointer) / "templates"):
        return Path(pointer) / "templates", "published root pointer", pointer
    base = Path(plugin_root) if plugin_root else PLUGIN_ROOT
    for root in (base.parent, base, base.parent / "templates", base / "templates"):
        if _doctrine_file(root):
            return root, "beside install" if not plugin_root else "--plugin-root", str(root)
    if plugin_root:
        return None, None, f"--plugin-root named, pointer not consulted; searched beside {base}"
    state = f"pointer value '{pointer}' has no global-doctrine/AGENTS.md and no global-doctrine/CLAUDE.md" if pointer else "no pointer value"
    return None, None, (f"{state}; pointer files read: {', '.join(pointer_files)}; "
                        f"also searched beside {base}")


def resolve_skills_root(plugin_root=None) -> tuple:
    """Return (skills dir or None, detail): the coordinator skills tree, resolved on the rungs `resolve_doctrine` uses.

    A named `plugin_root` is an explicit override and always yields `<plugin_root>/skills`. Otherwise the
    DoE content-root pointer's `skills/` comes first, then `skills/` beside this install (including
    `templates/`). On a miss the dir is None and `detail` names every candidate searched.
    """
    if plugin_root:
        return Path(plugin_root).absolute() / "skills", f"--plugin-root {plugin_root}"
    pointer, pointer_files = _content_root_pointer()
    candidates = [Path(pointer) / "skills", Path(pointer) / "coordinator" / "skills"] if pointer else []
    base = Path(SKILLS_ROOT).parent
    candidates += [base / "skills", base.parent / "skills", base.parent / "templates" / "skills",
                   base / "templates" / "skills"]
    for cand in candidates:
        if cand.is_dir():
            return cand, str(cand)
    state = f"pointer value '{pointer}'" if pointer else "no pointer value"
    return None, (f"{state}; pointer files read: {', '.join(pointer_files)}; "
                  f"searched: {', '.join(str(c) for c in candidates)}")


class EnrollSourceUnresolved(RuntimeError):
    """No plugin source carrying skills, peer-doctrine template and standing doctrine resolved for an enrollment."""


EnrollSource = namedtuple("EnrollSource", "root skills doctrine_root template origin")

_ENROLLED_SOURCE_FILE = "enrolled-source.json"


def _source_from_root(root, origin) -> "EnrollSource | None":
    """The EnrollSource for `root` when skills/live-peers, the peer-doctrine template and global-doctrine/ all
    exist under it (doctrine in the DoE layout beside it, or the flat published `templates/` layout); else None."""
    root = Path(root).absolute()
    skills = root / "skills"
    template = root / "templates" / "unimatrix" / "peer-doctrine.md"
    if not (skills / "live-peers" / "SKILL.md").is_file() or not template.is_file():
        return None
    for cand in (root.parent, root, root.parent / "templates", root / "templates"):
        if _doctrine_file(cand):
            return EnrollSource(root, skills, cand, template, origin)
    return None


def _enrolled_source_path(dest=None) -> Path:
    return (Path(dest) if dest else settings_home() / "unimatrix") / _ENROLLED_SOURCE_FILE


def _read_enrolled_source(dest, host) -> "Path | None":
    """The root the last successful enrollment of `host` recorded under `dest`, or None (absent, unreadable)."""
    try:
        value = json.loads(_enrolled_source_path(dest).read_text(encoding="utf-8")).get(host)
    except (OSError, ValueError, AttributeError):
        return None
    return Path(value) if isinstance(value, str) and value else None


def _record_enrolled_source(dest, host, root) -> None:
    """Record `root` as the source of `host`'s last successful enrollment (other hosts' entries kept)."""
    path = _enrolled_source_path(dest)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    data[host] = str(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _enroll_source(host, plugin_root=None, dest=None, engine_root=None) -> "EnrollSource":
    """Choose the one root feeding template, standing doctrine and skills for `host`'s enrollment.

    Rungs: (1) `plugin_root` or CLAUDE_PLUGIN_ROOT (a failing explicit root raises at once), (2) the content-root
    pointer (`<p>`, `<p>/coordinator`; doctrine under `global-doctrine/` or `templates/global-doctrine/`),
    (3) beside this install, (4) the root recorded for `host` by its last enrollment while it still resolves.
    Raises EnrollSourceUnresolved naming every rung searched; never writes.
    """
    explicit = plugin_root or os.environ.get("CLAUDE_PLUGIN_ROOT")
    if explicit:
        found = _source_from_root(explicit, f"--plugin-root {explicit}" if plugin_root else f"CLAUDE_PLUGIN_ROOT {explicit}")
        if found is None:
            raise EnrollSourceUnresolved(
                f"named root {explicit} lacks skills/live-peers/SKILL.md, templates/unimatrix/peer-doctrine.md "
                f"or global-doctrine/AGENTS.md or CLAUDE.md (or under templates/global-doctrine/)")
        return found
    searched = []
    pointer, pointer_files = _content_root_pointer()
    if pointer:
        for cand in (Path(pointer), Path(pointer) / "coordinator"):
            searched.append(str(cand))
            found = _source_from_root(cand, f"content-root pointer {cand}")
            if found:
                return found
    for cand in (PLUGIN_ROOT, PLUGIN_ROOT.parent):
        searched.append(str(cand))
        found = _source_from_root(cand, f"beside install {cand}")
        if found:
            return found
    for cand in ((Path(engine_root) / "coordinator", Path(engine_root)) if engine_root else ()):
        searched.append(str(cand))
        found = _source_from_root(cand, f"engine install {cand}")
        if found:
            return found
    recorded = _read_enrolled_source(dest, host)
    if recorded is not None:
        searched.append(f"last enrolled {recorded}")
        found = _source_from_root(recorded, f"last enrolled {recorded}")
        if found:
            return found
    else:
        searched.append(f"no last-enrolled record for {host} in {_enrolled_source_path(dest)}")
    state = f"pointer value '{pointer}'" if pointer else "no pointer value"
    raise EnrollSourceUnresolved(
        f"no --plugin-root, no CLAUDE_PLUGIN_ROOT; {state}; pointer files read: {', '.join(pointer_files)}; "
        f"searched: {'; '.join(searched)}. {_ENROLL_SOURCE_REMEDY}")


_ENROLL_SOURCE_REMEDY = (
    "remedy: name one plugin root holding skills/live-peers/SKILL.md, templates/unimatrix/peer-doctrine.md and "
    "global-doctrine/ (or templates/global-doctrine/): rerun with CLAUDE_PLUGIN_ROOT=<root> in the environment "
    "(setup.py --host <h> --enroll-runtime) or pass --plugin-root <root> to unimatrix-install.py --enroll-runtime --hosts <h>")


def _chosen_enroll_source(label, host, plugin_root, dest, out, engine_root=None) -> "EnrollSource | None":
    """`_enroll_source` for an enroller: None after printing `<label> runtime: plugin source unresolved: <detail>`."""
    try:
        return _enroll_source(host, plugin_root, dest, engine_root)
    except EnrollSourceUnresolved as exc:
        print(f"{label} runtime: plugin source unresolved: {exc}", file=out)
        return None


def doctrine_root(plugin_root=None):
    """The directory holding global-doctrine/, or None when neither the DoE root pointer nor this install carries it."""
    return resolve_doctrine(plugin_root)[0]


def resolve_engine_root():
    """Return (engine_root or None, provenance); never raises.

    COORDINATOR_ENGINE_ROOT (an existing directory) is the explicit operator override; otherwise the
    published klabauter root named by the settings-home registry key repos.agent_klabauter, stamped.
    Never self-locates and never reads the authoring-checkout registry key. A miss returns None with a
    provenance naming the key, or the resolver's first failure line.
    """
    override = os.environ.get("COORDINATOR_ENGINE_ROOT") or ""
    if override and Path(override).is_dir():
        return override, "COORDINATOR_ENGINE_ROOT override"
    try:
        shim_path = next((p for p in (PLUGIN_ROOT / "lib" / "resolve-agent-klabauter" / "_resolve_agent_klabauter.py",
                                      _BIN_DIR.parent / "lib" / "resolve-agent-klabauter" / "_resolve_agent_klabauter.py") if p.is_file()), None)
        if shim_path is None:
            raise RuntimeError("lib/resolve-agent-klabauter/_resolve_agent_klabauter.py not found")
        spec = importlib.util.spec_from_file_location("_resolve_agent_klabauter_for_install", shim_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        root = mod._resolve_published_engine(mod._ml_dir())
    except Exception as exc:
        lines = str(exc).strip().splitlines()
        return None, f"resolver failed: {lines[0] if lines else type(exc).__name__}"
    if root and Path(root).is_dir():
        return str(Path(root)), "published klabauter (repos.agent_klabauter)"
    return None, ("repos.agent_klabauter unset or not a stamped engine build; "
                  "run: machine-local set repos.agent_klabauter <published klabauter root>")


def running_stamped_engine() -> "str | None":
    """The stamped engine build this script runs from, or None. An unstamped checkout is never an answer."""
    for candidate in (_BIN_DIR.parent.parent, _BIN_DIR.parent):
        try:
            if (candidate / "coordinator" / "templates" / "bin" / "_machine_local.py").is_file() and (
                    candidate / "coordinator_core" / "_engine_stamp").read_bytes().strip():
                return str(candidate)
        except OSError:
            continue
    return None


def record_running_engine(out) -> "str | None":
    """Record the running stamped engine as repos.agent_klabauter; return its root, or None when not recorded.

    Used only by a first install that found no registered engine; a registry value already present is never touched."""
    root = running_stamped_engine()
    if not root:
        return None
    reader = Path(root) / "coordinator" / "templates" / "bin" / "_machine_local.py"
    if not reader.is_file():
        return None
    try:
        rc, error = _lib("machine_local_impl_resolve").write_key("repos.agent_klabauter", root, impl=str(reader))
    except (OSError, ImportError, AttributeError) as exc:
        rc, error = 2, str(exc)
    if rc != 0:
        print(f"engine root: could not record repos.agent_klabauter = {root}: {error.strip()[:200]}", file=out)
        return None
    print(f"engine root: recorded repos.agent_klabauter = {root}", file=out)
    return root


def trust_codex_hook(hooks_path, timeout=30, *, dest_dir=None) -> tuple[bool, str]:
    """Mark our Codex SessionStart hook trusted in config.toml via `codex app-server`.

    Codex runs a user hook only after its content hash is recorded under hooks.state; the app-server
    reports the hash (hooks/list) and writes it (config/value/write). Returns (ok, message); never raises.
    """
    exe = shutil.which("codex")
    if not exe:
        return False, "codex not on PATH; hook stays untrusted until reviewed in /hooks"
    hooks_file = Path(hooks_path)
    env = dict(os.environ, CODEX_HOME=str(hooks_file.parent))
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    started = time.time() - 1.0
    try:
        proc = subprocess.Popen(
            [exe, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, env=env, **kwargs,
        )
    except OSError as exc:
        return False, f"codex app-server did not start: {exc}"
    timer = threading.Timer(timeout, proc.kill)
    timer.start()

    def rpc(rid, method, params):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("codex app-server closed before answering")
            msg = json.loads(line)
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg["result"]

    try:
        rpc(1, "initialize", {"clientInfo": {"name": "unimatrix-install", "version": "1"}})
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n")
        proc.stdin.flush()
        expected = _codex_expected_handlers(hooks_file, dest_dir)
        here = hooks_file.resolve()

        def discover(rid):
            """One row per expected handler, keyed by event id; ValueError when any is missing, doubled or misplaced."""
            listed = rpc(rid, "hooks/list", {"cwds": []})
            mine = [
                h for entry in listed.get("data", []) for h in entry.get("hooks", [])
                if _codex_handler_identity(h) in expected.values()
                and Path(h.get("sourcePath", "")).resolve() == here
            ]
            found = {}
            for h in mine:
                ident = (_event_id(h.get("eventName", "")), _codex_handler_identity(h))
                if expected.get(ident) != ident[1] or ident in found:
                    raise ValueError(f"{h.get('eventName', 'hook')} handler is duplicated or on the wrong event")
                found[ident] = h
            missing = sorted(set(expected) - set(found))
            if missing:
                raise ValueError(f"codex did not discover the {', '.join(event for event, _command in missing)} handler (features.hooks disabled?)")
            if len({h.get("key") for h in found.values()}) != len(found):
                raise ValueError("discovered handlers share a trust key")
            return found

        before = discover(2)
        for hook in before.values():
            if not (isinstance(hook.get("key"), str) and hook["key"]
                    and isinstance(hook.get("currentHash"), str) and hook["currentHash"]):
                raise ValueError(f"{hook.get('eventName', 'hook')} reports no key or content hash")
            if hook.get("trustedHash") == hook["currentHash"] or (hook.get("trustedHash") is None and hook.get("trustStatus") == "trusted"):
                continue
            rpc(3, "config/value/write", {
                "keyPath": f'hooks.state.{json.dumps(hook["key"], ensure_ascii=False)}.trusted_hash',
                "value": hook["currentHash"],
                "mergeStrategy": "upsert",
            })
        after = discover(4)
        for ident, hook in after.items():
            name = hook.get("eventName", ident)
            current, trusted = hook.get("currentHash"), hook.get("trustedHash")
            if hook.get("key") != before[ident]["key"] or current != before[ident]["currentHash"]:
                raise ValueError(f"{name} changed while trust was being written")
            if hook.get("enabled") is not True:
                raise ValueError(f"{name} is disabled")
            if not (isinstance(current, str) and current):
                raise ValueError(f"{name} reports no content hash after trust was written")
            # Real Codex reports trustStatus without trustedHash; a trustedHash it does report must still match.
            if trusted is not None and not (isinstance(trusted, str) and trusted == current):
                raise ValueError(f"{name} is untrusted (trustedHash does not equal currentHash)")
            if trusted is None and hook.get("trustStatus") != "trusted":
                raise ValueError(f"{name} is untrusted (no trustedHash and trustStatus is not trusted)")
        return True, f"trusted {len(after)} hook(s)"
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        return False, f"codex hook trust failed: {exc}"
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()
        try:
            reap_codex_home(hooks_file.parent, since=started)
        except Exception:  # noqa: BLE001
            pass


def enroll_codex_runtime(engine_root, *, consent=False, check=False, dest_dir=None, out=None, plugin_root=None) -> int:
    """Shared strict enrollment/update: return zero only for a ready, trusted runtime.

    Check mode is read-only; consent must be the literal boolean True for writes.
    """
    out = out or sys.stdout
    if not check and consent is not True:
        print("Codex runtime: consent.codex_runtime must be true", file=out)
        return 2
    root = Path(engine_root)
    dest = Path(dest_dir) if dest_dir else settings_home() / "unimatrix"
    hp = codex_hooks_path()
    from coordinator_core.install import host_install_codex
    from coordinator_core.install.host_targets import MCP_SERVERS_LABEL
    from coordinator_core.rag_servers import RAG_SERVER
    if not host_present("codex"):
        print("Codex runtime: codex CLI absent; install Codex then rerun coordinator-install", file=out)
        return 7
    ready, note = external_session_capability(str(root))
    if not ready:
        print(f"Codex runtime: lifecycle unavailable: {note}", file=out)
        return 7
    try:
        # Validate operator configuration before changing any owned surface.
        config = hp.with_name("config.toml")
        if config.exists():
            tomllib.loads(config.read_text(encoding="utf-8"))
        data = _load_hooks(hp)
        hook_drift = []
        interpreter = _hook_interpreter(check)
        wanted = codex_hook_events(dest, str(root), interpreter)
        for event, want in wanted.items():
            ours = [g for g in _codex_events(data, hp, event) if _codex_ours(g, dest)]
            if ours != [want]:
                reason = ("no managed entry" if not ours else
                          "duplicate managed entries" if len(ours) > 1 else
                          "differs from the generated entry")
                hook_drift.append((event, reason))
        mcp = host_install_codex.apply(check=True)
        print(f"Codex runtime: hooks={_hooks_word('Codex', hook_drift, wanted, dest, check, out)} mcp={mcp.mcp}", file=out)
        for event, reason in hook_drift:
            print(f"Codex runtime: hook {event} drift in {hp}: {reason}", file=out)
        for line in mcp.notes:
            print(f"Codex runtime: {line}", file=out)
        if mcp.mcp not in ("current", "present", "would-write", "would-replace", "drift"):
            return 7
        source = _chosen_enroll_source("Codex", "codex", plugin_root, dest, out, engine_root=root)
        if source is None:
            return 7
        peer_block = render_peer_doctrine(dest, source.template, source.skills, host="codex")
        if check:
            doctrine = _seed().seed_block(codex_rules_path(), peer_block, DOCTRINE_BEGIN, DOCTRINE_END, check=True)
            status = {"present": "current", "updated": "stale", "added": "missing", "created": "missing"}[doctrine]
            print(f"Codex runtime: peer_doctrine={status}", file=out)
            print("Codex runtime: native trust not probed (read-only)", file=out)
            return 0
        copied = []
        try:
            install_scripts(root / "coordinator" / "bin", dest, copied.append)
        finally:
            if copied:
                print(f"Codex runtime: copied {len(copied)} runtime files into {dest}", file=out)
        if not copied:
            print(f"Codex runtime: runtime files current in {dest}", file=out)
        if hook_drift and hp.is_file():
            backup = hp.with_name(f"{hp.name}.bak-{time.strftime('%Y%m%dT%H%M%S')}")
            shutil.copyfile(hp, backup)
            print(f"Codex runtime: hooks drift converged to the managed form; prior {hp.name} saved as {backup.name}", file=out)
        state = seed_codex_hook(hp, dest, str(root), interpreter)
        ok, note = trust_codex_hook(hp, dest_dir=dest)
        print(f"Codex runtime: hooks={state}; {note}", file=out)
        if not ok:
            return 5
        print(f"Codex runtime: hook server {seed_codex_hook_mcp(config, dest, interpreter)}", file=out)
        footer = seed_codex_status_line(config)
        print(f"Codex runtime: status line {footer}", file=out)
        print(f"Codex runtime: terminal title {seed_codex_terminal_title(config)}", file=out)
        rules = codex_rules_path()
        doctrine = seed_peer_doctrine(rules, peer_block)
        print(f"Codex runtime: peer doctrine {doctrine}", file=out)
        rule = seed_file(codex_exec_rule_path(), render_codex_exec_rule(dest))
        print(f"Codex runtime: exec rule {rule}", file=out)
        missing = _seed_standing_doctrine(
            out, True, False, rules, None,
            Path.home() / ".agents" / "skills", None,
            str(source.root), source.skills)
        if missing:
            print(f"Codex runtime: incomplete: {', '.join(missing)}", file=out)
            return 7
        mcp = host_install_codex.apply()
        print(f"Codex runtime: {MCP_SERVERS_LABEL} MCP {mcp.mcp}", file=out)
        for line in mcp.notes:
            print(f"Codex runtime: {line}", file=out)
        if mcp.mcp == "drift":
            print(f"Codex runtime: {MCP_SERVERS_LABEL} MCP entries are operator-owned and left as found; confirm they reach {RAG_SERVER}", file=out)
        if mcp.mcp not in ("written", "current", "present", "replaced", "drift"):
            return 7
        foreign_left = mcp.mcp == "drift"
        _record_enrolled_source(dest, "codex", source.root)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Codex runtime: {exc}", file=out)
        return 7
    print(f"Codex runtime enrolled; {MCP_SERVERS_LABEL} MCP entries unverified" if foreign_left else "Codex runtime ready", file=out)
    return 0


def enroll_agy_runtime(engine_root, *, consent=False, check=False, dest_dir=None, out=None, plugin_root=None) -> int:
    """Shared strict Agy runtime enrollment/update: return zero only for a ready runtime.

    Check mode is read-only; consent must be the literal boolean True for writes.
    """
    out = out or sys.stdout
    if not check and consent is not True:
        print("Agy runtime: consent.agy_runtime must be true", file=out)
        return 2
    root = Path(engine_root)
    dest = Path(dest_dir) if dest_dir else settings_home() / "unimatrix"
    hp = agy_hooks_path()
    pj = agy_plugins_path()
    settings = agy_settings_path()
    host_install_agy = _host_install_agy(root)
    if not host_present("agy"):
        print("Agy runtime: agy CLI absent; install Antigravity then rerun coordinator-install", file=out)
        return 7
    ready, note = external_session_capability(str(root))
    if not ready:
        print(f"Agy runtime: lifecycle unavailable: {note}", file=out)
        return 7
    try:
        data = _load_hooks(hp)
        want = agy_hook_entry(dest, str(root))
        hooks_drift = not _agy_entry_current(data.get(AGY_HOOK_KEY), want)
        tree = dest / AGY_PLUGIN_TREE_DIR
        pjson = tree / "plugin.json"
        plugin_ok = False
        if pjson.is_file():
            try:
                loaded = json.loads(pjson.read_text(encoding="utf-8"))
                plugin_ok = isinstance(loaded, dict) and bool(loaded.get("version"))
            except (OSError, ValueError):
                plugin_ok = False
        mcp = host_install_agy.apply(check=True)
        print(f"Agy runtime: hooks={_hooks_word('Agy', hooks_drift, want, dest, check, out)} plugin={'current' if plugin_ok else 'drift'} mcp={mcp.mcp}", file=out)
        if mcp.mcp not in ("current", "present", "would-write", "would-repair", "drift"):
            return 7
        source = _chosen_enroll_source("Agy", "agy", plugin_root, dest, out, engine_root=root)
        if source is None:
            return 7
        _plugin_gen().validate_agy_core(source.root)
        if check:
            reg =register_agy_plugin(tree, pj, out, check=True, label="Agy runtime", engine_root=root)
            return 7 if reg is not None and not reg.ok else 0
        written = host_install_agy.apply()
        if written.mcp not in ("written", "repaired", "current", "present", "drift"):
            print(f"Agy runtime: mcp={written.mcp}", file=out)
            return 7
        for note in getattr(written, "notes", ()):
            print(f"Agy runtime: {note}", file=out)
        install_scripts(root / "coordinator" / "bin", dest)
        state = seed_agy_hook(hp, dest, str(root))
        print(f"Agy runtime: hooks={state}", file=out)
        print(f"Agy runtime: status line {seed_host_status_line(settings, 'agy')}", file=out)
        seed_agy_allow_rule(settings, rules=agy_absolute_allow_rules(dest, launcher_sac_blocked()))
        _seed_agy_config(hp.with_name("config.json"), out)
        resolved_plugin = (source.root if (source.root / ".claude-plugin" / "plugin.json").is_file()
                           else _resolve_agy_plugin_root(plugin_root or str(source.root)))
        ns = types.SimpleNamespace(plugin_root=str(resolved_plugin), out=str(tree))
        if not _write_agy_plugin_tree(ns, out, dest):
            print("Agy runtime: plugin tree generation failed", file=out)
            return 7
        if not agy_registration_effective(register_agy_plugin(tree, pj, out, label="Agy runtime", engine_root=root), root):
            print("Agy runtime: native plugin registration not effective", file=out)
            return 7
        seed_agy_sidecar(agy_sidecars_dir(), dest)
        seed_peer_doctrine(agy_rules_path(), render_peer_doctrine(dest, source.template, source.skills, host="agy"))
        missing = _seed_standing_doctrine(
            out, False, True, None, agy_rules_path(),
            None, hp.with_name("skills.json"),
            str(source.root), source.skills,
        )
        if missing:
            print(f"Agy runtime: incomplete: {', '.join(missing)}", file=out)
            return 7
        final = host_install_agy.apply(check=True)
        if final.mcp not in ("current", "drift"):
            print(f"Agy runtime: mcp={final.mcp}", file=out)
            return 7
        _record_enrolled_source(dest, "agy", source.root)
    except (OSError, ValueError, RuntimeError) as exc:
        if is_engine_failure(exc):
            print(f"Agy runtime: {_engine_failure_line(exc, 'The Agy runtime was not verified.')}", file=out)
        else:
            print(f"Agy runtime: {exc}", file=out)
        return 7
    print("Agy runtime ready", file=out)
    return 0


def _grok_missing(out, precondition, install) -> int:
    """Print the failed Grok precondition and the command that supplies it; return 7."""
    print(f"Grok runtime: precondition missing: {precondition}", file=out)
    print(f"Grok runtime: install: {install}", file=out)
    return 7


def enroll_grok_runtime(engine_root, *, consent=False, check=False, dest_dir=None, out=None, plugin_root=None) -> int:
    """Shared strict Grok runtime enrollment/update: return zero only for a ready runtime.

    Check mode is read-only; consent must be the literal boolean True for writes.
    """
    out = out or sys.stdout
    if not check and consent is not True:
        print("Grok runtime: consent.grok_runtime must be true", file=out)
        return 2
    root = Path(engine_root)
    dest = Path(dest_dir) if dest_dir else settings_home() / "unimatrix"
    hp = grok_hooks_path()
    config = grok_config_path()
    from coordinator_core.install import host_install_grok
    from coordinator_core.install.host_install_agy import HostInstallRefused
    if not host_present("grok"):
        return _grok_missing(out, "grok CLI absent (not found on PATH)",
                             "install the Grok CLI so `grok` (grok.exe on Windows) is on PATH, then rerun: python scripts/setup.py --i-am-agent")
    ready, note = external_session_capability(str(root))
    if not ready:
        return _grok_missing(out, f"lifecycle unavailable: {note}",
                             "update the published engine (machine-local set repos.agent_klabauter <published klabauter root>), then rerun: python scripts/setup.py --i-am-agent")
    try:
        if config.exists():
            tomllib.loads(config.read_text(encoding="utf-8"))
        data = _load_hooks(hp)
        owned = [g for g in _grok_pretool(data, hp) if _grok_group_ours(g)]
        wanted = grok_hook_entry(dest, str(root))
        trust = host_install_grok.apply(check=True)
        print(f"Grok runtime: hooks={_hooks_word('Grok', owned != [wanted], wanted, dest, check, out)} trust={trust.mcp}", file=out)
        if trust.mcp not in ("current", "would-write"):
            return _grok_missing(out, f"folder trust {trust.mcp}: {'; '.join(trust.notes) or trust.config_path}",
                                 f"repair or remove {trust.config_path} (valid TOML), then rerun: python scripts/setup.py --i-am-agent")
        source = _chosen_enroll_source("Grok", "grok", plugin_root, dest, out, engine_root=root)
        if source is None:
            return _grok_missing(out, "plugin source unresolved",
                                 "pass --plugin-root <coordinator checkout> or run: machine-local set repos.agent_klabauter <published klabauter root>")
        plugin_root, skills_root = str(source.root), source.skills
        peer_block = render_peer_doctrine(dest, source.template, skills_root, host="grok")
        if check:
            plugin = host_install_grok.reconcile_plugin(Path(plugin_root), check=True)
            print(f"Grok runtime: plugin {plugin.status}" + "".join(f"; {note}" for note in plugin.notes), file=out)
            return 0
        written = host_install_grok.apply()
        print(f"Grok runtime: folder trust {written.mcp}", file=out)
        if written.mcp not in ("written", "current"):
            return _grok_missing(out, f"folder trust {written.mcp}: {'; '.join(written.notes) or written.config_path}",
                                 f"free or repair {written.config_path}(.lock) and any process holding it, then rerun: python scripts/setup.py --i-am-agent")
        copied = []
        try:
            install_scripts(root / "coordinator" / "bin", dest, copied.append)
        finally:
            if copied:
                print(f"Grok runtime: copied {len(copied)} runtime files into {dest}", file=out)
        try:
            print(f"Grok runtime: ~/.local/bin link {link_grok_local_bin()}", file=out)
        except OSError as exc:
            print(f"Grok runtime: ~/.local/bin link not made ({exc})", file=out)
        print(f"Grok runtime: hooks={seed_grok_hook(hp, dest, str(root))}", file=out)
        print(f"Grok runtime: status line {seed_host_status_line(config, 'grok')}", file=out)
        print(f"Grok runtime: peer doctrine {seed_peer_doctrine(grok_rules_path(), peer_block)}", file=out)
        missing = _seed_standing_doctrine(
            out, False, False, None, None, None, None,
            plugin_root, skills_root, True, grok_skills_path())
        if missing:
            return _grok_missing(out, f"incomplete: {', '.join(missing)}",
                                 "rerun: python scripts/setup.py --i-am-agent (seeds the missing standing doctrine and skills)")
        plugin = host_install_grok.reconcile_plugin(Path(plugin_root))
        print(f"Grok runtime: plugin {plugin.status}" + "".join(f"; {note}" for note in plugin.notes)
              + "".join(f"; rule not discovered: {rule}" for rule in plugin.rules_undiscovered), file=out)
        if not plugin.ok:
            return _grok_missing(out, f"plugin {plugin.status}",
                                 f"fix the fault named above, then remove the registration: grok plugin uninstall {plugin.plugin} --confirm, then rerun: python scripts/setup.py --i-am-agent")
        if grok_plugin_exposes_skills(grok_skills_path().parent, plugin_root):
            print(f"Grok runtime: skills exposed by the plugin; pruned {len(_seed().unseed_codex_skills(grok_skills_path()))} seeded", file=out)
        _record_enrolled_source(dest, "grok", source.root)
    except (OSError, ValueError, RuntimeError, HostInstallRefused) as exc:
        return _grok_missing(out, f"{type(exc).__name__}: {exc}",
                             "repair the file named above (config.toml, hooks/coordinator.json, trusted_folders.toml), then rerun: python scripts/setup.py --i-am-agent")
    print("Grok runtime ready", file=out)
    return 0


def _runtime_source_bin(root) -> Path:
    source = Path(root) / "coordinator" / "bin"
    return source if source.is_dir() or not (Path(root) / "bin").is_dir() else Path(root) / "bin"


def _engine_install_module(root, name) -> types.ModuleType:
    """`coordinator_core.install.<name>` from the resolved engine root (put on sys.path when not already importable)."""
    try:
        return importlib.import_module(f"coordinator_core.install.{name}")
    except ImportError:
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        return importlib.import_module(f"coordinator_core.install.{name}")


def _enrollment_peer_rules(host, dest, source) -> tuple:
    """(rules file, peer-doctrine block) for a host whose rules file is `<host home>/AGENTS.md`, rendered from `source`."""
    registry = _load_host_registry()
    return registry.home(registry.spec(host)) / "AGENTS.md", render_peer_doctrine(dest, source.template, source.skills, host=host)


def _dead_hook_scripts(rows, dest) -> list:
    """The scripts of ours that the generated hook rows run and `dest` lacks: a row that matches but runs nothing."""
    text = rows if isinstance(rows, str) else json.dumps(rows)
    named = dict.fromkeys((*VENDORED_SCRIPTS, *OPTIONAL_SCRIPTS))
    return [str(Path(dest) / name) for name in named if name in text and not (Path(dest) / name).is_file()]


def _hooks_word(label, drift, rows, dest, check, out) -> str:
    """"current" or "drift" for a host's hook rows; a check also counts a missing script as drift and names it."""
    dead = _dead_hook_scripts(rows, dest) if check else []
    for script in dead:
        print(f"{label} runtime: hook script missing: {script}", file=out)
    return "drift" if drift or dead else "current"


def _skills_only_runtime(label, host, engine_root, check, dest_dir, out, plugin_root, apply_host, seed_hooks, scripts) -> int:
    """Shared strict Muse/Vibe enrolment: the host's writer, the receive hooks, peer doctrine, doctrine and skills.

    `apply_host(root, interpreter, dest, catalog, check)` returns (status, notes) for the host's writer;
    `seed_hooks(root, dest, interpreter, check)` returns the hook state string; `scripts` are what its rows run."""
    root = Path(engine_root)
    dest = Path(dest_dir) if dest_dir else settings_home() / "unimatrix"
    if not host_present(host):
        print(f"{label} runtime: CLI absent; staged, enrolled when it appears", file=out)
        return 7
    source = _chosen_enroll_source(label, host, plugin_root, dest, out, engine_root=root)
    if source is None:
        return 7
    selected, skills_root = str(source.root), source.skills
    try:
        if host == "muse":
            _seed().host_skill_names(skills_root, host)
        probed = seed_hooks(root, dest, None, True)
        if check:
            print(f"{label} runtime: hooks={_hooks_word(label, probed != 'present', ' '.join(scripts), dest, check, out)}", file=out)
        interpreter = _hook_interpreter(check)
        status, notes = apply_host(root, interpreter, dest, skills_root, True)
        print(f"{label} runtime: settings={status}", file=out)
        if status not in ("current", "would-write", "present"):
            for note in notes:
                print(f"{label} runtime: {note}", file=out)
            return 7
        rules, block = _enrollment_peer_rules(host, dest, source)
        install_scripts(_runtime_source_bin(root), dest, check=check)
        if check:
            return 0
        status, notes = apply_host(root, interpreter, dest, skills_root, False)
        if status not in ("current", "written", "present"):
            for note in notes:
                print(f"{label} runtime: {note}", file=out)
            print(f"{label} runtime: settings={status}", file=out)
            return 7
        state = seed_hooks(root, dest, interpreter, False)
        print(f"{label} runtime: hooks={state}", file=out)
        print(f"{label} runtime: peer doctrine {seed_peer_doctrine(rules, block)}", file=out)
        missing = _seed_standing_doctrine(out, False, False, None, None, None, None, selected, skills_root,
                                          False, None, host == "mistral", host == "muse")
        if missing or state not in ("created", "updated", "written", "present"):
            print(f"{label} runtime: incomplete: {', '.join(missing) or 'hooks'}", file=out)
            return 7
        _clear_skipped_host(dest, host)
        _record_enrolled_source(dest, host, source.root)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"{label} runtime: {exc}", file=out)
        return 7
    print(f"{label} runtime ready", file=out)
    return 0


def enroll_muse_runtime(engine_root, *, consent=False, check=False, dest_dir=None, out=None, plugin_root=None) -> int:
    """Shared strict Muse runtime enrollment/update: return zero only for a ready runtime.

    Check mode is read-only; consent must be the literal boolean True for writes.
    """
    out = out or sys.stdout
    if not check and consent is not True:
        print("Muse runtime: consent.muse_runtime must be true", file=out)
        return 2
    muse = _engine_install_module(engine_root, "host_install_muse")

    def apply_host(root, interpreter, dest, skills_root, probe) -> tuple:
        res = muse.apply(check=probe, interpreter=interpreter, dest=dest, catalog_root=skills_root)
        return res.mcp, res.notes

    def seed_hooks(root, dest, interpreter, probe) -> str:
        return seed_muse_hooks(muse_settings_path(), dest, interpreter=interpreter, check=probe)

    return _skills_only_runtime("Muse", "muse", engine_root, check, dest_dir, out, plugin_root, apply_host, seed_hooks,
                                (MUSE_DRAIN, GUARD_SCRIPT))


def enroll_vibe_runtime(engine_root, *, consent=False, check=False, dest_dir=None, out=None, plugin_root=None) -> int:
    """Shared strict Mistral Vibe runtime enrollment/update: return zero only for a ready runtime.

    Check mode is read-only; consent must be the literal boolean True for writes.
    """
    out = out or sys.stdout
    if not check and consent is not True:
        print("Vibe runtime: consent.vibe_runtime must be true", file=out)
        return 2
    mistral = _engine_install_module(engine_root, "host_install_mistral")

    def apply_host(root, interpreter, dest, skills_root, probe) -> tuple:
        res = mistral.apply(check=probe, catalog_root=skills_root)
        return res.mcp, res.notes

    def seed_hooks(root, dest, interpreter, probe) -> str:
        return seed_vibe_receive_plugin(dest, engine_root=root, interpreter=interpreter, check=probe)

    return _skills_only_runtime("Vibe", "mistral", engine_root, check, dest_dir, out, plugin_root, apply_host, seed_hooks,
                                (VIBE_BOOT, VIBE_DRAIN, VIBE_SESSIONSTART_SCRIPT, GUARD_SCRIPT))


def _runtime_enrollers() -> dict:
    """The strict runtime-enrolment function for each host that has a runtime to enroll."""
    return {"codex": enroll_codex_runtime, "agy": enroll_agy_runtime, "grok": enroll_grok_runtime,
            "muse": enroll_muse_runtime, "mistral": enroll_vibe_runtime}


SKIPPED_HOSTS_FILE = "skipped-hosts.json"


def read_skipped_hosts(dest) -> list:
    """Hosts the operator skipped (`--skip-hosts`), persisted beside the scripts; [] when none recorded."""
    try:
        data = json.loads((Path(dest) / SKIPPED_HOSTS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    hosts = data.get("hosts") if isinstance(data, dict) else None
    return sorted({h for h in hosts if isinstance(h, str)}) if isinstance(hosts, list) else []


def write_skipped_hosts(dest, hosts) -> None:
    """Replace the recorded skips with `hosts`; the file is removed when none remain."""
    path = Path(dest) / SKIPPED_HOSTS_FILE
    if not hosts:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "hosts": sorted(set(hosts))}, indent=2) + "\n", encoding="utf-8")


def _clear_skipped_host(dest, host) -> None:
    current = read_skipped_hosts(dest)
    if host in current:
        write_skipped_hosts(dest, [h for h in current if h != host])


def _put_engine_on_path(root) -> None:
    if root and importlib.util.find_spec("coordinator_core") is None:
        sys.path.insert(0, str(root))


def _registered_foreign_hosts() -> list:
    """Every registered non-Claude host id, registry order (muse included although the engine setup list omits it)."""
    return [s.id for s in _load_host_registry().REGISTRY if s.foreign]


def _enroll_hosts(out, engine_root, dest, plugin_root, skip, enroll=None, record=True) -> int:
    """Strictly enrol every registered foreign host found on PATH, stage every absent one, honour recorded skips.

    One host's failure never stops the rest; it is named and the result is 7. `enroll` replaces the real
    enrolment functions (host, root -> rc)."""
    enrollers = _runtime_enrollers()
    _put_engine_on_path(engine_root)
    rc, absent, arrived, failed, skipped = 0, [], [], [], []
    for host in _registered_foreign_hosts():
        if host in skip:
            skipped.append(host)
            print(f"host {host}: SKIP (operator skip recorded; --enroll-runtime --hosts {host} clears it)", file=out)
            continue
        if not host_present(host):
            absent.append(host)
            print(f"host {host}: CLI not on PATH; staged, enrolled when it appears", file=out)
            continue
        try:
            result = (enroll or (lambda h, r: enrollers[h](r, consent=True, check=False, dest_dir=dest, out=out,
                                                           plugin_root=plugin_root)))(host, engine_root)
        except Exception as exc:  # one host's failure never stops the rest
            print(f"host {host}: enrolment raised {type(exc).__name__}: {exc}", file=out)
            result = 7
        if result:
            print(f"host {host}: ENROLMENT FAILED (rc {result})", file=out)
            failed.append(host)
            rc = 7
        else:
            arrived.append(host)
            print(f"host {host}: enrolled", file=out)
    print("HOSTS " + json.dumps({"enrolled": arrived, "failed": failed, "staged": absent, "skipped": skipped}), file=out)
    if record:
        try:
            record_deferred_hosts(dest, absent, arrived, actions={h: ["runtime-enroll"] for h in absent})
        except OSError as exc:
            print(f"WARN: deferred-host marker not written: {exc}", file=out)
            rc = 7
    return rc


_HOOK_MARKERS = ("unimatrix-", "external_registry")


def _config_commands(path) -> list:
    """Every `command` string in a host config (JSON, or Vibe's hooks.toml) that names one of our hook scripts."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
        data = tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
    except (OSError, ValueError):
        return []
    found = []

    def walk(node) -> None:
        if isinstance(node, dict):
            cmd = node.get("command")
            if isinstance(cmd, str) and any(m in cmd for m in _HOOK_MARKERS):
                found.append(cmd)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return found


def _host_hook_configs(host, dest) -> list:
    """The files that carry a host's hook commands."""
    registry = _load_host_registry()
    if host == "codex":
        return [codex_hooks_path()]
    if host == "agy":
        return [agy_hooks_path()]
    if host == "grok":
        return [grok_hooks_path()]
    if host == "muse":
        return [muse_settings_path()]
    return [vibe_plugin_root() / "ai.mistral.vibe" / "hooks.toml"] if host == "mistral" else [registry.home(registry.spec(host))]


def _host_enrolment_problems(host, dest) -> list:
    """What is wrong with a detected host's installed enrolment, read from its hook config files only; no hook is run."""
    commands = [c for path in _host_hook_configs(host, dest) for c in _config_commands(path)]
    if not commands:
        return [f"no unimatrix hook commands in {', '.join(str(p) for p in _host_hook_configs(host, dest))}"]
    problems = []
    for cmd in commands:
        try:
            first = shlex.split(cmd, posix=os.name != "nt")[0].strip('"').replace("\\", "/")
        except ValueError:
            first = ""
        if not first or _interpreter_dead(first):
            problems.append(f"hook interpreter missing: {first or '?'}")
        if "--engine-root" in cmd:
            problems.append("hook command names an engine root")
    return sorted(set(problems))


def _enroll_device_check(out, dest, agent_dir, skip=None, present=None) -> int:
    """`--enroll-device --check`: report script and login-agent drift, then each registered foreign host as
    enrolled, staged (CLI absent, record kept) or NOT ENROLLED; write nothing, spawn no host CLI."""
    engine_root, provenance = resolve_engine_root()
    if not engine_root:
        print(f"REFUSE: engine root unresolved ({provenance})", file=out)
        return 7
    source_bin = Path(engine_root) / "coordinator" / "bin"
    if not source_bin.is_dir() and (Path(engine_root) / "bin").is_dir():
        source_bin = Path(engine_root) / "bin"
    drifted = []
    try:
        install_scripts(source_bin, dest, drifted.append, check=True)
    except (FileNotFoundError, PipeCapabilityRefused) as exc:
        print(f"REFUSE: {exc}", file=out)
        return 7
    print(f"device: scripts={'drift' if drifted else 'current'} ({len(drifted)} to copy) "
          f"login agent={login_agent_state(dest, agent_dir)}", file=out)
    skipped = set(read_skipped_hosts(dest) if skip is None else skip)
    staged = read_deferred_hosts(dest)
    rc = 0
    for host in _registered_foreign_hosts():
        if host in skipped:
            print(f"host {host}: skipped (operator skip recorded)", file=out)
        elif not (present or host_present)(host):
            if host in staged:
                print(f"host {host}: staged [prepared] (CLI absent; recorded for enrolment when it appears)", file=out)
            else:
                print(f"NOT ENROLLED: {host}: CLI absent and not staged [broken]; run unimatrix-install.py --enroll-device", file=out)
                rc = 7
        else:
            problems = _host_enrolment_problems(host, dest)
            if problems:
                print(f"NOT ENROLLED: {host}: {'; '.join(problems)} [broken]", file=out)
                rc = 7
            else:
                print(f"host {host}: enrolled [inducted]", file=out)
    return rc


REPROJECT_MANIFEST_DIRNAME = "reproject-manifests"

INSTALL_ROUTES_EPILOG = """\
Three routes reach Codex skills and doctrine (full page: docs/wiki/unimatrix-install-routes.md).

1. full: --install --hosts codex
   touches: shared scripts in <settings home>/unimatrix (install and upgrade), orphan daemon and stale relay
            reaps, forced-command rewrites in the effective authorized_keys, a conditional router restart,
            then the Codex host install (hooks, trust, status line, rules file, ~/.agents/skills).
   rollback: re-run --install from the prior checkout, restore the authorized_keys lines, restart the autolink
             (unimatrix-autolink.py); --uninstall removes what --install seeded for Codex.
   use when: scripts, relay keys or the router must change on this box.

2. runtime: --enroll-runtime --hosts codex
   touches: returns before the SSH, reap and router steps, but still runs install_scripts, hooks and native
            trust (hooks.json saved as .bak-<ts>), config.toml status line and title, the MCP entry, the rules
            file doctrine, the exec rule and ~/.agents/skills.
   rollback: --uninstall, plus the hooks.json .bak-<ts> file.
   use when: the Codex runtime itself (hooks, trust, MCP) needs enrolling or updating.

3. reproject: --reproject --hosts codex --plugin-root DIR [--check]
   touches: only the Codex skill names the plugin projects under ~/.agents/skills (with their
            .coordinator-managed markers), stale managed entries those markers show, the two managed blocks of
            the Codex rules file, one manifest under <settings home>/unimatrix/reproject-manifests, and the
            seeder's refresh lock .skills.unimatrix-skill.lock beside the skills directory (recorded in the
            manifest). Never scripts, daemons, relays, authorized_keys, the router, hooks, trust, config or MCP.
   rollback: --undo MANIFEST (the path apply prints as `manifest:`; apply also prints the exact `undo:` argv).
             Undo restores link types and targets, tree bytes, markers, absences and the doctrine bytes, and
             removes an apply-created lock only while it holds it, empty and unreplaced (on Windows it marks the
             held handle for deletion, then unlocks and closes; never close then unlink); otherwise it names a
             residual (lock busy, lock replaced, lock changed, lock not empty, lock delete refused) and leaves the lock;
             lock replaced and lock changed also exit non-zero.
   use when: Codex skills or doctrine need re-rendering from a plugin root and nothing shared should move.
   --check lists every `would write:` and `would prune:` path and writes nothing. A host other than codex is
   refused by name.
"""


def _reproject_inventory(seed, skills_root) -> dict:
    """The bound source inventory from the manifest module: selected names and a digest of each tree. Raises
    ValueError (SourceIncomplete) for a pinned tree without SKILL.md or a selection that differs from the core list,
    OSError for an unreadable source."""
    from _unimatrix import reproject_manifest as rm
    core = seed._core_skill_names(skills_root)
    rm.check_pinned_sources(skills_root, core)
    return rm.bind_source_inventory(skills_root, core, seed._skill_dirs(skills_root, core))


def _reproject_preflight(plugin_root, skills_dir, rules_path, link_ops) -> dict:
    """Read-only plan for --reproject: the selected skill names, stale managed names, doctrine root, rendered
    peer block and the captured preimage manifest. ValueError/OSError/CaptureError mean refuse with nothing written."""
    from _unimatrix import reproject_manifest as rm
    seed = _seed()
    skills_root = resolve_skills_root(plugin_root)[0]
    if skills_root is None or not Path(skills_root).is_dir():
        raise ValueError(f"required skills source is not a directory: {skills_root}")
    core = seed._core_skill_names(skills_root)
    inventory = _reproject_inventory(seed, skills_root)
    live = {src.name: src for src in seed._skill_dirs(skills_root, core)}
    dest_root = Path(skills_dir).resolve()
    markers = sorted(dest_root.glob("*" + rm.MANAGED_SUFFIX)) if dest_root.is_dir() else []
    if core is None:
        for marker in markers:
            name = marker.name[: -len(rm.MANAGED_SUFFIX)]
            if name not in live and os.path.lexists(Path(skills_root) / name):
                raise ValueError(f"required skill source has no readable SKILL.md: {Path(skills_root) / name}")

    def adoptable(dest_path, src) -> bool:
        return seed._marker(dest_path).is_file() or (
            seed._is_link(dest_path) and dest_path.is_dir() and dest_path.samefile(src))

    conflicts = [n for n, src in live.items() if os.path.lexists(dest_root / n) and not adoptable(dest_root / n, src)]
    if conflicts:
        raise ValueError("required Codex skills unresolved (foreign destinations, no managed marker and not a link to "
                         f"the plugin source): {', '.join(str(dest_root / n) for n in conflicts)}")
    stale = [m.name[: -len(rm.MANAGED_SUFFIX)] for m in markers if m.name[: -len(rm.MANAGED_SUFFIX)] not in live]
    root, _rung, detail = resolve_doctrine(plugin_root)
    if root is None:
        raise OSError(f"global-doctrine/ not found: {detail}")
    (_doctrine_file(root) or Path(root) / "global-doctrine" / _seed().SOURCE_NAMES[0]).read_bytes()
    (Path(root) / "global-doctrine" / "rules/rules.md").read_bytes()
    peer_block = render_peer_doctrine(settings_home() / "unimatrix", _peer_doctrine_template(plugin_root, optional=True), skills_root, host="codex")
    seed_blocks = [(seed.DOCTRINE_BEGIN, seed.DOCTRINE_END), (DOCTRINE_BEGIN, DOCTRINE_END)]
    names = [dest_root / n for n in sorted(live)] + [dest_root / n for n in stale]
    lock = dest_root.with_name(f".{dest_root.name}.unimatrix-skill.lock")
    manifest = rm.capture(names, Path(rules_path), seed_blocks, link_ops, lock=lock)
    return {"dest_root": dest_root, "skills_root": skills_root, "live": sorted(live), "stale": stale,
            "doctrine_root": Path(root), "peer_block": peer_block, "manifest": manifest, "rules": Path(rules_path),
            "lock": lock, "inventory": inventory}


class _InjectedReprojectFailure(RuntimeError):
    """The fail_after test hook fired."""


def _reproject_apply(plan, fail_after, out) -> None:
    """Seed the skills (counting each written entry for the fail_after hook), then both Codex doctrine blocks."""
    seed = _seed()
    from _unimatrix import reproject_manifest as rm
    try:
        core = seed._core_skill_names(plan["skills_root"])
        rm.verify_source_inventory(plan["inventory"], plan["skills_root"], core, seed._skill_dirs(plan["skills_root"], core))
    except (OSError, ValueError) as exc:
        raise RuntimeError(str(exc) if str(exc).startswith("reproject-inventory-stale") else
                           f"reproject-inventory-stale: source unreadable at apply: {exc}") from exc
    if fail_after == 0:
        raise _InjectedReprojectFailure("simulated failure before any name was written")
    written = []
    original = seed._replace_skill_entry

    def counted(root, target, *args, **kwargs) -> None:
        original(root, target, *args, **kwargs)
        written.append(target)
        if fail_after is not None and len(written) >= fail_after:
            raise _InjectedReprojectFailure(f"simulated failure after {len(written)} name(s) written")

    if fail_after is not None:
        seed._replace_skill_entry = counted
    try:
        names = seed.seed_codex_skills(plan["dest_root"], plan["skills_root"])
    finally:
        seed._replace_skill_entry = original
    print(f"codex skills available {len(names)} in {plan['dest_root']}", file=out)
    if fail_after is not None:
        raise _InjectedReprojectFailure(f"simulated failure after {len(written)} name(s) written")
    _put_engine_on_path(resolve_engine_root()[0])
    slots = _doctrine_slots()
    from coordinator_core.temp_layout import managed_tempdir

    with tempfile.TemporaryDirectory(prefix="unimatrix-reproject-", dir=managed_tempdir()) as scratch:
        slots.refresh_live_copy(plan["doctrine_root"] / "global-doctrine", scratch)
        res = slots.apply_slots([CODEX_HOST], scratch, paths={CODEX_HOST: plan["rules"]})[0]
    if res.status in ("refused", "error", "half-marker", "no-live-copy"):
        raise OSError(f"codex coordinator doctrine {res.status}: {res.note}")
    print(f"codex coordinator doctrine {res.status} in {res.path}", file=out)
    print(f"codex peer doctrine {seed_peer_doctrine(plan['rules'], plan['peer_block'])} in {plan['rules']}", file=out)


def reproject_codex(plugin_root, check, out, *, skills_dir=None, rules_path=None, manifest_root=None,
                    fail_after=None, link_ops=None) -> int:
    """Re-render only the Codex skills and the two managed doctrine blocks from `plugin_root`.

    Runs no shared step. `check` lists `would write:` and `would prune:` paths and writes nothing. Apply
    records the preimages as a manifest, rolls back on any failure (rc 7, or rc 6 with the undo argv when the
    rollback itself failed) and prints `manifest:` and `undo:` on success. `fail_after=N` raises after N written
    names, or after the skills seed when fewer were written (test hook); `link_ops` replaces the real link
    primitives (test seam). Returns 0, 2 (refused), 6 or 7.
    """
    from _unimatrix import reproject_manifest as rm
    try:
        settings = settings_home()
        root = Path(manifest_root) if manifest_root else settings / "unimatrix" / REPROJECT_MANIFEST_DIRNAME
        skills_dir = Path(skills_dir) if skills_dir else Path.home() / ".agents" / "skills"
        rules_path = Path(rules_path) if rules_path else codex_rules_path()
        for probe in (root, *root.parents):
            if os.path.lexists(probe):
                if not probe.is_dir():
                    raise OSError(f"{probe} is not a directory")
                break
    except (OSError, RuntimeError) as exc:
        print(f"REFUSE: manifest root unresolved ({exc}); set COORDINATOR_SETTINGS_HOME", file=out)
        return 2
    try:
        plan = _reproject_preflight(plugin_root, skills_dir, rules_path, link_ops)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"REFUSE: {exc}", file=out)
        return 2
    if check:
        for name in plan["live"]:
            print(f"would write: {plan['dest_root'] / name}", file=out)
        print(f"would write: {plan['rules']}", file=out)
        for name in plan["stale"]:
            print(f"would prune: {plan['dest_root'] / name}", file=out)
        print(rm.lock_check_line(plan["lock"]), file=out)
        print("nothing written (--check)", file=out)
        return 0
    try:
        manifest_path = rm.write_manifest(plan["manifest"], root)
    except OSError as exc:
        print(f"REFUSE: manifest not written ({exc}); nothing changed", file=out)
        return 2
    undo = _quote_argv([_console_python(), str(Path(__file__).resolve()), "--undo", str(manifest_path)])
    try:
        _reproject_apply(plan, fail_after, out)
        rm.stamp_lock_identity(plan["manifest"])
        _rewrite_manifest(manifest_path, plan["manifest"])
    except BaseException as exc:
        if not isinstance(exc, Exception):
            print(f"interrupted ({type(exc).__name__}); rolling back; if that fails run: {undo}", file=out)
        rm.stamp_lock_identity(plan["manifest"])
        try:
            _rewrite_manifest(manifest_path, plan["manifest"])
        except OSError as rewrite_exc:
            print(f"note: lock identity not recorded in the manifest ({rewrite_exc}); undo uses the original manifest",
                  file=out)
        try:
            rm.restore(plan["manifest"], link_ops)
        except rm.RestoreFailed as failed:
            print(f"ROLLBACK FAILED: {failed}; run: {undo}", file=out)
            return 6
        lock = plan["manifest"].get("lock")
        if lock and lock["kind"] == "absent" and os.path.lexists(lock["path"]):
            print(f"residual: {lock['path']}: refresh lock created by the apply left in place (see --undo {manifest_path})",
                  file=out)
        print(f"reproject failed: {exc}; rolled back to the recorded preimage (manifest {manifest_path})", file=out)
        if not isinstance(exc, Exception):
            raise
        return 7
    print(f"manifest: {manifest_path}", file=out)
    print(f"undo: {undo}", file=out)
    return 0


def _rewrite_manifest(path, manifest) -> None:
    """Replace the manifest at `path` atomically (apply records the lock identity after the preimage was written)."""
    from _unimatrix import reproject_manifest as rm
    rm.atomic_write_bytes(Path(path), json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"))


def undo_reproject(manifest_path, out, link_ops=None) -> int:
    """Restore every name, marker and doctrine block a --reproject manifest recorded. Returns 0, 2 (unreadable) or 6
    (restore failed, or the apply-created lock was replaced or changed and is left in place)."""
    from _unimatrix import reproject_manifest as rm
    try:
        manifest = rm.load_manifest(Path(manifest_path))
        rm.validate_undo_scope(manifest)
    except (ValueError, KeyError, TypeError) as exc:
        print(f"REFUSE: {exc}", file=out)
        return 2
    residuals: list = []
    try:
        restored = rm.restore(manifest, link_ops, residuals)
    except rm.RestoreFailed as failed:
        print(f"UNDO FAILED: {failed}", file=out)
        return 6
    print(f"restored {len(restored)} path(s) from {manifest_path}", file=out)
    for residual in residuals:
        print(f"residual: {residual}", file=out)
    if any("lock replaced" in r or "lock changed" in r for r in residuals):
        return 6
    return 0


def main(argv=None, version_text=None, dest_dir=None, out=None, hooks_path=None,
         codex_hooks=None, codex_trust=None, codex_rules=None, agy_rules=None, codex_exec_rule=None,
         agy_skills_json=None, codex_skills=None, agent_dir=None, schtasks=None, pair_run=None,
         router_live=None, restart_router=None, launchctl=None, relay_ps=None, relay_kill=None, authorized_keys=None,
         openssh_run=None, sac_blocked=None, enroll_host=None, host_present_probe=None, daemon_ps=None,
         converge=None) -> int:
    """`enroll_host` ((host, engine_root) -> rc) replaces the per-host runtime enrolment `--enroll-device` runs, which an
    overridden `hooks_path` otherwise skips; `host_present_probe` (host -> bool) replaces the PATH probe `--enroll-device --check` reads.
    `sac_blocked` (() -> bool) replaces the Smart App Control probe that gates the agy allow rule.
    `openssh_run` (argv -> CompletedProcess) replaces the PowerShell run behind the Windows OpenSSH receive-side
    check, which an overridden `hooks_path` otherwise skips. `authorized_keys` overrides the local file whose stale forced-command interpreters --install rewrites;
    an overridden `hooks_path` otherwise skips it. `launchctl` (argv tail -> CompletedProcess), `relay_ps` (() -> ps text) and `relay_kill` (pid -> None)
    replace the real launchctl, `ps` and SIGTERM, which an overridden `hooks_path` otherwise skips.
    `router_live(dest) -> bool` and `restart_router(dest, say) -> dict` replace the installed autolink's
    router check and restart; `converge(dest, code_since, say) -> dict` replaces `converge_installed_supervisors`.
    Without an injected restart or converge, an overridden `hooks_path` or `dest_dir`, or a machine-mutation refusal, skips the
    router start and the supervisor convergence. `hooks_path` overrides agy's file. Codex's file defaults to codex_hooks_path(), or to a sibling
    `codex-hooks.json` when only `hooks_path` is overridden; trust runs against the real Codex only for
    the default path, unless `codex_trust` (a callable taking the hooks path) is injected. The peer
    doctrine files follow the same rule: real home files by default, siblings `codex-AGENTS.md` and
    `agy-GEMINI.md` of `hooks_path` when it is overridden, or the explicit `codex_rules`/`agy_rules`.
    The login agent lives in the OS agent directory by default, a `login-agent` sibling of `hooks_path`
    when that is overridden, or `agent_dir`; `schtasks` (argv tail -> CompletedProcess) replaces the real
    Task Scheduler, which an overridden `hooks_path` otherwise skips."""
    out = out or sys.stdout
    os.environ.setdefault("COORDINATOR_SETTINGS_HOME", str(settings_home()))
    if agent_dir is None and hooks_path is not None:
        agent_dir = Path(hooks_path).with_name("login-agent")
    if schtasks is None and hooks_path is not None:
        schtasks = lambda *a: None
    if hooks_path is not None:
        daemon_ps = daemon_ps or (lambda: "")
        launchctl = launchctl or (lambda *a: None)
        relay_ps = relay_ps or (lambda: "")
    codex_default = codex_hooks is None and hooks_path is None
    codex_hp = Path(codex_hooks) if codex_hooks else (
        codex_hooks_path() if hooks_path is None else Path(hooks_path).with_name("codex-hooks.json")
    )
    if codex_rules:
        codex_rp = Path(codex_rules)
    elif hooks_path is not None:
        codex_rp = Path(hooks_path).with_name("codex-AGENTS.md")
    else:
        codex_rp = None
    if codex_exec_rule:
        codex_xp = Path(codex_exec_rule)
    else:
        codex_xp = codex_exec_rule_path() if hooks_path is None else Path(hooks_path).with_name("codex-unimatrix.rules")
    if agy_rules:
        agy_rp = Path(agy_rules)
    else:
        agy_rp = agy_rules_path() if hooks_path is None else Path(hooks_path).with_name("agy-GEMINI.md")
    agy_status = agy_settings_path() if hooks_path is None else Path(hooks_path).with_name("agy-settings.json")
    grok_status = grok_config_path() if hooks_path is None else Path(hooks_path).with_name("grok-config.toml")
    grok_rp = grok_rules_path() if hooks_path is None else Path(hooks_path).with_name("grok-peer-doctrine.md")
    grok_hp = grok_hooks_path() if hooks_path is None else Path(hooks_path).with_name("grok-hooks.json")
    grok_sd = grok_skills_path() if hooks_path is None else Path(hooks_path).with_name("grok-skills")
    doctrine_ctx = _doctrine_slot_context(hooks_path)
    if codex_trust is None and codex_default:
        codex_trust = lambda hp: trust_codex_hook(hp, dest_dir=dest_dir)
    agy_sj = Path(agy_skills_json) if agy_skills_json else (
        agy_hooks_path().with_name("skills.json") if hooks_path is None else Path(hooks_path).with_name("agy-skills.json")
    )
    agy_pj = agy_plugins_path() if hooks_path is None else Path(hooks_path).with_name("agy-plugins.json")
    agy_sc = agy_sidecars_dir() if hooks_path is None else Path(hooks_path).with_name("agy-sidecars")
    agy_cfg = agy_config_path() if hooks_path is None else Path(hooks_path).with_name("agy-config.json")
    codex_sd = Path(codex_skills) if codex_skills else (
        Path.home() / ".agents" / "skills" if hooks_path is None else Path(hooks_path).with_name("codex-agents-skills")
    )
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], epilog=INSTALL_ROUTES_EPILOG,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--install", action="store_true", help="copy the vendored scripts into the settings home")
    ap.add_argument("--reproject", action="store_true", help="re-render only the Codex skills and the two managed doctrine "
                    "blocks from --plugin-root (needs --hosts codex): no script install, reap, authorized_keys change or "
                    "router restart; records a preimage manifest under <settings home>/unimatrix/reproject-manifests; "
                    "--check lists the writes")
    ap.add_argument("--undo", metavar="MANIFEST", help="restore the preimages a --reproject manifest recorded, byte for byte")
    ap.add_argument("--enroll-runtime", action="store_true", help="explicitly consent to strict Codex enrollment/update "
                    "(--hosts selects codex, agy or grok)")
    ap.add_argument("--enroll-device", action="store_true", help="enroll this device in Unimatrix: the --install relay, "
                    "router code and login agent (--autolink implied), no agent app and no Claude gate; admission to the "
                    "membership stays unimatrix-pair.py request/approve")
    ap.add_argument("--skip-hosts", metavar="A,B", help="with --enroll-device: hosts to leave out; replaces the recorded skips "
                    "(none given keeps them; `--skip-hosts ''` clears them; --enroll-runtime of a host clears its skip)")
    ap.add_argument("--check", action="store_true", help="read-only drift report with --enroll-runtime, --enroll-device or --reproject; with --install, the Vibe/Muse receiver refusals and one STALE line per installed copy that differs from the source")
    ap.add_argument("--uninstall", action="store_true", help="remove everything --install seeded for Codex and agy")
    ap.add_argument("--refresh-hooks", action="store_true", help="re-render an already-installed Grok hook to the current emitter output "
                    "(session-start and adoption trigger; creates nothing, no script copy, no Claude gate)")
    ap.add_argument("--force", action="store_true", help="warn instead of refusing outside the verified range")
    ap.add_argument("--hosts", help="comma list of registered hosts, including muse (grok installs a status line, the peer doctrine rules file and a PreToolUse host-guard hook); "
                    "--install seeds only the relay and no host unless named here (--uninstall and --refresh-hooks default to all hosts). "
                    "Naming no claude skips the Claude range gate when `claude` is not on PATH")
    ap.add_argument("--autolink", action="store_true", help="with --install: register the login autolink (Windows Run key, "
                    "macOS launch agent); default off")
    ap.add_argument("--openssh-receive", action="store_true", help="Windows: install and start OpenSSH Server, set it "
                    "Automatic, open firewall TCP 22 and ACL administrators_authorized_keys to Administrators+SYSTEM "
                    "(needs an elevated shell; driven through MSI pwsh or Windows PowerShell 5.1, never the MSIX alias)")
    ap.add_argument("--pair", metavar="ALIAS", help="mint or read the pair key for a far box and print its "
                    "authorized_keys line and ssh config block")
    ap.add_argument("--file-key", action="store_true", help="mint (or read) this box's file-transfer key, "
                    "separate from the relay key, and print its public line and fingerprint for the membership signer")
    ap.add_argument("--control-key", metavar="BOX", help="mint or read the control key for a far box "
                    "(~/.ssh/unimatrix_control_<BOX>) and print its authorized_keys line and the "
                    f"{CONTROL_ALIAS_PREFIX}<BOX> ssh config block; the line is a full-admin key pinned by from=")
    ap.add_argument("--from-cidr", metavar="CIDR", action="append", help="with --control-key, --pair or --file-key --pair: a from= address range "
                    "for the far box to admit (repeatable); default this box's verified membership from_cidrs")
    ap.add_argument("--unencrypted-key", action="store_true", help="accepted for compatibility and ignored: every mint "
                    "(--pair, --file-key, --control-key) is now unencrypted by default")
    ap.add_argument("--remint", action="store_true", help="with --pair, --file-key or --control-key: replace the existing "
                    "private key and its .pub with a newly minted unencrypted pair")
    ap.add_argument("--plugin-root", metavar="DIR", help="seed Codex and agy doctrine and skills from this plugin "
                    "root (doctrine in DIR.parent or DIR, skills in DIR/skills) instead of this script's own location")
    ap.add_argument("--out", metavar="DIR", help="write the agy plugin tree (translated plugin source) into DIR; "
                    f"default under --install: <settings home>/unimatrix/{AGY_PLUGIN_TREE_DIR}")
    ap.add_argument("--bounce", action="store_true", help="macOS: drain the live roster, SIGTERM every settings-home "
                    "process at nice != 0 (example-retrieval-repo serve lineage excluded), then boot the autolink launchd agent out "
                    "and in so the messaging set relaunches at nice 0; no sudo")
    args = ap.parse_args(argv)
    if args.undo is not None:
        if args.reproject or args.install or args.check or args.uninstall or args.refresh_hooks \
                or args.enroll_runtime or args.enroll_device:
            ap.error("--undo cannot combine with --reproject, --install, --check, --uninstall, --refresh-hooks, "
                     "--enroll-runtime or --enroll-device")
        return undo_reproject(Path(args.undo), out)
    if args.reproject:
        if args.install or args.enroll_runtime or args.enroll_device or args.uninstall or args.refresh_hooks:
            ap.error("--reproject cannot combine with --install, --enroll-runtime, --enroll-device, --uninstall or --refresh-hooks")
        if not args.plugin_root or not args.hosts:
            print("REFUSE: --reproject requires --plugin-root DIR and --hosts codex", file=out)
            return 2
        named = [h.strip() for h in args.hosts.split(",") if h.strip()]
        other = [h for h in dict.fromkeys(named) if h != "codex"]
        if other or not named:
            for host in other or ["(none)"]:
                print(f"REFUSE: --reproject supports codex only; {host} needs shared steps (use --install)", file=out)
            return 2
        return reproject_codex(Path(args.plugin_root), args.check, out,
                               skills_dir=codex_sd, rules_path=codex_rp,
                               manifest_root=Path(dest_dir) / REPROJECT_MANIFEST_DIRNAME if dest_dir else None)
    if args.enroll_device:
        if args.hosts is not None or args.uninstall or args.enroll_runtime or args.refresh_hooks:
            print("REFUSE: --enroll-device names no host and combines with none of --hosts, --uninstall, "
                  "--enroll-runtime, --refresh-hooks", file=out)
            return 2
        if _unimatrix_off():
            print("SKIP: Unimatrix is switched off (DISABLED marker present); device not enrolled", file=out)
            return 0
        if os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION") == "1":
            print("SKIP: COORDINATOR_DISABLE_MACHINE_MUTATION=1; device not enrolled", file=out)
            return 0
        device_dest = Path(dest_dir) if dest_dir else settings_home() / "unimatrix"
        known_hosts = _registered_foreign_hosts()
        skip_arg = None if args.skip_hosts is None else [h.strip() for h in args.skip_hosts.split(",") if h.strip()]
        if skip_arg and any(h not in known_hosts for h in skip_arg):
            print(f"REFUSE: --skip-hosts takes {','.join(known_hosts)}; got {args.skip_hosts!r}", file=out)
            return 2
        if args.check:
            return _enroll_device_check(out, device_dest, agent_dir, skip_arg, host_present_probe)
        args.install = args.autolink = True
        version_text = None
    elif args.skip_hosts is not None:
        print("REFUSE: --skip-hosts applies to --enroll-device", file=out)
        return 2
    if args.enroll_runtime:
        root, provenance = resolve_engine_root()
        target_hosts = ["codex"] if args.hosts is None else [h.strip() for h in args.hosts.split(",") if h.strip()]
        enroll = _runtime_enrollers()
        if not target_hosts or any(host not in enroll for host in target_hosts):
            print(f"Runtime enrollment: unsupported host selection {args.hosts!r} (expected {', '.join(enroll)})", file=out)
            return 2
        if not root:
            print(f"Runtime enrollment: engine unresolved ({provenance}); expected the published engine root "
                  f"named by repos.agent_klabauter", file=out)
            return 7
        if args.check and not _pin_file_present():
            print(f"Runtime enrollment: {PYTHON_PIN_KEY} pin unread; cannot compare hook commands against the "
                  f"recorded interpreter (expected published engine root {root}); set it with "
                  f"`machine-local set {PYTHON_PIN_KEY} <python>` or run the installer once", file=out)
            return 7
        _put_engine_on_path(root)
        rc = 0
        for host in dict.fromkeys(target_hosts):
            result = enroll[host](root, consent=True, check=args.check, dest_dir=dest_dir, out=out,
                                  plugin_root=args.plugin_root)
            if not result and not args.check:
                _clear_skipped_host(Path(dest_dir) if dest_dir else settings_home() / "unimatrix", host)
            rc = rc or result
        return rc
    skills_root = resolve_skills_root(args.plugin_root)[0] or SKILLS_ROOT
    if args.openssh_receive:
        if sys.platform != "win32":
            print("openssh receive side: Windows only; nothing to do", file=out)
            return 0
        return openssh_receive_report(out, openssh_run or subprocess.run, apply=True)
    if args.bounce:
        try:
            names = [n for n, _ in _sibling("unimatrix-roster.py").live_sessions()]
        except Exception as exc:  # the bounce still runs; the report must not read as an empty roster
            names = []
            print(f"WARN: live roster unreadable ({type(exc).__name__}); bounce proceeds with an empty roster", file=out)
        try:
            report = bounce_messaging(names, ps=relay_ps, kill=relay_kill, term=relay_kill,
                                      launchctl=launchctl, agent_dir=agent_dir)
        except BounceRefusal as exc:
            print(f"REFUSE: {exc}", file=out)
            return 6
        print(f"bounce {report['agent']}: roster {len(report['roster'])} session(s), drained "
              f"{len(report['drained'])}, killed {len(report['killed'])}, targets {report['targets']}", file=out)
        return 0 if report["agent"] == "bounced" else 6
    if args.file_key:
        try:
            priv, pub_line, fp = file_key(run=pair_run or subprocess.run, remint=args.remint,
                                          on_mint=lambda: print("minted an unencrypted private key", file=out))
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            print(f"REFUSE: {exc}", file=out)
            return 6
        print(f"file key: {priv}\nfingerprint: {fp}\n"
              f"file_pub (give to the membership signer; verify the fingerprint there): {pub_line}", file=out)
        if args.pair is not None:
            try:
                file_peer = _sibling("unimatrix-peer-contract.py").local_box()
                status, line = install_over_link(args.pair, pub_line.split()[1], run=pair_run or subprocess.run,
                                                 from_cidrs=args.from_cidr, file_peer=file_peer)
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                print(f"REFUSE: {exc}", file=out)
                return 6
            if status == "no-link":
                print(f"no authorized link to {args.pair}: paste the file-key line (peer {file_peer}) on the far "
                      f"box after probing its interpreter and relay directory", file=out)
            elif status in ("failed", "admin"):
                print(f"file-key line not installed on {args.pair} ({status}); paste on the far box:\n{line}", file=out)
            else:
                print(f"file-key authorized_keys line {'already present' if status == 'present' else 'added'} on "
                      f"{args.pair}; line:\n{line}", file=out)
        return 0
    if args.control_key is not None:
        try:
            cidrs = control_from_cidrs(args.from_cidr)
            priv, body = control_key(args.control_key, run=pair_run or subprocess.run, remint=args.remint)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            print(f"REFUSE: {exc}", file=out)
            return 6
        print(f"control key for {args.control_key}: {priv}", file=out)
        print("ssh config block for this box (add to ~/.ssh/config):", file=out)
        print(render_ssh_config_block(args.control_key, priv, host_alias=f"{CONTROL_ALIAS_PREFIX}{args.control_key}",
                                      peer_options=peer_ssh_options(args.control_key, run=pair_run or subprocess.run)),
              file=out)
        status, line = install_over_link(args.control_key, body, run=pair_run or subprocess.run, control=True,
                                         from_cidrs=cidrs)
        if status == "no-link":
            print(f"no authorized link to {args.control_key}: paste this line on the far box. The far invocation "
                  f"record is absent, so launch sends the bare form until `unimatrix-install.py --control-key "
                  f"{args.control_key}` is re-run over a link:\n{control_authorized_keys_line(body, cidrs)}", file=out)
        elif status == "failed":
            print(f"install over the link to {args.control_key} failed: paste this line on the far box:\n{line}", file=out)
        elif status == "admin":
            print(f"{args.control_key} is a Windows administrator account: nothing written. Append this line to "
                  f"%ProgramData%\\ssh\\administrators_authorized_keys on the far box:\n{line}", file=out)
        else:
            print(f"authorized_keys line {'already present' if status == 'present' else 'added'} on {args.control_key}; "
                  f"line:\n{line}", file=out)
        return 0
    if args.pair is not None:
        try:
            priv, body = pair_key(args.pair, run=pair_run or subprocess.run, remint=args.remint,
                                  on_mint=lambda: print("minted an unencrypted private key", file=out))
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            print(f"REFUSE: {exc}", file=out)
            return 6
        print(f"pair key for {args.pair}: {priv}", file=out)
        if _sibling("unimatrix-membership.py").load_pin(_sibling("unimatrix-roster.py").settings_home()) is not None:
            print(f"signer pin present: no ssh config or authorized_keys edit. On this box run "
                  f"`python {_sibling('unimatrix-roster.py').settings_home() / 'unimatrix' / 'unimatrix-pair.py'} "
                  f"request --box {args.pair}` and give the JSON to the operator, who runs `unimatrix-pair.py "
                  f"approve <request-file>` (the approval is the only 1Password prompt).", file=out)
            return 0
        print("no signer pin (pre-membership): ssh config block for this box (add to ~/.ssh/config):", file=out)
        print(render_ssh_config_block(args.pair, priv), file=out)
        print(f"authorized_keys line for the far box (interpreter and path are placeholders: {FAR_INTERPRETER} "
              f"and {FAR_DEST_DIR}; replace with the far box's absolute ones):", file=out)
        try:
            preview_pin = control_from_cidrs(args.from_cidr)
        except (ValueError, OSError):
            if args.from_cidr:
                print(f"REFUSE: bad --from-cidr {args.from_cidr}", file=out)
                return 6
            preview_pin = None
        print(authorized_keys_line(FAR_DEST_DIR, FAR_INTERPRETER, body, plat="linux",
                                  from_cidrs=preview_pin), file=out)
        status, line = install_over_link(args.pair, body, run=pair_run or subprocess.run, from_cidrs=args.from_cidr)
        if status == "no-link":
            print(f"no authorized link to {args.pair}: paste the line above on the far box", file=out)
        elif status == "failed":
            print(f"install over the link to {args.pair} failed: paste this line on the far box:\n{line}", file=out)
        elif status == "admin":
            print(f"{args.pair} is a Windows administrator account: nothing written. Append this line to "
                  f"%ProgramData%\\ssh\\administrators_authorized_keys on the far box:\n{line}", file=out)
        else:
            print(f"authorized_keys line {'already present' if status == 'present' else 'added'} on {args.pair}; "
                  f"line:\n{line}", file=out)
        return 0
    hosts = None
    if args.hosts is not None:
        hosts = [h.strip() for h in args.hosts.split(",") if h.strip()]
        try:
            known = _load_host_registry().ids()
        except HostRegistryUnavailable as exc:
            print(f"REFUSE: --hosts cannot be checked: {exc}", file=out)
            return 2
        bad = [h for h in hosts if h not in known]
        if bad or not hosts:
            print(f"REFUSE: --hosts takes {','.join(known)}; got {args.hosts!r}", file=out)
            return 2
    want_codex = hosts is None or "codex" in hosts
    want_agy = hosts is None or "agy" in hosts
    want_grok = hosts is None or "grok" in hosts

    if args.refresh_hooks:
        if not want_grok:
            return 0
        try:
            res = refresh_grok_hook(grok_hp, Path(dest_dir) if dest_dir else settings_home() / "unimatrix",
                                    resolve_engine_root()[0])
        except (ValueError, OSError) as exc:
            print(f"REFUSE: {exc}; grok hook not refreshed", file=out)
            return 4
        print(f"grok hook {res} in {grok_hp}", file=out)
        return 0

    if args.uninstall:
        hp = Path(hooks_path) if hooks_path else agy_hooks_path()
        steps = []
        if hosts is None or "mistral" in hosts:
            steps.append(("Vibe receive plugin", vibe_plugin_root(), lambda: seed_vibe_receive_plugin(None, uninstall=True)))
        if hosts is None or "muse" in hosts:
            muse_path = Path(hooks_path).with_name("muse-settings.json") if hooks_path else muse_settings_path()
            muse_dest = Path(dest_dir) if dest_dir else settings_home() / "unimatrix"
            steps.append(("Muse receive hooks", muse_path, lambda: seed_muse_hooks(muse_path, muse_dest, uninstall=True)))
        skill_dirs = doctrine_ctx.get("skills") or _host_skill_dirs()
        for skills_host in (MISTRAL_HOST, MUSE_HOST):
            if hosts is None or skills_host in hosts:
                steps.append((f"{skills_host} skills", skill_dirs[skills_host],
                              lambda d=skill_dirs[skills_host]: ",".join(_seed().unseed_codex_skills(d)) or "absent"))
        if (hosts is None or MUSE_HOST in hosts) and hooks_path is None:
            def _unseed_muse_engine_surfaces() -> str:
                root = resolve_engine_root()[0]
                changed = _engine_install_module(root, "host_install_muse").uninstall() if root else ()
                return "removed" if changed else "absent"
            steps.append(("Muse registry, status row and workflow hooks", muse_settings_path(), _unseed_muse_engine_surfaces))
        for slot_host, slot_wanted in ((MISTRAL_HOST, hosts is None or MISTRAL_HOST in hosts),
                                       (MUSE_HOST, hosts is None or MUSE_HOST in hosts), (GROK_HOST, want_grok)):
            if slot_wanted:
                steps.append((f"{slot_host} coordinator doctrine", doctrine_ctx["paths"].get(slot_host) or slot_host,
                              lambda h=slot_host: _remove_doctrine_slot(h, doctrine_ctx)))
        if want_grok:
            steps.append(("grok status line", grok_status, lambda: seed_host_status_line(grok_status, "grok", uninstall=True)))
            steps.append(("grok peer doctrine", grok_rp, lambda: unseed_peer_doctrine(grok_rp)))
            steps.append(("grok hook", grok_hp, lambda: unseed_grok_hook(grok_hp)))
            steps.append(("grok skills", grok_sd, lambda: ",".join(_seed().unseed_codex_skills(grok_sd)) or "absent"))
        if want_agy:
            steps.append(("agy allow rule", agy_status, lambda: seed_agy_allow_rule(agy_status, uninstall=True)))
            steps.append(("agy status line", agy_status, lambda: seed_host_status_line(agy_status, "agy", uninstall=True)))
            steps.append(("agy hook", hp, lambda: unseed_agy_hook(hp)))
            steps.append(("agy plugin", agy_pj, lambda: unseed_agy_plugin(
                agy_pj, (Path(dest_dir) if dest_dir else settings_home() / "unimatrix") / AGY_PLUGIN_TREE_DIR)))
            steps.append(("agy plugin tree", agy_pj.parent, lambda: uninstall_agy_plugin_tree(agy_pj.parent)))
            steps.append(("agy sidecar", agy_sc, lambda: unseed_agy_sidecar(agy_sc)))
            steps.append(("agy sidecar enable key", agy_cfg, lambda: unseed_agy_sidecar_enabled(agy_cfg)))
            steps.append(("agy skills", agy_sj, lambda: _seed().unseed_agy_skills(agy_sj, skills_root)))
            steps.append(("agy coordinator doctrine", agy_rp, lambda: _seed().unseed_block(
                agy_rp, _seed().DOCTRINE_BEGIN, _seed().DOCTRINE_END)))
            steps.append(("agy peer doctrine", agy_rp, lambda: unseed_peer_doctrine(agy_rp)))
        if want_codex:
            steps.append(("codex status footer", codex_hp.with_name("config.toml"), lambda: seed_codex_status_line(codex_hp.with_name("config.toml"), uninstall=True)))
            steps.append(("codex terminal title", codex_hp.with_name("config.toml"), lambda: seed_codex_terminal_title(codex_hp.with_name("config.toml"), uninstall=True)))
            steps.append(("codex hook", codex_hp, lambda: unseed_codex_hook(codex_hp, dest_dir)))
            steps.append(("codex hook server", codex_hp.with_name("config.toml"), lambda: seed_codex_hook_mcp(codex_hp.with_name("config.toml"), uninstall=True)))
            steps.append(("codex skills", codex_sd, lambda: ",".join(_seed().unseed_codex_skills(codex_sd)) or "absent"))
            rules_paths = [codex_rp]
            if codex_rp is None:
                home = codex_hooks_path().parent
                rules_paths = [p for p in (home / "AGENTS.md", home / "AGENTS.override.md") if p.is_file()]
            for rules in rules_paths:
                steps.append(("codex coordinator doctrine", rules, lambda p=rules: _seed().unseed_block(
                    p, _seed().DOCTRINE_BEGIN, _seed().DOCTRINE_END)))
                steps.append(("codex peer doctrine", rules, lambda p=rules: unseed_peer_doctrine(p)))
            steps.append(("codex send rule", codex_xp, lambda: unseed_file(codex_xp)))
        if hosts is None:
            def _uninstall_login_agent() -> str:
                booted = remove_login_agent(launchctl, None, agent_dir)
                swept = unregister_login_agent(agent_dir, schtasks)
                if booted.startswith("cannot-reverse-safely"):
                    return booted
                return "removed" if "removed" in (booted, swept) else "absent"
            steps.append(("login agent", agent_dir or login_agent_dir() or LOGIN_TASK_NAME, _uninstall_login_agent))
            steps.append(("orphaned daemons", "ps", lambda: _orphan_daemon_state(daemon_ps, relay_kill)))
        for label, where, fn in steps:
            try:
                res = fn()
            except (ValueError, OSError) as exc:
                print(f"REFUSE: {exc}", file=out)
                return 4
            print(f"{label} {res} in {where}", file=out)
        return 0

    for d in untraversable_path_dirs():
        print(f"WARN: PATH entry {d} is not traversable by this user, so tools in it (grok) read as absent; "
              f"remedy: sudo chmod 755 {d}", file=out)
    if version_text is None and not args.enroll_device:
        gate_skipped = hosts is not None and "claude" not in hosts
        if gate_skipped:
            print("NOTE: --hosts names no claude; Claude version-range gate skipped", file=out)
        else:
            try:
                version_text = probe_claude_version()
            except RuntimeError as exc:
                print(f"REFUSE: {exc}", file=out)
                return 2
    if version_text is not None:
        try:
            status, msg = check_version(version_text, args.force)
        except RuntimeError as exc:
            print(f"REFUSE: {exc}", file=out)
            return 2
        print(msg, file=out)
        if status == "refuse":
            return 1
    if want_agy and args.out and not args.install:
        if _write_agy_plugin_tree(args, out):
            return 0
        print("PARTIAL INSTALL: not installed: agy plugin tree", file=out)
        return 7
    if not args.install:
        return 0

    want = {h: h in hosts for h in _load_host_registry().foreign_ids()} if hosts is not None else {}
    want_codex, want_agy, want_grok = want.get("codex", False), want.get("agy", False), want.get("grok", False)
    if want_codex and codex_rp is None:
        codex_rp = codex_rules_path()
    # Every named host is staged; what needs its CLI (codex hook trust, agy plugin install) is recorded in
    # deferred-hosts.json for the login replay.
    absent = [h for h, wanted in want.items() if wanted and not host_present(h)]
    for h in absent:
        print(f"{h}: CLI not on PATH; staged, deferred until it appears", file=out)
    print(NATIVE_RC_NOTICE, file=out)
    alias_warning = pwsh_alias_remedy()
    if alias_warning:
        print(f"WARN: {alias_warning}", file=out)
    if sys.platform == "win32" and (hooks_path is None or openssh_run is not None):
        openssh_receive_report(out, openssh_run or subprocess.run)
    dest = Path(dest_dir) if dest_dir else settings_home() / "unimatrix"
    digest_before = router_closure_digest(dest)
    engine_root, provenance = resolve_engine_root()
    if not engine_root and record_running_engine(out):
        engine_root, provenance = resolve_engine_root()
    if not engine_root:
        print(f"REFUSE: engine root unresolved ({provenance}); the install source is the engine checkout's "
              f"coordinator/bin, never this script's own directory", file=out)
        return 7
    source_bin = Path(engine_root) / "coordinator" / "bin"
    if not source_bin.is_dir() and (Path(engine_root) / "bin").is_dir():
        source_bin = Path(engine_root) / "bin"
    muse_target = None
    if hosts and "muse" in hosts:
        muse_target = Path(hooks_path).with_name("muse-settings.json") if hooks_path else muse_settings_path()
    refusals = _receiver_refusals(dest, source_bin, engine_root, want.get("mistral"), muse_target)
    if refusals:
        print("\n".join(refusals), file=out)
        return 4
    try:
        stale_copies = installed_freshness(source_bin, dest, engine_root)
    except FileNotFoundError as exc:
        print(f"REFUSE: {exc}", file=out)
        return 3
    except PipeCapabilityRefused as exc:
        print(f"REFUSE: {exc}", file=out)
        return 5
    for path, reason in stale_copies:
        print(f"STALE: {path}: {reason}", file=out)
    if args.check:
        print("receivers: no refusal; nothing written (--check)", file=out)
        return 0
    supervisor_names = set()
    for root_name in SUPERVISOR_SCRIPTS:
        supervisor_names |= script_closure(source_bin, root_name)
    stamp = {"code_since": None}

    def note_copy(path) -> None:
        if stamp["code_since"] is None and Path(path).name in supervisor_names:
            stamp["code_since"] = time.time()

    try:
        copied = install_scripts(source_bin, dest, note_copy)
    except FileNotFoundError as exc:
        print(f"REFUSE: {exc}", file=out)
        return 3
    except PipeCapabilityRefused as exc:
        print(f"REFUSE: {exc}", file=out)
        return 5
    print(f"installed {len(copied)} scripts into {dest}", file=out)
    try:
        for path in upgrade_installer_copies(source_bin, dest):
            print(f"installer copy upgraded: {path}", file=out)
    except OSError as exc:
        print(f"WARN: installer copy not upgraded: {exc}", file=out)
    terminated, killed = reap_orphan_daemons(daemon_ps, relay_kill, relay_kill)
    if terminated:
        print(f"orphaned daemons stopped: {len(terminated)} pid {', '.join(map(str, terminated))}"
              + (f"; killed after drain: {', '.join(map(str, killed))}" if killed else ""), file=out)
    stale, mismatched, failed = reap_stale_relays(dest, relay_ps, relay_kill)
    if stale or mismatched or failed:
        print(f"relay sessions reaped: {len(stale)} orphaned, {len(mismatched)} on replaced code"
              + (f"; could not signal pid {', '.join(map(str, failed))}" if failed else ""), file=out)
    restart_failed = False
    if authorized_keys is None and hooks_path is None:
        authorized_keys = Path.home() / ".ssh" / "authorized_keys"
        if sys.platform == "win32":
            authorized_keys = _sibling("unimatrix-relay.py").effective_authorized_keys(authorized_keys)[0]
    if authorized_keys is not None:
        try:
            rewrote = rewrite_forced_interpreters(authorized_keys, forced_command_interpreter())
        except OSError as exc:
            rewrote = 0
            print(f"WARN: authorized_keys forced-command interpreters not rewritten: {exc}", file=out)
        if rewrote:
            print(f"authorized_keys: {rewrote} forced-command interpreter(s) rewritten to {forced_command_interpreter()}", file=out)
        try:
            repointed = rewrite_forced_relay_paths(authorized_keys, dest)
        except OSError as exc:
            repointed = 0
            print(f"WARN: authorized_keys forced-command relay paths not rewritten: {exc}", file=out)
        if repointed:
            print(f"authorized_keys: {repointed} forced-command relay path(s) rewritten to the installed copy in {dest}", file=out)
    router_live = router_live or router_is_live
    say = lambda s: print(s, file=out)
    live_refusal = None
    if restart_router is None or converge is None:
        live_refusal = (
            "an overridden hooks_path" if hooks_path is not None
            else "an overridden dest_dir" if dest_dir is not None
            else _machine_mutation_refusal(dest, "router and supervisor start"))
    router_was_live = router_live(dest)
    if router_was_live and (digest_before != router_closure_digest(dest) or router_runs_stale_code(dest)):
        try:
            res = (restart_router or restart_installed_router)(dest, say) or {}
            print(f"router restarted: {res.get('stopped')} old pid {res.get('old_pid')} new pid {res.get('new_pid')}", file=out)
        except Exception as exc:
            restart_failed = True
            print(f"REFUSE: router restart failed: {exc}; scripts are installed, run `unimatrix-autolink.py restart`", file=out)
    elif not router_was_live and (restart_router is not None or not live_refusal):
        try:
            res = (restart_router or restart_installed_router)(dest, say) or {}
            print(f"router started: new pid {res.get('new_pid')}", file=out)
        except Exception as exc:
            restart_failed = True
            print(f"REFUSE: router start failed: {exc}; scripts are installed, run `unimatrix-autolink.py restart`", file=out)
    if converge is not None or not live_refusal:
        try:
            report = (converge or converge_installed_supervisors)(dest, stamp["code_since"], say) or {}
            stopped = ", ".join(str(p) for p in report.get("stopped") or []) or "none"
            started = ", ".join(str(a) for a in report.get("started") or []) or "none"
            print(f"supervisors converged: stopped pid {stopped}; started {started}", file=out)
        except Exception as exc:
            print(f"WARN: supervisors not converged: {exc}; scripts are installed, run `unimatrix-autolink.py restart`", file=out)
    print(f"authorized_keys line for the far side (paste verbatim, fill <key-body>): "
          f"{authorized_keys_line(dest)}", file=out)
    print(f"authorized_keys line for the far side's file key (fill <key-body> and <box>, this box's name): "
          f"{authorized_keys_line(dest, file_peer='<box>', from_cidrs=[FROM_CIDRS_PLACEHOLDER])} "
          f"(or `--file-key --pair <ALIAS>` installs it over the link with the far platform's paths)", file=out)
    print(f"authorized_keys line for the far side's control key (full admin; fill <key-body> and {FROM_CIDRS_PLACEHOLDER}): "
          f"{control_authorized_keys_line('<key-body>', [FROM_CIDRS_PLACEHOLDER])}", file=out)
    hp = Path(hooks_path) if hooks_path else agy_hooks_path()
    if want.get("mistral"):
        try:
            res = seed_vibe_receive_plugin(dest, engine_root=engine_root)
            print(f"Vibe receive plugin {res} in {vibe_plugin_root()}", file=out)
        except (OSError, ValueError) as exc:
            print(f"REFUSE: {exc}; Vibe receive plugin not installed", file=out)
            return 4
    elif stale_copies:
        try:
            if any(path == str(_vibe_user_hooks_path()) for path, _ in stale_copies):
                print(f"Vibe user hooks {_vibe_stale_state(False)} in {_vibe_user_hooks_path()}", file=out)
            if (vibe_plugin_root() / "ai.mistral.vibe" / "hooks.toml").is_file():
                print(f"Vibe receive plugin {seed_vibe_receive_plugin(dest, engine_root=engine_root)} in {vibe_plugin_root()}", file=out)
        except (OSError, ValueError) as exc:
            print(f"WARN: installed Vibe hooks not upgraded: {exc}", file=out)
    if hosts and "muse" in hosts:
        muse_path = Path(hooks_path).with_name("muse-settings.json") if hooks_path else muse_settings_path()
        try:
            if not (source_bin / MUSE_DRAIN).is_file():
                raise ValueError(f"Muse drain hook missing from engine source: {MUSE_DRAIN}")
            print(f"Muse receive hooks {seed_muse_hooks(muse_path, dest)} in {muse_path}", file=out)
        except (ValueError, OSError) as exc:
            print(f"REFUSE: {exc}; Muse hooks not installed", file=out)
            return 4
    try:
        unupgraded = installed_freshness(source_bin, dest, engine_root) if stale_copies else []
    except (OSError, ValueError, PipeCapabilityRefused) as exc:
        unupgraded = [("installed copies", f"could not be re-checked after the upgrade: {exc}")]
    launcher_path = invoke_launcher_path()
    launcher_stale = [(p, r) for p, r in unupgraded if p == launcher_path]
    unupgraded = [(p, r) for p, r in unupgraded if p != launcher_path]
    for path, reason in launcher_stale:
        print(f"STALE: {path}: {reason}; replace with: {sys.executable} {Path(engine_root) / 'scripts' / 'setup.py'} --i-am-agent --warm on", file=out)
    for path, reason in unupgraded:
        print(f"REFUSE: {path}: {reason}; this installer cannot upgrade that copy, replace it from the engine source", file=out)
    if want_agy:
        try:
            res = seed_agy_hook(hp, dest, engine_root)
        except ValueError as exc:
            print(f"REFUSE: {exc}; agy hook not installed", file=out)
            return 4
        print(f"agy hook {res} in {hp}", file=out)
    if want_grok:
        try:
            linked = link_grok_local_bin()
        except OSError as exc:
            linked = f"not linked ({exc})"
        if linked in ("linked", "absent") or linked.startswith("not linked"):
            print(f"grok ~/.local/bin link {linked}", file=out)
    if want_grok:
        try:
            res = seed_grok_hook(grok_hp, dest, engine_root)
        except ValueError as exc:
            print(f"REFUSE: {exc}; grok hook not installed", file=out)
            return 4
        print(f"grok hook {res} in {grok_hp}", file=out)
    if want_codex:
        try:
            res = seed_codex_hook(codex_hp, dest, engine_root, _hook_interpreter())
        except ValueError as exc:
            print(f"REFUSE: {exc}; codex hook not installed", file=out)
            return 4
        print(f"codex hook {res} in {codex_hp}", file=out)
    rc = 0
    lifecycle_ready, lifecycle_note = external_session_capability(engine_root)
    if want_codex and not lifecycle_ready:
        print(f"session lifecycle DEGRADED: {lifecycle_note}; transport hooks remain installed", file=out)
        rc = 7
    verified = None
    if want_codex and "codex" not in absent and codex_trust is not None:
        ok, note = codex_trust(codex_hp)
        if ok:
            print(f"codex hook trust: {note}", file=out)
            verified = True
        else:
            print(f"governance verification FAILED: {note}", file=out)
            verified, rc = False, 5
    missing = []
    if want_codex:
        config = codex_hp.with_name("config.toml")
        for label, seed in (("codex hook server", lambda c: seed_codex_hook_mcp(c, dest, _hook_interpreter())),
                            ("codex status footer", seed_codex_status_line),
                            ("codex terminal title", seed_codex_terminal_title)):
            try:
                print(f"{label} {seed(config)} in {config}", file=out)
            except (OSError, ValueError) as exc:
                missing.append(label)
                print(f"WARN: {label} not installed: {exc}", file=out)
    for label, config in {"agy": agy_status, "grok": grok_status}.items():
        if not want.get(label):
            continue
        try:
            res = seed_host_status_line(config, label)
            print(f"{label} status line {res} in {config}", file=out)
        except (OSError, ValueError) as exc:
            missing.append(f"{label} status line")
            print(f"WARN: {label} status line not installed: {exc}", file=out)
    if want_agy:
        try:
            agy_rules = agy_absolute_allow_rules(dest, (sac_blocked or launcher_sac_blocked)())
            print(f"agy allow rule {seed_agy_allow_rule(agy_status, rules=agy_rules)} in {agy_status}", file=out)
            print(f"agy allow rule granted: {agy_rules[0]}", file=out)
        except (OSError, ValueError) as exc:
            missing.append("agy allow rule")
            print(f"WARN: agy allow rule not installed: {exc}", file=out)
        _seed_agy_config(hp.with_name("config.json"), out)
        if not _write_agy_plugin_tree(args, out, dest):
            missing.append("agy plugin tree")
        else:
            tree = Path(args.out) if args.out else dest / AGY_PLUGIN_TREE_DIR
            if tree.is_dir():
                try:
                    reg = register_agy_plugin(tree, agy_pj, out, engine_root=engine_root)
                    if not reg.ok:
                        missing.append("agy plugin registration")
                except (OSError, ValueError, RuntimeError) as exc:
                    missing.append("agy plugin registration")
                    if is_engine_failure(exc):
                        print(
                            f"WARN: agy plugin not registered: {_engine_failure_line(exc, 'The Agy plugin was not registered.')}",
                            file=out,
                        )
                    else:
                        print(f"WARN: agy plugin not registered: {exc}", file=out)
        try:
            print(f"agy sidecar {seed_agy_sidecar(agy_sc, dest)} in {agy_sc}", file=out)
        except (OSError, ValueError) as exc:
            missing.append("agy sidecar")
            print(f"WARN: agy sidecar not installed: {exc}", file=out)
        try:
            print(f"agy sidecar enable key {seed_agy_sidecar_enabled(agy_cfg)} in {agy_cfg}", file=out)
        except (OSError, ValueError) as exc:
            missing.append("agy sidecar enable key")
            print(f"WARN: agy sidecar not enabled: {exc}", file=out)
    rule_files = {"codex": codex_rp, "agy": agy_rp, "grok": grok_rp}
    try:
        template = _peer_doctrine_template(args.plugin_root, optional=True)
        blocks = {h: render_peer_doctrine(dest, template, skills_root, host=h) for h in rule_files}
    except (OSError, ValueError) as exc:
        blocks = None
        print(f"WARN: peer doctrine not installed: {exc}", file=out)
    for label, rp in rule_files.items():
        if not want.get(label):
            continue
        try:
            if blocks is None:
                raise OSError("peer doctrine template unreadable")
            print(f"{label} peer doctrine {seed_peer_doctrine(rp, blocks[label])} in {rp}", file=out)
        except (OSError, ValueError) as exc:
            missing.append(f"{label} peer doctrine")
            if blocks is not None:
                print(f"WARN: {label} peer doctrine not installed: {exc}", file=out)
    if want_codex:
        try:
            print(f"codex send rule {seed_file(codex_xp, render_codex_exec_rule(dest))} in {codex_xp}", file=out)
        except (OSError, ValueError) as exc:
            missing.append("codex send rule")
            print(f"WARN: codex send rule not installed: {exc}", file=out)
    missing += _seed_standing_doctrine(out, want_codex, want_agy, codex_rp, agy_rp, codex_sd, agy_sj,
                                       args.plugin_root, None, want_grok, grok_sd,
                                       bool(hosts and "mistral" in hosts), bool(hosts and "muse" in hosts), doctrine_ctx)
    if missing:
        print(f"PARTIAL INSTALL: not installed: {', '.join(missing)}", file=out)
        rc = rc or 7
    arrived = [h for h, done in {"codex": want_codex and "codex" not in absent and verified,
                                 "grok": want_grok and "grok" not in absent}.items() if done]
    try:
        record_deferred_hosts(dest, absent, arrived)
    except OSError as exc:
        print(f"WARN: deferred-host marker not written: {exc}", file=out)
    pinned = record_python_pin(agent_dir)
    if pinned:
        print(f"unimatrix.python pinned: {pinned}", file=out)
    if args.autolink:
        try:
            state, where = register_login_agent(dest, agent_dir, schtasks, launchctl)
            print(f"login agent {state}: {where}" if state != "skipped" else f"WARN: login agent not registered: {where}", file=out)
            if args.enroll_device and ((state == "skipped" and not _unimatrix_off() and not where.startswith(_NO_LOGIN_AGENT)) or "reload FAILED" in state):
                rc = rc or 7
            elif args.enroll_device and state in ("created", "updated") and sys.platform != "win32":
                print("login agent takes effect at next login", file=out)
        except OSError as exc:
            print(f"WARN: login agent not registered: {exc}", file=out)
            if args.enroll_device:
                rc = rc or 7
    try:
        for label in remove_legacy_login_agents(agent_dir, launchctl):
            print(f"legacy login agent removed: {label}", file=out)
    except Exception as exc:
        print(f"WARN: legacy login agent not removed: {exc}", file=out)
    if engine_root:
        print(f"governance engine root: {engine_root} ({provenance})", file=out)
        if verified and lifecycle_ready:
            print("hook wiring/trust verified: Codex SessionStart, SubagentStart, SessionEnd and PreToolUse handlers discovered, "
                  "enabled and trusted", file=out)
        elif verified and want_codex:
            print("transport hook wiring/trust verified; session lifecycle capability UNVERIFIED", file=out)
        elif want_codex:
            print("hook wiring/trust UNVERIFIED: Codex handler trust was not confirmed", file=out)
        print("governance enforcement UNVERIFIED until the C6 live matrix", file=out)
    else:
        print(f"governance DEGRADED: engine root unresolved ({provenance}); guards answer the neutral "
              "fallback (ask on agy, {} on Codex), never allow", file=out)
    print("governance scope: Codex local-tool PreToolUse (shell, projected edits, MCP, spawn briefs; native coverage limits apply); agy run_command and edit tools", file=out)
    if args.enroll_device:
        print(f"device enrolment {'complete' if not (restart_failed or rc) else 'INCOMPLETE'}: relay, router code and login agent; "
              "membership admission stays unimatrix-pair.py request/approve", file=out)
    if args.enroll_device and not restart_failed and not rc:
        if skip_arg is not None:
            write_skipped_hosts(dest, skip_arg)
        if hooks_path is not None and enroll_host is None:
            print("host enrolment: not run (settings paths overridden)", file=out)
        else:
            rc = _enroll_hosts(out, engine_root, dest, args.plugin_root, set(read_skipped_hosts(dest)), enroll_host)
            if not rc and not unupgraded:
                try:
                    from coordinator_core.bash_guards._heavy_admission_seed import setup_report

                    note = setup_report()
                except Exception as exc:
                    note = f"[ADVISORY] heavy_admission seed unavailable ({type(exc).__name__})"
                if note:
                    print(note, file=out)
    return ROUTER_RESTART_REFUSED_RC if restart_failed else ((rc or 4) if unupgraded else rc)


def grok_plugin_exposes_skills(grok_dir, plugin_root) -> bool:
    """True when Grok's registry lists the plugin at `plugin_root` and its installed copy carries per-skill dirs."""
    try:
        from coordinator_core.install import host_install_grok as hig
        name = hig._manifest_name(Path(plugin_root))
        repos = hig._read_registry(Path(grok_dir)) or {}
    except (ImportError, OSError, ValueError, TypeError):
        return False
    return bool(name) and any(
        isinstance(entry, dict) and entry.get("path") and name in (entry.get("plugins") or {}) and any((Path(str(entry.get("path"))) / "skills").glob("*/SKILL.md"))
        for entry in repos.values())


def _seed_standing_doctrine(out, want_codex, want_agy, codex_rp, agy_rp, codex_sd, agy_sj,
                            plugin_root=None, skills_root=None, want_grok=False, grok_sd=None,
                            want_mistral=False, want_muse=False, doctrine_ctx=None) -> list:
    """Seed wanted doctrine and skills, returning every incomplete required surface.

    The doctrine goes through the shared slot module for every wanted host (codex, agy, mistral, muse, grok).
    Returns required doctrine or skill surfaces left incomplete.
    """
    seed = _seed()
    missing = []
    skills_detail = ""
    if skills_root is None:
        skills_root, skills_detail = resolve_skills_root(plugin_root)
    root, rung, detail = resolve_doctrine(plugin_root)
    ctx = doctrine_ctx or _doctrine_slot_context(None)
    doctrine_hosts = [h for h, wanted in ((CODEX_HOST, want_codex), (AGY_HOST, want_agy), (MISTRAL_HOST, want_mistral),
                                          (MUSE_HOST, want_muse), (GROK_HOST, want_grok)) if wanted]
    explicit = {h: Path(rp) for h, rp in ((CODEX_HOST, codex_rp), (AGY_HOST, agy_rp)) if rp is not None}
    results, failure = {}, None
    if doctrine_hosts:
        try:
            if root is None:
                raise OSError(f"global-doctrine/ not found: {detail}")
            slots = _doctrine_slots()
            slots.refresh_live_copy(root / "global-doctrine", ctx["settings_home"])
            results = {r.host: r for r in slots.apply_slots(doctrine_hosts, ctx["settings_home"], home=ctx["home"],
                                                            env=ctx["env"], paths={**ctx["paths"], **explicit})}
        except (OSError, ValueError) as exc:
            failure = exc
    for label in doctrine_hosts:
        res = results.get(label)
        if failure is not None or res is None or res.status in ("refused", "error", "half-marker", "no-live-copy"):
            missing.append(f"{label} coordinator doctrine")
            why = failure if failure is not None else (f"{res.status}: {res.note}" if res else "no result")
            print(f"WARN: {label} coordinator doctrine not installed: {why}", file=out)
            continue
        print(f"{label} coordinator doctrine {res.status} in {res.path} (doctrine from {rung}: {detail})"
              + (f"; {res.note}" if res.note else ""), file=out)
        if label in (CODEX_HOST, AGY_HOST):
            lines, size = seed.unmanaged_extent(res.path, (seed.DOCTRINE_BEGIN, seed.DOCTRINE_END), (DOCTRINE_BEGIN, DOCTRINE_END))
            if lines:
                print(f"WARN: {label} rules file {res.path} holds {lines} non-blank line(s) ({size} bytes) outside the "
                      f"coordinator-doctrine block, left untouched; project rules belong in that repo's AGENTS.md", file=out)
    try:
        if skills_root is None and (want_codex or want_agy or want_grok or want_mistral or want_muse):
            raise OSError(f"required skills source not found: {skills_detail}")
        if want_agy:
            print(f"agy skills {seed.seed_agy_skills(agy_sj, skills_root)} in {agy_sj}", file=out)
        skill_dirs = ctx.get("skills") or _host_skill_dirs()
        for label, wanted, dest_dir in (("grok", want_grok, grok_sd), (MISTRAL_HOST, want_mistral, skill_dirs.get(MISTRAL_HOST)),
                                        (MUSE_HOST, want_muse, skill_dirs.get(MUSE_HOST))):
            if wanted and label == "grok" and grok_plugin_exposes_skills(Path(dest_dir).parent, plugin_root or Path(skills_root).parent):
                print(f"grok skills exposed by the coordinator plugin; pruned {len(seed.unseed_codex_skills(dest_dir))} seeded in {dest_dir}", file=out)
            elif wanted:
                names = seed.seed_host_skills(dest_dir, skills_root, label)
                print(f"{label} skills available {len(names)} in {dest_dir}", file=out)
        if want_codex:
            names = seed.seed_codex_skills(codex_sd, skills_root)
            print(f"codex skills available {len(names)} in {codex_sd}", file=out)
    except (OSError, ValueError) as exc:
        print(f"WARN: skills not installed: {exc}", file=out)
        missing.append("host skills")
    return missing


def _seed_agy_config(path, out):
    """Create agy's config.json as `{}` at mode 0600 only when absent; an existing file is never touched."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"agy config present in {path}", file=out)
        return
    except OSError as exc:
        print(f"WARN: agy config not seeded: {exc}", file=out)
        return
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("{}\n")
    print(f"agy config created in {path}", file=out)


if __name__ == "__main__":
    sys.exit(main())
