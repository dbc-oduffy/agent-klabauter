"""Tests for own_edit_journal: append, entries and replay onto HEAD."""
from __future__ import annotations

import json
import subprocess
import threading

import pytest

from coordinator_core.ops.dispatch_emit import own_edit_journal as j


def _head(lines: int = 12103) -> bytes:
    return "".join(f"line {i}\n" for i in range(lines)).encode()


def test_replay_applies_only_journaled_edits_on_large_input(tmp_path, monkeypatch):
    def no_spawn(*a, **k):
        raise AssertionError("spawned a process")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    head = _head()
    j.append(tmp_path, "a/b.py", "edit", "line 7000\n", "line 7000 changed\n")
    j.append(tmp_path, "a/b.py", "edit", "line 3\n", "line 3\nextra\n")
    got = j.entries(tmp_path)
    out = j.replay(head, got["a/b.py"])
    expected = head.replace(b"line 7000\n", b"line 7000 changed\n").replace(b"line 3\n", b"line 3\nextra\n", 1)
    assert out == expected
    assert out.count(b"\n") == head.count(b"\n") + 1


def test_missing_old_text_returns_none_naming_the_path(tmp_path):
    j.append(tmp_path, "x\\y.py", "edit", "absent text", "new")
    got = j.entries(tmp_path)
    assert list(got) == ["x/y.py"]
    assert j.replay(b"head\n", got["x/y.py"]) is None
    assert j.replay_path("x\\y.py", b"head\n", got["x/y.py"]) == (None, "x/y.py")
    assert j.replay_path("x/y.py", b"absent text\n", got["x/y.py"]) == (b"new\n", None)


def test_ambiguous_old_text_refuses_unless_replace_all(tmp_path):
    j.append(tmp_path, "p", "edit", "a", "b")
    assert j.replay(b"a a\n", j.entries(tmp_path)["p"]) is None
    j.append(tmp_path / "all", "p", "edit", "a", "b", replace_all=True)
    assert j.replay(b"a a\n", j.entries(tmp_path / "all")["p"]) == b"b b\n"


def test_empty_old_edit_never_applies(tmp_path):
    j.append(tmp_path, "p", "edit", "", "x")
    assert j.replay(b"abc\n", j.entries(tmp_path)["p"]) is None


def test_write_valid_first_or_for_absent_head_only(tmp_path):
    j.append(tmp_path, "p", "write", "ignored", "full\n")
    j.append(tmp_path, "p", "edit", "full", "FULL")
    ents = j.entries(tmp_path)["p"]
    assert ents[0]["old"] == ""
    assert j.replay(b"head\n", ents) == b"FULL\n"
    assert j.replay(None, ents) == b"FULL\n"
    late = [{"kind": "edit", "old": "head", "new": "h"}, {"kind": "write", "old": "", "new": "z"}]
    assert j.replay(b"head\n", late) is None
    assert j.replay(None, [{"kind": "write", "old": "", "new": "z"}, {"kind": "write", "old": "", "new": "q"}]) == b"q"


def test_edit_against_absent_head_refuses():
    assert j.replay(None, [{"kind": "edit", "old": "a", "new": "b"}]) is None


def test_crlf_head_replays_in_lf_form():
    out = j.replay(b"one\r\ntwo\r\n", [{"kind": "edit", "old": "one\r\n", "new": "uno\r\n"}])
    assert out == b"uno\ntwo\n"


def test_entries_skip_torn_lines_and_missing_journal(tmp_path):
    assert j.entries(tmp_path / "none") == {}
    j.append(tmp_path, "p", "edit", "a", "b")
    with open(j.journal_path(tmp_path), "ab") as fh:
        fh.write(b'{"path": "p", "kind"\n[1]\n')
    j.append(tmp_path, "p", "edit", "c", "d")
    assert [e["old"] for e in j.entries(tmp_path)["p"]] == ["a", "c"]


def test_append_leaves_a_written_own_delta_entry(tmp_path):
    from coordinator_core.ops.dispatch_emit import kept_work, own_delta_index

    j.append(tmp_path, "d\\p.py", "edit", "a", "b")
    j.append(tmp_path, "w.txt", "write", "", "full\n")

    got = own_delta_index.read(tmp_path)
    assert [(e.kind, e.blob, e.source) for e in got.entries_by_path["d/p.py"]] == [("written", None, "own_edit_journal.append")]
    assert [e.blob for e in got.entries_by_path["w.txt"]] == [kept_work.blob_sha(b"full\n")]


def test_append_survives_an_index_failure(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import own_delta_index

    def boom(*_a, **_k):
        raise OSError("disk")

    monkeypatch.setattr(own_delta_index, "append", boom)
    j.append(tmp_path, "p", "edit", "a", "b")
    assert [e["old"] for e in j.entries(tmp_path)["p"]] == ["a"]


def test_short_write_is_completed_and_the_line_is_whole(tmp_path, monkeypatch):
    from coordinator_core import atomic_append

    real_write = atomic_append.os.write
    sizes = []

    def short(fd, data):
        if not threading.current_thread().name.startswith("atomic-append-writer"):
            return real_write(fd, data)
        sizes.append(len(data))
        return real_write(fd, data[:1000])

    monkeypatch.setattr(atomic_append.os, "write", short)
    j.append(tmp_path, "p", "write", "", "x" * 5000)

    assert len(sizes) > 1
    assert [e["new"] for e in j.entries(tmp_path)["p"]] == ["x" * 5000]
    assert j.journal_path(tmp_path).read_bytes().endswith(b"\n")


def test_entries_reads_old_crlf_lines_beside_new_lf_lines(tmp_path):
    old = {"path": "p", "kind": "edit", "old": "a", "new": "b", "replace_all": False}
    j.journal_path(tmp_path).write_bytes((json.dumps(old) + "\r\n").encode())
    j.append(tmp_path, "p", "edit", "c", "d")

    assert [e["old"] for e in j.entries(tmp_path)["p"]] == ["a", "c"]
    assert j.journal_path(tmp_path).read_bytes().count(b"\r") == 1


def test_append_raises_when_the_journal_cannot_be_written(tmp_path):
    j.journal_path(tmp_path).mkdir()
    with pytest.raises(OSError):
        j.append(tmp_path, "p", "edit", "a", "b")


def test_append_rejects_unknown_kind(tmp_path):
    with pytest.raises(ValueError):
        j.append(tmp_path, "p", "delete", "a", "b")
    assert not j.journal_path(tmp_path).exists()


def test_no_entries_returns_head_unchanged():
    assert j.replay(b"x\n", []) == b"x\n"
