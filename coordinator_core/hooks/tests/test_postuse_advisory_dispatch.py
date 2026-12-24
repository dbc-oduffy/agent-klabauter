
from __future__ import annotations

import asyncio
import os
import re
import shlex
import sys
import tempfile
import unittest.mock as mock
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from coordinator_core.hooks import postuse_advisory_dispatch as pad  # noqa: E402
from coordinator_core.group_em import nomination as group_em_nomination  # noqa: E402
from coordinator_core.temp_layout import managed_tempdir  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(
        group_em_nomination, "entry_status", lambda *a, **k: {"status": "verified"}
    )
    # `claim` refuses a session with no registry row or transcript; these tests claim synthetic ids.
    monkeypatch.setattr(group_em_nomination, "_session_is_real", lambda sid: True)
    yield


@pytest.fixture
def _group_em_repo(tmp_path, monkeypatch):
    repo_root = str(tmp_path / "repo")
    os.makedirs(repo_root, exist_ok=True)
    nomination_dir = tmp_path / "group-em-records"
    nomination_dir.mkdir()
    group_em_nomination.claim(
        repo_root, SESSION, directory=nomination_dir, prompt_id="p-1"
    )
    monkeypatch.setattr(
        "coordinator_core.git.repo_root.show_toplevel", lambda: repo_root
    )
    _original_read_record = group_em_nomination.read_record
    monkeypatch.setattr(
        group_em_nomination,
        "read_record",
        lambda root, directory=None: _original_read_record(root, directory=nomination_dir),
    )
    return repo_root


