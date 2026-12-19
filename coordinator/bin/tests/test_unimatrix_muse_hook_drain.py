"""Exact-root enrollment, queue custody and consumption through Muse's real hook contract."""
import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from _unimatrix.adapters import muse
    sid = str(uuid.uuid4())
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "native"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "coord"))
    monkeypatch.setenv("MUSE_SESSION_ID", sid)
    monkeypatch.setenv("MUSE_THREAD_ID", sid)
    path = muse._native_record(sid)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema_version": 1, "session_id": sid, "target_eligibility": "message_capable",
                                "process_generation_hint": f"pid={os.getpid()}"}))
    native = [{"sessionId": sid, "openedBy": "tui"}]
    calls = []
    def listing(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"sessions": native}))
    monkeypatch.setenv("MUSE_BIN", sys.executable)
    monkeypatch.setattr(muse.subprocess, "run", listing)
    return muse, sid, path, native, calls


def hook(root, event, emit=None):
    muse, sid, *_ = root
    out = []
    muse.handle_hook({"hook_event_name": event, "session_id": sid}, emit or out.append)
    return out


def send(root, text="nonce"):
    muse, sid, *_ = root
    return asyncio.run(muse.deliver({"target": sid, "source_name": "codex.box"}, text))


def test_root_lease_routes_once_and_neighbors_remain_isolated(root, monkeypatch):
    muse, sid, path, native, calls = root
    assert "not enrolled" in send(root)
    assert not hook(root, "SessionStart")
    assert muse.discover_peers() == [{"name": "muse-" + sid, "vendor": "muse", "target": sid}]
    assert muse.live_sender() == sid
    first, second = send(root), send(root, "second")
    assert first["queued"] and second["queued"] and first["msg_id"] != second["msg_id"]
    monkeypatch.setenv("MUSE_THREAD_ID", str(uuid.uuid4()))
    assert muse.live_sender() is None and not hook(root, "UserPromptSubmit")
    monkeypatch.setenv("MUSE_THREAD_ID", sid)
    assert hook(root, "UserPromptSubmit") == [{"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": "[unimatrix from codex.box] nonce\n\n"
                                                                "[unimatrix from codex.box] second"}}]
    assert not hook(root, "UserPromptSubmit")
    assert not hook(root, "SessionEnd")
    assert not muse.discover_peers() and "not enrolled" in send(root)
    assert len([c for c in calls if "session-message" not in c]) == 1


@pytest.mark.parametrize("invalid", ["side", "exec", "duplicate", "excluded", "unrelated", "foreign_id"])
def test_side_roots_and_unverified_owners_never_enroll(root, invalid, monkeypatch):
    muse, sid, path, native, calls = root
    row = json.loads(path.read_text())
    if invalid == "side":
        native[0]["sideOf"] = str(uuid.uuid4())
    elif invalid == "exec":
        native[0]["openedBy"] = "exec"
    elif invalid == "duplicate":
        native.append(dict(native[0]))
    elif invalid == "excluded":
        row["target_eligibility"] = "launch_excluded"
    elif invalid == "unrelated":
        monkeypatch.setattr(muse, "_ancestor", lambda pid: False)
    else:
        row["session_id"] = str(uuid.uuid4())
    path.write_text(json.dumps(row))
    hook(root, "SessionStart")
    assert not muse.discover_peers() and not muse.live_sender() and "not enrolled" in send(root)


def test_dead_or_recycled_owner_refused_and_queue_not_inherited(root, monkeypatch):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    assert send(root)["queued"]
    monkeypatch.setattr(muse.proc, "proc_start", lambda pid: "recycled")
    assert not muse.discover_peers() and "not enrolled" in send(root) and not muse.live_sender()
    assert not hook(root, "UserPromptSubmit")
    assert list(muse._legs().glob("custody/*.retired"))


