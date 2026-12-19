"""dispatch.ask_gate holds on a peer's open merge and drains one deferred halt commit once it clears."""

from __future__ import annotations

import json

import pytest

from coordinator_core.git import merge_owner
from coordinator_core.ops.dispatch_emit import ask_gate, land_run_halt
from coordinator_core.ops.dispatch_emit import peer_merge_hold as pmh
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_fails_fast_on_held_wait import REL, RUN, repo  # noqa: F401

PEER = "ask-20261201T000000-bbbbbb"
DEFERRED = "ask-20261201T000000-cccccc"
OTHER = "ask-20261201T000000-dddddd"
HEAD_SHA = "a" * 40
MERGE_SHA = "b" * 40
LANDED_SHA = "c" * 40


def _open_merge(root, owner):
    (root / ".git" / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / ".git" / "refs" / "heads" / "main").write_text(HEAD_SHA + "\n", encoding="utf-8")
    (root / ".git" / "MERGE_HEAD").write_text(MERGE_SHA + "\n", encoding="utf-8")
    if owner:
        merge_owner.record(root, owner, MERGE_SHA, HEAD_SHA)


@pytest.fixture
def lands(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def fake_land(worktree_root, repo_root, params):
        calls.append((worktree_root, repo_root, params))
        return {"committed": True, "sha": LANDED_SHA, "error": None}

    monkeypatch.setattr(land_run_halt, "land", fake_land)
    return calls


def test_peer_merge_holds_the_gate_and_binds_nothing(repo, lands) -> None:
    _open_merge(repo, PEER)
    pmh.write_deferral(repo, DEFERRED, {"run_id": DEFERRED})
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert out["held"] == pmh.PEER_MERGE_HELD
    assert out["held_by"] == PEER
    assert out["retry_after_s"] == pmh.PEER_MERGE_RETRY_AFTER_S
    assert out["merge_head"].endswith("MERGE_HEAD") and out["merge_head_age_s"] >= 0
    assert "next_action" in out and "arm" not in out and "halt" not in out
    assert lands == []
    assert pmh.pending_deferrals(repo) == [(DEFERRED, {"run_id": DEFERRED})]


def test_unowned_merge_is_held_as_unknown(repo, lands) -> None:
    _open_merge(repo, None)
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert out["held_by"] == pmh.UNKNOWN_OWNER


def test_the_runs_own_merge_does_not_hold(repo, lands) -> None:
    _open_merge(repo, RUN)
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert "held" not in out


def test_cleared_merge_drains_one_deferral_and_clears_it(repo, lands) -> None:
    stored = {"run_id": DEFERRED, "halted_by": "x"}
    pmh.write_deferral(repo, DEFERRED, stored)
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert "held" not in out
    assert out["deferred_halts_landed"] == [{"run_id": DEFERRED, "sha": LANDED_SHA}]
    assert lands == [(repo, repo, stored)]
    assert pmh.pending_deferrals(repo) == []


def test_only_one_deferral_drains_per_gate_call(repo, lands) -> None:
    pmh.write_deferral(repo, DEFERRED, {"run_id": DEFERRED})
    pmh.write_deferral(repo, OTHER, {"run_id": OTHER})
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert len(lands) == 1
    assert out["deferred_halts_pending"] == [OTHER]
    assert [rid for rid, _ in pmh.pending_deferrals(repo)] == [OTHER]


def test_a_land_without_a_sha_keeps_the_deferral_and_never_blocks_the_gate(repo, monkeypatch) -> None:
    stored = {"run_id": DEFERRED}
    pmh.write_deferral(repo, DEFERRED, stored)
    monkeypatch.setattr(land_run_halt, "land", lambda *a: {"committed": False, "sha": None, "error": "boom"})
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert out["deferred_halt_error"] == {"run_id": DEFERRED, "error": "boom"}
    assert "deferred_halts_landed" not in out and "arm" in out
    assert pmh.pending_deferrals(repo) == [(DEFERRED, stored)]


def test_a_raising_land_is_reported_and_the_deferral_survives(repo, monkeypatch) -> None:
    pmh.write_deferral(repo, DEFERRED, {"run_id": DEFERRED})

    def boom(*a):
        raise RuntimeError("disk")

    monkeypatch.setattr(land_run_halt, "land", boom)
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert "RuntimeError: disk" in out["deferred_halt_error"]["error"]
    assert len(pmh.pending_deferrals(repo)) == 1


def test_no_deferral_adds_no_drain_keys(repo, lands) -> None:
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert not {"deferred_halts_landed", "deferred_halts_pending", "deferred_halt_error"} & set(out)
    assert lands == []


def test_the_deferral_is_still_on_disk_while_the_land_runs(repo, monkeypatch) -> None:
    pmh.write_deferral(repo, DEFERRED, {"run_id": DEFERRED})
    seen: list = []

    def land(*a):
        seen.append(len(pmh.pending_deferrals(repo)))
        return {"committed": True, "sha": LANDED_SHA, "error": None}

    monkeypatch.setattr(land_run_halt, "land", land)
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert seen == [1]
    assert out["deferred_halts_landed"] == [{"run_id": DEFERRED, "sha": LANDED_SHA}]
    assert pmh.pending_deferrals(repo) == []


def test_a_nothing_to_commit_land_clears_the_deferral(repo, monkeypatch) -> None:
    pmh.write_deferral(repo, DEFERRED, {"run_id": DEFERRED})
    monkeypatch.setattr(land_run_halt, "land", lambda *a: {"committed": False, "sha": None, "nothing_to_commit": True})
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert "deferred_halt_error" not in out and "deferred_halts_landed" not in out
    assert pmh.pending_deferrals(repo) == []


def test_a_deferral_in_the_main_checkout_drains_from_a_linked_worktree_with_its_stored_roots(
    repo, tmp_path, monkeypatch, lands
) -> None:
    linked = tmp_path / "linked"
    (linked / ".git").mkdir(parents=True)
    main = tmp_path / "main"
    main.mkdir()
    stored = {"run_id": DEFERRED, "worktree_root": str(main), "repo_root": str(main)}
    pmh.write_deferral(main, DEFERRED, stored)
    monkeypatch.setattr(ask_gate, "main_worktree_root", lambda p: main)
    out = ask_gate._drain_one_deferred_halt(linked, repo, main)
    assert out["deferred_halts_landed"] == [{"run_id": DEFERRED, "sha": LANDED_SHA}]
    assert lands == [(main, main, stored)]
    assert pmh.pending_deferrals(main) == []


def test_a_deferral_whose_own_checkout_still_has_a_peer_merge_stays_pending(repo, tmp_path, lands) -> None:
    main = tmp_path / "main"
    (main / ".git").mkdir(parents=True)
    _open_merge(main, PEER)
    stored = {"run_id": DEFERRED, "worktree_root": str(main), "repo_root": str(main)}
    pmh.write_deferral(main, DEFERRED, stored)
    out = ask_gate._drain_one_deferred_halt(repo, repo, main)
    assert out == {"deferred_halts_pending": [DEFERRED]}
    assert lands == [] and pmh.pending_deferrals(main) == [(DEFERRED, stored)]


def test_a_landed_halt_whose_record_cannot_be_removed_is_reported(repo, monkeypatch, lands) -> None:
    pmh.write_deferral(repo, DEFERRED, {"run_id": DEFERRED})
    monkeypatch.setattr(pmh, "clear_deferral", lambda *a: False)
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert out["deferred_halt_error"]["run_id"] == DEFERRED
    assert out["deferred_halts_landed"][0]["sha"] == LANDED_SHA


def test_a_held_deferral_does_not_block_a_later_clear_one(repo, tmp_path, lands) -> None:
    held_root = tmp_path / "held"
    (held_root / ".git").mkdir(parents=True)
    _open_merge(held_root, PEER)
    held_stored = {"run_id": "a-held", "worktree_root": str(held_root), "repo_root": str(held_root)}
    clear_stored = {"run_id": "b-clear", "worktree_root": str(repo), "repo_root": str(repo)}
    pmh.write_deferral(held_root, "a-held", held_stored)
    pmh.write_deferral(repo, "b-clear", clear_stored)
    out = ask_gate._drain_one_deferred_halt(repo, repo, held_root)
    assert out["deferred_halts_landed"] == [{"run_id": "b-clear", "sha": LANDED_SHA}]
    assert out["deferred_halts_pending"] == ["a-held"]
    assert pmh.pending_deferrals(held_root) == [("a-held", held_stored)]


ANCESTOR = "ask-20261201T000000-eeeeee"
SUCCESSOR = "ask-20261201T000000-ffffff"


def _write_run_json(root, run_id, **links) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rec = record_dir(root, run_id)
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run.json").write_text(json.dumps({"run_id": run_id, **links}), encoding="utf-8")


def test_a_sizing_refire_successor_takes_over_its_ancestors_merge_and_restamps(repo, lands) -> None:
    _write_run_json(repo, SUCCESSOR, resumed_from=ANCESTOR)
    _open_merge(repo, ANCESTOR)
    out = ask_gate._handler({"sizing_path": REL, "run_id": SUCCESSOR}, repo_root=repo)
    assert "held" not in out and "received_run_id" not in out
    assert merge_owner.owner(repo) == SUCCESSOR


def test_a_successor_whose_run_json_is_only_in_the_main_checkout_takes_over_a_linked_worktree_merge(
    repo, tmp_path, monkeypatch, lands
) -> None:
    main = tmp_path / "main"
    (main / ".git").mkdir(parents=True)
    _write_run_json(main, SUCCESSOR, resumed_from=ANCESTOR)
    _open_merge(repo, ANCESTOR)
    monkeypatch.setattr(ask_gate, "main_worktree_root", lambda p: main)
    out = ask_gate._handler({"sizing_path": REL, "run_id": SUCCESSOR}, repo_root=repo)
    assert "held" not in out
    assert merge_owner.owner(repo) == SUCCESSOR


def test_a_successor_with_no_run_record_anywhere_is_held_and_the_reply_names_what_the_gate_saw(repo, lands) -> None:
    _open_merge(repo, ANCESTOR)
    out = ask_gate._handler({"sizing_path": REL, "run_id": SUCCESSOR}, repo_root=repo)
    assert out["held"] == pmh.PEER_MERGE_HELD and out["held_by"] == ANCESTOR
    assert out["received_run_id"] == SUCCESSOR
    assert out["received_root"] == str(repo)
    assert merge_owner.owner(repo) == ANCESTOR


def test_a_same_id_sizing_refire_owns_its_merge_without_a_restamp(repo, lands) -> None:
    _open_merge(repo, ANCESTOR)
    out = ask_gate._handler({"sizing_path": REL, "run_id": ANCESTOR}, repo_root=repo)
    assert "held" not in out
    assert merge_owner.owner(repo) == ANCESTOR


def test_an_unrelated_owner_holds_names_the_received_values_and_is_not_restamped(repo, lands) -> None:
    _write_run_json(repo, SUCCESSOR, resumed_from=ANCESTOR)
    _open_merge(repo, PEER)
    out = ask_gate._handler({"sizing_path": REL, "run_id": SUCCESSOR}, repo_root=repo)
    assert out["held"] == pmh.PEER_MERGE_HELD and out["held_by"] == PEER
    assert out["received_run_id"] == SUCCESSOR
    assert out["received_root"] == str(repo)
    assert merge_owner.owner(repo) == PEER