@pytest.fixture
def _installed_group_em_watch_launcher(tmp_path, monkeypatch):
    """Provision a settings-home `bin/group-em-watch` for the module under test.

    `_check_group_em_watch_arm_sync` names the watcher by its ABSOLUTE
    installed launcher path and stays SILENT when that launcher is not on
    disk (see the module-level comment above the function under test: no such
    launcher has actually been generated anywhere in this repo yet), so
    without this fixture every emission test would assert against "" for
    that reason alone rather than the one under test.
    `test_stays_silent_when_no_launcher_is_installed` opts back out.
    """
    bin_dir = tmp_path / "settings-home" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "group-em-watch").write_text("stub launcher", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    yield str(bin_dir / "group-em-watch")


SESSION = "test-session-group-em-watch"


def _write_transcript(tmp_path, *lines, name="transcript.jsonl"):
    transcript = tmp_path / name
    transcript.write_text("".join(lines), encoding="utf-8")
    return str(transcript)


def test_silent_without_session_id(tmp_path):
    transcript_path = _write_transcript(tmp_path, "irrelevant content\n")
    assert pad._check_group_em_watch_arm_sync("", transcript_path) == ""


def test_silent_when_no_git_root(tmp_path, monkeypatch, _installed_group_em_watch_launcher):
    monkeypatch.setattr("coordinator_core.git.repo_root.show_toplevel", lambda: "")
    transcript_path = _write_transcript(tmp_path, "irrelevant content\n")
    assert pad._check_group_em_watch_arm_sync(SESSION, transcript_path) == ""


def test_silent_when_git_seam_raises(tmp_path, monkeypatch, _installed_group_em_watch_launcher):
    def _boom():
        raise RuntimeError("git absent")

    monkeypatch.setattr("coordinator_core.git.repo_root.show_toplevel", _boom)
    transcript_path = _write_transcript(tmp_path, "irrelevant content\n")
    assert pad._check_group_em_watch_arm_sync(SESSION, transcript_path) == ""


def test_silent_when_no_nomination_record(tmp_path, monkeypatch, _installed_group_em_watch_launcher):
    repo_root = str(tmp_path / "repo")
    os.makedirs(repo_root, exist_ok=True)
    monkeypatch.setattr(
        "coordinator_core.git.repo_root.show_toplevel", lambda: repo_root
    )
    transcript_path = _write_transcript(tmp_path, "irrelevant content\n")
    assert pad._check_group_em_watch_arm_sync(SESSION, transcript_path) == ""


def test_silent_when_group_em_held_by_another_session(tmp_path, monkeypatch, _installed_group_em_watch_launcher):
    repo_root = str(tmp_path / "repo")
    os.makedirs(repo_root, exist_ok=True)
    nomination_dir = tmp_path / "group-em-records"
    nomination_dir.mkdir()
    group_em_nomination.claim(
        repo_root, "someone-else-session", directory=nomination_dir, prompt_id="p-1"
    )
    monkeypatch.setattr(
        "coordinator_core.git.repo_root.show_toplevel", lambda: repo_root
    )
    _original_read_record = group_em_nomination.read_record
    monkeypatch.setattr(
        group_em_nomination,
        "read_record",
        lambda root, directory=None: _original_read_record(root, directory=nomination_dir),
    )
    transcript_path = _write_transcript(tmp_path, "irrelevant content\n")
    assert pad._check_group_em_watch_arm_sync(SESSION, transcript_path) == ""


def test_fires_when_group_em_never_armed_and_launcher_installed(
    tmp_path, _group_em_repo, _installed_group_em_watch_launcher
):
    transcript_path = _write_transcript(tmp_path, "some ordinary transcript content\n")

    result = pad._check_group_em_watch_arm_sync(SESSION, transcript_path)

    assert result != ""
    assert "GROUP EM WATCH" in result


def test_silent_when_armed_marker_already_present(
    tmp_path, _group_em_repo, _installed_group_em_watch_launcher
):
    transcript_path = _write_transcript(
        tmp_path, "ARMED peer_count=3 agent-klabauter peers, snapshot=1.2ms, interval=5.0s\n"
    )

    result = pad._check_group_em_watch_arm_sync(SESSION, transcript_path)

    assert result == ""


def test_returns_empty_not_raises_on_unreadable_transcript(
    tmp_path, _group_em_repo, _installed_group_em_watch_launcher
):
    missing_path = os.path.join(tempfile.gettempdir(), "does-not-exist-group-em-watch.jsonl")
    assert not os.path.isfile(missing_path)

    result = pad._check_group_em_watch_arm_sync(SESSION, missing_path)

    assert result == ""


def test_silent_without_transcript_path(tmp_path, _group_em_repo, _installed_group_em_watch_launcher):
    assert pad._check_group_em_watch_arm_sync(SESSION, "") == ""


def test_advisory_names_background_bash_until_event_never_monitor(
    tmp_path, _group_em_repo, _installed_group_em_watch_launcher
):
    transcript_path = _write_transcript(tmp_path, "no armed marker here\n")

    result = pad._check_group_em_watch_arm_sync(SESSION, transcript_path)

    assert result != ""
    assert "run_in_background=true" in result
    assert "--until-event --tick-interval-seconds 30" in result
    assert "relaunch on each exit" in result
    assert "Never wrap it in a Monitor" in result
    for stale in ("Monitor(command", "persistent=true", "never needs re-arming"):
        assert stale not in result


def test_fires_once_per_session_via_sentinel(
    tmp_path, _group_em_repo, _installed_group_em_watch_launcher
):
    transcript_path = _write_transcript(tmp_path, "no armed marker here\n")

    first = pad._check_group_em_watch_arm_sync(SESSION, transcript_path)
    assert first != ""

    second = pad._check_group_em_watch_arm_sync(SESSION, transcript_path)
    assert second == ""

    sentinel = pad._group_em_watch_arm_sentinel_path(str(managed_tempdir()), SESSION)
    assert os.path.isfile(sentinel)


def test_never_touches_the_shared_advisory_hook_state_file(
    tmp_path, _group_em_repo, _installed_group_em_watch_launcher
):
    transcript_path = _write_transcript(tmp_path, "no armed marker here\n")
    shared_state_path = pad._advisory_state_path(str(managed_tempdir()), SESSION)
    assert not os.path.isfile(shared_state_path)

    result = pad._check_group_em_watch_arm_sync(SESSION, transcript_path)

    assert result != ""
    assert not os.path.isfile(shared_state_path)


def test_stays_silent_when_no_launcher_is_installed(tmp_path, _group_em_repo, monkeypatch):
    empty_home = tmp_path / "empty-settings-home"
    (empty_home / "bin").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(empty_home))

    transcript_path = _write_transcript(tmp_path, "no armed marker here\n")
    assert pad._check_group_em_watch_arm_sync(SESSION, transcript_path) == ""


