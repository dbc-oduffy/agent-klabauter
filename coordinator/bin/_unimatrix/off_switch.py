from __future__ import annotations

import os
from pathlib import Path


def marker() -> Path:
    env = os.environ.get("COORDINATOR_SETTINGS_HOME")
    base = Path(os.environ.get("CLAUDE_HOME") or Path.home())
    new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
    if env:
        stale = new.exists() and os.path.normcase(os.path.normpath(env)) == os.path.normcase(os.path.normpath(str(legacy)))
        home = new if stale else Path(env)
    else:
        home = legacy if legacy.exists() and not new.exists() else new
    return home / "unimatrix" / "DISABLED"


def is_off() -> bool:
    return marker().exists()
