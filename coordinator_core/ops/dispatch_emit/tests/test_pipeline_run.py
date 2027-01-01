"""pipeline_run: resolver and revisions-file contract."""
from __future__ import annotations

import json
import os
from collections import OrderedDict
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import pipeline_run as pr
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

RID = "pipeline-research-20261024T000000-abc123"


def _emit(root, run_id=RID):
    d = root / RUN_DIR_ROOT
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{run_id}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    return d / f"{run_id}.workflow.mjs"


def test_resolves_emitted_run(tmp_path: Path) -> None:
    script = _emit(tmp_path)
    assert pr.emitted_pipeline_run(tmp_path, RID) == script


def test_unemitted_wrong_prefix_and_unsafe_ids_refuse(tmp_path: Path) -> None:
    assert pr.emitted_pipeline_run(tmp_path, RID) is None
    _emit(tmp_path, "ask-20261024T000000-abc123")
    assert pr.emitted_pipeline_run(tmp_path, "ask-20261024T000000-abc123") is None
    assert pr.emitted_pipeline_run(tmp_path, "pipeline-../x") is None
    assert pr.emitted_pipeline_run(tmp_path, "pipeline-a/b") is None


def test_run_name_keeps_any_pipeline_prefixed_id_and_prefixes_bare_ones() -> None:
    assert pr.run_name("structured", "pipeline-research-x") == "pipeline-research-x"
    assert pr.run_name("structured", "r1") == "pipeline-structured-r1"


def test_revisions_rel_and_marker() -> None:
    assert pr.revisions_rel(RID) == f"scratch/warp/{RID}/revisions.md"
    assert pr.reads_revisions(f"x\n{pr.REVISIONS_MARKER}\ny")
    assert not pr.reads_revisions("no marker here")
    assert pr.reads_revisions(pr.REVISIONS_MARKER.replace("'", "\\'"))


def test_append_revision_takes_an_explicit_rel(tmp_path: Path) -> None:
    rel = "state/scratch/bug-blitz/r1/revisions.md"
    path = pr.append_revision(tmp_path, "r1", "a ruling", "em", "verbatim", rel=rel)
    assert path == tmp_path / rel and "a ruling" in path.read_text(encoding="utf-8")


def test_state_unknown_live_finished(tmp_path: Path) -> None:
    assert pr.pipeline_run_state(tmp_path, RID) == "unknown"
    assert pr.pipeline_run_state(tmp_path, "pipeline-../x") == "unknown"
    _emit(tmp_path)
    assert pr.pipeline_run_state(tmp_path, RID) == "live"
    marker = tmp_path / pr.finished_rel(RID)
    assert pr.finished_rel(RID) == f"{RUN_DIR_ROOT}/{RID}/finished.md"
    marker.parent.mkdir(parents=True)
    marker.write_text("last stage\n", encoding="utf-8")
    assert pr.pipeline_run_state(tmp_path, RID) == "finished"


def _emit_for(root, run_id, sizing, mtime):
    import json
    import os

    script = _emit(root, run_id)
    script.write_text(f'close({{"sizing": {json.dumps(sizing)}}})', encoding="utf-8")
    os.utime(script, (mtime, mtime))


def test_halted_state_and_finished_wins(tmp_path: Path) -> None:
    _emit(tmp_path)
    assert pr.halted_rel(RID) == f"{RUN_DIR_ROOT}/{RID}/halted.md"
    path = pr.mark_halted(tmp_path, RID, "belt refused")
    assert path == tmp_path / pr.halted_rel(RID)
    assert pr.pipeline_run_state(tmp_path, RID) == "halted"
    pr.mark_halted(tmp_path, RID, "second cause")
    assert path.read_text(encoding="utf-8") == "belt refused\n"
    (tmp_path / pr.finished_rel(RID)).write_text("done\n", encoding="utf-8")
    assert pr.pipeline_run_state(tmp_path, RID) == "finished"