def test_sentinel_is_not_written_when_the_launcher_is_missing(
    tmp_path, _group_em_repo, monkeypatch
):
    empty_home = tmp_path / "empty-settings-home-2"
    (empty_home / "bin").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(empty_home))

    transcript_path = _write_transcript(tmp_path, "no armed marker here\n")
    pad._check_group_em_watch_arm_sync(SESSION, transcript_path)

    sentinel = pad._group_em_watch_arm_sentinel_path(str(managed_tempdir()), SESSION)
    assert not os.path.isfile(sentinel)


def test_the_launcher_probe_resolves_nothing_from_an_empty_settings_home(tmp_path, monkeypatch):
    """The probe answers the disk, and stays None when the launcher is absent.

    This test used to assert the same thing about the REAL settings home, on
    the reasoning that no `group-em-watch` launcher had been generated
    anywhere yet. That premise expired: `coordinator/bin/group-em-watch.py`
    landed 2026-09-01 (117dbd53c2) and `install.substrate` enumerates
    `coordinator/bin/*.py` into the settings home under its stem, so the
    launcher this leg names now exists and installs like any other. Pinning
    the machine's install state made this test assert that a shipped artifact
    can never arrive -- it would have started failing on the next install with
    nothing wrong. What is worth pinning is the FAIL-OPEN rule itself: a leg
    that cannot find the launcher composes no command at all, because a
    command naming an entrypoint that will not run is worse than silence.
    """
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "empty-home"))
    assert pad._group_em_watch_launcher() is None


def _emitted_command(advisory):
    return re.search(r'command="(.*?)", run_in_background=true', advisory).group(1)


def test_emitted_args_carry_no_posix_only_quoting(
    tmp_path, _group_em_repo, _installed_group_em_watch_launcher
):
    transcript_path = _write_transcript(tmp_path, "no armed marker here\n")
    result = pad._check_group_em_watch_arm_sync(SESSION, transcript_path)
    command = _emitted_command(result)
    assert "'" not in command, command
    assert "\\" not in command, command


def test_command_names_the_installed_launcher_not_a_bare_dash_m(
    tmp_path, _group_em_repo, _installed_group_em_watch_launcher
):
    transcript_path = _write_transcript(tmp_path, "no armed marker here\n")
    result = pad._check_group_em_watch_arm_sync(SESSION, transcript_path)
    command = _emitted_command(result)
    argv = shlex.split(command)

    assert "python3" not in command
    assert "-m" not in argv
    assert argv[0] == _installed_group_em_watch_launcher.replace("\\", "/")
    assert os.path.isabs(argv[0])


def test_unformattable_repo_root_emits_nothing_rather_than_a_wrong_command(
    tmp_path, monkeypatch, _installed_group_em_watch_launcher
):
    repo_root = str(tmp_path / "we$rd repo")
    os.makedirs(repo_root, exist_ok=True)
    nomination_dir = tmp_path / "group-em-records"
    nomination_dir.mkdir()
    group_em_nomination.claim(
        repo_root, SESSION, directory=nomination_dir, prompt_id="p-1"
    )
    monkeypatch.setattr(
        "coordinator_core.git.repo_root.show_toplevel", lambda: repo_root
    )
    _original_read_record = group_em_nomination.read_record
    monkeypatch.setattr(
        group_em_nomination,
        "read_record",
        lambda root, directory=None: _original_read_record(root, directory=nomination_dir),
    )
    transcript_path = _write_transcript(tmp_path, "no armed marker here\n")

    assert pad._check_group_em_watch_arm_sync(SESSION, transcript_path) == ""


def test_sentinel_is_not_written_when_composition_never_completes(
    tmp_path, _group_em_repo, _installed_group_em_watch_launcher, monkeypatch
):
    transcript_path = _write_transcript(tmp_path, "no armed marker here\n")

    def _boom(_v):
        raise RuntimeError("composition failed")

    monkeypatch.setattr(pad, "_portable_arg", _boom)
    with pytest.raises(RuntimeError):
        pad._check_group_em_watch_arm_sync(SESSION, transcript_path)

    sentinel = pad._group_em_watch_arm_sentinel_path(str(managed_tempdir()), SESSION)
    assert not os.path.isfile(sentinel)


