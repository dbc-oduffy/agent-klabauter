"""A fresh interpreter imports review_mint.execute_review and dispatch_emit.land_run cold, in either order."""

from __future__ import annotations

import subprocess
import sys

import pytest

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _import_cold(statement: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", statement],
        capture_output=True, text=True, timeout=120, creationflags=_NO_WINDOW,
    )


@pytest.mark.parametrize("statement", [
    "import coordinator_core.ops.review_mint.execute_review",
    "import coordinator_core.ops.dispatch_emit.land_run",
    "import coordinator_core.ops.dispatch_emit.land_run; import coordinator_core.ops.review_mint.execute_review",
    "import coordinator_core.ops.dispatch_emit.emit; import coordinator_core.ops.review_mint.execute_review",
])
def test_cold_import_has_no_cycle(statement: str) -> None:
    proc = _import_cold(statement)
    assert proc.returncode == 0, proc.stderr[-1500:]
