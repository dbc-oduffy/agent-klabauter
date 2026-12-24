"""Helpers for tests that drive a composed workflow script under node.

Linux caps a single argv or environment string at MAX_ARG_STRLEN (128 KiB), and a composed script
exceeds it. The program therefore goes on stdin (`node -`) and large payloads travel as files whose
path is passed in the environment."""

from __future__ import annotations

import os
import tempfile

_made: list[str] = []


def release_payload_files() -> None:
    """Unlink every file `payload_file` made since the last release (the conftest autouse fixture
    calls it per test: an atexit hook runs after the session's managed-temp leak check)."""
    while _made:
        try:
            os.unlink(_made.pop())
        except OSError:
            pass


def payload_file(text: str) -> str:
    """Path of a temp file holding `text` (utf-8); removed when the calling test ends."""
    fd, path = tempfile.mkstemp(suffix=".txt")
    _made.append(path)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    return path


GATE_SLOT = "gate_slot_filled_by_run"


def slot_gate(monkeypatch) -> None:
    """Compose with the in-process gate verdict left as a slot `fill_gate` fills before the script runs."""
    from coordinator_core.ops.dispatch_emit import ask_compose

    monkeypatch.setattr(ask_compose, "compose_time_gate_reply", lambda *a, **k: {GATE_SLOT: True})


def fill_gate(script: str, gate: dict, run_id: str = "run-1", sizing_path: str | None = None) -> str:
    """`script` with the `slot_gate` slot replaced by `gate` (the verdict a compose-time gate would have baked in)."""
    import json

    full = {**({"sizing_path": sizing_path} if sizing_path else {}), **gate, "run_id": run_id}
    slot = {GATE_SLOT: True}
    for seps in ((",", ":"), (", ", ": ")):
        script = script.replace(json.dumps(slot, separators=seps), json.dumps(full, separators=seps, sort_keys=True))
    return script


def literal_script_text(monkeypatch) -> None:
    """Lift the overflow-minify and runner byte caps so a composed script keeps its source spelling for text assertions."""
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)


def ledger_declarations(script: str, *, judged: bool) -> str:
    """Keep the verification slices on the same PM ids and rules as the emitted script."""
    helpers = ["const _pmVerbatimIds =", "const _rememberPM ="]
    if judged:
        helpers.extend(["let _didJudge =", "const _heldForJudge =", "const _rawJR =", "const _judgeRules ="])
    lines = script.splitlines()
    return "".join(next(line for line in lines if line.strip().startswith(helper)) + "\n" for helper in helpers)