def test_full_queue_preserves_earlier_custody_and_ambiguous_hook_output_is_not_replayed(root, monkeypatch):
    muse, *_ = root
    hook(root, "SessionStart")
    assert send(root)["queued"]
    monkeypatch.setattr(muse, "SPOOL_MAX_BYTES", 4)
    assert "full" in send(root, "later")
    def broken(output):
        assert output["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] nonce"
        raise BrokenPipeError()
    with pytest.raises(BrokenPipeError):
        hook(root, "UserPromptSubmit", broken)
    assert not hook(root, "UserPromptSubmit") and list(muse._legs().glob("custody/*.claimed"))


def test_session_end_preserves_pending_custody_and_releases_active_files(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    receipt = send(root)
    hook(root, "SessionEnd")
    directory = muse._legs()
    assert not (directory / f"{sid}.json").exists() and not (directory / f"{sid}.queue").exists()
    assert json.loads(next((directory / "custody").glob("*.retired")).read_text())["id"] == receipt["msg_id"]
    assert not list(directory.glob("*.queue.lock"))


def test_failed_queue_replacement_keeps_earlier_receipt(root, monkeypatch):
    muse, *_ = root
    hook(root, "SessionStart")
    assert send(root, "first")["queued"]

    def fail_replace(source, destination):
        raise OSError("write failure")

    with monkeypatch.context() as patch:
        patch.setattr(muse.os, "replace", fail_replace)
        assert "receipt unavailable" in send(root, "second")
    output = hook(root, "UserPromptSubmit")
    assert output[0]["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] first"


def test_a_queued_send_leaves_a_queued_custody_record_and_names_it(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    reply = send(root)
    record = muse._legs() / "custody" / f"{reply['msg_id']}.queued"
    assert record.is_file() and reply["custody"] == str(record) and reply["delivers_on"] == "next-prompt"
    assert "pending" not in reply and json.loads(record.read_text())["text"] == "nonce"


def test_mid_turn_send_keeps_queued_custody(root, monkeypatch):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    mid = "d9003228-a2c5-4a49-9eec-cd2c2f0a2b8f"
    monkeypatch.setattr(muse.uuid, "uuid4", lambda: uuid.UUID(mid))
    reply = send(root, "sent while the leg is replying")
    custody = muse._legs() / "custody"
    queued = custody / f"{mid}.queued"
    assert reply["queued"] is True and reply["msg_id"] == mid and reply["custody"] == str(queued)
    assert queued.is_file() and not (custody / f"{mid}.delivered").exists()
    assert (muse._legs() / f"{sid}.queue").is_file()
    out = hook(root, "UserPromptSubmit")
    assert "sent while the leg is replying" in out[0]["hookSpecificOutput"]["additionalContext"]
    assert (custody / f"{mid}.delivered").is_file() and not queued.exists()


def test_a_message_queued_mid_turn_arrives_on_the_next_post_tool_use(root):
    assert not hook(root, "SessionStart")
    assert not hook(root, "UserPromptSubmit")
    assert send(root, "mid-turn")["queued"]
    assert hook(root, "PostToolUse") == [{"hookSpecificOutput": {
        "hookEventName": "PostToolUse", "additionalContext": "[unimatrix from codex.box] mid-turn"}}]
    assert not hook(root, "PostToolUse")


@pytest.mark.parametrize("event", ["PostToolUse", "PreLLMCall"])
def test_empty_drain_queue_skips_ancestor_walk(root, monkeypatch, event):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    walks = []
    original_ancestor = muse._ancestor

    def reject_owner(pid):
        walks.append(pid)
        return False

    monkeypatch.setattr(muse, "_ancestor", reject_owner)
    assert not hook(root, event)
    assert walks == []
    assert send(root, "pending")["queued"]
    assert not hook(root, event)
    assert walks == [os.getpid()]
    assert (muse._legs() / f"{sid}.queue").is_file()
    monkeypatch.setattr(muse, "_ancestor", original_ancestor)
    assert hook(root, event) == [{"hookSpecificOutput": {
        "hookEventName": event, "additionalContext": "[unimatrix from codex.box] pending"}}]
    assert not hook(root, event)


@pytest.mark.parametrize("prompt_submitted", [True, False])
def test_pre_llm_delivers_once_without_post_tool_drain(root, prompt_submitted):
    hook(root, "SessionStart")
    if prompt_submitted:
        assert not hook(root, "UserPromptSubmit")
    receipt = send(root, "after prompt")
    assert receipt["queued"]
    queued = Path(receipt["custody"])
    assert hook(root, "PreLLMCall") == [{"hookSpecificOutput": {
        "hookEventName": "PreLLMCall", "additionalContext": "[unimatrix from codex.box] after prompt"}}]
    assert not hook(root, "PreLLMCall")
    assert not queued.exists() and queued.with_suffix(".delivered").is_file()


def test_a_drain_renames_queued_to_delivered_and_keeps_the_delivered_record(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    mid = send(root)["msg_id"]
    custody = muse._legs() / "custody"
    assert hook(root, "UserPromptSubmit")
    assert (custody / f"{mid}.delivered").is_file() and not (custody / f"{mid}.queued").exists()
    assert not list(custody.glob("*.claimed"))


def test_a_mismatched_owner_line_is_stranded_and_the_matching_line_still_delivers(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    stale = send(root, "stale")["msg_id"]
    good = send(root, "good")["msg_id"]
    queue = muse._legs() / f"{sid}.queue"
    lines = [json.loads(line) for line in queue.read_bytes().splitlines()]
    lines[0]["proc_start"] = "someone-else"
    queue.write_bytes(b"".join(json.dumps(m).encode() + b"\n" for m in lines))
    out = hook(root, "UserPromptSubmit")
    assert out[0]["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] good"
    custody = muse._legs() / "custody"
    assert (custody / f"{stale}.stranded").is_file() and not (custody / f"{stale}.queued").exists()
    assert (custody / f"{good}.delivered").is_file() and not queue.exists()
    assert not hook(root, "UserPromptSubmit")


def test_a_drain_writes_a_muse_seen_receipt_only_for_the_ids_it_emitted(root):
    from _unimatrix import observed_state
    muse, sid, *_ = root
    hook(root, "SessionStart")
    stale = send(root, "stale")["msg_id"]
    good = send(root, "good")["msg_id"]
    queue = muse._legs() / f"{sid}.queue"
    lines = [json.loads(line) for line in queue.read_bytes().splitlines()]
    lines[0]["proc_start"] = "someone-else"
    queue.write_bytes(b"".join(json.dumps(m).encode() + b"\n" for m in lines))
    assert observed_state.seen_rows(good) == [] and observed_state.seen_rows(stale) == []
    assert hook(root, "UserPromptSubmit")
    rows = observed_state.seen_rows(good)
    assert len(rows) == 1 and rows[0]["family"] == "muse" and rows[0]["session"] == sid
    assert observed_state.seen_rows(stale) == []
    assert not hook(root, "UserPromptSubmit") and len(observed_state.seen_rows(good)) == 1


def test_a_queued_message_before_any_drain_and_a_failed_emit_write_no_seen_receipt(root):
    from _unimatrix import observed_state
    muse, sid, *_ = root
    hook(root, "SessionStart")
    mid = send(root)["msg_id"]
    assert observed_state.seen_rows(mid) == []

    def broken(output):
        raise BrokenPipeError()

    with pytest.raises(BrokenPipeError):
        hook(root, "UserPromptSubmit", broken)
    assert observed_state.seen_rows(mid) == []


def test_a_malformed_queue_line_is_kept_unparseable_and_the_matching_line_still_delivers(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    good = send(root, "good")["msg_id"]
    queue = muse._legs() / f"{sid}.queue"
    queue.write_bytes(b"{not json\n" + queue.read_bytes())
    out = hook(root, "UserPromptSubmit")
    assert out[0]["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] good"
    custody = muse._legs() / "custody"
    kept = list(custody.glob(f"{sid}.*.unparseable"))
    assert len(kept) == 1 and kept[0].read_bytes() == b"{not json\n"
    assert (custody / f"{good}.delivered").is_file() and not queue.exists()
    assert not hook(root, "UserPromptSubmit")


def test_retiring_a_queue_turns_each_queued_record_into_retired(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    mid = send(root)["msg_id"]
    hook(root, "SessionEnd")
    custody = muse._legs() / "custody"
    assert (custody / f"{mid}.retired").is_file() and not list(custody.glob("*.queued"))


def test_a_custody_write_failure_after_the_queue_commits_still_reports_queued(root, monkeypatch):
    muse, *_ = root
    hook(root, "SessionStart")

    def fail_custody(*args):
        raise OSError("custody write failure")

    monkeypatch.setattr(muse, "_write_custody", fail_custody)
    reply = send(root, "kept")
    assert reply["queued"] is True and "custody" not in reply and reply["delivers_on"] == "next-prompt"
    output = hook(root, "UserPromptSubmit")
    assert output[0]["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] kept"


def test_a_non_uuid_row_id_gets_no_custody_record_on_retire(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    queue = muse._legs() / f"{sid}.queue"
    queue.write_bytes(json.dumps({"id": "not-a-uuid", "text": "x"}).encode() + b"\n")
    assert muse._msg_id({"id": "not-a-uuid"}) is None
    muse._retire_queue(queue)
    assert not [path for path in (muse._legs() / "custody").glob("*") if not path.name.startswith(sid)]


def count_ancestor_walks(muse, monkeypatch):
    walks = []
    real = muse._ancestor
    monkeypatch.setattr(muse, "_ancestor", lambda *args, **kwargs: walks.append(args) or real(*args, **kwargs))
    return walks


@pytest.mark.parametrize("event", ["PostToolUse", "PreLLMCall"])
def test_an_empty_drain_callback_walks_no_ancestors_and_touches_no_files(root, monkeypatch, event):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    walks = count_ancestor_walks(muse, monkeypatch)
    before = sorted(p.name for p in muse._legs().rglob("*"))
    for _ in range(3):
        assert not hook(root, event)
    assert walks == [] and sorted(p.name for p in muse._legs().rglob("*")) == before
    (muse._legs() / f"{sid}.queue").write_bytes(b"")
    assert not hook(root, event) and walks == []


def test_the_walk_returns_when_the_drain_gate_reports_pending_work(root, monkeypatch):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    walks = count_ancestor_walks(muse, monkeypatch)
    monkeypatch.setattr(muse, "_drain_pending", lambda sid: True)
    assert not hook(root, "PostToolUse") and len(walks) == 1


@pytest.mark.parametrize("event", ["PostToolUse", "PreLLMCall"])
def test_a_message_queued_after_prompt_submit_delivers_once_on_a_drain_only_event(root, monkeypatch, event):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    assert not hook(root, "UserPromptSubmit")
    assert send(root, "after prompt")["queued"]
    walks = count_ancestor_walks(muse, monkeypatch)
    assert hook(root, event) == [{"hookSpecificOutput": {
        "hookEventName": event, "additionalContext": "[unimatrix from codex.box] after prompt"}}]
    assert len(walks) == 1 and not hook(root, event) and len(walks) == 1


def test_pre_llm_call_alone_wakes_a_continuation_turn_with_no_prompt_submit_or_tool_hook(root):
    hook(root, "SessionStart")
    assert not hook(root, "UserPromptSubmit")
    assert send(root, "wake")["queued"]
    assert hook(root, "PreLLMCall")[0]["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] wake"
    assert send(root, "again")["queued"]
    assert hook(root, "PreLLMCall")[0]["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] again"


@pytest.mark.parametrize("event", ["PostToolUse", "PreLLMCall"])
def test_a_refused_ownership_check_keeps_queued_work_on_a_drain_only_event(root, monkeypatch, event):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    mid = send(root, "kept")["msg_id"]
    queue = muse._legs() / f"{sid}.queue"
    with monkeypatch.context() as patch:
        patch.setattr(muse, "_ancestor", lambda pid: False)
        assert not hook(root, event)
    assert queue.is_file() and (muse._legs() / "custody" / f"{mid}.queued").is_file()
    assert not list(muse._legs().glob("custody/*.claimed"))
    assert hook(root, event)[0]["hookSpecificOutput"]["additionalContext"].endswith("kept")


def test_a_queue_drained_between_the_gate_and_the_lock_emits_nothing(root, monkeypatch):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    send(root, "raced")
    queue = muse._legs() / f"{sid}.queue"
    real = muse._ancestor

    def drained_elsewhere(*args, **kwargs):
        queue.unlink()
        return real(*args, **kwargs)

    monkeypatch.setattr(muse, "_ancestor", drained_elsewhere)
    assert not hook(root, "PreLLMCall")


@pytest.mark.parametrize("event", ["PostToolUse", "PreLLMCall"])
def test_a_drain_only_event_still_enrolls_a_root_with_no_leg_record(root, event):
    muse, sid, *_ = root
    assert muse.discover_peers() == []
    assert not hook(root, event)
    assert muse.discover_peers() == [{"name": "muse-" + sid, "vendor": "muse", "target": sid}]


REGISTERED = "repo-muse-um01-3"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A stamped engine whose external_registry registers into the settings home like the real one."""
    import types
    import coordinator_core.session as session_pkg
    base = tmp_path / "engine"
    (base / "coordinator_core").mkdir(parents=True)
    (base / "coordinator_core" / "_engine_stamp").write_text("stamped", encoding="utf-8")
    calls = []
    fake = types.ModuleType("coordinator_core.session.external_registry")
    fake.outcome = {"address_version": 1, "name": REGISTERED}

    def register_current(payload):
        calls.append(payload)
        if isinstance(fake.outcome, Exception):
            raise fake.outcome
        return fake.outcome

    fake.register_current = register_current
    monkeypatch.setitem(sys.modules, "coordinator_core.session.external_registry", fake)
    monkeypatch.setattr(session_pkg, "external_registry", fake, raising=False)
    return base, fake, calls


def announce(root, engine, event, **extra):
    muse, sid, *_ = root
    base, *_ = engine
    out = []
    muse.handle_hook({"hook_event_name": event, "session_id": sid, "cwd": str(base), **extra}, out.append,
                     identity=lambda payload: muse.register_identity(payload, str(base)))
    return out


def test_session_start_registers_and_tells_the_session_its_address_and_send_command(root, engine):
    muse, sid, *_ = root
    (out,) = announce(root, engine, "SessionStart")
    context = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert f"Your Unimatrix session name is {REGISTERED}" in context
    assert "unimatrix-send.py" in context and "--to" in context
    call = engine[2][0]
    assert call["provider"] == "muse" and call["session_id"] == sid and call["hook_event_name"] == "SessionStart"
    assert announce(root, engine, "UserPromptSubmit") == [] and len(engine[2]) == 1


def test_the_first_prompt_announces_when_session_start_did_not_and_carries_queued_mail(root, engine):
    muse, *_ = root
    hook(root, "SessionStart")
    assert send(root)["queued"]
    (out,) = announce(root, engine, "UserPromptSubmit")
    context = out["hookSpecificOutput"]["additionalContext"]
    assert context.index("Your Unimatrix session name") < context.index("[unimatrix from codex.box] nonce")
    assert announce(root, engine, "UserPromptSubmit") == []


def test_a_failed_registration_still_names_the_raw_routable_address_and_the_cause(root, engine):
    muse, sid, *_ = root
    engine[1].outcome = ZeroDivisionError("boom")
    (out,) = announce(root, engine, "SessionStart")
    context = out["hookSpecificOutput"]["additionalContext"]
    assert f"muse-{sid}" in context and "ZeroDivisionError" in context


def test_a_missing_or_unstamped_engine_is_named_never_silent(root, engine):
    muse, sid, *_ = root
    base = engine[0]
    (base / "coordinator_core" / "_engine_stamp").write_text("", encoding="utf-8")
    (out,) = announce(root, engine, "SessionStart")
    assert "not a stamped engine checkout" in out["hookSpecificOutput"]["additionalContext"] and not engine[2]
    assert "HookRootsError" in muse.register_identity({"session_id": sid}, None, "HookRootsError: repos.agent_klabauter unset")


def test_a_worker_row_and_a_subagent_get_no_address(root, engine):
    muse, sid, *_ = root
    engine[1].outcome = {"name": "muse-repo-abcdef12"}
    assert announce(root, engine, "SessionStart") == []
    assert muse.register_identity({"session_id": sid, "agent_id": "child"}, str(engine[0])) is None


def test_session_end_and_an_unenrolled_root_register_nothing(root, engine, monkeypatch):
    announce(root, engine, "SessionEnd")
    assert not engine[2]
    monkeypatch.setenv("MUSE_THREAD_ID", str(uuid.uuid4()))
    assert announce(root, engine, "SessionStart") == [] and not engine[2]


def test_session_start_without_a_native_record_registers_and_announces_but_writes_no_leg(root, engine):
    muse, sid, path, *_ = root
    path.unlink()
    (out,) = announce(root, engine, "SessionStart")
    assert REGISTERED in out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert len(engine[2]) == 1 and engine[2][0]["session_id"] == sid
    assert not (muse._legs() / f"{sid}.json").exists() and not (muse._legs() / f"{sid}.queue").exists()


def test_a_missing_native_record_registers_only_on_session_start_for_the_root(root, engine, monkeypatch):
    muse, sid, path, *_ = root
    path.unlink()
    assert announce(root, engine, "UserPromptSubmit") == [] and announce(root, engine, "SessionEnd") == []
    assert not engine[2]
    monkeypatch.setenv("MUSE_SESSION_ID", str(uuid.uuid4()))
    assert announce(root, engine, "SessionStart") == [] and not engine[2]


def test_the_installed_script_resolves_the_engine_from_the_registry_with_the_settings_variable_unset(root, tmp_path, monkeypatch):
    import importlib.util
    bin_dir = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("muse_drain_script", bin_dir / "unimatrix-muse-hook-drain.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    home = tmp_path / "home" / ".agent-coordinator-settings"
    (home / "machine-local").mkdir(parents=True)
    engine_dir = tmp_path / "klabauter"
    engine_dir.mkdir()
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME")
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    found, error = script.resolve_roots(None, str(tmp_path / "moved-away"))
    assert found is None and "repos.agent_klabauter" in error and "HookRootsError" in error
    (home / "machine-local" / "registry.toml").write_text(
        f'[repos]\nagent_klabauter = "{engine_dir.as_posix()}"\n', encoding="utf-8")
    found, error = script.resolve_roots(None, str(tmp_path / "moved-away"))
    assert (found, error) == (str(engine_dir), None)
    assert os.environ["COORDINATOR_SETTINGS_HOME"] == str(home)


def test_roster_shows_the_registered_name_and_keeps_the_raw_address_as_a_send_alias(root, engine):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    assert muse.discover_peers() == [{"name": f"muse-{sid}", "vendor": "muse", "target": sid}]
    registry = Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "host-sessions" / "muse"
    registry.mkdir(parents=True)
    (registry / f"{sid}.json").write_text(json.dumps({"provider": "muse", "session_id": sid, "name": REGISTERED}))
    assert muse.discover_peers() == [{"name": REGISTERED, "vendor": "muse", "target": sid, "aliases": [f"muse-{sid}"]}]
    (registry / f"{sid}.json").write_text(json.dumps({"provider": "muse", "session_id": sid, "name": REGISTERED,
                                                     "ended_at": 1}))
    assert muse.discover_peers()[0]["name"] == f"muse-{sid}"


def _index(muse, rows, *, columns="session_id, session_name, logged_session_name"):
    import sqlite3
    db = muse._data_home() / "muse" / "session-index.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    db.unlink(missing_ok=True)
    conn = sqlite3.connect(db)
    conn.execute(f"CREATE TABLE sessions ({columns})")
    if rows:
        conn.executemany(f"INSERT INTO sessions VALUES ({','.join('?' * len(rows[0]))})", rows)
    conn.commit()
    conn.close()


def _registered(sid, name):
    registry = Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "host-sessions" / "muse"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / f"{sid}.json").write_text(json.dumps({"provider": "muse", "session_id": sid, "name": name}))


def test_roster_names_the_row_by_muses_own_name_and_keeps_both_former_addresses(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    _registered(sid, REGISTERED)
    _index(muse, [(sid, None, "swift-auriga")])
    assert muse.discover_peers() == [{"name": REGISTERED, "vendor": "muse", "target": sid,
                                      "aliases": [f"muse-{sid}", "swift-auriga"]}]
    assert muse.sid_for_name("swift-auriga") == muse.sid_for_name(REGISTERED) == muse.sid_for_name(f"muse-{sid}") == sid
    _index(muse, [])
    assert muse.discover_peers()[0]["name"] == REGISTERED


def test_without_a_registry_name_the_raw_address_is_the_only_alias(root):
    muse, sid, *_ = root
    _index(muse, [(sid, None, "swift-auriga")])
    assert muse.roster_row(sid) == {"name": "swift-auriga", "vendor": "muse", "target": sid, "aliases": [f"muse-{sid}"]}


def test_an_explicit_session_name_beats_the_logged_one_and_an_empty_one_does_not(root):
    muse, sid, *_ = root
    _index(muse, [(sid, "chosen", "logged")])
    assert muse.display_name(sid) == "chosen"
    _index(muse, [(sid, "", "logged")])
    assert muse.display_name(sid) == "logged"


@pytest.mark.parametrize("case", ["no_db", "no_table", "no_column", "no_row", "unsafe", "dotted", "empty"])
def test_an_unreadable_or_unsafe_name_falls_back_to_the_registry_row(root, case):
    muse, sid, *_ = root
    _registered(sid, REGISTERED)
    db = muse._data_home() / "muse" / "session-index.db"
    if case == "no_table":
        db.parent.mkdir(parents=True, exist_ok=True)
        import sqlite3
        sqlite3.connect(db).close()
    elif case == "no_column":
        _index(muse, [(sid, "x")], columns="session_id, session_name")
    elif case == "no_row":
        _index(muse, [(str(uuid.uuid4()), None, "swift-auriga")])
    elif case != "no_db":
        _index(muse, [(sid, None, {"unsafe": "has space", "dotted": "swift.auriga", "empty": ""}[case])])
    assert muse.display_name(sid) is None
    assert muse.roster_row(sid)["name"] == REGISTERED


def test_two_live_roots_sharing_a_name_both_keep_their_registry_form(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    other = str(uuid.uuid4())
    (muse._legs() / f"{other}.json").write_text((muse._legs() / f"{sid}.json").read_text().replace(sid, other))
    _index(muse, [(sid, None, "twin"), (other, None, "twin")])
    shown = {sid: "twin", other: "twin"}
    assert muse.roster_row(sid, shown)["name"] == f"muse-{sid}"
    assert muse.roster_row(other, shown)["name"] == f"muse-{other}"
    assert muse.roster_row(sid, {sid: "twin", other: None})["name"] == "twin"


def test_a_name_equal_to_another_roots_address_is_dropped(root):
    muse, sid, *_ = root
    other = str(uuid.uuid4())
    _registered(other, REGISTERED)
    for taken in (REGISTERED, f"muse-{other}", other):
        assert muse.roster_row(sid, {sid: taken, other: None})["name"] == f"muse-{sid}"
    assert muse.roster_row(sid, {sid: "free", other: None})["name"] == "free"


def test_a_locked_index_keeps_the_last_good_name_and_a_clean_read_replaces_it(root):
    import sqlite3
    muse, sid, *_ = root
    _index(muse, [(sid, None, "first")])
    assert muse.display_name(sid) == "first"
    lock = sqlite3.connect(muse._data_home() / "muse" / "session-index.db", isolation_level=None)
    lock.execute("BEGIN EXCLUSIVE")
    try:
        assert muse.display_name(sid) == "first"
    finally:
        lock.execute("ROLLBACK")
        lock.close()
    conn = sqlite3.connect(muse._data_home() / "muse" / "session-index.db")
    conn.execute("UPDATE sessions SET logged_session_name = 'second'")
    conn.commit()
    conn.close()
    assert muse.display_name(sid) == "second"


def test_the_announced_name_is_the_roster_name(root, engine):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    _index(muse, [(sid, None, "swift-auriga")])
    def register(payload):
        _registered(sid, REGISTERED)
        return {"address_version": 1, "name": REGISTERED}
    engine[1].register_current = register
    (out,) = announce(root, engine, "UserPromptSubmit")
    assert f"Your Unimatrix session name is {REGISTERED}." in out["hookSpecificOutput"]["additionalContext"]
    assert muse.discover_peers()[0]["name"] == REGISTERED
