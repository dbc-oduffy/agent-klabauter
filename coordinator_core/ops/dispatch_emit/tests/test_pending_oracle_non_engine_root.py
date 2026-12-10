"""`pending_oracle.spool_refire` writes nothing for the group-em home.

The group-em home reaches it through the unlanded-ask resubmitter: `stranded_wait.on_idle_tick` hands
`_roster(served)` (served repos plus the recorded `unlanded-repos.json` roster) to `_unlanded_pass`, which
ticks `unlanded_ask.tick` per roster entry; a recorded group-em home rooted there makes `unlanded_ask._tick`
(refire pass) and `unlanded_ask._resume_cleared` (cause-cleared pass) call `spool_refire(main, ..., queued=True)`
with the home as root.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.group_em import gem_home
from coordinator_core.ops.dispatch_emit import pending_oracle
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

SIZING = "state/warp/ask-x/sizing.md"
RUN = "ask-20261110T203935-d860f8"
PREDECESSOR = "ask-20261110T203935-d860f9"
SHA = "b" * 40


def _event(root):
    sizing = root / SIZING
    sizing.parent.mkdir(parents=True, exist_ok=True)
    sizing.write_text("deliverable_id: delivery\n", encoding="utf-8")
    predecessor = record_dir(root, PREDECESSOR)
    predecessor.mkdir(parents=True, exist_ok=True)
    (predecessor / "halted.json").write_text(json.dumps({"status": "landed", "sha": SHA}), encoding="utf-8")
    return {"repo": str(root.resolve()), "delivery_id": "delivery",
            "clearing_witness": {"kind": "run_landed", "ref": PREDECESSOR, "sha": SHA}}


@pytest.fixture
def homes(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    registry = tmp_path / "registry"
    settings.mkdir()
    registry.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.delenv("MACHINE_LOCAL_COORDINATOR_GROUP_EM_HOME", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_COORDINATOR_GENERAL_WORK_HOME", raising=False)
    gem = gem_home.resolve_home()
    (gem / ".git").mkdir(parents=True)
    write_checkout_head(tmp_path / "engine-repo")
    return gem, tmp_path / "engine-repo"


def _spool_files(root: Path) -> list:
    spool = root / ".coordinator-local" / "ask-spool"
    return sorted(p for p in spool.rglob("*") if p.is_file()) if spool.exists() else []


def test_the_group_em_home_is_refused_even_with_a_valid_recovery_event(homes):
    gem, _ = homes
    assert pending_oracle.spool_refire(gem, RUN, SIZING, 1, recovery_event=_event(gem)) is False
    assert _spool_files(gem) == []


def test_the_group_em_home_is_refused_on_the_queued_resubmitter_path(homes):
    gem, _ = homes
    assert pending_oracle.spool_refire(gem, RUN, SIZING, 1, source="unlanded-ask", queued=True) is False
    assert _spool_files(gem) == []


def test_an_engine_repo_root_still_spools_an_entry(homes):
    _, repo = homes
    assert pending_oracle.spool_refire(repo, RUN, SIZING, 1, recovery_event=_event(repo)) is True
    assert len(_spool_files(repo)) >= 1


def test_a_colliding_delivery_and_witness_in_another_repo_cannot_enqueue(homes, tmp_path):
    _, repo = homes
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    _event(repo)
    assert not pending_oracle.spool_refire(repo, RUN, SIZING, 1, recovery_event=_event(other))
    assert _spool_files(repo) == _spool_files(other) == []


def test_a_publication_error_leaves_no_entry_and_the_same_event_can_retry(homes, monkeypatch):
    from coordinator_core.ask_spool import record

    _, repo = homes
    event = _event(repo)

    def fail(*args, **kwargs):
        raise OSError("interrupted before publication")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(record, "spool_ask", fail)
        assert not pending_oracle.spool_refire(repo, RUN, SIZING, 5, recovery_event=event)
    assert _spool_files(repo) == []
    assert pending_oracle.spool_refire(repo, RUN, SIZING, 6, recovery_event=event)
    assert not pending_oracle.spool_refire(repo, RUN, SIZING, 7, recovery_event=event)
    assert len(record.list_pending(str(repo))) == 1


def test_distinct_predecessors_landed_at_the_same_sha_have_distinct_episodes(homes):
    _, repo = homes
    first = _event(repo)
    second = {"repo": first["repo"], "delivery_id": first["delivery_id"],
              "clearing_witness": {"kind": "run_landed", "ref": "ask-20261110T203935-d861a0", "sha": SHA}}
    marker = record_dir(repo, second["clearing_witness"]["ref"]) / "halted.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"status": "landed", "sha": SHA}), encoding="utf-8")
    first_key = pending_oracle.recovery_identity(repo.resolve(), RUN, SIZING, first)
    second_key = pending_oracle.recovery_identity(repo.resolve(), RUN, SIZING, second)
    assert first_key and second_key and first_key != second_key


def test_interrupted_publication_after_the_queue_write_does_not_publish_twice(homes, monkeypatch):
    from coordinator_core.ask_spool import record

    _, repo = homes
    event = _event(repo)
    spool_ask = record.spool_ask

    def interrupt(*args, **kwargs):
        assert record.list_pending(str(repo)) == []
        assert spool_ask(*args, **kwargs)[1]
        (visible,) = record.list_pending(str(repo))
        header, payload = record.read_entry(record.entry_path(str(repo), visible))
        assert header["queued"] and header["recovery_event"] == event
        assert json.loads(payload)["tool_input"]["args"]["repo"] == str(repo.resolve())
        raise SystemExit("interrupted after publishing")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(record, "spool_ask", interrupt)
        with pytest.raises(SystemExit):
            pending_oracle.spool_refire(repo, RUN, SIZING, 5, recovery_event=event)
    (sid,) = record.list_pending(str(repo))
    assert not pending_oracle.spool_refire(repo, RUN, SIZING, 6, recovery_event=event)
    assert record.list_pending(str(repo)) == [sid]
