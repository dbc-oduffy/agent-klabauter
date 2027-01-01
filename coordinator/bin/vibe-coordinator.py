#!/usr/bin/env python3
"""Coordinator parent for a Mistral `vibe` session, on the agy-coordinator pattern.

Bare `vibe` is unchanged. `vibe-coordinator` and `coordinator-vibe` are the
parent: they drop a leading `--coordinator`, add the coordinator EM defaults
(frontier model and thinking level from `coordinator_core.agent_pipe.model_tiers`),
and `os.execvp` straight into `vibe` on POSIX so TTY/child-process invariants
hold. Coordinator sessions default to auto-approval, plus `--trust` when the handbrake is off
(`_launch_defaults.handbrake_off`; Vibe has no level above auto-approve), and the mistral EM effort
(high; PM ruling 2026-12-02 — zai-glm reasoning levels are low/high/max).
Explicit caller settings take precedence.

Headless is one turn: `vibe -p TEXT` with `--output json` (flag name verified
against `vibe -h`: `--output <OUTPUT>`, possible values text|json|streaming).

The EM model is the engine id translated to a Vibe alias (ENGINE_ID_TO_VIBE_ALIAS).
When the readable catalog under `$VIBE_HOME` (default `~/.vibe`) does not serve that
alias for this plan, the shim prints one stderr line and passes `VIBE_COORDINATOR_MODEL`
as `--model`, or no `--model` when that variable is unset.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

BAR_OWNED_ENV = "COORDINATOR_STATUS_BAR_OWNED"


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


def vibe_binary() -> str:
    found = shutil.which("vibe")
    if not found:
        raise SystemExit("vibe-coordinator: vibe is not on PATH")
    return found


def strip_coordinator(argv: list[str]) -> list[str]:
    """Drop `--coordinator`. The real vibe binary does not know that flag."""
    return [arg for arg in argv if arg != "--coordinator"]


ENGINE_ID_TO_VIBE_ALIAS = {"mistral-large-4": "mistral-large-4-0"}


def _catalog_serves(alias: str) -> bool:
    """True unless a readable catalog lists `alias` as absent or plan-restricted. Never raises."""
    try:
        home = os.environ.get("VIBE_HOME") or str(Path.home() / ".vibe")
        cache = json.loads((Path(home) / "model_catalog_cache.json").read_text(encoding="utf-8"))
        newest = max(
            (e for e in cache.values() if isinstance(e, dict)),
            key=lambda e: e.get("stored_at_timestamp") or 0,
        )
        models = newest["payload"]["models"]
        if not isinstance(models, list) or not models:
            return True
        matches = [
            m for m in models
            if isinstance(m, dict) and (m.get("id") == alias or alias in (m.get("aliases") or ()))
        ]
        if not matches:
            return False
        return any(not (m.get("requires") or {}).get("kind") for m in matches)
    except Exception:
        return True


def _plan_model_flags() -> list[str]:
    from coordinator_core.agent_pipe.model_tiers import resolve_mistral_model

    # Catalog auto-upgrade (PM ruling 2026-12-02): newest non-flash zai-glm the vibe
    # catalog serves, else the pin, which equals the mistral em tier cell in model-tiers.json.
    engine_id = resolve_mistral_model()
    alias = ENGINE_ID_TO_VIBE_ALIAS.get(engine_id, engine_id)
    if _catalog_serves(alias):
        return ["--model", alias]
    override = os.environ.get("VIBE_COORDINATOR_MODEL")
    print(
        f"vibe-coordinator: {alias} is not served on this plan; "
        + (f"using VIBE_COORDINATOR_MODEL={override}" if override else "passing no --model"),
        file=sys.stderr,
    )
    return ["--model", override] if override else []


def _engine_cc_invoke() -> ModuleType:
    """The `cc_invoke` module with the engine on sys.path; raises when either cannot load."""
    _lib = str(Path(__file__).resolve().parent / "lib")
    if _lib not in sys.path:
        sys.path.insert(0, _lib)
    import cc_invoke

    cc_invoke.ensure_engine_on_path(__file__)
    return cc_invoke


def _mint_session(session_id: str) -> None:
    """Register `session_id` in the engine's session registry; never raises."""
    try:
        cc_invoke = _engine_cc_invoke()
        result = cc_invoke.cc_invoke(
            "session_baton.mint",
            {"session_id": session_id, "initialize": True, "cwd": os.getcwd()},
            os.getcwd(),
        )
        if isinstance(result, dict) and (result.get("exit_code") or result.get("error")):
            print(f"vibe-coordinator: session mint refused: {result.get('error') or result}", file=sys.stderr)
    except Exception as exc:
        print(f"vibe-coordinator: session mint skipped: {exc}", file=sys.stderr)


