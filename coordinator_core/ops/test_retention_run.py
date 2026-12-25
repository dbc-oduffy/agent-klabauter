"""Tests for coordinator_core.ops.retention_run."""

from __future__ import annotations

import argparse
import importlib.util
import os
import time
import uuid
from pathlib import Path

import pytest

from coordinator_core.ops import retention_run

MB = 1024 * 1024
HOUR = 3600


def _file(path: Path, size: int, age_h: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size)
    t = time.time() - age_h * HOUR
    os.utime(path, (t, t))
    return path


def _fixture(home: Path):
    repo = home / "projects" / "r"
    ended, live = str(uuid.uuid4()), str(uuid.uuid4())
    old = _file(repo / f"{ended}.jsonl", 10, 49)
    big = _file(repo / f"{str(uuid.uuid4())}.jsonl", 251 * MB, 1)
    keep_live = _file(repo / f"{live}.jsonl", 300 * MB, 100)
    return old, big, keep_live, live


def test_run_deletes_ended_keeps_live_and_stamps(tmp_path):
    home = tmp_path / "home"
    old, big, keep_live, live = _fixture(home)
    out = retention_run.run_retention(
        claude_home=home, temp_root=tmp_path / "t", live_session_ids=frozenset({live}),
    )
    assert out["ran"] is True
    assert not old.exists() and not big.exists()
    assert keep_live.exists()
    assert (home / retention_run.STAMP_NAME).exists()
    assert not (home / retention_run.LOCK_NAME).exists()


def test_fresh_stamp_debounces_and_force_overrides(tmp_path):
    home = tmp_path / "home"
    old, _big, _kl, live = _fixture(home)
    (home / retention_run.STAMP_NAME).touch()
    kw = dict(claude_home=home, temp_root=tmp_path / "t", live_session_ids=frozenset({live}))
    assert retention_run.run_retention(**kw)["ran"] is False
    assert old.exists()
    assert retention_run.run_retention(force=True, **kw)["ran"] is True
    assert not old.exists()


def test_held_lock_skips_and_stale_lock_is_taken(tmp_path):
    home = tmp_path / "home"
    old, _big, _kl, live = _fixture(home)
    lock = home / retention_run.LOCK_NAME
    lock.touch()
    kw = dict(claude_home=home, temp_root=tmp_path / "t", live_session_ids=frozenset({live}))
    assert retention_run.run_retention(**kw)["ran"] is False
    assert old.exists()
    t = time.time() - 2 * HOUR
    os.utime(lock, (t, t))
    assert retention_run.run_retention(**kw)["ran"] is True
    assert not old.exists()


def test_unresolved_liveness_keeps_every_transcript(tmp_path, monkeypatch):
    from coordinator_core.ops import cruft_sweep

    home = tmp_path / "home"
    old, big, keep_live, _live = _fixture(home)
    monkeypatch.setattr(cruft_sweep, "box_live_session_ids", lambda: None)
    out = retention_run.run_retention(claude_home=home, temp_root=tmp_path / "t")
    assert out["ran"] is True
    assert old.exists() and big.exists() and keep_live.exists()


def test_apply_false_deletes_nothing_and_does_not_stamp(tmp_path):
    home = tmp_path / "home"
    old, _big, _kl, live = _fixture(home)
    retention_run.run_retention(
        claude_home=home, temp_root=tmp_path / "t", live_session_ids=frozenset({live}), apply=False,
    )
    assert old.exists()
    assert not (home / retention_run.STAMP_NAME).exists()


def _stub_other_legs(monkeypatch, home):
    from coordinator_core.ops import cache_caps, prune_claude_temp

    monkeypatch.setattr(retention_run, "_home", lambda _h: home)
    monkeypatch.setattr(retention_run, "_transcripts", lambda *_a: (0, 0))
    monkeypatch.setattr(cache_caps, "apply_caps", lambda **_k: [])
    monkeypatch.setattr(prune_claude_temp, "prune", lambda *_a, **_k: None)


def test_default_home_run_prunes_state_runs_and_reports_the_count(tmp_path, monkeypatch):
    from coordinator_core.ops import state_run_prune

    _stub_other_legs(monkeypatch, tmp_path / "home")
    seen = []
    monkeypatch.setattr(
        state_run_prune, "prune",
        lambda root, now=None, apply=True: seen.append((root, apply)) or {"files": 3, "runs": 1},
    )
    out = retention_run.run_retention(live_session_ids=frozenset(), force=True, repo_root=tmp_path)
    assert out["ran"] is True and out["state_run_files"] == 3
    assert seen == [(tmp_path, True)]


def test_fixture_home_and_apply_false_skip_the_state_run_prune(tmp_path, monkeypatch):
    from coordinator_core.ops import state_run_prune

    _stub_other_legs(monkeypatch, tmp_path / "home")
    monkeypatch.setattr(state_run_prune, "prune", lambda *_a, **_k: pytest.fail("pruned"))
    fixture = retention_run.run_retention(
        claude_home=tmp_path / "home", temp_root=tmp_path / "t", live_session_ids=frozenset(), force=True,
    )
    dry = retention_run.run_retention(live_session_ids=frozenset(), force=True, apply=False)
    assert "state_run_files" not in fixture and "state_run_files" not in dry


