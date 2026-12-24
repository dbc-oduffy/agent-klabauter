"""Live runs' write claims are selected by the asked paths; every run that can claim one is still weighed."""

from __future__ import annotations

import builtins
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.git import call_io_scope
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import halted_withheld_index, land_deadline, run_token, sibling_claims
from coordinator_core.session import core as session_core
from coordinator_core.session import touch_record

SELF = "5e1f0000-0000-4000-8000-0000000000c1"
PEER = "5e1f0000-0000-4000-8000-0000000000c2"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(touch_record, "session_live", lambda sid, cwd=None: True)
    for sid in (SELF, PEER):
        session_core.init(sid, cwd=str(root))
    monkeypatch.root = root
    return root


def _stamped(tag: str, age_secs: int = 60) -> str:
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - age_secs))}-{tag}"


def _live(repo: Path, tag: str, writes, *, age_secs: int = 60) -> str:
    run_id = _stamped(tag, age_secs)
    run_token.mint(repo, run_id, "scratch/x.js", session_id=PEER)
    rdir = repo / "state" / "warp" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    text = writes if isinstance(writes, str) else json.dumps({"rows": [{"id": "C1", "writes": list(writes)}]})
    (rdir / "manifest.json").write_text(text, encoding="utf-8")
    return run_id


def _index(repo: Path, *run_ids: str) -> None:
    halted_withheld_index.record_claims(repo, run_ids)


def _claims(repo: Path, *paths: str):
    return wrd.live_run_write_claims(repo, list(paths), exclude_session=SELF, cwd=str(repo))


def _opened(monkeypatch, fn) -> tuple:
    """`(result, opened paths)` of `fn()`."""
    seen: list = []
    run_token.held_run_ids(monkeypatch.root)  # the once-per-process pointer reconcile lists every token
    halted_withheld_index.entries(monkeypatch.root)  # the once-per-repo index build reads every marker
    real_open, real_io = builtins.open, io.open
    real_read = call_io_scope.read_bytes

    def note(file):
        if isinstance(file, (str, os.PathLike)):
            seen.append(os.fspath(file))

    with monkeypatch.context() as m:
        m.setattr(builtins, "open", lambda f, *a, **k: (note(f), real_open(f, *a, **k))[1])
        m.setattr(io, "open", lambda f, *a, **k: (note(f), real_io(f, *a, **k))[1])
        m.setattr(call_io_scope, "read_bytes", lambda p, *a, **k: (note(p), real_read(p, *a, **k))[1])
        result = fn()
    return result, seen


def test_an_indexed_young_run_naming_no_asked_path_has_no_record_opened(repo, monkeypatch):
    other = _live(repo, "aaaaaa", ["other/x.py"])
    mine = _live(repo, "bbbbbb", ["src/a.py"])
    _index(repo, other, mine)
    result, seen = _opened(monkeypatch, lambda: _claims(repo, "src/a.py"))
    assert result == {"src/a.py": [PEER]}
    assert [p for p in seen if other in p] == []
    assert any(mine in p for p in seen)


def test_exact_and_directory_prefix_claims_are_still_returned(repo):
    exact = _live(repo, "aaaaaa", ["src/a.py"])
    run_dir = repo / "scratch" / "warp" / _live(repo, "bbbbbb", [])
    run_dir.mkdir(parents=True)
    (run_dir / "commit-request.txt").write_text("unused", encoding="utf-8")
    _index(repo, exact)
    assert _claims(repo, "src/a.py", "src/b.py") == {"src/a.py": [PEER]}


def test_a_prefix_row_keeps_the_run(repo, monkeypatch):
    run_id = _live(repo, "aaaaaa", [])
    monkeypatch.setattr(wrd, "_manifest_declared", lambda rid, root: ((), ("pkg",), False) if rid == run_id else ((), (), False))
    _index(repo, run_id)
    assert _claims(repo, "pkg/deep/m.py") == {"pkg/deep/m.py": [PEER]}
    assert _claims(repo, "pkgx/m.py") == {}