def _stamp_identity() -> None:
    """Export COORDINATOR_AGENT_SESSION/VENDOR for the interactive launch, then mint the session.

    invariant: an existing COORDINATOR_AGENT_SESSION is kept; the minted key is the canonical id the resolver returns.
    """
    import uuid

    raw = os.environ.get("COORDINATOR_AGENT_SESSION", "").strip() or str(uuid.uuid4())
    os.environ["COORDINATOR_AGENT_SESSION"] = raw
    os.environ.setdefault("COORDINATOR_AGENT_VENDOR", "vibe")
    canonical = raw
    try:
        _engine_cc_invoke()
        from coordinator_core.session.core import canonical_session_env_value

        canonical = canonical_session_env_value("COORDINATOR_AGENT_SESSION", raw)
    except Exception as exc:
        print(f"vibe-coordinator: session mint skipped: {exc}", file=sys.stderr)
        return
    _mint_session(canonical)


def _plan_flags(extra: list[str]) -> list[str]:
    """Plan-role model and thinking level, unless the caller already set them.

    The catalogue lives in coordinator_core. A copy of this file launched outside the
    repo keeps the CLI default rather than inventing an id.
    """
    try:
        _engine_cc_invoke()
        from coordinator_core.agent_pipe import model_tiers  # noqa: F401
    except Exception:
        return []
    flags: list[str] = []
    if not any(a in ("--model", "-m") or a.startswith("--model=") for a in extra):
        flags += _plan_model_flags()
    if not any(a == "--thinking" or a.startswith("--thinking=") for a in extra):
        from coordinator_core.agent_pipe.model_tiers import effort_for_role

        flags += ["--thinking", effort_for_role("mistral", "em")]
    return flags


AUTO_APPROVE = "--auto-approve"


def _explicit_policy(extra: list[str]) -> bool:
    return any(
        a == "--approval-policy" or a.startswith("--approval-policy=")
        or a in (AUTO_APPROVE, "--yolo", "--smart-approve")
        for a in extra
    )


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


def _permission_flags(extra: list[str]) -> list[str]:
    if _explicit_policy(extra):
        return []
    return [AUTO_APPROVE, *(["--trust"] if "--trust" not in extra and _handbrake_off() else [])]


def _without_auto_approve(extra: list[str]) -> list[str]:
    return [a for a in extra if a not in (AUTO_APPROVE, "--yolo")]


def _resumes(extra: list[str]) -> bool:
    return any(a in ("-c", "--continue", "--resume") or a.startswith("--resume=") for a in extra)


def interactive_argv(binary: str, extra: list[str]) -> list[str]:
    """Interactive launch. Extra args are the caller's.

    external-constraint: Vibe refuses --model and --thinking on a resumed session.
    """
    plan = [] if _resumes(extra) else _plan_flags(extra)
    return [binary, *_permission_flags(extra), *plan, *extra]


def headless_argv(binary: str, text: str, extra: list[str] | None = None) -> list[str]:
    """One headless turn (`-p TEXT`)."""
    rest = _without_auto_approve(list(extra or ()))
    fmt_flags = (
        [] if any(a == "--output" or a.startswith("--output=") for a in rest)
        else ["--output", "json"]
    )
    return [binary, *_permission_flags(rest), *_plan_flags(rest), "-p", text, *fmt_flags, *rest]


def _redirected_streams() -> dict:
    """Standard streams redirected to a real handle, keyed for subprocess; the rest are inherited."""
    streams = {}
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        try:
            if stream is not None and not stream.isatty():
                stream.fileno()
                streams[name] = stream
        except (ValueError, OSError, AttributeError):
            continue
    return streams


def _on_terminal() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (ValueError, AttributeError):
        return False


