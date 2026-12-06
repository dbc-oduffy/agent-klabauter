"""Behavior pins for the Vibe (Mistral) SessionStart hook."""
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("vibe_ss", BIN / "unimatrix-vibe-hook-sessionstart.py")
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

REAL_START_COMPANION = hook.start_companion
THREAD = "1f0e6d2e-8a41-4c66-9b2e-000000000001"
ADDRESS = {"schema_version": 1, "provider": "mistral", "session_id": THREAD, "address_version": 1,
           "name": "repo-mistral-um01-7", "box": "um01"}
PAYLOAD = {"session_id": THREAD, "cwd": "/nowhere", "source": "startup",
           "model": "mistral-medium-3-5"}


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv(hook.BAR_OWNED_ENV, raising=False)
    monkeypatch.setattr(hook, "start_companion", lambda *a, **k: "stubbed")
    monkeypatch.setattr(hook, "STARTED", time.monotonic())


def first_row(peers_file):
    data = json.loads(Path(peers_file).read_text())
    return (data.get("peers") if isinstance(data, dict) else data)[0]


def write_address(registry, row=None):
    registry.mkdir(parents=True, exist_ok=True)
    (registry / f"{THREAD}.json").write_text(json.dumps(row or ADDRESS))


def test_no_session_id_registers_nothing(tmp_path):
    assert hook.run({}, tmp_path / "peers.json") is None


def test_session_without_engine_address_is_reported_unbound(tmp_path):
    out = hook.run(PAYLOAD, tmp_path / "peers.json", tmp_path / "bindings")
    assert out["decision"] == "allow"
    assert "unbound" in out["system_message"] and THREAD in out["system_message"]
    assert not (tmp_path / "peers.json").exists()


def test_snake_case_system_message_not_codex_systemmessage(tmp_path):
    out = hook.run(PAYLOAD, tmp_path / "peers.json", tmp_path / "bindings")
    assert "system_message" in out and "systemMessage" not in out


def test_engine_address_binds_a_mistral_peer_row(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "codex_holder", lambda: {}, raising=False)
    registry = tmp_path / "bindings"
    write_address(registry)
    peers = tmp_path / "peers.json"
    out = hook.run(PAYLOAD, peers, registry)
    assert "bound to Vibe session" in out["system_message"] and out["decision"] == "allow"
    row = first_row(peers)
    assert (row["name"], row["vendor"], row["target"]) == (ADDRESS["name"], "mistral", THREAD)


def test_session_start_drains_spooled_peer_messages_into_context(tmp_path, monkeypatch):
    """A message queued before the first turn reaches a just-started session at startup."""
    import sys as _sys
    _sys.path.insert(0, str(BIN))
    from _unimatrix.adapters import vibe as _vibe
    home = tmp_path / "settings"
    _vibe.spool_append(THREAD, "queued before start", from_="coordinator-content-repo-peer", settings_home=home)
    monkeypatch.setattr(hook, "codex_holder", lambda: {}, raising=False)
    registry = tmp_path / "bindings"
    write_address(registry)
    out = hook.run(PAYLOAD, tmp_path / "peers.json", registry)
    ctx = out["hook_specific_output"]["additional_context"]
    assert "[unimatrix from coordinator-content-repo-peer] queued before start" in ctx
    assert _vibe.pending(THREAD, home)["unread"] == 0  # drained, and journaled
    journal_rows = [json.loads(l) for l in _vibe.journal_path(THREAD, home).read_text().splitlines()]
    assert [r["text"] for r in journal_rows] == ["queued before start"]


def test_session_start_drain_failure_never_breaks_registration(tmp_path, monkeypatch):
    import sys as _sys
    _sys.path.insert(0, str(BIN))
    from _unimatrix.adapters import vibe as _vibe
    monkeypatch.setattr(_vibe, "drain", lambda *a, **k: 1 / 0, raising=False)
    monkeypatch.setattr(hook, "codex_holder", lambda: {}, raising=False)
    registry = tmp_path / "bindings"
    write_address(registry)
    out = hook.run(PAYLOAD, tmp_path / "peers.json", registry)
    assert out["decision"] == "allow" and "bound to Vibe session" in out["system_message"]


