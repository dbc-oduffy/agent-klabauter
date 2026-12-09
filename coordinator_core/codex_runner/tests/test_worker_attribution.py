"""Worker attribution/refusal records: both sides share one layout."""
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.codex_runner import worker_attribution as wa

TID = "11111111-1111-4111-8111-111111111111"


def _bin_module():
    path = Path(wa.__file__).resolve().parents[2] / "coordinator" / "bin"
    sys.path.insert(0, str(path))
    try:
        from _unimatrix import worker_records
        return worker_records
    finally:
        sys.path.remove(str(path))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture(params=["core", "bin"])
def side(request):
    return wa if request.param == "core" else _bin_module()


def test_env_keys():
    assert wa.RUN_ENV == "COORDINATOR_WORKFLOW_RUN_ID" and wa.ROW_ENV == "COORDINATOR_WORKFLOW_ROW_ID"


def test_roundtrip_by_thread_and_by_key(home, side):
    side.write_attribution(TID, "run-1", "C1", "parent-sid", pid=42, sid=7)
    rec = side.read_attribution(TID)
    assert rec["run_id"] == "run-1" and rec["row_id"] == "C1" and rec["pid"] == 42
    assert rec["parent_session_id"] == "parent-sid"
    assert side.read_attribution_for("run-1", "C1")["thread_id"] == TID
    assert side.read_attribution("22222222-2222-4222-8222-222222222222") is None


def test_cross_side_records_are_interchangeable(home):
    bin_side = _bin_module()
    wa.write_attribution(TID, "run-a", "C1", "p")
    assert bin_side.read_attribution_for("run-a", "C1")["thread_id"] == TID
    bin_side.write_attribution(None, "run-b", "C2", "p")
    assert wa.read_attribution_for("run-b", "C2")["thread_id"] is None
    wa.write_refusal("run-a", "C1", "no way to send")
    assert bin_side.read_refusal("run-a", "C1") == "no way to send"
    bin_side.write_refusal("run-b", "C2", "refused")
    assert wa.read_refusal("run-b", "C2") == "refused"


def test_absent_returns_none(home, side):
    assert side.read_refusal("run-x", "C9") is None
    assert side.read_attribution_for("run-x", "C9") is None
    assert side.read_attribution(TID) is None


def test_stale_record_is_none_and_pruned(home, side):
    path = side.write_attribution(TID, "run-old", "C1", "p")
    assert side.read_attribution_for("run-old", "C1", max_age_s=-1) is None
    assert side.read_attribution(TID, max_age_s=-1) is None
    side.write_refusal("run-old", "C1", "t")
    assert side.read_refusal("run-old", "C1", max_age_s=-1) is None
    time.sleep(0.01)
    side.write_attribution(None, "run-new", "C1", "p", max_age_s=0.001)
    assert not path.exists()


def test_run_dir_gone_is_none(home, side, tmp_path):
    run_dir = tmp_path / "rundir"
    run_dir.mkdir()
    side.write_attribution(TID, "run-d", "C1", "p", run_dir=run_dir)
    assert side.read_attribution_for("run-d", "C1") is not None
    run_dir.rmdir()
    assert side.read_attribution_for("run-d", "C1") is None


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "a" * 65, ".hidden", "x..y"])
def test_bad_slugs_refused(home, side, bad):
    with pytest.raises(side.WorkerRecordRefusal):
        side.write_refusal(bad, "C1", "t")
    with pytest.raises(side.WorkerRecordRefusal):
        side.read_refusal("run", bad)


def test_bad_thread_id_refused(home, side):
    with pytest.raises(side.WorkerRecordRefusal):
        side.write_attribution("not-a-uuid", "run", "C1", "p")


def test_missing_settings_home_names_env(tmp_path, monkeypatch, side):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "absent"))
    with pytest.raises(side.WorkerRecordRefusal, match="COORDINATOR_SETTINGS_HOME"):
        side.write_refusal("run", "C1", "t")


def test_clear_refusal_drops_prior_attempt_refusal(home):
    wa.write_refusal("run-c", "C1", "old refusal")
    assert wa.read_refusal("run-c", "C1") == "old refusal"
    wa.clear_refusal("run-c", "C1")
    assert wa.read_refusal("run-c", "C1") is None
    wa.clear_refusal("run-c", "C1")


def test_write_refusal_prunes_stale_refusals_and_keeps_fresh(home, side):
    import json
    old = side.write_refusal("run-old", "C1", "stale")
    data = json.loads(old.read_text(encoding="utf-8"))
    data["written_at"] = time.time() - side.DEFAULT_MAX_AGE_S - 60
    old.write_text(json.dumps(data), encoding="utf-8")
    fresh = side.write_refusal("run-fresh", "C2", "kept")
    assert not old.exists()
    assert fresh.exists() and side.read_refusal("run-fresh", "C2") == "kept"
