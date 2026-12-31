"""Headless fire records: one mid-read retry, and session records under the checkout root."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.ops.dispatch_emit import headless_transcript
from coordinator_core.ops.dispatch_emit.headless_transcript import read_headless_evidence


_FIRE = "1" * 32


def _stream(path, events):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")


def _make_fire(root, backend, events, *, complete=True):
    registry = root / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    directory = registry / "headless" / _FIRE
    journal = [
        {"type": "agent", "id": "2", "options": {
            "label": "review", "phase": "review", "agentType": "coordinator:reviewer",
        }},
        {"type": "event", "event": "agent-start", "label": "review", "phase": "review"},
    ]
    if complete:
        journal.append({"type": "event", "event": "agent-complete", "label": "review", "phase": "review"})
    _stream(directory / "journal.jsonl", journal)
    _stream(directory / "agents" / "2" / "stdout.jsonl", events)
    (registry / f"{_FIRE}.json").write_text(json.dumps({
        "run_id": "run", "backend": backend, "artifact_dir": str(directory),
    }), encoding="utf-8")
    _owner_entry(root, _FIRE, "run")


def _codex_call(item_id, *, server="project-rag", failure=None):
    item = {
        "type": "mcp_tool_call", "id": item_id, "server": server, "tool": "project_symbol",
        "arguments": {"name": "subject"}, "status": "in_progress", "error": None, "result": None,
    }
    done = {**item, "status": "failed" if failure else "completed",
            "error": {"message": failure} if failure else None,
            "result": None if failure else {"content": [], "structured_content": None}}
    return [{"type": "item.started", "item": item}, {"type": "item.completed", "item": done}]


def _codex_split_call(item_id, server, tool, arguments):
    item = {"type": "mcp_tool_call", "id": item_id, "server": server, "tool": tool, "arguments": arguments,
            "status": "in_progress", "error": None, "result": None}
    done = {**item, "status": "completed", "result": {"content": [], "structured_content": None}}
    return [{"type": "item.started", "item": item}, {"type": "item.completed", "item": done}]


def _vibe_call(status="completed", name="mcp_project_rag.project_symbol"):
    state = {
        "completed": {"status": "completed", "output": {"type": "success", "content": []}},
        "failed": {"status": "failed", "error": {"message": "connection refused"}},
        "skipped": {"status": "skipped", "reason": "tool skipped"},
    }[status]
    return {
        "type": "effect", "toolCallId": "call-1", "generationStatus": "completed",
        "detail": {"kind": "tool", "toolName": name, "input": {"name": "subject"}},
        "state": state,
    }


def _read(root):
    evidence = read_headless_evidence(root, "run")
    assert evidence.reason is None
    row, = evidence.rows
    return row


def test_a_bound_fire_disambiguates_retries_and_still_checks_the_run(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    registry = tmp_path / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    (registry / f"{'c' * 32}.json").write_text('{"run_id":"run"}', encoding="utf-8")
    _owner_entry(tmp_path, "c" * 32, "run")
    assert read_headless_evidence(tmp_path, "run").reason == "multiple matching headless fires"
    selected = read_headless_evidence(tmp_path, "run", expected_fire=_FIRE)
    assert selected.fire_id == _FIRE and selected.rows[0]["rag_calls"] == 0
    wrong = read_headless_evidence(tmp_path, "another-run", expected_fire=_FIRE)
    assert wrong.reason == "headless fire does not name the requested run" and not wrong.rows


def test_a_git_common_dir_root_reads_the_checkout_root_session_records(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    common = tmp_path / ".git"
    common.mkdir()
    assert headless_transcript.checkout_root(common) == tmp_path.resolve()
    assert headless_transcript.checkout_root(tmp_path) == tmp_path.resolve()
    via_common = read_headless_evidence(common, "run")
    assert via_common.reason is None and via_common.fire_id == _FIRE


def test_a_gitfile_and_a_worktree_private_git_dir_read_the_checkout_not_the_git_dir(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    gitfile = tmp_path / ".git"
    gitfile.write_text("gitdir: /unused\n", encoding="utf-8")
    assert headless_transcript.checkout_root(gitfile) == tmp_path.resolve()
    assert headless_transcript.checkout_text(gitfile) == str(tmp_path.resolve())
    via_file = read_headless_evidence(gitfile, "run")
    assert via_file.reason is None and via_file.fire_id == _FIRE
    plain = tmp_path / "plain"
    plain.mkdir()
    assert headless_transcript.checkout_root(plain) == plain.resolve()
    assert headless_transcript.checkout_text(plain) == str(plain)
    private = tmp_path / "private-git"
    private.mkdir()
    (private / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (private / "commondir").write_text("../..\n", encoding="utf-8")
    (private / "gitdir").write_text(str(gitfile) + "\n", encoding="utf-8")
    assert headless_transcript.checkout_root(private) == tmp_path.resolve()
    via_private = read_headless_evidence(private, "run")
    assert via_private.reason is None and via_private.fire_id == _FIRE
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    (decoy / "gitdir").write_text(str(gitfile) + "\n", encoding="utf-8")
    assert headless_transcript.checkout_root(decoy) == decoy.resolve()


def test_codex_attempts_dedup_and_match_successful_subjects(tmp_path):
    call = _codex_call("item_1")
    events = [
        {"type": "thread.started"}, {"type": "turn.started"},
        *call, call[1], *_codex_call("item_2", failure="call timed out"),
        *_codex_call("item_3", server="other"),
        {"type": "item.completed", "item": {"type": "agent_message", "id": "item_4", "text": "Report"}},
        {"type": "turn.completed"},
    ]
    _make_fire(tmp_path, "codex", events)
    row = _read(tmp_path)
    assert row["agent_id"] == f"{_FIRE}:2"
    assert row["request_id"] == "2"
    assert row["tool_calls"] == 3
    assert row["rag_calls"] == row["structural_calls"] == 2
    assert row["rag_failed"] == row["rag_timeouts"] == 1
    assert row["rag_positions"] == [0, 1]
    assert row["rag_evidence"] == ({"tool": "project_symbol", "arguments": {"name": "subject"}},)
    assert len(row["tool_evidence"]) == 2
    assert row["tool_evidence_complete"]
    assert row["final_text"] == "Report"


def _codex_with_items(*items):
    return [{"type": "thread.started"}, {"type": "turn.started"}, *_codex_call("item_1"), *items,
            {"type": "turn.completed"}]


def test_codex_exec_tool_call_wrapper_is_classified_and_not_a_skipped_type(tmp_path):
    wrapper = {"id": "item_w", "type": "tool_call", "tool": "exec"}
    _make_fire(tmp_path, "codex", _codex_with_items(
        {"type": "item.started", "item": wrapper}, {"type": "item.completed", "item": wrapper},
        {"type": "item.completed", "item": {"id": "item_x", "type": "tool_call", "tool": "wait"}}))
    row = _read(tmp_path)
    assert row["rag_calls"] == 1 and row["tool_calls"] == 1
    assert "skipped_item_types" not in row


def test_codex_unknown_item_types_are_counted_and_never_counted_as_tool_calls(tmp_path):
    future = {"id": "item_f", "type": "future_widget"}
    no_id = {"type": "future_widget"}
    _make_fire(tmp_path, "codex", _codex_with_items(
        {"type": "item.started", "item": future}, {"type": "item.completed", "item": future},
        {"type": "item.completed", "item": no_id}, {"type": "item.completed", "item": {"id": "i", "type": "other_x"}}))
    row = _read(tmp_path)
    assert row["rag_calls"] == 1 and row["tool_calls"] == 1
    assert row["skipped_item_types"] == {"future_widget": 3, "other_x": 1}


def test_codex_known_tool_items_still_fail_closed_when_unfinished(tmp_path):
    started = {"id": "item_c", "type": "command_execution", "command": "ls"}
    _make_fire(tmp_path, "codex", _codex_with_items({"type": "item.started", "item": started}))
    assert "completion is unverified" in read_headless_evidence(tmp_path, "run").rows[0]["reason"]


@pytest.mark.parametrize("status,failed", [("completed", 0), ("failed", 1), ("skipped", 1)])
def test_vibe_installed_projection_shape(tmp_path, status, failed):
    event = _vibe_call(status)
    _make_fire(tmp_path, "mistral", [
        event, event, {"type": "message", "role": "assistant", "generationStatus": "completed",
                      "content": [{"type": "text", "text": "Report"}]},
    ])
    row = _read(tmp_path)
    assert row["rag_calls"] == 1
    assert row["rag_failed"] == failed
    assert len(row["rag_evidence"]) == 1 - failed
    assert row["final_text"] == "Report"


@pytest.mark.parametrize(
    "backend,events,complete,reason",
    [
        ("codex", [_codex_call("item_1")[0], {"type": "turn.completed"}], True, "completion is unverified"),
        ("mistral", [_vibe_call(name="mcp_another.project_symbol")], True, "attribution is unverified"),
        ("mistral", [_vibe_call()], False, "worker completion is unverified"),
        ("mistral", [_vibe_call(), _vibe_call("failed")], True, "conflicting headless tool"),
    ],
)
def test_incomplete_or_unattributable_evidence_stays_unknown(tmp_path, backend, events, complete, reason):
    _make_fire(tmp_path, backend, events, complete=complete)
    row = _read(tmp_path)
    assert row["rag_calls"] is None
    assert not row["tool_evidence_complete"]
    assert reason in row["reason"]


def _claude_call(call_id, name="mcp__project-rag__project_symbol", *, error=False, result=True, command=None):
    arguments = {"command": command} if command else {"name": "subject"}
    events = [{"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": call_id, "name": name, "input": arguments}]}}]
    if result:
        events.append({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call_id, "is_error": error,
             "content": [{"type": "text", "text": "connection refused" if error else "ok"}]}]}})
    return events


_CLAUDE_RESULT = {"type": "result", "subtype": "success", "is_error": False, "result": "Report"}


def test_claude_stream_transcript_counts_example_retrieval_repo_calls(tmp_path):
    events = [{"type": "system", "subtype": "init"}, *_claude_call("t1"),
              *_claude_call("t2", error=True), *_claude_call("t3", "Read"),
              *_claude_call("t4", "Bash", command="grep -rn foo src"), _CLAUDE_RESULT]
    _make_fire(tmp_path, "claude", events)
    row = _read(tmp_path)
    assert row["tool_calls"] == 4
    assert row["rag_calls"] == row["structural_calls"] == 2
    assert row["rag_failed"] == 1 and row["grep_calls"] == 1
    assert row["rag_evidence"] == ({"tool": "project_symbol", "arguments": {"name": "subject"}},)
    assert row["tool_evidence_complete"] and row["final_text"] == "Report"


def test_claude_event_list_document_is_read_like_a_stream(tmp_path):
    _make_fire(tmp_path, "claude", [[*_claude_call("t1"), _CLAUDE_RESULT]])
    row = _read(tmp_path)
    assert row["rag_calls"] == 1


@pytest.mark.parametrize(
    "events,reason",
    [
        ([_CLAUDE_RESULT], "no assistant tool records"),
        ([*_claude_call("t1", result=False), _CLAUDE_RESULT], "completion is unverified"),
        (_claude_call("t1"), "completion is unverified"),
    ],
)
def test_claude_transcript_without_tool_records_stays_unknown_never_zero(tmp_path, events, reason):
    _make_fire(tmp_path, "claude", events)
    row = _read(tmp_path)
    assert row["rag_calls"] is None and reason in row["reason"]


def test_a_native_driver_fire_record_is_unreadable_with_a_reason_naming_the_missing_artifact_dir(tmp_path):
    registry = tmp_path / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    registry.mkdir(parents=True)
    (registry / f"{_FIRE}.json").write_text(json.dumps({"run_id": "run", "claude_bin": "claude"}), encoding="utf-8")
    evidence = read_headless_evidence(tmp_path, "run", expected_fire=_FIRE)
    assert not evidence.rows and "names no headless artifact_dir" in evidence.reason


@pytest.mark.parametrize("kind", ["oversized", "changed"])
@pytest.mark.parametrize("oversized_first", [True, False])
def test_an_unrelated_oversized_record_never_blocks_a_matching_in_cap_one(tmp_path, monkeypatch, oversized_first, kind):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    registry = tmp_path / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    big = registry / f"{'d' * 32}.json"
    if kind == "changed":
        big.write_text("{changed", encoding="utf-8")
    else:
        big.write_text(json.dumps({"run_id": "other", "pad": "x" * (headless_transcript._RECORD_BYTES + 1)}),
                       encoding="utf-8")
        assert big.stat().st_size > headless_transcript._RECORD_BYTES
    names = [big.name, f"{_FIRE}.json"]
    real_scandir = os.scandir

    class _Ordered:
        def __init__(self, path):
            self._scan = real_scandir(path)

        def __enter__(self):
            self._entries = {e.name: e for e in self._scan.__enter__()}
            first = [n for n in (names if oversized_first else names[::-1]) if n in self._entries]
            ordered = first + [n for n in self._entries if n not in first]
            return iter([self._entries[n] for n in ordered])

        def __exit__(self, *exc):
            return self._scan.__exit__(*exc)

    def _scandir(path="."):
        # trap: on POSIX, tmp_path teardown (shutil._rmtree_safe_fd) calls os.scandir with an int fd.
        if not isinstance(path, int) and os.fspath(path) == os.fspath(registry):
            return _Ordered(path)
        return real_scandir(path)

    monkeypatch.setattr(headless_transcript.os, "scandir", _scandir)
    seen = _opened(monkeypatch)
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.reason is None and evidence.fire_id == _FIRE
    assert big.name not in seen
    missing = read_headless_evidence(tmp_path, "nobody")
    assert missing.reason.startswith("no matching headless fire") and "1 registry record" in missing.reason


def _registry(root):
    return root / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"


def _opened(monkeypatch):
    seen = []
    real = headless_transcript._ReadBudget.read

    def spy(self, path, limit):
        seen.append(path.name)
        return real(self, path, limit)

    monkeypatch.setattr(headless_transcript._ReadBudget, "read", spy)
    return seen


@pytest.mark.parametrize("big_first", [True, False])
def test_a_stage_hinted_target_binds_and_unrelated_records_are_never_opened(tmp_path, monkeypatch, big_first):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    stage = tmp_path / "state" / "warp" / "run"
    stage.mkdir(parents=True)
    (stage / "run-stage.json").write_text(json.dumps({"fire_id": _FIRE}), encoding="utf-8")
    registry = _registry(tmp_path)
    (registry / f"{'d' * 32}.json").write_text(json.dumps({"run_id": "other", "pad": "x" * (headless_transcript._RECORD_BYTES + 1)}), encoding="utf-8")
    (registry / f"{'c' * 32}.json").write_text("{changed", encoding="utf-8")
    seen = _opened(monkeypatch)
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.reason is None and evidence.fire_id == _FIRE
    assert f"{'d' * 32}.json" not in seen and f"{'c' * 32}.json" not in seen


def test_an_unavailable_hinted_target_is_typed_unavailable(tmp_path):
    registry = _registry(tmp_path)
    registry.mkdir(parents=True)
    stage = tmp_path / "state" / "warp" / "run"
    stage.mkdir(parents=True)
    (stage / "run-stage.json").write_text(json.dumps({"fire_id": _FIRE}), encoding="utf-8")
    (registry / f"{'c' * 32}.json").write_text("{changed", encoding="utf-8")
    assert read_headless_evidence(tmp_path, "run").reason.startswith("no matching headless fire")


def test_two_unhinted_records_naming_one_run_are_ambiguous(tmp_path):
    registry = _registry(tmp_path)
    registry.mkdir(parents=True)
    for ch in "ab":
        (registry / f"{ch * 32}.json").write_text(json.dumps({"run_id": "run"}), encoding="utf-8")
        _owner_entry(tmp_path, ch * 32, "run")
    assert read_headless_evidence(tmp_path, "run").reason == "multiple matching headless fires"


def test_an_indexed_candidate_binds_without_opening_unindexed_same_run_records(tmp_path, monkeypatch):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    registry = _registry(tmp_path)
    for ch in "ab":
        (registry / f"{ch * 32}.json").write_text(json.dumps({"run_id": "run"}), encoding="utf-8")
    seen = _opened(monkeypatch)
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.reason is None and evidence.fire_id == _FIRE and evidence.binding == "unique_record"
    assert f"{'a' * 32}.json" not in seen and f"{'b' * 32}.json" not in seen


def test_an_unreadable_indexed_candidate_beside_a_readable_unindexed_record_is_unproven_not_selected(tmp_path):
    registry = _registry(tmp_path)
    registry.mkdir(parents=True)
    _same_run_unreadable(tmp_path, "e" * 32, "changed")
    (registry / f"{'a' * 32}.json").write_text(json.dumps({"run_id": "run"}), encoding="utf-8")
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.fire_id is None and evidence.reason.startswith("headless fire ownership unproven")


def _stat_with(st, **over):
    fields = dict(mode=st.st_mode, ino=st.st_ino, dev=st.st_dev, nlink=st.st_nlink, uid=st.st_uid, gid=st.st_gid,
                  size=st.st_size, mtime=st.st_mtime_ns, ctime=st.st_ctime_ns)
    fields.update(over)
    return os.stat_result((fields["mode"], fields["ino"], fields["dev"], fields["nlink"], fields["uid"],
                           fields["gid"], fields["size"], int(st.st_atime), int(fields["mtime"] // 10**9),
                           int(fields["ctime"] // 10**9), st.st_atime_ns, fields["mtime"], fields["ctime"]))


def test_an_immutable_file_whose_fd_ctime_differs_from_its_path_ctime_is_accepted(tmp_path, monkeypatch):
    path = tmp_path / "f.json"
    path.write_text("{}", encoding="utf-8")
    real = os.fstat
    monkeypatch.setattr(headless_transcript.os, "fstat",
                        lambda fd: _stat_with(real(fd), ctime=real(fd).st_ctime_ns + 7))
    assert headless_transcript._ReadBudget(1024).read(path.resolve(), 1024) == b"{}"


def _fstat_changing_on(monkeypatch, reads):
    """Patch os.fstat so the closing fstat of each read number in `reads` (1-based) shows a changed mtime."""
    real = os.fstat
    seq = []

    def fstat(fd):
        st = real(fd)
        seq.append(1)
        closing = len(seq) % 2 == 0
        return _stat_with(st, mtime=st.st_mtime_ns + 1) if closing and (len(seq) // 2) in reads else st

    monkeypatch.setattr(headless_transcript.os, "fstat", fstat)
    return seq


def test_a_second_mtime_change_during_the_read_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "f.json"
    path.write_text("{}", encoding="utf-8")
    seq = _fstat_changing_on(monkeypatch, {1, 2})
    budget = headless_transcript._ReadBudget(1024)
    with pytest.raises(headless_transcript._Unreadable, match="changed during the read"):
        budget.read(path.resolve(), 1024)
    assert len(seq) == 4 and budget.remaining == 1024


def test_one_mtime_change_during_the_read_is_re_read_once_and_charged_once(tmp_path, monkeypatch):
    path = tmp_path / "f.json"
    path.write_text("{}", encoding="utf-8")
    seq = _fstat_changing_on(monkeypatch, {1})
    budget = headless_transcript._ReadBudget(1024)
    assert budget.read(path.resolve(), 1024) == b"{}"
    assert len(seq) == 4 and budget.remaining == 1022


def _owner_entry(root, fire_id, run_id):
    lane = _registry(root) / "owners" / "session-1" / "_legacy"
    lane.mkdir(parents=True, exist_ok=True)
    (lane / fire_id).write_text(json.dumps({"fire_id": fire_id, "run_id": run_id}), encoding="utf-8")


def _same_run_unreadable(root, fire_id, kind):
    body = "{changed" if kind == "changed" else json.dumps(
        {"run_id": "run", "pad": "x" * (headless_transcript._RECORD_BYTES + 1)})
    (_registry(root) / f"{fire_id}.json").write_text(body, encoding="utf-8")
    _owner_entry(root, fire_id, "run")


@pytest.mark.parametrize("kind", ["oversized", "changed"])
def test_one_readable_match_beside_an_unreadable_same_run_record_is_unproven_never_selected(tmp_path, kind):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    _same_run_unreadable(tmp_path, "e" * 32, kind)
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.fire_id is None and not evidence.rows
    assert evidence.reason.startswith("headless fire ownership unproven")
    assert "multiple" not in evidence.reason


def test_two_readable_matches_stay_ambiguous_even_beside_an_unreadable_same_run_record(tmp_path):
    registry = _registry(tmp_path)
    registry.mkdir(parents=True)
    for ch in "ab":
        (registry / f"{ch * 32}.json").write_text(json.dumps({"run_id": "run"}), encoding="utf-8")
        _owner_entry(tmp_path, ch * 32, "run")
    _same_run_unreadable(tmp_path, "e" * 32, "changed")
    assert read_headless_evidence(tmp_path, "run").reason == "multiple matching headless fires"


def test_only_an_unreadable_same_run_record_is_unavailable_and_names_it(tmp_path):
    _registry(tmp_path).mkdir(parents=True)
    _same_run_unreadable(tmp_path, "e" * 32, "oversized")
    reason = read_headless_evidence(tmp_path, "run").reason
    assert reason.startswith("no matching headless fire") and "1 same-run registry record(s)" in reason


@pytest.mark.parametrize("kind", ["oversized", "changed"])
def test_an_unreadable_record_the_owner_index_gives_to_another_run_is_never_opened(tmp_path, monkeypatch, kind):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    body = "{changed" if kind == "changed" else json.dumps({"pad": "x" * (headless_transcript._RECORD_BYTES + 1)})
    (_registry(tmp_path) / f"{'e' * 32}.json").write_text(body, encoding="utf-8")
    _owner_entry(tmp_path, "e" * 32, "other-run")
    seen = _opened(monkeypatch)
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.reason is None and evidence.fire_id == _FIRE and evidence.binding == "unique_record"
    assert f"{'e' * 32}.json" not in seen


def test_a_stage_binding_is_authoritative_over_a_second_readable_same_run_record_and_is_recorded(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    stage = tmp_path / "state" / "warp" / "run"
    stage.mkdir(parents=True)
    (stage / "run-stage.json").write_text(json.dumps({"fire_id": _FIRE}), encoding="utf-8")
    (_registry(tmp_path) / f"{'f' * 32}.json").write_text(json.dumps({"run_id": "run"}), encoding="utf-8")
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.reason is None and evidence.fire_id == _FIRE and evidence.binding == "stage_binding"


def test_without_a_stage_binding_the_same_two_readable_records_are_ambiguous(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    (_registry(tmp_path) / f"{'f' * 32}.json").write_text(json.dumps({"run_id": "run"}), encoding="utf-8")
    _owner_entry(tmp_path, "f" * 32, "run")
    assert read_headless_evidence(tmp_path, "run").reason == "multiple matching headless fires"


def test_a_stage_bound_fire_that_cannot_be_read_never_falls_back_to_another_record(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    stage = tmp_path / "state" / "warp" / "run"
    stage.mkdir(parents=True)
    (stage / "run-stage.json").write_text(json.dumps({"fire_id": "9" * 32}), encoding="utf-8")
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.fire_id is None and evidence.reason.startswith("no matching headless fire")


def test_an_explicit_fire_is_recorded_as_explicit_and_ignores_a_second_same_run_record(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    (_registry(tmp_path) / f"{'f' * 32}.json").write_text(json.dumps({"run_id": "run"}), encoding="utf-8")
    evidence = read_headless_evidence(tmp_path, "run", expected_fire=_FIRE)
    assert evidence.reason is None and evidence.fire_id == _FIRE and evidence.binding == "explicit"


def _stage_pointer(root, fire_id, **stage):
    directory = root / "state" / "warp" / "run"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run-stage.json").write_text(json.dumps({"fire_id": fire_id, **stage}), encoding="utf-8")


def _born(root, stamp):
    path = _registry(root) / f"{_FIRE}.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "started_at": stamp}), encoding="utf-8")


def test_a_stale_stage_pointer_naming_a_readable_older_fire_does_not_bind_as_current(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    _born(tmp_path, 1000.0)
    _stage_pointer(tmp_path, _FIRE, wall_started_at=2000.0)
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.fire_id is None and not evidence.rows
    assert "predates this run generation" in evidence.reason


def test_a_stage_pointer_to_a_fire_born_in_the_current_generation_still_binds(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    _born(tmp_path, 3000.0)
    _stage_pointer(tmp_path, _FIRE, wall_started_at=2000.0)
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.reason is None and evidence.fire_id == _FIRE and evidence.binding == "stage_binding"


def test_an_owner_hint_naming_a_different_run_never_binds_for_this_run(tmp_path):
    registry = _registry(tmp_path)
    registry.mkdir(parents=True)
    (registry / f"{'a' * 32}.json").write_text(json.dumps({"run_id": "run"}), encoding="utf-8")
    _owner_entry(tmp_path, "a" * 32, "other-run")
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.fire_id is None and evidence.reason.startswith("no matching headless fire")


def test_a_stage_hint_whose_record_names_another_run_is_not_a_binding_and_the_scan_finds_the_unique_owner(tmp_path):
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, {"type": "turn.completed"}])
    stage = tmp_path / "state" / "warp" / "run"
    stage.mkdir(parents=True)
    (stage / "run-stage.json").write_text(json.dumps({"fire_id": "f" * 32}), encoding="utf-8")
    (_registry(tmp_path) / f"{'f' * 32}.json").write_text(json.dumps({"run_id": "other"}), encoding="utf-8")
    evidence = read_headless_evidence(tmp_path, "run")
    assert evidence.reason is None and evidence.fire_id == _FIRE and evidence.binding == "unique_record"


def _codex_line(call_id, tool="project_symbol", status="completed", **extra):
    item = {"type": "mcp_tool_call", "server": "project-rag", "id": call_id, "tool": tool,
            "status": status, "result": {}, **extra}
    return json.dumps({"type": "item.completed", "item": item})


def test_codex_partial_counts_only_completed_error_free_rag_calls_and_skips_a_torn_tail():
    raw = "\n".join([
        _codex_line("a", "project_symbol"),
        _codex_line("a", "project_symbol"),
        _codex_line("b", "project_engine_search"),
        _codex_line("c", status="failed"),
        _codex_line("d", result={"isError": True}),
        _codex_line("e", error="boom"),
        '{"type": "item.completed", "item": {"type": "mcp_to',
    ]).encode()
    partial = headless_transcript._codex_partial(raw)
    assert partial["rag_calls"] == 2 and partial["ue_calls"] == 1 and partial["structural_calls"] == 1
    assert partial["partial"] is True and partial["rag_failed"] == 0


def test_codex_partial_is_none_when_no_call_completed():
    assert headless_transcript._codex_partial(_codex_line("c", status="failed").encode()) is None
    assert headless_transcript._codex_partial(b"") is None


def test_journal_events_drops_a_trailing_line_without_newline():
    assert headless_transcript._journal_events(b'{"a": 1}\n{"b": 2}\n{"c"') == [{"a": 1}, {"b": 2}]
    assert headless_transcript._journal_events(b'{"a": 1}') == []
    assert headless_transcript._journal_events(b'{"a": 1}\n{"b": 2}\n') == [{"a": 1}, {"b": 2}]


_SPLIT_CALLS = [
    ("this-repo", "symbol", {"name": "X"}),
    ("reference-library", "search", {"query": "q", "source": "unreal"}),
    ("reference-library", "outline", {"path": "a.h", "source": "openusd"}),
    ("index-builder", "job", {}),
    ("this-repo", "project_engine_examples", {"class_name": "AActor"}),
]


def _counts(row):
    return row["rag_calls"], row["structural_calls"], row["ue_calls"]


def test_codex_counts_split_server_calls(tmp_path):
    calls = [event for i, call in enumerate(_SPLIT_CALLS) for event in _codex_split_call(f"item_{i}", *call)]
    other = _codex_split_call("item_9", "github", "search", {"source": "unreal"})
    _make_fire(tmp_path, "codex", [{"type": "turn.started"}, *calls, *other, {"type": "turn.completed"}])
    row = _read(tmp_path)
    assert _counts(row) == (5, 2, 2)
    assert [e["tool"] for e in row["rag_evidence"]] == ["symbol", "search", "outline", "job", "project_engine_examples"]
    raw = "".join(json.dumps(event) + "\n" for event in [*calls, *other]).encode()
    assert _counts(headless_transcript._codex_partial(raw)) == (5, 2, 2)


def test_claude_counts_split_server_calls_in_either_spelling(tmp_path):
    events = [*_claude_call("t1", "mcp__this-repo__symbol"), *_claude_call("t2", "mcp__reference_library__search"),
              *_claude_call("t3", "mcp__github__search"), _CLAUDE_RESULT]
    _make_fire(tmp_path, "claude", events)
    row = _read(tmp_path)
    assert _counts(row) == (2, 1, 1)
    assert [e["tool"] for e in row["rag_evidence"]] == ["symbol", "search"]


def test_vibe_counts_split_server_calls(tmp_path):
    first, second = _vibe_call(name="mcp_this_repo.relations"), _vibe_call(name="mcp_another.search")
    second["toolCallId"] = "call-2"
    _make_fire(tmp_path, "mistral", [first, second])
    row = _read(tmp_path)
    assert _counts(row) == (1, 1, 0) and row["tool_calls"] == 2


def test_codex_rollout_counts_split_server_calls(tmp_path):
    sid = "0199aaaa-0000-7000-8000-000000000001"
    code = "await tools.mcp__this_repo__symbol({}); await tools.mcp__project_rag__project_symbol({}); tools.mcp__github__search({})"
    path = tmp_path / f"rollout-x-{sid}.jsonl"
    _stream(path, [
        {"type": "session_meta", "payload": {"id": sid}},
        {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c1", "input": code}},
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": "ok"}},
        {"type": "response_item", "payload": {"type": "function_call", "call_id": "c2", "name": "mcp__index_builder__build"}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c2", "output": "ok"}},
    ])
    row, reason = headless_transcript.read_codex_rollout(path, sid)
    assert reason is None
    assert (row["rag_calls"], row["structural_calls"]) == (3, 2)
