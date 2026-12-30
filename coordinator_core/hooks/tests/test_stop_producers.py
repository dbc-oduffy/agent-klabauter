from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import stop_dispatch
from coordinator_core.hooks import stop_producers as m
from coordinator_core.win_portability import no_console_creationflags

_SID = "11111111-2222-4333-8444-555555555555"
_OTHER_SID = "99999999-2222-4333-8444-555555555555"
_CAPS_OVERRIDE = "MACHINE_LOCAL_DISK_BUDGET_CAPS"
_UV_CAP = "COORDINATOR_DISK_BUDGET_UV_CAP"
_REPORT_ONLY = "COORDINATOR_DISK_BUDGET_REPORT_ONLY"
_LIB = Path(__file__).resolve().parents[3] / "coordinator" / "lib"
_HEAD_A = "a" * 40
_HEAD_B = "b" * 40


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for name in (m._SWEEP_KILL_SWITCH, m._SWEEP_HOURS_ENV, m._FRESHNESS_HOURS_ENV,
                 "CLAUDE_HOME", "COORDINATOR_SETTINGS_HOME", _CAPS_OVERRIDE):
        monkeypatch.delenv(name, raising=False)
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.setattr(m, "_child_script", lambda name: str(tmp_path / name))
    return home


@pytest.fixture
def sweeps(env, monkeypatch):
    calls = []
    monkeypatch.setattr(m._disk_budget(), "spawn_detached", lambda argv, env, cwd: calls.append((argv, env, cwd)))
    return calls


@pytest.fixture
def probes(env, monkeypatch):
    calls = []
    monkeypatch.setattr(m, "_spawn_probes", lambda *args: calls.append(args))
    name = "update-docs-probes" + (".exe" if sys.platform == "win32" else "")
    bin_dir = env / ".agent-coordinator-settings" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / name).write_text("", encoding="utf-8")
    return calls


def _sweep_stamp(home):
    return home / ".claude" / "disk-budget" / "last-sweep.json"


def _age_file(path, seconds):
    then = time.time() - seconds
    os.utime(path, (then, then))


