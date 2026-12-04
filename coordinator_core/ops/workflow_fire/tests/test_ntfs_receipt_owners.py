import json
import os

import pytest

from coordinator_core.ops.workflow_fire import fire, ntfs_receipt_owners as owners
from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status


def test_unstable_inventory_is_not_certified(tmp_path, monkeypatch):
    snapshots = iter(({"fire.json": (1,)}, {"fire.json": (2,)},
                      {"fire.json": (2,)}, {"fire.json": (2,)}))
    monkeypatch.setattr(owners, "_snapshot", lambda _: next(snapshots))
    monkeypatch.setattr(owners, "_receipt_owner", lambda _: "owner")
    cache = owners._cache(tmp_path, create=True)
    assert not owners.prepare(tmp_path)
    assert not cache.entries
    assert owners.prepare(tmp_path)
    assert cache.entries == {"fire.json": ((2,), "owner")}


@pytest.mark.skipif(os.name != "nt", reason="native NTFS inventory")
def test_prepared_status_finds_old_writer_same_name_replacement(tmp_path, monkeypatch):
    registry = tmp_path / "fires"
    registry.mkdir()
    try:
        owners._snapshot(registry)
    except OSError as exc:
        if str(exc) == "NTFS receipt inventory unavailable":
            pytest.skip(str(exc))
        raise
    monkeypatch.setattr(fire, "_registry_dir", lambda _: registry)
    path = registry / "fire.json"
    record = {"fire_id": "fire", "run_id": "run", "state": "exited", "executor": "headless",
              "caller_session_id": "other", "registration_generation": "gen", "exit_code": 0}
    path.write_text(json.dumps(record), encoding="utf-8")
    assert scoped_session_run_status(tmp_path, "owner", "gen", None) is None
    assert owners.prepare(registry)
    assert owners.candidates(registry, "owner") == []

    def read(path):
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)

    seen = []
    full_read = fire._read_record

    def matched_read(path):
        seen.append(path.name)
        assert read(path)["caller_session_id"] == "owner"
        return full_read(path)

    monkeypatch.setattr(fire, "_read_record", matched_read)
    (registry / "unrelated.json").write_text(json.dumps(record), encoding="utf-8")
    staged = registry / "write.tmp"
    staged.write_text(json.dumps({**record, "caller_session_id": "owner"}), encoding="utf-8")
    os.replace(staged, path)
    assert scoped_session_run_status(tmp_path, "owner", "gen", None).fire_id == "fire"
    assert seen == ["fire.json"]


@pytest.mark.skipif(os.name != "nt", reason="native Windows error codes")
@pytest.mark.parametrize(("winerror", "expected_delays"), [(32, [0.002, 0.004]), (2, [])])
def test_replace_retries_only_transient_windows_errors(monkeypatch, tmp_path, winerror, expected_delays):
    source, target = tmp_path / "staged", tmp_path / "receipt.json"
    source.write_bytes(b"receipt")
    delays = []
    replace = os.replace

    def competing_replace(source, target):
        if len(delays) < 2:
            raise OSError(None, "fixture", None, winerror)
        replace(source, target)

    monkeypatch.setattr(fire.time, "sleep", delays.append)
    monkeypatch.setattr(os, "replace", competing_replace)
    if expected_delays:
        fire._replace_receipt(source, target)
        assert target.read_bytes() == b"receipt"
    else:
        with pytest.raises(FileNotFoundError):
            fire._replace_receipt(source, target)
    assert delays == expected_delays


@pytest.mark.skipif(os.name != "nt", reason="native Windows error codes")
@pytest.mark.parametrize("checkpoint", ["headless", "host"])
def test_terminal_checkpoint_reuses_payload_and_retries_sharing(monkeypatch, tmp_path, checkpoint):
    from coordinator_core.ops.workflow_fire import fire_owner_index, headless

    path = tmp_path / "fire.json"
    path.write_bytes(b'{"state":"running"}')
    record = {"fire_id": "fire", "state": "exited", "exit_code": 1, "executor": "headless",
              "status_checked_at": 100.0}
    published, attempts, delays = [], [], []
    real_replace = os.replace

    def replace(source, target):
        attempts.append(source)
        if len(attempts) == 1:
            raise OSError(None, "fixture sharing violation", None, 32)
        real_replace(source, target)

    def write_index(target, receipt, publish):
        assert target == path and receipt["state"] == "exited"
        published.append(publish())

    def forbid_reread(*_):
        pytest.fail("receipt writer reopened its temporary file")

    monkeypatch.setattr(fire_owner_index, "write_record", write_index)
    monkeypatch.setattr(fire.time, "sleep", delays.append)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(type(path), "read_bytes", forbid_reread)
    writer = headless._save_record if checkpoint == "headless" else fire._write_record
    writer(path, record)

    with path.open("rb") as stream:
        saved = stream.read()
    assert published == [saved]
    assert (b"\r\n" in saved) == (checkpoint == "headless")
    actual = json.loads(saved)
    assert actual["state"] == "exited" and actual["exit_code"] == 1
    assert actual["status_checked_at_iso"] == fire._iso(100.0)
    assert len(attempts) == 2 and attempts[0] == attempts[1] and delays == [0.002]
    assert list(tmp_path.iterdir()) == [path]
