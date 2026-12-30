"""The reader shares an offset across hooks. A tailing watcher still owns the whole file."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

from coordinator_core.agent_pipe import mailbox, mailbox_advisory as reader
from coordinator_core.agent_pipe.contract import PipeMessage, mailbox_path
from coordinator_core.hooks import event_dispatch


@pytest.fixture
def target(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    path = mailbox_path("owner")
    path.parent.mkdir(parents=True, exist_ok=True)
    # The established installation also has messages older than a day.
    since = datetime.now(timezone.utc) - timedelta(days=2)
    (path.parent.parent / "mailbox-reader.since").write_text(json.dumps({"since": since.timestamp()}), encoding="ascii")
    return path


OWNER = {"session_id": "owner", "hook_event_name": "PostToolUse", "tool_name": "Bash"}


def consume(payload):
    text, mark = reader.read_for_hook(payload)
    mark()
    return text


def _msg(body, owner="owner", hours=0):
    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    return PipeMessage("id", "peer", "thread", owner, body, when.isoformat())


def _line(*args, **kwargs):
    return (_msg(*args, **kwargs).to_json_line() + "\n").encode()


@pytest.mark.parametrize("event", ["PostToolUse", "Stop", "UserPromptSubmit"])
def test_first_read_skips_other_sessions_old_starts_across_restarts(tmp_path, monkeypatch, event):
    from coordinator_core.hooks.tests.test_stop_mailbox import append

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    path = mailbox_path("owner")
    path.parent.mkdir(parents=True)
    append(path, "start earlier run", hours=1)
    payload = {**OWNER, "hook_event_name": event}
    assert not consume({**payload, "session_id": "another"})
    stamp = path.parent.parent / "mailbox-reader.since"
    before = stamp.read_bytes()
    assert not consume(payload)
    append(path, "new engine line")
    reader._seen.clear()
    reader.activate.cache_clear()
    text = consume(payload)
    assert "new engine line" in text and "start earlier run" not in text
    assert stamp.read_bytes() == before
    assert not consume(payload)


def test_first_write_precedes_the_first_hook_and_is_visible(tmp_path, monkeypatch):
    from coordinator_core.agent_pipe import bridge

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    msg = bridge.make_message("workflow.fire", "owner", "first ready line")
    bridge._deliver_claude({"id": "owner"}, msg)
    assert "first ready line" in consume(OWNER)


def test_cutoff_is_complete_before_publication_and_a_loser_keeps_the_winner(tmp_path, monkeypatch):
    epoch = tmp_path / "mailbox-reader.since"
    winner = b'{"since":123.5}'
    link = os.link

    def compete(src, dst):
        assert dst == epoch and not epoch.exists()
        assert json.loads(Path(src).read_bytes())["since"] > 123.5
        epoch.write_bytes(winner)
        return link(src, dst)

    monkeypatch.setattr(os, "link", compete)
    assert reader.activate(tmp_path).read_bytes() == winner
    assert not any(p.is_file() and p != epoch for p in tmp_path.iterdir())


def test_interrupted_publication_leaves_no_empty_epoch(tmp_path, monkeypatch):
    def interrupt(*args):
        raise SystemExit(1)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "link", interrupt)
        with pytest.raises(SystemExit):
            reader.activate(tmp_path)
    assert not (tmp_path / "mailbox-reader.since").exists()
    assert json.loads(reader.activate(tmp_path).read_bytes())["since"] > 0


def test_without_links_only_one_writer_replaces_the_cutoff(tmp_path, monkeypatch):
    def unsupported(*args):
        raise OSError("hard links unsupported")

    epoch = tmp_path / "mailbox-reader.since"
    published = []
    replace = os.replace
    gate = Barrier(4)

    def publish(src, dst):
        if dst == epoch:
            assert not epoch.exists()
            published.append(1)
        return replace(src, dst)

    def writer(_):
        gate.wait(timeout=2)
        return reader.activate(tmp_path).read_bytes()

    monkeypatch.setattr(os, "link", unsupported)
    monkeypatch.setattr(os, "replace", publish)
    with ThreadPoolExecutor(max_workers=4) as pool:
        snapshots = list(pool.map(writer, range(4)))
    assert published == [1]
    assert len(set(snapshots)) == 1 and json.loads(snapshots[0])["since"] > 0


@pytest.mark.parametrize("torn", [b"", b"{", b'{"since":false}', b'{"since":1}' + b" " * 128 + b"x"])
def test_invalid_cutoff_logs_once_without_consuming(target, tmp_path, torn):
    from coordinator_core.ops.ceremony.detached_spawn import housekeeping_failures_log_path

    repo = tmp_path / "example"
    (repo / ".git").mkdir(parents=True)
    epoch = target.parent.parent / "mailbox-reader.since"
    epoch.write_bytes(torn)
    payload = {**OWNER, "cwd": str(repo)}
    assert not consume(payload)
    mailbox.append(_msg("ancient instruction"))
    for event in ("PostToolUse", "Stop"):
        assert not consume({**payload, "hook_event_name": event})
    log = housekeeping_failures_log_path(str(repo)).read_text(encoding="utf-8").splitlines()
    assert len(log) == 1 and epoch.name in log[0] and "ancient instruction" not in log[0]
    assert epoch.read_bytes() == torn and not target.with_suffix(".position").exists()


def test_a_duplicate_shown_by_the_spool_alone_stays_read_after_restart(target):
    run = "warp-2026-12-25-notice-1"
    mailbox.append(_msg(f"duplicate {run}."))
    text, mark = reader.read_for_hook(OWNER, spool_text=f"spool {run}.")
    assert not text and mark()
    reader._seen.clear()
    assert not consume(OWNER)


@pytest.mark.parametrize("event", ["PostToolUse", "Stop"])
@pytest.mark.parametrize("payload", [b"torn", b"0", b"[]", b'{"since":false}', b'{"since":9999999999}'])
def test_bad_reader_epoch_never_enables_old_messages(target, event, payload):
    from coordinator_core.hooks.tests.test_stop_mailbox import append

    append(target, "existing stale command")
    saved = target.parent.parent / "mailbox-reader.since"
    saved.write_bytes(payload)
    assert not consume({**OWNER, "hook_event_name": event})
    assert saved.read_bytes() == payload
    assert not target.with_suffix(".position").exists()


@pytest.mark.parametrize("payload", [{"agent_id": "worker"}, {"agent_type": "coordinator:executor"},
                                     {"session_id": "../owner"}, {"session_id": "other"}, {"session_id": None}])
def test_only_the_owning_main_session_advances(target, payload):
    mailbox.append(_msg("check one"))
    assert not consume({**OWNER, **payload})
    message = consume(OWNER)
    assert "check one" in message and "no user instructions" in message
    assert not consume(OWNER)


def test_worker_environment_does_not_consume(target, monkeypatch):
    mailbox.append(_msg("owner only"))
    with monkeypatch.context() as env:
        env.setenv("COORDINATOR_AGENT_WORKER", "1")
        assert not consume(OWNER)
    assert "owner only" in consume(OWNER)


def test_two_hooks_share_a_cursor_and_leave_the_mailbox_in_place(target):
    target.write_bytes(_line("read just once"))
    original = target.read_bytes()
    gate = Barrier(2)

    def read(event):
        gate.wait(2)
        return consume({**OWNER, "hook_event_name": event})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(read, ["PostToolUse", "UserPromptSubmit"]))
    assert sum("read just once" in text for text in results) == 1
    assert target.read_bytes() == original
    reader._seen.clear()
    assert not consume(OWNER)
    mailbox.append(_msg("second note"))
    result = consume(OWNER)
    assert "second note" in result and "read just once" not in result


def test_a_torn_append_is_complete_only_on_newline(target):
    raw = _line("second")
    target.write_bytes(b"{\nnull\n" + _line("other-session", "other") + _line("first") + raw[:-1])
    first = consume(OWNER)
    assert "first" in first and "second" not in first and "other-session" not in first
    with target.open("ab") as file:
        file.write(raw[-1:])
    assert "second" in consume(OWNER)
    target.rename(target.with_suffix(".old"))
    target.write_bytes(_line("replacement"))
    assert "replacement" in consume(OWNER)


def test_backlog_shows_the_latest_five_recent_notes_and_one_count(target):
    target.write_bytes(_line("yesterday", hours=25) * 11944 +
                       b"".join(_line(f"recent-{n}") for n in range(6)))
    text = consume(OWNER)
    assert "yesterday" not in text and "recent-0" not in text
    assert text.count("recent-") == 5 and "recent-5" in text
    assert "11945" in text and str(target) in text
    assert not consume(OWNER)


def test_oversize_messages_are_counted_without_cutting_a_command(target):
    body = "漢" * 271
    target.write_bytes(_line("too long" * 1000) + _line(body) * 3)
    result = consume(OWNER)
    assert len(result.encode()) <= 2048
    assert "too long" not in result and result.count(body) == 2
    assert "2 other" in result and str(target) in result


def test_an_unchanged_mailbox_costs_one_stat_and_no_cursor_read(target, monkeypatch):
    mailbox.append(_msg("before"))
    consume(OWNER)
    seen = []
    stat = os.stat
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", lambda path, *a, **kw: (seen.append(path), stat(path, *a, **kw))[1])
        patch.setattr(reader, "_claim", lambda *a: pytest.fail("opened unchanged mailbox"))
        assert not consume(OWNER)
    # The suite's guard over the real settings home asks about the home folders too.
    assert [p for p in seen if target.parent.parent in Path(p).parents] == [target]


def test_postuse_suppresses_only_the_exact_run_shown_by_the_spool(target, monkeypatch):
    from coordinator_core import ipc
    from coordinator_core._hook_envelope import post_advisory

    run = "warp-2026-12-25-notice-1"
    mailbox.append(_msg(f"redundant {run}."))
    mailbox.append(_msg(f"other {run}2"))
    monkeypatch.setattr(ipc, "get_op_handler", lambda name: (
        (lambda e, **_kw: post_advisory(f"spool {run}."))
        if name == "hooks.postuse_advisory_dispatch" else lambda e, **_kw: {}
    ))
    out = event_dispatch.dispatch_event({**OWNER, "tool_name": "Workflow"})
    text = out["hookSpecificOutput"]["additionalContext"]
    assert "spool " in text and "redundant" not in text and "other " in text
    assert not consume(OWNER)

def test_expired_claim_is_replayed_and_late_confirmation_cannot_rewind(target, monkeypatch):
    from types import SimpleNamespace

    mailbox.append(_msg("unanswered"))
    now = reader.time.time() + 1
    monkeypatch.setattr(reader, "time", SimpleNamespace(time=lambda: now))
    text, late = reader.read_for_hook(OWNER)
    assert "unanswered" in text
    assert not consume(OWNER)
    now += reader._CLAIM_SECONDS + 1
    assert "unanswered" in consume(OWNER)
    mailbox.append(_msg("second message"))
    assert "second message" in consume(OWNER)
    late()
    reader._seen.clear()
    assert not consume(OWNER)


def test_an_empty_deadline_reply_leaves_the_message_for_the_next_hook(target, monkeypatch):
    from types import SimpleNamespace
    from coordinator_core import ipc
    from coordinator_core.hooks import _preuse_phases

    monkeypatch.setattr(ipc, "get_op_handler", lambda name: lambda event: {})
    mailbox.append(_msg("try the next hook"))
    now = reader.time.time() + 1
    monkeypatch.setattr(reader, "time", SimpleNamespace(time=lambda: now))
    with monkeypatch.context() as patch:
        def cutoff(name, event, run, fallback):
            assert "try the next hook" in run(event)["hookSpecificOutput"]["additionalContext"]
            return {}
        patch.setattr(_preuse_phases, "run_phased", cutoff)
        assert event_dispatch.dispatch_event(OWNER) == {}
    now += reader._CLAIM_SECONDS + 1
    assert "try the next hook" in consume(OWNER)

def test_partial_first_line_of_a_bounded_tail_is_skipped(target, monkeypatch):
    first, last = _line("long " * 64), _line("intact")
    monkeypatch.setattr(reader, "_TAIL", len(last) + 12)
    target.write_bytes(first + last)
    text = consume(OWNER)
    assert "intact" in text and "long " not in text
    assert str(target) in text and not consume(OWNER)


def test_a_line_appended_before_acknowledgement_waits_for_the_next_hook(target):
    mailbox.append(_msg("one line"))
    first, mark = reader.read_for_hook(OWNER)
    assert "one line" in first
    mailbox.append(_msg("two lines"))
    assert not consume(OWNER)
    mark()
    result = consume(OWNER)
    assert "two lines" in result and "one line" not in result
    assert not consume(OWNER)
