"""`dispatch.paused_runs` reads each spool entry once per change, however many runs it asks about."""

from __future__ import annotations

import json
import time

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import halt_pauses, unlanded_ask
from coordinator_core.ops.dispatch_emit.unlanded_ask_ledger import STATE_DIR, STATE_FILE

RUNS = [f"warp-2026-12-11-orphan-20261211T0000{i:02d}-aaaa{i:02d}" for i in range(12)]


def test_the_spool_is_parsed_once_for_every_run_asked_about(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    sizings = {}
    for run in RUNS:
        payload = json.dumps({"tool_input": {"args": {"resume_run_id": run}}}).encode()
        spool_id, _ = spool.spool_ask(
            str(tmp_path), payload, session_id="s", reason="unlanded-ask:x", header_extra={"recovery_event": {"delivery_id": run}}
        )
        assert spool.withdraw(str(tmp_path), spool_id, "gone", by="em")["withdrawn"]
        sizings[f"state/sizings/{run}.yaml"] = {"published": [run], "last_refire_at": time.time() - 300, "attempts": 1}
    path = tmp_path / STATE_DIR / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sizings": sizings}), encoding="utf-8")

    reads = []
    real = spool.read_entry
    monkeypatch.setattr(spool, "read_entry", lambda p: reads.append(p) or real(p))
    unlanded_ask._entry_cache.clear()
    halt_pauses._RECOVERY_ROW_CACHE.clear()
    rows = {r["run_id"]: r["cause"] for r in halt_pauses.paused_runs(tmp_path)["pauses"]}
    assert set(rows) == set(RUNS) and all(c.startswith("refire-withdrawn:") for c in rows.values())
    assert len(reads) == len(RUNS)
    halt_pauses.paused_runs(tmp_path)
    assert len(reads) == len(RUNS)
