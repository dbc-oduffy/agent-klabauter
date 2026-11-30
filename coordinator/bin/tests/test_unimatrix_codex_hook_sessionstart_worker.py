"""Behavior pins for the Codex SessionStart hook's worker doctrine pointer."""
import importlib.util
import json
import sys
from pathlib import Path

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


@pytest.mark.parametrize("value", [None, "", "  "])
def test_marker_unset_or_blank_injects_nothing(tmp_path, monkeypatch, value):
    monkeypatch.delenv(wm.WORKER_ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(wm.WORKER_ENV, value)
    out = hook.run(PAYLOAD, tmp_path / "peers.json")
    assert "hookSpecificOutput" not in out
    assert hook.run({}, tmp_path / "peers.json") is None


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
    assert hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS, holder=first) == "added"
    row = first_row(peers)
    assert (row["codexPid"], row["codexProcStart"]) == (111, "aaa")
    assert hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS, holder=first) == "present"
    assert hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS,
                              holder={"codexPid": 222, "codexProcStart": "bbb"}) == "rebound"
    row = first_row(peers)
    assert (row["codexPid"], row["codexProcStart"]) == (222, "bbb")
    hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS, holder={"codexPid": 333})
    row = first_row(peers)
    assert row["codexPid"] == 333 and "codexProcStart" not in row


def test_register_without_holder_keeps_prior_holder(tmp_path):
    peers = tmp_path / "peers.json"
    hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS, holder={"codexPid": 111, "codexProcStart": "aaa"})
    assert hook.register_peer(peers, "n", "codex", THREAD, address=ADDRESS) == "present"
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
