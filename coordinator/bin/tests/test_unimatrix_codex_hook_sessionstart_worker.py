"""Behavior pins for the Codex SessionStart hook's worker doctrine pointer."""
import importlib.util
import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("codex_ss", BIN / "unimatrix-codex-hook-sessionstart.py")
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

wm_spec = importlib.util.spec_from_file_location(
    "wm", BIN.parents[1] / "coordinator_core" / "agent_pipe" / "worker_mode.py")
wm = importlib.util.module_from_spec(wm_spec)
wm_spec.loader.exec_module(wm)

PAYLOAD = {"session_id": "thread-1", "cwd": "/nowhere"}


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    for key in ("COORDINATOR_CODEX_EXPECTED_MODEL", "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_ROLE", wm.WORKER_ENV):
        monkeypatch.delenv(key, raising=False)
    real = hook._not_em
    monkeypatch.setattr(hook, "_not_em", lambda payload, launched=False: real({"source": "cli", **payload}, launched))


def test_hook_records_absolute_codex_path_and_never_rewrites_it(tmp_path, monkeypatch):
    real = tmp_path / "fnm" / "codex"
    registry = tmp_path / "registry"
    monkeypatch.setattr(hook.load_sibling("unimatrix-peer-codex").shutil, "which", lambda name: str(real))
    hook.run(PAYLOAD, tmp_path / "peers.json", registry)
    record = registry / "codex-binary.path"
    assert record.read_text().strip() == str(real)
    mtime = record.stat().st_mtime_ns
    hook.run(PAYLOAD, tmp_path / "peers.json", registry)
    assert record.stat().st_mtime_ns == mtime


