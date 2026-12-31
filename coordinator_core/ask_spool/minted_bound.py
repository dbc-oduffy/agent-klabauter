"""A nested tool-gate refusal halts the outer fire and clears its minted marker (`halt_on_tool_gate_refusal`).
Stat and JSON reads only: no git, no subprocess."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional


def _spool_index(root: Path) -> dict:
    """`{run_id: (spool_id, header, path)}` over the `.minted` spool entries within the sweep lookback window; empty when unreadable."""
    from coordinator_core.ask_spool import drain, record

    found: dict = {}
    try:
        now = time.time()
        with os.scandir(record.spool_dir(str(root))) as it:
            for e in it:
                if not e.name.endswith(record.MINTED_SUFFIX):
                    continue
                if now - e.stat().st_mtime > drain.MINTED_SWEEP_LOOKBACK_SECONDS:
                    continue
                try:
                    header, _ = record.read_entry(e.path)
                except (OSError, ValueError):
                    continue
                rid = header.get("run_id")
                if isinstance(rid, str) and rid not in found:
                    found[rid] = (e.name[: -len(record.MINTED_SUFFIX)], header, e.path)
    except OSError:
        return {}
    return found


HALT_TOOL_GATE_REFUSED = "tool_gate_refused"
#: Outward exit code of a fire whose nested tool gate refused.
TOOL_GATE_REFUSED_EXIT = 1


def tool_gate_refusal(gate: object) -> Optional[dict]:
    """The typed infrastructure refusal record of a tool-gate result that returned `ok: false`; None for any other result.

    A gate result carrying a typed `refusal` (missing launcher, its paths, the install remedy) is returned as is; an
    `ok: false` result with none yields a record whose message is the gate's own `message`/`error`/`advisory` text."""
    if not isinstance(gate, dict) or gate.get("ok") is not False:
        return None
    typed = gate.get("refusal")
    if isinstance(typed, dict) and typed.get("kind") == "infrastructure_refusal":
        return typed
    text = next((gate[k] for k in ("message", "error", "advisory") if isinstance(gate.get(k), str) and gate[k]), "")
    return {
        "kind": "infrastructure_refusal",
        "reason": "tool_gate_failed",
        "launchers": [],
        "remedy": "",
        "settings_home_selection": gate.get("settings_home_selection", ""),
        "message": text or "the tool gate returned ok:false with no detail",
    }


def _clear_minted(root: Path, run_id: str) -> None:
    """Drop the run's `.minted` spool entry and live token record so no minted marker outlives the halt; never raises."""
    try:
        entry = _spool_index(root).get(run_id)
        if entry is not None:
            os.unlink(entry[2])
    except OSError:
        pass
    try:
        from coordinator_core.ops.dispatch_emit import run_token

        run_token.consume(root, run_id)
    except Exception:  # noqa: BLE001 - the halt marker already ends the run
        pass


def halt_on_tool_gate_refusal(
    root: Path, run_id: str, gate: object, *, sizing_rel: Optional[str] = None, leg: str = "tool-gate"
) -> Optional[dict]:
    """Turn a nested tool-gate `ok: false` into the outer fire's outcome; None when `gate` did not refuse.

    Lands `halted.json` (kind `HALT_TOOL_GATE_REFUSED`, reason = the typed refusal's message, nested-refusal evidence
    `leg`/`exit_code`/`committed`/`reply`), stamps the run stage `halted` and clears the minted spool entry and token.
    Returns `{status: "halted", exit_code, refusal, halted_by}`: `exit_code` is nonzero for the fire to exit with and
    `halted_by` is the shape `returned_halt.land_returned_halt` accepts. Shared by every fire that runs the tool gate."""
    refusal = tool_gate_refusal(gate)
    if refusal is None:
        return None
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    root = Path(root)
    message = str(refusal.get("message", ""))
    evidence = {"leg": leg, "exit_code": TOOL_GATE_REFUSED_EXIT, "committed": False, "reply": message}
    halted_run.write_halt_marker(
        ask_contract.record_dir(root, run_id),
        halted=HALT_TOOL_GATE_REFUSED,
        sizing_rel=sizing_rel,
        reason=message,
        nested_refusal=evidence,
    )
    _clear_minted(root, run_id)
    return {
        "status": "halted",
        "exit_code": TOOL_GATE_REFUSED_EXIT,
        "refusal": refusal,
        "halted_by": {"halted": HALT_TOOL_GATE_REFUSED, "reason": message, **evidence},
    }
