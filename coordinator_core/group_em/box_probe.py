"""Box capability probe: what this machine can run, recorded in box.json beside its identity.

Zero subprocess calls -- stdlib, ``host_sampler.avail_mb`` (the one memory reader) and ``gpu_sample`` (NVML
in-process). ``gpu`` holds the static device rows only: live utilisation lives in the capacity record.
Leaf module like ``box_registry``.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.group_em import box_registry, gpu_sample
from coordinator_core.telemetry import host_sampler


def _ram_mb() -> Optional[int]:
    """Total physical RAM in MiB; None when the platform will not say."""
    return host_sampler.avail_mb()[1]


def _has_ue() -> bool:
    """True when an Unreal root env var names an existing dir, or an editor binary is on PATH."""
    for var in ("UE_ROOT", "UNREAL_ENGINE_ROOT"):
        root = os.environ.get(var)
        if root and os.path.isdir(root):
            return True
    return any(shutil.which(name) is not None for name in ("UnrealEditor", "UnrealEditor-Cmd"))


def probe() -> dict:
    """This machine's capability record.

    Fields: os, arch, cpu_count, ram_mb, python, gpu, has_p4 and has_ue (flat
    booleans so ``placement.satisfies`` can require ``{"has_ue": True}``). ``gpu`` is
    ``{"devices": [{name, vram_total_mib, unified}]}`` or ``{"unavailable": <reason>}``.
    """
    return {
        "os": platform.system(),
        "arch": platform.machine(),
        "cpu_count": os.cpu_count(),
        "ram_mb": _ram_mb(),
        "python": platform.python_version(),
        "gpu": gpu_sample.static_rows(gpu_sample.sample()),
        "has_p4": shutil.which("p4") is not None,
        "has_ue": _has_ue(),
    }


def stored_capability(home: Optional[Path] = None) -> Optional[dict]:
    """The non-empty ``capability`` dict already in ``<home>/state/group-em/box.json``; None when
    absent, empty or unreadable (an empty record makes the register op probe afresh).

    Read-only: never mints an identity and never probes.
    """
    try:
        with open(box_registry._identity_path(home), "r", encoding="utf-8") as fh:
            record = json.loads(fh.read())
    except (OSError, ValueError):
        return None
    cap = record.get("capability") if isinstance(record, dict) else None
    return cap if isinstance(cap, dict) and cap else None


def write_capability(home: Optional[Path] = None) -> dict:
    """Merge ``probe()`` into ``<home>/state/group-em/box.json`` as ``capability``; returns the record.

    Mints the identity first when absent, and keeps every other key of the file. The record always carries the
    box id; a file that cannot be opened raises its OSError and stays as it is.
    """
    home = Path(home) if home is not None else settings_home()
    box_id = box_registry.ensure_identity(home)
    path = box_registry._identity_path(home)
    record = {**(box_registry._read_identity(path)[1] or {}), "box_id": box_id, "capability": probe()}
    box_registry._write(path, record)
    return record


def _main() -> int:
    print(json.dumps(write_capability(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_main())