def test_an_ended_binding_raises_out_of_run_and_degrades_in_main(tmp_path, monkeypatch, capsys):
    # Family contract (codex hook): run() raises the validation error; main() catches it,
    # prints the degraded reply and exits 0 — a hook must never break the session.
    write_address(tmp_path / "bindings", {**ADDRESS, "ended_at": 1.0})
    with pytest.raises(ValueError, match="ended"):
        hook.run(PAYLOAD, tmp_path / "peers.json", tmp_path / "bindings")
    monkeypatch.setattr(sys, "argv", ["hook"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(PAYLOAD)))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    (tmp_path / "settings" / "host-sessions" / "mistral").mkdir(parents=True)
    (tmp_path / "settings" / "host-sessions" / "mistral" / f"{THREAD}.json").write_text(
        json.dumps({**ADDRESS, "ended_at": 1.0}))
    assert hook.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "allow" and "degraded" in out["system_message"]


def test_a_foreign_provider_binding_is_refused(tmp_path):
    write_address(tmp_path / "bindings", {**ADDRESS, "provider": "codex"})
    with pytest.raises(ValueError, match="invalid engine-owned Mistral address"):
        hook.run(PAYLOAD, tmp_path / "peers.json", tmp_path / "bindings")


def test_worker_marker_adds_hook_specific_additional_context_only(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    out = hook.run(PAYLOAD, tmp_path / "peers.json")
    pointer = hook.load_sibling("unimatrix-codex-hook-sessionstart").WORKER_POINTER
    assert out["decision"] == "allow" and out["hook_specific_output"] == {"additional_context": pointer}
    assert "additional_context" not in out and "hookSpecificOutput" not in out
    json.dumps(out)


def test_worker_marker_without_a_session_id_still_injects(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    out = hook.run({}, tmp_path / "peers.json")
    assert out == {"decision": "allow", "hook_specific_output": {"additional_context":
                   hook.load_sibling("unimatrix-codex-hook-sessionstart").WORKER_POINTER}}


@pytest.fixture
def engine_allocator(tmp_path, monkeypatch):
    """A stamped engine root whose registration writes the session's binding into tmp_path/bindings."""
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
    monkeypatch.setattr(hook, "codex_holder", lambda: {}, raising=False)
    return root, registry, calls


def test_engine_root_allocates_before_publishing_so_session_is_never_unbound(tmp_path, engine_allocator):
    root, registry, calls = engine_allocator
    peers = tmp_path / "peers.json"
    payload = {"session_id": THREAD, "cwd": str(tmp_path)}
    out = hook.run(payload, peers, registry, engine_root=str(root))
    assert "unbound" not in out["system_message"]
    assert calls[0]["provider"] == "mistral" and calls[0]["hook_event_name"] == "SessionStart"
    assert first_row(peers)["name"] == ADDRESS["name"]


def test_subagent_start_and_unstamped_engine_never_allocate(tmp_path, engine_allocator):
    root, registry, calls = engine_allocator
    hook.run({"session_id": THREAD, "cwd": str(tmp_path), "agent_id": "child"},
             tmp_path / "p.json", registry, engine_root=str(root))
    (root / "coordinator_core" / "_engine_stamp").write_text("", encoding="utf-8")
    out = hook.run(PAYLOAD, tmp_path / "p.json", registry, engine_root=str(root))
    assert calls == [] and "unbound" in out["system_message"]


@pytest.mark.parametrize("child", [{"agent_id": "child"}, {"parent_session_id": "parent"}, {}])
def test_child_cannot_republish_a_retained_address(tmp_path, monkeypatch, engine_allocator, child):
    root, registry, calls = engine_allocator
    write_address(registry)
    if not child:
        monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    peers = tmp_path / "peers.json"
    hook.run({**PAYLOAD, **child}, peers, registry, engine_root=str(root))
    assert not calls and not peers.exists()


def test_a_raising_engine_registration_leaves_the_session_unbound_without_raising(tmp_path, engine_allocator):
    root, registry, _ = engine_allocator
    sys.modules["coordinator_core.session.external_registry"].register_current = lambda payload: 1 / 0
    out = hook.run(PAYLOAD, tmp_path / "p.json", registry, engine_root=str(root))
    assert "unbound" in out["system_message"]


def test_main_passes_the_engine_root_argument_to_run(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(hook, "run", lambda payload, engine_root=None: seen.setdefault("root", engine_root))
    monkeypatch.setattr(sys, "argv", ["hook", "--engine-root", str(tmp_path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": THREAD})))
    assert hook.main() == 0 and seen["root"] == str(tmp_path)


def test_main_reports_a_degraded_payload_without_raising(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["hook"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("not-json"))
    assert hook.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "allow" and "degraded" in out["system_message"]


def test_native_owner_evidence_rejects_the_retired_callback_after_a_same_uuid_rebind(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import psutil
    from coordinator_core.session import core, external_registry
    from coordinator_core.tui_status.session_status import SessionStatusStore, registered_session_owner

    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    vibe = SimpleNamespace(pid=4242, name=lambda: "vibe", create_time=lambda: 1700000000,
                           cmdline=lambda: ["vibe"])
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [vibe]))
    root = tmp_path / "engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text("stamped", encoding="utf-8")
    monkeypatch.setattr(hook, "codex_holder", lambda: {}, raising=False)
    payload = {**PAYLOAD, "cwd": str(tmp_path)}

    def start():
        hook.run(payload, tmp_path / "peers.json", engine_root=str(root))
        return registered_session_owner(THREAD)

    store = SessionStatusStore(tmp_path / "status", resolve_owner=registered_session_owner)
    first = start()
    assert first is not None and first.session_id == THREAD
    assert start().generation == first.generation
    external_registry.unregister(THREAD, payload={"hook_event_name": "SessionEnd", "session_id": THREAD})
    assert registered_session_owner(THREAD) is None
    fresh = start()
    assert fresh is not None and fresh.generation != first.generation
    store.publish(first)
    assert store.read(THREAD) is None
    store.publish(fresh)
    published = store.read(THREAD)
    assert published is not None and published.owner.generation == fresh.generation


def _vibe_python() -> "str | None":
    import shutil
    binary = shutil.which("vibe")
    if not binary:
        return None
    try:
        first = Path(binary).read_text(encoding="utf-8", errors="replace").splitlines()[0]
    except OSError:
        return None
    return first[2:].strip() if first.startswith("#!") and Path(first[2:].strip()).exists() else None


def _native_parse(stdout):
    """(additional_context, system_message, failure) from the installed Vibe's own session_start parser."""
    import subprocess
    python = _vibe_python()
    if python is None:
        import shutil
        if shutil.which("vibe"):
            pytest.fail("vibe is installed but its interpreter could not be resolved from the launcher")
        pytest.skip("vibe is not installed")
    code = ("import json,sys;from vibe.app_server._host_hooks import _session_start_output as p;"
            "print(json.dumps(p(sys.stdin.read())))")
    done = subprocess.run([python, "-I", "-c", code], input=stdout, capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        pytest.fail(f"installed vibe parser not importable: {done.stderr[-200:]}")
    return json.loads(done.stdout)


def test_status_line_leads_the_system_message_and_the_binding_outcome_stays_readable(tmp_path):
    out = hook.run(PAYLOAD, tmp_path / "peers.json", registry_dir=tmp_path / "none")
    line, _, binding = out["system_message"].partition(" | ")
    assert "unknown" in line and "unbound" in binding and "additional_context" not in out


def test_a_bound_session_keeps_the_binding_text_after_the_status_line(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "status_line_for", lambda payload, root=None: "ADDR · model · $0.00")
    reg = tmp_path / "registry"
    write_address(reg)
    out = hook.run(PAYLOAD, tmp_path / "peers.json", registry_dir=reg)
    assert out["system_message"].startswith("ADDR · model · $0.00 | unimatrix: peer repo-mistral-um01-7 bound")


def test_bar_ownership_suppresses_status_text_but_preserves_binding(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(hook.BAR_OWNED_ENV, "1")
    monkeypatch.setattr(hook, "status_line_for", lambda *args: pytest.fail("duplicate status surface"))
    reg = tmp_path / "registry"
    write_address(reg)
    out = hook.run(PAYLOAD, tmp_path / "peers.json", registry_dir=reg)
    assert out["system_message"].startswith("unimatrix: peer repo-mistral-um01-7 bound")
    assert "additional_context" in out["hook_specific_output"]

    monkeypatch.setattr(hook, "resolve_engine_root", lambda explicit: (None, None))
    monkeypatch.setattr(sys, "argv", ["hook", "--status"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(PAYLOAD)))
    assert hook.main() == 0
    assert capsys.readouterr().out == ""


def test_the_status_line_is_for_the_payloads_own_uuid_only(tmp_path, monkeypatch):
    seen = []
    companion = hook.load_sibling("vibe-status-companion")
    monkeypatch.setattr(hook, "load_sibling", lambda name: companion)
    monkeypatch.setattr(companion, "status_line", lambda sid, *a, **k: seen.append(sid) or f"line for {sid}")
    out = hook.status_only({**PAYLOAD, "session_id": "other-uuid"}, None)
    assert seen == ["other-uuid"] and out == {"decision": "allow", "system_message": "line for other-uuid"}


def test_pre_agent_status_row_returns_a_system_message_and_no_context(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hook, "status_line_for", lambda payload, root=None: "ADDR · idle")
    monkeypatch.setattr(sys, "argv", ["hook", "--status", "--engine-root", str(tmp_path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": THREAD, "hook_event_name": "pre_agent"})))
    assert hook.main() == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "allow", "system_message": "ADDR · idle"}
    assert hook.status_only({"session_id": THREAD, "agent_id": "child"}) is None
    monkeypatch.undo()
    assert hook.status_line_for({}) is None


def test_native_parser_reads_the_worker_pointer_and_shows_no_status_line_for_a_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    monkeypatch.setattr(hook, "status_line_for", lambda payload, root=None: "ADDR · idle")
    pointer = hook.load_sibling("unimatrix-codex-hook-sessionstart").WORKER_POINTER
    out = hook.run(PAYLOAD, tmp_path / "peers.json")
    context, message, failure = _native_parse(json.dumps(out))
    assert (context, message, failure) == (pointer, None, None)


def test_native_parser_shows_the_status_line_and_hands_the_model_its_own_name(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "status_line_for", lambda payload, root=None: "ADDR · idle")
    reg = tmp_path / "registry"
    write_address(reg)
    out = hook.run(PAYLOAD, tmp_path / "peers.json", registry_dir=reg)
    context, message, failure = _native_parse(json.dumps(out))
    assert failure is None and message.startswith("ADDR · idle")
    assert ADDRESS["name"] in context and "unimatrix-send.py" in context and "--to" in context
    assert _native_parse(json.dumps(hook.status_only(PAYLOAD)))[:2] == [None, "ADDR · idle"]


def test_a_bound_session_is_told_its_name_and_the_send_command_in_additional_context(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "status_line_for", lambda payload, root=None: None)
    reg = tmp_path / "registry"
    write_address(reg)
    out = hook.run(PAYLOAD, tmp_path / "peers.json", registry_dir=reg)
    context = out["hook_specific_output"]["additional_context"]
    assert f"Your Unimatrix session name is {ADDRESS['name']}" in context
    assert f"{hook.HERE / 'unimatrix-send.py'}" in context and "--list" in context
    assert out["system_message"].startswith(f"unimatrix: peer {ADDRESS['name']} bound")


def test_a_degraded_session_is_still_told_its_raw_routable_name_and_the_cause(tmp_path, engine_allocator):
    root, registry, _ = engine_allocator
    sys.modules["coordinator_core.session.external_registry"].register_current = lambda payload: 1 / 0
    out = hook.run(PAYLOAD, tmp_path / "p.json", registry, engine_root=str(root))
    context = out["hook_specific_output"]["additional_context"]
    assert f"vibe-{THREAD}" in context and "ZeroDivisionError" in context
    assert "ZeroDivisionError" in out["system_message"] and "unbound" in out["system_message"]


def test_an_unstamped_engine_is_named_not_silently_skipped(tmp_path, engine_allocator):
    root, registry, calls = engine_allocator
    (root / "coordinator_core" / "_engine_stamp").write_text("", encoding="utf-8")
    out = hook.run(PAYLOAD, tmp_path / "p.json", registry, engine_root=str(root))
    assert calls == [] and "not a stamped engine checkout" in out["system_message"]


def test_a_payload_without_cwd_still_registers_under_the_hook_processs_cwd(tmp_path, engine_allocator):
    root, registry, calls = engine_allocator
    hook.run({"session_id": THREAD}, tmp_path / "p.json", registry, engine_root=str(root))
    assert calls and Path(calls[0]["cwd"]).is_absolute()


def _registry_toml(tmp_path, engine):
    home = tmp_path / "home" / ".agent-coordinator-settings"
    (home / "machine-local").mkdir(parents=True)
    if engine is not None:
        (home / "machine-local" / "registry.toml").write_text(
            f'[repos]\nagent_klabauter = "{Path(engine).as_posix()}"\n', encoding="utf-8")
    return home


def _bare_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", "placeholder")
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME")
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))


def test_main_finds_settings_home_and_engine_with_the_settings_variable_unset(tmp_path, monkeypatch):
    engine = tmp_path / "engine"
    engine.mkdir()
    _registry_toml(tmp_path, engine)
    _bare_environment(tmp_path, monkeypatch)
    seen = {}
    monkeypatch.setattr(hook, "run", lambda payload, engine_root=None: seen.setdefault("root", engine_root))
    monkeypatch.setattr(sys, "argv", ["hook", "--engine-root", str(tmp_path / "moved-away")])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": THREAD})))
    assert hook.main() == 0 and seen["root"] == str(engine)


def test_main_names_a_missing_engine_instead_of_passing_silently(tmp_path, monkeypatch, capsys):
    _registry_toml(tmp_path, None)
    _bare_environment(tmp_path, monkeypatch)
    monkeypatch.setattr(hook, "status_line_for", lambda payload, root=None: None)
    monkeypatch.setattr(sys, "argv", ["hook"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(PAYLOAD)))
    assert hook.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert "repos.agent_klabauter" in out["system_message"] and "HookRootsError" in out["system_message"]
    assert f"vibe-{THREAD}" in out["hook_specific_output"]["additional_context"]


def test_pre_agent_status_row_registers_a_session_the_start_hook_missed_and_only_then(tmp_path, engine_allocator):
    root, registry, calls = engine_allocator
    registry.joinpath(f"{THREAD}.json").unlink(missing_ok=True)
    hook.status_only(PAYLOAD, str(root), registry)
    assert len(calls) == 1
    hook.status_only(PAYLOAD, str(root), registry)
    assert len(calls) == 1


def _run_script(name, env_extra, payload):
    env = {**os.environ, "COORDINATOR_AGENT_WORKER": "1", **env_extra}
    done = subprocess.run([sys.executable, str(BIN / name)], input=json.dumps(payload), env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-300:]
    return json.loads(done.stdout)


def test_orientation_parity_the_script_delivers_the_codex_pointer_where_the_native_parser_reads_it(tmp_path):
    env = {"COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings")}
    codex = _run_script("unimatrix-codex-hook-sessionstart.py", env, {"session_id": THREAD, "cwd": str(tmp_path)})
    vibe = _run_script("unimatrix-vibe-hook-sessionstart.py", env, PAYLOAD)
    pointer = codex["hookSpecificOutput"]["additionalContext"]
    assert pointer and vibe["hook_specific_output"]["additional_context"] == pointer
    assert "additional_context" not in vibe
    context, _, failure = _native_parse(json.dumps(vibe))
    assert (context, failure) == (pointer, None)


def test_the_top_level_additional_context_is_what_the_native_parser_drops():
    assert _native_parse(json.dumps({"decision": "allow", "additional_context": "x"}))[0] is None


def _vibe_adapter():
    from _unimatrix.adapters import vibe
    return vibe


def _queue_two():
    vibe = _vibe_adapter()
    vibe.spool_append(THREAD, "first ping", from_="alice")
    vibe.spool_append(THREAD, "second ping", from_="bob")
    return vibe


def _errors_file(tmp_path):
    return tmp_path / "settings" / "unimatrix" / "vibe-hook-errors.jsonl"


def test_session_start_drains_the_spool_into_additional_context_and_journals(tmp_path):
    vibe = _queue_two()
    assert vibe.spool_depth(THREAD) == 2
    out = hook.run(PAYLOAD, tmp_path / "peers.json", tmp_path / "bindings")
    context = out["hook_specific_output"]["additional_context"]
    assert "[unimatrix from alice] first ping" in context and "[unimatrix from bob] second ping" in context
    assert context.index("first ping") < context.index("second ping")
    assert vibe.spool_depth(THREAD) == 0
    assert [r["text"] for r in vibe.journal_rows(THREAD)] == ["first ping", "second ping"]


def test_session_start_keeps_the_identity_context_when_it_drains(tmp_path):
    _queue_two()
    bare = hook.run({**PAYLOAD, "session_id": "other-session"}, tmp_path / "peers.json", tmp_path / "bindings")
    drained = hook.run(PAYLOAD, tmp_path / "peers.json", tmp_path / "bindings")
    identity = bare["hook_specific_output"]["additional_context"]
    assert identity and identity.split("other-session")[0] in drained["hook_specific_output"]["additional_context"]


def test_session_start_appends_the_drain_to_the_worker_pointer(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    vibe = _queue_two()
    pointer = hook.load_sibling("unimatrix-codex-hook-sessionstart").WORKER_POINTER
    context = hook.run(PAYLOAD, tmp_path / "peers.json")["hook_specific_output"]["additional_context"]
    assert context.startswith(pointer) and "[unimatrix from bob] second ping" in context
    assert vibe.spool_depth(THREAD) == 0


def test_a_subagent_payload_does_not_drain(tmp_path):
    vibe = _queue_two()
    assert hook.run({**PAYLOAD, "agent_id": "sub-1"}, tmp_path / "peers.json", tmp_path / "bindings") is None
    assert vibe.spool_depth(THREAD) == 2 and vibe.journal_rows(THREAD) == []


def test_an_empty_spool_leaves_the_context_unchanged(tmp_path):
    out = hook.run(PAYLOAD, tmp_path / "peers.json", tmp_path / "bindings")
    assert "[unimatrix from" not in out["hook_specific_output"]["additional_context"]


def test_a_drain_failure_is_logged_loud_and_session_start_still_exits_zero(tmp_path, monkeypatch, capsys):
    vibe = _vibe_adapter()

    def boom(*_a, **_k):
        raise RuntimeError("spool exploded")

    monkeypatch.setattr(vibe, "drain", boom)
    monkeypatch.setattr(sys, "argv", ["hook"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(PAYLOAD)))
    monkeypatch.chdir(tmp_path)
    assert hook.main() == 0
    captured = capsys.readouterr()
    assert "[unimatrix] unimatrix-vibe-hook-sessionstart: RuntimeError: spool exploded" in captured.err
    row = json.loads(_errors_file(tmp_path).read_text().splitlines()[-1])
    assert (row["hook"], row["type"]) == ("unimatrix-vibe-hook-sessionstart", "RuntimeError")


def test_a_main_level_failure_is_logged_in_session_start(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["hook"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("[1]"))
    monkeypatch.chdir(tmp_path)
    assert hook.main() == 0
    assert "payload must be an object" in capsys.readouterr().err
    assert "ValueError" in _errors_file(tmp_path).read_text()


def _preagent():
    spec2 = importlib.util.spec_from_file_location("vibe_pa", BIN / "unimatrix-vibe-hook-preagent-drain.py")
    mod = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(mod)
    return mod


def test_preagent_drain_failure_is_logged_loud_and_exits_zero(tmp_path, monkeypatch, capsys):
    pre = _preagent()
    vibe = pre._adapter_mod()

    def boom(*_a, **_k):
        raise OSError("disk gone")

    monkeypatch.setattr(vibe, "drain", boom)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(PAYLOAD).encode())))
    assert pre.main() == 0
    assert "[unimatrix] unimatrix-vibe-hook-preagent-drain: OSError: disk gone" in capsys.readouterr().err
    assert "OSError" in _errors_file(tmp_path).read_text()


def test_preagent_main_level_failure_is_logged_and_exits_zero(tmp_path, monkeypatch, capsys):
    pre = _preagent()

    def boom(_payload):
        raise RuntimeError("hook body failed")

    monkeypatch.setattr(pre, "drain_for_payload", boom)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}")))
    assert pre.main() == 0
    assert "RuntimeError: hook body failed" in capsys.readouterr().err
    assert "RuntimeError" in _errors_file(tmp_path).read_text()


def test_preagent_renders_the_same_blocks_as_session_start(tmp_path):
    pre = _preagent()
    _queue_two()
    out = json.loads(pre.drain_for_payload(json.dumps(PAYLOAD).encode()))
    queued = out["hook_specific_output"]["additional_context"]
    _queue_two()
    assert hook.drain_context(PAYLOAD) == queued


class _Proc:
    pid = os.getpid()


def _spawns(tmp_path, payload=PAYLOAD, **kw):
    calls = []

    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return _Proc()

    result = REAL_START_COMPANION(payload, owner_pid=4242, directory=tmp_path / "follow", popen=popen, **kw)
    return result, calls


def test_session_start_detaches_the_companion_follower_for_the_session(tmp_path):
    result, calls = _spawns(tmp_path)
    assert result == "started" and len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[0] == sys.executable and argv[1].endswith("vibe-status-companion.py")
    assert argv[2:] == ["--owner-pid", "4242", "--follow-tty"]
    assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["stdout"] == subprocess.DEVNULL
    assert (tmp_path / "follow" / f"{THREAD}.tty-follower.pid").read_text() == str(os.getpid())


def test_a_live_follower_for_the_session_is_not_started_twice(tmp_path):
    assert _spawns(tmp_path)[0] == "started"
    result, calls = _spawns(tmp_path)
    assert result == "running" and calls == []


def test_a_dead_followers_marker_is_replaced(tmp_path):
    (tmp_path / "follow").mkdir()
    (tmp_path / "follow" / f"{THREAD}.tty-follower.pid").write_text("999999999")
    result, calls = _spawns(tmp_path)
    assert result == "started" and len(calls) == 1


def test_the_bar_owned_terminal_gets_no_second_follower(tmp_path, monkeypatch):
    monkeypatch.setenv(hook.BAR_OWNED_ENV, "1")
    result, calls = _spawns(tmp_path)
    assert result == "bar-owned" and calls == []


@pytest.mark.parametrize("payload", [{"session_id": THREAD, "agent_id": "a"}, {"session_id": THREAD, "parent_session_id": "p"}, {}])
def test_a_subagent_or_sessionless_payload_starts_nothing(tmp_path, payload):
    result, calls = _spawns(tmp_path, payload)
    assert result in ("subagent", "no-session") and calls == []


def test_a_spawn_failure_is_logged_and_never_raised(tmp_path, monkeypatch):
    logged = []
    monkeypatch.setattr(hook, "log_error", logged.append)

    def boom(argv, **kwargs):
        raise OSError("no exec")

    assert REAL_START_COMPANION(PAYLOAD, owner_pid=1, directory=tmp_path / "f", popen=boom) is None
    assert len(logged) == 1


def test_main_starts_the_companion_after_the_session_registers(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(hook, "run", lambda payload, engine_root=None: None)
    monkeypatch.setattr(hook, "start_companion", lambda payload: seen.append(payload["session_id"]))
    monkeypatch.setattr(sys, "argv", ["hook"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": THREAD})))
    assert hook.main() == 0 and seen == [THREAD]


def test_the_pre_agent_status_row_never_starts_a_companion(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(hook, "start_companion", lambda payload: seen.append(1))
    monkeypatch.setattr(hook, "status_only", lambda payload, root: None)
    monkeypatch.setattr(sys, "argv", ["hook", "--status"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": THREAD})))
    assert hook.main() == 0 and seen == []


def _rows(peers_file):
    data = json.loads(Path(peers_file).read_text())
    return data.get("peers") if isinstance(data, dict) else data


def test_a_retained_address_binds_the_name_before_the_engine_is_loaded(tmp_path, monkeypatch, engine_allocator):
    root, registry, _ = engine_allocator
    write_address(registry)
    peers = tmp_path / "peers.json"
    seen = []
    monkeypatch.setattr(hook, "allocate_engine_address",
                        lambda payload, engine_root: seen.append(peers.exists() and first_row(peers)["name"]))
    hook.run({**PAYLOAD, "cwd": str(tmp_path)}, peers, registry, engine_root=str(root))
    assert seen == [ADDRESS["name"]]


def test_a_hook_killed_in_the_slow_steps_leaves_the_intended_name_bound(tmp_path, monkeypatch, engine_allocator):
    root, registry, _ = engine_allocator
    peers = tmp_path / "peers.json"

    def killed(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(hook, "_with_status", killed)
    monkeypatch.setattr(hook, "drain_context", killed)
    with pytest.raises(KeyboardInterrupt):
        hook.run({**PAYLOAD, "cwd": str(tmp_path)}, peers, registry, engine_root=str(root))
    assert [r["name"] for r in _rows(peers)] == [ADDRESS["name"]]


def test_past_the_optional_step_deadline_the_status_line_and_drain_are_skipped(tmp_path, monkeypatch):
    registry = tmp_path / "bindings"
    write_address(registry)
    monkeypatch.setattr(hook, "codex_holder", lambda: {}, raising=False)
    monkeypatch.setattr(hook, "past_deadline", lambda now=None: True)
    monkeypatch.setattr(hook, "status_line_for", lambda *a, **k: pytest.fail("status ran past the deadline"))
    monkeypatch.setattr(hook, "drain_context", lambda *a, **k: pytest.fail("drain ran past the deadline"))
    out = hook.run(PAYLOAD, tmp_path / "peers.json", registry)
    assert "bound to Vibe session" in out["system_message"]


def test_the_deadline_is_half_the_installed_hook_timeout():
    assert not hook.past_deadline(hook.STARTED + 1) and hook.past_deadline(hook.STARTED + 6)


def test_a_rebind_keeps_the_fallback_name_as_an_alias_on_one_row(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "codex_holder", lambda: {}, raising=False)
    registry = tmp_path / "bindings"
    write_address(registry)
    peers = tmp_path / "peers.json"
    fallback = f"vibe-{THREAD}"
    peers.write_text(json.dumps([{"name": fallback, "vendor": "mistral", "target": THREAD},
                                 {"name": "other", "vendor": "mistral", "target": "other-session"}]))
    hook.run(PAYLOAD, peers, registry)
    mine = [r for r in _rows(peers) if r["target"] == THREAD]
    assert [r["name"] for r in mine] == [ADDRESS["name"]] and mine[0]["aliases"] == [fallback]
    assert [r["name"] for r in _rows(peers)].count("other") == 1
    hook.run(PAYLOAD, peers, registry)
    mine = [r for r in _rows(peers) if r["target"] == THREAD]
    assert len(mine) == 1 and mine[0]["aliases"] == [fallback]


def test_a_name_another_session_owns_is_never_taken_as_an_alias(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "codex_holder", lambda: {}, raising=False)
    registry = tmp_path / "bindings"
    write_address(registry)
    peers = tmp_path / "peers.json"
    peers.write_text(json.dumps([{"name": "old-mine", "vendor": "mistral", "target": THREAD},
                                 {"name": "someone", "vendor": "mistral", "target": "other", "aliases": ["old-mine"]}]))
    hook.run(PAYLOAD, peers, registry)
    mine = next(r for r in _rows(peers) if r["target"] == THREAD)
    assert "aliases" not in mine
