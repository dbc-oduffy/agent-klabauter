"""Worker settings scope for a headless claude worker: project settings plus the coordinator plugin only.

``resolve_worker_scope`` finds the installed coordinator plugin root through ``resolve_plugin_root`` and
returns the argv flags and env that launch a worker with ``--setting-sources project`` and
``claude_plugin_flags.plugin_dir_flags(<root>)``, so the plugin's own hooks (the guards) load natively while
user-level settings, rules and other plugins stay out. When the root does not resolve the scope is empty and carries an advisory: the worker launches
as before, never with project-only settings and no guards.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from coordinator_core.claude_plugin_flags import plugin_dir_flags
from coordinator_core.subagent_sandbox.plugin_root import resolve_plugin_root

__all__ = ["WORKER_SCOPE_ENV", "WorkerScope", "resolve_worker_scope"]

WORKER_SCOPE_ENV = "COORDINATOR_WORKER_SCOPE"

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkerScope:
    """Argv flags and child env to append for a scoped worker; both empty when no plugin root resolved.

    ``advisory`` is non-empty exactly when the scope is empty, and names why.
    """

    argv: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    advisory: str = ""
    plugin_root: Optional[Path] = None


def _empty(reason: str) -> WorkerScope:
    advisory = f"worker scope not applied: {reason}; launching with full settings sources"
    _LOG.warning(advisory)
    return WorkerScope(advisory=advisory)


def resolve_worker_scope(
    *,
    plugin_root_resolver: Callable[[], Optional[str]] = resolve_plugin_root,
) -> WorkerScope:
    """Return the scoped launch flags and env for the resolved plugin root, or an empty scope with an advisory."""
    root = plugin_root_resolver()
    if not root:
        return _empty("no coordinator plugin root resolved")
    plugin_root = Path(root)
    if not plugin_root.is_dir():
        return _empty(f"plugin root {plugin_root} is not a directory")
    return WorkerScope(
        argv=["--setting-sources", "project", *plugin_dir_flags(plugin_root)],
        env={WORKER_SCOPE_ENV: "1"},
        plugin_root=plugin_root,
    )
