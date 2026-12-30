"""End-of-run gates find the destination repo's cache from a subdirectory row and report progress."""
from __future__ import annotations

import importlib.util
import io
import sys
import types
from pathlib import Path
from coordinator_core.testing import git_setup

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish():
    spec = importlib.util.spec_from_file_location("publish_gate_cache_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish()


def _gate_module(tmp_path: Path):
    path = tmp_path / "fake_gate.py"
    path.write_text("X = 1\n", encoding="utf-8")
    return types.SimpleNamespace(__file__=str(path))


_ENGINE = types.SimpleNamespace(_transform_identity=lambda params: f"identity:{params}")


def test_a_subdirectory_row_finds_the_destination_repos_cache(tmp_path):
    repo = tmp_path / "mirror"
    (repo / ".git").mkdir(parents=True)
    target = types.SimpleNamespace(dest_dir=repo / "coordinator_core")
    cache, digest = publish._gate_result_cache(target, _gate_module(tmp_path), "live-identifier", _ENGINE, "P")
    assert cache is not None and digest == "identity:P"
    cache.put(cache.key("a.py", b"x", digest), {"ok": True})
    cache.flush()
    assert (repo / ".git" / "agent-klabauter-gate-result").is_dir()


def test_no_destination_repo_runs_uncached(tmp_path):
    target = types.SimpleNamespace(dest_dir=tmp_path / "loose" / "dir")
    assert publish._gate_result_cache(target, _gate_module(tmp_path), "g", _ENGINE, "P") == (None, "")


def test_heartbeat_is_silent_before_the_interval_and_names_progress_after():
    now = [0.0]
    out = io.StringIO()
    tick = publish._gate_heartbeat("row live identifiers", out=out, every=30.0, clock=lambda: now[0])
    now[0] = 10.0
    tick(5, 100)
    assert out.getvalue() == ""
    now[0] = 31.0
    tick(40, 100)
    assert "row live identifiers: 40/100 files" in out.getvalue()
    now[0] = 40.0
    tick(50, 100)
    assert out.getvalue().count("[progress]") == 1


def test_the_gate_heartbeat_refreshes_the_rounds_progress_file(tmp_path, monkeypatch):
    """A gate that only prints looks like a hang to the driving round's stall watchdog,
    which reads only `--progress-file`."""
    import json

    progress = tmp_path / "publish-progress.json"
    monkeypatch.setattr(publish, "_PROGRESS_FILE", [progress])
    now = [0.0]
    tick = publish._gate_heartbeat("row live identifiers", out=io.StringIO(), clock=lambda: now[0])
    tick(1, 10)
    first = json.loads(progress.read_text(encoding="utf-8"))
    assert first["phase"] == "gate" and first["gate"] == "row live identifiers" and first["done"] == 1
    now[0] = 6.0
    tick(7, 10)
    assert json.loads(progress.read_text(encoding="utf-8"))["done"] == 7


def _stamped_target(tmp_path, monkeypatch):
    repo = tmp_path / "mirror"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    state = tmp_path / "state"
    monkeypatch.setattr(publish, "_gate_state_dir", lambda _git_dir: state)
    return types.SimpleNamespace(name="row", dest_dir=repo / "sub"), state


def test_gate_scope_returns_the_changed_set_only_under_a_matching_stamp(tmp_path, monkeypatch):
    target, state = _stamped_target(tmp_path, monkeypatch)
    changed = {"a.py", "b.py"}

    assert publish._gate_scope(target, changed, "g", "rules", "ident") is None
    publish._gate_stamp_write(target, "g", "rules", "ident")
    assert (state / "g.stamp").is_file()
    assert publish._gate_scope(target, changed, "g", "rules", "ident") == changed
    assert publish._gate_scope(target, changed, "g", "rules2", "ident") is None
    assert publish._gate_scope(target, changed, "g", "rules", "ident2") is None
    assert publish._gate_scope(target, None, "g", "rules", "ident") is None
    assert publish._gate_scope(target, set(), "g", "rules", "ident") == set()
    assert publish._gate_scope(target, changed, "other", "rules", "ident") is None


def test_gate_scope_is_full_without_a_destination_repo(tmp_path):
    target = types.SimpleNamespace(name="row", dest_dir=tmp_path / "loose" / "dir")
    publish._gate_stamp_write(target, "g", "rules")
    assert publish._gate_scope(target, {"a.py"}, "g", "rules") is None


def test_clearing_a_rows_stamps_makes_its_next_scope_full(tmp_path, monkeypatch):
    target, _state = _stamped_target(tmp_path, monkeypatch)
    for gate_id in publish._gate_ids_for_row(target):
        publish._gate_stamp_write(target, gate_id, "r")
        assert publish._gate_scope(target, {"a"}, gate_id, "r") == {"a"}
    publish._gate_stamps_clear(target, publish._gate_ids_for_row(target))
    for gate_id in publish._gate_ids_for_row(target):
        assert publish._gate_scope(target, {"a"}, gate_id, "r") is None


def test_dest_rels_map_back_to_source_rels_through_the_rename_manifest():
    manifest = [
        {"old_path": "old.txt", "new_path": "new.txt", "kind": "file"},
        {"old_path": "olddir", "new_path": "newdir", "kind": "directory"},
    ]
    assert publish._source_rel_for_dest_rel("new.txt", manifest) == "old.txt"
    assert publish._source_rel_for_dest_rel("newdir/x/y.py", manifest) == "olddir/x/y.py"
    assert publish._source_rel_for_dest_rel("newdirx/y.py", manifest) == "newdirx/y.py"
    assert publish._source_rel_for_dest_rel("plain.py", None) == "plain.py"


def test_the_transform_identity_stamped_by_a_gate_does_not_follow_a_set_repr_order():
    import dataclasses
    import hashlib
    import itertools

    @dataclasses.dataclass
    class Params:
        hooks: object
        table: dict

    ticks = itertools.count()

    class Unordered(frozenset):
        def __repr__(self):
            return f"Unordered#{next(ticks)}"

    engine = types.SimpleNamespace(_transform_identity=lambda p: hashlib.sha256(repr(p).encode()).hexdigest())
    first = publish._stable_transform_identity(engine, Params(Unordered({"a", "b"}), {"k": {"y", "x"}}))
    again = publish._stable_transform_identity(engine, Params(Unordered({"b", "a"}), {"k": {"x", "y"}}))
    assert first == again
    changed = publish._stable_transform_identity(engine, Params(Unordered({"a", "c"}), {"k": {"x", "y"}}))
    assert changed != first


def _live_gate_run(tmp_path, monkeypatch, changed, hits, as_kwarg=False):
    import subprocess

    from coordinator_core.percolate import engine, live_identifiers

    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    for name in ("a.py", "b.py"):
        (src / name).write_text("x = 1\n", encoding="utf-8")
    git_setup.run(["git", "-C", str(src), "init", "-q"], check=True)
    git_setup.run(["git", "-C", str(src), "add", "-A"], check=True)
    target, state = _stamped_target(tmp_path, monkeypatch)
    target.source_dir, target.allowlist = src, ""
    scanned: "list[list[str]]" = []

    def scrubbed(_dir, _transform, cache=None, params_digest="", files=None, progress=None):
        scanned.append([rel for rel, _ in files])
        return hits

    monkeypatch.setattr(live_identifiers, "scrubbed_in_tree", scrubbed)
    monkeypatch.setattr(engine, "_resolve_transform_params", lambda section: types.SimpleNamespace(active_hooks=frozenset()))
    monkeypatch.setattr(engine, "_transform_identity", lambda params: "ident")
    ctx = types.SimpleNamespace(engine_agent_klabauter=object())
    if as_kwarg:
        ok = publish.dispatch_end_of_run_live_identifier_gate(ctx, [(target, {})], changed=changed)
    else:
        ok = publish.dispatch_end_of_run_live_identifier_gate(
            ctx, [(target, {})], row_scopes={"row": (changed, None)}
        )
    return ok, scanned, state


def test_the_live_identifier_gate_takes_the_round_changed_set_as_a_kwarg(tmp_path, monkeypatch, capsys):
    ok, scanned, _ = _live_gate_run(tmp_path, monkeypatch, {"b.py"}, [], as_kwarg=True)
    assert ok and scanned == [["a.py", "b.py"]]
    assert "live-identifier: mode=full" in capsys.readouterr().out

    ok, scanned, _ = _live_gate_run(tmp_path, monkeypatch, {"b.py"}, [], as_kwarg=True)
    assert ok and scanned == [["b.py"]]
    assert "live-identifier: mode=paths files=1" in capsys.readouterr().out


def test_the_live_identifier_gate_scans_the_changed_paths_once_a_clean_full_pass_stamped(tmp_path, monkeypatch):
    ok, scanned, state = _live_gate_run(tmp_path, monkeypatch, None, [])
    assert ok and scanned == [["a.py", "b.py"]]
    assert (state / "live-identifier-row.stamp").is_file()

    ok, scanned, _ = _live_gate_run(tmp_path, monkeypatch, {"b.py"}, [])
    assert ok and scanned == [["b.py"]]


def test_the_live_identifier_gate_writes_no_stamp_on_a_failure_and_stays_full(tmp_path, monkeypatch):
    ok, scanned, state = _live_gate_run(tmp_path, monkeypatch, None, [("a.py", "KEY", "RENAMED")])
    assert not ok and scanned == [["a.py", "b.py"]]
    assert not (state / "live-identifier-row.stamp").exists()

    ok, scanned, _ = _live_gate_run(tmp_path, monkeypatch, {"b.py"}, [])
    assert ok and scanned == [["a.py", "b.py"]]


def test_the_gate_file_list_comes_from_the_index_not_a_walk(tmp_path):
    """Untracked trees under the source (scratch, caches) are never walked."""
    import subprocess

    src = tmp_path / "src"
    src.mkdir()
    git_setup.run(["git", "init", "-q", str(src)], check=True)
    (src / "a.py").write_text("x = 1\n", encoding="utf-8")
    (src / "scratch").mkdir()
    (src / "scratch" / "big.py").write_text("y = 2\n", encoding="utf-8")
    git_setup.run(["git", "-C", str(src), "add", "a.py"], check=True)
    rkl = types.SimpleNamespace(list_files=lambda _d: (_ for _ in ()).throw(AssertionError("walked")))
    files = publish._row_payload_files(types.SimpleNamespace(source_dir=src, allowlist=""), rkl)
    assert [rel for rel, _ in files] == ["a.py"]
