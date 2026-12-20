"""lineage_stop_after follows run.json ancestry; write_stop_after_marker is the one marker writer."""
from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import ask_contract as ac
from pathlib import Path


def _run(root, rid, *, marker=None, **links) -> Path:
    d = ac.record_dir(root, rid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps(links), encoding="utf-8")
    if marker:
        ac.write_stop_after_marker(d, marker, "em")
    return d


def test_marker_roundtrip(tmp_path: Path) -> None:
    d = _run(tmp_path, "r1")
    m = ac.write_stop_after_marker(d, "plan", "  a   b ")
    on_disk = json.loads((d / ac.STOP_AFTER_FILE).read_text())
    assert on_disk == m and m["stop_after"] == "plan" and m["from"] == "a b"


def test_own_marker_and_unmarked(tmp_path: Path) -> None:
    _run(tmp_path, "r1", marker="plan")
    _run(tmp_path, "r2")
    assert ac.lineage_stop_after(tmp_path, "r1") == "plan"
    assert ac.lineage_stop_after(tmp_path, "r2") is None


def test_each_lineage_key_inherits(tmp_path: Path) -> None:
    _run(tmp_path, "parent", marker="plan")
    for key in ac.LINEAGE_KEYS:
        _run(tmp_path, f"child-{key}", **{key: "parent"})
        assert ac.lineage_stop_after(tmp_path, f"child-{key}") == "plan", key


def test_grandparent_and_non_plan_marker_refused(tmp_path: Path) -> None:
    _run(tmp_path, "gp", marker="plan")
    _run(tmp_path, "p", chain_parent="gp")
    _run(tmp_path, "c", resumed_from="p")
    assert ac.lineage_stop_after(tmp_path, "c") == "plan"
    d = _run(tmp_path, "other")
    (d / ac.STOP_AFTER_FILE).write_text(json.dumps({"stop_after": "execute"}))
    _run(tmp_path, "c2", chain_parent="other")
    assert ac.lineage_stop_after(tmp_path, "c2") is None


def test_cycle_missing_and_unsafe_ids(tmp_path: Path) -> None:
    _run(tmp_path, "a", chain_parent="b")
    _run(tmp_path, "b", chain_parent="a")
    assert ac.lineage_stop_after(tmp_path, "a") is None
    _run(tmp_path, "m", chain_parent="ghost")
    assert ac.lineage_stop_after(tmp_path, "m") is None
    assert ac.lineage_stop_after(tmp_path, "../x") is None


def test_depth_bound(tmp_path: Path) -> None:
    _run(tmp_path, "n0", marker="plan")
    n = ac._LINEAGE_MAX_DEPTH + 2
    for i in range(1, n):
        _run(tmp_path, f"n{i}", chain_parent=f"n{i - 1}")
    assert ac.lineage_stop_after(tmp_path, "n3") == "plan"
    assert ac.lineage_stop_after(tmp_path, f"n{n - 1}") is None


