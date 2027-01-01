"""The Python writers of halt snapshots and spool entries add halts-index lines at the stamp on disk."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops.dispatch_emit import halted_run, halts_index
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

pytestmark = pytest.mark.complete

mac = pytest.mark.skipif(sys.platform != "darwin", reason="lines are written on macOS only")

SIZING = "state/sizings/2026-12/2026-12-29-demo.yaml"
RUN = "ask-20261229T000000-abcdef"
OTHER = "ask-20261229T000001-abcdef"
OWNER = "owner-sess"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)


def _index(root: Path) -> Path:
    return root / ".coordinator-local" / "halts-index.jsonl"


def _lines(root: Path) -> list[dict]:
    try:
        text = _index(root).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in text.splitlines() if line]


def _last(root: Path, key: str, name: str) -> dict:
    return [line for line in _lines(root) if line.get(key) == name][-1]


def _assert_entry_line(root: Path, path: str) -> dict:
    line = _last(root, "entry", os.path.basename(path))
    meta = os.stat(path)
    assert (line["is"], line["size"], line["at"]) == (meta.st_ino, 0, meta.st_mtime_ns)
    assert line["wrote"] >= line["at"] - 1_000_000_000
    return line


def _bound(root: Path) -> Path:
    return halted_run._bound_dir(root, SIZING)


def _folder_line(root: Path) -> dict:
    line = _last(root, "folder", _bound(root).name)
    assert line["at"] == os.stat(_bound(root)).st_mtime_ns
    assert "closed" not in line
    return line


def _record(root: Path, run: str = RUN) -> Path:
    rd = root / RECORD_DIR_ROOT / run
    rd.mkdir(parents=True, exist_ok=True)
    return rd


def _spool(root: Path, tuid: str = "tu", *, recovery: bool = True) -> str:
    payload = json.dumps({"tool_input": {"args": {"resume_run_id": RUN}}}).encode("utf-8")
    extra = {"recovery_event": {"kind": "x"}, "run_id": RUN} if recovery else {"run_id": RUN}
    sid, _ = record.spool_ask(
        str(root), payload, session_id=OWNER, tool_use_id=tuid, reason="engine_unreachable", header_extra=extra,
    )
    return sid


def _minted(root: Path, tuid: str = "tu", *, recovery: bool = True) -> str:
    sid = _spool(root, tuid, recovery=recovery)
    record.claim(str(root), sid)
    record.mark_minted(str(root), sid)
    return sid


def _path(root: Path, sid: str, suffix: str) -> str:
    return record.entry_path(str(root), sid, suffix)


@mac
def test_a_halt_and_its_later_marks_leave_folder_lines(tmp_path: Path) -> None:
    rd = _record(tmp_path)
    halted_run.write_halt_marker(rd, halted="tests_red", sizing_rel=SIZING)
    line = _folder_line(tmp_path)
    assert (line["open"], line["halted"]) == ([RUN], [RUN])
    mark = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
    for status, opened in (("resumed", [RUN]), ("superseded", []), ("landed", [])):
        halted_run._write(rd, {**mark, "status": status})
        line = _folder_line(tmp_path)
        assert (line["open"], line["halted"]) == (opened, []), status


@mac
def test_a_put_without_halt_bytes_and_a_removal_leave_folder_lines(tmp_path: Path) -> None:
    halted_run._put_bound(tmp_path, RUN, SIZING, {"status": "halted"})
    before = len(_lines(tmp_path))
    halted_run._put_bound(tmp_path, OTHER, SIZING, None)
    assert len(_lines(tmp_path)) == before + 1
    assert _folder_line(tmp_path)["halted"] == [RUN]
    halted_run._submit(halted_run._Op("rm", _bound(tmp_path), RUN, rm_halt=True, rm_run=True))
    assert _folder_line(tmp_path)["halted"] == []


@mac
def test_a_superseded_snapshot_asks_the_mark(tmp_path: Path) -> None:
    rd = _record(tmp_path)
    halted_run._put_bound(tmp_path, RUN, SIZING, {"status": "superseded"})
    assert _folder_line(tmp_path)["open"] == []
    (rd / "halted.json").write_text("{broken", encoding="utf-8")
    halted_run._put_bound(tmp_path, RUN, SIZING, {"status": "superseded"})
    assert _folder_line(tmp_path)["open"] == [RUN]


@mac
def test_a_snapshot_that_cannot_be_read_gives_no_line(tmp_path: Path) -> None:
    _bound(tmp_path).mkdir(parents=True)
    (_bound(tmp_path) / f"{OTHER}.halt").write_text("{broken", encoding="utf-8")
    halted_run._put_bound(tmp_path, RUN, SIZING, {"status": "halted"})
    assert _lines(tmp_path) == []


@mac
def test_mark_minted_and_rewrite_leave_entry_lines(tmp_path: Path) -> None:
    sid = _minted(tmp_path)
    path = _path(tmp_path, sid, record.MINTED_SUFFIX)
    line = _assert_entry_line(tmp_path, path)
    assert line["from"] == RUN
    assert line["header"]["run_id"] == RUN and "spooled_at" in line["header"] and "op" not in line["header"]
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "fired": "f1"}, payload)
    assert _assert_entry_line(tmp_path, path)["header"]["fired"] == "f1"


@mac
def test_a_rewrite_of_a_claimed_entry_gives_no_line(tmp_path: Path) -> None:
    sid = _spool(tmp_path)
    path = record.claim(str(tmp_path), sid)
    header, payload = record.read_entry(path)
    drain._rewrite(path, header, payload)
    assert _lines(tmp_path) == []


@mac
def test_withdraw_leaves_an_entry_line(tmp_path: Path) -> None:
    sid = _spool(tmp_path, recovery=False)
    assert record.withdraw(str(tmp_path), sid, "enough")["withdrawn"]
    line = _assert_entry_line(tmp_path, _path(tmp_path, sid, record.WITHDRAWN_SUFFIX))
    assert "from" not in line and "header" not in line


@mac
def test_retiring_a_minted_entry_leaves_an_entry_line(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(record, "_run_cannot_fire", lambda root, run_id, caller=None: True)
    sid = _minted(tmp_path)
    assert record.withdraw(str(tmp_path), sid, "enough", caller_session=OWNER)["withdrawn"]
    line = _assert_entry_line(tmp_path, _path(tmp_path, sid, record.WITHDRAWN_SUFFIX))
    assert line["header"]["withdrawn_by"] == "owner"


def _every_writer(root: Path, monkeypatch) -> list:
    """Run each writer; answer what a caller can see of them."""
    monkeypatch.setattr(record, "_run_cannot_fire", lambda root_, run_id, caller=None: True)
    rd = _record(root)
    halted_run.write_halt_marker(rd, halted="tests_red", sizing_rel=SIZING)
    minted = _minted(root, "one")
    path = _path(root, minted, record.MINTED_SUFFIX)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "fired": "f1"}, payload)
    retired = record.withdraw(str(root), _minted(root, "two"), "enough", caller_session=OWNER)
    pending = record.withdraw(str(root), _spool(root, "three"), "enough")
    return [
        sorted(os.listdir(record.spool_dir(str(root)))),
        record.read_entry(path)[0]["fired"],
        (retired["state"], retired["withdrawn"], pending["state"], pending["withdrawn"]),
        sorted(os.listdir(_bound(root))),
    ]


def test_other_systems_get_no_line(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(halts_index, "_writes", lambda: False)
    _every_writer(tmp_path, monkeypatch)
    assert not _index(tmp_path).exists()


def test_an_index_that_cannot_be_written_changes_no_answer(tmp_path: Path, monkeypatch) -> None:
    plain, blocked = tmp_path / "plain", tmp_path / "blocked"
    _index(blocked).mkdir(parents=True)
    plain.mkdir()
    want = _every_writer(plain, monkeypatch)
    assert _every_writer(blocked, monkeypatch) == want
    assert _index(blocked).is_dir()
