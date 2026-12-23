"""The two Stop producers that start a background child: the disk-budget sweep and the
doc-freshness probes, ported from DoE's ``stop-disk-budget-sweep.py`` and
``stop-freshness-autofire.py``.

The throttle is decided here; the child is DoE's own script, started detached and never
waited on. The child gets the session's folder and the session's settings; the warm engine's
own folder and throttle or cap variables are another session's. A sweep whose session set a cap
the payload does not carry is started report-only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Iterator, Mapping, Optional

_SWEEP_KILL_SWITCH = "COORDINATOR_HOOK_STOP_DISK_BUDGET_SWEEP_DISABLED"
_SWEEP_HOURS_ENV = "COORDINATOR_DISK_BUDGET_THROTTLE_HOURS"
_FRESHNESS_HOURS_ENV = "COORDINATOR_FRESHNESS_AUTOFIRE_THROTTLE_HOURS"
_DEFAULT_HOURS = 6.0
_MIN_RECHECK_S = 300.0
_CLAIM_STALE_S = 60.0
_ENGINE_ONLY_PREFIX = "COORDINATOR_DISK_BUDGET_"
_CAPS_OVERRIDE_ENV = "MACHINE_LOCAL_DISK_BUDGET_CAPS"
_REPORT_ONLY_ENV = _ENGINE_ONLY_PREFIX + "REPORT_ONLY"

_SWEEP_CHILD = "session-start-disk-budget.py"
_FRESHNESS_CHILD = "stop-freshness-autofire.py"
_DISK_BUDGET_MODULE = "_stop_producers_disk_budget"
_LOAD_LOCK = threading.Lock()


def _env(payload: Mapping) -> "dict[str, str]":
    env = payload.get("env")
    base = {k: v for k, v in os.environ.items()
            if not k.startswith(_ENGINE_ONLY_PREFIX)
            and k not in (_FRESHNESS_HOURS_ENV, _CAPS_OVERRIDE_ENV)}
    return {**base, **(env if isinstance(env, Mapping) else {})}


def _window_seconds(env: Mapping, name: str) -> float:
    try:
        return float(env.get(name) or _DEFAULT_HOURS) * 3600
    except ValueError:
        return _DEFAULT_HOURS * 3600


def _age(path: str) -> Optional[float]:
    try:
        return time.time() - os.stat(path).st_mtime
    except OSError:
        return None


def _child_script(name: str) -> Optional[str]:
    from coordinator_core.ceremony_common.run.emit import resolve_plugin_root

    root = resolve_plugin_root()
    if root is None:
        return None
    path = root / "hooks" / "scripts" / name
    return str(path) if path.is_file() else None


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def _claim(stamp: Path) -> Iterator[bool]:
    """True for the one caller that may read and rewrite `stamp` now; others get False.
    A claim left by a killed process is taken over after `_CLAIM_STALE_S`."""
    path = stamp.with_name(stamp.name + ".claim")
    path.parent.mkdir(parents=True, exist_ok=True)
    age = _age(str(path))
    if age is not None and age > _CLAIM_STALE_S:
        path.unlink(missing_ok=True)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except OSError:
        yield False
        return
    try:
        yield True
    finally:
        path.unlink(missing_ok=True)


def _disk_budget() -> ModuleType:
    """``coordinator/lib/disk_budget.py``, loaded by file path from this checkout."""
    with _LOAD_LOCK:
        return _load_disk_budget()


def _load_disk_budget() -> ModuleType:
    module = sys.modules.get(_DISK_BUDGET_MODULE)
    if module is None:
        import importlib.util

        path = Path(__file__).resolve().parents[2] / "coordinator" / "lib" / "disk_budget.py"
        spec = importlib.util.spec_from_file_location(_DISK_BUDGET_MODULE, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[_DISK_BUDGET_MODULE] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(_DISK_BUDGET_MODULE, None)
            raise
    return module


def _unsent_caps(budget: ModuleType, state: Path, session_id: object, env: Mapping) -> str:
    """Why the session's caps cannot be known from `env`; empty when they can."""
    if not isinstance(session_id, str) or not session_id:
        return ""
    try:
        names = budget.session_cap_names(state, session_id)
    except ValueError as exc:
        return str(exc)
    missing = sorted(n for n in names if not str(env.get(n) or "").strip())
    return f"session set caps the engine was not sent: {', '.join(missing)}" if missing else ""


