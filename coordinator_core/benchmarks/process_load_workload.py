"""The fixed units the process-load meter runs, resolved from the installed Claude settings and plugins."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional, Sequence

from coordinator_core._settings_home import claude_config_dir, machine_local_dir, settings_home

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Units the standing check runs; the rest are benchmark-only.
#: A unit belongs here only while `ISOLATION_EXCLUDED` leaves it a command: the watch checks isolated.
CHEAP_UNITS = ("hook-bash", "hook-write", "hook-stop", "shell")
UNIT_NAMES = CHEAP_UNITS + ("statusline", "read-ops", "pytest-git")

_WARM_RECORDS = "the warm server records the request, with its session id, in the real runtime directory"

#: `(script or program basename, reason)`: commands isolated units leave out. Never list the
#: coordinator dispatcher (`hook-dispatch.py` or `hook-run`).
ISOLATION_EXCLUDED: tuple = (
    ("statusline.exe", _WARM_RECORDS),
    ("coordinator-invoke.exe", _WARM_RECORDS),
)

_SCRIPT_SUFFIXES = (".py", ".sh", ".ps1", ".js", ".mjs", ".cjs", ".cmd", ".bat", ".exe")
_TOKEN = re.compile(r"""[^\s"';|&()<>=]+""")

PYTEST_FILES = (
    "coordinator_core/tests/test_git_ancestry.py",
    "coordinator_core/tests/test_git_ancestry_batch.py",
    "coordinator_core/tests/test_git_scope.py",
)
READ_OPS = ("push.outstanding",)

_HOOK_TIMEOUT_S = 120.0
_PYTEST_TIMEOUT_S = 900.0


class WorkloadRefusal(Exception):
    """An installed piece the workload needs is missing; `piece` names it without any path."""

    def __init__(self, piece: str) -> None:
        super().__init__(piece)
        self.piece = piece


@dataclass(frozen=True)
class Command:
    argv: tuple
    cwd: str
    env: dict
    stdin: bytes = b""
    ok_rcs: tuple = (0,)
    timeout_s: float = _HOOK_TIMEOUT_S
    event: str = ""


def script_names(argv: Sequence[str]) -> list:
    """Basenames of the scripts named anywhere in the arguments after the program, in order.

    Only basenames: an argument's other text never leaves this function.
    """
    names = []
    for arg in argv[1:]:
        for token in _TOKEN.findall(arg):
            name = re.split(r"[\\/]", token)[-1]
            if name.lower().endswith(_SCRIPT_SUFFIXES) or name == "hook-run":
                names.append(name)
    return names


@dataclass(frozen=True)
class Unit:
    name: str
    commands: tuple
    needs_warm: bool = True


def engine_is_warm() -> bool:
    """True when the installed engine's warm server answers its endpoint, or when the endpoint probe
    itself errors (`pipe_is_alive` fails open); False when the breadcrumb cannot be found or read."""
    try:
        from coordinator_core.warm import breadcrumb

        # Not `coordinator_engine_root()`: run from a source checkout it names that checkout.
        converge = json.loads((machine_local_dir() / "engine-converge.json").read_text(encoding="utf-8"))
        record = breadcrumb.read_breadcrumb(Path(converge["clone"]))
        return bool(record) and breadcrumb.pipe_is_alive(record["pipe"], 50)
    except Exception:
        return False


