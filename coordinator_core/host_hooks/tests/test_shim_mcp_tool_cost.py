"""The cost of an `mcp__` call after the engine wait: one worker check, early imports, a bounded edit count."""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.host_hooks import backstop, shim
from coordinator_core.session import engine_route_state, op_dispatch_nag as nag, xs_lane_budget
from coordinator_core.warm import telemetry

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_REPO = Path(__file__).resolve().parents[3]
_PERFORCE = "mcp__example_game_repo__source_control_submit"
_PLAIN = "mcp__project-rag__project_symbol"
_DENY = {"permissionDecision": "deny", "permissionDecisionReason": "late engine deny"}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "registry.local.toml").write_text("[policy]\np4_no_submit = true\n", encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    for key in ("COORDINATOR_AGENT_PROVIDER", "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_ROLE",
                "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID", "MUSE_SESSION_ID",
                "COORDINATOR_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(telemetry, "record_degrade", lambda **kw: None)
    yield
    shim.take_pending_nag()


def _git(root, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, creationflags=_NO_WINDOW,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """(root, base sha, paths): three tracked files, each rewritten past the XS line bound."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    paths = ["f0.txt", "f1.txt", "f2.txt"]
    for name in paths:
        (root / name).write_text("a\n" * 5, encoding="utf-8")
    _git(root, "add", "--", *paths)
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    for name in paths:
        (root / name).write_text("b\n" * 40, encoding="utf-8")
    monkeypatch.setattr(nag.xs_lane_budget, "lane_path", lambda r, sid: tmp_path / "hub" / sid / "lane.json")
    monkeypatch.setattr(nag.xs_lane_budget, "read_lane", lambda r, sid: {"base_sha": base, "paths": list(paths)})
    return root, base, paths


def _payload(tool: str, cwd, **extra) -> str:
    return json.dumps({"hook_event_name": "PreToolUse", "session_id": "mcp-cost", "cwd": str(cwd),
                       "tool_name": tool, "tool_input": {}, **extra})


def _slow_dial(monkeypatch, delay: float, result: dict) -> None:
    def dial(request):
        time.sleep(delay)
        return {"result": dict(result)}

    monkeypatch.setattr(shim, "_dial", dial)


@pytest.mark.parametrize("engine", ["slow", "down"])
def test_perforce_submit_denied_without_an_engine_verdict(monkeypatch, tmp_path, engine):
    if engine == "slow":
        _slow_dial(monkeypatch, 0.6, {})
    else:
        monkeypatch.setattr(shim, "_dial", lambda request: None)
    out = shim.run("codex", _payload(_PERFORCE, tmp_path))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_worker_check_runs_once_per_call_and_not_in_the_mcp_nudge(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(engine_route_state, "is_non_em_worker_payload", lambda p: calls.append(p) or False)
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    nudge = shim._write_nudge_verdict
    in_nudge = []

    def spy(event, engine_event):
        before = len(calls)
        out = nudge(event, engine_event)
        in_nudge.append(len(calls) - before)
        return out

    monkeypatch.setattr(shim, "_write_nudge_verdict", spy)
    shim.run("codex", _payload(_PLAIN, tmp_path))
    assert in_nudge == [0] and len(calls) == 1
    shim.run("codex", _payload(_PLAIN, tmp_path))
    assert len(calls) == 2


def _spy_prefetch(monkeypatch, order, body=None):
    done = threading.Event()

    def imports():
        order.append("import")
        try:
            if body:
                body()
        finally:
            done.set()

    monkeypatch.setattr(shim, "import_post_wait_modules", imports)
    return done


def test_import_thread_starts_after_dial_timeout_and_backstop_allow(monkeypatch, tmp_path):
    order = []
    real_match = backstop.match
    monkeypatch.setattr(backstop, "match", lambda event: order.append("backstop") or real_match(event))
    done = _spy_prefetch(monkeypatch, order)
    _slow_dial(monkeypatch, 0.6, {})
    shim.run("codex", _payload(_PLAIN, tmp_path))
    assert done.wait(5) and order[:2] == ["backstop", "import"]


@pytest.mark.parametrize("case", ["denied", "no_timeout", "not_mcp"])
def test_no_import_thread_otherwise(monkeypatch, tmp_path, case):
    order = []
    done = _spy_prefetch(monkeypatch, order)
    if case == "no_timeout":
        monkeypatch.setattr(shim, "_dial", lambda request: None)
    else:
        _slow_dial(monkeypatch, 0.6, {})
    shim.run("codex", _payload(_PERFORCE if case == "denied" else "view_image" if case == "not_mcp" else _PLAIN,
                               tmp_path))
    assert not done.wait(0.1) and order == []


def test_a_raising_import_is_harmless(monkeypatch):
    import importlib

    def boom(name):
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", boom)
    shim.import_post_wait_modules()


def test_late_engine_deny_returned_while_the_import_thread_runs(monkeypatch, tmp_path):
    release = threading.Event()
    done = _spy_prefetch(monkeypatch, [], lambda: release.wait(5))
    _slow_dial(monkeypatch, 0.2, _DENY)
    try:
        out = shim.run("codex", _payload(_PLAIN, tmp_path))
        assert not done.is_set()
    finally:
        release.set()
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def _slow_nag(monkeypatch, secs):
    calls = []

    def nag(host, event, engine_event, env):
        calls.append(event.session_id)
        time.sleep(secs)
        return "use the engine"

    monkeypatch.setattr(shim, "_compute_nag", nag)
    return calls


def test_a_slow_nag_runs_inside_the_engine_wait_not_after_it(monkeypatch, tmp_path):
    calls = _slow_nag(monkeypatch, 0.14)
    _slow_dial(monkeypatch, 0.9, {})
    started = time.perf_counter()
    out = shim.run("codex", _payload(_PLAIN, tmp_path))
    elapsed = time.perf_counter() - started
    assert "use the engine" in json.dumps(out) and len(calls) == 1
    # After the wait it would take at least 0.30 + 0.14.
    assert elapsed < shim.LATE_VERDICT_WALL_SECS + 0.13
    assert shim.take_pending_nag()[2] == "use the engine"


def test_a_nag_left_running_by_a_late_deny_never_reaches_a_later_call(monkeypatch, tmp_path):
    calls = _slow_nag(monkeypatch, 0.4)
    _slow_dial(monkeypatch, 0.2, _DENY)
    out = shim.run("codex", _payload(_PLAIN, tmp_path))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny" and len(calls) == 1
    time.sleep(0.4)
    assert shim.take_pending_nag() is None


def _server():
    spec = importlib.util.spec_from_file_location(
        "_mcp_cost_server", _REPO / "coordinator" / "bin" / "unimatrix-codex-hook-mcp.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("failing", [False, True])
def test_server_prefetches_once_after_the_initialize_reply(monkeypatch, tmp_path, capsys, failing):
    server = _server()
    stdout = io.StringIO()
    seen, threads = [], []

    class Shim:
        @staticmethod
        def import_post_wait_modules():
            if failing:
                raise ImportError("prefetch")
            seen.append("imported")

    class Guard:
        @staticmethod
        def _resolve_engine_root(root):
            raise AssertionError("the given root is a directory")

        @staticmethod
        def _load_shim(root):
            seen.append(root)
            return Shim

    monkeypatch.setattr(server, "_load", lambda name, filename: Guard)
    start = server._start_prefetch

    def spy(root):
        assert '"serverInfo"' in stdout.getvalue()
        threads.append(start(root))

    monkeypatch.setattr(server, "_start_prefetch", spy)
    monkeypatch.setattr(server, "answer_bounded", lambda event, meta, root: {})
    messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": server.TOOL, "arguments": {"event": {"hook_event_name": "PreToolUse"}}}}]
    server.serve(io.StringIO("".join(json.dumps(m) + "\n" for m in messages)), stdout, str(tmp_path))
    assert len(threads) == 1
    threads[0].join(5)
    assert seen == ([str(tmp_path)] if failing else [str(tmp_path), "imported"])
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3] and "result" in replies[2]
    assert capsys.readouterr().out == ""


def test_early_stopped_count_is_marked_truncated_and_complete_is_not(monkeypatch, repo):
    root, base, paths = repo
    seen = []
    monkeypatch.setattr(warp_fire, "nag_text", lambda sid, **kw: seen.append(kw) or "N")
    env = {"COORDINATOR_AGENT_PROVIDER": "codex"}
    assert nag.advisory_for_dispatch(root, "cut", env) == "N"
    assert seen[-1]["edit_size"] == (1, 45) and seen[-1]["edit_size_truncated"] is True
    assert nag._measure(str(root), base, paths) == (3, 135)
    monkeypatch.setattr(nag.xs_lane_budget, "read_lane", lambda r, sid: {"base_sha": base, "paths": paths[:1]})
    assert nag.advisory_for_dispatch(root, "whole", env) == "N"
    assert "edit_size_truncated" not in seen[-1]


def test_unreadable_base_blob_before_the_bound_gives_an_empty_count(monkeypatch, repo):
    from coordinator_core.git import git_objects

    root, base, paths = repo
    real = git_objects.read_object

    def read(common_dir, sha):
        obj = real(common_dir, sha)
        return None if obj is not None and obj[0] == "blob" else obj

    monkeypatch.setattr(git_objects, "read_object", read)
    unexamined: list = []
    assert xs_lane_budget.applied_changes(root, {"base_sha": base, "paths": paths}, unexamined) == []
    assert unexamined == []


@pytest.mark.parametrize("worker", [False, True])
def test_em_edit_is_nagged_and_a_worker_is_not(monkeypatch, repo, worker):
    root, _base, _paths = repo
    monkeypatch.setattr(warp_fire, "nag_text", lambda *args, **kwargs: "NAG-TEXT")
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    extra = {"agent_id": "sub-1"} if worker else {}
    out = shim.run("codex", _payload(_PLAIN, root, **extra))
    assert ("NAG-TEXT" in json.dumps(out)) is not worker


def test_time_limits_are_unchanged():
    spec = importlib.util.spec_from_file_location(
        "_mcp_cost_guard", _REPO / "coordinator" / "bin" / "unimatrix-host-guard.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert (guard.DEFAULT_BUDGET_SECS, shim.DIAL_BUDGET_SECS, shim.LATE_VERDICT_WALL_SECS) == (0.5, 0.15, 0.30)
