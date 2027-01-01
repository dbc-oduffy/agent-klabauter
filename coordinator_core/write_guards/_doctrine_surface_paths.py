"""coordinator_core.write_guards._doctrine_surface_paths -- the one protected-path
predicate the Edit/Write and Bash doctrine-surface guards share (DR-502).

``doctrine_surface_label(path)`` answers "is this path a doctrine surface?" with a
label or None. Surfaces: the DoE subtree table (``DOE_SUBTREES``, including the
``coordinator/templates/global-doctrine`` copies), every rules root (``rules_roots``),
and CLAUDE.md / AGENTS.md at any depth by exact case-folded basename. The derived live
copy ``<claude_config_dir>/CLAUDE.md`` is excluded. ``is_derived_live_copy`` identifies it for edit admission.

Pure and spawn-free: string work over realpaths, no walk, never raises. Imports no
bash_guards module, so a bash guard can import it without a cycle.
"""

from __future__ import annotations

import os
from typing import List, Optional

from coordinator_core._settings_home import claude_config_dir
from coordinator_core.content_root import read_content_root
from coordinator_core.write_guards._case_fold_path import casefold_path

DOE_SUBTREES = (
    ("global-doctrine", "global-doctrine"),
    ("coordinator/templates/global-doctrine", "template-global-doctrine"),
    ("coordinator/skills", "skills"),
    ("coordinator/commands", "commands"),
    ("coordinator/agents", "agents"),
    ("coordinator/hooks", "hooks"),
    ("coordinator/docs/wiki", "wiki"),
    ("coordinator/docs/decisions", "decisions"),
    ("docs/decisions", "decisions"),
)

DOCTRINE_FILE_BASENAMES = ("claude.md", "agents.md")

_content_root_memo: "list[Optional[str]]" = []


def content_root() -> Optional[str]:
    """The resolved content root, read once per process; None when unresolvable."""
    if not _content_root_memo:
        try:
            resolved = read_content_root() or None
        except Exception:
            resolved = None
        _content_root_memo.append(os.path.realpath(resolved) if resolved else None)
    return _content_root_memo[0]


def under(folded_path: str, root: str, *, resolve: bool = True) -> bool:
    """True when the case-folded ``folded_path`` lies strictly under ``root``;
    ``resolve=False`` for a ``root`` built on an already-realpathed base."""
    folded_root = casefold_path(os.path.realpath(root) if resolve else root).rstrip("/")
    return folded_path.startswith(folded_root + "/")


def rules_roots(root: Optional[str] = None, config_dir: Optional[str] = None) -> List[str]:
    """Every rules directory: ``<claude config>/rules``, ``~/.claude/rules`` and, when a content
    root resolves, ``<root>/global-doctrine/rules`` and ``<root>/coordinator/templates/global-doctrine/rules``."""
    roots: List[str] = []
    try:
        cfg = config_dir if config_dir is not None else str(claude_config_dir())
    except Exception:
        cfg = None
    if cfg:
        roots.append(os.path.join(cfg, "rules"))
    home = os.path.expanduser("~")
    if home and home != "~":
        roots.append(os.path.join(home, ".claude", "rules"))
    base = root if root is not None else content_root()
    if base:
        roots.append(os.path.join(base, "global-doctrine", "rules"))
        roots.append(os.path.join(base, "coordinator", "templates", "global-doctrine", "rules"))
    return roots


def doctrine_surface_label(path: str) -> Optional[str]:
    """The doctrine-surface label for ``path``, or None when it is not one."""
    try:
        if not path or not isinstance(path, str):
            return None
        real = os.path.realpath(path)
        folded = casefold_path(real)
        if folded.rsplit("/", 1)[-1] in DOCTRINE_FILE_BASENAMES:
            derived = casefold_path(os.path.realpath(os.path.join(str(claude_config_dir()), "CLAUDE.md")))
            if folded == derived:
                return None
            return "doctrine-file"
        root = content_root()
        if root:
            for rel, label in DOE_SUBTREES:
                if under(folded, os.path.join(root, *rel.split("/")), resolve=False):
                    return label
        for rules in rules_roots(root):
            if under(folded, rules):
                return "rules"
        return None
    except Exception:
        return None


DENY_LABELS = frozenset({"doctrine-file", "rules", "global-doctrine", "template-global-doctrine"})


def doctrine_deny_label(path: str) -> Optional[str]:
    """The label when ``path`` is a sentinel-gated surface (CLAUDE.md-class files, rules and the
    global-doctrine copies, DR-502); None for labelled-but-advisory subtrees and non-surfaces."""
    label = doctrine_surface_label(path)
    return label if label in DENY_LABELS else None


def _normalize(p: str) -> str:
    return p.replace("\\", "/").casefold()


def _home_candidates() -> List[str]:
    """Return HOME, USERPROFILE and tilde homes in lookup order."""
    homes: List[str] = []
    for env_key in ("HOME", "USERPROFILE"):
        val = os.environ.get(env_key, "")
        if val and val.strip():
            homes.append(val.strip())
    try:
        expanded = os.path.expanduser("~")
        if expanded and expanded != "~":
            homes.append(expanded)
    except Exception:
        pass

    seen = set()
    out: List[str] = []
    for h in homes:
        key = _normalize(h)
        if key not in seen:
            seen.add(key)
            out.append(h)
    return out


def _expand_tilde(file_path: str, home: str) -> str:
    if file_path in ("~", "~/", "~\\"):
        return home
    if file_path.startswith("~/") or file_path.startswith("~\\"):
        return home.rstrip("/\\") + "/" + file_path[2:]
    return file_path


def _derived_live_target_suffixes() -> List[str]:
    """The live CLAUDE.md can be anchored at any candidate home or configured explicitly."""
    targets: List[str] = []
    for home in _home_candidates():
        targets.append(_normalize(home.rstrip("/\\") + "/.claude/CLAUDE.md"))

    try:
        targets.append(_normalize(str(claude_config_dir()).rstrip("/\\") + "/CLAUDE.md"))
    except Exception:
        pass

    seen = set()
    out: List[str] = []
    for t in targets:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _live_copy_dir() -> Optional[str]:
    """Normalized ``<settings_home()>/global-doctrine/`` prefix (trailing slash), the
    refreshed live copy the host slots render from; None when the settings home is unresolvable."""
    try:
        from coordinator_core._settings_home import settings_home

        return _normalize(str(settings_home()).rstrip("/\\") + "/global-doctrine/")
    except Exception:
        return None


def is_derived_live_copy(file_path: str) -> bool:
    """Only the live CLAUDE.md and direct Markdown children of the live settings copy."""
    if not file_path:
        return False

    expanded = file_path
    if file_path.startswith("~"):
        homes = _home_candidates()
        if homes:
            expanded = _expand_tilde(file_path, homes[0])

    normalized = _normalize(expanded)
    if normalized in _derived_live_target_suffixes():
        return True
    live_dir = _live_copy_dir()
    if live_dir and normalized.startswith(live_dir):
        name = normalized[len(live_dir):]
        return name.endswith(".md") and "/" not in name and name != ".md"
    return False
