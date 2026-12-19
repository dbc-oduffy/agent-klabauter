"""Behavior pins for per-message Vibe delivery status: spool id, journal carry-over, --status verb."""
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from threading import Event

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import observed_state  # noqa: E402
from _unimatrix.adapters import vibe as vibe_adapter  # noqa: E402
from _unimatrix.adapters.vibe import drain, journal_rows, message_status, spool_append, spool_path  # noqa: E402

spec = importlib.util.spec_from_file_location("unimatrix_send_status", BIN / "unimatrix-send.py")
send = importlib.util.module_from_spec(spec)
spec.loader.exec_module(send)

SID = "1f0e6d2e-8a41-4c66-9b2e-000000000003"

_STATUS_READER = """
import io
import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
opened = Path.open
journal_bytes = 0

class CountedJournal(io.BufferedReader):
    def read(self, *args):
        global journal_bytes
        data = super().read(*args)
        journal_bytes += len(data)
        return data

    def readline(self, *args):
        global journal_bytes
        data = super().readline(*args)
        journal_bytes += len(data)
        return data

def track(path, *args, **kwargs):
    if path.name.endswith(".drained.jsonl"):
        return CountedJournal(opened(path, "rb", buffering=0))
    return opened(path, *args, **kwargs)

Path.open = track
statements = []
trace = len(sys.argv) > 3
if trace:
    connect = sqlite3.connect
    attempts = []
    def tracked_connect(database, *args, **kwargs):
        if ".receipts.sqlite3" in str(database):
            assert kwargs.get("timeout") == 0
            attempts.append(database)
        db = connect(database, *args, **kwargs)
        if ".receipts.sqlite3" in str(database):
            db.set_trace_callback(statements.append)
        return db
    sqlite3.connect = tracked_connect
    if sys.argv[3] == "readonly":
        open_file = os.open
        def refuse_write(path, flags, *args, **kwargs):
            if str(path).endswith(".receipts.sqlite3") and flags & os.O_WRONLY:
                raise PermissionError("read-only receipt store")
            return open_file(path, flags, *args, **kwargs)
        os.open = refuse_write
import runpy
sys.argv = [str(Path(sys.argv[1]) / "unimatrix-send.py"), "--status", sys.argv[2]]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exc:
    assert exc.code in (0, None)
print(f"journal_bytes={journal_bytes}")
if trace:
    assert len(attempts) <= 2
    print(json.dumps(statements))
"""


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    return tmp_path / "settings"


def test_returned_msg_id_is_written_into_the_spool_line_and_the_journal_row(_home):
    receipt = spool_append(SID, "hello", from_="p", settings_home=_home)
    assert f'"id": "{receipt["msg_id"]}"' in spool_path(SID, _home).read_text()
    drain(SID, _home)
    assert [r["id"] for r in journal_rows(SID, _home)] == [receipt["msg_id"]]


def test_message_status_moves_queued_to_seen_and_unknown_is_not_found(_home):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert message_status(mid, _home) == {"state": "queued", "session": SID}
    drain(SID, _home)
    st = message_status(mid, _home)
    assert st["state"] == "drained" and st["session"] == SID and st["drained_at"].endswith("Z")
    assert message_status("no-such-id", _home) == {"state": "not found"}
    assert message_status("", _home) == {"state": "not found"}


