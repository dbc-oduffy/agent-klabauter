"""hunk_provenance.unproduced_hunks: foreign, own-only, kept-blob, CRLF, interleaved, zero-spawn."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.git import git_dir, git_objects, git_state
from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import kept_work, peer_hunk_gate

PATH = "src/target.py"
ME = "ask-20261025T000000-aaaaaa"
PEER = "ask-20261024T000000-bbbbbb"


def _text(edits: dict[int, str]) -> bytes:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11)).encode()


@pytest.fixture
def world(tmp_path, monkeypatch):
    blobs: dict[str, bytes] = {}
    state: dict = {"baseline": None, "head": None, "owner": []}

    def no_spawn(*a, **k):
        raise AssertionError("unproduced_hunks must not spawn")

    def put(data: bytes) -> str:
        sha = f"{len(blobs) + 1:040x}"
        blobs[sha] = data
        return sha

    monkeypatch.setattr(subprocess, "run", no_spawn)
    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    monkeypatch.setattr(git_dir, "resolve_git_common_dir", lambda root: tmp_path / ".git")
    monkeypatch.setattr(git_objects, "read_object", lambda cd, sha: ("blob", blobs[sha]) if sha in blobs else None)
    monkeypatch.setattr(
        git_state, "head_blobs", lambda root, paths: {PATH: (0o100644, state["head"])} if state["head"] else {}
    )
    monkeypatch.setattr(hha, "_baseline", lambda root, run: state["baseline"])
    monkeypatch.setattr(kept_work, "checkin_form", lambda root, rel, data: data.replace(b"\r\n", b"\n"))
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [(PATH, owner) for owner in state["owner"]])

    class World:
        root = tmp_path

        @staticmethod
        def tree(data: bytes):
            (tmp_path / "src").mkdir(exist_ok=True)
            (tmp_path / PATH).write_bytes(data)

        @staticmethod
        def head(data: bytes):
            state["head"] = put(data)

        @staticmethod
        def baseline(data: bytes):
            state["baseline"] = {PATH: put(data)}

        @staticmethod
        def owner(*ids: str):
            state["owner"] = list(ids)

        @staticmethod
        def halted(run: str):
            d = tmp_path / "state" / "warp" / run
            d.mkdir(parents=True, exist_ok=True)
            (d / "halted.json").write_text(json.dumps({"status": "halted", "run_id": run}), encoding="utf-8")

        @staticmethod
        def store(data: bytes) -> str:
            return put(data)

        @staticmethod
        def kept(raw_sha: str, run: str = ME):
            d = tmp_path / "state" / "warp" / run
            d.mkdir(parents=True, exist_ok=True)
            (d / "kept.json").write_text(json.dumps({"post_checkpoint": {PATH: raw_sha}}), encoding="utf-8")

    return World


def _run(w):
    return hp.unproduced_hunks(w.root, ME, [PATH], own_plan="plan-a")


def test_peer_hunk_in_baseline_is_refused_naming_path_and_owner(world):
    world.head(_text({}))
    world.baseline(_text({2: "PEER"}))  # peer wrote line 2 before this run staged
    world.tree(_text({2: "PEER", 8: "OWN"}))
    world.owner(PEER)
    found = _run(world)
    assert len(found) == 1
    assert found[0].reason == hp.FOREIGN_HUNK_UNPRODUCED
    assert found[0].path == PATH
    assert PEER in found[0].detail and "2" in found[0].detail


def test_owner_unknown_when_no_co_declarer(world):
    world.head(_text({}))
    world.baseline(_text({2: "PEER"}))
    world.tree(_text({2: "PEER"}))
    found = _run(world)
    assert [f.reason for f in found] == [hp.FOREIGN_HUNK_UNPRODUCED]
    assert hp.UNKNOWN_OWNER in found[0].detail


def test_own_hunks_only_lands(world):
    world.head(_text({}))
    world.baseline(_text({}))
    world.tree(_text({3: "OWN", 9: "OWN2"}))
    assert _run(world) == []


def test_interleaved_peer_hunk_between_own_hunks_is_found_by_content(world):
    world.head(_text({}))
    world.baseline(_text({5: "PEER"}))
    world.tree(_text({2: "OWN", 5: "PEER", 8: "OWN"}))
    found = _run(world)
    assert len(found) == 1
    assert "5" in found[0].detail and "2" not in found[0].detail.split("lines")[1].split("were")[0]


def test_kept_blob_equal_is_produced(world):
    world.head(_text({}))
    world.baseline(_text({2: "PEER"}))
    data = _text({2: "PEER", 8: "OWN"})
    world.tree(data)
    world.kept(kept_work.blob_sha(data))
    assert _run(world) == []


def test_block_in_own_and_peer_kept_blobs_is_produced_but_peer_only_block_is_refused(world):
    world.head(_text({}))
    world.baseline(_text({2: "SHARED", 6: "PEERONLY"}))
    world.tree(_text({2: "SHARED", 6: "PEERONLY"}))
    own_blob = world.store(_text({2: "SHARED"}))
    peer_blob = world.store(_text({2: "SHARED", 6: "PEERONLY"}))
    world.kept(own_blob)
    world.kept(peer_blob, run=PEER)
    found = _run(world)
    assert len(found) == 1
    assert "6" in found[0].detail.split("lines")[1].split("were")[0]
    assert "2" not in found[0].detail.split("lines")[1].split("were")[0]


def test_crlf_worktree_compares_in_checkin_form(world):
    world.head(_text({}))
    world.baseline(_text({}))
    world.tree(_text({4: "OWN"}).replace(b"\n", b"\r\n"))
    assert _run(world) == []
    world.baseline(_text({4: "OWN"}))  # same hunk already staged-against: no producing row
    assert len(_run(world)) == 1


def test_unknown_baseline_holds(world):
    world.head(_text({}))
    world.tree(_text({4: "X"}))
    found = _run(world)
    assert [f.reason for f in found] == [hp.FOREIGN_HUNK_UNPRODUCED]
    assert "unreadable" in found[0].detail


def test_tracked_path_without_baseline_settles_to_head_with_the_no_baseline_owner(world):
    world.head(_text({}))
    world.tree(_text({4: "X"}))
    settled: dict = {}
    found = hp.unproduced_hunks(world.root, ME, [PATH], own_plan="plan-a", settled=settled)
    assert found == []
    assert settled[PATH]["owner"] == hp.NO_BASELINE_OWNER
    assert settled[PATH]["blob"] == f"{1:040x}"


def test_untracked_path_without_baseline_stays_a_finding_even_with_settled(world):
    world.tree(_text({4: "X"}))
    settled: dict = {}
    found = hp.unproduced_hunks(world.root, ME, [PATH], own_plan="plan-a", settled=settled)
    assert [f.reason for f in found] == [hp.FOREIGN_HUNK_UNPRODUCED]
    assert settled == {}


@pytest.mark.parametrize("rel", [f"docs/delivery/{ME}.md", f"state/warp/{ME}/record.json"])
def test_run_own_artifact_without_baseline_resolves_as_own(world, rel):
    world.head(b"")
    (world.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (world.root / rel).write_bytes(b"delivery\n")
    assert hp.unproduced_hunks(world.root, ME, [rel], own_plan="plan-a") == []


def test_run_own_sizing_without_baseline_resolves_as_own(world, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_artifact_ownership as rao

    rel = "state/sizings/own-sizing.json"
    monkeypatch.setattr(rao, "own_artifact_paths", lambda root, run: rao.OwnArtifacts(sizings=frozenset({rel})))
    world.head(b"")
    (world.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (world.root / rel).write_bytes(b"{}")
    assert hp.unproduced_hunks(world.root, ME, [rel], own_plan="plan-a") == []
    other = "state/sizings/peer-sizing.json"
    (world.root / other).write_bytes(b"{}")
    assert [f.reason for f in hp.unproduced_hunks(world.root, ME, [other], own_plan="plan-a")] == [
        hp.FOREIGN_HUNK_UNPRODUCED
    ]


def test_foreign_doc_without_baseline_is_withheld_not_own(world):
    rel = f"docs/delivery/{PEER}.md"
    world.head(b"")
    (world.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (world.root / rel).write_bytes(b"delivery\n")
    found = hp.unproduced_hunks(world.root, ME, [rel], own_plan="plan-a")
    assert [f.reason for f in found] == [hp.FOREIGN_HUNK_UNPRODUCED]
    assert "unreadable" in found[0].detail


def test_reminted_run_lands_predecessor_plan_without_baseline_and_foreign_path_still_refuses(world):
    stem = "2026-11-13-engine-self-heal-under-io-load-69218f"
    sizing = f"state/sizings/2026-11/{stem}.yaml"
    plan = "docs/plans/2026-11/2026-11-13-hnd-engine-self-heal-under-io-load-036a40.md"
    foreign = "docs/plans/2026-11/2026-11-13-peer-plan.md"
    parked = f"warp-{stem}-20261113T171550-fab132"
    reminted = f"warp-{stem}-20261113T173919-b01649"
    for rel, body in ((sizing, f'plan: "{plan}"\n'), (plan, f'---\nsizing_object: "{sizing}"\n---\n'), (foreign, "x\n")):
        (world.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (world.root / rel).write_text(body, encoding="utf-8")
    for rid in (parked, reminted):
        (world.root / f"state/warp/{rid}").mkdir(parents=True, exist_ok=True)
        (world.root / f"state/warp/{rid}/run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8")
    world.head(b"")
    assert hp.unproduced_hunks(world.root, reminted, [plan], own_plan="plan-a") == []
    found = hp.unproduced_hunks(world.root, reminted, [foreign], own_plan="plan-a")
    assert [f.reason for f in found] == [hp.FOREIGN_HUNK_UNPRODUCED]
    assert "NoWriteBaseline" in found[0].detail


def _settle(world, monkeypatch, *, non_live: bool, owners=(PEER,)):
    from coordinator_core.ops.dispatch_emit import co_declared_settle

    seen: dict = {}

    def fake_blob(root, path, head_bytes, hunks):
        seen["hunks"] = [(h.old_start, h.old_len, h.new_start, h.new_len) for h in hunks]
        return "b" * 40

    monkeypatch.setattr(co_declared_settle, "settled_blob", fake_blob)
    monkeypatch.setattr(hp, "_non_live", lambda root, owner: non_live)
    world.head(_text({}))
    world.baseline(_text({2: "PEER"}))
    world.tree(_text({2: "PEER", 8: "OWN"}))
    world.owner(*owners)
    settled: dict = {}
    found = hp.unproduced_hunks(world.root, ME, [PATH], own_plan="plan-a", settled=settled)
    return found, settled, seen


def test_non_live_owner_settles_the_path_to_the_own_hunks(world, monkeypatch):
    """The owner is halted: a non-live owner with no blob record is named only when halted."""
    world.halted(PEER)
    found, settled, seen = _settle(world, monkeypatch, non_live=True)
    assert found == []
    assert settled == {PATH: {"blob": "b" * 40, "owner": PEER, "lines": "2"}}
    assert seen["hunks"] == [(8, 1, 8, 1)]


def test_live_owner_keeps_the_finding_and_settles_nothing(world, monkeypatch):
    found, settled, _seen = _settle(world, monkeypatch, non_live=False)
    assert [f.reason for f in found] == [hp.FOREIGN_HUNK_UNPRODUCED]
    assert settled == {}


def test_one_live_owner_among_non_live_ones_keeps_the_finding(world, monkeypatch):
    other = "ask-20261024T000000-cccccc"
    _settle(world, monkeypatch, non_live=True, owners=(PEER, other))
    monkeypatch.setattr(hp, "_non_live", lambda root, owner: owner == PEER)
    settled: dict = {}
    found = hp.unproduced_hunks(world.root, ME, [PATH], own_plan="plan-a", settled=settled)
    assert [f.reason for f in found] == [hp.FOREIGN_HUNK_UNPRODUCED] and settled == {}


def test_unknown_owner_settles_out_and_the_run_keeps_its_own_hunks(world, monkeypatch):
    found, settled, seen = _settle(world, monkeypatch, non_live=True, owners=())
    assert found == []
    assert settled == {PATH: {"blob": "b" * 40, "owner": hp.UNKNOWN_OWNER, "lines": "2"}}
    assert seen["hunks"] == [(8, 1, 8, 1)]


def test_foreign_hunk_finding_is_provenance_never_a_refusal():
    from coordinator_core.ops.dispatch_emit.landing_refusal_kinds import is_refusal

    assert not is_refusal(hp.FOREIGN_HUNK_UNPRODUCED)


def test_unchanged_path_yields_nothing(world):
    world.head(_text({}))
    world.tree(_text({}))
    assert _run(world) == []


def _peer_world(world, monkeypatch, *, live_owner: bool):
    from coordinator_core.ops.dispatch_emit import co_declared_settle

    seen: dict = {}

    def fake_blob(root, path, head_bytes, hunks):
        seen["hunks"] = [(h.old_start, h.old_len, h.new_start, h.new_len) for h in hunks]
        return "c" * 40

    monkeypatch.setattr(co_declared_settle, "settled_blob", fake_blob)
    monkeypatch.setattr(hp, "_non_live", lambda root, owner: not live_owner)
    world.head(_text({}))
    world.baseline(_text({2: "PEER"}))
    world.tree(_text({2: "PEER", 8: "OWN"}))
    world.owner(PEER)
    return seen


@pytest.mark.parametrize("live_owner", [True, False])
def test_peer_split_keeps_only_the_own_hunks_whatever_the_owner_liveness(world, monkeypatch, live_owner):
    """The non-live owner is halted: with no blob record only a halted one is still named."""
    world.halted(PEER)
    seen = _peer_world(world, monkeypatch, live_owner=live_owner)
    split, unsettled = hp.peer_split(world.root, ME, [PATH])
    assert split == {PATH: {"blob": "c" * 40, "owner": PEER, "lines": "2,1"}} and unsettled == {}
    assert seen["hunks"] == [(8, 1, 8, 1)]


def test_peer_split_names_each_peer_hunk_span_not_one_whole_file_range(world, monkeypatch):
    from coordinator_core.ops.dispatch_emit import co_declared_settle

    monkeypatch.setattr(co_declared_settle, "settled_blob", lambda *a, **k: "c" * 40)
    monkeypatch.setattr(hp, "_non_live", lambda root, owner: False)
    world.head(_text({}))
    world.baseline(_text({2: "PEER", 9: "PEER"}))
    world.tree(_text({2: "PEER", 5: "OWN", 9: "PEER"}))
    world.owner(PEER)
    split, _ = hp.peer_split(world.root, ME, [PATH])
    assert split[PATH]["lines"] == "2,1, 9,1"


def test_peer_split_names_separate_spans_in_a_file_past_the_match_bound(world, monkeypatch):
    from coordinator_core.ops.dispatch_emit import co_declared_settle

    monkeypatch.setattr(co_declared_settle, "settled_blob", lambda *a, **k: "c" * 40)
    monkeypatch.setattr(hp, "_non_live", lambda root, owner: False)
    n = 700

    def big(edits: dict) -> bytes:
        return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, n + 1)).encode()

    world.head(big({}))
    world.baseline(big({20: "PEER", 680: "PEER"}))
    world.tree(big({20: "PEER", 680: "PEER", 300: "OWN"}))
    world.owner(PEER)
    split, _ = hp.peer_split(world.root, ME, [PATH])
    assert split[PATH]["lines"] == "20,1, 680,1"


def test_peer_split_of_an_own_only_file_names_nothing(world):
    world.head(_text({}))
    world.baseline(_text({}))
    world.tree(_text({8: "OWN"}))
    assert hp.peer_split(world.root, ME, [PATH]) == ({}, {})


def test_peer_split_names_the_owner_when_the_path_cannot_be_split(world, monkeypatch):
    _peer_world(world, monkeypatch, live_owner=True)
    monkeypatch.setattr(hp, "_settled_blob", lambda *a, **k: (_ for _ in ()).throw(ValueError("no")))
    split, unsettled = hp.peer_split(world.root, ME, [PATH])
    assert split == {} and unsettled == {PATH: {"owner": PEER, "lines": "2,1"}}


def test_peer_split_unreadable_provenance_names_a_co_declaring_peer_only(world, monkeypatch):
    world.head(_text({}))
    world.tree(_text({2: "PEER"}))
    world.baseline(_text({}))
    monkeypatch.setattr(hp, "_unproduced", lambda *a, **k: (_ for _ in ()).throw(ValueError("coarse")))
    world.owner()
    monkeypatch.setattr(hp, "_halted_holder", lambda *a, **k: None)
    assert hp.peer_split(world.root, ME, [PATH]) == ({}, {})
    world.owner(PEER)
    assert hp.peer_split(world.root, ME, [PATH]) == ({}, {PATH: {"owner": PEER, "lines": hp.UNATTRIBUTABLE_LINES}})


def _record_writes(world, *paths: str) -> None:
    d = world.root / "state" / "warp" / ME
    d.mkdir(parents=True, exist_ok=True)
    (d / "run-outcome.json").write_text(
        json.dumps({"inline_review": {"prep": {"slice_files": list(paths)}}}), encoding="utf-8"
    )


def test_peer_split_attributes_a_baseline_held_hunk_to_the_run_whose_kept_blob_carries_it(world):
    world.head(_text({}))  # run base: lacks the edit
    world.baseline(_text({2: "OWN"}))  # re-staged after the run's own edit
    world.tree(_text({2: "OWN"}))
    assert hp.peer_split(world.root, ME, [PATH]) == ({}, {})
    assert [finding.reason for finding in _run(world)] == [hp.FOREIGN_HUNK_UNPRODUCED]
    world.kept(world.store(_text({2: "OWN", 5: "KEPT"})))
    assert hp.peer_split(world.root, ME, [PATH]) == ({}, {})
    assert hp.unproduced_hunks(world.root, ME, [PATH], own_plan="plan-a") == []


def test_baseline_held_peer_hunk_in_a_declared_path_is_not_credited_by_the_path_record(world):
    world.head(_text({}))
    world.baseline(_text({2: "PEER"}))
    world.tree(_text({2: "PEER"}))
    _record_writes(world, PATH)  # path-level record: lists the path, carries no hunk
    found = _run(world)
    assert [f.reason for f in found] == [hp.FOREIGN_HUNK_UNPRODUCED]
    assert found[0].detail.startswith("committed lines 2 ")


def test_restaged_own_edit_is_credited_from_the_kept_blob(world):
    world.head(_text({}))
    world.baseline(_text({2: "OWN"}))
    world.tree(_text({2: "OWN"}))
    world.kept(world.store(_text({2: "OWN", 5: "KEPT"})))
    assert _run(world) == []
    assert hp.peer_split(world.root, ME, [PATH]) == ({}, {})


def test_hunk_carried_by_my_and_a_co_declaring_runs_kept_blob_is_this_runs_own(world):
    world.head(_text({}))
    world.baseline(_text({2: "SHARED"}))
    world.tree(_text({2: "SHARED"}))
    world.owner(PEER)
    world.kept(world.store(_text({2: "SHARED", 5: "KEPT"})))
    world.kept(world.store(_text({2: "SHARED", 6: "THEIRS"})), run=PEER)
    assert _run(world) == []


def test_kept_blob_of_a_run_that_does_not_hold_the_path_does_not_exclude_my_hunk(world):
    world.head(_text({}))
    world.baseline(_text({2: "OWN"}))
    world.tree(_text({2: "OWN"}))
    world.owner()
    world.kept(world.store(_text({2: "OWN", 5: "KEPT"})))
    world.kept(world.store(_text({2: "OWN"})), run=PEER)
    assert _run(world) == []


def test_run_without_kept_json_credits_no_baseline_held_hunk(world):
    world.head(_text({}))
    world.baseline(_text({2: "OWN"}))
    world.tree(_text({2: "OWN"}))
    assert [f.reason for f in _run(world)] == [hp.FOREIGN_HUNK_UNPRODUCED]


def test_a_hunk_inside_the_baseline_delta_stays_own_beside_an_unattributed_baseline_hunk(world):
    world.head(_text({}))
    world.baseline(_text({2: "PEER"}))
    world.tree(_text({2: "PEER", 8: "OWN"}))
    found = _run(world)
    assert [f.reason for f in found] == [hp.FOREIGN_HUNK_UNPRODUCED]
    assert found[0].detail.startswith("committed lines 2 ")


def test_peer_split_keeps_a_baseline_hunk_when_the_record_lists_another_path(world):
    world.head(_text({}))
    world.baseline(_text({2: "UNATTRIBUTED"}))
    world.tree(_text({2: "UNATTRIBUTED"}))
    _record_writes(world, "src/other.py")
    assert hp.peer_split(world.root, ME, [PATH]) == ({}, {})
    assert [finding.reason for finding in _run(world)] == [hp.FOREIGN_HUNK_UNPRODUCED]


def _foreign_baseline_tree(world):
    world.head(_text({}))
    world.baseline(_text({2: "PEER"}))
    data = _text({2: "PEER", 8: "OWN"})
    world.tree(data)
    return kept_work.blob_sha(data)


def test_a_same_sizing_predecessors_kept_blob_is_this_runs_work(world, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_artifact_ownership as rao

    pred = "ask-20261024T000000-cccccc"
    monkeypatch.setattr(rao, "own_artifact_paths", lambda root, run: rao.OwnArtifacts(predecessors=(pred,)))
    world.kept(_foreign_baseline_tree(world), run=pred)
    assert _run(world) == []


def test_a_non_predecessors_kept_blob_is_not_this_runs_work(world, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_artifact_ownership as rao

    monkeypatch.setattr(rao, "own_artifact_paths", lambda root, run: rao.OwnArtifacts(predecessors=()))
    world.kept(_foreign_baseline_tree(world), run=PEER)
    assert [f.reason for f in _run(world)] == [hp.FOREIGN_HUNK_UNPRODUCED]


@pytest.mark.parametrize(
    ("measured", "non_live", "halted", "own"),
    [
        (True, True, None, True),
        (False, True, None, False),
        (True, False, None, False),
        (True, True, PEER, False),
    ],
    ids=["finished-owner-own-measured", "not-measured", "live-owner", "halted-owner-still-withholding"],
)
def test_own_measured_past_finished_owner_is_own_only_when_finished_and_not_withholding(
    world, monkeypatch, measured, non_live, halted, own
):
    """The non-live owner is halted: with no blob record only a halted one is still named."""
    from coordinator_core.ops.dispatch_emit import measured_rev

    world.halted(PEER)
    monkeypatch.setattr(measured_rev, "touched_paths", lambda root, run: [PATH] if measured else [])
    monkeypatch.setattr(hp, "_declares", lambda root, run, path: True)
    monkeypatch.setattr(hp, "_non_live", lambda root, owner: non_live)
    monkeypatch.setattr(hp, "_halted_holder", lambda root, run, plan, path: halted)
    monkeypatch.setattr(hp, "_predecessor_measured", lambda root, run, path: False)
    world.head(_text({}))
    world.baseline(_text({2: "PEER"}))
    world.tree(_text({2: "PEER", 8: "OWN"}))
    world.owner(PEER)
    from coordinator_core.ops.dispatch_emit import co_declared_settle

    monkeypatch.setattr(co_declared_settle, "settled_blob", lambda *a, **k: "c" * 40)
    split, unsettled = hp.peer_split(world.root, ME, [PATH])
    assert (split == {} and unsettled == {}) is own
    assert hp._own_measured_past_finished(world.root, ME, "plan-a", PATH, PEER) is own


def test_own_hunk_refusal_text_reaches_the_peer_split_reason(world, monkeypatch):
    from coordinator_core.ops.dispatch_emit.own_hunk_stage import OwnHunkRefused

    world.head(_text({}))
    world.tree(_text({2: "PEER", 8: "OWN"}))
    refusal = f"{PATH}: hunk (1, 1, 1, 1) is not a current difference from HEAD"
    monkeypatch.setattr(hp, "attribute_run_hunks", lambda root, run, path, **k: {"refused": refusal})
    monkeypatch.setattr(hp, "_unproduced", lambda *a, **k: (_ for _ in ()).throw(ValueError("coarse")))
    monkeypatch.setattr(hp, "_halted_holder", lambda *a, **k: None)
    monkeypatch.setattr(hp, "_never_rewritten", lambda *a, **k: False)
    monkeypatch.setattr(hp, "_baseline_names", lambda *a, **k: True)
    monkeypatch.setattr(hp, "_predecessor_measured", lambda *a, **k: False)
    monkeypatch.setattr(hp, "_is_run_own_artifact", lambda *a, **k: False)
    world.owner()
    undetermined: list = []
    reasons: dict = {}
    hp.peer_split(world.root, ME, [PATH], undetermined=undetermined, unattributable=reasons)
    assert undetermined == [PATH] and reasons == {PATH: refusal}
    assert OwnHunkRefused  # the arm under test catches this type