def test_handler_five_way_merge_all_legs_fire_in_fixed_order(tmp_path):
    with mock.patch.object(pad, "_check_context_pressure_sync", return_value="cp text"):
        with mock.patch.object(pad, "_check_runtime_tripwire_sync", return_value="rt text"):
            with mock.patch.object(
                pad, "_check_first_agent_dispatch_sync", return_value="agent text"
            ):
                with mock.patch.object(
                    pad.nudge_unauthorized_handoff,
                    "advisory_text",
                    mock.AsyncMock(return_value="[nudge] text"),
                ):
                    with mock.patch.object(
                        pad,
                        "_check_group_em_watch_arm_sync",
                        return_value="ge text",
                    ):
                        # The silent Workflow-run capture leg is folded into the same
                        # gather but must never contribute to the merged text — left
                        # un-mocked here (the handler never schedules it for a non-Workflow
                        # tool_name, and its own early-exit returns None) so this test also proves it stays
                        # silent by construction, not merely by omission.
                        result = asyncio.run(
                            pad._handler(
                                {"session_id": SESSION, "tool_name": "Agent"}
                            )
                        )

    context = result["hookSpecificOutput"]["additionalContext"]
    assert "cp text" in context
    assert "rt text" in context
    assert "agent text" in context
    assert "[nudge] text" in context
    assert "ge text" in context

    assert (
        context.index("cp text")
        < context.index("rt text")
        < context.index("agent text")
        < context.index("[nudge] text")
        < context.index("ge text")
    )


def test_handler_other_five_legs_fire_unaffected_when_group_em_leg_silent(tmp_path):
    with mock.patch.object(pad, "_check_context_pressure_sync", return_value="cp text"):
        with mock.patch.object(pad, "_check_runtime_tripwire_sync", return_value="rt text"):
            with mock.patch.object(
                pad, "_check_first_agent_dispatch_sync", return_value=""
            ):
                with mock.patch.object(
                    pad, "_check_group_em_watch_arm_sync", return_value=""
                ):
                    result = asyncio.run(
                        pad._handler({"session_id": SESSION, "tool_name": "Bash"})
                    )

    context = result["hookSpecificOutput"]["additionalContext"]
    assert "cp text" in context
    assert "rt text" in context
    assert "GROUP EM WATCH" not in context


def test_handler_group_em_watch_alone_still_post_advisory(tmp_path):
    with mock.patch.object(pad, "_check_context_pressure_sync", return_value=""):
        with mock.patch.object(pad, "_check_runtime_tripwire_sync", return_value=""):
            with mock.patch.object(
                pad, "_check_first_agent_dispatch_sync", return_value=""
            ):
                with mock.patch.object(
                    pad,
                    "_check_group_em_watch_arm_sync",
                    return_value="GROUP EM WATCH: arm it",
                ):
                    result = asyncio.run(
                        pad._handler({"session_id": SESSION, "tool_name": "Bash"})
                    )

    hso = result["hookSpecificOutput"]
    assert hso["hookEventName"] == "PostToolUse"
    assert "GROUP EM WATCH" in hso["additionalContext"]


class _ExplodingOnUnexpectedKey(dict):
    _ALLOWED = {
        "session_id",
        "transcript_path",
        "agent_id",
        "tool_name",
        "file_path",
        "content",
        "command",
        "cwd",
        "tool_input",
    }

    def get(self, key, default=None):
        if key not in self._ALLOWED:
            raise AssertionError(f"unexpected params field read: {key!r}")
        return super().get(key, default)

    def __getitem__(self, key):
        if key not in self._ALLOWED:
            raise AssertionError(f"unexpected params field read: {key!r}")
        return super().__getitem__(key)


