#!/usr/bin/env python3
"""check-dispatch-event-parity.py: do hook-run's hooks.dispatch_event and production hook-dispatch.py agree on one payload.

Usage: check-dispatch-event-parity.py --event <Event> --fixture <json>

Pipes the fixture (cwd rewritten to a fresh temp dir outside any git tree) to the production
`hooks/scripts/hook-dispatch.py <Event>` of the coordinator plugin and to the settings-home
`hook-run --stdin-hook hooks.dispatch_event`, then compares the parsed stdouts (empty == {}).
Prints `parity: equal` and exits 0, else a unified diff and exit 1. Exit 2 is a typed refusal.
Production legs with no engine op (PRODUCTION_ONLY_LEGS) are named in the header with their
PRODUCTION_LEG_LEDGER reason: a diff they could have caused is a recorded divergence, never a pass.
A leg the ledger maps to a native op is not listed; a listed leg with no ledger entry fails the check.
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DOOR_OP = "hooks.dispatch_event"
_EXTRA_PRODUCTION_ONLY = {"Workflow": ("block-unharvested-canvas-dispatch.py",)}
_ENGINE_AGGREGATOR_RE = re.compile(r"^preuse-[a-z]+-dispatch\.py$")
_TIMEOUT_S = 120


class Refusal(Exception):
    """A typed refusal: the check cannot run, and says which key is missing."""


def _claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))


def resolve_plugin_root(env=None) -> Path:
    """The coordinator plugin root: CLAUDE_PLUGIN_ROOT, else its installPath in installed_plugins.json."""
    env = os.environ if env is None else env
    explicit = env.get("CLAUDE_PLUGIN_ROOT")
    if explicit:
        return Path(explicit)
    installed = _claude_dir() / "plugins" / "installed_plugins.json"
    try:
        plugins = json.loads(installed.read_text(encoding="utf-8")).get("plugins", {})
    except (OSError, ValueError):
        plugins = {}
    for key, entries in plugins.items():
        if key.split("@", 1)[0] != "coordinator":
            continue
        for entry in entries if isinstance(entries, list) else [entries]:
            path = entry.get("installPath") if isinstance(entry, dict) else None
            if path:
                return Path(path)
    raise Refusal("refused: CLAUDE_PLUGIN_ROOT unset and no coordinator installPath in installed_plugins.json")


_LEDGER_REL = ("coordinator_core", "hooks", "production_leg_ledger.py")


def load_ledger() -> dict:
    """PRODUCTION_LEG_LEDGER, loaded from its file (stdlib-only leaf) without importing the engine package."""
    path = Path(__file__).resolve().parents[2].joinpath(*_LEDGER_REL)
    if not path.is_file():
        raise Refusal(f"refused: PRODUCTION_LEG_LEDGER not found at {path}")
    name = "_production_leg_ledger_under_check"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return dict(module.PRODUCTION_LEG_LEDGER)


def _leg_key(script: str) -> str:
    return script[:-3] if script.endswith(".py") else script


def production_only_legs(plugin_root: Path, event: str, tool_name: str, ledger: dict | None = None) -> list[str]:
    """Manifest script legs matching the tool with no native op in the ledger; aggregators are not listed.

    A leg the ledger maps to a native op is dropped; a leg with a reason or no entry stays listed.
    """
    legs = _manifest_legs(plugin_root, event, tool_name)
    if ledger is None:
        return legs
    return [leg for leg in legs if not (_leg_key(leg) in ledger and ledger[_leg_key(leg)].native_op)]


def leg_descriptions(legs: list[str], ledger: dict) -> tuple[list[str], list[str]]:
    """(`leg (reason)` strings, legs with no ledger reason) for the header."""
    shown: list[str] = []
    missing: list[str] = []
    for leg in legs:
        entry = ledger.get(_leg_key(leg))
        if entry is None or not entry.reason:
            missing.append(leg)
        else:
            shown.append(f"{leg} ({entry.reason})")
    return shown, missing


def _manifest_legs(plugin_root: Path, event: str, tool_name: str) -> list[str]:
    """Script legs of the plugin manifest matching the tool; the engine aggregators are not listed."""
    manifest = json.loads((plugin_root / "hooks" / "dispatch-manifest.json").read_text(encoding="utf-8"))
    legs: list[str] = []
    for entry in manifest.get(event, []):
        matcher = entry.get("matcher")
        if matcher not in (None, "", "*") and re.fullmatch(matcher, tool_name) is None:
            continue
        for key in ("script", "then_script"):
            name = entry.get(key)
            if name and not _ENGINE_AGGREGATOR_RE.match(name) and name not in legs:
                legs.append(name)
    for name in _EXTRA_PRODUCTION_ONLY.get(tool_name, ()):
        if name not in legs:
            legs.append(name)
    return legs


def settings_home() -> Path:
    return Path(
        os.environ.get("COORDINATOR_SETTINGS_HOME")
        or Path(os.environ.get("CLAUDE_HOME") or Path.home()) / ".agent-coordinator-settings"
    )


def hook_run_argv() -> list[str]:
    bin_dir = settings_home() / "bin"
    for name in ("hook-run.exe", "hook-run.cmd", "hook-run"):
        if (bin_dir / name).exists():
            return [str(bin_dir / name), "--stdin-hook", _DOOR_OP]
    raise Refusal(f"refused: hook-run not found under {bin_dir} (COORDINATOR_SETTINGS_HOME)")


def make_foreign_cwd() -> Path:
    """A fresh temp dir with no `.git` in it or any ancestor."""
    tmp = Path(tempfile.mkdtemp(prefix="dispatch-parity-")).resolve()
    for parent in (tmp, *tmp.parents):
        if (parent / ".git").exists():
            shutil.rmtree(tmp, ignore_errors=True)
            raise Refusal(f"refused: temp root {tmp.parent} sits inside a git tree")
    return tmp


def _run(argv: list[str], payload: str, cwd: Path) -> str:
    done = subprocess.run(
        argv, input=payload, capture_output=True, text=True, cwd=str(cwd), timeout=_TIMEOUT_S,
        creationflags=_NO_CONSOLE,
    )
    return done.stdout


def normalise(stdout: str) -> object:
    """Parsed JSON of a stdout; empty is `{}`; unparseable text is kept as a string."""
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        return text


def render(value: object) -> list[str]:
    return json.dumps(value, indent=2, sort_keys=True).splitlines()


def check(event: str, fixture: Path, plugin_root: Path) -> tuple[bool, str]:
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    tool_name = payload.get("tool_name") or ""
    ledger = load_ledger()
    legs = production_only_legs(plugin_root, event, tool_name, ledger)
    shown, missing = leg_descriptions(legs, ledger)
    header = f"event={event} tool={tool_name} plugin_root={plugin_root}\nPRODUCTION_ONLY_LEGS: {', '.join(shown) or '(none)'}"
    if missing:
        return False, f"{header}\nno ledger reason for production-only leg(s): {', '.join(missing)}"
    hook_run = hook_run_argv()
    cwd = make_foreign_cwd()
    try:
        payload["cwd"] = str(cwd)
        body = json.dumps(payload)
        production = normalise(_run(
            [sys.executable, str(plugin_root / "hooks" / "scripts" / "hook-dispatch.py"), event], body, cwd))
        native = normalise(_run(hook_run, body, cwd))
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    if production == native:
        return True, f"{header}\nparity: equal"
    diff = "\n".join(difflib.unified_diff(
        render(production), render(native), fromfile="production hook-dispatch.py",
        tofile=f"hook-run {_DOOR_OP}", lineterm=""))
    return False, f"{header}\n{diff}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--event", required=True)
    parser.add_argument("--fixture", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        plugin_root = resolve_plugin_root()
        equal, report = check(args.event, args.fixture, plugin_root)
    except Refusal as refusal:
        print(refusal)
        return 2
    print(report)
    return 0 if equal else 1


if __name__ == "__main__":
    sys.exit(main())
