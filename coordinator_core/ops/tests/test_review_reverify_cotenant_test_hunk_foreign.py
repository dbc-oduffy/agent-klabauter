"""review.reverify classes a red that persists at HEAD-plus-foreign-only as foreign_red, and never hides a red the run's own delta causes."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import review_reverify as rr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import review_edit_source, review_edits, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.self_correction import classify_reds
from coordinator_core.session.machinery_paths import share_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runR"
SESSION = "sess-cotenant"
PREFIX = "prep-cotenant"
TRACE = "E   AttributeError: module 'pkg.b' has no attribute '_CACHE'"

OWN = "pkg/a.py"
CODE_B = "pkg/b.py"
TEST_B = "tests/test_b.py"
SHARED = "tests/test_shared.py"

COTENANT_NODE = f"{TEST_B}::test_cache_is_empty"
FOREIGN_HUNK_NODE = f"{SHARED}::test_foreign_cache"
OWN_BREAK_NODE = f"{SHARED}::test_own_break"

TEST_B_HEAD = b"def test_b_head():\n    assert True\n"
TEST_B_DIRTY = TEST_B_HEAD + b"\n\ndef test_cache_is_empty():\n    from pkg import b\n\n    assert b._CACHE == {}\n"
PAD = "".join(f"# pad {i}\n" for i in range(12))
SHARED_HEAD = f"from pkg import a, b\n\n\ndef test_own_break():\n    assert a.A == 1\n\n\n{PAD}"
SHARED_OWN = SHARED_HEAD.replace("\n\n\n# pad 0", "\n\n\ndef test_run_added():\n    assert a.A\n\n\n# pad 0", 1)
SHARED_BOTH = SHARED_OWN + "\n\ndef test_foreign_cache():\n    assert b._CACHE == {}\n"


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
    """Run R wrote pkg/a.py and its own hunk of tests/test_shared.py; a co-tenant, unattributed, dirtied pkg/b.py
    (defines _CACHE), tests/test_b.py and tests/test_shared.py (use it)."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    for rel, data in {
        "coordinator.local.md": f'---\ntargeted_test_python: "{sys.executable}"\n---\n'.encode(),
        "conftest.py": b"", "pkg/__init__.py": b"", OWN: b"A = 1\n", CODE_B: b"B = 1\n", TEST_B: TEST_B_HEAD, SHARED: SHARED_HEAD,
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
    _put(root, TEST_B, TEST_B_DIRTY)
    _put(root, SHARED, SHARED_BOTH)

    seen = {rel: (root / rel).read_bytes() for rel in (OWN, TEST_B, SHARED)}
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


def _reverify(world, nodes):
    root, head = world
    return rr.review_reverify(
        root, base=head, slice_prefix=PREFIX, session_id=SESSION, failing=list(nodes),
        run_id=RUN, failing_output={n: TRACE for n in nodes},
    )


def _split(out, nodes):
    return classify_reds(
        nodes, [OWN, SHARED, TEST_B], pre_existing=out["pre_existing"], reverted=out["reverted"],
        passed_at_base=out["passed_at_base"], foreign_red=out["foreign_red"],
    )


def test_a_red_in_a_file_the_run_never_wrote_that_fails_at_head_plus_foreign_only_is_foreign_red(world):
    out = _reverify(world, [COTENANT_NODE])

    assert out["error"] is None
    assert COTENANT_NODE in out["foreign_red"]
    assert COTENANT_NODE not in out["owned_red"]
    assert COTENANT_NODE not in out["unattributed"]
    assert COTENANT_NODE in _split(out, [COTENANT_NODE]).foreign
    assert COTENANT_NODE not in _split(out, [COTENANT_NODE]).owned


def test_a_foreign_hunk_red_in_a_file_the_run_wrote_that_persists_at_head_plus_foreign_only_is_foreign_red(world):
    root, _head = world
    own_blob = rr._written_print(root, RUN, SHARED).decode("utf-8")
    assert "test_run_added" in own_blob and "test_foreign_cache" not in own_blob

    out = _reverify(world, [FOREIGN_HUNK_NODE])

    assert FOREIGN_HUNK_NODE in out["foreign_red"]
    assert FOREIGN_HUNK_NODE not in out["owned_red"]
    assert FOREIGN_HUNK_NODE not in _split(out, [FOREIGN_HUNK_NODE]).owned
    assert out["reverted"] == []


def test_a_red_that_passes_at_head_plus_foreign_only_stays_out_of_foreign_red(world):
    out = _reverify(world, [OWN_BREAK_NODE])

    assert OWN_BREAK_NODE not in out["foreign_red"]
    assert OWN_BREAK_NODE in _split(out, [OWN_BREAK_NODE]).owned


def test_an_unresolved_foreign_pin_classes_nothing_and_runs_no_export(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.interpreter_pin import InterpreterPinDefect, TargetedPython

    def defect(root):
        raise InterpreterPinDefect(root, TargetedPython(None, "none", None))

    monkeypatch.setattr(cov, "_gate_python", defect)
    monkeypatch.setattr(cov, "run_in_export", lambda *a, **k: pytest.fail("ran an export"))
    assert rr._red_at_foreign_only(tmp_path, {COTENANT_NODE: TEST_B}, {TEST_B: TEST_B_DIRTY}) == set()


def test_the_foreign_hunk_red_and_the_own_break_in_one_file_are_classed_apart(world):
    out = _reverify(world, [FOREIGN_HUNK_NODE, OWN_BREAK_NODE])

    assert set(out["foreign_red"]) == {FOREIGN_HUNK_NODE}
    assert _split(out, [FOREIGN_HUNK_NODE, OWN_BREAK_NODE]).owned == (OWN_BREAK_NODE,)
