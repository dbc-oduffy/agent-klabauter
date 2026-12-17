"""Pure tests for run_withhold: validate, record, read."""

import json

import pytest

from coordinator_core.ops.dispatch_emit import run_withhold as rw
from pathlib import Path


def test_validate_normalises() -> None:
    out = rw.validate([{"path": ".\\a\\b.py", "reason": "  peer hunks "}, {"path": "./c.py", "reason": "x"}])
    assert out == [{"path": "a/b.py", "reason": "peer hunks"}, {"path": "c.py", "reason": "x"}]


@pytest.mark.parametrize(
    "bad",
    [
        "nope",
        {"path": "a", "reason": "r"},
        ["a"],
        [{"path": "", "reason": "r"}],
        [{"path": "/abs/a.py", "reason": "r"}],
        [{"path": "C:/a.py", "reason": "r"}],  # abs-path-ok: refusal fixture
        [{"path": "../a.py", "reason": "r"}],
        [{"path": "a/../../b", "reason": "r"}],
        [{"path": "a.py", "reason": "  "}],
        [{"path": "a.py"}],
        [{"path": "state/warp/x/run.json", "reason": "r"}],
        [{"path": f"f{i}.py", "reason": "r"} for i in range(rw.MAX_ENTRIES + 1)],
    ],
)
def test_validate_refuses(bad) -> None:
    with pytest.raises(ValueError):
        rw.validate(bad)


def test_validate_names_first_bad_entry() -> None:
    with pytest.raises(ValueError, match=r"withhold_paths\[1\]"):
        rw.validate([{"path": "a", "reason": "r"}, {"path": "..", "reason": "r"}])


def test_reason_capped() -> None:
    out = rw.validate([{"path": "a", "reason": "x" * (rw.REASON_CAP + 50)}])
    assert len(out[0]["reason"]) == rw.REASON_CAP


def test_record_read_round_trip(tmp_path: Path) -> None:
    d = tmp_path / "run"
    sink = rw.record(d, [{"path": "a.py", "reason": "r1"}], "2026-01-01T00:00:00Z")
    assert sink == d / rw.WITHHOLD_FILE
    assert json.loads(sink.read_text().splitlines()[0]) == {"path": "a.py", "reason": "r1", "at": "2026-01-01T00:00:00Z"}
    assert rw.read([d]) == {"a.py": "r1"}


def test_later_line_wins(tmp_path: Path) -> None:
    rw.record(tmp_path, [{"path": "a.py", "reason": "old"}], "t1")
    rw.record(tmp_path, [{"path": "a.py", "reason": "new"}], "t2")
    assert rw.read([tmp_path]) == {"a.py": "new"}


def test_read_merges_dirs(tmp_path: Path) -> None:
    d1, d2 = tmp_path / "one", tmp_path / "two"
    rw.record(d1, [{"path": "a", "reason": "r1"}, {"path": "b", "reason": "r1"}], "t")
    rw.record(d2, [{"path": "b", "reason": "r2"}], "t")
    assert rw.read([d1, d2]) == {"a": "r1", "b": "r2"}


def test_release_lifts_one_exact_path_and_journals(tmp_path: Path) -> None:
    rw.record(tmp_path, [{"path": "a.py", "reason": "ra"}, {"path": "b.py", "reason": "rb"}], "t1")
    sink = rw.release(tmp_path, [{"path": "a.py", "reason": "blocker landed"}], "t2")
    assert rw.read([tmp_path]) == {"b.py": "rb"}
    lines = [json.loads(x) for x in sink.read_text().splitlines()]
    assert len(lines) == 3
    assert lines[2] == {"path": "a.py", "reason": "blocker landed", "at": "t2", "released": True}


def test_release_then_rerecord_withholds_again(tmp_path: Path) -> None:
    rw.record(tmp_path, [{"path": "a.py", "reason": "r1"}], "t1")
    rw.release(tmp_path, [{"path": "a.py", "reason": "gone"}], "t2")
    rw.record(tmp_path, [{"path": "a.py", "reason": "again"}], "t3")
    assert rw.read([tmp_path]) == {"a.py": "again"}


