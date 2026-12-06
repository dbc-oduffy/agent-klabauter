"""queued_predecessor_ask resolves a predecessor plan to its held or pending spool entry; wake_on_end clears a `spool:<id>` park once the entry's minted run lands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import held, record
from coordinator_core.ops.dispatch_emit import halted_run, predecessor_run, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

pytestmark = pytest.mark.complete

SIZING = "state/sizings/pred.yaml"
PLAN = "docs/plans/2026-12/pred.md"
SHA = "d" * 40
MINTED_RUN = "warp-s-20261201T010101-abcdef"
OWN_RUN = "warp-s-20261201T020202-fedcba"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans" / "2026-12").mkdir(parents=True)
    (tmp_path / PLAN).write_text(f"---\nstatus: executing\nsizing_object: {SIZING}\n---\n\n# p\n", encoding="utf-8")
    return tmp_path


def _payload(sizing: str) -> dict:
    return {"tool_input": {"args": {"sizing": sizing}}}


def _hold(root: Path, sizing: str = SIZING, tag: str = "a") -> str:
    return held.hold(
        root, _payload(sizing), [{"kind": "run_landed", "ref": "warp-s-20261130T000000-000000"}],
        session_id="s1", tool_use_id=f"tu-{tag}",
    )


def _spool(root: Path, sizing: str = SIZING, tag: str = "a") -> str:
    return record.spool_ask(str(root), json.dumps(_payload(sizing)).encode(), session_id="s1", tool_use_id=f"tu-{tag}", reason="test")[0]


def _mint(root: Path, spool_id: str, run_id: str) -> None:
    pending = record.entry_path(str(root), spool_id)
    header, payload = record.read_entry(pending)
    header["run_id"] = run_id
    Path(pending).write_bytes(json.dumps(header).encode() + b"\n" + payload)
    claimed = record.claim(str(root), spool_id)
    assert claimed
    record.mark_minted(str(root), spool_id)


def _mark_landed(root: Path, run_id: str) -> None:
    rdir = record_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / halted_run.HALTED_FILE).write_text(json.dumps({"status": halted_run.STATUS_LANDED, "sha": SHA}), encoding="utf-8")


def test_a_held_ask_for_the_predecessor_sizing_resolves_to_its_spool_ref(repo):
    spool_id = _hold(repo)
    assert predecessor_run.queued_predecessor_ask(repo, PLAN) == f"spool:{spool_id}"


def test_a_pending_unheld_ask_resolves_too(repo):
    spool_id = _spool(repo)
    assert predecessor_run.queued_predecessor_ask(repo, PLAN) == f"spool:{spool_id}"


def test_a_claimed_ask_resolves_too(repo):
    spool_id = _spool(repo)
    assert record.claim(str(repo), spool_id)
    assert predecessor_run.queued_predecessor_ask(repo, PLAN) == f"spool:{spool_id}"


def test_no_entry_resolves_to_none(repo):
    assert predecessor_run.queued_predecessor_ask(repo, PLAN) is None


def test_an_entry_for_another_sizing_does_not_match(repo):
    _hold(repo, "state/sizings/other.yaml")
    assert predecessor_run.queued_predecessor_ask(repo, PLAN) is None


def test_a_dot_slash_spelling_of_the_sizing_matches(repo):
    spool_id = _hold(repo, "./" + SIZING)
    assert predecessor_run.queued_predecessor_ask(repo, PLAN) == f"spool:{spool_id}"


def test_a_plan_with_no_sizing_object_resolves_to_none(repo):
    (repo / PLAN).write_text("---\nstatus: executing\n---\n\n# p\n", encoding="utf-8")
    _hold(repo)
    assert predecessor_run.queued_predecessor_ask(repo, PLAN) is None


def test_a_minted_entry_is_a_run_not_a_queued_ask(repo):
    spool_id = _spool(repo)
    _mint(repo, spool_id, MINTED_RUN)
    assert predecessor_run.queued_predecessor_ask(repo, PLAN) is None


def test_the_dependents_own_claimed_entry_is_excluded(repo):
    own = _spool(repo, tag="own")
    header, payload = record.read_entry(record.entry_path(str(repo), own))
    header["run_id"] = OWN_RUN
    Path(record.entry_path(str(repo), own)).write_bytes(json.dumps(header).encode() + b"\n" + payload)
    assert record.claim(str(repo), own)

    assert predecessor_run.queued_predecessor_ask(repo, PLAN, exclude_run_id=OWN_RUN) is None
    assert predecessor_run.queued_predecessor_ask(repo, PLAN) == f"spool:{own}"


def test_the_exclusion_skips_only_the_own_entry(repo):
    own = _spool(repo, tag="own")
    header, payload = record.read_entry(record.entry_path(str(repo), own))
    header["run_id"] = OWN_RUN
    Path(record.entry_path(str(repo), own)).write_bytes(json.dumps(header).encode() + b"\n" + payload)
    assert record.claim(str(repo), own)
    other = _hold(repo, tag="other")

    assert predecessor_run.queued_predecessor_ask(repo, PLAN, exclude_run_id=OWN_RUN) == f"spool:{other}"


def _park(repo: Path, spool_id: str) -> None:
    stage_wait.park(repo, "waiter", [{"kind": "run_landed", "ref": f"spool:{spool_id}"}], [], session_id="s1", resume_action="close_landed")


def test_the_minted_run_landing_clears_a_spool_ref_park(repo):
    spool_id = _spool(repo)
    _park(repo, spool_id)
    _mint(repo, spool_id, MINTED_RUN)
    _mark_landed(repo, MINTED_RUN)

    woken = stage_wait.wake_on_end(repo, MINTED_RUN)

    assert [w["run_id"] for w in woken] == ["waiter"]
    assert stage_wait.read(repo, "waiter")["started"] is True


def test_a_landing_run_the_entry_did_not_mint_leaves_the_park(repo):
    spool_id = _spool(repo)
    _park(repo, spool_id)
    _mint(repo, spool_id, MINTED_RUN)
    other = "warp-s-20261201T030303-111111"
    _mark_landed(repo, other)

    assert stage_wait.wake_on_end(repo, other) == []
    assert stage_wait.read(repo, "waiter").get("started") is False


def test_the_minted_run_ending_without_a_landed_sha_leaves_the_park(repo):
    spool_id = _spool(repo)
    _park(repo, spool_id)
    _mint(repo, spool_id, MINTED_RUN)

    assert stage_wait.wake_on_end(repo, MINTED_RUN) == []
    assert [b["ref"] for b in stage_wait.read(repo, "waiter")["typed_blockers"]] == [f"spool:{spool_id}"]


def test_spool_minted_run_reads_the_minted_header_only(repo):
    from coordinator_core.ops.dispatch_emit import blocker_check

    spool_id = _spool(repo)
    assert blocker_check.spool_minted_run(repo, f"spool:{spool_id}") is None
    _mint(repo, spool_id, MINTED_RUN)
    assert blocker_check.spool_minted_run(repo, f"spool:{spool_id}") == MINTED_RUN
    assert blocker_check.spool_minted_run(repo, MINTED_RUN) is None
    assert blocker_check.spool_minted_run(repo, "spool:../x") is None


def test_an_unminted_entry_leaves_the_park_on_any_run_end(repo):
    spool_id = _spool(repo)
    _park(repo, spool_id)
    _mark_landed(repo, MINTED_RUN)

    assert stage_wait.wake_on_end(repo, MINTED_RUN) == []
