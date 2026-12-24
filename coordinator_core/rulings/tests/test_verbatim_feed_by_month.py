"""The PM verbatim feed lives in one file per month; the old single file is split without loss."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from coordinator_core.rulings import store

_REPO_FEED = Path(__file__).resolve().parents[3] / store.VERBATIM_FEED


def _line(rid, recorded, text="words"):
    return json.dumps({"id": rid, "pm_turn": "t", "scope": [], "text": text,
                       "status": "accepted", "recorded": recorded}, sort_keys=True)


def _old_feed(root, *lines):
    path = root / store.VERBATIM_FEED
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(ln.encode("utf-8") + b"\n" for ln in lines))
    return path


def _month(root, name):
    return root / store.VERBATIM_DIR / f"{name}.jsonl"


def _put(root, rid, recorded="2026-12-02", text="new words"):
    store.upsert_verbatim(root, verbatim_id=rid, pm_turn="t", text=text, recorded=recorded)


def _texts(root, **kw):
    return {r.id: r.text for r in store.load(root, **kw)}


from coordinator_core.session.declared_writes import collecting


def test_an_upsert_goes_to_its_month_and_an_id_never_appears_twice(tmp_path):
    _put(tmp_path, "a", "2026-11-25")
    _put(tmp_path, "a", "2026-12-02", "changed")
    assert _texts(tmp_path) == {"a": "changed"}
    assert _month(tmp_path, "2026-11").read_text(encoding="utf-8").count("\n") == 1
    assert not _month(tmp_path, "2026-12").exists()
    assert not (tmp_path / store.VERBATIM_FEED).exists()


def test_the_first_upsert_splits_a_copy_of_this_repos_feed(tmp_path):
    if not _REPO_FEED.is_file():
        pytest.skip("this repo's feed is already split")
    before_bytes = _REPO_FEED.read_bytes()
    feed = tmp_path / store.VERBATIM_FEED
    feed.parent.mkdir(parents=True)
    shutil.copyfile(_REPO_FEED, feed)
    before = _texts(tmp_path)
    _put(tmp_path, "added", "2026-12-22")
    assert not feed.exists()
    assert _texts(tmp_path) == {**before, "added": "new words"}
    split = [ln for p in (tmp_path / store.VERBATIM_DIR).glob("*.jsonl") for ln in p.read_bytes().split(b"\n") if ln]
    assert set(ln for ln in before_bytes.split(b"\n") if ln.strip()) <= set(split)
    assert _REPO_FEED.read_bytes() == before_bytes


def test_split_keeps_undated_and_unparseable_lines(tmp_path):
    odd = json.dumps({"id": "u", "pm_turn": "t", "text": "no date", "scope": []})
    _old_feed(tmp_path, _line("a", "2026-11-01"), odd, "not json")
    _put(tmp_path, "b")
    assert _month(tmp_path, "undated").read_bytes() == odd.encode() + b"\nnot json\n"
    assert set(_texts(tmp_path)) == {"a", "u", "b"}
    assert set(_texts(tmp_path, verbatim_months=1)) == {"u", "b"}
    assert any(p["id"] == "undated.jsonl:2" for p in store.scan(tmp_path)[1])


def test_newest_months_count_old_file_records_by_their_own_month(tmp_path):
    _put(tmp_path, "oct", "2026-10-01")
    _old_feed(tmp_path, _line("nov", "2026-11-01"), _line("sep", "2026-09-01"))
    assert set(_texts(tmp_path, verbatim_months=2)) == {"nov", "oct"}
    assert set(_texts(tmp_path)) == {"nov", "oct", "sep"}


def test_a_differing_old_row_wins_unless_the_month_row_is_newer(tmp_path):
    _put(tmp_path, "a", text="month words")
    _put(tmp_path, "n", "2026-12-09", "newer month words")
    _old_feed(tmp_path, _line("a", "2026-12-02", "revised words"), _line("n", "2026-12-02", "older words"))
    expected = {"a": "revised words", "n": "newer month words"}
    assert _texts(tmp_path) == expected
    _put(tmp_path, "b")
    assert {k: _texts(tmp_path)[k] for k in expected} == expected
    assert not (tmp_path / store.VERBATIM_FEED).exists()
    lost = (tmp_path / store.SUPERSEDED_FILE).read_text(encoding="utf-8")
    assert "month words" in lost and "older words" in lost


def test_a_crash_between_writing_and_deleting_loses_nothing(tmp_path, monkeypatch):
    feed = _old_feed(tmp_path, _line("a", "2026-11-01"), "not json")
    real = Path.unlink

    def crash(self, *a, **kw):
        if self.name == "_verbatims.jsonl":
            raise OSError("crash")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", crash)
    with pytest.raises(OSError):
        _put(tmp_path, "b")
    monkeypatch.undo()
    assert feed.exists() and set(_texts(tmp_path)) == {"a"}
    _put(tmp_path, "b")
    assert not feed.exists() and set(_texts(tmp_path)) == {"a", "b"}
    assert _month(tmp_path, "undated").read_bytes() == b"not json\n"
    assert _month(tmp_path, "2026-11").read_bytes().count(b"\n") == 1


def test_a_line_that_arrives_during_the_split_moves_too(tmp_path, monkeypatch):
    feed = _old_feed(tmp_path, _line("a", "2026-11-01"))
    real = store._move_lines

    def move_then_append(root, lines):
        real(root, lines)
        if len(lines) == 1:
            with open(feed, "ab") as fh:
                fh.write(_line("late", "2026-11-02").encode() + b"\n")

    monkeypatch.setattr(store, "_move_lines", move_then_append)
    _put(tmp_path, "b")
    assert not feed.exists()
    assert set(_texts(tmp_path)) == {"a", "late", "b"}


def test_a_change_in_any_month_file_moves_the_state_signature(tmp_path):
    _put(tmp_path, "a", "2026-11-01")
    first = store.state_signature(tmp_path)
    _put(tmp_path, "b", "2026-12-01")
    second = store.state_signature(tmp_path)
    _put(tmp_path, "a", "2026-11-01", "longer words than before")
    assert len({first, second, store.state_signature(tmp_path)}) == 3


def test_a_month_file_over_the_read_cap_is_reported_not_cut(tmp_path, monkeypatch):
    _put(tmp_path, "a", "2026-11-01")
    _put(tmp_path, "b", "2026-12-01")
    size = _month(tmp_path, "2026-11").stat().st_size
    monkeypatch.setattr(store, "_VERBATIM_MAX_BYTES", size - 1)
    monkeypatch.setattr(store, "_VERBATIM_CACHE", {})
    rulings, problems = store.scan(tmp_path)
    assert [r.id for r in rulings] == []
    assert {p["id"] for p in problems} == {"2026-11.jsonl", "2026-12.jsonl"}
    monkeypatch.setattr(store, "_VERBATIM_MAX_BYTES", size)
    monkeypatch.setattr(store, "_VERBATIM_CACHE", {})
    assert [r.id for r in store.load(tmp_path)] == ["a", "b"]


def test_split_declares_the_month_files_and_the_deleted_old_feed(tmp_path):
    old = tmp_path / store.VERBATIM_FEED
    old.parent.mkdir(parents=True)
    old.write_text('{"id": "a", "recorded": "2026-01-02", "text": "t", "pm_turn": "p"}\n', encoding="utf-8")
    with collecting() as declared:
        store.upsert_verbatim(tmp_path, verbatim_id="b", pm_turn="p", text="t", recorded="2026-02-03")
    names = {Path(p).name for p in declared}
    assert {"_verbatims.jsonl", "2026-01.jsonl", "2026-02.jsonl"} <= names
