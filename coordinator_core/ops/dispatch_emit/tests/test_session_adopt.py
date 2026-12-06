"""session_adopt.session_owned adopts only the submitter's own, peer-unclaimed, hash-matching paths."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import session_adopt
from coordinator_core.session import scope, touch_record

S = "sess-own"


@pytest.fixture
def repo(tmp_path):
    for name, text in (("a.py", "A = 1\n"), ("b.py", "B = 1\n"), ("c.py", "C = 1\n")):
        (tmp_path / name).write_text(text, encoding="utf-8", newline="\n")
    return tmp_path


def _own_hashes(monkeypatch, root: Path, **rel_to_hash):
    monkeypatch.setattr(
        touch_record, "last_seen_hashes",
        lambda sid, paths, r: {p: rel_to_hash.get(p) for p in paths} if sid == S else {},
    )


def _h(root: Path, rel: str):
    return touch_record.compute_content_hash(root / rel)


def _contest(monkeypatch, result):
    calls = []

    def fake(paths, sid, cwd=None):
        calls.append((list(paths), sid, cwd))
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(scope, "contested_by_live_peers", fake)
    return calls


def test_own_hash_unclaimed_paths_adopted_with_one_batched_contest_read(repo, monkeypatch):
    _own_hashes(monkeypatch, repo, **{"a.py": _h(repo, "a.py"), "b.py": _h(repo, "b.py")})
    calls = _contest(monkeypatch, {})
    assert session_adopt.session_owned(repo, S, ["a.py", "b.py"]) == ["a.py", "b.py"]
    assert calls == [(["a.py", "b.py"], S, str(repo))]


def test_peer_claimed_path_is_not_adopted_but_unclaimed_one_is(repo, monkeypatch):
    _own_hashes(monkeypatch, repo, **{"a.py": _h(repo, "a.py"), "b.py": _h(repo, "b.py")})
    _contest(monkeypatch, {"b.py": ["sess-peer"]})
    assert session_adopt.session_owned(repo, S, ["a.py", "b.py"]) == ["a.py"]


def test_stale_hash_path_is_not_adopted(repo, monkeypatch):
    _own_hashes(monkeypatch, repo, **{"a.py": "0" * 64, "b.py": _h(repo, "b.py")})
    _contest(monkeypatch, {})
    assert session_adopt.session_owned(repo, S, ["a.py", "b.py"]) == ["b.py"]


def test_path_never_touched_by_the_session_is_not_adopted(repo, monkeypatch):
    _own_hashes(monkeypatch, repo)
    _contest(monkeypatch, {})
    assert session_adopt.session_owned(repo, S, ["c.py"]) == []


def test_unreadable_file_is_not_adopted(repo, monkeypatch):
    _own_hashes(monkeypatch, repo, **{"gone.py": "f" * 64})
    _contest(monkeypatch, {})
    assert session_adopt.session_owned(repo, S, ["gone.py"]) == []


@pytest.mark.parametrize("sid", [None, ""])
def test_falsy_session_id_adopts_nothing(repo, monkeypatch, sid):
    _own_hashes(monkeypatch, repo, **{"a.py": _h(repo, "a.py")})
    calls = _contest(monkeypatch, {})
    assert session_adopt.session_owned(repo, sid, ["a.py"]) == []
    assert calls == []


@pytest.mark.parametrize("bad", [RuntimeError("sink unreadable"), None, ["a.py"], "x"])
def test_contest_read_that_raises_or_is_not_a_mapping_fails_closed(repo, monkeypatch, bad):
    _own_hashes(monkeypatch, repo, **{"a.py": _h(repo, "a.py"), "b.py": _h(repo, "b.py")})
    _contest(monkeypatch, bad)
    assert session_adopt.session_owned(repo, S, ["a.py", "b.py"]) == []


def test_own_stream_read_that_raises_fails_closed(repo, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("sink gone")

    monkeypatch.setattr(touch_record, "last_seen_hashes", boom)
    calls = _contest(monkeypatch, {})
    assert session_adopt.session_owned(repo, S, ["a.py"]) == []
    assert calls == []


def test_no_paths_skips_every_read(repo, monkeypatch):
    calls = _contest(monkeypatch, {})
    assert session_adopt.session_owned(repo, S, []) == []
    assert calls == []
