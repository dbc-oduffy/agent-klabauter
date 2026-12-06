"""The edit-guarded predicate: the only set a row footprint may block a write on.

A path outside a row's footprint is never refused for that reason alone; only a doctrine surface is.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from coordinator_core.write_guards import _doctrine_edit_sentinel, _gem_doctrine_carve_out


def is_edit_guarded(path: str, root: Optional[Path] = None) -> Optional[str]:
    """The guarded-surface label for ``path``, else None for an ordinary code or doc path.

    A relative ``path`` resolves against ``root`` (the cwd when None). The label is the
    ``doctrine_surface`` label, or ``"doctrine"`` when the basename is in ``DOCTRINE_BASENAMES``.
    """
    if not path or not isinstance(path, str):
        return None
    abs_path = path if os.path.isabs(path) else os.path.join(str(root) if root else os.getcwd(), path)
    abs_path = os.path.abspath(abs_path)
    surface = _gem_doctrine_carve_out.doctrine_surface(abs_path)
    if surface:
        return surface
    if os.path.basename(abs_path) in _doctrine_edit_sentinel.DOCTRINE_BASENAMES:
        return "doctrine"
    return None