def disk_budget_sweep(payload: Mapping) -> None:
    """Start the capped sweep child when the machine-wide throttle has expired.
    Silent for a subagent Stop. Never raises."""
    try:
        cwd = payload.get("cwd")
        # The child sweeps the repo it starts in.
        if payload.get("agent_id") or not isinstance(cwd, str) or not os.path.isdir(cwd):
            return
        env = _env(payload)
        if env.get(_SWEEP_KILL_SWITCH) == "1":
            return
        budget = _disk_budget()
        state = budget.resolve_roots(environ=env).state_dir
        policy = budget.Policy.from_env(env)
        age = _age(str(state / budget.STAMP_NAME))
        if age is not None and age < policy.throttle_hours * 3600:
            return
        script = _child_script(_SWEEP_CHILD)
        if script is None:
            return
        with _claim(state / budget.STAMP_NAME) as mine:
            wall = time.time()
            if not mine or not budget.sweep_due(state, policy, wall):
                return
            _write_json(state / budget.STAMP_NAME, {"ts": wall})
        unsent = _unsent_caps(budget, state, payload.get("session_id"), env)
        if unsent:
            env[_REPORT_ONLY_ENV] = "; ".join(filter(None, (env.get(_REPORT_ONLY_ENV), unsent)))
        budget.spawn_detached(
            [sys.executable, script, "--child", "--max-wall-s", str(budget.CHILD_MAX_WALL_S)],
            env=env,
            cwd=cwd,
        )
    except Exception:
        return


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _record(state_dir: Path, session_id: str, event: str, reason: str, **extra: object) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        row = {"ts": time.time(), "session_id": session_id, "event": event, "reason": reason, **extra}
        with open(state_dir / "fired.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except Exception:
        return


def _probe_bin_exists(env: Mapping) -> bool:
    settings = env.get("COORDINATOR_SETTINGS_HOME") or os.path.join(
        env.get("CLAUDE_HOME") or str(Path.home()), ".agent-coordinator-settings"
    )
    name = "update-docs-probes" + (".exe" if sys.platform == "win32" else "")
    return os.path.isfile(os.path.join(settings, "bin", name))


def _spawn_probes(
    script: str, root: str, session_id: str, due_dir: str, env: "dict[str, str]"
) -> None:
    kwargs: dict = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": root,
    }
    flags = 0
    if sys.platform == "win32":
        # Never DETACHED_PROCESS: it gives each console grandchild a visible window.
        flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(
        [sys.executable, script, "--child", "--repo", root,
         "--session-id", session_id, "--due-dir", due_dir],
        creationflags=flags,
        **kwargs,
    )


def freshness_autofire(payload: Mapping) -> None:
    """Start the freshness probes for an EM session when the repo's throttle has
    expired, or HEAD moved since a check at least 300 s old. Silent for a
    subagent Stop. Never raises."""
    state_dir: Optional[Path] = None
    session_id = ""
    try:
        if payload.get("agent_id"):
            return
        session_id = payload.get("session_id") or ""
        cwd = payload.get("cwd")
        if not session_id or not isinstance(cwd, str) or not cwd:
            return

        from coordinator_core.git.repo_root import show_toplevel
        from coordinator_core.session.machinery_paths import machinery_root, safe_session_id

        root = show_toplevel(cwd)
        if not root or not safe_session_id(session_id):
            return
        if not (os.path.isfile(os.path.join(root, "state", "distillation-log.md"))
                or os.path.isfile(os.path.join(root, ".coordinator-dev-repo"))):
            return

        from coordinator_core.hooks.support.git_common_dir import resolve_session_hub

        hub = resolve_session_hub(root)
        if not hub:
            return
        due_dir = os.path.join(hub, session_id)
        if not os.path.isfile(os.path.join(due_dir, "em-role-asserted")):
            return

        env = _env(payload)
        window = _window_seconds(env, _FRESHNESS_HOURS_ENV)
        directory = Path(machinery_root(root)) / "freshness-autofire"
        stamp_path = directory / "last-check.json"
        # Read before the age: a rewrite in between then fails the compare under the claim.
        stamp = _read_json(stamp_path)
        age = _age(str(stamp_path))
        if age is not None and age < window and age < _MIN_RECHECK_S:
            return

        from coordinator_core.git.git_state import head_sha

        head = head_sha(root, fresh=True) or ""
        if age is not None and age < window and (not head or head == stamp.get("head")):
            return
        script = _child_script(_FRESHNESS_CHILD)
        if script is None:
            return

        with _claim(stamp_path) as mine:
            if not mine or _read_json(stamp_path) != stamp:
                return
            state_dir = directory
            now = time.time()
            _write_json(stamp_path, {**stamp, "ts": now, "head": head})
        if stamp.get("fired_ts") and now - float(stamp["fired_ts"]) < window:
            _record(state_dir, session_id, "skip", "fired-within-window")
            return
        if not _probe_bin_exists(env):
            _record(state_dir, session_id, "skip", "probe-bin-unresolvable")
            return
        _spawn_probes(script, root, session_id, due_dir, env)
        _record(state_dir, session_id, "fire", "probes-spawned", head=head)
    except Exception:
        if state_dir is not None:
            _record(state_dir, session_id, "skip", "leg-raised")
