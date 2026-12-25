#!/usr/bin/env python3
"""Launch codex as a coordinator EM, leaving bare `codex` unchanged.

`coordinator-codex` and `codex-coordinator` drop `--coordinator`, put
`--dangerously-bypass-approvals-and-sandbox` first when the handbrake is off
(`_launch_defaults.handbrake_off`) or the caller passes `--yolo` (which folds into it, never
stacks), and `--approve-for-me` first otherwise, unless the caller states a sandbox, approval or profile policy, which is kept as given,
and hand the rest to `unimatrix-codex-launch.main`. That launcher owns the thread-concurrency
cap (the caller's `-c agents.max_concurrent_threads_per_session=N` or its default of 8).
An interactive Windows TUI attaches to the loopback app-server for its launch directory by default.
Attached launches use the app-server's cap. Embedded and non-terminal launches pass the cap to the client.
The launcher owns EM model and reasoning effort defaults and app-server or embedded routing.
It invokes Codex through `execv` on POSIX and a console-inheriting `subprocess.call` on Windows.
Codex draws its native footer on both platforms. Mail arrives through the
SessionStart peers.json binding and the footer id through the Stop hook.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

BYPASS = "--dangerously-bypass-approvals-and-sandbox"
AUTO_APPROVE = "--approve-for-me"
_BYPASS_SPELLINGS = frozenset({BYPASS, "--yolo"})


def strip_coordinator(argv: list[str]) -> list[str]:
    """Drop `--coordinator`. The real codex binary does not know that flag."""
    return [arg for arg in argv if arg != "--coordinator"]


_POLICY_FLAGS = frozenset({"--sandbox", "--ask-for-approval", "--profile", "--full-auto", AUTO_APPROVE})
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


def _has_explicit_policy(options: list[str]) -> bool:
    """True when the caller chose a sandbox, approval or profile, by flag or by config key."""
    for arg in options:
        if arg.split("=", 1)[0] in _POLICY_FLAGS or (arg.startswith(_POLICY_SHORT) and not arg.startswith("--")):
            return True
    return any(key in _POLICY_CONFIG_KEYS or key.startswith("sandbox_") for key in _config_keys(options))


def _handbrake_off() -> bool:
    """The installer's handbrake answer; a copy of this file without `_launch_defaults.py` beside it reads as handbrake on."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        from _launch_defaults import handbrake_off
    except ImportError:
        return False
    return handbrake_off()


def interactive_argv(binary: str, extra: list[str], resuming: bool = False) -> list[str]:
    """TUI launch: unless the caller chose a policy, bypass or auto-approve first; no concurrency `-c` (the launcher owns it).

    external-constraint: resuming drops every bypass spelling and adds no permission flag; codex exits on a permission override when resuming."""
    option_end = extra.index("--") if "--" in extra else len(extra)
    explicit = _has_explicit_policy(extra[:option_end])
    kept = extra if explicit else [a for i, a in enumerate(extra) if i >= option_end or a not in _BYPASS_SPELLINGS]
    if explicit or resuming:
        return [binary, *kept]
    bypass = any(a in _BYPASS_SPELLINGS for a in extra[:option_end]) or _handbrake_off()
    return [binary, BYPASS if bypass else AUTO_APPROVE, *kept]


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


def main(argv: list[str] | None = None) -> int:
    argv = strip_coordinator(list(sys.argv[1:] if argv is None else argv))
    if argv in (["--help"], ["-h"]):
        print(__doc__)
        return 0
    os.environ.pop("COORDINATOR_STATUS_BAR_OWNED", None)
    launcher = load_launcher()
    args = interactive_argv("codex", argv, resuming=launcher.is_resume(argv))[1:]
    return launcher.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