def test_newest_run_for_sizing_sees_halted_executing_run_does_not(tmp_path: Path) -> None:
    sz = "state/sizings/x.yaml"
    old = "pipeline-research-20261201T152428-a4edbd"
    new = "pipeline-research-20261201T210745-a4edbd"
    _emit_for(tmp_path, old, sz, 1000)
    _emit_for(tmp_path, new, sz, 2000)
    assert pr.executing_run(tmp_path, sz) == new
    pr.mark_halted(tmp_path, new, "halted at research_belt")
    assert pr.newest_run_for_sizing(tmp_path, sz) == new
    assert pr.executing_run(tmp_path, sz) is None
    assert pr.newest_run_for_sizing(tmp_path, "state/sizings/other.yaml") is None


def _finish(root, run_id, gate='{"ok": true}'):
    run = root / RUN_DIR_ROOT / run_id
    run.mkdir(parents=True, exist_ok=True)
    (run / "finished.md").write_text("done\n", encoding="utf-8")
    if gate is not None:
        (run / "ledger-gate.json").write_text(gate, encoding="utf-8")


def test_research_finished_needs_finished_marker_and_ok_gate(tmp_path: Path) -> None:
    assert pr.research_finished(tmp_path, RID) is False
    _emit(tmp_path)
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID, gate=None)
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID, gate='{"ok": false}')
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID, gate="not json")
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID, gate="[true]")
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID, gate='{"ok": "true"}')
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID)
    assert pr.research_finished(tmp_path, RID) is True
    assert pr.research_finished(tmp_path, "pipeline-../x") is False


def test_closed_research_run_needs_finished_and_trail_record(tmp_path: Path) -> None:
    sz = "state/sizings/x.yaml"
    old = "pipeline-research-20261201T152428-a4edbd"
    new = "pipeline-research-20261201T210745-a4edbd"
    _emit_for(tmp_path, old, sz, 1000)
    _emit_for(tmp_path, new, sz, 2000)
    assert pr.closed_research_run(tmp_path, sz) is None
    _finish(tmp_path, old)
    _finish(tmp_path, new)
    assert pr.closed_research_run(tmp_path, sz) is None
    trail = tmp_path / "docs" / "research" / "trail"
    trail.mkdir(parents=True)
    (trail / f"{old}.yaml").write_text("x\n", encoding="utf-8")
    assert pr.closed_research_run(tmp_path, sz) == old
    (trail / f"{new}.yaml").write_text("x\n", encoding="utf-8")
    assert pr.closed_research_run(tmp_path, sz) == new
    (tmp_path / RUN_DIR_ROOT / new / "ledger-gate.json").write_text('{"ok": false}', encoding="utf-8")
    assert pr.closed_research_run(tmp_path, sz) == old
    assert pr.closed_research_run(tmp_path, "state/sizings/other.yaml") is None


def _trail(root, run_id):
    trail = root / "docs" / "research" / "trail"
    trail.mkdir(parents=True, exist_ok=True)
    (trail / f"{run_id}.yaml").write_text("x\n", encoding="utf-8")


def _count_script_reads(monkeypatch) -> list:
    reads: list = []
    real = Path.read_text

    def counting(self, *args, **kwargs):
        if self.name.startswith("pipeline-research-") and self.name.endswith(".workflow.mjs"):
            reads.append(self.name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting)
    return reads


def test_answers_follow_a_script_added_rewritten_and_removed(tmp_path: Path, monkeypatch) -> None:
    a, b = "state/sizings/aaaa.yaml", "state/sizings/bbbb.yaml"
    old = "pipeline-research-20261201T152428-a4edbd"
    new = "pipeline-research-20261201T210745-a4edbd"
    for run_id in (old, new):
        _finish(tmp_path, run_id)
        _trail(tmp_path, run_id)

    def answers():
        return [(pr.closed_research_run(tmp_path, s), pr.newest_run_for_sizing(tmp_path, s)) for s in (a, b)]

    reads = _count_script_reads(monkeypatch)
    _emit_for(tmp_path, old, a, 1000)
    assert answers() == [(old, old), (None, None)]
    _emit_for(tmp_path, new, a, 2000)
    assert answers() == [(new, new), (None, None)]
    _emit_for(tmp_path, new, b, 3000)
    assert answers() == [(old, old), (new, new)]
    assert len(reads) == 3
    (tmp_path / RUN_DIR_ROOT / f"{new}.workflow.mjs").unlink()
    assert answers() == [(old, old), (None, None)]
    assert len(reads) == 3


