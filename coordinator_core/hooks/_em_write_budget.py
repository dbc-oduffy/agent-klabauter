"""
coordinator_core.hooks._em_write_budget — path classifiers for the EM write guards.

Read by `hooks.nudge_em_code_dispatch` and `hooks._em_post_fire`. The leaf imports neither of
them, nor `session.mode_resolution` or `session.fleet_mode`, directly or transitively:
`test_fleet_mode_reader_set` walks the import closure.
"""

from __future__ import annotations

import os
import re
import sys

from coordinator_core._settings_home import settings_home
from coordinator_core._path_contains import contains as _path_contains
from coordinator_core.session import general_work_scope, record_homes


def _bootstrap_dirs() -> list[str]:
    """Machine-config/bootstrap dirs, which are not product paths.

    The `$HOME`-rooted rungs are omitted when HOME is unset. `<settings-home>/bin` is resolved
    independently of HOME, via `settings_home()`, which has a Windows rung a bare `$HOME` read
    lacks; a resolution failure omits that rung and never raises. Matching is prefix-on-abspath,
    not realpath: a symlinked settings home is matched by the path as written.
    """
    dirs: list[str] = []

    try:
        dirs.append(str(settings_home() / "bin"))
    except (ValueError, RuntimeError, OSError):
        pass

    home = os.environ.get("HOME")
    if home:
        dirs.extend([
            os.path.join(home, ".local", "bin"),
            os.path.join(home, ".claude", "bin"),
            os.path.join(home, ".claude", "shell"),
        ])

    return dirs


def _is_under_bootstrap_dir(file_path: str) -> bool:
    abs_file = os.path.normcase(os.path.abspath(file_path))
    for d in _bootstrap_dirs():
        abs_dir = os.path.normcase(os.path.abspath(d))
        if abs_file == abs_dir or (abs_file + os.sep).startswith(abs_dir + os.sep):
            return True
    return False


def _is_outside_git_work_tree(file_path: str) -> bool:
    d = os.path.abspath(os.path.dirname(file_path))
    root = os.path.splitdrive(d)[0] + os.sep if os.name == "nt" else os.sep
    while True:
        try:
            if os.path.exists(os.path.join(d, ".git")):
                return False
        except OSError as exc:
            print(f"_em_write_budget: cannot stat {d}: {exc} (treating as not found)", file=sys.stderr)
        if d == root:
            break
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return True


def _is_under_general_work_root(file_path: str) -> bool:
    """Target is under the registry-declared `coordinator.general_work_root`; an unset or unreadable key exempts nothing."""
    root = general_work_scope.general_work_root()
    return bool(root) and _path_contains(root, file_path)


def _is_bootstrap_or_out_of_repo(file_path: str) -> bool:
    if _is_under_bootstrap_dir(file_path):
        return True
    if _is_outside_git_work_tree(file_path):
        return True
    return _is_under_general_work_root(file_path)


def _enclosing_repo_root(abs_path: str) -> str | None:
    """Nearest ancestor of `abs_path` holding `.git`, by stat walk (no git spawn); None when there is none."""
    d = os.path.dirname(abs_path)
    while True:
        try:
            if os.path.exists(os.path.join(d, ".git")):
                return d
        except OSError:
            return None
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _is_unexpanded_or_run_log(parts: list[str]) -> bool:
    """Recognize unresolved shell variables and files beneath a repo-relative run log directory."""
    variable = r"\$(?:[a-zA-Z_]\w*|\{[a-zA-Z_]\w*\})"
    if any(re.match(variable, part, re.ASCII) for part in parts if part.startswith("$")):
        return True
    return len(parts) > 4 and parts[:2] in (record_homes.home_rel("warp").split("/"), ["scratch", "warp"]) and parts[3] == "logs"


def _is_scratch_or_tmp(file_path: str) -> bool:
    """Recognize coordination scratch paths, using the enclosing repo as the path boundary."""
    import tempfile

    abs_path = os.path.abspath(file_path)
    root = _enclosing_repo_root(abs_path)
    below = os.path.relpath(abs_path, root) if root else abs_path
    parts = below.replace("\\", "/").split("/")
    if "scratch" in parts or (root is None and "scratchpad" in parts) or _is_unexpanded_or_run_log(parts):
        return True
    tmp = os.path.normcase(os.path.abspath(tempfile.gettempdir()))
    if (os.path.normcase(abs_path) + os.sep).startswith(tmp + os.sep):
        return True
    real_path = os.path.normcase(os.path.realpath(abs_path)) + os.sep
    return any(real_path.startswith(os.path.normcase(os.path.realpath(base)) + os.sep) for base in _scratch_bases(tempfile.gettempdir(), root))


def _scratch_bases(tmp_dir: str, repo_root: str | None = None) -> list[str]:
    """Non-repo scratch roots a hand write may target: the registry `paths.scratch_root` (else the
    managed Temp root) and the temp dir. Compared realpath-normalised, so a `/var` temp dir reached as
    `/private/var` still matches. A resolver error, or a registry root that is or contains `repo_root`,
    contributes only the temp dir."""
    bases = [tmp_dir]
    try:
        from coordinator_core import temp_layout

        base = str(temp_layout.scratch_root())
        real_base = os.path.normcase(os.path.realpath(base)) + os.sep
        if not (repo_root and (os.path.normcase(os.path.realpath(repo_root)) + os.sep).startswith(real_base)):
            bases.append(base)
    except Exception:
        pass
    return bases
