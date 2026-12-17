"""`landed_names_gate` parses each distinct blob once, caches by git blob sha, stays inside the DR-344
process budget on a large module, and `warm.request_status` answers from the ack journal."""

from __future__ import annotations

import ast
import hashlib
import time
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_gates, landed_names

BASE = {"pkg/__init__.py": "", "pkg/idx.py": "def add_run(): ...\n"}
_NAMES = 400
_FILLER = 12000


def _big_module() -> str:
    filler = "".join(f"def filler_{i}(a, b):\n    return [a, b, {i}]\n\n" for i in range(_FILLER // 3))
    calls = "".join(f"    idx.add_run()  # use {i}\n" for i in range(_NAMES))
    return f"from pkg import idx\n\n{filler}def use():\n{calls}"


@pytest.fixture(autouse=True)
def _fresh_cache():
    landed_names._PARSE_CACHE.clear()
    yield
    landed_names._PARSE_CACHE.clear()


def _fixture(tmp_path: Path):
    landed = {**BASE, "pkg/big.py": _big_module()}
    for rel, text in landed.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    enc = {k: v.encode("utf-8") for k, v in landed.items()}
    return enc.get


def _count_parses(monkeypatch) -> list:
    calls: list = []
    real = ast.parse

    def counting(source, *a, **k):
        calls.append(len(source))
        return real(source, *a, **k)

    monkeypatch.setattr(landed_names.ast, "parse", counting)
    return calls


def test_the_gate_parses_one_blob_once_then_zero_times_on_a_repeat_call(tmp_path, monkeypatch):
    read = _fixture(tmp_path)
    calls = _count_parses(monkeypatch)

    first = commit_gates.landed_names_gate(tmp_path, ["pkg/big.py"], read)
    assert first.passed and not first.diagnostics
    # big.py is parsed once for check_file; idx.py once for its bindings; the worktree copy shares idx's blob.
    assert len(calls) == 2, calls

    again = commit_gates.landed_names_gate(tmp_path, ["pkg/big.py"], read)
    assert again.passed
    assert len(calls) == 2, calls


def test_the_gate_stays_inside_the_process_budget_on_a_large_module(tmp_path):
    read = _fixture(tmp_path)
    commit_gates.landed_names_gate(tmp_path, ["pkg/big.py"], read)  # warm the import path
    landed_names._PARSE_CACHE.clear()
    start = time.process_time()
    outcome = commit_gates.landed_names_gate(tmp_path, ["pkg/big.py"], read)
    elapsed = time.process_time() - start
    assert outcome.passed
    assert elapsed < 0.5, elapsed


def test_a_changed_blob_is_parsed_again_and_the_cache_is_keyed_by_git_blob_sha():
    data = b"X = 1\n"
    expect = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    assert landed_names.blob_sha(data) == expect
    landed_names.parse_blob(data)
    assert expect in landed_names._PARSE_CACHE
    assert landed_names.parse_blob(data) is landed_names.parse_blob(data)
    assert landed_names.parse_blob(b"X = 2\n") is not landed_names.parse_blob(data)


def test_a_syntax_error_blob_is_cached_as_unparseable():
    assert landed_names.parse_blob(b"def (:\n").tree is None
    assert len(landed_names._PARSE_CACHE) == 1


def test_the_cache_is_bounded():
    for i in range(landed_names.PARSE_CACHE_MAX_ENTRIES + 10):
        landed_names.parse_blob(f"X = {i}\n".encode())
    assert len(landed_names._PARSE_CACHE) == landed_names.PARSE_CACHE_MAX_ENTRIES


def test_the_gate_still_refuses_a_worktree_only_name_through_the_cache(tmp_path):
    read = _fixture(tmp_path)
    (tmp_path / "pkg/idx.py").write_text("def add_run(): ...\ndef record_claim(): ...\n", encoding="utf-8")
    landed = {**BASE, "pkg/caller.py": "from pkg import idx\nidx.record_claim()\n"}
    (tmp_path / "pkg/caller.py").write_text(landed["pkg/caller.py"], encoding="utf-8")
    out = commit_gates.landed_names_gate(tmp_path, ["pkg/caller.py"], {k: v.encode() for k, v in landed.items()}.get)
    assert not out.passed
    assert out.diagnostics == ["pkg/caller.py:2: names pkg.idx.record_claim, which exists only uncommitted"]
    assert read("pkg/big.py")  # fixture untouched


# ---- warm.request_status: the in-flight key is knowable -----------------------------------------


def _journal(tmp_path, monkeypatch):
    from coordinator_core.warm import breadcrumb, dispatch_ack, engine_root

    svc = tmp_path / "svc"
    monkeypatch.setattr(engine_root, "current_engine_clone", lambda: tmp_path)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda _root=None: svc)
    return dispatch_ack, dispatch_ack.journal_dir_under(svc)


def test_request_status_for_an_in_flight_key_is_not_unknowable(tmp_path, monkeypatch):
    import coordinator_core.ops.warm_request_status as wrs

    dispatch_ack, journal = _journal(tmp_path, monkeypatch)
    key = dispatch_ack.mint_key()
    assert dispatch_ack.record_pool_intent(journal, key, "dispatch.land_run", repo_root=tmp_path, head="abc")

    answer = wrs._warm_request_status({"key": key}, repo_root=None)

    assert answer["state"] == "executing"
    assert answer["engine_pid"] is not None


def test_request_status_for_a_finished_key_answers_finished(tmp_path, monkeypatch):
    import coordinator_core.ops.warm_request_status as wrs

    dispatch_ack, journal = _journal(tmp_path, monkeypatch)
    key = dispatch_ack.mint_key()
    dispatch_ack.record_pool_intent(journal, key, "dispatch.land_run", repo_root=tmp_path, head="abc")
    dispatch_ack.record_outcome(journal, key, "result", result={"ok": True})

    answer = wrs._warm_request_status({"key": key}, repo_root=None)

    assert answer["state"] == "finished" and answer["outcome"] == "result"


def test_request_status_with_no_record_stays_unknowable_and_says_why(tmp_path, monkeypatch):
    import coordinator_core.ops.warm_request_status as wrs

    dispatch_ack, journal = _journal(tmp_path, monkeypatch)

    answer = wrs._warm_request_status({"key": dispatch_ack.mint_key()}, repo_root=None)

    assert answer["state"] == "unknowable" and answer["reason"] == "no-resident-engine"
    assert "no journal record" in answer["detail"]
