"""Shared predicate for the drive-root and home new-top-level-entry guards.

Underscore-prefixed so `engine._discover_guards` skips it. Stdlib plus the path seam in
`bash_guards._write_bump_sink_shapes`; spawns nothing, never walks a directory, costs one
`os.path.lexists`; the session-exemption read (registry, holder liveness) runs only once a target would flag. A shell-parsed target set cannot see writes made inside a script, an
interpreter body or `xargs` (DR-258), so this is a speedbump and the Stop-time leg stays the backstop.
"""

from __future__ import annotations

import os
from typing import Any, Mapping, Optional, Tuple

from coordinator_core.bash_guards import _write_bump_sink_shapes as _sinks
from coordinator_core.bash_guards._rewrite_support import _override
from coordinator_core.write_guards._home_root import home_roots

OVERRIDE_KEY = "COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR"
_ROOTS_KEY = "COORDINATOR_DRIVE_ROOTS"


def configured_drive_roots(env: Optional[Mapping[str, str]] = None) -> Tuple[str, ...]:
    """`COORDINATOR_DRIVE_ROOTS` split on `os.pathsep`, or `()` when unset.

    `env` is the caller's mapping; `os.environ` is read only when the caller passes none.
    """
    source = os.environ if env is None else env
    raw = source.get(_ROOTS_KEY) or ""
    return tuple(r for r in raw.split(os.pathsep) if r)


def is_checkout_or_link(path: str) -> bool:
    """True for a symlink, a junction, or a directory holding `.git`."""
    try:
        if os.path.islink(path) or getattr(os.path, "isjunction", lambda _p: False)(path):
            return True
        return os.path.exists(os.path.join(path, ".git"))
    except OSError:
        return False


def override_active(payload: Optional[Mapping[str, Any]]) -> bool:
    """True when the caller's env (`payload["env"]` first, ambient `os.environ` as fallback) sets the override to 1."""
    return _override(OVERRIDE_KEY, payload=payload if isinstance(payload, dict) else None)


def is_subagent_payload(payload: Any) -> bool:
    """True when the PreToolUse payload carries a non-empty `agent_id` (a subagent); a payload without one is the main session.

    Reads the payload field only: no env, cwd, role marker or session id.
    """
    if not isinstance(payload, dict):
        return False
    value = payload.get("agent_id", "")
    if value is None:
        return False
    return isinstance(value, bool) or bool(str(value))


def deny_reason(name: str) -> str:
    """Refusal text: the entry's leaf name only (no absolute path, no override key) plus the alternative."""
    return (
        f"DENY: '{name}' would be a new top-level folder on a drive root or in the home dir. "
        "Instead: write under <repo>/scratch/ (tests: tmp_path)."
    )


def _first_below(nt, np: str, nn: str, root: str) -> Optional[Tuple[str, str]]:
    """(root as spelled in `np`, first component below it) when `nn` is strictly under `root`, else None."""
    sep = nt.sep
    base = root if root.endswith(sep) else root + sep
    if len(nn) <= len(base) or not nn.startswith(base):
        return None
    rest = np[len(base):]
    name = rest.split(sep, 1)[0]
    return (np[: len(base)], name) if name else None


def new_top_level_entry(
    target: str,
    cwd: Optional[str],
    *,
    bare_slash_is_drive_root: bool = False,
    env: Optional[Mapping[str, str]] = None,
    interpreter: bool = False,
) -> Optional[str]:
    """Leaf name of the new drive-root or home top-level entry `target` would create, else None.

    A target directly under home is the home-root pair's case and returns None here. Fails open.
    `interpreter=True` (a Windows-native interpreter resolves `/x/...` on the cwd drive, MSYS does
    not) also judges the cwd-drive reading `<cwd drive>:\\x\\...` and flags either reading.
    """
    hit = _new_top_level_entry(
        target, cwd, bare_slash_is_drive_root=bare_slash_is_drive_root, env=env
    )
    if hit or not interpreter:
        return hit
    try:
        alt = _sinks.cwd_drive_reading(target, cwd)
        if alt is None:
            return None
        return _new_top_level_entry(alt, cwd, bare_slash_is_drive_root=False, env=env)
    except Exception:
        return None


def _new_top_level_entry(
    target: str,
    cwd: Optional[str],
    *,
    bare_slash_is_drive_root: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    try:
        if not target or not target.strip():
            return None
        target = target.strip()
        nt = _sinks._native_path()
        windows = _sinks._host_is_windows()
        base_cwd = cwd or ""
        if (
            windows
            and bare_slash_is_drive_root
            and target.startswith("/")
            and not target.startswith("//")
            and _sinks.translate_msys_path(target) is None
        ):
            cwd_native = _sinks.translate_msys_path(base_cwd) if base_cwd else None
            drive = nt.splitdrive(cwd_native or "")[0]
            if not drive or drive.startswith("\\\\"):
                return None
            target = drive + "\\" + target.lstrip("/")
        resolved = _sinks.resolve_relative(base_cwd, target)
        if not resolved or not nt.isabs(resolved):
            return None
        np = nt.normpath(resolved)
        nn = nt.normcase(np)

        for home in home_roots(env):
            hit = _first_below(nt, np, nn, nt.normcase(nt.normpath(home)))
            if hit is None:
                continue
            root, name = hit
            if nn[len(root):] == nt.normcase(name):
                return None
            if os.path.lexists(nt.join(root, name)) or _cwd_is_exempt_session(cwd):
                return None
            return name

        configured = configured_drive_roots(env)
        if configured:
            for r in configured:
                hit = _first_below(nt, np, nn, nt.normcase(nt.normpath(r)))
                if hit is not None:
                    break
            else:
                return None
        else:
            drive, tail = nt.splitdrive(np)
            if drive.startswith("\\\\") or (windows and not drive):
                return None
            hit = _first_below(nt, np, nn, nt.normcase(drive + nt.sep))
            if hit is None:
                return None
        root, name = hit
        cand = nt.join(root, name)
        if os.path.lexists(cand) or _is_pinned_general_work(nt, cand) or _cwd_is_exempt_session(cwd):
            return None
        return name
    except Exception:
        return None


def _cwd_is_exempt_session(cwd: Optional[str]) -> bool:
    """True when `cwd` is at or under the general-work root, the Group EM home or the live Group EM holder's root; unset or unreadable exempts nothing."""
    if not cwd:
        return False
    try:
        from coordinator_core.group_em import gem_home
        from coordinator_core.session import general_work_scope

        if general_work_scope.in_general_work_session(cwd):
            return True
        root = gem_home.gem_root()
        return (bool(root) and gem_home.contains(root, cwd)) or gem_home.is_home(cwd)
    except Exception:
        return False


def _is_pinned_general_work(nt, cand: str) -> bool:
    """True when `cand` is the pinned general-work root or an ancestor of it. Reads the registry only on the would-flag path; unset or unreadable exempts nothing."""
    from coordinator_core.session import general_work_scope

    pinned = general_work_scope.general_work_root()
    if not pinned:
        return False
    pn = nt.normcase(nt.normpath(pinned))
    cn = nt.normcase(nt.normpath(cand))
    return pn == cn or pn.startswith(cn + nt.sep)