def test_census_flag_prints_one_json_line_and_runs_no_retention(tmp_path, monkeypatch, capsys):
    import json

    from coordinator_core.ops import state_run_prune

    monkeypatch.setattr(retention_run, "run_retention", lambda **_k: pytest.fail("ran retention"))
    seen = []
    monkeypatch.setattr(
        state_run_prune, "census",
        lambda root: seen.append(root) or {"repo_root": str(root), "runs": 1, "untracked_files": 2, "untracked_bytes": 3},
    )

    assert retention_run.main(["retention_run.py", "--census", str(tmp_path)]) == 0
    assert retention_run.main(["retention_run.py", "--census"]) == 0

    lines = capsys.readouterr().out.strip().splitlines()
    assert [json.loads(line)["untracked_files"] for line in lines] == [2, 2]
    assert seen == [str(tmp_path), retention_run._REPO_ROOT]


def test_no_census_flag_runs_one_retention(monkeypatch):
    seen = []
    monkeypatch.setattr(retention_run, "run_retention", lambda **k: seen.append(k) or {})

    assert retention_run.main(["retention_run.py", "--force"]) == 0
    assert seen == [{"force": True, "trigger": None}]


@pytest.mark.parametrize(("argv", "expected"), [([], "retention-run"), (["--trigger", "memory-governor"], "memory-governor")])
def test_deletions_carry_the_given_trigger(tmp_path, monkeypatch, argv, expected):
    from coordinator_core.ops.deletion_journal import current_trigger

    seen = []
    real = retention_run.run_retention
    monkeypatch.setattr(retention_run, "_transcripts", lambda *a: seen.append(current_trigger()) or (0, 0))
    monkeypatch.setattr(
        retention_run,
        "run_retention",
        lambda **k: real(claude_home=tmp_path / "home", temp_root=tmp_path / "t", live_session_ids=frozenset(), **k),
    )

    retention_run.main(["retention_run.py", "--force", *argv])

    assert seen == [expected]


def test_spawn_if_due_passes_the_trigger_to_the_child(tmp_path):
    calls = []
    spawn = lambda *a: calls.append(a[2]) or True
    retention_run.spawn_if_due(str(tmp_path), claude_home=tmp_path, spawn=spawn)
    retention_run.spawn_if_due(str(tmp_path), claude_home=tmp_path, spawn=spawn, trigger="memory-governor")
    assert calls == [["--trigger", "session-start:startup"], ["--trigger", "memory-governor"]]


def test_spawn_if_due_only_spawns_when_due(tmp_path):
    calls = []

    def spawn(root, script, args):
        calls.append((root, script))
        return True

    assert retention_run.spawn_if_due("R", claude_home=tmp_path, spawn=spawn) is True
    (tmp_path / retention_run.STAMP_NAME).touch()
    assert retention_run.spawn_if_due("R", claude_home=tmp_path, spawn=spawn) is False
    assert calls == [("R", "coordinator_core/ops/retention_run.py")]


def test_spawn_if_due_never_raises(tmp_path):
    def boom(*a):
        raise RuntimeError("x")

    assert retention_run.spawn_if_due("R", claude_home=tmp_path, spawn=boom) is False


def test_governor_loop_fires_retention_on_first_tick(monkeypatch):
    src = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "group-em-memory-governor.py"
    spec = importlib.util.spec_from_file_location("gov_for_retention", src)
    gov = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(__import__("sys").modules, "gov_for_retention", gov)
    spec.loader.exec_module(gov)
    fired = []
    args = argparse.Namespace(interval=0, max_pauses=3, resume_after=6, psi_full=10.0,
                              avail_pct=5.0, runaway_mb=0, runaway_every=6)
    gov.run(args, emit=lambda _l: None, sample=lambda: False, procs_fn=lambda: [],
            sleep=lambda _s: None, max_ticks=3, group_em_live_fn=lambda: True, retention_fn=lambda: fired.append(1))
    assert fired == [1]


@pytest.fixture
def _kept_box(tmp_path, monkeypatch):
    from coordinator_core.ops import kept_runs

    home = tmp_path / "kept-home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE", "CLAUDE_HOME", "COORDINATOR_SETTINGS_HOME", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setattr(kept_runs, "_registry_repo_roots", lambda: [])
    repo = tmp_path / "kept-repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".coordinator-local").mkdir()
    return repo


def _kept_list(repo, body):
    (repo / ".coordinator-local" / "kept-runs.json").write_text(body, encoding="utf-8")


@pytest.mark.parametrize(("body", "other_goes"), [("listed", True), ("[1", False)])
def test_forced_run_keeps_a_listed_runs_transcript(_kept_box, tmp_path, body, other_goes):
    import json

    from coordinator_core.ops.discover_working_repos import encode_projects_dir_name

    repo = _kept_box
    listed, other = str(uuid.uuid4()), str(uuid.uuid4())
    record = repo / "state" / "warp" / "ask-listed-aaaa"
    record.mkdir(parents=True)
    (record / "run.json").write_text(json.dumps({"session_id": listed}), encoding="utf-8")
    _kept_list(repo, '{"runs": ["aaaa"]}' if body == "listed" else body)
    home = tmp_path / "home"
    folder = home / "projects" / encode_projects_dir_name(os.path.realpath(repo))
    kept = _file(folder / f"{listed}.jsonl", 10, 49)
    gone = _file(folder / f"{other}.jsonl", 10, 49)
    out = retention_run.run_retention(
        claude_home=home, temp_root=tmp_path / "t", live_session_ids=frozenset(), force=True, repo_root=repo,
    )
    assert out["ran"] is True and kept.stat().st_size == 10
    assert gone.exists() is not other_goes
