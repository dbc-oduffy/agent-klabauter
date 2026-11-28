"""Behavior pins for the Vibe (Mistral) SessionStart hook."""
import importlib.util
import io
import json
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


def test_worker_marker_adds_additional_context_not_hookSpecificOutput(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    out = hook.run(PAYLOAD, tmp_path / "peers.json")
    assert out["decision"] == "allow" and out["additional_context"] == hook.load_sibling(
        "unimatrix-codex-hook-sessionstart").WORKER_POINTER
    assert "hookSpecificOutput" not in out
    json.dumps(out)


def test_worker_marker_without_a_session_id_still_injects(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    out = hook.run({}, tmp_path / "peers.json")
    assert out == {"decision": "allow", "additional_context":
                   hook.load_sibling("unimatrix-codex-hook-sessionstart").WORKER_POINTER}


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
