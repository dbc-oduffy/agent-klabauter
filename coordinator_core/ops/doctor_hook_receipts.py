"""Doctor layer listing recent Codex hook failure receipts.

Reads the JSON receipts the hook runner writes under <settings_home>/hook-receipts/codex/; reads only,
spawns nothing. A listing, not a verdict: the layer is always ok. `doctor.run_doctor` imports this
module lazily to avoid an import cycle.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import List

from coordinator_core.ops.doctor import Finding, Layer

LAYER_NAME = "Codex hook failure receipts"
# invariant: equals hook_receipt.RECEIPT_SUBDIR (coordinator/bin is not importable here); a test pins the equality.
RECEIPT_SUBDIR = "hook-receipts/codex"
MAX_SHOWN = 10
_STDERR_PREVIEW = 120


def _describe(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as exc:
        return f"{path.name}: unreadable receipt ({type(exc).__name__})"
    stderr = " ".join(str(data.get("stderr_tail") or "").split())[:_STDERR_PREVIEW]
    parts = [
        str(data.get("ts", "?")),
        f"event={data.get('event', '?')}",
        f"exit={data.get('exit_code', '?')}",
        f"source={data.get('hook_source', '?')}",
        f"host={data.get('host', '?')}",
        f"executable={data.get('executable', '?')}",
    ]
    if stderr:
        parts.append(f"stderr={stderr}")
    return " ".join(parts)


def hook_receipts_layer() -> Layer:
    """ok, with one info finding per recent receipt (newest first, at most MAX_SHOWN)."""
    from coordinator_core._settings_home import settings_home

    try:
        directory = Path(settings_home()).joinpath(*RECEIPT_SUBDIR.split("/"))
    except RuntimeError as exc:
        return Layer(LAYER_NAME, "ok", [Finding("info", f"settings home not resolvable: {exc}")])
    try:
        files = sorted(
            (p for p in directory.iterdir() if p.suffix == ".json" and not p.name.startswith(".")),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        files = []
    if not files:
        return Layer(LAYER_NAME, "ok", [Finding("info", "no recent hook failure receipts")])
    findings: List[Finding] = [Finding("info", _describe(p)) for p in files[:MAX_SHOWN]]
    if len(files) > MAX_SHOWN:
        findings.append(Finding("info", f"{len(files) - MAX_SHOWN} older receipts not shown"))
    return Layer(LAYER_NAME, "ok", findings)