def test_handler_reads_no_params_field_beyond_the_seven_mapped_fields(
    tmp_path, _group_em_repo, _installed_group_em_watch_launcher
):
    transcript_path = _write_transcript(tmp_path, "no armed marker here\n")
    params = _ExplodingOnUnexpectedKey(
        {
            "session_id": SESSION,
            "transcript_path": transcript_path,
            "agent_id": "",
            "tool_name": "Bash",
            "file_path": "",
            "content": "",
            "command": "",
        }
    )

    result = asyncio.run(pad._handler(params))

    context = result["hookSpecificOutput"]["additionalContext"]
    assert "GROUP EM WATCH" in context


def test_handler_schedules_no_thread_for_tool_name_gated_legs_that_cannot_fire():
    spawned = []

    async def _record(fn, *args, **kwargs):
        spawned.append(fn.__name__)
        return ""

    with mock.patch("asyncio.to_thread", _record):
        asyncio.run(pad._handler({"session_id": SESSION, "tool_name": "Read"}))
    assert spawned == [
        "_check_context_pressure_sync",
        "_check_runtime_tripwire_sync",
        "_check_group_em_watch_arm_sync",
    ]

    for tool_name, extra, leg in (
        ("Agent", {}, "_check_first_agent_dispatch_sync"),
        ("Workflow", {"transcript_path": "t.jsonl"}, "_capture_workflow_run_record_sync"),
        ("Read", {"transcript_path": "t.jsonl"}, "_check_workflow_stall_sync"),
        ("Bash", {"command": "git commit -m x"}, "_release_claims_on_bash_commit_sync"),
    ):
        spawned.clear()
        with mock.patch("asyncio.to_thread", _record):
            asyncio.run(
                pad._handler({"session_id": SESSION, "tool_name": tool_name, **extra})
            )
        assert leg in spawned


@pytest.mark.parametrize("tool_name, recorded", [("Edit", True), ("Write", True), ("Read", False)])
def test_write_tools_record_their_touch_claim(tmp_path, monkeypatch, tool_name, recorded):
    """The HTTP hook route reaches only this op, so the write-claim record must
    be written from here or no Edit/Write ever claims its path."""
    from coordinator_core.hooks import track_touched_files

    calls = []

    async def _fake(params, repo_root=None):
        calls.append(params)

    monkeypatch.setattr(track_touched_files, "_handler", _fake)
    target = str(tmp_path / "x.py")
    asyncio.run(pad._handler({"session_id": "s1", "tool_name": tool_name, "file_path": target}))
    assert bool(calls) is recorded
    calls.clear()
    # The HTTP route forwards the raw event: the path rides in tool_input.
    asyncio.run(pad._handler({"session_id": "s1", "tool_name": tool_name, "tool_input": {"file_path": target}}))
    assert bool(calls) is recorded
    if recorded:
        assert calls[0]["file_path"] == target


def test_by_name_launch_record_takes_the_script_path_from_the_launch_result(tmp_path):
    import json as _json

    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    script = str(repo / "scratch" / "warp" / "r1.workflow.mjs")
    rel = "state/sizings/a.yaml"
    run_token.mint(repo, "r1", script, session_id="s1", sizing_rel=rel)
    use = {"type": "assistant", "message": {"content": [{
        "type": "tool_use", "name": "Workflow", "id": "tu1",
        "input": {"name": "coordinator:engine-ask", "args": {"sizing": rel}}}]}}
    result = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1"}]},
              "toolUseResult": {"status": "async_launched", "taskType": "local_workflow", "taskId": "w1",
                                "runId": "wf_1", "transcriptDir": "/x", "scriptPath": script}}
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_json.dumps(use) + "\n" + _json.dumps(result) + "\n", encoding="utf-8")
    tdir = tmp_path / "tmp"
    tdir.mkdir()
    written = pad.resolve_workflow_run_records("s1", str(transcript), str(tdir))
    assert written[0]["scriptPath"] == script
    ended = tmp_path / "ended.jsonl"
    ended.write_text(
        "<task-notification><task-id>w1</task-id><status>completed</status></task-notification>\n",
        encoding="utf-8",
    )
    assert warp_live.live_run_for_sizing(
        repo, rel, session_id="s1", transcript_path=str(transcript), tmpdir=str(tdir)
    ) == "r1"
    assert warp_live.live_run_for_sizing(
        repo, rel, session_id="s1", transcript_path=str(ended), tmpdir=str(tdir)
    ) is None


