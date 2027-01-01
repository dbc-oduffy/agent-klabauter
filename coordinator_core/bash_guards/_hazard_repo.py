"""Identify the meta repo and fleet repos without loading the dispatch guards."""

from __future__ import annotations

import os
from typing import List, Optional


def _meta_repo_root() -> Optional[str]:
    """Resolve the ~/.claude meta-repo root path (the guard's original,
    unwidened scope), or ``None`` if it cannot be resolved (e.g. no ``HOME``
    in the environment) -- callers treat ``None`` as "this half of the
    discriminator did not match," never as an error to propagate."""
    try:
        return os.path.realpath(os.path.join(os.path.expanduser("~"), ".claude"))
    except OSError:
        return None


def _hazard_registry_repo_roots() -> List[str]:
    """Every non-empty ``repos.*`` value in the machine-local fleet
    registry (``registry.local.toml`` merged over ``registry.toml``, same
    two-file precedence as ``machine_resolver.registry_get`` -- see that
    module for the registry-directory resolution ladder, including its
    ``MACHINE_LOCAL_REGISTRY_DIR`` test-isolation override). These are the
    fleet sibling repos THIS machine knows about -- an OSS-consumer install
    has no such registry, so this returns ``[]`` there, not a guess.

    Fails open: any exception reading/parsing the registry (missing
    settings home, malformed TOML, an unreadable file) returns ``[]``
    rather than raising -- an unresolvable registry can only narrow what
    counts as a hazard repo, never turn an unrelated command into a deny.
    """
    try:
        from coordinator_core import machine_resolver

        reg_dir = machine_resolver.registry_dir()
        roots: List[str] = []
        for fname in ("registry.local.toml", "registry.toml"):
            flat = machine_resolver.load_flat_registry_file(reg_dir / fname)
            for key, val in flat.items():
                if key.startswith("repos.") and val:
                    roots.append(str(val))
        return roots
    except Exception:  # noqa: BLE001 -- fail-open by design, see docstring
        return []


def _paths_match(a: str, b: str) -> bool:
    """``os.path.samefile`` when both paths exist on disk (matches real
    inodes across symlinks/mount points), falling back to a normalized
    string comparison when either side cannot be ``stat``-ed (a registry
    entry pointing at a path that no longer exists on this machine, etc.).
    Mirrors the pre-widening samefile-with-string-fallback shape this guard
    already used for its ~/.claude comparison."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _is_hazard_repo(git_root: str, *, meta_root=_meta_repo_root, registry_roots=_hazard_registry_repo_roots,
                    paths_match=_paths_match) -> bool:
    """The hazard discriminator: True iff ``git_root`` is a repo where a
    blanket ``git add -A`` can plausibly sweep a CONCURRENT session's
    in-flight edits into this commit -- the ~/.claude meta-repo (the origin
    incident's own repo), or any repo this machine's fleet registry
    (``repos.*``) tracks (agent-klabauter, coordinator-content-repo, and every other
    sibling repo on this machine -- see ``_hazard_registry_repo_roots``).
    An arbitrary OSS-consumer repo has neither property, so this returns
    False there and the guard stays a no-op -- restoring the load-bearing
    percolation property the 2026-07-31 all-repo widening (``2d6bca4e``)
    destroyed.

    FAILS OPEN: wrapped in a blanket ``except Exception`` -- ANY failure
    classifying ``git_root`` (a broken ``HOME``, an unreadable settings
    home, a registry read raising something ``_hazard_registry_repo_roots``
    itself did not anticipate) returns False, i.e. "not a hazard repo," so
    ``check_blanket_git_add`` ALLOWS rather than denies. A guard that denies
    when it cannot classify is exactly the defect this discriminator
    replaces -- unlike the pre-2026-07-31 gate's IMPLICIT fail-open (a
    ``samefile`` ``OSError`` fell through to a plain string-equality
    fallback, never to a deny), this is now an explicit, load-bearing
    contract of the function.
    """
    try:
        meta = meta_root()
        if meta is not None and paths_match(git_root, meta):
            return True
        for root in registry_roots():
            if paths_match(git_root, root):
                return True
        return False
    except Exception:  # noqa: BLE001 -- fail-open by design, see docstring
        return False
