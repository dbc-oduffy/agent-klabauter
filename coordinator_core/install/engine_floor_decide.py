"""Run the plugin's `engine-floor-decide.py` once, so hooks find a stored verdict for the installed engine sha."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry

SCRIPT_NAME = "engine-floor-decide.py"
#: invariant: longer than the decider's own 30 second git limit.
TIMEOUT_SECS = 45.0

CLEAN = "clean"
WARNING = "warning"
SKIPPED = "skipped"


@dataclass(frozen=True)
class FloorDecision:
    """`status` is CLEAN, WARNING or SKIPPED; `line` is the decider's own line, or why there is none."""

    status: str
    line: str


def find_decider(content_root: str | Path) -> Path | None:
    """The decider under `<content_root>/coordinator/bin`, else `<content_root>/bin`, else None."""
    root = Path(content_root)
    for candidate in (root / "coordinator" / "bin" / SCRIPT_NAME, root / "bin" / SCRIPT_NAME):
        if candidate.is_file():
            return candidate
    return None


def _console_python(python: str) -> str:
    """trap: a `pythonw` child has no console, so each console program it starts opens a visible one."""
    exe = Path(python)
    if exe.name.lower() == "pythonw.exe":
        sibling = exe.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return str(python)


def decide_engine_floor(
    content_root: str | Path | None, python: str, *, timeout_s: float = TIMEOUT_SECS
) -> FloorDecision:
    """Run the decider found from `content_root` with `python`. Prints nothing and never raises.

    CLEAN only when the line's first word is `clean`. The child's stderr is discarded: a cold cache
    writes the very "indeterminate" notice there that this run removes."""
    try:
        if not content_root:
            return FloorDecision(SKIPPED, "engine floor not decided: no content root")
        script = find_decider(content_root)
        if script is None:
            return FloorDecision(SKIPPED, f"engine floor not decided: no {SCRIPT_NAME} under {content_root}")
        proc = subprocess.run(
            [_console_python(python), str(script)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    except subprocess.TimeoutExpired:
        return FloorDecision(WARNING, f"engine floor not decided: {SCRIPT_NAME} ran past {timeout_s:g}s")
    except Exception as exc:  # noqa: BLE001 -- an install or a roll never fails on this
        return FloorDecision(WARNING, f"engine floor not decided: {type(exc).__name__}: {exc}")
    if not lines:
        return FloorDecision(WARNING, f"engine floor not decided: {SCRIPT_NAME} printed nothing (exit {proc.returncode})")
    line = lines[-1]
    return FloorDecision(CLEAN if line.split()[0].rstrip(":") == CLEAN else WARNING, line)


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="engine-floor-decide",
    source_module="coordinator_core.install.engine_floor_decide",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings-home>/engine-floor-ancestry.json",
                    reason=(
                        "decide_engine_floor(): written by the plugin's engine-floor-decide.py, which this spawns: "
                        "one ancestry verdict per engine sha and floor."
                    ),
                ),
            ),
        ),
    ),
)