def test_hook_records_nothing_without_an_absolute_codex(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    monkeypatch.setattr(hook.load_sibling("unimatrix-peer-codex").shutil, "which", lambda name: None)
    hook.run(PAYLOAD, tmp_path / "peers.json", registry)
    assert not (registry / "codex-binary.path").exists()


def test_env_name_comes_from_worker_mode():
    assert hook.worker_env_name() == wm.WORKER_ENV


def test_marker_set_injects_pointer_without_registration(tmp_path, monkeypatch):
    monkeypatch.setenv(wm.WORKER_ENV, "1")
    out = hook.run(PAYLOAD, tmp_path / "peers.json")
    assert out["hookSpecificOutput"] == {"hookEventName": "SessionStart", "additionalContext": hook.WORKER_POINTER}
    assert "bound" not in out.get("systemMessage", "")
    json.dumps(out)


def test_marker_set_injects_pointer_even_without_a_thread_id(tmp_path, monkeypatch):
    monkeypatch.setenv(wm.WORKER_ENV, "1")
    out = hook.run({}, tmp_path / "peers.json")
    assert out == {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": hook.WORKER_POINTER}}


@pytest.mark.parametrize("value", [None, "", "  ", "0", "false", "NO"])
def test_marker_unset_or_blank_injects_nothing(tmp_path, monkeypatch, value):
    monkeypatch.delenv(wm.WORKER_ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(wm.WORKER_ENV, value)
    out = hook.run(PAYLOAD, tmp_path / "peers.json")
    assert "hookSpecificOutput" not in out
    assert hook.run({}, tmp_path / "peers.json") is None


@pytest.mark.parametrize("flag", ["1", "yes", " TrUe ", "unknown"])
def test_truthy_worker_pointer_has_current_document(tmp_path, monkeypatch, flag):
    monkeypatch.setenv(wm.WORKER_ENV, flag)
    out = hook.run(PAYLOAD, tmp_path / "peers.json")
    assert "coordinator/docs/wiki/non-claude-workers/worker-mode.md" in out["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("key", ["agent_id", "agentId"])
def test_explicit_identity_with_false_flag_gets_worker_pointer(tmp_path, monkeypatch, key):
    monkeypatch.setenv(wm.WORKER_ENV, "false")
    out = hook.run({**PAYLOAD, key: "child"}, tmp_path / "peers.json")
    assert out["hookSpecificOutput"]["additionalContext"] == hook.WORKER_POINTER


def test_thread_without_engine_address_registers_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv(wm.WORKER_ENV, raising=False)
    peers = tmp_path / "peers.json"
    out = hook.run({"session_id": "thread-1", "cwd": str(tmp_path / "repo")}, peers, tmp_path / "bindings")
    assert "unbound" in out["systemMessage"] and "thread-1" in out["systemMessage"]
    assert not peers.exists()


THREAD = "01a1b629-5c61-7181-9f97-51efc1cc9a6c"
ADDRESS = {"schema_version": 1, "provider": "codex", "session_id": THREAD, "address_version": 1,
           "name": "um01-codex-proj-1", "box": "um01"}


def first_row(peers):
    return json.loads(peers.read_text())[0]


@pytest.mark.parametrize("signal", ["marker", "agent_id", "parent", "reviewer", "binding", "parent_binding"])
def test_worker_with_prior_address_never_allocates_or_publishes(tmp_path, monkeypatch, signal):
    peers = tmp_path / "peers.json"
    registry = tmp_path / "bindings"
    registry.mkdir()
    row = dict(ADDRESS, role="worker" if signal == "binding" else "em")
    if signal == "parent_binding":
        row["parent_session_id"] = "00000000-0000-4000-8000-000000000001"
    prior = registry / f"{THREAD}.json"
    prior.write_text(json.dumps(row))
    payload = {"session_id": THREAD, "cwd": str(tmp_path)}
    if signal == "marker":
        monkeypatch.setenv(wm.WORKER_ENV, "1")
    elif signal == "agent_id":
        payload["agent_id"] = "child"
    elif signal == "parent":
        monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", THREAD)
    elif signal == "reviewer":
        monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "reviewer")
    monkeypatch.setattr(hook, "allocate_engine_address", lambda *a: pytest.fail("address allocation attempted"))
    monkeypatch.setattr(hook, "_register", lambda *a, **k: pytest.fail("peer allocation attempted"))
    monkeypatch.setattr(hook, "verify_startup_model", lambda event: "model verified")
    out = hook.run(payload, peers, registry, engine_root=str(tmp_path))
    assert out["systemMessage"] == "model verified"
    assert not peers.exists() and list(registry.iterdir()) == [prior]
    assert json.loads(prior.read_text()) == row


def test_register_peer_writes_holder_and_rebind_refreshes_it(tmp_path):
    peers = tmp_path / "peers.json"
    first = {"codexPid": 111, "codexProcStart": "aaa"}
    assert hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS, holder=first, role="em") == "added"
    row = first_row(peers)
    assert (row["codexPid"], row["codexProcStart"]) == (111, "aaa")
    assert hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS, holder=first, role="em") == "present"
    assert hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS, role="em",
                              holder={"codexPid": 222, "codexProcStart": "bbb"}) == "rebound"
    row = first_row(peers)
    assert (row["codexPid"], row["codexProcStart"]) == (222, "bbb")
    hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS, holder={"codexPid": 333}, role="em")
    row = first_row(peers)
    assert row["codexPid"] == 333 and "codexProcStart" not in row


def test_register_without_holder_keeps_prior_holder(tmp_path):
    peers = tmp_path / "peers.json"
    hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS, holder={"codexPid": 111, "codexProcStart": "aaa"}, role="em")
    assert hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS, role="em") == "present"
    assert first_row(peers)["codexPid"] == 111


def test_codex_holder_defaults_to_parent_pid_with_its_proc_start(monkeypatch):
    monkeypatch.setattr(hook.os, "getppid", lambda: 4242)
    liveness = hook.load_sibling("unimatrix-liveness")
    monkeypatch.setattr(hook, "load_sibling", lambda name: liveness)
    monkeypatch.setattr(liveness, "proc_start", lambda pid: f"start-{pid}")
    assert hook.codex_holder() == {"codexPid": 4242, "codexProcStart": "start-4242"}


