"""Shared predicate for the drive-root and home new-top-level-entry guards.

Underscore-prefixed so `engine._discover_guards` skips it. Stdlib plus the path seam in
`bash_guards._write_bump_sink_shapes`; spawns nothing, never walks a directory, costs one
`os.path.lexists`; the exemption reads (settings registry) run only once a target would flag. A shell-parsed target set cannot see writes made inside a script, an
interpreter body or `xargs` (DR-258), so this is a speedbump and the Stop-time leg stays the backstop.
"""

from __future__ import annotations

import os
import re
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


_HOME_KEY_RE = re.compile(r"(?:paths\.[^.]+_root|(?:stores|external_workspaces)\.[^.]+\.path)\Z")


def documented_homes() -> Tuple[str, ...]:
    """invariant: the one list of documented homes; extend `_HOME_KEY_RE`, never add a second list."""
    from coordinator_core import machine_resolver as mr

    keys: set = set()
    for reg_dir in mr.registry_dirs_checked():
        concerns: list = []
        for fname in mr.REGISTRY_LAYER_FILES:
            try:
                data = mr._load_toml(reg_dir / fname)
                keys.update(mr._flatten(data))
                named = data.get("concerns")
                concerns += [str(c) for c in named] if isinstance(named, list) else []
            except Exception:
                continue
        for concern in concerns:
            for fname in (f"{concern}.toml", f"{concern}.local.toml"):
                try:
                    keys.update(mr._flatten_concern(concern, mr._load_toml(reg_dir / fname)))
                except Exception:
                    continue
    homes = []
    with mr.registry_call_scope():
        for key in sorted(k for k in keys if _HOME_KEY_RE.match(k)):
            value = os.path.expanduser(mr.registry_get(key) or "")
            if os.path.isabs(value):
                homes.append(value)
    return tuple(homes)


def is_documented_home(nt, path: str, homes: Optional[Tuple[str, ...]] = None) -> bool:
    """True when the top-level entry `path` is or holds a documented home. Unreadable exempts nothing.

    trap: do not also exempt what lies inside a home; a home set to a drive root would switch the guard off.
    """
    try:
        cand = nt.normcase(nt.normpath(path))
        for home in documented_homes() if homes is None else homes:
            other = nt.normcase(nt.normpath(home))
            if other == cand or other.startswith(cand + nt.sep):
                return True
    except Exception:
        return False
    return False


_KEY_WORDS = {
    "paths.scratch_root": frozenset({"scratch", "tmp", "temp", "staging"}),
    "paths.build_root": frozenset({"build", "builds", "cook", "cooked", "bake", "dist"}),
    "paths.durable_root": frozenset({"durable", "archive", "store", "data", "dataset"}),
    "paths.tools_root": frozenset({"tool", "tools", "weights"}),
}
_WORD_SPLIT_RE = re.compile(r"[-_. ]+")


def documented_key_for(name: str) -> Optional[str]:
    """The documented root key a path part's words point at (first known word wins), else None."""
    for word in _WORD_SPLIT_RE.split(name.lower()):
        for key, words in _KEY_WORDS.items():
            if word in words:
                return key
    return None


def deny_reason(name: str) -> str:
    """Refusal text: the entry's leaf name only (no absolute path, no override key) plus the alternative."""
    key = documented_key_for(name)
    if key == "paths.durable_root":
        offer = "write under `paths.durable_root`, in <repo>/."
    elif key == "paths.tools_root":
        offer = "install under `paths.tools_root`, in <tool>/."
    elif key:
        offer = f"write under <repo>/scratch/ (tests: tmp_path), or `{key}` in <repo>/."
    else:
        offer = (
            "write under <repo>/scratch/ (tests: tmp_path), or in <repo>/ under `paths.scratch_root` (throwaway), "
            "`paths.build_root` (builds), `paths.durable_root` (keep) or `paths.tools_root` (tools). None fits: add `paths.<category>_root` "
            "(subagents ask the EM)."
        )
    return f"DENY: '{name}' would be a new top-level folder on a drive root or in the home dir. Instead: {offer}"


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
            cand = nt.join(root, name)
            if os.path.lexists(cand) or is_documented_home(nt, cand) or in_general_work_cwd(cwd):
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
        if (
            os.path.lexists(cand)
            or is_documented_home(nt, cand)
            or _is_pinned_general_work(nt, cand)
            or in_general_work_cwd(cwd)
        ):
            return None
        return name
    except Exception:
        return None


def in_general_work_cwd(cwd: Optional[str]) -> bool:
    """True when `cwd` is at or under the general-work root, which may create a top-level folder; unset or unreadable exempts nothing."""
    if not cwd:
        return False
    try:
        from coordinator_core.session import general_work_scope

        return general_work_scope.in_general_work_session(cwd)
    except Exception:
        return False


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
