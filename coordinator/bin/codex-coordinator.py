#!/usr/bin/env python3
"""Launch codex as a coordinator EM, leaving bare `codex` unchanged.

`coordinator-codex` and `codex-coordinator` drop `--coordinator`, put
`--dangerously-bypass-approvals-and-sandbox` first (a caller `--yolo` folds into it, never
stacks) unless the caller states a sandbox, approval or profile policy, which is kept as given,
default `-c agents.max_concurrent_threads_per_session=8` unless the caller sets
that key, and hand the rest to `unimatrix-codex-launch.main`. That launcher owns the EM model
(`select_model` also sets COORDINATOR_CODEX_EXPECTED_MODEL), the daemon, and the exec: on
Windows a console-inheriting `subprocess.call` with no timeout, on POSIX the daemon then
`execv`. On a POSIX terminal a TUI launch (not exec, login or the other launcher non-TUI
subcommands) runs that launcher as the child of the shared status-bar pty, so the launcher's
exec and host pid are unchanged; Windows and non-terminal launches keep the direct call. This
file adds no `--model`, holds no inbox, and maps no session id: mail arrives
through the SessionStart peers.json binding and the footer id through the Stop hook.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

BYPASS = "--dangerously-bypass-approvals-and-sandbox"
_BYPASS_SPELLINGS = frozenset({BYPASS, "--yolo"})
CONCURRENCY_KEY = "agents.max_concurrent_threads_per_session"
CONCURRENCY_DEFAULT = f"{CONCURRENCY_KEY}=8"


def strip_coordinator(argv: list[str]) -> list[str]:
    """Drop `--coordinator`. The real codex binary does not know that flag."""
    return [arg for arg in argv if arg != "--coordinator"]


_POLICY_FLAGS = frozenset({"--sandbox", "--ask-for-approval", "--profile", "--full-auto"})
_POLICY_SHORT = ("-s", "-a", "-p")
_POLICY_CONFIG_KEYS = frozenset({"approval_policy", "profile", "permissions", "default_permissions"})


def _config_keys(options: list[str]) -> list[str]:
    """Dotted keys the caller's `-c`/`--config` options set."""
    keys = []
    for i, arg in enumerate(options):
        if arg in ("-c", "--config"):
            value = options[i + 1] if i + 1 < len(options) else ""
        elif arg.startswith("--config="):
            value = arg[len("--config="):]
        elif arg.startswith("-c") and not arg.startswith("--"):
            value = arg[2:].lstrip("=")
        else:
            continue
        keys.append(value.split("=", 1)[0].strip())
    return keys


def _sets_concurrency(options: list[str]) -> bool:
    """True when the caller's `-c`/`--config` options set the thread-concurrency key."""
    return CONCURRENCY_KEY in _config_keys(options)


def _has_explicit_policy(options: list[str]) -> bool:
    """True when the caller chose a sandbox, approval or profile, by flag or by config key."""
    for arg in options:
        if arg.split("=", 1)[0] in _POLICY_FLAGS or (arg.startswith(_POLICY_SHORT) and not arg.startswith("--")):
            return True
    return any(key in _POLICY_CONFIG_KEYS or key.startswith("sandbox_") for key in _config_keys(options))


def interactive_argv(binary: str, extra: list[str]) -> list[str]:
    """TUI launch: a default thread-concurrency override and, unless the caller chose a policy, bypass first."""
    option_end = extra.index("--") if "--" in extra else len(extra)
    explicit = _has_explicit_policy(extra[:option_end])
    kept = extra if explicit else [a for i, a in enumerate(extra) if i >= option_end or a not in _BYPASS_SPELLINGS]
    default = [] if _sets_concurrency(kept[:option_end]) else ["-c", CONCURRENCY_DEFAULT]
    return [binary, *([] if explicit else [BYPASS]), *default, *kept]


def load_launcher() -> ModuleType:
    """`unimatrix-codex-launch` from beside this script."""
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    spec = importlib.util.spec_from_file_location("unimatrix_codex_launch_coordinator",
                                                  here / "unimatrix-codex-launch.py")
    if spec is None or spec.loader is None:
        raise SystemExit("codex-coordinator: cannot load unimatrix-codex-launch.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def shows_tui(launcher: ModuleType, args: list[str]) -> bool:
    """False for the launcher's own non-TUI subcommands and always-embedded flags; `resume` and `fork` are TUIs."""
    option_end = args.index("--") if "--" in args else len(args)
    if any(arg in launcher._ALWAYS_EMBEDDED for arg in args[:option_end]):
        return False
    return launcher.first_positional(args) not in launcher._NON_INTERACTIVE


def run_under_bar(launcher: ModuleType, args: list[str]) -> int | None:
    """Run the launcher as the child of the shared status-bar pty (POSIX terminal TUI launches only).

    None means nothing was started and the caller keeps today's path."""
    if os.name == "nt" or not shows_tui(launcher, args):
        return None
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    try:
        from _unimatrix import pty_bar, status_bar_line
    except ImportError:
        return None
    pty_bar.drop_owned()
    command = [sys.executable, str(here / "unimatrix-codex-launch.py"), *args]
    return pty_bar.run_with_bar(command, lambda pid: status_bar_line.line_for_pid("codex", pid))


def main(argv: list[str] | None = None) -> int:
    argv = strip_coordinator(list(sys.argv[1:] if argv is None else argv))
    if argv in (["--help"], ["-h"]):
        print(__doc__)
        return 0
    args = interactive_argv("codex", argv)[1:]
    launcher = load_launcher()
    code = run_under_bar(launcher, args)
    return launcher.main(args) if code is None else code


if __name__ == "__main__":
    raise SystemExit(main())