def test_handler_surfaces_a_pending_spool_notice_to_the_submitting_session_only(tmp_path):
    from coordinator_core.ask_spool import notice

    notice.append_notice(str(tmp_path), "sess-spool", "sp1", "ask-run-1")

    other = asyncio.run(pad._handler({"session_id": "sess-other", "tool_name": "Read"}, repo_root=tmp_path))
    assert "sp1" not in str(other)

    mine = asyncio.run(pad._handler({"session_id": "sess-spool", "tool_name": "Read"}, repo_root=tmp_path))
    assert "Your spooled ask sp1 minted run ask-run-1." in mine["hookSpecificOutput"]["additionalContext"]


def test_handler_subagent_payload_leaves_the_parent_em_notice_file_intact(tmp_path):
    from coordinator_core.ask_spool import notice

    notice.append_notice(str(tmp_path), "sess-em", "sp1", "ask-run-1")
    path = notice.notice_path(str(tmp_path), "sess-em")
    before = Path(path).read_bytes()

    sub = asyncio.run(
        pad._handler(
            {"session_id": "sess-em", "agent_id": "a" * 16, "tool_name": "Read"}, repo_root=tmp_path
        )
    )
    assert "sp1" not in str(sub)
    assert Path(path).read_bytes() == before

    em = asyncio.run(pad._handler({"session_id": "sess-em", "tool_name": "Read"}, repo_root=tmp_path))
    assert "Your spooled ask sp1 minted run ask-run-1." in em["hookSpecificOutput"]["additionalContext"]
    assert not os.path.exists(path)


def test_handler_subagent_payload_skips_the_em_only_thread_legs(tmp_path):
    called = []
    patches = {
        "_check_group_em_watch_arm_sync": "ge",
        "_check_workflow_stall_sync": "stall",
        "_em_turn_budget_sync": "turn",
        "_run_grind_bookkeep_on_completion_sync": "grind",
        "_check_context_pressure_sync": "pressure",
    }
    with mock.patch.multiple(
        pad,
        **{n: (lambda *a, _l=l, **k: called.append(_l) or "") for n, l in patches.items()},
    ):
        for extra in ({"agent_id": "a" * 16}, {}):
            asyncio.run(
                pad._handler(
                    {"session_id": "sess-em", "transcript_path": str(tmp_path / "t.jsonl"),
                     "tool_name": "Read", **extra},
                    repo_root=tmp_path,
                )
            )
            if extra:
                assert called == []
    assert sorted(called) == ["ge", "grind", "pressure", "stall", "turn"]


def _live_run(monkeypatch, run_id, session):
    from coordinator_core.ops.dispatch_emit import run_token

    monkeypatch.setattr(
        run_token, "live_records", lambda root: iter([{"run_id": run_id, "session_id": session}])
    )