def test_codex_holder_unreadable_start_keeps_pid_and_bad_pid_gives_nothing(monkeypatch):
    liveness = hook.load_sibling("unimatrix-liveness")
    monkeypatch.setattr(hook, "load_sibling", lambda name: liveness)

    def boom(pid):
        raise OSError("gone")

    monkeypatch.setattr(liveness, "proc_start", boom)
    assert hook.codex_holder(77) == {"codexPid": 77}
    assert hook.codex_holder(0) == {}


def test_run_records_parent_as_holder_on_the_peer_row(tmp_path, monkeypatch):
    monkeypatch.delenv(wm.WORKER_ENV, raising=False)
    monkeypatch.setattr(hook.socket, "gethostname", lambda: "um01")
    monkeypatch.setattr(hook, "codex_holder", lambda: {"codexPid": 9, "codexProcStart": "s"})
    registry = tmp_path / "bindings"
    registry.mkdir()
    (registry / f"{THREAD}.json").write_text(json.dumps(ADDRESS))
    peers = tmp_path / "peers.json"
    out = hook.run({"session_id": THREAD, "cwd": str(tmp_path)}, peers, registry)
    assert "bound to Codex thread" in out["systemMessage"]
    row = first_row(peers)
    assert (row["codexPid"], row["codexProcStart"]) == (9, "s")


def _holder_box(tmp_path, monkeypatch, *, cli_pids, ancestor=None, logged=None):
    """recorded_holder with a transient parent (pid 100): which pids are codex CLIs, the ancestor, the logged writer."""
    liveness = hook.load_sibling("unimatrix-liveness")
    monkeypatch.setattr(hook, "load_sibling", lambda name: liveness)
    monkeypatch.setattr(liveness, "proc_start", lambda pid: f"start-{pid}")
    monkeypatch.setattr(liveness, "codex_cli_process", lambda pid: pid in cli_pids)
    monkeypatch.setattr(liveness, "codex_thread_holder", lambda home, thread: logged or {})
    monkeypatch.setattr(hook.os, "getppid", lambda: 100)
    monkeypatch.setattr(hook, "codex_cli_ancestor", lambda pid: ancestor if pid == 100 else None)


def test_the_parent_is_recorded_when_it_is_the_codex_cli(tmp_path, monkeypatch):
    _holder_box(tmp_path, monkeypatch, cli_pids={100}, ancestor=7, logged={"codexPid": 8})
    assert hook.recorded_holder(THREAD) == {"codexPid": 100, "codexProcStart": "start-100"}


def test_a_transient_parent_gives_way_to_the_codex_cli_ancestor(tmp_path, monkeypatch):
    _holder_box(tmp_path, monkeypatch, cli_pids={7}, ancestor=7, logged={"codexPid": 8})
    assert hook.recorded_holder(THREAD) == {"codexPid": 7, "codexProcStart": "start-7"}


def test_a_resumed_thread_logs_its_dead_process_only_after_the_ancestors_are_exhausted(tmp_path, monkeypatch):
    stale = {"codexPid": 8, "codexProcStart": "start-8"}
    _holder_box(tmp_path, monkeypatch, cli_pids={7}, ancestor=7, logged=stale)
    assert hook.recorded_holder(THREAD)["codexPid"] == 7
    _holder_box(tmp_path, monkeypatch, cli_pids=set(), ancestor=None, logged=stale)
    assert hook.recorded_holder(THREAD) == stale


def test_with_no_codex_ancestor_and_no_log_the_parent_is_recorded_and_read_failures_fall_through(tmp_path, monkeypatch):
    _holder_box(tmp_path, monkeypatch, cli_pids=set())
    assert hook.recorded_holder(THREAD) == {"codexPid": 100, "codexProcStart": "start-100"}
    liveness = hook.load_sibling("unimatrix-liveness")

    def boom(*args):
        raise OSError("unreadable")

    monkeypatch.setattr(liveness, "codex_thread_holder", boom)
    assert hook.recorded_holder(THREAD) == {"codexPid": 100, "codexProcStart": "start-100"}


