"""Probe: DoE's `coordinator/bin` and `coordinator/lib` must mirror agent-klabauter's HEAD.

DoE byte-copies the files it ships from agent-klabauter with `setup/sync_bin_lib_from_agent_klabauter.py`. That script
owns the comparison and its `EXCEPTIONS` table; this probe loads it from the DoE clone and runs its
dry run, so there is no second rule here to disagree with it. Exit 1 lists each file that differs
and each stale exception. Exit 0 when in step, or with one `[skip]` line when there is nothing to
compare: no DoE clone, no sync script in it, or no agent-klabauter checkout registered.

The step id and CLI keep the name `check-bin-forwarders`; the files were thin forwarders until
2026-12-18.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import List, Optional, Tuple

from coordinator_core.plugin_health.forwarder_drift import _resolve_content_root

_PROG = "doe-bin-mirror"
SYNC_SCRIPT = "setup/sync_bin_lib_from_agent_klabauter.py"


def load_sync(content_root: Path) -> ModuleType:
    """DoE's sync script as a module, for its comparison only."""
    name = "_doe_sync_bin_lib_from_agent_klabauter"
    spec = importlib.util.spec_from_file_location(name, content_root / SYNC_SCRIPT)
    if spec is None or spec.loader is None:
        raise ImportError(f"no loader for {SYNC_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    # trap: @dataclass resolves annotations through sys.modules, so the module is there while it runs.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    # trap: `classify` also greps every agent-klabauter-only name out of the whole mirror, seconds of CPU for
    # a list that is advice and never drift.
    module.referenced_agent_klabauter_only = lambda *args, **kwargs: []
    return module


def run(*, content_root: Optional[Path] = None, agent_klabauter_root: Optional[Path] = None) -> Tuple[int, List[str]]:
    """Return (exit code, output lines). Nothing to compare yields rc 0 with a note."""
    content_root = content_root if content_root is not None else _resolve_content_root()
    if content_root is None or not (content_root / SYNC_SCRIPT).is_file():
        return 0, [f"[skip] {_PROG}: no DoE clone with {SYNC_SCRIPT} - nothing to check"]
    try:
        sync = load_sync(content_root)
        if agent_klabauter_root is None:
            try:
                agent_klabauter_root = sync.resolve_agent_klabauter_root(content_root)
            except sync.AgentKlabauterUnresolved as exc:
                return 0, [f"[skip] {_PROG}: {exc}"]
        report, _blobs = sync.classify(content_root, agent_klabauter_root)
        pending, stale = report.pending(), report.stale_exceptions
    except Exception as exc:
        # A comparison that did not run is not a clean one.
        return 1, [f"{_PROG}: the comparison did not run: {exc.__class__.__name__}: {exc}"]

    lines: List[str] = []
    if pending:
        lines.append(f"{len(pending)} DoE bin/lib file(s) differ from agent-klabauter HEAD:")
        lines += [f"  {path}" for path in pending]
        lines.append(f"  In the DoE clone run: python3 {SYNC_SCRIPT} --apply")
    if stale:
        lines.append(f"{len(stale)} stale EXCEPTIONS entr(y/ies) in DoE's {SYNC_SCRIPT}, delete:")
        lines += [f"  {path}" for path in stale]
    return (1 if lines else 0), lines


def main(argv: List[str]) -> int:
    del argv
    rc, lines = run()
    for line in lines:
        print(line, file=sys.stderr if rc else sys.stdout)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