def test_same_length_rewrite_of_a_just_written_script_within_one_clock_tick_is_seen(tmp_path: Path) -> None:
    import os

    a, b = "state/sizings/aaaa.yaml", "state/sizings/bbbb.yaml"
    script = _emit(tmp_path)
    script.write_text(f'close({{"sizing": "{a}"}})', encoding="utf-8")
    stamp = script.stat().st_mtime_ns
    assert pr.newest_run_for_sizing(tmp_path, a) == RID
    script.write_text(f'close({{"sizing": "{b}"}})', encoding="utf-8")
    os.utime(script, ns=(stamp, stamp))
    assert pr.newest_run_for_sizing(tmp_path, a) is None
    assert pr.newest_run_for_sizing(tmp_path, b) == RID


def test_match_follows_the_sizing_binding_of_the_whole_script(tmp_path: Path) -> None:
    sizings = ['q"uote\\n.yaml', "sizing", "x.yaml", "\u00e9.yaml", "x"]
    _emit_for(tmp_path, RID, sizings[0], 1000)
    script = tmp_path / RUN_DIR_ROOT / f"{RID}.workflow.mjs"
    body = script.read_text(encoding="utf-8") + ' "sizing": "sizing": "x.yaml" "sizing": "\u00e9.yaml"'
    script.write_text(body, encoding="utf-8")
    import json
    import os

    os.utime(script, (1000, 1000))
    for sizing in sizings:
        expected = RID if f'"sizing": {json.dumps(sizing)}' in body else None
        assert pr.newest_run_for_sizing(tmp_path, sizing) == expected, sizing


def test_undecodable_script_raises_from_newest_and_is_skipped_by_closed(tmp_path: Path) -> None:
    import os

    import pytest

    script = _emit(tmp_path)
    script.write_bytes(b"\xff\xfe")
    os.utime(script, (1000, 1000))
    for _ in range(2):
        assert pr.closed_research_run(tmp_path, "state/sizings/x.yaml") is None
        with pytest.raises(UnicodeDecodeError):
            pr.newest_run_for_sizing(tmp_path, "state/sizings/x.yaml")