def test_an_unindexed_run_is_read_and_a_second_process_opens_nothing_for_it(repo, monkeypatch):
    claiming = _live(repo, "aaaaaa", ["src/a.py"])
    other = _live(repo, "bbbbbb", ["other/x.py"])
    assert _claims(repo, "src/a.py") == {"src/a.py": [PEER]}
    assert claiming != other
    script = (
        "import builtins, io, json, os, sys\n"
        "seen = []\n"
        "for mod in (builtins, io):\n"
        "    real = mod.open\n"
        "    mod.open = lambda f, *a, _r=real, **k: (seen.append(str(f)), _r(f, *a, **k))[1]\n"
        "from coordinator_core.ops import warp_run_deliverable as wrd\n"
        "from coordinator_core.session import touch_record\n"
        "touch_record.session_live = lambda sid, cwd=None: True\n"
        "from coordinator_core.ops.dispatch_emit import run_token\n"
        "run_token.held_run_ids(sys.argv[1])\n"
        "seen.clear()\n"
        "got = wrd.live_run_write_claims(sys.argv[1], ['src/a.py'], exclude_session=sys.argv[2], cwd=sys.argv[1])\n"
        "print(json.dumps([got, [p for p in seen if sys.argv[3] in p]]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, str(repo), SELF, other],
        capture_output=True, text=True, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        cwd=str(Path(wrd.__file__).resolve().parents[2]),
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.splitlines()[-1]) == [{"src/a.py": [PEER]}, []]


def test_a_rewritten_manifest_invalidates_the_row(repo):
    run_id = _live(repo, "aaaaaa", ["other/x.py"])
    _index(repo, run_id)
    assert _claims(repo, "src/a.py") == {}
    (repo / "state" / "warp" / run_id / "manifest.json").write_text(
        json.dumps({"rows": [{"writes": ["src/a.py", "other/x.py"]}]}), encoding="utf-8",
    )
    assert _claims(repo, "src/a.py") == {"src/a.py": [PEER]}


def test_an_unreadable_declaration_still_answers_none(repo):
    run_id = _live(repo, "aaaaaa", "{not json")
    _index(repo, run_id)
    assert _claims(repo, "src/a.py") is None


def test_a_second_call_in_one_land_scope_is_not_answered_from_the_narrowed_view(repo):
    _index(repo, _live(repo, "aaaaaa", ["src/a.py"]), _live(repo, "bbbbbb", ["src/b.py"]))
    with land_deadline.scope(time.monotonic() + 30):
        assert _claims(repo, "src/a.py") == {"src/a.py": [PEER]}
        assert _claims(repo, "src/b.py") == {"src/b.py": [PEER]}


def test_an_abandoned_run_past_the_wall_timeout_is_still_halted_by_a_landing(repo, monkeypatch):
    run_id = _live(repo, "aaaaaa", ["other/x.py"], age_secs=wrd.RUN_WALL_TIMEOUT_SECONDS + 600)
    _index(repo, run_id)
    halted: list = []
    monkeypatch.setattr(wrd, "_past_wall_timeout", lambda root, rid, now=None: 15000.0 if rid == run_id else None)
    monkeypatch.setattr(wrd, "_halt_wall_timeout", lambda root, rid, elapsed: halted.append(rid))
    assert _claims(repo, "src/a.py") == {}
    assert halted == [run_id]


def test_unlanded_lists_the_claiming_run_and_opens_no_token_of_the_other(repo, monkeypatch):
    other = _live(repo, "aaaaaa", ["other/x.py"])
    mine = _live(repo, "bbbbbb", ["src/a.py"])
    _index(repo, other, mine)
    reads: list = []
    real = run_token.read_cached
    monkeypatch.setattr(run_token, "read_cached", lambda p, *a, **k: (reads.append(str(p)), real(p, *a, **k))[1])
    result, seen = _opened(monkeypatch, lambda: sibling_claims._unlanded_run_ids(repo, "ask-own", landing=["src/a.py"]))
    assert result == [mine]
    assert [p for p in (*reads, *seen) if other in p] == []


def test_unlanded_derives_the_row_of_an_unindexed_live_run(repo):
    other = _live(repo, "aaaaaa", ["other/x.py"])
    mine = _live(repo, "bbbbbb", ["src/a.py"])
    assert sibling_claims._unlanded_run_ids(repo, "ask-own", landing=["src/a.py"]) == [mine]
    assert halted_withheld_index.claim_get(repo, other) is not None
    assert sibling_claims._unlanded_run_ids(repo, "ask-own") == sorted((other, mine))


def test_the_directory_arm_keeps_a_run_naming_any_file_or_extra_under_a_landing_directory(repo):
    named = _live(repo, "aaaaaa", ["src/zzz.py"])
    extra = _live(repo, "bbbbbb", json.dumps({"rows": [{"writes": ["other/x.py"]}], "review_declared_paths": ["src/r.py"]}))
    away = _live(repo, "cccccc", ["other/y.py"])
    _index(repo, named, extra, away)
    got = sibling_claims._unlanded_run_ids(repo, "ask-own", landing=["src"], by_dir=True)
    assert got == sorted((named, extra))
    assert sibling_claims._unlanded_run_ids(repo, "ask-own", landing=["src/r.py"]) == [extra]