def test_emit_inheritance_skips_a_resumed_parked_run_but_keeps_chain_parent_and_unparked_resume(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.op import _inherited_stop_after

    _run(tmp_path, "ask-root", marker="plan")
    parked = _run(tmp_path, "warp-parked", chain_parent="ask-root")
    (parked / "halted.json").write_text(json.dumps({"status": "halted", "halted": "parked"}))
    halted = _run(tmp_path, "warp-halted", chain_parent="ask-root")
    (halted / "halted.json").write_text(json.dumps({"status": "halted", "halted": "gate"}))
    assert _inherited_stop_after(tmp_path, "new", None, "warp-parked") is None
    assert _inherited_stop_after(tmp_path, "new", None, "warp-halted") == "plan"
    assert _inherited_stop_after(tmp_path, "new", "ask-root", "warp-parked") == "plan"


def test_source_names_marker_run_sender_and_own_vs_inherited(tmp_path: Path) -> None:
    _run(tmp_path, "root", marker="plan")
    _run(tmp_path, "child", chain_parent="root")
    assert ac.stop_after_source(tmp_path, "root") == {"run_id": "root", "from": "em", "inherited": False}
    assert ac.stop_after_source(tmp_path, "child") == {"run_id": "root", "from": "em", "inherited": True}
    assert ac.stop_after_source(tmp_path, "nobody") is None


def test_resume_edge_to_a_parked_ancestor_is_discharged_but_chain_parent_is_not(tmp_path: Path) -> None:
    parked = _run(tmp_path, "parked", marker="plan")
    (parked / "halted.json").write_text(json.dumps({"halted": "parked"}))
    for key in ("resumes_ask", "resumed_from", "reserved_parent"):
        _run(tmp_path, f"via-{key}", **{key: "parked"})
        assert ac.stop_after_source(tmp_path, f"via-{key}") is None, key
    _run(tmp_path, "via-chain", chain_parent="parked")
    assert ac.stop_after_source(tmp_path, "via-chain")["run_id"] == "parked"
    assert ac.stop_after_source(tmp_path, "parked")["inherited"] is False


def test_a_discharged_ancestor_hides_its_own_ancestry_but_an_unparked_resume_still_inherits(tmp_path: Path) -> None:
    _run(tmp_path, "gp", marker="plan")
    parked = _run(tmp_path, "p", chain_parent="gp")
    (parked / "halted.json").write_text(json.dumps({"halted": "parked"}))
    _run(tmp_path, "c", resumed_from="p")
    assert ac.lineage_stop_after(tmp_path, "c") is None
    halted = _run(tmp_path, "h", chain_parent="gp")
    (halted / "halted.json").write_text(json.dumps({"halted": "gate"}))
    _run(tmp_path, "c2", resumed_from="h")
    assert ac.stop_after_source(tmp_path, "c2") == {"run_id": "gp", "from": "em", "inherited": True}


def _halt(d: Path, **fields) -> None:
    (d / "halted.json").write_text(json.dumps({"status": "halted", **fields}))


def test_a_sized_xs_halt_does_not_discharge_its_marker_over_a_resume_edge(tmp_path: Path) -> None:
    xs = _run(tmp_path, "xs", marker="plan")
    _halt(xs, halted="parked", sized_xs=True)
    _run(tmp_path, "again", resumed_from="xs")
    assert ac.stop_after_source(tmp_path, "again")["run_id"] == "xs"
    _halt(xs, halted="parked")
    assert ac.stop_after_source(tmp_path, "again") is None


def test_clear_drops_the_marker_and_every_ancestor_edge(tmp_path: Path) -> None:
    _run(tmp_path, "gp", marker="plan")
    xs = _run(tmp_path, "xs", marker="plan", chain_parent="gp")
    _halt(xs, halted="parked", sized_xs=True)
    ac.write_stop_after_clear(tmp_path, xs)
    assert not (xs / ac.STOP_AFTER_FILE).exists()
    assert json.loads((xs / ac.RESUME_PARK_CUT_FILE).read_text()) == {"cut": "clear"}
    assert ac.stop_after_source(tmp_path, "xs") is None
    _run(tmp_path, "again", resumed_from="xs")
    assert ac.stop_after_source(tmp_path, "again") is None
    assert ac.lineage_stop_after(tmp_path, "again") is None


def test_a_revise_after_clear_rearms_the_runs_own_marker_only(tmp_path: Path) -> None:
    _run(tmp_path, "gp", marker="plan")
    xs = _run(tmp_path, "xs", chain_parent="gp")
    ac.write_stop_after_clear(tmp_path, xs)
    ac.write_stop_after_marker(xs, "plan", "em")
    assert ac.stop_after_source(tmp_path, "xs") == {"run_id": "xs", "from": "em", "inherited": False}


def test_resume_cut_writer_never_overwrites_a_clear_cut(tmp_path: Path) -> None:
    _run(tmp_path, "gp", marker="plan")
    xs = _run(tmp_path, "xs", chain_parent="gp")
    ac.write_stop_after_clear(tmp_path, xs)
    assert ac.write_resume_park_cut(tmp_path, xs) is False
    assert json.loads((xs / ac.RESUME_PARK_CUT_FILE).read_text()) == {"cut": "clear"}


def test_stop_after_cleared_reads_the_run_and_its_resumers(tmp_path: Path) -> None:
    xs = _run(tmp_path, "xs", marker="plan")
    assert ac.stop_after_cleared(tmp_path, "xs") is False
    ac.write_stop_after_clear(tmp_path, xs)
    _run(tmp_path, "again", resumed_from="xs")
    _run(tmp_path, "chained", chain_parent="xs")
    assert ac.stop_after_cleared(tmp_path, "xs") is True
    assert ac.stop_after_cleared(tmp_path, "again") is True
    assert ac.stop_after_cleared(tmp_path, "chained") is False
    assert ac.stop_after_cleared(tmp_path, "nobody") is False
