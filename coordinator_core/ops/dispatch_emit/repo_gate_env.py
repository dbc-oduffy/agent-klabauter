"""Repo gate env: read a repo's declared `[tool.coordinator.test_leg].gate_env` script, run it, and apply the
`{"pythonpath_prepend": [...], "env": {...}}` it prints to a test leg's subprocess env."""

from __future__ import annotations

import json
import os
import subprocess
import time
import tomllib
from pathlib import Path
from typing import Optional

from coordinator_core.win_portability import no_console_creationflags

# external-constraint: one cold pinned-export build; warm reuse is the norm
GATE_ENV_TIMEOUT_S = 120
_STDERR_TAIL = 800


class RepoGateEnvRefused(Exception):
    """A declared gate_env script could not produce a usable env; `.reason` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def declared_script(root: Path) -> Optional[str]:
    """The repo's `[tool.coordinator.test_leg].gate_env` value, or None when pyproject or the key is absent."""
    pyproject = Path(root) / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise RepoGateEnvRefused(f"pyproject.toml unreadable: {exc}") from exc
    value = data.get("tool", {}).get("coordinator", {}).get("test_leg", {}).get("gate_env")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise RepoGateEnvRefused("gate_env must be a non-empty string")
    return value


def resolve(root: Path, python: str, timeout_s: float = GATE_ENV_TIMEOUT_S) -> Optional[dict]:
    """Run the declared script as `[python, root/script]` in `root` and return its parsed gate dict.

    None when undeclared. Raises RepoGateEnvRefused on a missing script, non-zero exit, timeout, or bad JSON/shape.
    """
    script = declared_script(root)
    if script is None:
        return None
    root = Path(root)
    script_path = root / script
    if not script_path.is_file():
        raise RepoGateEnvRefused(f"gate_env script not found: {script}")
    try:
        proc = subprocess.run(
            [python, str(script_path)],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            shell=False,
            **no_console_creationflags(),
        )
    except subprocess.TimeoutExpired:
        raise RepoGateEnvRefused(f"gate_env script {script} timed out after {timeout_s}s") from None
    except OSError as exc:
        raise RepoGateEnvRefused(f"gate_env script {script} could not start: {exc}") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip()[-_STDERR_TAIL:]
        raise RepoGateEnvRefused(f"gate_env script {script} exited {proc.returncode}: {tail}")
    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise RepoGateEnvRefused(f"gate_env script {script} printed invalid JSON: {exc}") from exc
    return _validated(payload, script)


def _validated(payload: object, script: str) -> dict:
    if not isinstance(payload, dict):
        raise RepoGateEnvRefused(f"gate_env script {script} output is not a JSON object")
    prepend = payload.get("pythonpath_prepend", [])
    env = payload.get("env", {})
    if not isinstance(prepend, list) or not all(isinstance(p, str) for p in prepend):
        raise RepoGateEnvRefused(f"gate_env script {script}: pythonpath_prepend must be a list of strings")
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise RepoGateEnvRefused(f"gate_env script {script}: env must be a string-to-string object")
    return {"pythonpath_prepend": list(prepend), "env": dict(env)}


_CACHE: dict[tuple[str, str], Optional[dict]] = {}


def clear_cache() -> None:
    """Drop every cached gate. Each op that calls `gate_env_for` clears once at entry, so a warm engine never serves a
    stale gate."""
    _CACHE.clear()


def gate_env_for(env: dict, root: Path, python: str, *, deadline: Optional[float] = None) -> dict:
    """`env` with the repo's declared gate env applied; call it as the last env step, after any PYTHONPATH step.

    The script runs once per (root, python) until `clear_cache`; an undeclared repo returns a copy of `env` unchanged.
    `deadline` (a `time.monotonic()` value) caps the script timeout, floored at 1.0s. RepoGateEnvRefused propagates.
    """
    key = (str(root), python)
    if key not in _CACHE:
        timeout = GATE_ENV_TIMEOUT_S
        if deadline is not None:
            timeout = max(1.0, min(timeout, deadline - time.monotonic()))
        _CACHE[key] = resolve(Path(root), python, timeout_s=timeout)
    return apply(env, _CACHE[key])


def apply(env: dict, gate: Optional[dict]) -> dict:
    """Return `env` with the gate's env merged and its pythonpath_prepend placed ahead of existing PYTHONPATH entries.

    `gate` None returns a copy of `env` unchanged. Run after any step that sets PYTHONPATH.
    """
    out = dict(env)
    if gate is None:
        return out
    out.update(gate.get("env", {}))
    prepend = list(gate.get("pythonpath_prepend", []))
    existing = [e for e in (out.get("PYTHONPATH") or "").split(os.pathsep) if e and e not in prepend]
    merged = prepend + existing
    if merged:
        out["PYTHONPATH"] = os.pathsep.join(merged)
    return out
