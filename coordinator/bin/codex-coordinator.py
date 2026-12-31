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

`--login NAME` starts Codex under that login, `--login auto` under the one with most allowance left
(`subscription-allowance logins` lists them). Without it the login is Codex's own, or the default set there.

Use `--check-hosted-thread` in an existing hosted chat to verify its native
SessionStart binding. The check returns JSON and exits 0 for a bound EM.
"""

from __future__ import annotations

import importlib.util
import json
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


def take_login(argv: list[str]) -> list[str]:
    """Drop `--login NAME|auto` and point this launch at that login's home."""
    root = Path(__file__).resolve().parents[2]
    if (root / "coordinator_core").is_dir() and str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from coordinator_core.subscriptions import login_choice
    except ImportError as exc:
        if any(arg == "--login" or arg.startswith("--login=") for arg in argv):
            raise SystemExit(f"codex-coordinator: --login needs a newer engine: {exc}") from exc
        return argv
    return login_choice.apply("codex", argv, "codex-coordinator")


def check_hosted_thread() -> int:
    """Report the caller's existing, live Codex EM binding without enrolling a session."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    from lib.cc_invoke import ensure_engine_on_path

    ensure_engine_on_path(__file__)
    from coordinator_core.session import host_session_registry
    from coordinator_core.session.agent_role import explicit_worker_marker

    env = os.environ
    native_id = env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID")
    sid = None
    if explicit_worker_marker(env) or env.get("COORDINATOR_PARENT_SESSION_ID"):
        status = "worker"
    elif not native_id:
        status = "missing-thread"
    elif not (thread := host_session_registry.codex_thread_for_session(native_id, os.getpid())):
        status = "unverified-thread"
    elif (caller := env.get("COORDINATOR_SESSION_ID")) and caller.lower() != thread:
        status = "caller-mismatch"
    else:
        row = host_session_registry.lookup(thread) or {}
        if (row.get("provider") == "codex" and row.get("role") == "em"
                and not row.get("agent_id") and not row.get("parent_session_id")):
            sid = thread
        status = "bound" if sid else "not-em"
    print(json.dumps({"status": status, "session_id": sid}))
    return 0 if sid else 1


def main(argv: list[str] | None = None) -> int:
    argv = strip_coordinator(list(sys.argv[1:] if argv is None else argv))
    if argv in (["--help"], ["-h"]):
        print(__doc__)
        return 0
    if argv == ["--check-hosted-thread"]:
        return check_hosted_thread()
    os.environ.pop("COORDINATOR_STATUS_BAR_OWNED", None)
    launcher = load_launcher()
    argv = take_login(argv)
    args = interactive_argv("codex", argv, resuming=launcher.is_resume(argv))[1:]
    return launcher.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
