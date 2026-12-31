"""A refired successor reads the predecessor's own-edit journal over its run lineage, and a declared path
the run left byte-equal to HEAD is no landing candidate."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire, hunk_provenance, own_edit_journal as oej, peer_hunk_gate
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

j = oej

GRAND = "warp-2026-12-10-x-aaaaaa-20261210T100000-111111"
PARENT = "warp-2026-12-10-x-aaaaaa-20261210T110000-222222"
RUN = "warp-2026-12-10-x-aaaaaa-20261210T120000-333333"
PATH = "pkg/mod.py"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _mk_run(root: Path, run_id: str, resumed_from: str | None = None) -> Path:
    rdir = record_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "run.json").write_text(json.dumps({"resumed_from": resumed_from} if resumed_from else {}), encoding="utf-8")
    return rdir


def _edit(rdir: Path, old: str, new: str, run_id: str) -> None:
    oej.append(rdir, PATH, "edit", old, new, run_id=run_id)


def test_entries_read_over_the_lineage_oldest_first(tmp_path: Path) -> None:
    grand, parent, run = _mk_run(tmp_path, GRAND), _mk_run(tmp_path, PARENT, resumed_from=GRAND), _mk_run(tmp_path, RUN, resumed_from=PARENT)
    _edit(grand, "a", "b", GRAND)
    _edit(parent, "b", "c", PARENT)
    _edit(run, "c", "d", RUN)

    got = oej.entries(run)[PATH]

    assert [(e["old"], e["new"]) for e in got] == [("a", "b"), ("b", "c"), ("c", "d")]
    assert oej.replay(b"a\n", got) == b"d\n"


def test_lineage_walk_stops_at_the_hop_cap(tmp_path: Path) -> None:
    ids = [f"warp-2026-12-10-x-aaaaaa-20261210T1{i:05d}-{i:06d}" for i in range(oej._LINEAGE_HOP_CAP + 3)]
    dirs = [_mk_run(tmp_path, ids[0])]
    for prev, cur in zip(ids, ids[1:]):
        dirs.append(_mk_run(tmp_path, cur, resumed_from=prev))
    for rdir, rid in zip(dirs, ids):
        _edit(rdir, "a", "b", rid)

    got = oej.entries(dirs[-1])[PATH]

    assert len(got) == oej._LINEAGE_HOP_CAP + 1


def test_lines_the_successor_already_carries_are_read_once(tmp_path: Path) -> None:
    grand, run = _mk_run(tmp_path, GRAND), _mk_run(tmp_path, RUN)
    _edit(grand, "a", "b", GRAND)
    _edit(grand, "b", "a", GRAND)
    _edit(grand, "a", "b", GRAND)
    _edit(run, "b", "z", RUN)
    inherited = halt_refire.inherit_predecessor_state(tmp_path, RUN, GRAND)
    assert inherited["ok"], inherited

    got = oej.entries(record_dir(tmp_path, RUN))[PATH]

    assert [(e["old"], e["new"]) for e in got] == [("a", "b"), ("b", "a"), ("a", "b"), ("b", "z")]


def test_a_cycle_or_missing_ancestor_ends_the_walk_without_raising(tmp_path: Path) -> None:
    a, b = _mk_run(tmp_path, GRAND, resumed_from=PARENT), _mk_run(tmp_path, PARENT, resumed_from=GRAND)
    _edit(a, "x", "y", GRAND)
    _edit(b, "y", "z", PARENT)
    orphan = _mk_run(tmp_path, RUN, resumed_from="warp-2026-12-10-gone-000000-20261210T090000-000000")

    assert [(e["old"], e["new"]) for e in oej.entries(a)[PATH]] == [("y", "z"), ("x", "y")]
    assert oej.entries(orphan) == {}


def test_a_run_with_no_lineage_reads_only_its_own_journal(tmp_path: Path) -> None:
    _edit(_mk_run(tmp_path, GRAND), "a", "b", GRAND)
    run = _mk_run(tmp_path, RUN)
    _edit(run, "c", "d", RUN)

    assert [e["old"] for e in oej.entries(run)[PATH]] == ["c"]


PRED = "ask-20261210T100000-aaaaaa"
SUCC = "warp-2026-12-10-fixture-aaaaaa-20261210T110000-bbbbbb"
EDITED = "pkg/edited.py"


def _run(root: Path, run_id: str, **fields) -> Path:
    rec = record_dir(root, run_id)
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run.json").write_text(json.dumps(fields), encoding="utf-8")
    return rec


def _chain(root: Path, field: str = "resumed_from") -> tuple[Path, Path]:
    pred = _run(root, PRED)
    j.append(pred, EDITED, "edit", "a = 1", "a = 2")
    succ = _run(root, SUCC, **{field: PRED})
    return pred, succ


def test_a_successor_without_its_own_journal_reads_the_predecessors_edits(tmp_path):
    _, succ = _chain(tmp_path)
    assert not j.journal_path(succ).exists()
    assert list(j.entries(succ)) == [EDITED]
    assert j.has_journal(succ)


def test_the_predecessor_field_links_a_refire_as_resumed_from_does(tmp_path):
    _, succ = _chain(tmp_path, field="predecessor")
    assert list(j.entries(succ)) == [EDITED]


def test_the_chain_parent_field_links_a_successor_too(tmp_path):
    _, succ = _chain(tmp_path, field="chain_parent")
    assert list(j.entries(succ)) == [EDITED]


def test_a_journal_copied_by_inherit_is_read_once(tmp_path):
    pred, succ = _chain(tmp_path)
    j.journal_path(succ).write_bytes(j.journal_path(pred).read_bytes())
    j.append(succ, EDITED, "edit", "b = 1", "b = 2")
    got = j.entries(succ)[EDITED]
    assert [(e["old"], e["new"]) for e in got] == [("a = 1", "a = 2"), ("b = 1", "b = 2")]
    assert j.replay(b"a = 1\nb = 1\n", got) == b"a = 2\nb = 2\n"


def test_an_unlinked_run_reads_only_its_own_journal(tmp_path):
    _run(tmp_path, PRED)
    j.append(record_dir(tmp_path, PRED), EDITED, "edit", "a", "b")
    other = _run(tmp_path, SUCC)
    assert j.entries(other) == {} and not j.has_journal(other)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    for rel in (PATH, "pkg/edited.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    (tmp_path / "pkg/edited.py").write_text("x = 2\n", encoding="utf-8")
    return tmp_path


def test_unchanged_declared_names_only_the_path_equal_to_head(repo: Path) -> None:
    got = peer_hunk_gate.unchanged_declared(repo, [PATH, "pkg/edited.py", "pkg/absent.py"])

    assert got == {PATH}


def test_a_declared_path_equal_to_head_is_not_held_but_an_edited_one_is(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.ops.workflow_fire import finalizer

    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, rid, plan, paths: {p: "warp-peer" for p in paths})
    monkeypatch.setattr(peer_hunk_gate, "_scan_holds", lambda *a, **kw: [])
    monkeypatch.setattr(peer_hunk_gate, "_live_sibling_holds", lambda *a, **kw: {})
    monkeypatch.setattr(peer_hunk_gate, "_co_tenant_holds", lambda *a, **kw: {})
    monkeypatch.setattr(hunk_provenance, "landable_under_hold", lambda *a, **kw: set())
    monkeypatch.setattr(finalizer, "review_owner", lambda sid: "sess")
    declared = [PATH, "pkg/edited.py"]

    held = peer_hunk_gate.landing_holds(repo, "sess", RUN, None, declared, [], declared, declared, None)

    assert held == {"pkg/edited.py": "warp-peer"}


def _ruled(root: Path, monkeypatch: pytest.MonkeyPatch, later: str, *, halted_rules: bool, later_rules: bool) -> bool:
    from coordinator_core.ops.dispatch_emit import halted_run, refire_noop, run_accept_partial, run_order

    halted = _mk_run(root, PARENT)
    _mk_run(root, later, resumed_from=PARENT)
    if halted_rules:
        run_accept_partial.record(halted, [{"chunk": "c1", "reason": "ruled before the halt"}], "2026-12-10T11:00:00Z")
    if later_rules:
        run_accept_partial.record(record_dir(root, later), [{"chunk": "c1", "reason": "ruled after the halt"}], "2026-12-10T12:00:00Z")
    monkeypatch.setattr(halted_run, "bound_runs", lambda r, s: {PARENT: {}, later: {}})
    monkeypatch.setattr(run_order, "read_entry_for_sizing", lambda r, rid, s: ([], ""))
    return refire_noop._ruled_since_halt(root, PARENT, {"sizing_rel": "state/sizing/x.md"}, ["c1"])


def test_a_later_runs_own_accept_partial_releases_the_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _ruled(tmp_path, monkeypatch, RUN, halted_rules=False, later_rules=True) is True


def test_a_resumed_run_does_not_inherit_the_halted_runs_own_pre_halt_ruling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _ruled(tmp_path, monkeypatch, RUN, halted_rules=True, later_rules=False) is False
