import json
import os

from coordinator_core.session import engine_route_state as ers


def _fire(base, name, mtime, receipt=None):
    fire = base / name
    (fire / "agents" / "1").mkdir(parents=True)
    (fire / "journal.jsonl").write_text("", encoding="utf-8")
    os.utime(fire / "journal.jsonl", (mtime, mtime))
    if receipt is not None:
        (fire / "agents" / "1" / "process.json").write_text(json.dumps(receipt), encoding="utf-8")


def test_only_the_newest_fires_are_read(tmp_path):
    base = tmp_path / "headless"
    for i in range(ers._RECENT_FIRES + 5):
        _fire(base, f"f{i:03d}", 1_000_000 + i, {"native_thread_id": f"t{i}"})
    found = ers._recent_headless_agent_files(base, "process.json")
    fires = {p.parent.parent.parent.name for p in found}
    assert len(fires) == ers._RECENT_FIRES
    assert "f000" not in fires and f"f{ers._RECENT_FIRES + 4:03d}" in fires


def test_a_live_fire_receipt_still_proves_the_worker(tmp_path):
    base = tmp_path / ".coordinator-local" / "coordinator-sessions" / "workflow-fires" / "headless"
    for i in range(40):
        _fire(base, f"old{i:03d}", 1_000_000 + i)
    _fire(base, "live", 2_000_000, {"native_thread_id": "worker-sid", "broker_root_session_id": "em-sid"})
    payload = {"session_id": "worker-sid", "cwd": str(tmp_path), "env": {}}
    assert ers.is_non_em_worker_payload(payload) is True