def _put_sweep_stamp(home, seconds_old):
    path = _sweep_stamp(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ts": time.time() - seconds_old}), encoding="utf-8")
    _age_file(path, seconds_old)


def test_expired_sweep_stamp_starts_one_child(env, sweeps, tmp_path):
    _put_sweep_stamp(env, 7 * 3600)
    payload = {"env": {"COORDINATOR_PROBE_MARK": "session"}, "cwd": str(tmp_path)}
    m.disk_budget_sweep(payload)
    m.disk_budget_sweep(payload)
    assert len(sweeps) == 1
    argv, child_env, cwd = sweeps[0]
    assert cwd == str(tmp_path)
    assert child_env["COORDINATOR_PROBE_MARK"] == "session"
    assert argv[:3] == [sys.executable, str(tmp_path / m._SWEEP_CHILD), "--child"]
    assert argv[3] == "--max-wall-s"


def test_fresh_sweep_stamp_starts_none(env, sweeps, tmp_path):
    _put_sweep_stamp(env, 60)
    m.disk_budget_sweep({"cwd": str(tmp_path)})
    assert sweeps == []


@pytest.mark.parametrize(
    "payload",
    [{"agent_id": "a1"}, {"env": {m._SWEEP_KILL_SWITCH: "1"}}, {"cwd": ""}, {"cwd": 7}, {"cwd": "no-such-dir"}],
)
def test_sweep_skips(env, sweeps, payload, tmp_path):
    m.disk_budget_sweep({"cwd": str(tmp_path), **payload})
    assert sweeps == []
    assert not _sweep_stamp(env).exists()


def test_sweep_throttle_reads_payload_env(env, sweeps, tmp_path):
    _put_sweep_stamp(env, 2 * 3600)
    m.disk_budget_sweep({"cwd": str(tmp_path), "env": {m._SWEEP_HOURS_ENV: "1"}})
    assert len(sweeps) == 1
    assert sweeps[0][1][m._SWEEP_HOURS_ENV] == "1"


def test_engine_settings_do_not_reach_the_sweep(env, sweeps, tmp_path, monkeypatch):
    monkeypatch.setenv(m._SWEEP_HOURS_ENV, "1")
    monkeypatch.setenv("COORDINATOR_DISK_BUDGET_CACHE_TOTAL_CAP", "1")
    _put_sweep_stamp(env, 2 * 3600)
    m.disk_budget_sweep({"cwd": str(tmp_path)})
    assert sweeps == []
    _put_sweep_stamp(env, 7 * 3600)
    m.disk_budget_sweep({"cwd": str(tmp_path)})
    assert len(sweeps) == 1
    assert not [k for k in sweeps[0][1] if k.startswith("COORDINATOR_DISK_BUDGET_")]


def _together(count, call):
    barrier = threading.Barrier(count)

    def run():
        barrier.wait()
        call()

    threads = [threading.Thread(target=run) for _ in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def test_sessions_stopping_together_start_one_sweep(env, sweeps, tmp_path):
    for _ in range(10):
        sweeps.clear()
        _put_sweep_stamp(env, 7 * 3600)
        _together(8, lambda: m.disk_budget_sweep({"cwd": str(tmp_path)}))
        assert len(sweeps) == 1


def test_a_claim_left_by_a_killed_process_is_taken_over(env, sweeps, tmp_path):
    _put_sweep_stamp(env, 7 * 3600)
    claim = _sweep_stamp(env).with_name("last-sweep.json.claim")
    claim.write_text("", encoding="utf-8")
    m.disk_budget_sweep({"cwd": str(tmp_path)})
    assert sweeps == []
    _age_file(claim, m._CLAIM_STALE_S + 5)
    m.disk_budget_sweep({"cwd": str(tmp_path)})
    assert len(sweeps) == 1
    assert not claim.exists()


def test_no_sweep_child_script_writes_no_stamp(env, sweeps, monkeypatch, tmp_path):
    monkeypatch.setattr(m, "_child_script", lambda name: None)
    m.disk_budget_sweep({"cwd": str(tmp_path)})
    assert sweeps == []
    assert not _sweep_stamp(env).exists()


def _set_head(repo, sha):
    (repo / ".git" / "refs" / "heads" / "main").write_text(sha + "\n", encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git" / "refs" / "heads").mkdir(parents=True)
    (root / ".git" / "objects").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    _set_head(root, _HEAD_A)
    (root / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    marker = root / ".coordinator-local" / "coordinator-sessions" / _SID
    marker.mkdir(parents=True)
    (marker / "em-role-asserted").write_text("", encoding="utf-8")
    return root


def _payload(repo, **extra):
    return {"cwd": str(repo), "session_id": _SID, **extra}


def _state(repo):
    return repo / ".coordinator-local" / "freshness-autofire"


def _reasons(repo):
    lines = (_state(repo) / "fired.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line)["reason"] for line in lines]


def _put_stamp(repo, seconds_old, **fields):
    path = _state(repo) / "last-check.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields), encoding="utf-8")
    _age_file(path, seconds_old)


def test_expired_freshness_stamp_starts_one_child(probes, repo):
    _put_stamp(repo, 25 * 3600, head=_HEAD_A)
    payload = _payload(repo, env={"COORDINATOR_PROBE_MARK": "session"})
    m.freshness_autofire(payload)
    m.freshness_autofire(payload)
    assert len(probes) == 1
    script, root, session_id, due_dir, child_env = probes[0]
    assert child_env["COORDINATOR_PROBE_MARK"] == "session"
    assert session_id == _SID
    assert os.path.samefile(root, repo)
    assert os.path.basename(due_dir) == _SID
    assert _reasons(repo) == ["probes-spawned"]


def test_sessions_stopping_together_start_one_probe_run(probes, repo):
    for _ in range(10):
        probes.clear()
        _put_stamp(repo, 25 * 3600, head=_HEAD_A)
        _together(8, lambda: m.freshness_autofire(_payload(repo)))
        assert len(probes) == 1


def test_a_stamp_rewritten_after_the_age_read_starts_none(probes, repo, monkeypatch):
    _put_stamp(repo, 25 * 3600, head=_HEAD_A)
    real_age = m._age

    def age_then_rewrite(path):
        age = real_age(path)
        if os.path.basename(str(path)) == "last-check.json":
            _put_stamp(repo, 0, head=_HEAD_A, ts=time.time())
        return age

    monkeypatch.setattr(m, "_age", age_then_rewrite)
    m.freshness_autofire(_payload(repo))
    assert probes == []


def test_an_unchanged_repo_is_checked_again_only_on_another_day(probes, repo, monkeypatch):
    monkeypatch.setattr(m.time, "localtime", lambda *_a: (2026, 1, 1))
    _put_stamp(repo, 25 * 3600, head=_HEAD_A)
    m.freshness_autofire(_payload(repo))
    assert probes == []


def test_the_probes_run_as_the_sweep_does_below_normal_priority(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(m._disk_budget(), "spawn_detached", lambda argv, env, cwd: calls.append((argv, env, cwd)))
    m._spawn_probes("child.py", str(tmp_path), "s", "due", {"A": "1"})
    assert calls == [([sys.executable, "child.py", "--child", "--repo", str(tmp_path), "--session-id", "s",
                       "--due-dir", "due"], {"A": "1"}, str(tmp_path))]


def test_fresh_freshness_stamp_starts_none(probes, repo):
    _put_stamp(repo, 3600, head=_HEAD_A)
    m.freshness_autofire(_payload(repo))
    assert probes == []


@pytest.mark.parametrize("seconds_old,fired", [(200, 0), (400, 1)])
def test_moved_head_fires_after_minimum_recheck(probes, repo, seconds_old, fired):
    _put_stamp(repo, seconds_old, head=_HEAD_A)
    _set_head(repo, _HEAD_B)
    m.freshness_autofire(_payload(repo))
    assert len(probes) == fired


def test_recent_fire_is_recorded_not_repeated(probes, repo):
    _put_stamp(repo, 400, head=_HEAD_B, fired_ts=time.time() - 400)
    m.freshness_autofire(_payload(repo))
    assert probes == []
    assert _reasons(repo) == ["fired-within-window"]


def test_missing_probe_bin_is_recorded(probes, repo, env):
    for path in (env / ".agent-coordinator-settings" / "bin").iterdir():
        path.unlink()
    m.freshness_autofire(_payload(repo))
    assert probes == []
    assert _reasons(repo) == ["probe-bin-unresolvable"]


def test_no_freshness_child_script_writes_no_stamp(probes, repo, monkeypatch):
    monkeypatch.setattr(m, "_child_script", lambda name: None)
    m.freshness_autofire(_payload(repo))
    assert probes == []
    assert not _state(repo).exists()


@pytest.mark.parametrize("drop", ["subagent", "marker", "dev-sentinel", "session"])
def test_freshness_preconditions(probes, repo, drop):
    payload = _payload(repo)
    if drop == "subagent":
        payload["agent_id"] = "a1"
    elif drop == "marker":
        (repo / ".coordinator-local" / "coordinator-sessions" / _SID / "em-role-asserted").unlink()
    elif drop == "dev-sentinel":
        (repo / ".coordinator-dev-repo").unlink()
    else:
        payload["session_id"] = ""
    m.freshness_autofire(payload)
    assert probes == []


# --- the caps key and caps the engine was never sent, entered through hooks.stop_dispatch ----

# What the sweep child does: a policy from its own environment, then both pruners.
_CHILD_CODE = """
import dataclasses, json, os, sys, time
from pathlib import Path
lib = Path(sys.argv[1])
sys.path[:0] = [str(lib), str(lib.parents[1])]  # this checkout, ahead of any installed engine
import disk_budget as d
trees = Path(sys.argv[2])
policy = d.Policy.from_env(os.environ)
roots = d.Roots(projects=trees / "projects", cache=trees / "cache", uv_cache=trees / "cache" / "uv",
                huggingface=trees / "cache" / "huggingface", codex_runtimes=trees / "cache" / "codex-runtimes",
                state_dir=trees / "state")
deadline = time.monotonic() + 60
reports = [d.prune_projects(policy, deadline, roots=roots), d.prune_cache(policy, deadline, roots=roots)]
print(json.dumps({"policy": dataclasses.asdict(policy), "freed": [r.freed_bytes for r in reports],
                  "log": [line for r in reports for line in r.log]}))
"""


def _set_key(tmp_path, value):
    (tmp_path / "registry" / "registry.local.toml").write_text(
        f'"disk_budget.caps" = "{value}"\n', encoding="utf-8"
    )


def _aged_trees(root):
    """One small aged unit for each pruner; both sit under every default cap."""
    files = [root / "projects" / "proj" / "sess" / "tool-results" / "out.txt",
             root / "cache" / "codex-runtimes" / "v1" / "bin.dat"]
    then = time.time() - 48 * 3600
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 1024)
        for node in (path, path.parent):
            os.utime(node, (then, then))
    return files


def _stop(repo, sweeps, env=None):
    """One top-level Stop through the op; returns the environment and folder of the child."""
    sweeps.clear()
    _put_sweep_stamp(repo.parent / "home", 7 * 3600)
    payload = {"cwd": str(repo), "session_id": _OTHER_SID, "env": env or {}}
    asyncio.run(stop_dispatch._handler({"payload": payload}))
    assert len(sweeps) == 1
    return sweeps[0][1], sweeps[0][2]


def _run_child(captured, trees):
    child_env, cwd = captured
    done = subprocess.run(
        [sys.executable, "-c", _CHILD_CODE, str(_LIB), str(trees)],
        env=child_env, cwd=cwd, capture_output=True, text=True, timeout=120,
        **no_console_creationflags(),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _put_note(home, text):
    path = home / ".claude" / "disk-budget" / "session-caps" / f"{_OTHER_SID}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_a_cap_raised_in_the_key_is_honoured(env, sweeps, repo, tmp_path):
    files = _aged_trees(tmp_path / "trees")
    _set_key(tmp_path, "projects_cap=1000000,codex_keep=5")
    kept = _run_child(_stop(repo, sweeps), tmp_path / "trees")
    assert (kept["policy"]["projects_cap"], kept["policy"]["report_only"]) == (1000000, "")
    assert all(f.exists() for f in files)
    _set_key(tmp_path, "projects_cap=10,codex_keep=0")
    _run_child(_stop(repo, sweeps), tmp_path / "trees")
    assert not any(f.exists() for f in files)


def test_a_malformed_key_deletes_nothing_and_says_so_once(env, sweeps, repo, tmp_path):
    files = _aged_trees(tmp_path / "trees")
    _set_key(tmp_path, "projects_cap=10,codex_keep=junk")
    ran = _run_child(_stop(repo, sweeps), tmp_path / "trees")
    assert all(f.exists() for f in files)
    assert ran["freed"] == [0, 0]
    assert sum("disk_budget.caps is malformed" in line for line in ran["log"]) == 1


def test_no_key_and_no_note_leaves_the_default_policy(env, sweeps, repo, tmp_path):
    captured = _stop(repo, sweeps)
    assert _REPORT_ONLY not in captured[0]
    ran = _run_child(captured, tmp_path / "trees")
    assert ran["policy"] == dataclasses.asdict(m._disk_budget().Policy())


@pytest.mark.parametrize("note,named", [(json.dumps({"names": [_UV_CAP]}), _UV_CAP),
                                        (json.dumps({"names": [_CAPS_OVERRIDE]}), _CAPS_OVERRIDE),
                                        ("not json", "session cap note cannot be read")])
def test_a_cap_the_engine_was_never_sent_starts_a_report_only_child(env, sweeps, repo, tmp_path, note, named):
    files = _aged_trees(tmp_path / "trees")
    _set_key(tmp_path, "projects_cap=10,codex_keep=0")
    _put_note(env, note)
    captured = _stop(repo, sweeps)
    assert named in captured[0][_REPORT_ONLY]
    ran = _run_child(captured, tmp_path / "trees")
    assert all(f.exists() for f in files)
    assert sum(named in line for line in ran["log"]) == 1


def test_a_noted_cap_the_payload_carries_is_not_report_only(env, sweeps, repo):
    _put_note(env, json.dumps({"names": [_UV_CAP]}))
    child_env = _stop(repo, sweeps, {_UV_CAP: "5"})[0]
    assert child_env[_UV_CAP] == "5"
    assert _REPORT_ONLY not in child_env


def test_the_engines_caps_override_does_not_reach_the_sweep(env, sweeps, repo, monkeypatch):
    monkeypatch.setenv(_CAPS_OVERRIDE, "uv_cap=1")
    assert _CAPS_OVERRIDE not in _stop(repo, sweeps)[0]
    assert _stop(repo, sweeps, {_CAPS_OVERRIDE: "uv_cap=2"})[0][_CAPS_OVERRIDE] == "uv_cap=2"


def test_the_keys_throttle_applies_to_the_early_stamp_check(env, sweeps, tmp_path):
    _set_key(tmp_path, "throttle_hours=1")
    _put_sweep_stamp(env, 2 * 3600)
    m.disk_budget_sweep({"cwd": str(tmp_path)})
    assert len(sweeps) == 1