def test_two_drains_read_each_research_script_at_most_once(tmp_path: Path, monkeypatch) -> None:
    import json
    import os
    import time

    from coordinator_core.ask_spool import drain
    from coordinator_core.group_em import gem_home
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"session_id": "gem-sess", "live": True})
    now = time.time()
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    for n in range(300):
        run_id = f"pipeline-research-20261201T{n:06d}-a4edbd"
        _emit_for(root, run_id, f"state/sizings/other-{n}.yaml", 1000 + n)
        script = root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
        script.write_text(script.read_text(encoding="utf-8") + "\n// pad" * 1100, encoding="utf-8")
        os.utime(script, (1000 + n, 1000 + n))
    for n in range(5):
        run_id = f"ask-20260101T00000{n}-{n:06x}"
        record = root / RECORD_DIR_ROOT / run_id
        record.mkdir(parents=True)
        (record / "run.json").write_text(json.dumps({"sizing_rel": f"state/sizings/ask-{n}.yaml"}), encoding="utf-8")
        (record / "run-stage.json").write_text(
            json.dumps({"stage": "minted", "session_id": "owner", "started_at": "2026-01-01T00:00:00Z"}), encoding="utf-8"
        )
        (root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs").write_text("// script", encoding="utf-8")
        os.utime(record, (now - 1000, now - 1000))

    reads = _count_script_reads(monkeypatch)
    start = time.perf_counter()
    pr.closed_research_run(tmp_path / "repo", "state/sizings/none.yaml")
    one_call = (time.perf_counter() - start, len(reads))
    start = time.perf_counter()
    pr.closed_research_run(tmp_path / "repo", "state/sizings/none.yaml")
    repeat_call = (time.perf_counter() - start, len(reads) - one_call[1])

    checked: list = []
    real = drain._research_closed_ask
    monkeypatch.setattr(drain, "_research_closed_ask", lambda r, rid: checked.append(rid) or real(r, rid))
    fire = lambda r, rid: {"fire_id": "f", "state": "running"}  # noqa: E731
    pr._SCRIPT_SIZINGS.clear()
    passes = []
    for _ in range(2):
        reads.clear()
        for record in (root / RECORD_DIR_ROOT).glob("ask-*"):  # a sweep's own writes reset the quiet age
            os.utime(record, (now - 1000, now - 1000))
        start = time.perf_counter()
        drain.run(str(root), now=now, fire=fire)
        passes.append((time.perf_counter() - start, list(reads)))

    print(
        f"closed_research_run first={one_call} repeat={repeat_call}; "
        f"drain.run first=({passes[0][0]:.3f}s, {len(passes[0][1])} reads) second=({passes[1][0]:.3f}s, {len(passes[1][1])} reads)"
    )
    assert len(set(checked)) == 5 and len(checked) >= 10
    assert len(passes[0][1]) == len(set(passes[0][1])) == pr.EXECUTING_SCAN_CAP
    assert passes[1][1] == []


def test_append_creates_dir_and_appends_blocks(tmp_path: Path) -> None:
    p1 = pr.append_revision(tmp_path, RID, "first note\n", "em-1", "revision")
    p2 = pr.append_revision(tmp_path, RID, "second note", "em-2", "revision")
    assert p1 == p2 == tmp_path / pr.revisions_rel(RID)
    text = p1.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert text.count("## ") == 2
    assert text.index("first note") < text.index("second note")
    assert "from em-1 (revision)" in text and "from em-2 (revision)" in text


_SZ = "state/sizings/2026-12/9ac7ac.yaml"
_HELD = "pipeline-research-20261220T074800-d4f8a9"
_STALE = "pipeline-research-20261220T080000-3f6417"
_UNBOUND = "pipeline-repo-20261221T224421-a70fcb"
_NOTE_A = "## revision-1: 2026-12-20T07:48:27Z from em (verbatim)\n\nkeep scope A\n\n"
_NOTE_B = "## revision-2: 2026-12-20T07:48:31Z from em (note)\n\nkeep scope B\n\n"


def _hold(root: Path, run_id: str) -> None:
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    rec = root / RECORD_DIR_ROOT / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "held.json").write_text(json.dumps({"holder_session": "s1", "held_at": "2026-12-20T07:50:00Z"}), encoding="utf-8")


