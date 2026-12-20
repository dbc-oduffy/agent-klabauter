"""Tests for in_run_widen: classifier, resize verdict, run record, JS parity."""

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import in_run_widen as w
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

ROOT = "/repo"


def _reply(value) -> str:
    return f"BLOCKED: footprint mismatch\nROW-LOCAL-BLOCK: {value}\n"


@pytest.mark.parametrize(
    "old,new,expected",
    [
        ("S", "L", "continue"),
        ("M", "XL", "continue"),
        ("XS", "L", "continue"),
        ("XL", "XXL", "continue"),
        ("XS", "XL", "flag"),
        ("S", "XXL", "flag"),
        ("L", "XXL", "flag"),
        ("M", "XXL", "flag"),
        ("M", "M", "continue"),
        ("L", "S", "continue"),
        ("s", "l", "continue"),
        ("S", "HUGE", "flag"),
    ],
)
def test_resize_verdict(old, new, expected) -> None:
    assert w.resize_verdict(old, new) == expected


CASES = [
    (_reply("coordinator_core/ops/foo.py"), (), "widen", "coordinator_core/ops/foo.py"),
    (_reply("`coordinator_core/ops/foo.py`"), (), "widen", "coordinator_core/ops/foo.py"),
    ("**ROW-LOCAL-BLOCK**: a/b.py", (), "widen", "a/b.py"),
    ("x\\nROW-LOCAL-BLOCK: a/b.py\\ny", (), "widen", "a/b.py"),
    (_reply("a/b.py"), ("A/B.py",), "halt", None),
    (_reply("state/foo.yaml"), (), "halt", None),
    (_reply("CLAUDE.md"), (), "halt", None),
    (_reply("sub/dir/CLAUDE.md"), (), "halt", None),
    (_reply("coordinator.local.md"), (), "halt", None),
    (_reply("global-doctrine/CLAUDE.md"), (), "halt", None),
    (_reply("coordinator/snippets/em-operating-doctrine.md"), (), "halt", None),
    (_reply(".claude/rules/x.md"), (), "halt", None),
    (_reply(".git/config"), (), "halt", None),
    (_reply("../outside.py"), (), "halt", None),
    (_reply("/abs/path.py"), (), "halt", None),
    (_reply("C" + ":/x/y.py"), (), "halt", None),
    (_reply("a\\b.py"), (), "halt", None),
    (_reply("a.py, b.py"), (), "halt", None),
    (_reply("dir/"), (), "halt", None),
    (_reply("none"), (), "halt", None),
    (_reply("N/A"), (), "halt", None),
    ("ROW-LOCAL-BLOCK: a.py\nROW-LOCAL-BLOCK: b.py", (), "halt", None),
    ("BLOCKED: needs a human decision", (), "halt", None),
    ("", (), "halt", None),
]


@pytest.mark.parametrize("text,held,kind,path", CASES)
def test_classify_block(text, held, kind, path) -> None:
    got = w.classify_block(text, ROOT, held)
    if kind == "widen":
        assert got == w.Widen(path)
    else:
        assert isinstance(got, w.Halt) and got.reason


def test_doctrine_path_halts_via_guard_constants() -> None:
    from coordinator_core.write_guards.guard_doctrine_surface_edits import (
        _CONTENT_ONLY_SURFACES,
        _PER_REPO_SURFACES,
    )

    for parts in (*_CONTENT_ONLY_SURFACES, *_PER_REPO_SURFACES):
        assert isinstance(w.classify_block(_reply("/".join(parts)), ROOT, ()), w.Halt)


def test_ordinary_source_file_widens_so_denial_is_not_blanket() -> None:
    assert w.classify_block(_reply("coordinator_core/x.py"), ROOT, ()) == w.Widen("coordinator_core/x.py")


def test_record_and_read_back(tmp_path: Path) -> None:
    run = tmp_path / "run"
    assert w.widened_paths(run) == []
    w.record_widen(run, "C1", "a/b.py")
    w.record_widen(run, "C1", "a/b.py")
    w.record_widen(run, "C2", "a/b.py")
    w.record_widen(run, "C2", "c.py")
    assert w.widened_paths(run) == ["a/b.py", "c.py"]
    lines = (run / w.WIDEN_RECORD_NAME).read_text().splitlines()
    assert len(lines) == 3 and all(json.loads(x) for x in lines)


