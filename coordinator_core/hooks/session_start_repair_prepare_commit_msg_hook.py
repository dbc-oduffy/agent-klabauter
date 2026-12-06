"""coordinator_core.hooks.session_start_repair_prepare_commit_msg_hook —
SessionStart(startup-only) op: self-heals a stale `SCRIPT=` path in the native
git `prepare-commit-msg` hook this session's repo already has installed.

Arrival note (W4-C10, docs/plans/2026-09-18-doe-holds-no-scripts.md): ported
from coordinator-content-repo
`coordinator/hooks/scripts/session-start-repair-prepare-commit-msg-hook.py`.
The installed `.git/hooks/prepare-commit-msg` shim hardcodes an absolute
`SCRIPT=` path to `coordinator/bin/coordinator-prepare-commit-msg`, resolved
at install time; a shim installed before the 2026-07-22 executable-surface
migration points at a doctrine-repo location the file no longer occupies, and
silently never stamps `Session-Id:`/`Deliverable-Id:` trailers thereafter.
This op repairs the SCRIPT path in place when it can find a candidate that
does resolve.

ADAPTATION (class 1): DoE's `_git_hooks_dir`/repo-root resolution shelled out
to `git rev-parse --git-path hooks` / `git rev-parse --show-toplevel`. This
port uses the engine's own zero-spawn primitives instead —
`coordinator_core.git.repo_root.git_dir`/`show_toplevel` — falling through to
the identical `git rev-parse` subprocess only when the zero-spawn walk cannot
resolve (mirrors those primitives' own documented fallback contract). The
`resolve_agent_klabauter_root()` rung DoE's `_engine_root` provided is replaced with
`coordinator_core.engine_root.coordinator_engine_root()` — the resolver this
op is already running inside of; both name the same tree this process's own
`coordinator_core` package was imported from.

Op contract: `params` is unused — every path is resolved from `os.getcwd()`,
matching the source script's own cwd-based (never `__file__`-based)
resolution, since the repo being repaired is whichever repo the invoking
session's process is running in, not this engine's own tree. Fail-open at
every step: never touches a hook file it does not recognize as its own shim
(`_SHIM_MARKER` gate), and only rewrites when none of the shim's current
candidates resolve AND a replacement candidate does.

Negative-spec:
    Does NOT touch a `.git/hooks/prepare-commit-msg` file lacking the
    `coordinator coordinator-prepare-commit-msg hook` marker line.
    Does NOT rewrite a shim whose existing SCRIPT already resolves to a file
    on disk — read-only touched (one stat per candidate) on a healthy shim.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C10
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PureWindowsPath

from coordinator_core.git.repo_root import git_dir as _git_dir, show_toplevel
from coordinator_core.git.run import run_git
from coordinator_core.hooks._envelope import no_advisory
from coordinator_core.ipc import register_op

_SHIM_MARKER = "coordinator coordinator-prepare-commit-msg hook"
_SCRIPT_RELATIVE = "coordinator/bin/coordinator-prepare-commit-msg"


def _git_hooks_dir(cwd: str) -> str:
    try:
        gd = _git_dir(cwd)
    except Exception:
        gd = None
    if gd:
        return str(Path(gd) / "hooks")
    result = run_git(["rev-parse", "--git-path", "hooks"], cwd=cwd)
    if result.returncode != 0:
        return ""
    out = result.stdout.strip()
    if not out:
        return ""
    out_path = Path(out)
    if not out_path.is_absolute():
        out_path = Path(cwd) / out_path
    return str(out_path)


def _candidate_script_paths(repo_root: str) -> "list[str]":
    candidates = [str(Path(repo_root) / _SCRIPT_RELATIVE)]

    try:
        from coordinator_core.content_root import read_content_root
        from coordinator_core.data_root import content_root_for

        content_root = content_root_for(read_content_root())
    except Exception:
        content_root = None
    if content_root is not None:
        candidates.append(str(content_root / Path(_SCRIPT_RELATIVE).relative_to("coordinator")))

    try:
        from coordinator_core.engine_root import coordinator_engine_root

        agent_klabauter_root = coordinator_engine_root()
    except Exception:
        agent_klabauter_root = None
    if agent_klabauter_root:
        candidates.append(str(Path(agent_klabauter_root) / _SCRIPT_RELATIVE))

    candidates.append(
        str(Path.home() / ".claude" / "plugins" / "coordinator-claude" / _SCRIPT_RELATIVE)
    )
    return candidates


def _first_existing(paths: "list[str]") -> str:
    for p in paths:
        try:
            if Path(p).is_file():
                return p
        except Exception:
            continue
    return ""


@register_op("hooks.session_start_repair_prepare_commit_msg_hook")
def _handler(params: dict, repo_root=None) -> dict:
    cwd = os.getcwd()

    hooks_dir = _git_hooks_dir(cwd)
    if not hooks_dir:
        return no_advisory()
    hook_path = Path(hooks_dir) / "prepare-commit-msg"

    try:
        if not hook_path.is_file():
            return no_advisory()
        text = hook_path.read_text(encoding="utf-8")
    except Exception:
        return no_advisory()

    if _SHIM_MARKER not in text:
        return no_advisory()

    try:
        this_repo_root = show_toplevel(cwd)
    except Exception:
        this_repo_root = None
    if not this_repo_root:
        return no_advisory()

    candidates = _candidate_script_paths(this_repo_root)

    existing_scripts = re.findall(r'SCRIPT="([^"]+)"', text)
    if any(_first_existing([p]) for p in existing_scripts):
        return no_advisory()

    replacement = _first_existing(candidates)
    if not replacement:
        return no_advisory()

    replacement = PureWindowsPath(replacement).as_posix()
    new_first_line_pattern = re.compile(r'SCRIPT="[^"]+"\n')
    new_text, count = new_first_line_pattern.subn(
        lambda _m: f'SCRIPT="{replacement}"\n', text, count=1
    )
    if count != 1:
        return no_advisory()

    try:
        hook_path.write_text(new_text, encoding="utf-8", newline="\n")
        current_mode = hook_path.stat().st_mode
        hook_path.chmod(current_mode | 0o111)
    except Exception:
        return no_advisory()

    return no_advisory()
