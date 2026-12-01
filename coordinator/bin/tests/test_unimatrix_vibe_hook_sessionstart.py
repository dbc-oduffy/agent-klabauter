"""Behavior pins for the Vibe (Mistral) SessionStart hook."""
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("vibe_ss", BIN / "unimatrix-vibe-hook-sessionstart.py")
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

THREAD = "1f0e6d2e-8a41-4c66-9b2e-000000000001"
ADDRESS = {"schema_version": 1, "provider": "mistral", "session_id": THREAD, "address_version": 1,
           "name": "repo-mistral-um01-7", "box": "um01"}
PAYLOAD = {"session_id": THREAD, "cwd": "/nowhere", "source": "startup",
           "model": "mistral-medium-3-5"}


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)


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