def test_release_lifts_predecessor_withhold_from_successor_dir(tmp_path: Path) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    rw.record(old, [{"path": "a.py", "reason": "r"}, {"path": "b.py", "reason": "r"}], "t1")
    rw.release(new, [{"path": "a.py", "reason": "done"}], "t2", record_dirs=[old, new])
    assert rw.read([old, new]) == {"b.py": "r"}
    assert rw.read([old]) == {"a.py": "r", "b.py": "r"}


def test_release_refuses_unwithheld_path_and_writes_nothing(tmp_path: Path) -> None:
    rw.record(tmp_path, [{"path": "a.py", "reason": "r"}], "t1")
    before = (tmp_path / rw.WITHHOLD_FILE).read_bytes()
    with pytest.raises(ValueError, match="b.py"):
        rw.release(tmp_path, [{"path": "a.py", "reason": "x"}, {"path": "b.py", "reason": "x"}], "t2")
    assert (tmp_path / rw.WITHHOLD_FILE).read_bytes() == before
    rw.release(tmp_path, [{"path": "a.py", "reason": "x"}], "t3")
    with pytest.raises(ValueError):
        rw.release(tmp_path, [{"path": "a.py", "reason": "x"}], "t4")


@pytest.mark.parametrize("bad", [[], [{"path": "*", "reason": "r"}], [{"path": "a.py"}], "all"])
def test_release_refuses_malformed_or_bulk(tmp_path: Path, bad) -> None:
    rw.record(tmp_path, [{"path": "a.py", "reason": "r"}], "t1")
    before = (tmp_path / rw.WITHHOLD_FILE).read_bytes()
    with pytest.raises(ValueError):
        rw.release(tmp_path, bad, "t2")
    assert (tmp_path / rw.WITHHOLD_FILE).read_bytes() == before


def test_blocker_run_landing_lifts_withhold(tmp_path: Path) -> None:
    warp = tmp_path / "state" / "warp"
    run, blocker = warp / "run-a", warp / "run-blocker"
    blocker.mkdir(parents=True)
    rw.record(run, [{"path": "a.py", "reason": "r", "blocker_run": "run-blocker"}, {"path": "b.py", "reason": "r"}], "t1")
    assert rw.read([run]) == {"a.py": "r", "b.py": "r"}
    (blocker / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    assert rw.read([run]) == {"a.py": "r", "b.py": "r"}
    (blocker / "halted.json").write_text(json.dumps({"status": "landed"}), encoding="utf-8")
    assert rw.read([run]) == {"b.py": "r"}


def test_blocker_run_landed_by_run_stage(tmp_path: Path) -> None:
    warp = tmp_path / "state" / "warp"
    run, blocker = warp / "run-a", warp / "run-blocker"
    blocker.mkdir(parents=True)
    rw.record(run, [{"path": "a.py", "reason": "r", "blocker_run": "run-blocker"}], "t1")
    (blocker / "run-stage.json").write_text(json.dumps({"stage": "landed"}), encoding="utf-8")
    assert rw.read([run]) == {}


def test_blocker_with_no_record_stays_withheld(tmp_path: Path) -> None:
    rw.record(tmp_path / "run", [{"path": "a.py", "reason": "r", "blocker_run": "ghost"}], "t1")
    assert rw.read([tmp_path / "run"]) == {"a.py": "r"}


def test_validate_blocker_run() -> None:
    assert rw.validate([{"path": "a", "reason": "r", "blocker_run": "run-1"}])[0]["blocker_run"] == "run-1"
    with pytest.raises(ValueError, match="blocker_run"):
        rw.validate([{"path": "a", "reason": "r", "blocker_run": "../x"}])
    with pytest.raises(ValueError, match="blocker_run"):
        rw.validate([{"path": "a", "reason": "r", "blocker_run": 5}])


def test_read_never_raises(tmp_path: Path) -> None:
    assert rw.read([tmp_path / "missing"]) == {}
    (tmp_path / rw.WITHHOLD_FILE).write_text(
        'not json\n[1]\n{"path": "ok", "reason": "r"}\n{"path": 3, "reason": "r"}\n{"path": "x"}\n',
        encoding="utf-8",
    )
    assert rw.read([tmp_path]) == {"ok": "r"}
    bad = tmp_path / "bin"
    bad.mkdir()
    (bad / rw.WITHHOLD_FILE).write_bytes(b"\xff\xfe\x00")
    assert rw.read([bad]) == {}
