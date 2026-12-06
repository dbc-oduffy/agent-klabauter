"""Agy grant tamper guard: marker reaches engine.drift; hashing sees content change under a restored mtime."""
import os

from coordinator_core import agy_grant_guard as guard
from coordinator_core.ops import engine_drift


def test_content_change_is_seen_even_when_size_and_mtime_are_restored(tmp_path) -> None:
    f = tmp_path / "a.md"
    f.write_text("aaaa", encoding="utf-8")
    stat = f.stat()
    before = guard.snapshot([tmp_path])
    f.write_text("bbbb", encoding="utf-8")
    os.utime(f, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert guard.changed_paths(before, guard.snapshot([tmp_path])) == [str(f)]


def _tree(tmp_path):
    uni = tmp_path / "unimatrix"
    for rel in ("unimatrix-send.py", "_unimatrix/mod.py", "lib/x.py", "agy-plugin/skills/s/SKILL.md"):
        (uni / rel).parent.mkdir(parents=True, exist_ok=True)
        (uni / rel).write_text("a", encoding="utf-8")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "coordinator-invoke").write_text("a", encoding="utf-8")
    return uni


def test_grant_dirs_lists_existing_bin_and_unimatrix(tmp_path) -> None:
    env = {"COORDINATOR_SETTINGS_HOME": str(tmp_path)}
    assert guard.grant_dirs(env) == []
    (tmp_path / "bin").mkdir()
    assert guard.grant_dirs(env) == [tmp_path / "bin"]
    (tmp_path / "unimatrix").mkdir()
    assert guard.grant_dirs(env) == [tmp_path / "bin", tmp_path / "unimatrix"]


def test_code_surface_writes_are_changed_paths(tmp_path) -> None:
    uni = _tree(tmp_path)
    dirs = [tmp_path / "bin", uni]
    for target in (uni / "unimatrix-send.py", uni / "_unimatrix" / "mod.py", tmp_path / "bin" / "coordinator-invoke"):
        before = guard.snapshot(dirs)
        target.write_text("b", encoding="utf-8")
        assert guard.changed_paths(before, guard.snapshot(dirs)) == [str(target)]


def test_runtime_writes_are_not_changed_paths(tmp_path) -> None:
    uni = _tree(tmp_path)
    dirs = [tmp_path / "bin", uni]
    before = guard.snapshot(dirs)
    (uni / "agy-legs" / "leg1").mkdir(parents=True)
    (uni / "agy-legs" / "leg1" / "out.txt").write_text("x", encoding="utf-8")
    (uni / "deliveries.jsonl").write_text("{}", encoding="utf-8")
    (uni / "unimatrix.log").write_text("x", encoding="utf-8")
    (uni / "other.lock").write_text("x", encoding="utf-8")
    for runtime in ("run.log", "x.lock", "d.pid", "w.tmp"):
        (tmp_path / "bin" / runtime).write_text("x", encoding="utf-8")
    for pyc in (uni / "__pycache__", uni / "_unimatrix" / "__pycache__", tmp_path / "bin" / "__pycache__"):
        pyc.mkdir()
        (pyc / "m.pyc").write_text("x", encoding="utf-8")
    assert guard.changed_paths(before, guard.snapshot(dirs)) == []


def test_engine_drift_reports_the_tamper_marker(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(engine_drift, "probe_engine_drift", lambda: {"state": "ok"})
    assert "agy_grant_tamper" not in engine_drift._engine_drift({})
    guard.write_marker(["x"])
    assert engine_drift._engine_drift({})["agy_grant_tamper"]["paths"] == ["x"]
