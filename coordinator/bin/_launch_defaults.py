"""The launchers' one reader of the installer's "take off the handbrake" answer.

`launch_handbrake` in `coordinator-identity.yaml` (the Claude config dir) is `yes` or `no`; `handbrake_off()` is
True when the coordinator launchers start their host in its bypass mode. No recorded answer means bypass on an
author box and auto-approve on every other box. A flag the caller passes is each launcher's own business and
always wins. Contract: coordinator-content-repo `coordinator/docs/wiki/non-claude-workers/launch-defaults.md`.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

KEY = "launch_handbrake"
LAUNCH_EFFORT = "medium"
_LINE = re.compile(r"^launch_handbrake:[ \t]*['\"]?([^'\"\s#]*)", re.MULTILINE)


def identity_file() -> Path:
    """Where `install.write_identity_file` puts the identity file."""
    config = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if config:
        return Path(config) / "coordinator-identity.yaml"
    home = os.environ.get("CLAUDE_HOME", "").strip()
    return (Path(home) if home else Path.home()) / ".claude" / "coordinator-identity.yaml"


def _author_box() -> bool:
    lib = str(Path(__file__).resolve().parent / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import cc_invoke

    cc_invoke.ensure_engine_on_path(__file__)
    from coordinator_core.machine_profile import machine_profile

    return machine_profile() == "author"


def handbrake_off() -> bool:
    """True only for a recorded yes, or for no recorded answer on an author box.

    invariant: an unreadable file, an unknown value or an unreadable machine profile reads as handbrake on."""
    try:
        text = identity_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except (OSError, ValueError):
        return False
    found = _LINE.search(text)
    if found:
        return found.group(1).lower() in ("yes", "true")
    try:
        return _author_box()
    except Exception:
        return False
