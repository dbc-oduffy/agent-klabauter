"""`groupem.enter` with entry_evidence "home-start": the transcript start, not the caller, decides."""

from __future__ import annotations

import json
import time

import pytest

from coordinator_core.group_em import human_entry, nomination
from coordinator_core.ipc import get_op_handler
from coordinator_core.ops import group_em_enter as gee
from pathlib import Path

SID = "11111111-2222-3333-4444-555555555555"
INCUMBENT_SID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    config = tmp_path / "claude"
    (config / "projects" / "proj-a").mkdir(parents=True)
    settings = tmp_path / "settings"
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    for key in ("MACHINE_LOCAL_COORDINATOR_GROUP_EM_HOME", "MACHINE_LOCAL_COORDINATOR_GENERAL_WORK_HOME"):
        monkeypatch.delenv(key, raising=False)
    # nomination.claim refuses a session with no registry row or transcript; the pending-proof
    # cases here claim before any transcript exists, so the real-session check is stubbed.
    monkeypatch.setattr(nomination, "_session_is_real", lambda sid: True)
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_send_pass, "build_send_digest", lambda *a, **k: {"entries": []})
    monkeypatch.setattr(
        gee.group_em_baseline, "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )
    return config, settings / "group-em"


def _transcript(config, cwd, entrypoint: str = "cli", *, session_id: str = SID) -> None:
    line = json.dumps({
        "type": "attachment", "uuid": "u-1", "timestamp": "2026-10-21T00:00:05Z",
        "cwd": str(cwd), "entrypoint": entrypoint,
    })
    path = config / "projects" / "proj-a" / f"{session_id}.jsonl"
    path.write_text(json.dumps({"type": "mode"}) + "\n" + line + "\n", encoding="utf-8")


def _enter(repo, **extra):
    return gee._group_em_enter({"repo_root": str(repo), "caller_session_id": SID, **extra})


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


def _assert_refused(result, repo) -> None:
    assert result["refusal"] == "GROUP-EM-NOT-HUMAN-ENTERED"
    assert result["exit_code"] == gee.EXIT_NOT_HUMAN_ENTERED
    assert result["standing"]["claimed"] is False
    assert "roster" not in result
    assert nomination.read_record(str(repo)) is None


def test_start_inside_home_claims_and_verifies(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, home = env
    _transcript(config, home)
    repo = _repo(tmp_path)
    assert nomination.read_record(str(repo)) is None
    assert nomination.box_holder() is None
    first_claim_at = time.time()
    monkeypatch.setattr(nomination.time, "time", lambda: first_claim_at)

    result = _enter(repo, entry_evidence="home-start")

    assert result["standing"]["claimed"] is True
    assert result["standing"]["session_id"] == SID
    assert result["nomination"]["already_held"] is False
    assert "refusal" not in result and "exit_code" not in result
    record = nomination.read_record(str(repo))
    assert record["entered_via"] == "home-start"
    assert record["entry_evidence"]["kind"] == "home-start"
    assert nomination.entry_status(record)["status"] == "verified"

    monkeypatch.setattr(nomination.time, "time", lambda: first_claim_at + 5)
    reentry = _enter(repo, entry_evidence="home-start")

    assert reentry["standing"]["claimed"] is True
    assert reentry["standing"]["session_id"] == SID
    assert reentry["nomination"]["already_held"] is True
    refreshed = nomination.read_record(str(repo))
    assert refreshed["entry_evidence"]["claimed_at"] > record["entry_evidence"]["claimed_at"]
    box_holder = nomination.box_holder()
    assert box_holder["session_id"] == SID
    assert box_holder["entry_evidence"] == refreshed["entry_evidence"]


def test_current_holder_can_reenter_from_home(env, tmp_path: Path) -> None:
    config, home = env
    _transcript(config, home)
    repo = _repo(tmp_path)

    first = _enter(repo, entry_evidence="home-start")
    assert first["standing"]["claimed"] is True
    assert first["nomination"]["already_held"] is False

    reentry = _enter(repo, entry_evidence="home-start")
    assert reentry["standing"]["claimed"] is True
    assert reentry["nomination"]["already_held"] is True
    record = nomination.read_record(str(repo))
    assert record["session_id"] == SID
    assert nomination.entry_status(record)["status"] == "verified"


def test_start_outside_home_refuses_and_writes_nothing(env, tmp_path: Path) -> None:
    config, _ = env
    _transcript(config, tmp_path / "elsewhere")
    repo = _repo(tmp_path)
    _assert_refused(_enter(repo, entry_evidence="home-start"), repo)


def test_home_start_reentry_refreshes_standing_record(env, tmp_path: Path) -> None:
    config, home = env
    _transcript(config, home)
    repo = _repo(tmp_path)
    first = _enter(repo, entry_evidence="home-start", note="first entry")
    assert first["standing"]["claimed"] is True
    assert nomination.read_record(str(repo))["note"] == "first entry"

    refreshed = _enter(repo, entry_evidence="home-start", note="refreshed entry")

    assert refreshed["nomination"]["already_held"] is True
    record = nomination.read_record(str(repo))
    assert record["session_id"] == SID
    assert record["note"] == "refreshed entry"


@pytest.fixture
def enter_with_incumbent(env, tmp_path: Path):
    config, home = env
    _transcript(config, home)
    _transcript(config, home, session_id=INCUMBENT_SID)
    repo = _repo(tmp_path)
    enter = get_op_handler("groupem.enter")
    assert enter is not None
    result = enter({
        "repo_root": str(repo), "caller_session_id": INCUMBENT_SID, "entry_evidence": "home-start",
    })
    assert result["standing"]["claimed"] is True
    original = nomination.read_record(str(repo))
    assert original["session_id"] == INCUMBENT_SID

    def claim(**proof):
        return enter({"repo_root": str(repo), "caller_session_id": SID, **proof})

    return repo, claim, original


@pytest.mark.parametrize("live, reason", [(True, "live"), (False, "no_registry_record")])
def test_home_start_displaces_live_or_unaccounted_incumbent(
    enter_with_incumbent, monkeypatch: pytest.MonkeyPatch, live: bool, reason: str
) -> None:
    repo, claim, _ = enter_with_incumbent
    monkeypatch.setattr(nomination, "is_live", lambda _: nomination.LivenessResult(live, reason))
    monkeypatch.setattr(nomination.box_registry, "local_box_id", lambda *a, **k: "machine-a")

    result = claim(entry_evidence="home-start")

    assert result["standing"]["claimed"] is True
    assert result["standing"]["displaced_holder"] == INCUMBENT_SID
    assert result["standing"]["displaced_holder_live"] is live
    assert result["nomination"]["displaced"]["live_reason"] == reason
    assert result["nomination"]["displaced"]["box_id"] == "machine-a"
    assert result["nomination"]["displaced"]["session_id"] == INCUMBENT_SID
    assert result["nomination"]["displaced"]["live"] is live
    assert result["nomination"]["displaced_others"] == []
    assert result["nomination"]["replaced_holder"] is None
    assert nomination.read_authoritative(str(repo))["session_id"] == SID


def test_home_start_replaces_positively_dead_incumbent(
    enter_with_incumbent, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, claim, _ = enter_with_incumbent
    monkeypatch.setattr(
        nomination, "is_live", lambda _: nomination.LivenessResult(False, "pid_not_running")
    )

    result = claim(entry_evidence="home-start")

    assert result["standing"]["claimed"] is True
    replaced = result["nomination"]["replaced_holder"]
    assert replaced["session_id"] == INCUMBENT_SID
    assert replaced["live_reason"] == "pid_not_running"
    assert result["standing"]["displaced_holder_live"] is False
    record = nomination.read_record(str(repo))
    assert record["session_id"] == SID
    assert nomination.entry_status(record)["status"] == "verified"


def test_home_start_displaces_verified_box_holder_entered_from_another_repo(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, home = env
    _transcript(config, home)
    _transcript(config, home, session_id=INCUMBENT_SID)
    enter = get_op_handler("groupem.enter")
    assert enter is not None
    incumbent_repo = tmp_path / "incumbent-repo"
    incumbent_repo.mkdir()
    assert enter({
        "repo_root": str(incumbent_repo), "caller_session_id": INCUMBENT_SID,
        "entry_evidence": "home-start",
    })["standing"]["claimed"] is True
    monkeypatch.setattr(nomination, "is_live", lambda _: nomination.LivenessResult(True, "live"))
    repo = _repo(tmp_path)

    result = enter({
        "repo_root": str(repo), "caller_session_id": SID, "entry_evidence": "home-start",
    })

    assert result["standing"]["claimed"] is True
    assert result["standing"]["session_id"] == SID
    assert result["standing"]["displaced_holder"] == INCUMBENT_SID
    assert result["standing"]["displaced_holder_live"] is True
    assert nomination.read_record(str(incumbent_repo))["session_id"] == INCUMBENT_SID
    assert nomination.box_holder()["session_id"] == SID


def test_human_prompt_supersedes_live_incumbent(
    env, enter_with_incumbent, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _ = env
    repo, claim, _ = enter_with_incumbent
    monkeypatch.setattr(nomination, "is_live", lambda _: nomination.LivenessResult(True, "live"))
    transcript = config / "projects" / "proj-a" / f"{SID}.jsonl"
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "type": "user", "uuid": "u-2", "timestamp": "2026-10-21T00:00:06Z",
            "promptId": "p-2", "origin": {"kind": "human"}, "turnOrigin": "human",
            "message": {"role": "user", "content": "<command-name>/group-em</command-name>"},
        }) + "\n")

    result = claim(prompt_id="p-2")

    assert result["standing"]["claimed"] is True
    assert result["nomination"]["displaced_holder"] == INCUMBENT_SID
    assert result["nomination"]["displaced_holder_live"] is True
    record = nomination.read_record(str(repo))
    assert record["session_id"] == SID
    assert record["entered_via"] == "human-slash-command"
    assert nomination.entry_status(record)["status"] == "verified"


def test_headless_start_inside_home_refuses(env, tmp_path: Path) -> None:
    config, home = env
    _transcript(config, home, entrypoint="sdk-cli")
    repo = _repo(tmp_path)
    _assert_refused(_enter(repo, entry_evidence="home-start"), repo)


def test_no_transcript_yet_is_pending_then_rejected(env, tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    result = _enter(repo, entry_evidence="home-start")

    assert result["standing"]["claimed"] is True
    record = nomination.read_record(str(repo))
    assert nomination.entry_status(record, time.time() + 10)["status"] == "pending"
    assert nomination.entry_status(record, time.time() + 120)["status"] == "rejected"


@pytest.mark.parametrize("extra", [
    {"entry_evidence": "home-start", "prompt_id": "p-1"},
    {"entry_evidence": "bogus"},
    {"entry_evidence": "bogus", "prompt_id": "p-1"},
    {},
])
def test_wrong_proof_combinations_refuse(env, tmp_path: Path, extra) -> None:
    config, home = env
    _transcript(config, home)
    repo = _repo(tmp_path)
    _assert_refused(_enter(repo, **extra), repo)


def test_transcript_decides_not_repo_root(env, tmp_path: Path) -> None:
    config, home = env
    _transcript(config, home)
    outside = _repo(tmp_path)
    assert _enter(outside, entry_evidence="home-start")["standing"]["claimed"] is True

    _transcript(config, tmp_path / "elsewhere")
    inside = home
    inside.mkdir(parents=True)
    _assert_refused(_enter(inside, entry_evidence="home-start"), inside)


def test_home_start_claim_and_cached_status_are_fast(env, tmp_path: Path) -> None:
    config, home = env
    _transcript(config, home)
    repo = _repo(tmp_path)

    started = time.process_time()
    result = _enter(repo, entry_evidence="home-start")
    claim_ms = (time.process_time() - started) * 1000
    assert result["standing"]["claimed"] is True
    record = nomination.read_record(str(repo))
    assert nomination.entry_status(record)["status"] == "verified"
    started = time.process_time()
    verdict = nomination.entry_status(record)
    status_ms = (time.process_time() - started) * 1000

    assert verdict["status"] == "verified"
    assert claim_ms < 200 and status_ms < 200


def test_prompt_id_path_keeps_its_record_shape(env, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert _enter(repo, prompt_id="p-1")["standing"]["claimed"] is True
    record = nomination.read_record(str(repo))
    assert record["entered_via"] == "human-slash-command"
    assert record["entry_evidence"]["prompt_id"] == "p-1"
    assert human_entry.HOME_START not in json.dumps(record["entry_evidence"])


def _publish_remote(home: Path, box_id: str = "machine-b", sid: str = INCUMBENT_SID) -> None:
    assert nomination.remote_roster._write_snapshot(
        home, box_id, True, [{"session_id": sid, "name": "group-em-3055", "status": "busy"}],
        time.time(),
    )


@pytest.mark.parametrize("proof_kind", ["home-start", "prompt"])
def test_registered_entry_displaces_network_holder(env, tmp_path: Path, monkeypatch, proof_kind):
    config, home = env
    _transcript(config, home)
    repo = _repo(tmp_path)
    directory = nomination._box_record_path().parent.parent
    monkeypatch.setattr(nomination.box_registry, "local_box_id", lambda: "machine-a")
    _publish_remote(directory)
    proof = {"entry_evidence": "home-start"}
    if proof_kind == "prompt":
        pending = _enter(repo, prompt_id="p-2")
        assert pending["nomination"]["entry_status"] == "pending"
        assert pending["standing"]["claimed"] is False
        assert nomination.read_record(str(repo)) is None
        transcript = config / "projects" / "proj-a" / f"{SID}.jsonl"
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "type": "user", "uuid": "u-2", "timestamp": "2026-10-21T00:00:06Z",
                "promptId": "p-2", "origin": {"kind": "human"}, "turnOrigin": "human",
                "message": {"role": "user", "content": "<command-name>/group-em</command-name>"},
            }) + "\n")
        proof = {"prompt_id": "p-2"}

    result = get_op_handler("groupem.enter")({
        "repo_root": str(repo), "caller_session_id": SID, **proof,
    })

    assert result["standing"]["claimed"] is True
    assert result["standing"]["session_id"] == SID
    assert result["standing"]["displaced_holder"] == INCUMBENT_SID
    assert result["standing"]["displaced_holder_live"] is True
    assert result["nomination"]["displaced"]["box_id"] == "machine-b"
    assert result["nomination"]["displaced"]["session_id"] == INCUMBENT_SID
    assert result["nomination"]["displaced"]["live"] is True
    assert "tell it" in result["standing"]["message"]
    assert result["nomination"]["replaced_holder"] is None
    holder = nomination.box_holder()
    assert holder["session_id"] == SID
    assert holder["box_id"] == "machine-a"


def test_home_boot_displaces_a_live_local_holder_and_a_remote_one(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, home = env
    _transcript(config, home)
    local_sid = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
    _transcript(config, home, session_id=local_sid)
    enter = get_op_handler("groupem.enter")
    local_repo = tmp_path / "local-repo"
    local_repo.mkdir()
    assert enter({
        "repo_root": str(local_repo), "caller_session_id": local_sid, "entry_evidence": "home-start",
    })["standing"]["claimed"] is True
    monkeypatch.setattr(nomination, "is_live", lambda _: nomination.LivenessResult(True, "live"))
    monkeypatch.setattr(nomination.box_registry, "local_box_id", lambda: "machine-a")
    _publish_remote(nomination._box_record_path().parent.parent)
    repo = _repo(tmp_path)

    result = enter({
        "repo_root": str(repo), "caller_session_id": SID, "entry_evidence": "home-start",
    })

    nom = result["nomination"]
    assert result["standing"]["claimed"] is True
    assert (nom["displaced"]["box_id"], nom["displaced"]["session_id"]) == ("machine-b", INCUMBENT_SID)
    (other,) = nom["displaced_others"]
    assert (other["box_id"], other["session_id"], other["live"]) == ("machine-a", local_sid, True)
    assert set(other) == set(nom["displaced"])


def test_home_boot_claims_over_a_remote_holder_with_no_ssh(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    config, home = env
    _transcript(config, home)
    _publish_remote(nomination._box_record_path().parent.parent)
    spawned: list = []
    for name in ("run", "Popen"):
        monkeypatch.setattr(subprocess, name, lambda *a, **k: spawned.append(a) or pytest.fail("spawn"))
    result = _enter(_repo(tmp_path), entry_evidence="home-start")
    assert result["standing"]["claimed"] is True and spawned == []


@pytest.mark.parametrize("entrypoint", ["sdk-cli"])
def test_unverified_home_start_leaves_incumbent_records_intact(env, tmp_path: Path, entrypoint):
    config, home = env
    repo = _repo(tmp_path)
    _transcript(config, home)
    assert _enter(repo, entry_evidence="home-start")["standing"]["claimed"] is True
    original = nomination.read_record(str(repo))
    _transcript(config, home, entrypoint=entrypoint, session_id=INCUMBENT_SID)

    result = gee._group_em_enter({
        "repo_root": str(repo), "caller_session_id": INCUMBENT_SID, "entry_evidence": "home-start",
    })

    assert result["standing"]["claimed"] is False
    assert "roster" not in result
    assert nomination.read_record(str(repo)) == original
    assert nomination.box_holder()["session_id"] == SID


def test_pending_home_start_displaces_a_remote_holder(env, tmp_path: Path) -> None:
    config, home = env
    _publish_remote(nomination._box_record_path().parent.parent)
    repo = _repo(tmp_path)
    result = _enter(repo, entry_evidence="home-start")
    assert result["standing"]["claimed"] is True
    assert result["standing"]["displaced_holder"] == INCUMBENT_SID
    assert result["nomination"]["displaced"]["session_id"] == INCUMBENT_SID
    assert nomination.read_record(str(repo))["session_id"] == SID
    assert nomination.entry_status(nomination.read_record(str(repo)))["status"] == "pending"
    assert nomination.box_holder()["session_id"] == SID
    assert nomination.read_authoritative(str(repo))["session_id"] == SID


def test_pending_home_start_displaces_a_local_holder_and_prompt_claim_stays_refused(
    env, tmp_path: Path
) -> None:
    config, home = env
    repo = _repo(tmp_path)
    _transcript(config, home)
    assert _enter(repo, entry_evidence="home-start")["standing"]["claimed"] is True
    result = gee._group_em_enter({
        "repo_root": str(repo), "caller_session_id": INCUMBENT_SID, "entry_evidence": "home-start",
    })
    assert result["standing"]["claimed"] is True
    assert result["standing"]["displaced_holder"] == SID
    assert nomination.box_holder()["session_id"] == INCUMBENT_SID
    refused = _enter(repo, prompt_id="p-pending")
    assert refused["standing"]["claimed"] is False
    assert refused["nomination"]["entry_status"] == "pending"
    assert nomination.box_holder()["session_id"] == INCUMBENT_SID
