"""Interface tests for the disk-budget enforcer: Policy shape, spawn_detached, sweep_lock, and the
falsifiers for the nested-workflow prune, unbounded CLI, throttle predicate, child wall cap and the
absence of any OS scheduler entry. Fixture trees live under tmp_path only.

The CLI and hook scripts live in DoE (`coordinator/bin`, `hooks/scripts`); tests that load them skip
where they are absent.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_LIB = Path(__file__).resolve().parents[1]
_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_LIB))
import disk_budget  # noqa: E402
from disk_budget import GiB, Policy, resolve_roots  # noqa: E402

_CLI = _ROOT / "bin" / "disk-budget-sweep.py"
_STOP_HOOK = _ROOT / "hooks" / "scripts" / "stop-disk-budget-sweep.py"
_START_HOOK = _ROOT / "hooks" / "scripts" / "session-start-disk-budget.py"

HOUR = 3600.0
MiB = 1024 * 1024


def _needs(path: Path):
    return pytest.mark.skipif(not path.is_file(), reason=f"{path.name} ships from DoE, absent here")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _file(path: Path, size: int, age_hours: float, now: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size)
    t = now - age_hours * HOUR
    os.utime(path, (t, t))
    return path


# --- Policy shape ---------------------------------------------------------------------------

def test_cache_total_cap_is_8_gib():
    assert Policy().cache_total_cap == 8 * GiB


def test_deadline_none_is_unbounded():
    assert Policy(deadline_s=None).deadline_at(100.0) == math.inf
    assert Policy(deadline_s=25).deadline_at(100.0) == 125.0
    assert Policy().deadline_s == 25


def test_from_env_still_overrides_cache_total_cap():
    assert Policy.from_env({"COORDINATOR_DISK_BUDGET_CACHE_TOTAL_CAP": "123"}).cache_total_cap == 123


# --- machine-local key, report-only and the session note ------------------------------------

@pytest.fixture(autouse=True)
def _isolated_registry(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.delenv("MACHINE_LOCAL_DISK_BUDGET_CAPS", raising=False)
    return registry


def _set_key(registry: Path, toml_value: str) -> None:
    (registry / "registry.local.toml").write_text(f'"disk_budget.caps" = {toml_value}\n', encoding="utf-8")


def test_no_variable_and_no_key_is_the_default_policy():
    assert Policy.from_env({}) == Policy()


def test_blank_key_is_no_key(_isolated_registry):
    _set_key(_isolated_registry, '"  "')
    assert Policy.from_env({}) == Policy()


def test_key_field_is_used_and_the_environment_wins(_isolated_registry):
    _set_key(_isolated_registry, '"uv_cap=1024, codex_keep=5,deadline_s=2.5"')
    keyed = Policy.from_env({})
    assert (keyed.uv_cap, keyed.codex_keep, keyed.deadline_s, keyed.report_only) == (1024, 5, 2.5, "")
    mixed = Policy.from_env({"COORDINATOR_DISK_BUDGET_UV_CAP": "2048"})
    assert (mixed.uv_cap, mixed.codex_keep, mixed.report_only) == (2048, 5, "")


@pytest.mark.parametrize("value", [
    '"uv_cap"', '"uv_cap=1,"', '"no_such=1"', '"report_only=1"', '"uv_cap=1,uv_cap=2"',
    '"uv_cap=-1"', '"uv_cap=nan"', '"hf_cap=inf"', '"uv_cap=deadline"', "{ uv_cap = 1 }",
])
def test_malformed_key_is_report_only_and_keeps_defaults(_isolated_registry, value):
    _set_key(_isolated_registry, value)
    policy = Policy.from_env({})
    assert "disk_budget.caps" in policy.report_only
    assert "deadline" not in policy.report_only
    assert dataclasses.replace(policy, report_only="") == Policy()


@pytest.mark.parametrize("field,raw", [("codex_keep", "0.5"), ("uv_cap", "0.9")])
def test_fractional_value_for_an_int_field_is_unreadable_never_zero(_isolated_registry, field, raw):
    env_name = f"COORDINATOR_DISK_BUDGET_{field.upper()}"
    by_env = Policy.from_env({env_name: raw})
    assert getattr(by_env, field) == getattr(Policy(), field) and env_name in by_env.report_only
    _set_key(_isolated_registry, f'"{field}={raw}"')
    by_key = Policy.from_env({})
    assert getattr(by_key, field) == getattr(Policy(), field) and "disk_budget.caps" in by_key.report_only


def test_explicit_zero_is_a_zero_cap(_isolated_registry):
    policy = Policy.from_env({"COORDINATOR_DISK_BUDGET_CODEX_KEEP": "0"})
    assert (policy.codex_keep, policy.report_only) == (0, "")


def test_unparseable_registry_file_is_report_only(_isolated_registry):
    (_isolated_registry / "registry.local.toml").write_text("not = = toml", encoding="utf-8")
    assert "cannot be read" in Policy.from_env({}).report_only


def test_unimportable_resolver_is_report_only(monkeypatch):
    monkeypatch.setitem(sys.modules, "coordinator_core.machine_resolver", None)
    assert "cannot be read" in Policy.from_env({}).report_only


@pytest.mark.parametrize("raw", ["junk", "nan", "inf", "-1"])
def test_malformed_variable_keeps_the_default_and_is_report_only(_isolated_registry, raw):
    _set_key(_isolated_registry, '"hf_cap=1"')
    policy = Policy.from_env({"COORDINATOR_DISK_BUDGET_HF_CAP": raw})
    assert policy.hf_cap == Policy().hf_cap
    assert "COORDINATOR_DISK_BUDGET_HF_CAP" in policy.report_only


def test_engine_report_only_variable_sets_the_reason():
    policy = Policy.from_env({"COORDINATOR_DISK_BUDGET_REPORT_ONLY": "session set UV_CAP; deadline"})
    assert policy.report_only == "session set UV_CAP; DEADLINE"


def _session(monkeypatch, tmp_path, session_id="sess-1"):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session_id)
    for name in [k for k in os.environ if k.startswith(disk_budget.ENV_PREFIX)]:
        monkeypatch.delenv(name)
    return home / ".claude" / "disk-budget"


def test_no_argument_form_records_names_and_removes_the_note(monkeypatch, tmp_path):
    state = _session(monkeypatch, tmp_path)
    stale = state / "session-caps" / "old.json"
    stale.parent.mkdir(parents=True)
    stale.write_text('{"names": []}', encoding="utf-8")
    then = time.time() - 31 * 24 * HOUR
    os.utime(stale, (then, then))
    monkeypatch.setenv("COORDINATOR_DISK_BUDGET_UV_CAP", "1024")
    monkeypatch.setenv("COORDINATOR_DISK_BUDGET_HF_CAP", " ")
    monkeypatch.setenv("COORDINATOR_DISK_BUDGET_REPORT_ONLY", "x")
    Policy.from_env()
    assert disk_budget.session_cap_names(state, "sess-1") == {"COORDINATOR_DISK_BUDGET_UV_CAP"}
    assert [p.name for p in stale.parent.iterdir()] == ["sess-1.json"]
    monkeypatch.delenv("COORDINATOR_DISK_BUDGET_UV_CAP")
    monkeypatch.delenv("COORDINATOR_DISK_BUDGET_HF_CAP")
    Policy.from_env()
    assert disk_budget.session_cap_names(state, "sess-1") == frozenset()
    assert list(stale.parent.iterdir()) == []


@pytest.mark.parametrize(
    "raw, names",
    [("uv_cap=1024", {"MACHINE_LOCAL_DISK_BUDGET_CAPS"}), (" ", frozenset())],
)
def test_note_names_the_key_override_only_when_non_blank(monkeypatch, tmp_path, raw, names):
    state = _session(monkeypatch, tmp_path)
    monkeypatch.setenv("MACHINE_LOCAL_DISK_BUDGET_CAPS", raw)
    Policy.from_env()
    assert disk_budget.session_cap_names(state, "sess-1") == names


def test_explicit_mapping_and_unsafe_session_id_write_no_note(monkeypatch, tmp_path):
    state = _session(monkeypatch, tmp_path, session_id="../escape")
    monkeypatch.setenv("COORDINATOR_DISK_BUDGET_UV_CAP", "1024")
    Policy.from_env()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    Policy.from_env(os.environ)
    assert not state.exists()


@pytest.mark.parametrize("body", ["not json", "{}", '{"names": [1]}', "[]"])
def test_unreadable_session_note_raises(tmp_path, body):
    note = tmp_path / "session-caps" / "sess-1.json"
    note.parent.mkdir()
    note.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError):
        disk_budget.session_cap_names(tmp_path, "sess-1")


def test_a_note_that_cannot_be_written_does_not_break_from_env(monkeypatch, tmp_path):
    state = _session(monkeypatch, tmp_path)
    state.parent.mkdir(parents=True)
    state.write_text("", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_DISK_BUDGET_UV_CAP", "1024")
    assert Policy.from_env().uv_cap == 1024


# --- spawn_detached -------------------------------------------------------------------------

class _FakePopen:
    calls: list = []

    def __init__(self, argv, **kwargs):
        type(self).calls.append((argv, kwargs))
        self.pid = 4242


@pytest.mark.parametrize("nice", ["/usr/bin/nice", None])
def test_spawn_detached_posix_starts_new_session_at_low_priority(monkeypatch, nice):
    _FakePopen.calls = []
    monkeypatch.setattr(disk_budget.shutil, "which", lambda name: nice if name == "nice" else None)
    monkeypatch.setattr(disk_budget.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(disk_budget.sys, "platform", "linux")
    assert disk_budget.spawn_detached(["x", "--apply"]) == 4242
    argv, kw = _FakePopen.calls[0]
    assert argv == ([nice, "-n", "10"] if nice else []) + ["x", "--apply"]
    assert kw["start_new_session"] is True and "creationflags" not in kw
    assert kw["stdin"] == kw["stdout"] == kw["stderr"] == subprocess.DEVNULL


def test_spawn_detached_windows_uses_detached_windowless_low_priority_flags(monkeypatch):
    _FakePopen.calls = []
    monkeypatch.setattr(disk_budget.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(disk_budget.sys, "platform", "win32")
    disk_budget.spawn_detached(["x"])
    _, kw = _FakePopen.calls[0]
    assert kw["creationflags"] == 0x00000200 | 0x08000000 | 0x00004000
    assert "start_new_session" not in kw


@pytest.mark.parametrize("env", [{"COORDINATOR_PROBE_MARK": "session"}, {}, None])
def test_spawn_detached_hands_env_to_child_or_inherits(monkeypatch, env):
    _FakePopen.calls = []
    monkeypatch.setattr(disk_budget.subprocess, "Popen", _FakePopen)
    if env is None:
        disk_budget.spawn_detached(["x"])
    else:
        disk_budget.spawn_detached(["x"], env=env)
    _, kw = _FakePopen.calls[0]
    assert kw["env"] == env


def test_spawn_detached_starts_the_child_in_the_given_folder(tmp_path):
    marker = tmp_path / "where"
    disk_budget.spawn_detached(
        [sys.executable, "-c", "import os, pathlib; pathlib.Path('where').write_text(os.getcwd())"],
        cwd=str(tmp_path),
    )
    deadline = time.time() + 20
    while time.time() < deadline and not (marker.exists() and marker.read_text()):
        time.sleep(0.05)
    assert os.path.samefile(marker.read_text(), tmp_path)


def test_spawn_detached_child_really_outlives_call(tmp_path):
    marker = tmp_path / "ran"
    pid = disk_budget.spawn_detached(
        [sys.executable, "-c", f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ok')"]
    )
    assert pid > 0
    deadline = time.time() + 15
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert marker.read_text() == "ok"


# --- sweep_lock -----------------------------------------------------------------------------

def test_sweep_lock_is_exclusive_and_released(tmp_path):
    with disk_budget.sweep_lock(tmp_path) as first:
        assert first is True
        info = json.loads((tmp_path / disk_budget.LOCK_NAME).read_text())
        assert info["pid"] == os.getpid() and "started" in info
        with disk_budget.sweep_lock(tmp_path) as second:
            assert second is False
        assert (tmp_path / disk_budget.LOCK_NAME).exists()  # loser never releases the holder's lock
    assert not (tmp_path / disk_budget.LOCK_NAME).exists()
    with disk_budget.sweep_lock(tmp_path) as again:
        assert again is True


def test_sweep_lock_takes_over_when_pid_is_gone(tmp_path):
    (tmp_path / disk_budget.LOCK_NAME).write_text(json.dumps({"pid": 2**22 + 12345, "started": time.time()}))
    with disk_budget.sweep_lock(tmp_path) as got:
        assert got is True


def test_sweep_lock_takes_over_when_older_than_twice_max_sweep(tmp_path):
    old = time.time() - 2 * disk_budget.MAX_SWEEP_S - 60
    (tmp_path / disk_budget.LOCK_NAME).write_text(json.dumps({"pid": os.getpid(), "started": old}))
    with disk_budget.sweep_lock(tmp_path) as got:
        assert got is True


def test_sweep_lock_refuses_live_young_holder_and_corrupt_lock_is_stale(tmp_path):
    (tmp_path / disk_budget.LOCK_NAME).write_text(json.dumps({"pid": os.getpid(), "started": time.time()}))
    with disk_budget.sweep_lock(tmp_path) as got:
        assert got is False
    corrupt = tmp_path / disk_budget.LOCK_NAME
    corrupt.write_text("not json")
    with disk_budget.sweep_lock(tmp_path) as got:
        assert got is False  # fresh and unreadable: the holder may be mid-write
    old = time.time() - 2 * disk_budget.LOCK_WRITE_GRACE_S
    os.utime(corrupt, (old, old))
    with disk_budget.sweep_lock(tmp_path) as got:
        assert got is True


# --- pinned falsifiers -----------------------------------------------------------------------

def test_nested_workflow_subagents_aged_30h_are_pruned(tmp_path):
    now = 1_800_000_000.0
    home = tmp_path / "home"
    proj = home / ".claude" / "projects" / "-Users-x-proj"
    wf = proj / "sess-old" / "subagents" / "workflows" / "wf_abc123"
    gone = [
        _file(wf / "agent-a1.jsonl", 3 * MiB, 30, now),
        _file(wf / "agent-a1.meta.json", 1, 30, now),
        _file(wf / "agent-b2.jsonl", 3 * MiB, 30, now),
    ]
    fresh = _file(proj / "sess-old" / "subagents" / "workflows" / "wf_fresh" / "agent-c3.jsonl", 3 * MiB, 1, now)
    roots = resolve_roots(home=home)
    policy = Policy(projects_cap=1 * GiB)
    report = disk_budget.prune_projects(policy, time.monotonic() + 60, roots=roots, now=now, apply=True)
    assert report.freed_bytes >= 6 * MiB
    assert not any(p.exists() for p in gone)
    assert fresh.exists()


@_needs(_CLI)
def test_cli_runs_sweep_unbounded(monkeypatch, capsys):
    cli = _load("disk_budget_sweep_cli_under_test", _CLI)
    seen = {}

    class _Hook:
        @staticmethod
        def run_sweep(**kwargs):
            seen.update(kwargs)
            return {"freed_bytes": 0, "per_root": {}, "log": [], "still_over": False}

    monkeypatch.setattr(cli, "_load_hook", lambda: _Hook)
    assert cli.main(["--apply"]) == 0
    assert "deadline_s" in seen and seen["deadline_s"] is None


# --- throttle predicate and child cap --------------------------------------------------------

def test_child_max_wall_is_30_minutes():
    assert disk_budget.CHILD_MAX_WALL_S == 1800


def test_sweep_due_true_on_missing_or_expired_stamp_false_inside_throttle(tmp_path):
    policy = Policy()
    wall = 1_800_000_000.0
    assert disk_budget.sweep_due(tmp_path, policy, wall) is True  # missing
    stamp = tmp_path / disk_budget.STAMP_NAME
    stamp.write_text(json.dumps({"ts": wall - 7 * HOUR}))
    assert disk_budget.sweep_due(tmp_path, policy, wall) is True  # expired
    stamp.write_text(json.dumps({"ts": wall - 5 * HOUR}))
    assert disk_budget.sweep_due(tmp_path, policy, wall) is False  # inside 6 h
    stamp.write_text("not json")
    assert disk_budget.sweep_due(tmp_path, policy, wall) is True  # unreadable counts as missing


def _stop_producer(monkeypatch, tmp_path, stamp_age_s):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("COORDINATOR_DISK_BUDGET_THROTTLE_HOURS", raising=False)
    if stamp_age_s is not None:
        stamp = home / ".claude" / "disk-budget" / disk_budget.STAMP_NAME
        stamp.parent.mkdir(parents=True)
        stamp.write_text(json.dumps({"ts": time.time() - stamp_age_s}))
    calls: list = []
    monkeypatch.setattr(disk_budget, "spawn_detached", lambda argv: calls.append(list(argv)) or 1)
    mod = _load("stop_disk_budget_sweep_pin", _STOP_HOOK)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("{}"))
    assert mod.main() == 0
    return calls


@_needs(_STOP_HOOK)
def test_stop_producer_spawns_child_when_due_and_nothing_inside_throttle(monkeypatch, tmp_path):
    assert len(_stop_producer(monkeypatch, tmp_path / "due", 7 * HOUR)) == 1
    assert _stop_producer(monkeypatch, tmp_path / "fresh", 1 * HOUR) == []


@_needs(_STOP_HOOK)
def test_child_argv_carries_max_wall_s_cap(monkeypatch, tmp_path):
    (argv,) = _stop_producer(monkeypatch, tmp_path / "due", None)
    assert argv[argv.index("--max-wall-s") + 1] == str(disk_budget.CHILD_MAX_WALL_S)
    assert "--child" in argv


@_needs(_START_HOOK)
def test_child_stops_at_the_cap(monkeypatch):
    hook = _load("session_start_disk_budget_pin", _START_HOOK)
    seen = {}
    monkeypatch.setattr(hook, "run_sweep", lambda **kw: seen.update(kw))
    hook._run_child(1800.0)
    assert seen["deadline_s"] == 1800.0 and seen["ignore_throttle"] is True


# --- no OS scheduler -------------------------------------------------------------------------

_SCHEDULER_WORDS = ("launch" + "d", "sch" + "tasks", "system" + "d", "cron" + "tab")
_DISK_BUDGET_WORDS = ("disk-budget", "disk_budget")


_SELF_PAIR = ("coordinator/lib/tests/test_lib_disk_budget_interface.py", "coordinator/tests/test_disk_budget_interface.py")


def _scheduler_offenders(repo, exempt):
    offenders = []
    for top in (repo / "coordinator", repo / "setup"):
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = [d for d in dirnames if d not in {"docs", "__pycache__", ".git", "node_modules"}]
            for name in filenames:
                path = Path(dirpath) / name
                if path.resolve() in exempt:
                    continue
                try:
                    text = path.read_text(encoding="utf-8").lower()
                except (OSError, UnicodeDecodeError):
                    continue
                if any(w in text for w in _SCHEDULER_WORDS) and any(w in text for w in _DISK_BUDGET_WORDS):
                    offenders.append(path.relative_to(repo).as_posix())
    return offenders


def test_no_os_scheduler_entry_for_the_sweep_outside_docs():
    repo = _ROOT.parent
    assert _scheduler_offenders(repo, {(repo / rel).resolve() for rel in _SELF_PAIR}) == []


def test_scheduler_scan_still_refuses_a_same_named_file_elsewhere(tmp_path):
    (tmp_path / "coordinator" / "x").mkdir(parents=True)
    (tmp_path / "setup").mkdir()
    (tmp_path / "coordinator" / "x" / "test_disk_budget_interface.py").write_text("launch" + "d disk-budget")
    assert _scheduler_offenders(tmp_path, set()) == ["coordinator/x/test_disk_budget_interface.py"]
