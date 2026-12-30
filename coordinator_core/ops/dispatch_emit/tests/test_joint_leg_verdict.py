from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import joint_leg_verdict as jlv
from coordinator_core.ops.dispatch_emit import land_run_joint as joint

IDS = ["run-b", "run-a"]


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    (tmp_path / "w.py").write_text("w\n", encoding="utf-8", newline="\n")
    (tmp_path / "t.py").write_text("t\n", encoding="utf-8", newline="\n")
    return tmp_path


def _key(root, head="h1", ids=IDS, union=("c.py", "w.py"), composed=None, seeds=("t.py",)):
    return jlv.leg_key(head, ids, list(union), {"c.py": b"c\n"} if composed is None else composed, root, list(seeds))


def test_key_changes_on_head_and_composed_blob_and_worktree_blob_not_on_reorder(root):
    base = _key(root)
    assert _key(root, head="h2") != base
    assert _key(root, composed={"c.py": b"c2\n"}) != base
    assert _key(root, ids=list(reversed(IDS)), union=("w.py", "c.py"), seeds=("t.py",)) == base
    (root / "w.py").write_text("w2\n", encoding="utf-8", newline="\n")
    assert _key(root) != base


def test_key_reads_an_absent_worktree_file_as_dash_and_differs_from_present(root):
    present = _key(root)
    (root / "w.py").unlink()
    assert _key(root) != present


def test_record_path_is_in_the_sorted_first_runs_record_dir(root):
    assert jlv.record_path(root, IDS).name == "joint-leg.json"
    assert jlv.record_path(root, IDS).parent.name == "run-a"
    assert jlv.record_path(root, IDS) == jlv.record_path(root, list(reversed(IDS)))


def test_read_fresh_returns_the_record_on_key_match_and_none_on_mismatch_or_absence(root):
    assert jlv.read_fresh(root, IDS, "k") is None
    jlv._write_record(root, IDS, {"key": "k", "verdict": "green"})
    assert jlv.read_fresh(root, IDS, "k")["verdict"] == "green"
    assert jlv.read_fresh(root, IDS, "other") is None
    jlv.clear(root, IDS)
    assert jlv.read_fresh(root, IDS, "k") is None


def test_a_held_marker_blocks_a_second_claim_whatever_the_key_until_released(root):
    assert jlv.claim_inflight(root, IDS, "k1") is True
    assert jlv.claim_inflight(root, IDS, "k2") is False
    assert jlv.inflight_held(root, IDS) is True
    jlv.release_inflight(root, IDS)
    assert jlv.claim_inflight(root, IDS, "k2") is True


def test_a_marker_with_a_dead_pid_is_replaced(root):
    assert jlv.claim_inflight(root, IDS, "k")
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    jlv._inflight_path(root, IDS).write_text(str(proc.pid), encoding="ascii")
    assert jlv.claim_inflight(root, IDS, "k") is True


def test_launch_spawns_once_with_the_worker_argv_and_a_live_marker_blocks_a_second_spawn(root):
    calls: list = []

    def spawn(engine, script, args, **kw):
        calls.append((script, args, kw))
        return True

    assert jlv.launch(root, IDS, "k", spawn=spawn) is True
    assert jlv.launch(root, IDS, "k", spawn=spawn) is True
    assert len(calls) == 1
    script, args, kw = calls[0]
    assert Path(script) == Path(jlv.__file__).resolve()
    assert args == ["--repo-root", str(root), "--joint", *IDS]
    assert kw == {"low_priority": True}


def test_a_failed_spawn_releases_the_marker_and_returns_false(root):
    assert jlv.launch(root, IDS, "k", spawn=lambda *a, **k: False) is False
    assert jlv.inflight_held(root, IDS) is False
    assert not jlv._inflight_path(root, IDS).exists()


def _stub_prepare(monkeypatch, seeds=("t.py",)):
    ctx = {"ids": sorted(IDS), "plan": {"composed": {"c.py": b"c\n"}}, "union": ["c.py", "w.py"], "seeds": list(seeds)}
    monkeypatch.setattr(joint, "prepare", lambda r, ids: (ctx, None))
    return ctx


