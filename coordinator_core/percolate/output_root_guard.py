"""Refuses a projection output root that equals or contains a registered source repo root.

Entry guard for every percolate/clean-mirror write path: call `refuse_source_root(target)` before the
first write. A target strictly inside a repo, or under the coordinator temp root, is allowed.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from pathlib import Path

_LOG = logging.getLogger(__name__)


class SourceRootTargetError(ValueError):
    """The output root equals or contains a registered source repo root.

    `caller_facing_validation` is the duck-type marker `ipc._handler_exception_error` reads, so the
    message reaches the wire instead of a bare `-32603 Internal error: ValueError`.
    """

    caller_facing_validation = True


def _normal(path: str | Path) -> Path:
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:
        resolved = Path(path).expanduser()
    return Path(os.path.normcase(str(resolved)))


def refuse_source_root(target: str | Path, *, roots: Iterable[str | Path] | None = None) -> None:
    """Raise `SourceRootTargetError` when `target` resolves equal to, or to an ancestor of, a registered root.

    `roots` defaults to `fleet_repo_roots().values()`. An empty default registry allows the target and
    logs a warning (DR-402: a guard that cannot run allows, and says so); a registry that fails to load
    (`fleet_repo_roots` swallows the error and returns `{}`) is indistinguishable from an empty one and also allows.
    """
    if roots is None:
        from coordinator_core.install.rag_fleet_registration import fleet_repo_roots

        roots = list(fleet_repo_roots().values())
        if not roots:
            _LOG.warning(
                "output_root_guard: no registered repo roots resolved; refuse_source_root allows %s unchecked",
                target,
            )
            return
    norm_target = _normal(target)
    for root in roots:
        norm_root = _normal(root)
        if norm_target == norm_root:
            relation = "equals"
        elif norm_target in norm_root.parents:
            relation = "contains"
        else:
            continue
        raise SourceRootTargetError(
            f"SourceRootTargetError: output root {Path(target)} {relation} registered source repo root {Path(root)}"
        )