def test_widened_paths_skips_corrupt_lines(tmp_path: Path) -> None:
    (tmp_path / w.WIDEN_RECORD_NAME).write_text('garbage\n{"row": "C1", "path": "a.py"}\n[1]\n')
    assert w.widened_paths(tmp_path) == ["a.py"]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_js_parity_with_python(tmp_path: Path) -> None:
    held = ["held/file.py"]
    cases = [(t, h if h else held, k) for t, h, k, _ in CASES]
    cases.append((_reply("held/file.py"), held, "halt"))
    script = (
        w.classify_block_js()
        + "\nconst cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));\n"
        "console.log(JSON.stringify(cases.map(([t, h]) => classifyBlock(t, h))));\n"
    )
    js = tmp_path / "run.js"
    cj = tmp_path / "cases.json"
    js.write_text(script, encoding="utf-8")
    cj.write_text(json.dumps([[t, list(h)] for t, h, _ in cases]), encoding="utf-8")
    out = subprocess.run(["node", str(js), str(cj)], capture_output=True, text=True, check=True, timeout=30,
                         **no_console_creationflags())
    results = json.loads(out.stdout)
    for (text, h, _), js_res in zip(cases, results):
        py = w.classify_block(text, ROOT, h)
        if isinstance(py, w.Widen):
            assert js_res == {"widen": py.path}, text
        else:
            assert "halt" in js_res, text


def test_js_extra_denylist_halts() -> None:
    src = w.classify_block_js(["secret/"])
    assert "secret/" in src


