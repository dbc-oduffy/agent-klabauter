import json
import threading

from coordinator_core.ops.dispatch_emit import ask_contract as ac


def _stage(rd, **fields):
    rd.mkdir(parents=True)
    (rd / ac.RUN_STAGE_FILE).write_text(json.dumps({"stage": "staged", "phase": "executing", **fields}), encoding="utf-8")


def test_a_driver_recorded_while_the_deferred_heartbeat_is_mid_write_survives_it(tmp_path, monkeypatch):
    rd = tmp_path / "run"
    _stage(rd, last_activity_at="2026-01-01T00:00:00Z", driver_session_ids=["driver-b"])
    read_done, go = threading.Event(), threading.Event()
    real_read = ac._read_json_object

    def held_read(path):
        data = real_read(path)
        if threading.current_thread().name == "run-activity-heartbeat":
            read_done.set()
            go.wait(2.0)
        return data

    monkeypatch.setattr(ac, "_read_json_object", held_read)
    beat = ac.touch_run_activity_deferred(rd)
    assert beat is not None and read_done.wait(2.0)
    writer = threading.Thread(target=ac.record_driver_session_at, args=(rd, "driver-c"))
    writer.start()
    writer.join(0.3)
    go.set()
    beat.join(2.0)
    writer.join(2.0)

    data = json.loads((rd / ac.RUN_STAGE_FILE).read_text(encoding="utf-8"))
    assert data["driver_session_ids"] == ["driver-b", "driver-c"]
    assert data["last_activity_at"] != "2026-01-01T00:00:00Z"


def test_a_stage_written_while_the_deferred_heartbeat_is_mid_write_survives_it(tmp_path, monkeypatch):
    rd = tmp_path / "run"
    _stage(rd, last_activity_at="2026-01-01T00:00:00Z")
    read_done, go = threading.Event(), threading.Event()
    real_read = ac._read_json_object

    def held_read(path):
        data = real_read(path)
        if threading.current_thread().name == "run-activity-heartbeat":
            read_done.set()
            go.wait(2.0)
        return data

    monkeypatch.setattr(ac, "_read_json_object", held_read)
    beat = ac.touch_run_activity_deferred(rd)
    assert beat is not None and read_done.wait(2.0)
    writer = threading.Thread(target=ac.write_run_stage_at, args=(rd, "landed"))
    writer.start()
    writer.join(0.3)
    go.set()
    beat.join(2.0)
    writer.join(2.0)

    assert json.loads((rd / ac.RUN_STAGE_FILE).read_text(encoding="utf-8"))["stage"] == "landed"


def test_stamp_run_fire_locks_the_same_record_dir_as_the_record_path_writers(tmp_path):
    rd = ac.record_dir(tmp_path, "ask-20261210T000000-abcdef")
    _stage(rd)
    assert ac.stamp_run_fire(tmp_path, "ask-20261210T000000-abcdef", "fire-1") is True
    assert json.loads((rd / ac.RUN_STAGE_FILE).read_text(encoding="utf-8"))["fire_id"] == "fire-1"
