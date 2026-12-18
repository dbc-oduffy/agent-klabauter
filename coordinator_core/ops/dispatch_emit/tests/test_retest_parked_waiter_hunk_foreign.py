"""``_peer_held_reds`` looks up a shared test file's provenance once however many reds it holds. The parked
relation and the waiter's write set are stubbed at their seams."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit import halted_hold_release, hunk_provenance, retest_targeted, run_write_set

RUN_ID = "run-blocker"
WAITER = "run-waiter"


def test_reds_in_one_shared_test_file_cost_one_provenance_lookup(tmp_path, monkeypatch):
    (tmp_path / "test_a.py").write_text("# own hunk\ndef t0(): pass\ndef t1(): pass\n", encoding="utf-8")
    calls: list[str] = []

    def _unproduced(_root, _run, path):
        calls.append(path)
        return "2-3", [], b""

    monkeypatch.setattr(hunk_provenance, "_unproduced", _unproduced)
    monkeypatch.setattr(halted_hold_release, "_parked_behind", lambda _root, _blocker: [WAITER])
    monkeypatch.setattr(run_write_set, "run_write_set_full", lambda *_a: (("test_a.py",), {}))
    monkeypatch.setattr(retest_targeted, "_named_paths", lambda *_a: {"test_a.py::t0": set(), "test_a.py::t1": set()})
    monkeypatch.setattr(run_write_set, "_split_peer_held", lambda *_a: ([], {}))

    out = retest_targeted._peer_held_reds(
        tmp_path, tmp_path, tmp_path / "log", RUN_ID, ["test_a.py"], ["test_a.py::t0", "test_a.py::t1"],
    )

    assert out == {"test_a.py::t0": ["test_a.py"], "test_a.py::t1": ["test_a.py"]}
    assert calls == ["test_a.py"]