def test_main_runs_the_leg_and_writes_a_record_under_its_own_key_then_releases_the_marker(root, monkeypatch):
    ctx = _stub_prepare(monkeypatch)
    seen: list = []
    monkeypatch.setattr(joint, "run_leg", lambda r, run_id, union, seeds: seen.append((run_id, union, seeds)) or ("green", "ok"))
    monkeypatch.setattr("coordinator_core.git.git_state.head_sha", lambda r: "h1")
    assert jlv.claim_inflight(root, IDS, "k")
    assert jlv.main(["--repo-root", str(root), "--joint", *IDS]) == 0
    key = jlv.leg_key("h1", ctx["ids"], ctx["union"], ctx["plan"]["composed"], root, ctx["seeds"])
    rec = jlv.read_fresh(root, IDS, key)
    assert rec["verdict"] == "green" and rec["head_sha"] == "h1" and rec["ids"] == sorted(IDS)
    assert rec["seeds"] == ["t.py"] and rec["measured_at"]
    assert seen == [("run-a+run-b", ["c.py", "w.py"], ["t.py"])]
    assert not jlv._inflight_path(root, IDS).exists()


def test_main_exit_codes_follow_the_verdict(root, monkeypatch):
    _stub_prepare(monkeypatch)
    for verdict, code in (("red", 1), ("pre_existing", 0), ("inconclusive", 2)):
        monkeypatch.setattr(joint, "run_leg", lambda *a, v=verdict: (v, "d"))
        assert jlv.main(["--repo-root", str(root), "--joint", *IDS]) == code


def test_main_records_indeterminate_naming_an_absent_seed_and_never_runs_the_leg(root, monkeypatch):
    _stub_prepare(monkeypatch, seeds=("t.py", "gone/test_x.py::t1"))

    def boom(*a):
        raise AssertionError("run_leg must not run")

    monkeypatch.setattr(joint, "run_leg", boom)
    assert jlv.main(["--repo-root", str(root), "--joint", *IDS]) == 2
    rec = json.loads(jlv.record_path(root, IDS).read_text(encoding="utf-8"))
    assert rec["verdict"] == "indeterminate" and rec["detail"] == "selected-test-missing: gone/test_x.py"
    assert rec["head_sha"] is not None or rec["measured_at"]


def test_missing_seeds_skips_options_composed_and_present_files(root):
    assert jlv.missing_seeds(root, ["-q", "t.py", "c.py", "gone.py::a", "gone.py"], {"c.py": b"c"}) == ["gone.py"]


def test_main_with_no_seeds_records_green_without_running_the_leg(root, monkeypatch):
    _stub_prepare(monkeypatch, seeds=())

    def boom(*a):
        raise AssertionError("run_leg must not run")

    monkeypatch.setattr(joint, "run_leg", boom)
    assert jlv.main(["--repo-root", str(root), "--joint", *IDS]) == 0
    assert json.loads(jlv.record_path(root, IDS).read_text(encoding="utf-8"))["verdict"] == "green"


def test_main_on_a_prepare_refusal_writes_no_record_and_releases_the_marker(root, monkeypatch):
    monkeypatch.setattr(joint, "prepare", lambda r, ids: (None, {"error": "nope"}))
    assert jlv.claim_inflight(root, IDS, "k")
    assert jlv.main(["--repo-root", str(root), "--joint", *IDS]) == 2
    assert not jlv.record_path(root, IDS).exists()
    assert not jlv._inflight_path(root, IDS).exists()


def test_drift_during_the_leg_leaves_a_record_the_next_key_reads_stale(root, monkeypatch):
    _stub_prepare(monkeypatch)
    monkeypatch.setattr(joint, "run_leg", lambda *a: ("green", "ok"))
    jlv.main(["--repo-root", str(root), "--joint", *IDS])
    (root / "w.py").write_text("drifted\n", encoding="utf-8", newline="\n")
    ctx = {"ids": sorted(IDS), "union": ["c.py", "w.py"], "composed": {"c.py": b"c\n"}, "seeds": ["t.py"]}
    new_key = jlv.leg_key("x", ctx["ids"], ctx["union"], ctx["composed"], root, ctx["seeds"])
    assert jlv.read_fresh(root, IDS, new_key) is None


def test_help_exits_zero_through_the_module_form_and_the_file_path_form():
    env = {**os.environ, "PYTHONPATH": str(Path(jlv.__file__).resolve().parents[3])}
    for argv in ([sys.executable, "-m", "coordinator_core.ops.dispatch_emit.joint_leg_verdict", "--help"],
                 [sys.executable, str(Path(jlv.__file__).resolve()), "--help"]):
        done = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert done.returncode == 0, done.stderr