def _read_json(path: Path, piece: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise WorkloadRefusal(piece) from None
    if not isinstance(data, dict):
        raise WorkloadRefusal(piece)
    return data


def _directory_source_root(config: Path, key: str) -> Path:
    """A directory-marketplace plugin loads from its source tree, not from `installPath`."""
    piece = f"plugin:{key}"
    name, _, market = key.partition("@")
    known = _read_json(config / "plugins" / "known_marketplaces.json", piece).get(market) or {}
    base = Path(known.get("installLocation") or "")
    listing = _read_json(base / ".claude-plugin" / "marketplace.json", piece)
    for plugin in listing.get("plugins") or []:
        source = plugin.get("source")
        if plugin.get("name") == name and isinstance(source, str) and (base / source).is_dir():
            return base / source
    raise WorkloadRefusal(piece)


def _hook_sources(config: Path, settings: dict) -> list:
    """`(hooks mapping, plugin root or None)` from settings.json and every enabled plugin."""
    sources = [(settings.get("hooks") or {}, None)]
    enabled = [key for key, on in (settings.get("enabledPlugins") or {}).items() if on]
    if not enabled:
        return sources
    installed = _read_json(config / "plugins" / "installed_plugins.json", "installed_plugins.json")
    for key in sorted(enabled):
        entries = (installed.get("plugins") or {}).get(key) or []
        user = [e for e in entries if e.get("scope") == "user"]
        if not user:
            continue  # project-scoped only: it does not load in the scratch working directory
        root = Path(user[0].get("installPath") or "")
        if not user[0].get("installPath") or not root.is_dir():
            root = _directory_source_root(config, key)
        declared: list = [root / "hooks" / "hooks.json"] if (root / "hooks" / "hooks.json").is_file() else []
        manifest = root / ".claude-plugin" / "plugin.json"
        extra = _read_json(manifest, f"plugin:{key}").get("hooks") if manifest.is_file() else None
        for item in extra if isinstance(extra, list) else [extra]:
            if isinstance(item, str):
                path = root / item
                if path.resolve() not in [p.resolve() for p in declared if isinstance(p, Path)]:
                    declared.append(path)
            elif isinstance(item, dict):
                declared.append(item)
        for item in declared:
            body = item if isinstance(item, dict) else _read_json(item, f"plugin-hooks:{key}")
            sources.append((body.get("hooks", body), root))
    return sources


def _matches(matcher: Optional[str], tool: Optional[str]) -> bool:
    if tool is None or matcher in (None, "", "*"):
        return True
    try:
        return re.fullmatch(matcher, tool) is not None
    except re.error:
        raise WorkloadRefusal("hook-matcher") from None


def _which(name: str, env: dict) -> str:
    found = shutil.which(name, path=env.get("PATH") or env.get("Path"))
    if not found:
        raise WorkloadRefusal(f"program:{os.path.basename(name)}")
    return found


def session_shell(env: dict) -> str:
    """The shell the harness runs commands in: the configured Git Bash path, else Git's `bin/bash.exe`."""
    configured = env.get("CLAUDE_CODE_GIT_BASH_PATH")
    if configured:
        if not Path(configured).is_file():
            raise WorkloadRefusal("session-shell")
        return configured
    if os.name != "nt":
        return _which("bash", env)
    for parent in Path(_which("git", env)).parents:
        candidate = parent / "bin" / "bash.exe"
        if candidate.is_file():
            return str(candidate)
    raise WorkloadRefusal("session-shell")


def hook_commands(
    events: Sequence[str], tool: Optional[str], payload: dict, *, sources: list, env: dict, cwd: str
) -> list:
    """Every command hook `sources` register for `events` and `tool`, in registration order."""
    commands = []
    for event in events:
        body = json.dumps({**payload, "hook_event_name": event}).encode("utf-8")
        for hooks, root in sources:
            child_env = dict(env, CLAUDE_PLUGIN_ROOT=root.as_posix()) if root else env

            def expand(text: str) -> str:
                return text.replace("${CLAUDE_PLUGIN_ROOT}", root.as_posix()) if root else text

            for group in hooks.get(event) or []:
                if not _matches(group.get("matcher"), tool):
                    continue
                for hook in group.get("hooks") or []:
                    if hook.get("type", "command") != "command":
                        continue
                    if "args" in hook:
                        argv = (_which(expand(hook["command"]), child_env), *(expand(a) for a in hook["args"]))
                    else:
                        argv = (session_shell(child_env), "-c", expand(hook["command"]))
                    commands.append(Command(argv, cwd, child_env, body, ok_rcs=(0, 2), event=event))
    return commands


def _build(name: str, scratch: Path, env: dict, config: Path, settings: dict, payload: dict) -> Unit:
    cwd = str(scratch)
    if name.startswith("hook-"):
        events, tool, tool_input = {
            "hook-bash": (("PreToolUse", "PostToolUse"), "Bash", {"command": "echo process-load"}),
            "hook-write": (
                ("PreToolUse", "PostToolUse"), "Write",
                {"file_path": str(scratch / "load.txt"), "content": "process-load\n"}),
            "hook-stop": (("Stop",), None, None),
        }[name]
        body = dict(payload)
        if tool:
            body.update(tool_name=tool, tool_input=tool_input, tool_response={})
        else:
            body["stop_hook_active"] = False
        commands = hook_commands(events, tool, body, sources=_hook_sources(config, settings), env=env, cwd=cwd)
        if not commands:
            raise WorkloadRefusal(f"hooks:{name}")
        return Unit(name, tuple(commands))
    if name == "statusline":
        line = (settings.get("statusLine") or {}).get("command")
        if not line:
            raise WorkloadRefusal("statusLine")
        body = dict(payload, workspace={"current_dir": cwd, "project_dir": cwd},
                    model={"id": "claude-sonnet", "display_name": "Sonnet"})
        return Unit(name, (Command((session_shell(env), "-c", line), cwd, env, json.dumps(body).encode("utf-8")),))
    if name == "shell":
        return Unit(name, (Command((session_shell(env), "-c", ":"), cwd, env),), needs_warm=False)
    if name == "pytest-git":
        if not all((REPO_ROOT / f).is_file() for f in PYTEST_FILES):
            raise WorkloadRefusal("pytest-files")
        argv = (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *PYTEST_FILES)
        return Unit(name, (Command(argv, str(REPO_ROOT), env, timeout_s=_PYTEST_TIMEOUT_S),), needs_warm=False)
    if name == "read-ops":
        door = settings_home() / "bin" / ("coordinator-invoke.exe" if os.name == "nt" else "coordinator-invoke")
        if not door.is_file():
            raise WorkloadRefusal("coordinator-invoke")
        return Unit(name, tuple(Command((str(door), op, "{}"), str(REPO_ROOT), env) for op in READ_OPS))
    raise WorkloadRefusal(f"unit:{name}")


class Units(list):
    """The built units; `isolation` is empty, or `{"excluded", "session_id", "scratch"}`."""

    isolation: dict = {}


def isolated_env(env: dict, scratch: Path) -> dict:
    """`env` with every state root under `scratch`.

    The warm server is found through the settings home, so its engine root and runtime base are
    resolved from the real box first; LOCALAPPDATA stays real.
    """
    from coordinator_core.warm import breadcrumb

    out = dict(env)
    try:
        converge = json.loads((machine_local_dir() / "engine-converge.json").read_text(encoding="utf-8"))
        # trap: the hook scripts find the engine through the settings home's registry, not the door's
        # variable; without their own override they fail open and are counted doing nothing.
        out["COORDINATOR_DOOR_ENGINE_ROOT"] = out["COORDINATOR_ENGINE_ROOT"] = str(converge["clone"])
        out["COORDINATOR_WARM_RUNTIME_BASE"] = str(breadcrumb.runtime_base())
    except Exception:
        raise WorkloadRefusal("warm-server-location") from None
    home = scratch / "home"
    for key, path in (
        ("COORDINATOR_SETTINGS_HOME", home / "settings"), ("CLAUDE_CONFIG_DIR", home / ".claude"),
        ("CLAUDE_HOME", home), ("HOME", home), ("USERPROFILE", home),
    ):
        path.mkdir(parents=True, exist_ok=True)
        out[key] = str(path)
    out["XDG_STATE_HOME"] = str(home / "state")
    # trap: with no sweep stamp the first Stop of a fresh home spawns a disk sweep the real box
    # throttles away, and every check builds a fresh home.
    stamp = home / ".claude" / "disk-budget" / "last-sweep.json"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(json.dumps({"ts": time.time()}), encoding="utf-8")
    return out


def _exclude(unit: Unit, excluded: list) -> Unit:
    kept = []
    for command in unit.commands:
        names = [*script_names(command.argv), os.path.basename(command.argv[0])]
        hit = next(((script, why) for script, why in ISOLATION_EXCLUDED if script in names), None)
        if hit is None:
            kept.append(command)
        else:
            excluded.append({"unit": unit.name, "command": hit[0], "reason": hit[1]})
    return Unit(unit.name, tuple(kept), unit.needs_warm)


@contextlib.contextmanager
def units(names: Sequence[str] = UNIT_NAMES, *, isolated: bool = False) -> Iterator[list]:
    """Yield the named units over a fresh scratch directory and synthetic session id.

    `isolated` resolves commands from the real installed settings but runs each child with its state
    roots under the scratch directory. Raises `WorkloadRefusal` rather than yielding a smaller set;
    only `ISOLATION_EXCLUDED` commands are left out, and each is named.
    """
    config = claude_config_dir()
    settings = _read_json(config / "settings.json", "settings.json")
    with tempfile.TemporaryDirectory(prefix="process-load-", ignore_cleanup_errors=True) as tmp:
        scratch = Path(tmp)
        session = str(uuid.uuid4())
        env = dict(os.environ, **{k: str(v) for k, v in (settings.get("env") or {}).items()})
        env.update(CLAUDE_CODE_SESSION_ID=session, CLAUDE_PROJECT_DIR=str(scratch))
        payload = {"session_id": session, "cwd": str(scratch),
                   "transcript_path": str(scratch / "transcript.jsonl")}
        if isolated:
            env = isolated_env(env, scratch)
        built = Units(_build(name, scratch, env, config, settings, payload) for name in names)
        if isolated:
            excluded: list = []
            built[:] = [_exclude(unit, excluded) for unit in built]
            built.isolation = {"excluded": excluded, "session_id": session, "scratch": str(scratch)}
        yield built