def _spawn_admission() -> ModuleType:
    """The `_unimatrix.spawn_admission` module, with this script's directory on sys.path."""
    here = os.path.dirname(os.path.realpath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    from _unimatrix import spawn_admission

    return spawn_admission


def start_status_follower() -> bool:
    """Start the one detached status follower for this launch; False (and nothing started) without a terminal.

    invariant: the follower is a sibling of Vibe, never its parent, and its failure never delays the launch.
    """
    if not _on_terminal():
        return False
    companion = os.path.join(os.path.dirname(os.path.realpath(__file__)), "vibe-status-companion.py")
    kwargs: dict = {}
    follower_flags = 0
    if os.name == "nt":
        follower_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)  # popup-intentional-last-resort: the follower shares Vibe's console
    else:
        kwargs["process_group"] = 0
    try:
        spawn_admission = _spawn_admission()
        admission = spawn_admission.admit_before_spawn("unimatrix-vibe-status-follower", 0.25)
        if not admission.admitted:
            return False
        follower = subprocess.Popen(
            [_python(), companion,"--owner-pid", str(os.getpid()), "--follow-tty"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=follower_flags, **kwargs,
        )
        spawn_admission.register_spawn(admission, follower)
    except Exception:
        return False
    return True


def run_under_bar(argv: list[str]) -> int | None:
    """Run Vibe under the shared terminal bar with the companion's status line.

    Return None when preflight prevents launch.
    """
    os.environ.pop(BAR_OWNED_ENV, None)
    if os.name == "nt" and os.path.splitext(argv[0])[1].lower() in (".cmd", ".bat"):
        return None
    try:
        here = os.path.dirname(os.path.realpath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        from _unimatrix import pty_bar, status_bar_line
        import importlib.util

        host = pty_bar
        if os.name == "nt":
            from _unimatrix import conpty_bar

            host = conpty_bar
        spec = importlib.util.spec_from_file_location("vibe_status_companion", os.path.join(here, "vibe-status-companion.py"))
        companion = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(companion)
    except (ImportError, OSError, AttributeError, SyntaxError):
        return None

    def line_for(pid: int) -> str:
        return status_bar_line.line_for_pid("mistral", pid, render=companion.status_line)

    return host.run_with_bar(argv, line_for)


VIBE_EFFORT_ENV = "COORDINATOR_VIBE_EFFORT"


def thinking_level(argv: list[str]) -> str | None:
    """The level of the last `--thinking <level>` / `--thinking=<level>` in `argv`, else None."""
    level = None
    for i, arg in enumerate(argv):
        if arg == "--thinking" and i + 1 < len(argv):
            level = argv[i + 1]
        elif arg.startswith("--thinking="):
            level = arg.partition("=")[2]
    return level or None


def exec_vibe(argv: list[str], *, interactive: bool = False) -> int:
    """Use the shared bar on interactive launches and preserve the direct launch fallback.

    Exports the `--thinking` level as `COORDINATOR_VIBE_EFFORT`: Vibe does not save it, and the status companion reads it.

    Admission is reserved under this pid; on POSIX `os.execvp` keeps the pid, so the reservation lasts for the
    vibe session and is reaped with it. The pty path admits only when `run_under_bar` runs, and then returns
    before this reservation.
    """
    if (level := thinking_level(argv)) is not None:
        os.environ[VIBE_EFFORT_ENV] = level
    follower_started = False
    if interactive:
        proxied = run_under_bar(argv)
        if proxied is not None:
            return proxied
    spawn_admission = _spawn_admission()
    admission = spawn_admission.admit_before_spawn("vibe-coordinator-session", 1.5)
    if not admission.admitted:
        print(f"vibe-coordinator: not admitted: {admission.reason}", file=sys.stderr)
        return 1
    if interactive:
        follower_started = start_status_follower()
    if follower_started:
        os.environ[BAR_OWNED_ENV] = "1"
    spawn_admission.register_spawn(admission, os.getpid())
    try:
        if os.name != "nt":
            os.execvp(argv[0], argv)
        return subprocess.run(argv, creationflags=0, **_redirected_streams()).returncode  # popup-intentional-last-resort: vibe shares the invoking console
    finally:
        spawn_admission.release_spawn(admission, os.getpid())
        if follower_started:
            os.environ.pop(BAR_OWNED_ENV, None)


def main(argv: list[str] | None = None) -> int:
    args = strip_coordinator(list(sys.argv[1:] if argv is None else argv))
    for i, arg in enumerate(args):
        if arg in ("-p", "--prompt"):
            if i + 1 >= len(args):
                raise SystemExit("vibe-coordinator: -p needs the prompt text")
            prompt = args[i + 1]
            rest = args[:i] + args[i + 2 :]
            return exec_vibe(headless_argv(vibe_binary(), prompt, rest))
        if arg.startswith("--prompt="):
            prompt = arg[len("--prompt=") :]
            rest = args[:i] + args[i + 1 :]
            return exec_vibe(headless_argv(vibe_binary(), prompt, rest))
        if arg == "--prompt-file" or arg.startswith("--prompt-file="):
            return exec_vibe(interactive_argv(vibe_binary(), args))
    binary = vibe_binary()
    _stamp_identity()
    return exec_vibe(interactive_argv(binary, args), interactive=True)


if __name__ == "__main__":
    raise SystemExit(main())
