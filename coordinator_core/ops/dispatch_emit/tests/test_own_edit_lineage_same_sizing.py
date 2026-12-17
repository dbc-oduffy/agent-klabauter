"""The own-edit journal read spans every earlier attempt of a sizing: chain links, then same-`sizing_rel` records
found by one tag-filtered listing, each journal line once (witness c0c20f refire)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import own_edit_journal as j
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

ASK = "ask-20261211T161435-c0c20f"
REFIRE = "warp-2026-12-11-measured-rev-own-blobs-projection-c0c20f-20261211T173614-d32a94"
SIZING = "state/sizings/2026-12/2026-12-11-measured-rev-own-blobs-projection-c0c20f.yaml"
OTHER_SIZING = "state/sizings/2026-12/2026-12-11-unrelated-thing-aaaaaa.yaml"
EDITED = "pkg/edited.py"


def _run(root: Path, run_id: str, **fields) -> Path:
    rec = record_dir(root, run_id)
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run.json").write_text(json.dumps({"run_id": run_id, **fields}), encoding="utf-8")
    return rec


def _world(root: Path, **refire_fields) -> Path:
    ask = _run(root, ASK, sizing_rel=SIZING)
    j.append(ask, EDITED, "edit", "a = 1", "a = 2")
    return _run(root, REFIRE, sizing_rel=SIZING, **refire_fields)


def test_witness_three_linked_refire_with_an_empty_journal_reads_the_attempts_edits(tmp_path):
    refire = _world(tmp_path, resumed_from=ASK, predecessor=ASK)

    got = j.entries(refire)

    assert [(e["old"], e["new"]) for e in got[EDITED]] == [("a = 1", "a = 2")]
    assert j.has_journal(refire)


def test_witness_three_unlinked_refire_reads_them_through_the_matching_sizing_rel(tmp_path):
    refire = _world(tmp_path)

    got = j.entries(refire)

    assert [(e["old"], e["new"]) for e in got[EDITED]] == [("a = 1", "a = 2")]


def test_an_unlinked_run_of_another_sizing_reads_only_its_own_journal(tmp_path):
    _world(tmp_path)
    other = _run(tmp_path, "warp-2026-12-11-unrelated-thing-aaaaaa-20261211T180000-111111", sizing_rel=OTHER_SIZING)

    assert j.entries(other) == {} and not j.has_journal(other)


def test_a_sibling_sharing_the_tag_but_not_the_sizing_rel_is_not_read(tmp_path):
    refire = _world(tmp_path)
    ask = record_dir(tmp_path, ASK)
    (ask / "run.json").write_text(json.dumps({"sizing_rel": OTHER_SIZING}), encoding="utf-8")

    assert j.entries(refire) == {}


def test_a_later_attempt_is_never_read_by_an_earlier_one(tmp_path):
    refire = _world(tmp_path)
    j.append(refire, "pkg/late.py", "edit", "x", "y")

    assert list(j.entries(record_dir(tmp_path, ASK))) == [EDITED]
    assert sorted(j.entries(refire)) == [EDITED, "pkg/late.py"]


def test_attempts_merge_oldest_first_and_an_inherited_copy_is_read_once(tmp_path):
    refire = _world(tmp_path, resumed_from=ASK)
    ask = record_dir(tmp_path, ASK)
    j.journal_path(refire).write_bytes(j.journal_path(ask).read_bytes())
    j.append(refire, EDITED, "edit", "a = 2", "a = 3")

    got = j.entries(refire)[EDITED]

    assert [(e["old"], e["new"]) for e in got] == [("a = 1", "a = 2"), ("a = 2", "a = 3")]
    assert j.replay(b"a = 1\n", got) == b"a = 3\n"


def test_a_repeat_inside_one_journal_is_kept(tmp_path):
    rec = _run(tmp_path, ASK, sizing_rel=SIZING)
    j.append(rec, EDITED, "edit", "a", "b")
    j.append(rec, EDITED, "edit", "a", "b")

    assert len(j.entries(rec)[EDITED]) == 2


def test_the_chain_walk_is_cycle_safe_and_hop_capped(tmp_path):
    a = _run(tmp_path, "ask-20261211T100000-aaaaaa", resumed_from="ask-20261211T110000-bbbbbb")
    b = _run(tmp_path, "ask-20261211T110000-bbbbbb", predecessor="ask-20261211T100000-aaaaaa")
    j.append(b, EDITED, "edit", "a", "b")

    assert list(j.entries(a)) == [EDITED]


def test_the_sibling_read_lists_state_warp_once_and_opens_only_tagged_run_records(tmp_path, monkeypatch):
    refire = _world(tmp_path)
    for n in range(40):
        _run(tmp_path, f"ask-20261001T0000{n:02d}-{n:06x}", sizing_rel=OTHER_SIZING)
    opened: list = []
    real = Path.read_text

    def spy(self, *a, **k):
        opened.append(self.parent.name)
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", spy)

    j.entries(refire)

    assert set(opened) <= {REFIRE, ASK}


def test_the_lineage_walk_is_memoised_inside_a_call_io_scope(tmp_path, monkeypatch):
    refire = _world(tmp_path)
    listed: list = []
    real = os.listdir
    monkeypatch.setattr(os, "listdir", lambda p: (listed.append(str(p)), real(p))[1])

    with call_io_scope.call_io_scope():
        j.entries(refire)
        first = len(listed)
        j.entries(refire)
        j.has_journal(refire)

    assert first >= 1 and len(listed) == first


def test_the_lineage_read_spawns_no_process(tmp_path, monkeypatch):
    import subprocess

    refire = _world(tmp_path)

    def no_spawn(*a, **k):
        raise AssertionError("spawned a process")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)

    assert list(j.entries(refire)) == [EDITED]
