"""`--login NAME|auto` for the coordinator launchers: start a CLI under one of several logins.

A login is a home folder, chosen by the CLI's own variable (`CODEX_HOME`, `GROK_HOME`). Choosing one signs nothing in or
out. Without `--login` a launch changes only when `logins.json` sets a default for the family, and never when the caller
set the variable themselves.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from coordinator_core.subscriptions import program
from coordinator_core.win_portability import no_console_creationflags

HOME_ENV = {"codex": "CODEX_HOME", "grok": "GROK_HOME"}
#: Variables that tie a session to the server of one login.
_TIED = {"codex": ("CODEX_APP_SERVER_SOCK",), "grok": ()}
_TIMEOUT_S = 10


class LoginRefused(Exception):
    """The login that was asked for cannot be used; the text says why."""


def split_login(argv: list[str]) -> tuple[Optional[str], list[str]]:
    """The `--login` value, and argv without it. Arguments after `--` belong to the prompt."""
    end = argv.index("--") if "--" in argv else len(argv)
    asked: Optional[str] = None
    rest: list[str] = []
    args = iter(argv[:end])
    for arg in args:
        if arg == "--login":
            asked = next(args, "")
        elif arg.startswith("--login="):
            asked = arg.partition("=")[2]
        else:
            rest.append(arg)
            continue
        if not asked or asked.startswith("-"):
            raise LoginRefused("--login needs a login's name, or auto")
    return asked, rest + argv[end:]


def _run(*args: str) -> dict:
    exe = program.find()
    if exe is None:
        raise LoginRefused(f"the {program.NAME} program is not there for this platform; run `agent-klabauter install`")
    try:
        done = subprocess.run([str(exe), *args], capture_output=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL, timeout=_TIMEOUT_S, **no_console_creationflags())
        if done.returncode != 0:
            raise LoginRefused(done.stderr.strip().partition(": ")[2] or f"{program.NAME} exited {done.returncode}")
        return json.loads(done.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise LoginRefused(f"{program.NAME} did not answer: {exc}") from exc


def _choose(family: str, asked: Optional[str]) -> Optional[str]:
    """Point this process at the chosen login; one line that names it, or None when nothing was chosen."""
    choice = _run("pick", family, *(("--login", asked) if asked else ()))
    select = choice.get("env")
    if not select:
        return None
    _run("login", "sync", family, choice["login"])
    if select["value"] is None:
        os.environ.pop(select["name"], None)
    else:
        os.environ[select["name"]] = select["value"]
    for name in _TIED[family]:
        os.environ.pop(name, None)
    return f"login {choice['login']} ({choice['reason']})"


def apply(family: str, argv: list[str], who: str) -> list[str]:
    """argv without `--login`, with the environment set for the chosen login. Exits when a login asked for by name
    cannot be used; a default that cannot be used is reported and the CLI starts under its own login."""
    try:
        asked, rest = split_login(argv)
    except LoginRefused as exc:
        raise SystemExit(f"{who}: {exc}") from exc
    if asked is None and (os.environ.get(HOME_ENV[family]) or not (program.installed_dir().parent / "logins.json").is_file()):
        return rest
    try:
        said = _choose(family, asked)
    except LoginRefused as exc:
        if asked is not None:
            raise SystemExit(f"{who}: {exc}") from exc
        said = f"default login not used: {exc}"
    if said:
        print(f"{who}: {said}", file=sys.stderr)
    return rest


def ensure_grok_plugin() -> Optional[str]:
    """Register the coordinator plugin in a chosen Grok home that has none; a fault to report, or None."""
    from coordinator_core.install import host_install_grok

    if not os.environ.get("GROK_HOME"):
        return None
    source = host_install_grok._enrolled_grok_source()
    if source is None or not source.is_dir():
        return None
    registry = host_install_grok._read_registry(Path(os.environ["GROK_HOME"]))
    name = host_install_grok._manifest_name(source)
    if name is None or registry is None or any(name in entry.get("plugins", {}) for entry in registry.values()):
        return None
    result = host_install_grok.reconcile_plugin(source)
    return None if result.ok else "; ".join(result.notes)