@pytest.fixture
def engine_allocator(tmp_path, monkeypatch):
    """A stamped engine root whose registration writes the thread's binding into tmp_path/bindings."""
    import types
    import coordinator_core.session as session_pkg
    root = tmp_path / "engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text("stamped", encoding="utf-8")
    registry = tmp_path / "bindings"
    registry.mkdir()
    calls = []
    fake = types.ModuleType("coordinator_core.session.external_registry")

    def register_current(payload):
        calls.append(payload)
        (registry / f"{payload['session_id']}.json").write_text(json.dumps(ADDRESS))

    fake.register_current = register_current
    monkeypatch.setitem(sys.modules, "coordinator_core.session.external_registry", fake)
    monkeypatch.setattr(session_pkg, "external_registry", fake, raising=False)
    monkeypatch.setattr(hook.socket, "gethostname", lambda: "um01")
    monkeypatch.setattr(hook, "codex_holder", lambda: {"codexPid": 9})
    monkeypatch.delenv(wm.WORKER_ENV, raising=False)
    return root, registry, calls


def test_engine_root_allocates_before_publishing_so_thread_is_never_unbound(tmp_path, engine_allocator):
    root, registry, calls = engine_allocator
    peers = tmp_path / "peers.json"
    payload = {"session_id": THREAD, "cwd": str(tmp_path)}
    out = hook.run(payload, peers, registry, engine_root=str(root))
    assert "unbound" not in out["systemMessage"] and "bound to Codex thread" in out["systemMessage"]
    assert calls[0]["hook_event_name"] == "SessionStart"
    assert first_row(peers)["name"] == ADDRESS["name"]


@pytest.mark.parametrize("role", ["em", "worker", "unknown"])
def test_bound_root_refreshes_title_after_alias_publication(tmp_path, engine_allocator, monkeypatch, role):
    from coordinator_core.host_hooks import codex_lifecycle
    root, registry, _ = engine_allocator
    peers = tmp_path / "peers.json"
    payload = {"session_id": THREAD, "cwd": str(tmp_path)}
    engine_registry = sys.modules["coordinator_core.session.external_registry"]
    allocate = engine_registry.register_current
    def register(event):
        allocate(event)
        return {**ADDRESS, "role": role}
    monkeypatch.setattr(engine_registry, "register_current", register)
    observed = []
    def refresh(event_payload, event):
        observed.append((event_payload, event, first_row(peers)["name"]))
    monkeypatch.setattr(codex_lifecycle, "refresh_status", refresh)
    hook.run(payload, peers, registry, engine_root=str(root))
    assert observed == ([(payload, "SessionStart", ADDRESS["name"])] if role == "em" else [])
    if role == "worker":
        assert not peers.exists() and not (registry / "codex-binary.path").exists()


def test_without_engine_root_thread_stays_unbound(tmp_path, engine_allocator):
    _, registry, calls = engine_allocator
    out = hook.run({"session_id": THREAD, "cwd": str(tmp_path)}, tmp_path / "peers.json", registry)
    assert "unbound" in out["systemMessage"] and calls == []


def test_repeated_startup_registration_leaves_one_row(tmp_path, engine_allocator):
    root, registry, calls = engine_allocator
    peers = tmp_path / "peers.json"
    payload = {"session_id": THREAD, "cwd": str(tmp_path)}
    hook.run(payload, peers, registry, engine_root=str(root))
    hook.run(payload, peers, registry, engine_root=str(root))
    rows = json.loads(peers.read_text())
    assert len(calls) == 2 and len(rows) == 1 and rows[0]["target"] == THREAD


def test_subagent_start_and_unstamped_engine_never_allocate(tmp_path, engine_allocator):
    root, registry, calls = engine_allocator
    hook.run({"session_id": THREAD, "cwd": str(tmp_path), "agent_id": "child"}, tmp_path / "p.json", registry,
             engine_root=str(root))
    (root / "coordinator_core" / "_engine_stamp").write_text("", encoding="utf-8")
    out = hook.run({"session_id": THREAD, "cwd": str(tmp_path)}, tmp_path / "p.json", registry, engine_root=str(root))
    assert calls == [] and "unbound" in out["systemMessage"]


