"""coordinator_core.write_guards._doctrine_surface_paths -- the one protected-path
predicate the Edit/Write and Bash doctrine-surface guards share (DR-502).

``doctrine_surface_label(path)`` answers "is this path a doctrine surface?" with a
label or None. Surfaces: the DoE subtree table (``DOE_SUBTREES``, including the
``coordinator/templates/global-doctrine`` copies), every rules root (``rules_roots``),
and CLAUDE.md / AGENTS.md at any depth by exact case-folded basename. The derived live
copy ``<claude_config_dir>/CLAUDE.md`` is None: ``block_derived_global_doctrine_write`` owns it.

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
