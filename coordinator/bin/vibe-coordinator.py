#!/usr/bin/env python3
"""Coordinator parent for a Mistral `vibe` session, on the agy-coordinator pattern.

Bare `vibe` is unchanged. `vibe-coordinator` and `coordinator-vibe` are the
parent: they drop a leading `--coordinator`, add the coordinator EM defaults
(frontier model and thinking level from `coordinator_core.agent_pipe.model_tiers`),
and `os.execvp` straight into `vibe` on POSIX so TTY/child-process invariants
hold. There is no `--dangerously-skip-permissions` equivalent: interactive runs
get no permission override, and a headless turn adds `--auto-approve` because
headless EM runs for agy/grok already bypass approvals.

Headless is one turn: `vibe -p TEXT` with `--output json` (flag name verified
against `vibe -h`: `--output <OUTPUT>`, possible values text|json|streaming).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def vibe_binary() -> str:
    found = shutil.which("vibe")
    if not found:
        raise SystemExit("vibe-coordinator: vibe is not on PATH")
    return found


def strip_coordinator(argv: list[str]) -> list[str]:
    """Drop `--coordinator`. The real vibe binary does not know that flag."""
    return [arg for arg in argv if arg != "--coordinator"]


def _plan_flags(extra: list[str]) -> list[str]:
    """Plan-role model and thinking level, unless the caller already set them.

    The catalogue lives in coordinator_core. A copy of this file launched outside the
    repo keeps the CLI default rather than inventing an id.
    """
    root = Path(__file__).resolve().parents[2]
    catalogue = root / "coordinator_core" / "agent_pipe" / "model_tiers.py"
    if catalogue.is_file() and str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from coordinator_core.agent_pipe.model_tiers import MISTRAL_EM_EFFORT, model_for_role
    except Exception:
        return []
    flags: list[str] = []
    if not any(a in ("--model", "-m") or a.startswith("--model=") for a in extra):
        flags += ["--model", model_for_role("mistral", "em")]
    if not any(a == "--thinking" or a.startswith("--thinking=") for a in extra):
        flags += ["--thinking", MISTRAL_EM_EFFORT]
    return flags


AUTO_APPROVE = "--auto-approve"


def _explicit_policy(extra: list[str]) -> bool:
    return any(
        a == "--approval-policy" or a.startswith("--approval-policy=")
        or a in (AUTO_APPROVE, "--yolo", "--smart-approve")
        for a in extra
    )


def _permission_flags(extra: list[str], headless: bool) -> list[str]:
    """`--auto-approve` on headless turns only; interactive runs stay default.

    A caller's explicit `--approval-policy`/`--auto-approve`/`--smart-approve` replaces
    it, never stacks on it.
    """
    if not headless or _explicit_policy(extra):
        return []
    return [AUTO_APPROVE]


def _without_auto_approve(extra: list[str]) -> list[str]:
    return [a for a in extra if a not in (AUTO_APPROVE, "--yolo")]


def interactive_argv(binary: str, extra: list[str]) -> list[str]:
    """Interactive launch. Extra args are the caller's."""
    return [binary, *_plan_flags(extra), *extra]


def headless_argv(binary: str, text: str, extra: list[str] | None = None) -> list[str]:
    """One headless turn (`-p TEXT`)."""
    rest = _without_auto_approve(list(extra or ()))
    fmt_flags = (
        [] if any(a == "--output" or a.startswith("--output=") for a in rest)
        else ["--output", "json"]
    )
    return [binary, *_permission_flags(rest, headless=True), *_plan_flags(rest), "-p", text, *fmt_flags, *rest]


def exec_vibe(argv: list[str]) -> int:
    """Replace this process with vibe on POSIX; run synchronously on Windows."""
    if os.name != "nt":
        os.execvp(argv[0], argv)
    return subprocess.run(argv).returncode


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
    return exec_vibe(interactive_argv(vibe_binary(), args))


if __name__ == "__main__":
    raise SystemExit(main())