def test_a_raising_engine_registration_leaves_the_thread_unbound_without_raising(tmp_path, engine_allocator):
    root, registry, calls = engine_allocator
    sys.modules["coordinator_core.session.external_registry"].register_current = lambda payload: 1 / 0
    out = hook.run({"session_id": THREAD, "cwd": str(tmp_path)}, tmp_path / "p.json", registry, engine_root=str(root))
    assert "unbound" in out["systemMessage"]


def test_main_passes_the_engine_root_argument_to_run(tmp_path, monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(hook, "run", lambda payload, engine_root=None: seen.setdefault("root", engine_root))
    monkeypatch.setattr(sys, "argv", ["hook", "--engine-root", str(tmp_path)])
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps({"session_id": THREAD})))
    assert hook.main() == 0 and seen["root"] == str(tmp_path)


def test_pointer_names_doctrine_path_only():
    assert "worker-mode.md" in hook.WORKER_POINTER


def _registry_naming(tmp_path, monkeypatch, engine=None):
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    reg = tmp_path / "settings" / "machine-local"
    reg.mkdir(parents=True, exist_ok=True)
    if engine is not None:
        (reg / "registry.local.toml").write_text(f'"repos.agent_klabauter" = "{engine.as_posix()}"\n')


def test_main_resolves_the_engine_from_the_registry_when_the_stated_root_is_gone(tmp_path, monkeypatch):
    engine = tmp_path / "engine"
    engine.mkdir()
    _registry_naming(tmp_path, monkeypatch, engine)
    seen = []
    monkeypatch.setattr(hook, "run", lambda payload, engine_root=None: seen.append(engine_root))
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps({"session_id": THREAD})))
    monkeypatch.setattr(sys, "argv", ["hook", "--engine-root", str(tmp_path / "removed")])
    assert hook.main() == 0
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps({"session_id": THREAD})))
    monkeypatch.setattr(sys, "argv", ["hook"])
    assert hook.main() == 0 and seen == [str(engine), str(engine)]


def test_main_names_an_unresolvable_engine_instead_of_passing_silently(tmp_path, monkeypatch, capsys):
    _registry_naming(tmp_path, monkeypatch, tmp_path / "deleted-engine")
    monkeypatch.setenv(wm.WORKER_ENV, "1")
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps({"session_id": THREAD})))
    monkeypatch.setattr(sys, "argv", ["hook"])
    assert hook.main() == 0
    message = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "engine root unresolved" in message and "repos.agent_klabauter" in message and "deleted-engine" in message


SOCK = "/tmp/codex-sess-x/s"
TUI = 4242


def _hosted(monkeypatch, *, parent_argv, cli_pids=(TUI,)):
    """A hook run by a process whose argv is parent_argv, inside a launch whose private server owns SOCK."""
    from coordinator_core.codex_status import session_server
    liveness = hook.load_sibling("unimatrix-liveness")
    monkeypatch.setattr(hook, "load_sibling", lambda name: liveness)
    monkeypatch.setattr(liveness, "proc_start", lambda pid: f"start-{pid}")
    monkeypatch.setattr(liveness, "codex_cli_process", lambda pid: pid in cli_pids)
    monkeypatch.setattr(liveness, "_process_argv", lambda pid: parent_argv)
    monkeypatch.setattr(hook.os, "getppid", lambda: 100)
    monkeypatch.setattr(hook, "codex_cli_ancestor", lambda pid: None)
    monkeypatch.setenv(session_server.SOCK_ENV, SOCK)
    monkeypatch.setenv(session_server.HOST_PID_ENV, str(TUI))
    return session_server


def test_the_private_servers_tui_is_the_holder_when_the_parent_serves_the_socket(monkeypatch):
    _hosted(monkeypatch, parent_argv=["codex", "app-server", "--listen", f"unix://{SOCK}"])
    assert hook.recorded_holder(THREAD) == {"codexPid": TUI, "codexProcStart": f"start-{TUI}"}


