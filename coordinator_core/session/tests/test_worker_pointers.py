"""worker_pointers: one pointer file per worker key under the headless fires root."""
import json

from coordinator_core.session import worker_pointers as wp


def _agent(tmp_path, fire="f1", agent="1"):
    root = tmp_path / "headless"
    d = root / fire / "agents" / agent
    d.mkdir(parents=True)
    return root, d


def test_a_pointer_round_trips_to_its_artifact_dir(tmp_path):
    root, agent = _agent(tmp_path)
    wp.write_pointer(agent, wp.KIND_SESSION, "thread-1")
    wp.write_pointer(agent, wp.KIND_PID, 4242)
    assert wp.read_pointer(root, wp.KIND_SESSION, "thread-1") == agent
    assert wp.read_pointer(root, wp.KIND_PID, 4242) == agent
    assert wp.read_pointer(root, wp.KIND_SESSION, "absent") is None


def test_an_unsafe_key_is_refused(tmp_path):
    root, agent = _agent(tmp_path)
    for key in ("../escape", "a/b", "", ".", "..", None, True):
        wp.write_pointer(agent, wp.KIND_SESSION, key)
        assert wp.read_pointer(root, wp.KIND_SESSION, key) is None
    assert [p.name for p in root.iterdir() if p.is_file()] == []


def test_a_pointer_is_removed_with_its_fire_dir(tmp_path):
    root, agent = _agent(tmp_path)
    _, other = _agent(tmp_path, fire="f2")
    wp.write_pointer(agent, wp.KIND_SESSION, "t1")
    wp.write_pointer(other, wp.KIND_SESSION, "t2")
    wp.remove_pointers_for(agent)
    assert wp.read_pointer(root, wp.KIND_SESSION, "t1") is None
    assert wp.read_pointer(root, wp.KIND_SESSION, "t2") == other


def test_a_dir_outside_the_fires_layout_gets_no_pointer(tmp_path):
    loose = tmp_path / "loose"
    loose.mkdir()
    wp.write_pointer(loose, wp.KIND_SESSION, "t1")
    assert list(tmp_path.iterdir()) == [loose]


def test_backfill_fills_once_per_process(tmp_path):
    wp._BACKFILLED.clear()
    root, agent = _agent(tmp_path)
    (agent / "process.json").write_text(json.dumps({"native_thread_id": "t9"}), encoding="utf-8")
    (agent / "attempts.json").write_text(json.dumps([{"pid": 77}]), encoding="utf-8")
    listed: list[str] = []

    def files(name):
        listed.append(name)
        return [agent / name]

    assert wp.backfill_once(root, files) is True
    assert wp.read_pointer(root, wp.KIND_SESSION, "t9") == agent
    assert wp.read_pointer(root, wp.KIND_PID, 77) == agent
    n = len(listed)
    assert wp.backfill_once(root, files) is False
    assert len(listed) == n
