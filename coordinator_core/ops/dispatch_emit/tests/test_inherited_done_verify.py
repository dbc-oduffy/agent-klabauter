"""`inherited_done_verify.verify`: an inherited DONE row's writes hold the lineage's recorded bytes, or the row reopens."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_tree_evict, inherited_done_verify as idv, kept_work, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

GRAND = "warp-2026-12-10-x-aaaaaa-20261210T100000-111111"
PARENT = "warp-2026-12-10-x-aaaaaa-20261210T110000-222222"
RUN = "warp-2026-12-10-x-aaaaaa-20261210T120000-333333"
OLD = b"old\n"
NEW = b"new\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, **no_console_creationflags())


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    return tmp_path


def _commit(repo: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_bytes(data)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")


def _run(repo: Path, run_id: str, resumed_from: str | None = None, owned: tuple[str, ...] = ()) -> Path:
    rdir = record_dir(repo, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "run.json").write_text(json.dumps({"resumed_from": resumed_from} if resumed_from else {}), encoding="utf-8")
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": list(owned)}), encoding="utf-8")
    return rdir


def _evict(repo: Path, rdir: Path, rel: str, data: bytes) -> str:
    live = (repo / rel).read_bytes() if (repo / rel).exists() else None
    (repo / rel).write_bytes(data)
    halt_tree_evict.evict(repo, rdir, [rel], committed_heads={rel: kept_work.blob_sha(live) if live is not None else None})
    return kept_work.blob_sha(data)


def _returns(rdir: Path, *rows: str) -> None:
    row_returns.write(rdir, {row: "DONE: x" for row in rows})


def test_evicted_and_absent_is_rematerialised(repo: Path) -> None:
    _commit(repo, {"a.py": OLD})
    pred = _run(repo, PARENT, owned=("a.py",))
    blob = _evict(repo, pred, "a.py", NEW)
    (repo / "a.py").write_bytes(OLD)
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    got = idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]})

    assert got == {"C2": "rematerialised"}
    assert kept_work.blob_sha((repo / "a.py").read_bytes()) == blob
    assert "C2" in row_returns.read(succ)


def test_present_bytes_make_no_write_and_keep_the_row(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _commit(repo, {"a.py": OLD})
    pred = _run(repo, PARENT, owned=("a.py",))
    _evict(repo, pred, "a.py", NEW)
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    def boom(*_a, **_k):
        raise AssertionError("restore called")

    monkeypatch.setattr(halt_tree_evict, "restore_for_run", boom)
    assert idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]}) == {"C2": "present"}
    assert "C2" in row_returns.read(succ)


def test_refused_restore_reopens_the_row(repo: Path) -> None:
    _commit(repo, {"a.py": OLD})
    pred = _run(repo, PARENT, owned=())  # the record run does not own the path: the fence refuses
    _evict(repo, pred, "a.py", NEW)
    (repo / "a.py").write_bytes(OLD)
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2", "C4")

    got = idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]})

    assert got == {"C2": "reopened"}
    assert (repo / "a.py").read_bytes() == OLD
    assert set(row_returns.read(succ)) == {"C4"}


def test_drifted_tree_reopens_the_row(repo: Path) -> None:
    _commit(repo, {"a.py": OLD})
    pred = _run(repo, PARENT, owned=("a.py",))
    _evict(repo, pred, "a.py", NEW)
    (repo / "a.py").write_bytes(b"someone else\n")
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    assert idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]}) == {"C2": "reopened"}
    assert (repo / "a.py").read_bytes() == b"someone else\n"
    assert row_returns.read(succ) == {}


def test_corrupt_recorded_blob_reopens_the_row(repo: Path) -> None:
    _commit(repo, {"a.py": OLD})
    pred = _run(repo, PARENT, owned=("a.py",))
    blob = _evict(repo, pred, "a.py", NEW)
    (pred / halt_tree_evict.BLOBS_DIR / blob).write_bytes(b"corrupt\n")
    (repo / "a.py").write_bytes(OLD)
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    assert idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]}) == {"C2": "reopened"}
    assert (repo / "a.py").read_bytes() == OLD


def test_two_hop_lineage_restores_from_the_older_record(repo: Path) -> None:
    _commit(repo, {"a.py": OLD})
    grand = _run(repo, GRAND, owned=("a.py",))
    blob = _evict(repo, grand, "a.py", NEW)
    (repo / "a.py").write_bytes(OLD)
    _run(repo, PARENT, resumed_from=GRAND)
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    assert idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]}) == {"C2": "rematerialised"}
    assert kept_work.blob_sha((repo / "a.py").read_bytes()) == blob


def test_a_path_no_record_names_keeps_the_row(repo: Path) -> None:
    _commit(repo, {"a.py": OLD, "landed.py": b"landed\n"})
    _run(repo, PARENT)
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    assert idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["landed.py"]}) == {"C2": "present"}
    assert (repo / "landed.py").read_bytes() == b"landed\n"
    assert "C2" in row_returns.read(succ)


def test_cyclic_resumed_from_terminates(repo: Path) -> None:
    _commit(repo, {"a.py": OLD})
    _run(repo, GRAND, resumed_from=PARENT)
    _run(repo, PARENT, resumed_from=GRAND)
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    assert idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]}) == {"C2": "present"}


def test_all_present_spawns_no_git(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = {f"d/f{i}_{j}.py": f"v{i}-{j}\n".encode() for i in range(20) for j in range(10)}
    _commit(repo, {rel: b"base\n" for rel in paths})
    pred = _run(repo, PARENT, owned=tuple(paths))
    for rel, data in paths.items():
        (repo / rel).write_bytes(data)
    halt_tree_evict.evict(repo, pred, list(paths), committed_heads={rel: None for rel in paths})
    succ = _run(repo, RUN, resumed_from=PARENT)
    rows = {f"R{i}": [f"d/f{i}_{j}.py" for j in range(10)] for i in range(20)}
    _returns(succ, *rows)

    def no_spawn(*_a, **_k):
        raise AssertionError("git spawned")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    monkeypatch.setattr(subprocess, "run", no_spawn)
    got = idv.verify(repo, RUN, PARENT, list(rows), rows)

    assert set(got.values()) == {"present"}


def test_kept_only_record_with_drifted_bytes_reopens_the_row(repo: Path) -> None:
    _commit(repo, {"a.py": OLD})
    pred = _run(repo, PARENT, owned=("a.py",))
    (pred / kept_work.KEPT_FILE).write_text(
        json.dumps({"chunks": {"C2": {"paths": {"a.py": kept_work.blob_sha(NEW)}}}}), encoding="utf-8"
    )
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2", "C4")

    assert idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]}) == {"C2": "reopened"}
    assert (repo / "a.py").read_bytes() == OLD
    assert set(row_returns.read(succ)) == {"C4"}


def test_kept_only_record_with_matching_bytes_keeps_the_row(repo: Path) -> None:
    _commit(repo, {"a.py": NEW})
    pred = _run(repo, PARENT, owned=("a.py",))
    (pred / kept_work.KEPT_FILE).write_text(
        json.dumps({"chunks": {"C2": {"paths": {"a.py": kept_work.blob_sha(NEW)}}}}), encoding="utf-8"
    )
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    assert idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]}) == {"C2": "present"}
    assert "C2" in row_returns.read(succ)


def test_verifier_exception_reopens_every_inherited_row(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit import ask_stage

    _commit(repo, {"a.py": OLD})
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2", "C3", "C4")

    def boom(*_a, **_k):
        raise RuntimeError("verifier down")

    monkeypatch.setattr(idv, "verify", boom)
    rows = [SimpleNamespace(id="C2", writes=["a.py"]), SimpleNamespace(id="C3", writes=["a.py"])]
    ask_stage._verify_inherited_done(repo, RUN, PARENT, succ, ["C2", "C3"], rows)

    assert set(row_returns.read(succ)) == {"C4"}


def test_row_with_one_present_and_one_mismatched_write_is_rematerialised(repo: Path) -> None:
    _commit(repo, {"a.py": OLD, "b.py": OLD})
    pred = _run(repo, PARENT, owned=("a.py", "b.py"))
    blob_a = _evict(repo, pred, "a.py", NEW)
    blob_b = _evict(repo, pred, "b.py", NEW)
    (repo / "b.py").write_bytes(OLD)
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    got = idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py", "b.py"]})

    assert got == {"C2": "rematerialised"}
    assert kept_work.blob_sha((repo / "a.py").read_bytes()) == blob_a
    assert kept_work.blob_sha((repo / "b.py").read_bytes()) == blob_b
    assert "C2" in row_returns.read(succ)


def test_row_with_one_restorable_and_one_drifted_write_reopens_only_that_row(repo: Path) -> None:
    _commit(repo, {"a.py": OLD, "b.py": OLD, "c.py": OLD})
    pred = _run(repo, PARENT, owned=("a.py", "b.py", "c.py"))
    _evict(repo, pred, "a.py", NEW)
    _evict(repo, pred, "b.py", NEW)
    _evict(repo, pred, "c.py", NEW)
    (repo / "a.py").write_bytes(OLD)
    (repo / "b.py").write_bytes(b"someone else\n")
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2", "C3")

    got = idv.verify(repo, RUN, PARENT, ["C2", "C3"], {"C2": ["a.py", "b.py"], "C3": ["c.py"]})

    assert got == {"C2": "reopened", "C3": "present"}
    assert (repo / "b.py").read_bytes() == b"someone else\n"
    assert set(row_returns.read(succ)) == {"C3"}