def test_status_verb_prints_queued_then_seen_then_unknown(_home, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert send.main(["--status", mid]) == 0
    assert capsys.readouterr().out.startswith("queued, not seen [vibe; evidence ")
    drain(SID, _home)
    assert send.main(["--status", mid]) == 0
    assert capsys.readouterr().out.startswith("queued, not seen [vibe; evidence ")
    observed_state.write_seen(mid, "vibe", SID, _home)
    assert send.main(["--status", mid]) == 0
    assert capsys.readouterr().out.startswith("seen at hook [vibe; evidence ")
    assert send.main(["--status", "unknown-id"]) == 0
    assert capsys.readouterr().out.strip() == "unknown"


def test_fresh_status_process_reads_only_new_journal_bytes(_home):
    from _unimatrix.adapters.vibe import journal_path

    old = spool_append(SID, "original", settings_home=_home)["msg_id"]
    drain(SID, _home)
    journal = journal_path(SID, _home)
    original_size = journal.stat().st_size

    def lookup(msg_id):
        result = subprocess.run(
            [sys.executable, "-c", _STATUS_READER, str(BIN), msg_id],
            capture_output=True, text=True, check=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        status, count = result.stdout.splitlines()
        assert status.startswith("queued, not seen [vibe; evidence ") and "(drained)" in status
        return int(count.removeprefix("journal_bytes="))

    assert lookup(old) == original_size
    unchanged = lookup(old)
    new = spool_append(SID, "new", settings_home=_home)["msg_id"]
    drain(SID, _home)
    total = journal.stat().st_size
    after_append = lookup(new)
    old_again = lookup(old)
    assert (unchanged, after_append, old_again) == (0, total - original_size, 0)


@pytest.mark.parametrize("history_size", [64, 4096])
def test_receipt_store_page_cost_of_fresh_point_lookups(_home, history_size):
    from _unimatrix.adapters import vibe

    shell = shutil.which("sqlite3")
    if shell is None:
        pytest.skip("SQLite shell required for pager statistics")
    old = spool_append(SID, "original", settings_home=_home)["msg_id"]
    drain(SID, _home)
    vibe._journal_append(SID, [{"id": f"history-{i}", "text": "x" * 160}
                               for i in range(history_size)], _home)
    assert message_status(old, _home)["state"] == "drained"
    journal = vibe.journal_path(SID, _home)
    store = journal.with_suffix(".receipts.sqlite3")
    with closing(sqlite3.connect(store)) as db:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]

    def measure(msg_id):
        # Replay the fresh production reader's exact SQL against its pre-call
        # receipt database to obtain SQLite's pager read/write counters.
        replay = store.with_suffix(".replay.sqlite3")
        shutil.copyfile(store, replay)
        result = subprocess.run(
            [sys.executable, "-c", _STATUS_READER, str(BIN), msg_id, "trace"],
            capture_output=True, text=True, check=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        status, count, statements = result.stdout.splitlines()
        assert "(drained)" in status
        sql = json.loads(statements)
        assert any("WHERE id =" in statement for statement in sql)
        stats = subprocess.run(
            [shell, "-batch", "-bail", "-init", os.devnull, str(replay)],
            input=".stats on\n" + "\n".join(statement + ";" for statement in sql),
            capture_output=True, text=True, check=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        misses = re.findall(r"Page cache misses:\s+(\d+)", stats)
        writes = re.findall(r"Page cache writes:\s+(\d+)", stats)
        assert misses and writes
        return (int(count.removeprefix("journal_bytes=")),
                sum(map(int, misses)) * page_size, sum(map(int, writes)) * page_size)

    initial = journal.stat().st_size
    unchanged = measure(old)
    new = spool_append(SID, "new", settings_home=_home)["msg_id"]
    drain(SID, _home)
    appended = measure(new)
    print(f"history={history_size} store={store.stat().st_size} "
          f"unchanged(journal,db-read,db-write)={unchanged} append={appended}")
    assert unchanged[0] == unchanged[2] == 0
    assert appended[0] == journal.stat().st_size - initial
    assert 0 < unchanged[1] <= 16 * page_size
    assert 0 < appended[1] <= 32 * page_size
    assert 0 < appended[2] <= 32 * page_size


def test_receipt_index_rebuilds_after_shrink_and_replacement(_home):
    from _unimatrix.adapters.vibe import journal_path

    path = journal_path(SID, _home)
    path.parent.mkdir(parents=True)
    old = b'{"id":"old","text":"original receipt"}\n'
    path.write_bytes(old + old)
    assert message_status("old", _home)["state"] == "drained"
    path.write_bytes(b'{"id":"short","text":"short"}\n')
    assert message_status("old", _home)["state"] == "not found"
    assert message_status("short", _home)["state"] == "drained"
    replacement = path.with_suffix(".replacement")
    replacement.write_bytes(old)
    replacement.replace(path)
    assert message_status("short", _home)["state"] == "not found"
    assert message_status("old", _home)["state"] == "drained"


def test_busy_receipt_index_reads_only_the_uncommitted_tail(_home, monkeypatch):
    from _unimatrix.adapters import vibe

    first = spool_append(SID, "indexed", settings_home=_home)["msg_id"]
    drain(SID, _home)
    assert message_status(first, _home)["state"] == "drained"
    last = spool_append(SID, "new", settings_home=_home)["msg_id"]
    drain(SID, _home)
    path = vibe.journal_path(SID, _home)
    rows = vibe._complete_journal_rows
    offsets = []

    def track(journal, size):
        offsets.append(journal.tell())
        return rows(journal, size)

    monkeypatch.setattr(vibe, "_complete_journal_rows", track)
    db = sqlite3.connect(path.with_suffix(".receipts.sqlite3"))
    try:
        db.execute("BEGIN IMMEDIATE")
        assert message_status(first, _home)["state"] == "drained"
        assert message_status(last, _home)["state"] == "drained"
    finally:
        db.close()
    assert len(offsets) == 1 and offsets[0] > 0


def test_busy_receipt_commit_does_not_scan_history_again(_home, monkeypatch):
    from _unimatrix.adapters import vibe

    first = spool_append(SID, "indexed", settings_home=_home)["msg_id"]
    drain(SID, _home)
    assert message_status(first, _home)["state"] == "drained"
    path = vibe.journal_path(SID, _home)
    prefix = path.stat().st_size
    last = spool_append(SID, "new", settings_home=_home)["msg_id"]
    drain(SID, _home)
    rows = vibe._complete_journal_rows
    offsets = []

    def track(journal, size):
        offsets.append(journal.tell())
        return rows(journal, size)

    monkeypatch.setattr(vibe, "_complete_journal_rows", track)
    db = sqlite3.connect(path.with_suffix(".receipts.sqlite3"))
    try:
        db.execute("BEGIN")
        assert db.execute("SELECT offset FROM progress").fetchone() == (prefix,)
        assert message_status(last, _home)["state"] == "drained"
        assert offsets == [prefix]
        assert db.execute("SELECT offset FROM progress").fetchone() == (prefix,)
    finally:
        db.close()
    assert message_status(last, _home)["state"] == "drained"
    assert offsets == [prefix, prefix]


def test_unavailable_receipt_store_preserves_source_lookup(_home):
    from _unimatrix.adapters.vibe import journal_path

    mid = spool_append(SID, "source receipt", settings_home=_home)["msg_id"]
    drain(SID, _home)
    blocked = journal_path(SID, _home).with_suffix(".receipts.sqlite3")
    blocked.mkdir()
    assert message_status(mid, _home)["state"] == "drained"
    assert message_status("missing", _home)["state"] == "not found"
    blocked.rmdir()
    assert message_status(mid, _home)["state"] == "drained"
    assert blocked.is_file()


def test_read_only_receipt_store_keeps_incremental_lookup(_home, monkeypatch):
    from _unimatrix.adapters import vibe

    first = spool_append(SID, "indexed", settings_home=_home)["msg_id"]
    drain(SID, _home)
    assert message_status(first, _home)["state"] == "drained"
    path = vibe.journal_path(SID, _home)
    prefix = path.stat().st_size
    store = path.with_suffix(".receipts.sqlite3")
    last = spool_append(SID, "new", settings_home=_home)["msg_id"]
    drain(SID, _home)
    open_file = os.open
    rows = vibe._complete_journal_rows
    offsets = []

    def refuse_write(file, flags, *args, **kwargs):
        if file == store and flags & os.O_WRONLY:
            raise PermissionError("read-only store")
        return open_file(file, flags, *args, **kwargs)

    def track(journal, size):
        offsets.append(journal.tell())
        return rows(journal, size)

    monkeypatch.setattr(os, "open", refuse_write)
    monkeypatch.setattr(vibe, "_complete_journal_rows", track)
    assert message_status(first, _home)["state"] == "drained"
    assert message_status(last, _home)["state"] == "drained"
    assert offsets == [prefix]


@pytest.mark.parametrize("availability", ["busy", "readonly", "unavailable"])
def test_fresh_status_readers_preserve_receipts_when_index_cannot_refresh(_home, availability):
    from _unimatrix.adapters import vibe

    old = spool_append(SID, "original", settings_home=_home)["msg_id"]
    drain(SID, _home)
    journal = vibe.journal_path(SID, _home)
    first_bytes = journal.stat().st_size
    vibe._journal_append(SID, [{"id": f"history-{i}", "text": "x" * 160}
                               for i in range(256)], _home)
    assert message_status(old, _home)["state"] == "drained"
    store = journal.with_suffix(".receipts.sqlite3")
    prefix = journal.stat().st_size
    new = spool_append(SID, "appended", settings_home=_home)["msg_id"]
    drain(SID, _home)
    total = journal.stat().st_size

    def lookup(msg_id):
        result = subprocess.run(
            [sys.executable, "-c", _STATUS_READER, str(BIN), msg_id, availability],
            capture_output=True, text=True, check=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        status, count, _ = result.stdout.splitlines()
        assert "(drained)" in status
        return int(count.removeprefix("journal_bytes="))

    with ExitStack() as stack:
        if availability == "busy":
            db = stack.enter_context(closing(sqlite3.connect(store)))
            db.execute("BEGIN IMMEDIATE")
        elif availability == "unavailable":
            store.unlink()
            store.mkdir()

        counts = (lookup(old), lookup(new), lookup(old))
        print(f"index={availability} journal_bytes(old,new,old)={counts}")
        if availability == "unavailable":
            assert counts == (first_bytes, total, first_bytes)
            store.rmdir()
        else:
            assert counts == (0, total - prefix, 0)
            with closing(sqlite3.connect(store)) as reader:
                assert reader.execute("SELECT offset FROM progress").fetchone() == (prefix,)

    assert message_status(new, _home)["state"] == "drained"
    assert message_status(old, _home)["state"] == "drained"
    with closing(sqlite3.connect(store)) as db:
        assert db.execute("SELECT offset FROM progress").fetchone() == (total,)


def test_live_writer_keeps_the_indexed_prefix_even_past_the_old_trim_limit(_home):
    from _unimatrix.adapters.vibe import journal_path

    first = spool_append(SID, "indexed", settings_home=_home)["msg_id"]
    drain(SID, _home)
    assert message_status(first, _home)["state"] == "drained"
    path = journal_path(SID, _home)
    before = path.stat()
    prefix = path.read_bytes()
    last = spool_append(SID, "x" * (1 << 20), settings_home=_home)["msg_id"]
    drain(SID, _home)
    assert path.stat().st_ino == before.st_ino
    with path.open("rb") as journal:
        assert journal.read(len(prefix)) == prefix
    assert [row["id"] for row in journal_rows(SID, _home)] == [first, last]


def test_receipt_checkpoint_replays_after_a_process_exits_before_commit(_home):
    old = spool_append(SID, "old", settings_home=_home)["msg_id"]
    drain(SID, _home)
    assert message_status(old, _home)["state"] == "drained"
    new = spool_append(SID, "new", settings_home=_home)["msg_id"]
    drain(SID, _home)
    code = """
import os
import sys

sys.path.insert(0, sys.argv[1])
from _unimatrix.adapters import vibe

update = vibe._update_receipts
def interrupt(db, source):
    update(db, source)
    os._exit(42)

vibe._update_receipts = interrupt
vibe.message_status(sys.argv[2])
"""
    killed = subprocess.run(
        [sys.executable, "-c", code, str(BIN), new], timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert killed.returncode == 42
    assert [row["id"] for row in journal_rows(SID, _home)] == [old, new]
    assert message_status(new, _home)["state"] == "drained"


def test_concurrent_refreshes_keep_newer_receipts(_home, monkeypatch):
    from _unimatrix.adapters import vibe

    old = spool_append(SID, "old", settings_home=_home)["msg_id"]
    drain(SID, _home)
    update = vibe._update_receipts
    first_parsed = Event()
    second_started = Event()
    allow_commit = Event()

    def pause_first(db, journal):
        update(db, journal)
        if not first_parsed.is_set():
            first_parsed.set()
            assert allow_commit.wait(5)

    monkeypatch.setattr(vibe, "_update_receipts", pause_first)
    with ThreadPoolExecutor(max_workers=2) as readers:
        first = readers.submit(message_status, old, _home)
        try:
            assert first_parsed.wait(5)
            new = spool_append(SID, "new", settings_home=_home)["msg_id"]
            drain(SID, _home)

            def lookup_new():
                second_started.set()
                return message_status(new, _home)

            second = readers.submit(lookup_new)
            assert second_started.wait(5)
        finally:
            allow_commit.set()
        assert first.result(timeout=5)["state"] == second.result(timeout=5)["state"] == "drained"
    assert [row["id"] for row in journal_rows(SID, _home)] == [old, new]


hook_spec = importlib.util.spec_from_file_location("vibe_drain_seen", BIN / "unimatrix-vibe-hook-preagent-drain.py")
hook = importlib.util.module_from_spec(hook_spec)
hook_spec.loader.exec_module(hook)


def _payload():
    return json.dumps({"hook_event_name": "pre_agent", "session_id": SID}).encode()


def test_the_drain_hook_writes_one_vibe_seen_receipt_per_drained_id(_home):
    ids = [spool_append(SID, text, from_="p", settings_home=_home)["msg_id"] for text in ("one", "two")]
    assert all(not observed_state.seen_rows(mid, _home) for mid in ids)
    out = json.loads(hook.drain_for_payload(_payload()))
    assert "one" in out["hook_specific_output"]["additional_context"]
    for mid in ids:
        rows = observed_state.seen_rows(mid, _home)
        assert len(rows) == 1 and rows[0]["family"] == "vibe" and rows[0]["session"] == SID


def test_a_spooled_undrained_message_has_no_seen_receipt(_home):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert observed_state.seen_rows(mid, _home) == []
    assert hook.drain_for_payload(json.dumps({"session_id": "no-such-session-xyz"}).encode()) is None
    assert observed_state.seen_rows(mid, _home) == [] and message_status(mid, _home)["state"] == "queued"


def test_the_seen_receipt_follows_the_journal_row_and_the_built_payload(_home, monkeypatch):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    trail = []
    real_render = hook.render
    monkeypatch.setattr(hook, "render", lambda messages: trail.append("render") or real_render(messages))
    monkeypatch.setattr(observed_state, "write_seen", lambda msg_id, family, session, settings_home=None: trail.append(
        ("seen", msg_id, bool(journal_rows(SID, _home)))))
    assert hook.drain_for_payload(_payload())
    assert trail == ["render", ("seen", mid, True)]


def test_a_render_failure_leaves_the_journal_row_but_no_seen_receipt(_home, monkeypatch):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    monkeypatch.setattr(hook, "render", lambda messages: (_ for _ in ()).throw(ValueError("boom")))
    monkeypatch.setattr(hook, "_log_error", lambda exc: None)
    assert hook.drain_for_payload(_payload()) is None
    assert [r["id"] for r in journal_rows(SID, _home)] == [mid] and observed_state.seen_rows(mid, _home) == []


class _Router:
    ROUTER_ENDPOINT_SEED = "seed"

    def __init__(self, resp):
        self.resp = resp

    def endpoint_path(self, seed, endpoint_dir):
        return "ctl"

    def request_line(self, ctl, req):
        return self.resp


def test_status_verb_says_queued_not_seen_never_delivered_while_spooled(_home, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    assert send.main(["--status", mid]) == 0
    out = capsys.readouterr().out
    assert out.startswith("queued, not seen") and "delivered" not in out and "consumed" not in out


def test_vibe_send_prints_queued_not_seen_while_spooled(_home, monkeypatch, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    monkeypatch.setattr(send, "_router", lambda: _Router({"ok": True, "queued": True, "msg_id": mid}))
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"queued, not seen for vibe-x: {mid}") and "delivered" not in out


def test_vibe_send_with_no_spool_or_journal_row_still_says_queued_not_seen(_home, monkeypatch, capsys):
    mid = "0b6f2c1e-3a4d-4e5f-8a9b-1c2d3e4f5a6b"
    monkeypatch.setattr(send, "_router", lambda: _Router({"ok": True, "queued": True, "msg_id": mid}))
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"queued, not seen for vibe-x: {mid}") and "delivered" not in out


def test_vibe_send_says_seen_only_after_the_drain_hook_wrote_its_receipt(_home, monkeypatch, capsys):
    mid = spool_append(SID, "hello", settings_home=_home)["msg_id"]
    monkeypatch.setattr(send, "_router", lambda: _Router({"ok": True, "queued": True, "msg_id": mid}))
    drain(SID, _home)
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"queued, not seen for vibe-x: {mid}") and "no seen receipt yet" in out
    observed_state.write_seen(mid, "vibe", SID, _home)
    assert send.main(["--to", "vibe-x", "hi"]) == 0
    assert capsys.readouterr().out.startswith(f"seen at hook for vibe-x: {mid} at ")


def test_muse_and_agy_shaped_queued_replies_keep_bare_queued_wording(_home, monkeypatch, capsys):
    mid = "0b6f2c1e-3a4d-4e5f-8a9b-1c2d3e4f5a6b"
    for extra in ({"delivers_on": "next-prompt"}, {"spooled": True}):
        monkeypatch.setattr(send, "_router", lambda extra=extra: _Router({"ok": True, "queued": True, "msg_id": mid, **extra}))
        assert send.main(["--to", "peer-x", "hi"]) == 0
        assert capsys.readouterr().out.startswith(f"queued for peer-x: {mid}")


def test_non_vibe_queued_reply_keeps_its_wording(_home, monkeypatch, capsys):
    monkeypatch.setattr(send, "_router", lambda: _Router({"ok": True, "queued": True, "msg_id": "agy-m1"}))
    assert send.main(["--to", "agy-local", "ping"]) == 0
    assert capsys.readouterr().out.strip() == "queued for agy-local: agy-m1"


def test_status_verb_refuses_to_combine_with_send_arguments(_home):
    with pytest.raises(SystemExit):
        send.main(["--status", "x", "--list"])
    with pytest.raises(SystemExit):
        send.main(["--status", "x", "--to", "peer", "hi"])


def _journal_bytes_read(monkeypatch):
    """Bytes read from `.drained.jsonl` files by the adapter's own open() calls."""
    counter = {"bytes": 0, "opens": 0}
    real_open = open

    class Counting:
        def __init__(self, handle):
            self._handle = handle

        def read(self, *args):
            data = self._handle.read(*args)
            counter["bytes"] += len(data)
            return data

        def __getattr__(self, name):
            return getattr(self._handle, name)

        def __enter__(self):
            self._handle.__enter__()
            return self

        def __exit__(self, *exc):
            return self._handle.__exit__(*exc)

    def spying(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        if str(path).endswith(".drained.jsonl"):
            counter["opens"] += 1
            return Counting(handle)
        return handle

    monkeypatch.setattr(vibe_adapter, "open", spying, raising=False)
    return counter


def _grow(home, count, tag):
    ids = []
    for i in range(count):
        ids.append(spool_append(SID, f"{tag}-{i} " + "x" * 200, from_="p", settings_home=home)["msg_id"])
    drain(SID, home)
    return ids


def test_a_status_poll_reads_only_the_appended_journal_bytes_as_history_grows(_home, monkeypatch):
    old = _grow(_home, 200, "old")
    journal = vibe_adapter.journal_path(SID, _home)
    counter = _journal_bytes_read(monkeypatch)
    assert message_status(old[0], _home)["state"] == "drained"
    assert counter["bytes"] == journal.stat().st_size
    store = vibe_adapter._leg_dir(_home) / vibe_adapter.RECEIPT_DB
    before_store = store.read_bytes()
    counter["bytes"] = 0
    assert message_status(old[199], _home)["state"] == "drained"
    assert counter["bytes"] <= vibe_adapter._TAIL_BYTES and store.read_bytes() == before_store
    size = journal.stat().st_size
    new = _grow(_home, 1, "new")
    appended = journal.stat().st_size - size
    counter["bytes"] = 0
    assert message_status(new[0], _home)["state"] == "drained"
    assert counter["bytes"] <= appended + 2 * vibe_adapter._TAIL_BYTES
    assert message_status(old[0], _home)["drained_at"].endswith("Z")


def test_a_fresh_reader_process_answers_old_and_new_ids_from_the_persisted_watermark(_home):
    import subprocess
    old = _grow(_home, 5, "old")
    code = ("import sys, json; sys.path.insert(0, sys.argv[1]); from _unimatrix.adapters.vibe import message_status; "
            "print(json.dumps([message_status(i)['state'] for i in sys.argv[2:]]))")
    env = {**__import__("os").environ, "COORDINATOR_SETTINGS_HOME": str(_home)}

    def ask(*ids):
        out = subprocess.run([sys.executable, "-c", code, str(BIN), *ids], env=env, capture_output=True, text=True)
        return json.loads(out.stdout)

    assert ask(old[0], old[4]) == ["drained", "drained"]
    new = _grow(_home, 1, "new")
    assert ask(old[0], new[0], "missing") == ["drained", "drained", "not found"]


def test_an_incomplete_tail_waits_for_its_newline(_home):
    mid = "2d1f0e6d-0000-4000-8000-00000000aaaa"
    journal = vibe_adapter.journal_path(SID, _home)
    journal.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"id": mid, "text": "t", "drained_at": "2026-01-01T00:00:00Z"})
    journal.write_bytes(line[:20].encode())
    assert message_status(mid, _home) == {"state": "not found"}
    journal.write_bytes((line + "\n").encode())
    assert message_status(mid, _home)["state"] == "drained"


def test_a_replaced_or_shrunk_journal_rebuilds_the_receipts(_home):
    old = _grow(_home, 3, "old")
    assert message_status(old[1], _home)["state"] == "drained"
    journal = vibe_adapter.journal_path(SID, _home)
    keep = journal.read_bytes().splitlines(keepends=True)[:1]
    journal.write_bytes(b"".join(keep))
    assert message_status(old[0], _home)["state"] == "drained"
    assert message_status(old[1], _home) == {"state": "not found"}
    replacement = journal.with_name("replacement.tmp")
    fresh = json.dumps({"id": "fresh-id", "text": "t", "drained_at": "d"}) + "\n"
    replacement.write_bytes(fresh.encode() * 4)
    replacement.replace(journal)
    assert message_status("fresh-id", _home)["state"] == "drained"
    assert message_status(old[0], _home) == {"state": "not found"}


def test_a_slower_reader_never_publishes_an_older_checkpoint_over_a_newer_one(_home, monkeypatch):
    _grow(_home, 2, "a")
    conn = vibe_adapter._receipt_conn(_home)
    other = vibe_adapter._receipt_conn(_home)
    marks = {}
    vibe_adapter._journal_sync(conn, SID, marks, _home)
    first = marks[SID][2]
    _grow(_home, 1, "b")
    real = vibe_adapter._journal_receipts
    later = []

    def interleaved(complete):
        monkeypatch.setattr(vibe_adapter, "_journal_receipts", real)
        later.extend(_grow(_home, 1, "c"))
        vibe_adapter._journal_sync(other, SID, vibe_adapter._read_marks(other), _home)
        return real(complete)

    monkeypatch.setattr(vibe_adapter, "_journal_receipts", interleaved)
    vibe_adapter._journal_sync(conn, SID, marks, _home)
    newest = other.execute("SELECT off FROM watermark WHERE sid = ?", (SID,)).fetchone()[0]
    assert newest == vibe_adapter.journal_path(SID, _home).stat().st_size > first
    assert other.execute("SELECT count(*) FROM receipts").fetchone()[0] == 4


def test_an_interrupted_commit_leaves_no_partial_checkpoint_and_the_next_read_recovers(_home, monkeypatch):
    ids = _grow(_home, 3, "x")
    conn = vibe_adapter._receipt_conn(_home)

    def die(*args):
        raise RuntimeError("killed before the watermark landed")

    with monkeypatch.context() as patch:
        patch.setattr(vibe_adapter, "_set_watermark", die)
        with pytest.raises(RuntimeError):
            vibe_adapter._journal_sync(conn, SID, {}, _home)
    assert conn.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM watermark").fetchone()[0] == 0
    conn.close()
    assert [message_status(i, _home)["state"] for i in ids] == ["drained"] * 3


def test_an_unusable_receipt_store_falls_back_to_the_journal_scan(_home):
    ids = _grow(_home, 2, "x")
    store = vibe_adapter._leg_dir(_home) / vibe_adapter.RECEIPT_DB
    store.write_bytes(b"not a sqlite database" * 50)
    assert message_status(ids[1], _home)["state"] == "drained"


def _child_payload(event):
    return json.dumps({"hook_event_name": event, "session_id": SID, "agent_id": "child-1"}).encode()


def test_a_child_pre_agent_callback_leaves_the_spool_advisories_and_journal_untouched(_home, monkeypatch):
    spool_append(SID, "for the parent", from_="p", settings_home=_home)
    stash = vibe_adapter._paths.state_dir(_home) / "vibe-advisories" / SID
    stash.mkdir(parents=True)
    (stash / "1.txt").write_text("advisory", encoding="utf-8")
    spool_before = spool_path(SID, _home).read_bytes()
    monkeypatch.setattr(hook, "_adapter_mod", lambda: (_ for _ in ()).throw(AssertionError("adapter touched")))
    assert hook.drain_for_payload(_child_payload("pre_agent")) is None
    assert spool_path(SID, _home).read_bytes() == spool_before and (stash / "1.txt").is_file()
    assert not vibe_adapter.journal_path(SID, _home).exists() and observed_state.seen_rows("x", _home) == []


def test_a_child_post_tool_and_a_parent_pre_agent_still_deliver(_home):
    spool_append(SID, "first", from_="p", settings_home=_home)
    out = json.loads(hook.drain_for_payload(_payload()))
    assert "first" in out["hook_specific_output"]["additional_context"]
    spool_append(SID, "second", from_="p", settings_home=_home)
    out = json.loads(hook.drain_for_payload(_child_payload("post_tool")))
    assert "second" in out["hook_specific_output"]["additional_context"]
