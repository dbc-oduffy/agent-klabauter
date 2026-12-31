"""A research re-emit carries a held run's revisions with original ids, and `research.rerun_emit` returns a call `dispatch.emit` accepts.

Fixture shapes follow the recorded 9ac7ac (d4f8a9 held, 3f6417 stale live, a70fcb unbound) and adf6d9 (two sizings,
one suffix) runs: no marker file, liveness inferred from the emission receipt plus absent halted.md/finished.md.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import research_rerun_emit_op as rerun_op
from coordinator_core.ops.dispatch_emit import pipeline_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit, _requirement_notes
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.pipeline_run import (
    _sizing_binding, carry_sources, newest_run_for_sizing, pipeline_run_state, revision_entries, revisions_rel,
)
from coordinator_core.ops.dispatch_emit.tests import test_cli_research_route as route
from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import repo, split  # noqa: F401

pytestmark = pytest.mark.complete

HELD = "pipeline-research-20261220T071700-d4f8a9"
STALE = "pipeline-research-20261220T072900-3f6417"
UNBOUND = "pipeline-repo-20261221T090000-a70fcb"
REPO_RUN = "pipeline-repo-20261221T224421-8f2739"
PARENT = "ask-20261220T071623-9ac7ac"
FIRE_OLD = "72c01ea1e17a43bcbcde1d5a24997f0e"
FIRE_NEW = "5a8dc7b25e024ddf979b37ae820e4643"
NOTE_1 = ("2026-12-20T07:48:27Z", "keep the cell A scope")
NOTE_2 = ("2026-12-20T07:48:31Z", "also cover cell B")
INDEPENDENT = "2026-12-20-goalnet-independent-evidence-audit-adf6d9.yaml"
MIDTERM = "2026-12-20-goalnet-midterm-evidence-audit-adf6d9.yaml"
EAD2B3 = "pipeline-research-20261220T011024-ead2b3"
EEBF0 = "pipeline-research-20261220T021139-0eebf0"
_BAKED_PIPELINE_FORM = {"pipeline": "repo", "brief": "x/ask.md", "scratch_dir": "/old", "target_root": "/old"}
_BASE = 1_800_000_000.0
LABELS = ["scout:1"]


def _sizing(repo: Path, monkeypatch, name: str = "2026-10-08-r.yaml") -> str:
    monkeypatch.setattr(route, "_NAME", name)
    return route._write_sizing(repo, "--research-class", "scouts", "--research-question", "What is X?")


def _bind(repo: Path, run_id: str, sizing: str | None, order: int, baked: dict | None = None) -> None:
    """An emitted run (script plus receipt, no marker file); a bound one closes against ``sizing``; ``order`` is its age rank."""
    base = repo / RUN_DIR_ROOT
    base.mkdir(parents=True, exist_ok=True)
    close = {"sizing": sizing, "run_id": run_id, "rerun_emit": baked or _BAKED_PIPELINE_FORM}
    text = f"close({json.dumps(close)})" if sizing else f"// repo run {run_id}, references {EAD2B3}/ask.md"
    script = base / f"{run_id}.workflow.mjs"
    script.write_text(text, encoding="utf-8")
    receipt = {
        "brief": f"{RUN_DIR_ROOT}/{run_id}/ask.md",
        "segments": [{"flags": {}, "lists": {}, "pipeline": "repo", "segment": "repo"}],
    }
    (base / f"{run_id}.workflow.mjs.emitted.json").write_text(json.dumps(receipt), encoding="utf-8")
    os.utime(script, (_BASE + order, _BASE + order))


def _hold(repo: Path, run_id: str) -> None:
    rec = repo / RECORD_DIR_ROOT / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "held.json").write_text(json.dumps({"holder_session": "s1"}), encoding="utf-8")


def _clear_hold(repo: Path, run_id: str) -> None:
    (repo / RECORD_DIR_ROOT / run_id / "held.json").unlink()


def _revisions(repo: Path, run_id: str, *notes: tuple[str, str]) -> None:
    path = repo / revisions_rel(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(f"## revision-{n}: {at} from pm (note)\n\n{text}\n\n" for n, (at, text) in enumerate(notes, 1)),
        encoding="utf-8",
    )


def _reemit(repo: Path, sizing: str) -> dict:
    return _dispatch_emit({"from_sizing": sizing, "target_root": str(repo), "session_id": "sess-1"})


@pytest.mark.parametrize(
    "destination, flag, custom, journal",
    [(True, False, None, True), (False, True, "kept/job", True), (True, True, None, False)],
)
def test_local_rerun_keeps_all_segments_results_and_revisions(split, monkeypatch, destination, flag, custom, journal):
    root, local = split
    registry = root / "fires"
    monkeypatch.setattr(rerun_op, "_fire_registry", lambda _root: registry)
    sizing = route._write_sizing(
        root, "--research-class", "corpus", "--research-source", "web",
        "--research-source", "notebooklm", "--research-notebooklm-need", "youtube",
        "--research-target", "notebooklm=A", *(["--research-destination", "local-only"] if destination else []),
    )
    params = {"from_sizing": sizing, "target_root": root.as_posix()}
    if flag:
        params["local_only"] = True
    if custom:
        params["scratch_dir"] = custom
    first = _dispatch_emit(dict(params))
    run = first["run_id"]
    _hold(root, run)
    _revisions(root, run, NOTE_1)
    if journal:
        _journal(registry, FIRE_OLD, run, params, 1000)
    scratch = (local / (custom or f"runs/{run}")).resolve()
    result = scratch / "web" / "result.md"
    result.parent.mkdir(exist_ok=True)
    result.write_bytes(b"already collected")
    before = json.loads(Path(first["receipt"]).read_text(encoding="utf-8"))["segments"]
    assert len(before) == 3

    call = rerun_op._handler({"run_id": run}, root)
    assert call["op"] == "dispatch.emit"
    assert call["params"]["scratch_dir"] == scratch.as_posix()
    assert call["params"]["local_only"] is True
    again = _dispatch_emit(call["params"])
    assert again["ok"] and again["run_id"] != run
    assert Path(again["scratch_dir"]) == scratch
    assert json.loads(Path(again["receipt"]).read_text(encoding="utf-8"))["segments"] == before
    assert result.read_bytes() == b"already collected"
    assert _stamped(revision_entries(root, again["run_id"])) == [("revision-1", run, *NOTE_1)]
    assert first["next_action"]["params"]["rerun_emit"]["local_only"] is True


def test_local_only_unsized_single_replays_the_ask_from_its_script(split, monkeypatch):
    root, local = split
    monkeypatch.setattr(rerun_op, "_fire_registry", lambda _root: root / "fires")
    first = _dispatch_emit({"research": True, "ask": "How does X work?", "local_only": True,
                            "target_root": root.as_posix(), "scratch_dir": (local / "custom").as_posix()})
    pipeline_run.mark_halted(root, first["run_id"], "belt")
    params = rerun_op._handler({"run_id": first["run_id"]}, root)["params"]
    assert params == {"research": True, "ask": "How does X work?", "local_only": True,
                      "target_root": root.as_posix(), "scratch_dir": (local / "custom").resolve().as_posix()}
    assert _dispatch_emit(params)["ok"]


def _new_run(reply: dict) -> str:
    return Path(reply["path"]).name[: -len(".workflow.mjs")]


def _stamped(entries: list[dict]) -> list[tuple[str, str, str, str]]:
    return [(e["id"], e["run"], e["at"], e["note"]) for e in entries]


def _journal(registry: Path, fire: str, run_id: str, emit_input: dict, mtime: float) -> None:
    path = registry / "headless" / fire / "journal.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    prompt = f"Run `coordinator-invoke dispatch.emit '{json.dumps(emit_input)}'` once."
    lines = [
        {"type": "agent", "id": "25", "prompt": prompt},
        {"type": "agent-response", "id": "25", "result": {"path": "p", "run_id": run_id}},
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))


@pytest.fixture
def fires(repo: Path, monkeypatch) -> Path:  # noqa: F811
    registry = repo / "fires"
    monkeypatch.setattr(rerun_op, "_fire_registry", lambda _root: registry)
    return registry


def _shape_9ac7ac(repo: Path, monkeypatch) -> str:
    """d4f8a9 held with two EM notes, 3f6417 newer stale live, a70fcb newest unbound repo run with duplicate bodies."""
    rel = _sizing(repo, monkeypatch)
    _bind(repo, HELD, rel, 1)
    _hold(repo, HELD)
    _revisions(repo, HELD, NOTE_1, NOTE_2)
    _bind(repo, STALE, rel, 2)
    _bind(repo, UNBOUND, None, 3)
    _revisions(repo, UNBOUND, NOTE_1, NOTE_2, ("2026-12-21T09:00:00Z", NOTE_1[1]), ("2026-12-21T09:00:01Z", NOTE_2[1]))
    return rel


def test_older_held_run_revisions_keep_original_ids_past_a_newer_stale_live_run(repo, monkeypatch) -> None:
    rel = _shape_9ac7ac(repo, monkeypatch)
    assert pipeline_run_state(repo, HELD) == "live" and pipeline_run_state(repo, STALE) == "live"
    for run in (HELD, STALE):
        assert not (repo / RUN_DIR_ROOT / run / "halted.md").exists() and not (repo / RUN_DIR_ROOT / run / "finished.md").exists()
    assert newest_run_for_sizing(repo, rel) == STALE
    assert carry_sources(repo, rel) == [HELD]

    reply = _reemit(repo, rel)
    new = _new_run(reply)

    assert new not in (HELD, STALE, UNBOUND)
    assert _stamped(revision_entries(repo, new)) == [
        ("revision-1", HELD, NOTE_1[0], NOTE_1[1]), ("revision-2", HELD, NOTE_2[0], NOTE_2[1]),
    ]
    assert [(n["id"], n["run"]) for n in _requirement_notes(repo, rel)] == [("revision-1", HELD), ("revision-2", HELD)]
    assert _sizing_binding(rel).search(Path(reply["path"]).read_text(encoding="utf-8"))


def test_an_unbound_repo_run_is_never_newest_for_sizing_nor_a_source(repo, monkeypatch) -> None:
    rel = _shape_9ac7ac(repo, monkeypatch)
    _bind(repo, REPO_RUN, None, 4)
    assert newest_run_for_sizing(repo, rel) == STALE
    assert carry_sources(repo, rel) == [HELD]
    new = _new_run(_reemit(repo, rel))
    assert {e["run"] for e in revision_entries(repo, new)} == {HELD}
    assert not any("carried from " + UNBOUND in line for line in (repo / revisions_rel(new)).read_text(encoding="utf-8").splitlines())


def test_a_hold_rewritten_after_a_clear_still_carries(repo, monkeypatch) -> None:
    rel = _shape_9ac7ac(repo, monkeypatch)
    _clear_hold(repo, HELD)
    assert carry_sources(repo, rel) == []
    assert revision_entries(repo, _new_run(_reemit(repo, rel))) == []
    _hold(repo, HELD)
    assert carry_sources(repo, rel) == [HELD]
    assert [e["id"] for e in revision_entries(repo, _new_run(_reemit(repo, rel)))] == ["revision-1", "revision-2"]


def test_the_same_text_under_two_runs_stays_two_blocks_with_their_own_ids(repo, monkeypatch) -> None:
    rel = _shape_9ac7ac(repo, monkeypatch)
    second = "pipeline-research-20261220T073500-9ac7ab"
    _bind(repo, second, rel, 2)
    _hold(repo, second)
    _revisions(repo, second, NOTE_1)
    new = _new_run(_reemit(repo, rel))
    assert [(e["id"], e["run"], e["note"]) for e in revision_entries(repo, new)] == [
        ("revision-1", HELD, NOTE_1[1]), ("revision-2", HELD, NOTE_2[1]), ("revision-1", second, NOTE_1[1]),
    ]


def test_sibling_sizings_sharing_a_suffix_never_cross_and_zero_blocks_write_no_file(repo, monkeypatch) -> None:
    independent = _sizing(repo, monkeypatch, INDEPENDENT)
    midterm = _sizing(repo, monkeypatch, MIDTERM)
    assert independent != midterm
    _bind(repo, EAD2B3, independent, 1)
    _hold(repo, EAD2B3)
    _bind(repo, EEBF0, midterm, 2)
    _hold(repo, EEBF0)
    _revisions(repo, EEBF0, NOTE_1)
    _bind(repo, REPO_RUN, None, 3)

    assert newest_run_for_sizing(repo, independent) == EAD2B3
    assert carry_sources(repo, independent) == [EAD2B3]
    assert carry_sources(repo, midterm) == [EEBF0]

    reply = _reemit(repo, independent)
    new = _new_run(reply)
    assert _sizing_binding(independent).search(Path(reply["path"]).read_text(encoding="utf-8"))
    assert not (repo / revisions_rel(new)).exists()
    assert revision_entries(repo, new) == []


def test_the_op_returns_the_research_route_ignoring_the_baked_form_and_dispatch_emit_accepts_it(repo, fires, monkeypatch) -> None:
    rel = _shape_9ac7ac(repo, monkeypatch)
    _journal(fires, FIRE_OLD, HELD, {"from_sizing": rel, "subjects": [], "target_root": repo.as_posix()}, 1000)
    assert "pipeline" in json.loads((repo / RUN_DIR_ROOT / f"{HELD}.workflow.mjs").read_text()[len("close("):-1])["rerun_emit"]
    before = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))

    reply = rerun_op._handler({"run_id": HELD}, repo)

    assert sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*")) == before
    assert reply["ok"] is True and reply["op"] == "dispatch.emit"
    assert reply["params"]["from_sizing"] == rel
    assert "pipeline" not in reply["params"] and reply["params"]["target_root"] == repo.as_posix()

    emitted = _dispatch_emit(dict(reply["params"]))
    assert _sizing_binding(rel).search(Path(emitted["path"]).read_text(encoding="utf-8"))
    assert [e["id"] for e in revision_entries(repo, _new_run(emitted))] == ["revision-1", "revision-2"]


def test_the_op_takes_each_childs_input_from_the_fire_that_emitted_it(repo, fires, monkeypatch) -> None:
    rel = _shape_9ac7ac(repo, monkeypatch)
    (repo / RECORD_DIR_ROOT / PARENT).mkdir(parents=True)
    (repo / RECORD_DIR_ROOT / PARENT / "fire-intake.json").write_text(json.dumps({"fire": FIRE_NEW}), encoding="utf-8")
    _hold(repo, STALE)
    _journal(fires, FIRE_OLD, HELD, {"from_sizing": rel, "ask": "older fire", "chain_parent": PARENT}, 1000)
    _journal(fires, FIRE_NEW, STALE, {"from_sizing": rel, "ask": "newer fire", "chain_parent": PARENT}, 2000)

    assert rerun_op._handler({"run_id": HELD}, repo)["params"]["ask"] == "older fire"
    assert rerun_op._handler({"run_id": STALE}, repo)["params"]["ask"] == "newer fire"


def test_the_op_refuses_when_no_fire_journal_names_the_run(repo, fires, monkeypatch) -> None:
    rel = _shape_9ac7ac(repo, monkeypatch)
    _journal(fires, FIRE_NEW, STALE, {"from_sizing": rel, "chain_parent": PARENT}, 2000)
    with pytest.raises(CallerFacingValidationError, match="no fire journal records"):
        rerun_op._handler({"run_id": HELD}, repo)


def test_the_op_refuses_a_run_that_is_neither_halted_nor_held(repo, fires, monkeypatch) -> None:
    rel = _shape_9ac7ac(repo, monkeypatch)
    _journal(fires, FIRE_NEW, STALE, {"from_sizing": rel}, 2000)
    with pytest.raises(CallerFacingValidationError, match="neither halted nor held"):
        rerun_op._handler({"run_id": STALE}, repo)


def test_a_parent_whose_sizing_moved_to_a_retry_leaves_the_childs_original_sizing(repo, fires, monkeypatch) -> None:
    independent = _sizing(repo, monkeypatch, INDEPENDENT)
    midterm = _sizing(repo, monkeypatch, MIDTERM)
    adf6d9 = "ask-20261220T010852-adf6d9"
    parent = repo / RECORD_DIR_ROOT / adf6d9
    parent.mkdir(parents=True)
    (parent / "run.json").write_text(json.dumps({"sizing_rel": midterm, "earlier_sizings": [independent]}), encoding="utf-8")
    (parent / "halted.json").write_text(json.dumps({"sizing_rel": midterm}), encoding="utf-8")
    _bind(repo, EAD2B3, independent, 1)
    _hold(repo, EAD2B3)
    _bind(repo, EEBF0, midterm, 2)
    _hold(repo, EEBF0)
    _journal(fires, "f-independent", EAD2B3, {"from_sizing": independent, "subjects": [], "chain_parent": adf6d9}, 1000)
    _journal(fires, "f-midterm", EEBF0, {"from_sizing": midterm, "subjects": [], "chain_parent": adf6d9}, 2000)

    assert rerun_op._handler({"run_id": EAD2B3}, repo)["params"]["from_sizing"] == independent
    assert rerun_op._handler({"run_id": EEBF0}, repo)["params"]["from_sizing"] == midterm


def test_an_emit_input_sizing_that_disagrees_with_the_research_close_sizing_refuses(repo, fires, monkeypatch) -> None:
    independent = _sizing(repo, monkeypatch, INDEPENDENT)
    midterm = _sizing(repo, monkeypatch, MIDTERM)
    _bind(repo, EAD2B3, independent, 1)
    _hold(repo, EAD2B3)
    _journal(fires, "f1", EAD2B3, {"from_sizing": midterm, "subjects": []}, 1000)
    with pytest.raises(CallerFacingValidationError, match="disagree"):
        rerun_op._handler({"run_id": EAD2B3}, repo)


def test_the_carry_helpers_stay_wired_to_the_registered_op() -> None:
    import coordinator_core.ops  # noqa: F401
    from coordinator_core.ipc import _REGISTRY

    assert rerun_op.OP_KEY in _REGISTRY and callable(pipeline_run.carry_sources)


def _executed_fire(registry: Path, fire: str, run_id: str, index: bytes) -> str:
    artifact = registry / "headless" / fire
    (artifact / "agents").mkdir(parents=True, exist_ok=True)
    (artifact / "agents" / "transcript-index.jsonl").write_bytes(index)
    (registry / f"{fire}.json").write_text(
        json.dumps({
            "fire_id": fire, "script_path": f"/x/{RUN_DIR_ROOT}/{run_id}.workflow.mjs", "artifact_dir": str(artifact),
        }),
        encoding="utf-8",
    )
    return "sha256:" + hashlib.sha256(index).hexdigest()


def test_a_labels_re_emit_writes_the_carry_record_and_leaves_the_script_bytes_unchanged(repo, fires, monkeypatch) -> None:
    rel = _shape_9ac7ac(repo, monkeypatch)
    _journal(fires, FIRE_NEW, HELD, {"from_sizing": rel, "subjects": [], "target_root": repo.as_posix()}, 1000)
    digest = _executed_fire(fires, FIRE_OLD, HELD, b'{"agent":"scout-1"}\n')
    params = rerun_op._handler({"run_id": HELD}, repo)["params"]

    plain = _dispatch_emit({**params, "session_id": "sess-1"})
    plain_run = _new_run(plain)
    assert not (repo / RECORD_DIR_ROOT / plain_run / "scout-carry.json").exists()

    labelled = _dispatch_emit({**params, "session_id": "sess-1", "labels": LABELS})
    run = _new_run(labelled)
    record = json.loads((repo / RECORD_DIR_ROOT / run / "scout-carry.json").read_text(encoding="utf-8"))
    assert record == {"source_run_id": HELD, "fire": FIRE_OLD, "inventory_digest": digest}
    assert hashlib.sha256(Path(labelled["path"]).read_bytes()).hexdigest() == labelled["sha256"]
    assert "scout-carry" not in Path(labelled["path"]).read_text(encoding="utf-8")


def test_a_labels_emit_whose_scratch_names_no_halted_or_held_run_writes_no_record(repo, monkeypatch) -> None:
    rel = _sizing(repo, monkeypatch)
    emitted = _dispatch_emit({"from_sizing": rel, "target_root": str(repo), "session_id": "sess-1", "labels": LABELS})
    assert not (repo / RECORD_DIR_ROOT / _new_run(emitted) / "scout-carry.json").exists()