def _revs(root: Path, run_id: str, text: str) -> None:
    path = root / pr.revisions_rel(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _fixture(root: Path) -> None:
    _emit_for(root, _HELD, _SZ, 1000)
    _hold(root, _HELD)
    _revs(root, _HELD, _NOTE_A + _NOTE_B)
    _emit_for(root, _STALE, _SZ, 2000)
    _emit_for(root, _UNBOUND, "state/sizings/other.yaml", 3000)
    _revs(root, _UNBOUND, _NOTE_A + _NOTE_B)


def test_carry_sources_holds_held_and_halted_never_live_or_unbound(tmp_path: Path) -> None:
    _fixture(tmp_path)
    assert pr.newest_run_for_sizing(tmp_path, _SZ) == _STALE
    assert pr.carry_sources(tmp_path, _SZ) == [_HELD]
    halted = "pipeline-research-20261220T090000-bbbbbb"
    _emit_for(tmp_path, halted, _SZ, 1500)
    pr.mark_halted(tmp_path, halted, "belt")
    assert pr.carry_sources(tmp_path, _SZ) == [_HELD, halted]
    assert pr.carry_sources(tmp_path, "state/sizings/2026-12/9ac7ac-sibling.yaml") == []


def test_held_run_behind_a_newer_live_run_carries_original_ids(tmp_path: Path) -> None:
    _fixture(tmp_path)
    new = "pipeline-research-20261222T000000-new001"
    _emit_for(tmp_path, new, _SZ, 4000)
    pr.carry_halted_revisions(str(tmp_path), _SZ, new)
    assert [(e["run"], e["id"]) for e in pr.revision_entries(tmp_path, new)] == [
        (_HELD, "revision-1"), (_HELD, "revision-2")
    ]
    assert [e["note"] for e in pr.revision_entries(tmp_path, new)] == ["keep scope A", "keep scope B"]


def test_re_held_run_counts_and_zero_blocks_write_nothing(tmp_path: Path) -> None:
    _emit_for(tmp_path, _HELD, _SZ, 1000)
    _hold(tmp_path, _HELD)
    _hold(tmp_path, _HELD)
    assert pr.carry_sources(tmp_path, _SZ) == [_HELD]
    pr.carry_halted_revisions(str(tmp_path), _SZ, "pipeline-research-20261222T000000-new001")
    assert not (tmp_path / pr.revisions_rel("pipeline-research-20261222T000000-new001")).exists()


def test_same_text_under_two_runs_stays_two_blocks_and_one_id_dedupes(tmp_path: Path) -> None:
    other = "pipeline-research-20261220T090000-bbbbbb"
    _emit_for(tmp_path, _HELD, _SZ, 1000)
    _hold(tmp_path, _HELD)
    _revs(tmp_path, _HELD, _NOTE_A)
    _emit_for(tmp_path, other, _SZ, 1500)
    pr.mark_halted(tmp_path, other, "belt")
    _revs(tmp_path, other, _NOTE_A)
    mid = "pipeline-research-20261221T000000-mid001"
    _emit_for(tmp_path, mid, _SZ, 1800)
    pr.mark_halted(tmp_path, mid, "belt")
    pr.carry_halted_revisions(str(tmp_path), _SZ, mid)
    new = "pipeline-research-20261222T000000-new001"
    _emit_for(tmp_path, new, _SZ, 4000)
    pr.carry_halted_revisions(str(tmp_path), _SZ, new)
    assert [(e["run"], e["id"]) for e in pr.revision_entries(tmp_path, new)] == [
        (_HELD, "revision-1"), (other, "revision-1")
    ]
    assert (tmp_path / pr.revisions_rel(new)).read_text(encoding="utf-8").count("## carried from") == 2
    before = (tmp_path / pr.revisions_rel(new)).read_text(encoding="utf-8")
    pr.carry_halted_revisions(str(tmp_path), _SZ, new)
    assert (tmp_path / pr.revisions_rel(new)).read_text(encoding="utf-8") == before


def test_sizings_sharing_a_suffix_bind_by_full_path(tmp_path: Path) -> None:
    ours = "state/sizings/2026-12/2026-12-20-goalnet-independent-evidence-audit-adf6d9.yaml"
    sibling = "state/sizings/2026-12/2026-12-20-goalnet-midterm-evidence-audit-adf6d9.yaml"
    mine, theirs = "pipeline-research-20261220T011024-ead2b3", "pipeline-research-20261220T021139-0eebf0"
    for run, sizing, mtime in ((mine, ours, 1000), (theirs, sibling, 2000)):
        _emit_for(tmp_path, run, sizing, mtime)
        _hold(tmp_path, run)
    _revs(tmp_path, theirs, _NOTE_A)
    assert pr.carry_sources(tmp_path, ours) == [mine]
    assert pr.carry_sources(tmp_path, sibling) == [theirs]
    assert pr.newest_run_for_sizing(tmp_path, ours) == mine
    new = "pipeline-research-20261222T000000-new001"
    _emit_for(tmp_path, new, ours, 4000)
    pr.carry_halted_revisions(str(tmp_path), ours, new)
    assert not (tmp_path / pr.revisions_rel(new)).exists()


def _state_record(root: Path, run_id: str, *names: str) -> None:
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True, exist_ok=True)
    for name in names:
        (d / name).write_text("{}", encoding="utf-8")


