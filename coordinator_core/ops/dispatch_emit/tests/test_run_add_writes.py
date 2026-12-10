"""Pure tests for run_add_writes: validate, witness, foreign_owned, record, read, add_writes_call."""

import json

import pytest

from coordinator_core.authoring_leaks import run_owner
from coordinator_core.ops.dispatch_emit import run_add_writes as raw
from coordinator_core.session import core as session_core


def test_validate_normalises() -> None:
    out = raw.validate([{"chunk": " C1 ", "path": ".\\a\\b.py", "reason": " reuse "}, {"chunk": "C2", "path": "./c.py", "reason": "x"}])
    assert out == [
        {"chunk": "C1", "path": "a/b.py", "reason": "reuse"},
        {"chunk": "C2", "path": "c.py", "reason": "x"},
    ]


@pytest.mark.parametrize(
    "bad",
    [
        "nope",
        ["a"],
        [{"path": "a.py", "reason": "r"}],
        [{"chunk": " ", "path": "a.py", "reason": "r"}],
        [{"chunk": "C1", "reason": "r"}],
        [{"chunk": "C1", "path": "../a.py", "reason": "r"}],
        [{"chunk": "C1", "path": "/abs/a.py", "reason": "r"}],
        [{"chunk": "C1", "path": "a.py"}],
        [{"chunk": "C1", "path": "a.py", "reason": " "}],
        [{"chunk": "C1", "path": "state/warp/x/run.json", "reason": "r"}],
        [{"chunk": "C1", "path": f"f{i}.py", "reason": "r"} for i in range(raw.MAX_ENTRIES + 1)],
    ],
)
def test_validate_refuses(bad) -> None:
    with pytest.raises(ValueError):
        raw.validate(bad)


def test_validate_names_first_bad_entry() -> None:
    with pytest.raises(ValueError, match=r"add_writes\[1\]"):
        raw.validate([{"chunk": "C1", "path": "a", "reason": "r"}, {"chunk": "C1", "path": "..", "reason": "r"}])


def test_witness_none_when_unresolvable(monkeypatch, tmp_path) -> None:
    def boom(cwd=None):
        raise RuntimeError("no session")

    monkeypatch.setattr(session_core, "resolve_session_id", boom)
    assert raw.witness(tmp_path) is None
    monkeypatch.setattr(session_core, "resolve_session_id", lambda cwd=None: "")
    assert raw.witness(tmp_path) is None


def test_witness_returns_session(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(session_core, "resolve_session_id", lambda cwd=None: "sess-1")
    assert raw.witness(tmp_path) == "sess-1"


def test_foreign_owned_excludes_this_run(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        run_owner, "owning_runs", lambda root, paths, **kw: {"a.py": "run-other", "b.py": "run-self"}
    )
    assert raw.foreign_owned(tmp_path, "run-self", ["a.py", "b.py"]) == {"a.py": "run-other"}


def test_record_read_round_trip(tmp_path) -> None:
    entries = raw.validate([{"chunk": "C1", "path": "a.py", "reason": "r"}, {"chunk": "C2", "path": "b.py", "reason": "r"}])
    sink = raw.record(tmp_path, entries, "sess-1")
    rows = [json.loads(line) for line in sink.read_text(encoding="utf-8").splitlines()]
    assert [(r["chunk"], r["path"], r["reason"], r["witness"]) for r in rows] == [
        ("C1", "a.py", "r", "sess-1"),
        ("C2", "b.py", "r", "sess-1"),
    ]
    assert all(r["at"] for r in rows)
    raw.record(tmp_path, entries[:1], "sess-2")
    assert raw.read([tmp_path, tmp_path / "missing"]) == ["a.py", "b.py"]


def test_read_skips_garbage(tmp_path) -> None:
    (tmp_path / raw.ADD_WRITES_FILE).write_text('not json\n[1]\n{"path": "ok.py"}\n{"path": 3}\n', encoding="utf-8")
    assert raw.read([tmp_path]) == ["ok.py"]


def test_add_writes_call_text() -> None:
    call = raw.add_writes_call("run-1", [{"chunk": "C1", "path": "a.py", "reason": "r"}])
    assert call.startswith("coordinator-invoke workflow.revise '")
    payload = json.loads(call[len("coordinator-invoke workflow.revise '") : -1])
    assert payload == {"run_id": "run-1", "add_writes": [{"chunk": "C1", "path": "a.py", "reason": "r"}]}


def test_add_writes_call_survives_a_single_quote_in_the_path() -> None:
    import shlex

    entry = {"chunk": "C1", "path": "it's/a.py", "reason": "r"}
    argv = shlex.split(raw.add_writes_call("run-1", [entry]))

    assert argv[:2] == ["coordinator-invoke", "workflow.revise"] and len(argv) == 3
    assert json.loads(argv[2])["add_writes"] == [entry]
