"""review.reverify attributes a co-tenant hunk in a file past the merge line cap, and honours a revise ruling only for reds the run's own hunks never touched."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.git.own_delta_merge import MAX_MERGE_LINES, apply_own_delta
from coordinator_core.testing import git_setup
from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops.dispatch_emit import review_edit_source, review_edits, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.session.machinery_paths import share_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runR"
SESSION = "sess-hunk-foreign"
PREFIX = "prep-hunk-foreign"
TRACE = "E   AttributeError: module 'pkg.b' has no attribute '_CACHE'"

OWN = "pkg/a.py"
CODE_B = "pkg/b.py"
SHARED = "tests/test_shared.py"

FOREIGN_NODE = f"{SHARED}::test_foreign_cache"
FOREIGN_NODE_TWO = f"{SHARED}::test_foreign_cache_again"
OWN_BREAK_NODE = f"{SHARED}::test_own_break"
OWN_ADDED_NODE = f"{SHARED}::test_run_added"

PAD = "".join(f"# pad {i}\n" for i in range(MAX_MERGE_LINES + 600))
SHARED_HEAD = f"from pkg import a, b\n\n\ndef test_own_break():\n    assert a.A == 1\n\n\n{PAD}"
SHARED_OWN = SHARED_HEAD.replace("\n\n\n# pad 0", "\n\n\ndef test_run_added():\n    assert a.A\n\n\n# pad 0", 1)
SHARED_BOTH = (
    SHARED_OWN
    + "\n\ndef test_foreign_cache():\n    assert b._CACHE == {}\n"
    + "\n\ndef test_foreign_cache_again():\n    assert b._CACHE == {}\n"
)


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, **no_console_creationflags(),
    ).stdout.decode("utf-8")


def _put(root, rel, data):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Run R wrote pkg/a.py and its own hunks of tests/test_shared.py (a file over the merge line cap); a co-tenant
    added two tests to the same file that need pkg/b.py's _CACHE, which HEAD lacks."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    for rel, data in {
        "coordinator.local.md": f'---\ntargeted_test_python: "{sys.executable}"\n---\n'.encode(),
        "conftest.py": b"", "pkg/__init__.py": b"", OWN: b"A = 1\n", CODE_B: b"B = 1\n", SHARED: SHARED_HEAD,
    }.items():
        _put(root, rel, data)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    head = _git(root, "rev-parse", "HEAD").strip()
    record = root / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    baseline = {rel: _git(root, "rev-parse", f"HEAD:{rel}").strip() for rel in (OWN, SHARED)}
    (record / "manifest.json").write_text(
        json.dumps({"write_baseline": baseline, "review_declared_paths": [OWN, SHARED]}), encoding="utf-8",
    )
    _put(root, OWN, b"A = 2\n")
    _put(root, SHARED, SHARED_OWN)
    run_write_prints.record(root, RUN, [OWN, SHARED])
    _put(root, CODE_B, b"B = 1\n_CACHE = {1: 1}\n")
    _put(root, SHARED, SHARED_BOTH)

    seen = {rel: (root / rel).read_bytes() for rel in (OWN, SHARED)}
    snap = Path(share_dir(str(root), SESSION)) / f"{PREFIX}.pre-review"
    snap.mkdir(parents=True)
    for data in seen.values():
        (snap / _sha(data)).write_bytes(data)
    (snap / "manifest.json").write_text(
        json.dumps({
            "base": head, "recorded_at": "2026-11-29T00:00:00Z", "paths": list(seen),
            "files": {rel: _sha(data) for rel, data in seen.items()},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {})
    monkeypatch.setattr(review_edit_source, "session_agent_writes", lambda *_a, **_k: {})
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {})
    monkeypatch.setattr(rr, "declare_write", lambda _p: None)
    monkeypatch.setattr(rr, "_measure_at_base", lambda _root, _manifest, _base, _prior, nodes: (set(), set(nodes), None))
    return root, head


def _reverify(world, nodes, **extra):
    root, head = world
    return rr.review_reverify(
        root, base=head, slice_prefix=PREFIX, session_id=SESSION, failing=list(nodes),
        run_id=RUN, failing_output={n: TRACE for n in nodes}, **extra,
    )


def _unmeasured(monkeypatch):
    monkeypatch.setattr(rr, "_foreign_only_red", lambda *_a, **_k: ({}, {}))
    monkeypatch.setattr(rr, "_rerun_alone", lambda *_a, **_k: [])


def test_the_fixture_file_is_past_the_merge_line_cap():
    assert len(SHARED_BOTH.splitlines()) > MAX_MERGE_LINES


def test_a_foreign_hunk_red_in_a_file_past_the_merge_cap_is_foreign_red(world):
    out = _reverify(world, [FOREIGN_NODE, FOREIGN_NODE_TWO])

    assert out["error"] is None
    assert set(out["foreign_red"]) == {FOREIGN_NODE, FOREIGN_NODE_TWO}
    assert out["unattributed"] == []
    assert out["owned_red"] == []


def test_an_own_red_in_the_same_oversize_file_still_blocks(world):
    out = _reverify(world, [FOREIGN_NODE, OWN_BREAK_NODE])

    assert set(out["foreign_red"]) == {FOREIGN_NODE}
    assert OWN_BREAK_NODE not in out["foreign_red"]
    assert OWN_BREAK_NODE not in out["sibling_owned"]


def test_a_collision_with_head_still_classes_nothing_past_the_cap():
    own = b"x\n" * (MAX_MERGE_LINES + 5)
    post = own.replace(b"x\n", b"y\n", 1)
    head = own.replace(b"x\n", b"z\n", 1)

    assert apply_own_delta(own, post, head) is None
    assert rr._merge_foreign_delta(own, post, head) is None


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_a_merge_the_shared_rule_cannot_decide_is_never_guessed_past_the_cap(eol):
    tail = [f"# pad {i}{eol}" for i in range(MAX_MERGE_LINES + 100)]
    core = [f"{t}{eol}" if t else eol for t in ("x", "z", "y", "y", "x", "x")]
    post = core + [f"z{eol}", f"x{eol}"]
    head = core + [f"z{eol}", eol]
    own, run, tip = ("".join(c + tail).encode() for c in (core, post, head))

    assert apply_own_delta(own, run, tip) is None
    assert rr._merge_foreign_delta(own, run, tip) is None


def test_a_hunk_already_in_shifted_context_past_the_cap_is_applied_once():
    tail = [f"# pad {i}\n" for i in range(MAX_MERGE_LINES + 100)]
    fn = ["def f():\n", "    x = 1\n", "    return x\n"]
    own = "".join(["a\n", "\n", "b\n"] + tail).encode()
    run = "".join(["a\n", "\n"] + fn + ["\n", "b\n"] + tail).encode()
    tip = "".join(["a2\n", "\n"] + fn + ["\n", "b\n"] + tail).encode()

    assert rr._merge_foreign_delta(own, run, tip) == tip


def test_the_uncapped_merge_applies_a_foreign_hunk_onto_head():
    head = "".join(f"line {i}\n" for i in range(MAX_MERGE_LINES + 50)).encode()
    own = head.replace(b"line 5\n", b"own five\n", 1)
    post = own.replace(b"line 2040\n", b"foreign 2040\n", 1)

    assert apply_own_delta(own, post, head) == head.replace(b"line 2040\n", b"foreign 2040\n", 1)
    assert rr._merge_foreign_delta(own, post, head) == head.replace(b"line 2040\n", b"foreign 2040\n", 1)


def test_a_ruled_node_the_runs_hunks_never_touched_lands_sibling_owned(world, monkeypatch):
    _unmeasured(monkeypatch)

    out = _reverify(world, [FOREIGN_NODE], ruled_foreign={FOREIGN_NODE: "run8f29c8"})

    assert out["sibling_owned"] == [FOREIGN_NODE]
    assert FOREIGN_NODE not in out["unattributed"]


def test_a_ruled_node_the_runs_own_hunks_touch_stays_blocking(world, monkeypatch):
    _unmeasured(monkeypatch)

    out = _reverify(world, [OWN_ADDED_NODE], ruled_foreign={OWN_ADDED_NODE: ""})

    assert OWN_ADDED_NODE not in out["sibling_owned"]
    assert OWN_ADDED_NODE in out["unattributed"]


def test_an_unruled_red_without_a_measure_stays_blocking(world, monkeypatch):
    _unmeasured(monkeypatch)

    out = _reverify(world, [FOREIGN_NODE])

    assert out["sibling_owned"] == []
    assert FOREIGN_NODE in out["unattributed"]


def test_revise_notes_are_parsed_into_the_ruling(world, monkeypatch):
    _unmeasured(monkeypatch)
    note = f"{FOREIGN_NODE} is sibling_owned (run 8f29c8's hunk)"

    out = _reverify(world, [FOREIGN_NODE, OWN_ADDED_NODE], revise_notes=[note])

    assert out["sibling_owned"] == [FOREIGN_NODE]
    assert OWN_ADDED_NODE in out["unattributed"]


def test_a_retracted_revise_note_rules_nothing(world, monkeypatch):
    _unmeasured(monkeypatch)
    note = {"note": f"{FOREIGN_NODE} is sibling_owned", "retracted": True}

    out = _reverify(world, [FOREIGN_NODE], revise_notes=[note])

    assert out["sibling_owned"] == []
    assert FOREIGN_NODE in out["unattributed"]