def test_a_nested_codex_that_inherited_the_socket_env_is_not_attributed_to_the_private_host(monkeypatch):
    _hosted(monkeypatch, parent_argv=["codex", "app-server", "--listen", "unix:///elsewhere"])
    assert hook.recorded_holder(THREAD) == {"codexPid": 100, "codexProcStart": "start-100"}


def test_a_host_that_is_not_a_codex_cli_is_skipped(monkeypatch):
    _hosted(monkeypatch, parent_argv=["codex", "--remote", f"unix://{SOCK}"], cli_pids=())
    assert hook.recorded_holder(THREAD) == {"codexPid": 100, "codexProcStart": "start-100"}


def _worker_run(tmp_path, monkeypatch, parent_argv):
    server = _hosted(monkeypatch, parent_argv=parent_argv)
    written = []
    monkeypatch.setattr(server, "write_record", lambda *args: written.append(args))
    monkeypatch.setattr(hook, "_register", lambda *a, **k: None)
    monkeypatch.setattr(hook, "verify_startup_model", lambda event: None)
    return written


def test_run_publishes_the_session_record_only_under_the_private_socket(tmp_path, monkeypatch):
    written = _worker_run(tmp_path, monkeypatch, ["codex", "app-server", "--listen", f"unix://{SOCK}"])
    hook.run({"session_id": THREAD, "cwd": str(tmp_path)}, tmp_path / "p.json", tmp_path / "bindings")
    assert written == [(THREAD, SOCK, TUI, f"start-{TUI}")]


def test_run_publishes_nothing_for_a_nested_or_child_session(tmp_path, monkeypatch):
    written = _worker_run(tmp_path, monkeypatch, ["codex", "app-server", "--listen", "unix:///elsewhere"])
    hook.run({"session_id": THREAD, "cwd": str(tmp_path)}, tmp_path / "p.json", tmp_path / "bindings")
    written2 = _worker_run(tmp_path, monkeypatch, ["codex", "--remote", f"unix://{SOCK}"])
    hook.run({"session_id": THREAD, "cwd": str(tmp_path), "agent_id": "child"}, tmp_path / "p.json", tmp_path / "bindings")
    assert written == [] and written2 == []


HOLDER = {"codexPid": TUI, "codexProcStart": "tui-start"}

def test_bind_thread_registers_with_the_supplied_holder_and_skips_the_model_check(tmp_path, engine_allocator, monkeypatch):
    root, registry, calls = engine_allocator
    monkeypatch.setattr(hook, "verify_startup_model", lambda event: pytest.fail("model verified at bind"))
    peers = tmp_path / "peers.json"
    out = hook.bind_thread({"session_id": THREAD, "cwd": str(tmp_path), "source": "startup"}, HOLDER,
                           engine_root=str(root), peers_file=peers, registry_dir=registry)
    assert "bound to Codex thread" in out["systemMessage"]
    row = first_row(peers)
    assert (row["codexPid"], row["codexProcStart"]) == (TUI, "tui-start") and calls[0]["source"] == "startup"


@pytest.mark.parametrize("signal", ["agent_id", "role", "parent", "codex", "agy"])
def test_bind_thread_refuses_a_child_session(tmp_path, engine_allocator, monkeypatch, signal):
    root, registry, calls = engine_allocator
    peers = tmp_path / "peers.json"
    payload = {"session_id": THREAD, "cwd": str(tmp_path)}
    monkeypatch.setenv(wm.WORKER_ENV, "false")
    if signal == "agent_id":
        payload["agent_id"] = "child"
    elif signal == "role":
        monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "reviewer")
    elif signal == "parent":
        monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", "parent")
    else:
        monkeypatch.setenv(wm.WORKER_ENV, signal)
    out = hook.bind_thread(payload, HOLDER,
                           engine_root=str(root), peers_file=peers, registry_dir=registry)
    assert out is None and calls == [] and not peers.exists()


