"""`link_dir`: a directory link for tests that prove a delete does not follow one."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from coordinator_core.win_portability import no_console_creationflags


def link_dir(link: Path, target: Path) -> None:
    """Make `link` point at `target`: a junction on Windows (needs no privilege), a symlink elsewhere."""
    if sys.platform == "win32":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True, capture_output=True, **no_console_creationflags(),
        )
    else:
        link.symlink_to(target, target_is_directory=True)