def test_handler_prints_a_subagent_write_for_its_live_run(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import kept_work, run_write_prints

    _live_run(monkeypatch, "runW", SESSION)
    assert run_write_prints.bind_leg(tmp_path, "runW", "a" * 16)
    target = tmp_path / "f.txt"
    target.write_bytes(b"run bytes\n")

    asyncio.run(
        pad._handler(
            {"session_id": SESSION, "agent_id": "a" * 16, "tool_name": "Edit", "file_path": str(target)},
            repo_root=tmp_path,
        )
    )

    assert run_write_prints.read(tmp_path, "runW") == {"f.txt": kept_work.blob_sha(b"run bytes\n")}


def test_handler_does_not_print_a_subagent_write_with_no_evidence_for_the_live_run(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_write_prints

    _live_run(monkeypatch, "runW", SESSION)
    target = tmp_path / "f.txt"
    target.write_bytes(b"stray bytes\n")

    asyncio.run(
        pad._handler(
            {"session_id": SESSION, "agent_id": "b" * 16, "tool_name": "Edit", "file_path": str(target)},
            repo_root=tmp_path,
        )
    )

    assert run_write_prints.read(tmp_path, "runW") is None


def test_handler_does_not_print_the_ems_own_write_or_a_non_write_tool(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_write_prints

    _live_run(monkeypatch, "runW", SESSION)
    target = tmp_path / "f.txt"
    target.write_bytes(b"em bytes\n")

    for params in (
        {"session_id": SESSION, "tool_name": "Edit", "file_path": str(target)},
        {"session_id": SESSION, "agent_id": "a" * 16, "tool_name": "Read", "file_path": str(target)},
    ):
        asyncio.run(pad._handler(params, repo_root=tmp_path))

    assert run_write_prints.read(tmp_path, "runW") is None


def _abandoned_text(tmp_path, monkeypatch, marker, thin=False):
    """The abandoned-run advisory for a gone task whose script is a warp run with `marker` as its halted.json."""
    import json
    import time

    tdir = tmp_path / "wfs"
    tdir.mkdir()
    monkeypatch.setattr(pad, "_managed_tmpdir", lambda: str(tdir))
    run_id = "warp-abandon-1"
    if marker is not None:
        rd = tmp_path / "state" / "warp" / run_id
        rd.mkdir(parents=True)
        (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    run_dir = tmp_path / "wfrun" / "subagents"
    run_dir.mkdir(parents=True)
    old = time.time() - 7200
    (run_dir.parent / "journal.jsonl").write_text(
        json.dumps({"type": "started", "agentId": "a1", "key": "k1", "label": "scout"}) + "\n", encoding="utf-8")
    (run_dir / "agent-a1.jsonl").write_text("{}\n", encoding="utf-8")
    for p in (run_dir.parent / "journal.jsonl", run_dir / "agent-a1.jsonl"):
        os.utime(p, (old, old))
    script = tmp_path / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("// run\n", encoding="utf-8")
    rec = {
        "run_id": "wf_9", "scriptPath": str(script), "args": {},
        "fired_at": time.time() - 3600, "session_id": "sess-9", "task_id": "t9",
        "tool_use_id": "tu9", "transcript_dir": str(run_dir.parent),
    }
    Path(pad._workflow_run_record_path(str(tdir), "sess-9", "t9")).write_text(json.dumps(rec), encoding="utf-8")
    tp = tmp_path / "session.jsonl"
    tp.write_text(json.dumps({"content": "Error: No task found with ID: t9"}) + "\n", encoding="utf-8")
    if thin:
        return pad._workflow_stall_text("sess-9", str(tp), time.time(), thin=True)
    return pad.workflow_stall_resume_text("sess-9", str(tp), time.time())


def test_posttooluse_stall_text_is_a_thin_pointer_but_the_shared_text_keeps_the_ownership_proof(tmp_path, monkeypatch):
    from coordinator_core.injector_budget import INJECTOR_CAP_BYTES

    marker = {"status": "halted", "halted": "usage_limit"}
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    thin = _abandoned_text(tmp_path / "a", monkeypatch, marker, thin=True)
    full = _abandoned_text(tmp_path / "b", monkeypatch, marker)
    assert "Resume: Workflow resumeFromRunId=wf_9" in thin
    assert "not evidence of foreign ownership" not in thin
    assert len(thin.encode("utf-8")) <= INJECTOR_CAP_BYTES
    assert "not evidence of foreign ownership" in full


def test_abandoned_returned_halt_names_the_refire_not_a_resume(tmp_path, monkeypatch):
    marker = {"status": "halted", "halted": "gate", "next_action": {"op": "engine-ask", "call": "engine-ask {sizing: s.yaml}"}}
    text = _abandoned_text(tmp_path, monkeypatch, marker)
    assert "abandoned" in text and "Refire: engine-ask {sizing: s.yaml}" in text
    assert "resumeFromRunId" not in text


@pytest.mark.parametrize("marker", [{"status": "halted", "halted": "usage_limit"}, None])
def test_abandoned_usage_limit_or_unmarked_run_keeps_the_resume(tmp_path, monkeypatch, marker):
    text = _abandoned_text(tmp_path, monkeypatch, marker)
    assert "Resume: Workflow resumeFromRunId=wf_9" in text
