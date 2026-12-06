"""Parity harness: a DoE hook script's recorded envelope against the `hooks.*` op that replaces it.

Goldens live under `fixtures/doe_parity/<script>.<case>.json` as `{script, case, event, envelope}`.
Parity tests compare `run_op` against the committed golden; only `record_golden` needs the DoE checkout.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

import pytest

DOE_REPO_KEY = "repos.content_root"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "doe_parity"
_PLUGIN_ROOT_TOKEN = "${CLAUDE_PLUGIN_ROOT}"
_SCRIPT_TIMEOUT_S = 60


def content_root() -> Path:
    """The DoE checkout from the machine-local repo key; skips the test naming the key when it is unset."""
    try:
        from coordinator_core._settings_home import settings_home

        home = os.environ.get("COORDINATOR_SETTINGS_HOME") or str(settings_home())
        sys.path.insert(0, str(Path(home) / "bin"))
        try:
            from claude_machine_local import repos

            root = Path(str(repos.content_root))
        finally:
            sys.path.pop(0)
    except Exception:  # noqa: BLE001
        pytest.skip(f"machine-local repo key {DOE_REPO_KEY} is not set")
    if not root.is_dir():
        pytest.skip(f"machine-local repo key {DOE_REPO_KEY} names a missing directory: {root}")
    return root


def golden_path(script: str, case: str) -> Path:
    """`fixtures/doe_parity/<script>.<case>.json`; `script` is the DoE basename with or without `.py`."""
    stem = script[:-3] if script.endswith(".py") else script
    return FIXTURE_DIR / f"{stem}.{case}.json"


def load_golden(script: str, case: str) -> dict:
    """The committed golden `{script, case, event, envelope}`; a missing file is a test failure."""
    path = golden_path(script, case)
    if not path.is_file():
        pytest.fail(f"no committed golden {path.name}; record it with record_golden")
    return json.loads(path.read_text(encoding="utf-8"))


def goldens_for(script: str) -> list[dict]:
    """Every committed golden of `script`, case-sorted."""
    stem = script[:-3] if script.endswith(".py") else script
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(FIXTURE_DIR.glob(f"{stem}.*.json"))]


def _script_argv(root: Path, script: str) -> list[str]:
    plugin_root = root / "coordinator"
    script_path = plugin_root / "hooks" / "scripts" / (script if script.endswith(".py") else script + ".py")
    if not script_path.is_file():
        pytest.skip(f"DoE script {script_path.name} is gone from {root}; its goldens are the record")
    hooks_json = plugin_root / "hooks" / "hooks.json"
    if hooks_json.is_file():
        doc = json.loads(hooks_json.read_text(encoding="utf-8"))
        for groups in doc.get("hooks", {}).values():
            for group in groups:
                for hook in group.get("hooks", []):
                    args = hook.get("args") or []
                    if len(args) >= 4 and args[2].replace("\\", "/").endswith("/hooks/scripts/" + script_path.name):
                        return [sys.executable, *(a.replace(_PLUGIN_ROOT_TOKEN, str(plugin_root)) for a in args)]
    return [sys.executable, str(script_path)]


def run_doe_script(
    script: str,
    event: Mapping[str, Any],
    *,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[Path] = None,
) -> dict:
    """Run the DoE script the way its hooks.json registration does and return its stdout envelope.

    Empty stdout is `{}`; non-JSON stdout is `{"_stdout": <text>}`. `env` overlays the process env, so
    a caller isolates a script's writes by pointing its state roots at a tmp_path.
    """
    root = content_root()
    argv = _script_argv(root, script)
    full_env = {**os.environ, "CLAUDE_PLUGIN_ROOT": str(root / "coordinator"), **(env or {})}
    proc = subprocess.run(
        argv,
        input=json.dumps(event),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=full_env,
        cwd=str(cwd) if cwd else None,
        timeout=_SCRIPT_TIMEOUT_S,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return _parse_envelope(proc.stdout)


def _parse_envelope(stdout: str) -> dict:
    text = stdout.strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        return {"_stdout": text}
    return value if isinstance(value, dict) else {"_stdout": text}


def record_golden(
    script: str,
    case: str,
    event: Mapping[str, Any],
    *,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[Path] = None,
) -> Path:
    """Run the DoE script once on `event` and write `{script, case, event, envelope}` to its golden path."""
    envelope = run_doe_script(script, event, env=env, cwd=cwd)
    path = golden_path(script, case)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"script": script if script.endswith(".py") else script + ".py", "case": case, "event": dict(event), "envelope": envelope}
    path.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return path


@contextlib.contextmanager
def _hook_context() -> Iterator[None]:
    prior = os.environ.get("COORDINATOR_HOOK_CONTEXT")
    os.environ["COORDINATOR_HOOK_CONTEXT"] = "1"
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop("COORDINATOR_HOOK_CONTEXT", None)
        else:
            os.environ["COORDINATOR_HOOK_CONTEXT"] = prior


def run_op(op: str, event: Mapping[str, Any]) -> dict:
    """The envelope `hook-run <op>` writes for `event`: the same payload build and in-process dispatch."""
    from coordinator_core import hooks as hooks_pkg
    from coordinator_core.ipc import dispatch_from_hook
    from coordinator_core.warm.hook_http import FORWARDED_ENV_NAMES, payload_from_event

    hooks_pkg._eager_import_all()
    ev = dict(event)
    if not isinstance(ev.get("env"), dict):
        ev["env"] = dict(os.environ)
    with _hook_context():
        result = dispatch_from_hook(op, {"payload": payload_from_event(ev, FORWARDED_ENV_NAMES)})
    return result if isinstance(result, dict) else {}


def scrub(value: Any, replacements: Mapping[str, str]) -> Any:
    """`value` with every `old` -> `new` substring replacement applied through nested dicts, lists and strings."""
    if isinstance(value, str):
        for old, new in replacements.items():
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [scrub(v, replacements) for v in value]
    if isinstance(value, dict):
        return {scrub(k, replacements): scrub(v, replacements) for k, v in value.items()}
    return value


def assert_op_matches_golden(
    op: str,
    script: str,
    case: str,
    *,
    replacements: Optional[Mapping[str, str]] = None,
) -> None:
    """The op's envelope for the golden's recorded event equals the golden envelope (after `replacements`)."""
    golden = load_golden(script, case)
    actual = run_op(op, golden["event"])
    reps = replacements or {}
    assert scrub(actual, reps) == scrub(golden["envelope"], reps), (
        f"{op} diverges from {golden['script']} on case {case!r}"
    )