def test_record_widens_persists_wellformed_items_and_skips_the_rest(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.in_run_widen import record_widens, widened_paths

    n = record_widens(
        tmp_path,
        [{"row": "r1", "path": "tests/test_a.py"}, {"row": "r1", "path": "../x"}, {"row": "", "path": "b.py"}, "junk"],
    )
    assert n == 1
    assert widened_paths(tmp_path) == ["tests/test_a.py"]
    assert record_widens(tmp_path, None) == 0


def test_widened_by_row_groups_paths_per_row_in_order_without_duplicates(tmp_path: Path) -> None:
    for row, path in (("r1", "a.py"), ("r2", "b.py"), ("r1", "c.py"), ("r1", "a.py")):
        w.record_widen(tmp_path, row, path)
    assert w.widened_by_row(tmp_path) == {"r1": ["a.py", "c.py"], "r2": ["b.py"]}
    assert w.widened_by_row(tmp_path / "absent") == {}


def test_record_widens_refuses_denied_surfaces_the_classifier_halts_on(tmp_path: Path) -> None:
    items = [{"row": "r1", "path": p} for p in ("state/x.yaml", "CLAUDE.md", "sub/CLAUDE.md", ".git/config", "a//b.py")]
    assert w.record_widens(tmp_path, items) == 0
    assert w.widened_paths(tmp_path) == []


def test_record_widen_leaves_one_widened_own_delta_entry_per_new_record(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import own_delta_index

    run = tmp_path / "run"
    w.record_widen(run, "C1", "a/b.py")
    w.record_widen(run, "C1", "a/b.py")

    got = own_delta_index.read(run)
    assert [(e.kind, e.source) for e in got.entries_by_path["a/b.py"]] == [("widened", "in_run_widen.record_widen")]


def test_record_widen_survives_an_index_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import own_delta_index

    def boom(*_a, **_k):
        raise OSError("disk")

    monkeypatch.setattr(own_delta_index, "append", boom)
    w.record_widen(tmp_path, "C1", "a.py")
    assert w.widened_paths(tmp_path) == ["a.py"]


def test_module_import_set_excludes_the_guard_trees() -> None:
    """The unexecuted-plan-rows scan imports this module for `_reply_value`; the guard modules the deny
    tables come from cost ~230ms to import and load only on first classification."""
    import ast

    tree = ast.parse(Path(w.__file__).read_text(encoding="utf-8"))
    top = [n.module or "" for n in tree.body if isinstance(n, ast.ImportFrom)]
    assert not [m for m in top if m.startswith(("coordinator_core.bash_guards", "coordinator_core.write_guards"))]
    assert isinstance(w.classify_block(_reply("CLAUDE.md"), ROOT, ()), w.Halt)


def test_tombstone_hides_the_row_in_widened_paths_and_widened_by_row(tmp_path: Path) -> None:
    w.record_widen(tmp_path, "W2", "a.py")
    w.record_widen(tmp_path, "W3", "b.py")
    w.record_unwiden(tmp_path, "W2")
    assert w.widened_paths(tmp_path) == ["b.py"]
    assert w.widened_by_row(tmp_path) == {"W3": ["b.py"]}
    assert w.unwidened_rows(tmp_path) == frozenset({"W2"})


def test_another_row_naming_the_same_path_keeps_it(tmp_path: Path) -> None:
    w.record_widen(tmp_path, "W2", "a.py")
    w.record_widen(tmp_path, "W3", "a.py")
    w.record_unwiden(tmp_path, "W2")
    assert w.widened_paths(tmp_path) == ["a.py"]
    assert w.widened_by_row(tmp_path) == {"W3": ["a.py"]}


def test_record_after_tombstone_counts_and_lifts_it(tmp_path: Path) -> None:
    w.record_widen(tmp_path, "W2", "a.py")
    w.record_unwiden(tmp_path, "W2")
    w.record_widen(tmp_path, "W2", "a.py")
    assert w.widened_by_row(tmp_path) == {"W2": ["a.py"]}
    assert w.unwidened_rows(tmp_path) == frozenset()


def test_no_record_file_is_empty(tmp_path: Path) -> None:
    assert w.unwidened_rows(tmp_path) == frozenset()
    assert w.live_manifest_rows(tmp_path, [{"id": "W2"}]) == [{"id": "W2"}]


def test_record_unwiden_is_idempotent_and_appends_only(tmp_path: Path) -> None:
    w.record_widen(tmp_path, "W2", "a.py")
    w.record_unwiden(tmp_path, "W2")
    w.record_unwiden(tmp_path, "W2")
    lines = (tmp_path / w.WIDEN_RECORD_NAME).read_text(encoding="utf-8").splitlines()
    assert [json.loads(x) for x in lines] == [{"row": "W2", "path": "a.py"}, {"unwiden": "W2"}]
    w.record_widen(tmp_path, "W2", "a.py")
    w.record_unwiden(tmp_path, "W2")
    assert len((tmp_path / w.WIDEN_RECORD_NAME).read_text(encoding="utf-8").splitlines()) == 4


def test_tombstone_for_a_row_with_no_record_is_written(tmp_path: Path) -> None:
    w.record_unwiden(tmp_path, "W5")
    assert w.unwidened_rows(tmp_path) == frozenset({"W5"})


def test_live_manifest_rows_drops_only_tombstoned_ids(tmp_path: Path) -> None:
    w.record_unwiden(tmp_path, "W2")
    rows = [{"id": "C1"}, {"id": "W2"}, {"id": "W3"}]
    assert w.live_manifest_rows(tmp_path, rows) == [{"id": "C1"}, {"id": "W3"}]


def _move(run: Path, path: str, src: str, dst: str, **kw) -> None:
    w.record_move(run, path, src, dst, reason="r", witness="wit", **kw)


def test_a_move_changes_the_owner_and_keeps_the_path_set_and_siblings(tmp_path: Path) -> None:
    w.record_widen(tmp_path, "C1", "a.py")
    w.record_widen(tmp_path, "C1", "b.py")
    before = w.widened_paths(tmp_path)

    _move(tmp_path, "a.py", "C1", "C2")

    assert w.widened_by_row(tmp_path) == {"C1": ["b.py"], "C2": ["a.py"]}
    assert set(w.widened_paths(tmp_path)) == set(before)


def test_a_move_with_no_prior_source_entry_adds_the_path_to_the_new_row(tmp_path: Path) -> None:
    _move(tmp_path, "a.py", "C1", "C2")
    assert w.widened_by_row(tmp_path) == {"C2": ["a.py"]}
    assert w.moved_paths(tmp_path) == ["a.py"]


def test_a_move_tombstones_the_source_only_when_retired(tmp_path: Path) -> None:
    w.record_widen(tmp_path, "W1", "a.py")
    _move(tmp_path, "a.py", "W1", "C2")
    assert w.unwidened_rows(tmp_path) == frozenset()
    w.record_widen(tmp_path, "W2", "b.py")
    _move(tmp_path, "b.py", "W2", "C2", retired=True)
    assert w.unwidened_rows(tmp_path) == frozenset({"W2"})


def test_unwiden_of_the_source_after_a_move_keeps_the_moved_path(tmp_path: Path) -> None:
    w.record_widen(tmp_path, "W1", "a.py")
    w.record_widen(tmp_path, "W1", "b.py")
    _move(tmp_path, "a.py", "W1", "C2")
    w.record_unwiden(tmp_path, "W1")
    assert w.widened_by_row(tmp_path) == {"C2": ["a.py"]}


def test_a_move_to_a_tombstoned_row_lifts_its_tombstone(tmp_path: Path) -> None:
    w.record_unwiden(tmp_path, "W3")
    _move(tmp_path, "a.py", "C1", "W3")
    assert w.unwidened_rows(tmp_path) == frozenset()


def test_a_move_keeps_every_existing_line_byte_for_byte(tmp_path: Path) -> None:
    w.record_widen(tmp_path, "C1", "a.py")
    sink = tmp_path / w.WIDEN_RECORD_NAME
    before = sink.read_bytes()

    _move(tmp_path, "a.py", "C1", "C2")

    after = sink.read_bytes()
    assert after.startswith(before) and after.count(b"\n") == before.count(b"\n") + 1
    line = json.loads(after[len(before):])
    assert set(line) == {"move", "from", "to", "reason", "witness", "at", "retired"} and line["retired"] is False


def test_fold_record_reports_an_unknown_shape_and_applies_the_known_ones() -> None:
    live: list = []
    dead: set = set()
    assert w.fold_record(live, dead, {"row": "C1", "path": "a.py"}) is True
    assert w.fold_record(live, dead, {"move": "a.py", "from": "C1"}) is False
    assert w.fold_record(live, dead, {"mystery": 1}) is False
    assert w.fold_record(live, dead, "text") is False
    assert w.fold_record(live, dead, {"unwiden": "C1"}) is True
    assert live == [] and dead == {"C1"}


def test_moved_paths_is_empty_when_the_record_is_unreadable(tmp_path: Path) -> None:
    assert w.moved_paths(tmp_path / "nowhere") == []