@pytest.mark.parametrize("agent", ["codex", "agy"])
def test_real_launcher_marker_reaches_worker_consumers(tmp_path, monkeypatch, engine_allocator, agent):
    from coordinator_core.host_hooks.contract import worker_env_agent_id

    launch = runpy.run_path(str(BIN / "agent-worker-launch.py"))["launch"]
    root, registry, calls = engine_allocator
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(wm, "preflight", lambda *a, **k: SimpleNamespace(ok=True))
    branch = wm.worker_branch(agent, "synthetic", "2026-12-24")
    env = {}
    observed = []

    def git(cwd, *args):
        assert cwd == str(tmp_path)
        return 0, branch if args[0] == "rev-parse" else ""

    def observe(*args):
        observed.append(env[wm.WORKER_ENV])

    assert launch(agent, [], wm=wm, git=git, execv=observe, environ=env,
                  native_executable=agent, host="synthetic", today="2026-12-24", platform="linux") == 0
    assert observed == [agent]
    assert hook.worker_pointer(env) == hook.WORKER_POINTER
    assert worker_env_agent_id(THREAD, env) == THREAD
    monkeypatch.setenv(wm.WORKER_ENV, observed[0])
    peers = tmp_path / "peers.json"
    payload = {"session_id": THREAD, "cwd": str(tmp_path)}
    out = hook.run(payload, peers, registry, engine_root=str(root))
    assert out["hookSpecificOutput"]["additionalContext"] == hook.WORKER_POINTER
    assert hook.bind_thread(payload, HOLDER, str(root), peers, registry) is None
    assert calls == [] and not peers.exists()


def test_binding_at_start_then_at_session_start_leaves_one_row_with_one_name(tmp_path, engine_allocator, monkeypatch):
    root, registry, _ = engine_allocator
    peers = tmp_path / "peers.json"
    payload = {"session_id": THREAD, "cwd": str(tmp_path), "source": "startup"}
    hook.bind_thread(payload, HOLDER, engine_root=str(root), peers_file=peers, registry_dir=registry)
    hook.run(payload, peers, registry, engine_root=str(root))
    rows = json.loads(peers.read_text())
    assert len(rows) == 1 and rows[0]["name"] == ADDRESS["name"] and rows[0]["target"] == THREAD


def test_recovery_after_registration_keeps_the_holder_on_the_tui_when_a_record_exists(tmp_path, monkeypatch):
    import types
    from coordinator_core.codex_status import session_server
    from coordinator_core.session import external_registry
    server_pid = 777
    registry = tmp_path / "a" / "b" / "registry"
    registry.mkdir(parents=True)
    peers = tmp_path / "a" / "unimatrix" / "peers.json"
    row = {**ADDRESS, "role": "em", "pid": server_pid}
    monkeypatch.setattr(hook.socket, "gethostname", lambda: "um01")
    monkeypatch.setattr(external_registry, "registry_dir", lambda: registry)
    monkeypatch.setattr(external_registry, "lookup", lambda thread, reg: row)
    monkeypatch.setattr(hook, "codex_holder", lambda pid=None: {"codexPid": pid, "codexProcStart": f"s{pid}"})
    monkeypatch.setattr(session_server, "read_record", lambda thread: {"sock": SOCK, "host_pid": TUI, "host_start": "s"})
    import psutil
    monkeypatch.setattr(psutil, "Process", lambda pid: types.SimpleNamespace(parents=lambda: [types.SimpleNamespace(pid=server_pid)]))
    hook.register_peer(peers, ADDRESS["name"], hook.VENDOR, THREAD, ADDRESS, {"codexPid": server_pid, "codexProcStart": f"s{server_pid}"}, role="em")
    hook.recover_bound_peer(THREAD, 5)
    peer = first_row(peers)
    assert (peer["codexPid"], peer["codexProcStart"]) == (TUI, f"s{TUI}")
    monkeypatch.setattr(session_server, "read_record", lambda thread: None)
    hook.recover_bound_peer(THREAD, 5)
    assert first_row(peers)["codexPid"] == server_pid