def test_state_halted_json_alone_is_halted_without_scratch_dir(tmp_path: Path) -> None:
    _emit(tmp_path)
    _state_record(tmp_path, RID, "halted.json")
    assert not (tmp_path / RUN_DIR_ROOT / RID).exists()
    assert pr.pipeline_run_state(tmp_path, RID) == "halted"


def test_state_fire_intake_alone_is_not_halted(tmp_path: Path) -> None:
    _emit(tmp_path)
    _state_record(tmp_path, RID, "fire-intake.json")
    assert pr.state_fired(tmp_path, RID) is True
    assert pr.state_halted(tmp_path, RID) is False
    assert pr.pipeline_run_state(tmp_path, RID) == "live"


def test_archived_011519_shape_is_halted_and_fired(tmp_path: Path) -> None:
    rid = "pipeline-research-20261222T011519-ead2b3"
    _emit(tmp_path, rid)
    _state_record(tmp_path, rid, "fire-intake.json", "halted.json")
    assert pr.pipeline_run_state(tmp_path, rid) == "halted"
    assert pr.state_fired(tmp_path, rid) is True


def test_state_finished_scratch_marker_still_wins_over_state_halted(tmp_path: Path) -> None:
    _emit(tmp_path)
    _state_record(tmp_path, RID, "halted.json")
    (tmp_path / pr.finished_rel(RID)).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / pr.finished_rel(RID)).write_text("done\n", encoding="utf-8")
    assert pr.pipeline_run_state(tmp_path, RID) == "finished"


_FORMS = {
    "quoted": '{"sizing": "s/x.yaml"}',
    "compacted": '{sizing:"s/x.yaml",a:1}',
    "spaced": 'sizing  :\n  "s/x.yaml"',
    "longer word": 'presizing:"s/x.yaml"',
    "dollar word": '$sizing:"s/x.yaml"',
    "longer value": '{"sizing": "s/x.yaml.bak"}',
    "key inside a value": 'sizing:"note sizing:"s/x.yaml"',
    "key as value": 'sizing:"sizing":"s/x.yaml"',
    "escaped quotes": 'sizing:"a\\"b" sizing:"s/x.yaml"',
    "open string": 'sizing:"s/x.yaml',
    "null": "sizing:null",
    "variable": "sizing:rel",
}


@pytest.mark.parametrize("form", _FORMS)
@pytest.mark.parametrize("sizing", ["s/x.yaml", 'a"b', "s/x.yaml.bak", None, "sizing"])
def test_kept_sizings_answer_as_the_binding_pattern(tmp_path: Path, form: str, sizing: str | None) -> None:
    script = tmp_path / "s.mjs"
    script.write_text(_FORMS[form], encoding="utf-8", newline="")

    assert (json.dumps(sizing) in pr._script_sizings(script)) == bool(pr._sizing_binding(sizing).search(_FORMS[form]))


def test_kept_scripts_stay_within_the_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pr, "_SCRIPT_SIZINGS", OrderedDict())
    monkeypatch.setattr(pr, "_SCRIPT_SIZINGS_MAX", 3)
    scripts = [tmp_path / f"{i}.mjs" for i in range(5)]
    for script in scripts:
        script.write_text('sizing:"x"', encoding="utf-8")
        os.utime(script, (1000, 1000))
        pr._script_sizings(script)

    assert list(pr._SCRIPT_SIZINGS) == [os.path.abspath(s) for s in scripts[2:]]
