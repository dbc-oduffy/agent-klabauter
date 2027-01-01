"""Pins the published roster listing: the reader's recheck table and when it refuses the file."""
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix import proc, roster_cache  # noqa: E402

pytestmark = pytest.mark.complete

NOW = 1_800_000_000.0
WINDOW = 120


def _me() -> dict:
    return {"pid": os.getpid(), "procStart": proc.proc_start(os.getpid())}


@pytest.fixture(scope="module")
def dead() -> dict:
    child = subprocess.Popen([sys.executable, "-c", "pass"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    child.wait()
    return {"pid": child.pid, "procStart": "gone"}


def _row(name, **over) -> dict:
    row = {"name": name, "box": "here", "this_box": "yes", "vendor": "claude", "state": "ready",
           "alive": "yes", "pending": "-", "holder": None, "seen_at": None}
    row.update(over)
    return row


def _far(name, **over) -> dict:
    return _row(name, **{"this_box": "no", "box": "there", "state": "session", **over})


def _listing(tmp_path, rows, footer=(), checked_at=NOW, now=NOW):
    roster_cache.write(tmp_path, rows, list(footer), checked_at, far_seen_max_age=WINDOW)
    return roster_cache.read(tmp_path, now=now)


def _cells(tmp_path, row, **kw) -> list:
    return [(r["state"], r["alive"]) for r in _listing(tmp_path, [row], **kw)["rows"]]


def _edit(tmp_path, **over) -> None:
    path = tmp_path / roster_cache.FILE_NAME
    path.write_text(json.dumps({**json.loads(path.read_text()), **over}))


def test_stored_stale_prints_alive_no(tmp_path):
    assert _cells(tmp_path, _row("a", state="stale", holder=_me())) == [("stale", "no")]
    assert _cells(tmp_path, _far("b", state="stale", alive="seen 1s")) == [("stale", "no")]


def test_live_holder_prints_as_stored(tmp_path):
    assert _cells(tmp_path, _row("a", holder=_me())) == [("ready", "yes")]


def test_dead_holder_is_omitted(tmp_path, dead):
    listing = _listing(tmp_path, [_row("gone", holder=dead), _row("gone-stale", state="stale", holder=dead),
                                  _row("here", holder=_me())])
    assert [r["name"] for r in listing["rows"]] == ["here"]


def test_reused_pid_with_another_start_is_omitted(tmp_path):
    holder = {"pid": os.getpid(), "procStart": "Thu Jan  1 00:00:00 1970"}
    assert _listing(tmp_path, [_row("a", holder=holder)])["rows"] == []


def test_write_fills_a_missing_holder_start(tmp_path):
    assert _cells(tmp_path, _row("a", holder={"pid": os.getpid()})) == [("ready", "yes")]
    stored = json.loads((tmp_path / roster_cache.FILE_NAME).read_text())["rows"][0]["holder"]
    assert stored == _me()


def test_holder_without_a_readable_start_is_not_trusted(tmp_path, monkeypatch):
    def unreadable(pid):
        raise OSError("unreadable")

    with monkeypatch.context() as m:
        m.setattr(roster_cache.proc, "proc_start", unreadable)
        roster_cache.write(tmp_path, [_row("a", holder={"pid": os.getpid()})], [], NOW, far_seen_max_age=WINDOW)
    stored = json.loads((tmp_path / roster_cache.FILE_NAME).read_text())
    assert stored["rows"][0]["holder"] == {"pid": os.getpid(), "procStart": None}
    _edit(tmp_path, router=_me())
    (row,) = roster_cache.read(tmp_path, now=NOW)["rows"]
    assert (row["state"], row["alive"]) == ("unverified", "unknown")


@pytest.mark.parametrize("state", ["ready", "session", "live"])
def test_this_box_row_without_holder_is_unverified(tmp_path, state):
    assert _cells(tmp_path, _row("a", state=state)) == [("unverified", "unknown")]


@pytest.mark.parametrize("this_box", ["yes", "no", "-"])
def test_null_holder_never_prints_ready_or_yes(tmp_path, this_box):
    ((state, alive),) = _cells(tmp_path, _row("a", this_box=this_box))
    assert state != "ready" and alive != "yes"


@pytest.mark.parametrize("age,expected", [(0, "seen 0s"), (WINDOW, f"seen {WINDOW}s"),
                                          (WINDOW + 1, "unknown"), (-5, "unknown")])
def test_far_sighting_age_is_computed_at_read(tmp_path, age, expected):
    row = _far("a", alive="seen 1s", seen_at=int((NOW - age) * 1000))
    assert _cells(tmp_path, row) == [("session", expected)]


@pytest.mark.parametrize("stored,expected", [("yes", "unknown"), ("seen 3s", "unknown"),
                                             ("no", "unknown"), ("unverified", "unverified")])
def test_far_row_without_a_sighting_is_never_yes(tmp_path, stored, expected):
    assert _cells(tmp_path, _far("a", alive=stored)) == [("session", expected)]


def test_rows_carry_only_the_seven_cells_and_footer_is_kept(tmp_path):
    listing = _listing(tmp_path, [_row("a", holder=_me())], footer=["ROSTER-FAILED there"], now=NOW + 7.9)
    assert set(listing["rows"][0]) == {"name", "box", "this_box", "vendor", "state", "alive", "pending"}
    assert (listing["footer"], listing["age_seconds"]) == (["ROSTER-FAILED there"], 7)


@pytest.mark.parametrize("age,served", [(0, True), (60, True), (61, False), (60.5, False), (-1, False)])
def test_age_limit(tmp_path, age, served):
    assert (_listing(tmp_path, [], now=NOW + age) is not None) is served


def test_now_defaults_to_the_clock(tmp_path):
    roster_cache.write(tmp_path, [], [], time.time(), far_seen_max_age=WINDOW)
    assert roster_cache.read(tmp_path)["age_seconds"] <= 1


def test_dead_or_unstamped_router_is_refused(tmp_path, dead):
    assert _listing(tmp_path, []) is not None
    for router in (dead, {"pid": os.getpid(), "procStart": "other"}, {"pid": os.getpid(), "procStart": None}, None):
        _edit(tmp_path, router=router)
        assert roster_cache.read(tmp_path, now=NOW) is None


@pytest.mark.parametrize("over", [{"version": 2}, {"version": True}, {"checked_at": "now"}, {"rows": {}},
                                  {"rows": [{"name": "a"}]}, {"footer": [1]}, {"far_seen_max_age": None}])
def test_wrong_version_or_malformed_is_refused(tmp_path, over):
    _listing(tmp_path, [])
    _edit(tmp_path, **over)
    assert roster_cache.read(tmp_path, now=NOW) is None


@pytest.mark.parametrize("content", [b"", b'{"version": 1, "che', b"[]", b"\xff\xfe\x00", None])
def test_unreadable_file_is_refused(tmp_path, content):
    if content is not None:
        (tmp_path / roster_cache.FILE_NAME).write_bytes(content)
    assert roster_cache.read(tmp_path, now=NOW) is None


def test_reader_sees_one_whole_version(tmp_path, monkeypatch):
    first = [_row(f"a{i}", holder=_me()) for i in range(20)]
    second = [_row(f"b{i}", holder=_me()) for i in range(30)]
    names = lambda: {r["name"][0] for r in roster_cache.read(tmp_path, now=NOW)["rows"]}
    roster_cache.write(tmp_path, first, [], NOW, far_seen_max_age=WINDOW)
    real_replace, seen = os.replace, []

    def replace(src, dst):
        seen.append(names())
        real_replace(src, dst)

    monkeypatch.setattr(roster_cache.os, "replace", replace)
    roster_cache.write(tmp_path, second, [], NOW, far_seen_max_age=WINDOW)
    assert seen == [{"a"}] and names() == {"b"}
    assert os.listdir(tmp_path) == [roster_cache.FILE_NAME]


def test_failed_write_keeps_the_old_file_and_no_temp(tmp_path):
    _listing(tmp_path, [_row("a", holder=_me())])
    with pytest.raises(TypeError):
        roster_cache.write(tmp_path, [], [object()], NOW, far_seen_max_age=WINDOW)
    assert os.listdir(tmp_path) == [roster_cache.FILE_NAME]
    assert len(roster_cache.read(tmp_path, now=NOW)["rows"]) == 1


def test_a_replace_blocked_past_every_attempt_raises_and_leaves_no_temp(tmp_path, monkeypatch):
    tries = []

    def blocked(src, dst):
        tries.append(src)
        raise PermissionError("held open")

    monkeypatch.setattr(roster_cache.os, "replace", blocked)
    monkeypatch.setattr(roster_cache.time, "sleep", lambda seconds: None)
    with pytest.raises(PermissionError):
        roster_cache.write(tmp_path, [], [], NOW, far_seen_max_age=WINDOW)
    assert len(tries) == roster_cache.REPLACE_ATTEMPTS
    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_file_is_owner_only(tmp_path):
    _listing(tmp_path, [])
    assert stat.S_IMODE(os.stat(tmp_path / roster_cache.FILE_NAME).st_mode) == 0o600
