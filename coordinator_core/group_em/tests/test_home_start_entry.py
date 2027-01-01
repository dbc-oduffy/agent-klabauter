"""The home-start evidence kind: verified from the session's own transcript start, never a caller."""

from __future__ import annotations

import json

import pytest

from coordinator_core.group_em import human_entry
from pathlib import Path

SID = "11111111-2222-3333-4444-555555555555"
CLAIMED = "2026-10-21T00:00:00+00:00"
CLAIMED_TS = human_entry._parse_iso(CLAIMED)
HOME = "/the/home"


def _cwd_line(cwd=HOME, ts: str = "2026-10-21T00:00:05Z", entrypoint: str = "cli", uuid: str = "u-1") -> str:
    return json.dumps(
        {"type": "attachment", "uuid": uuid, "timestamp": ts, "cwd": cwd, "entrypoint": entrypoint}
    )


PRELUDE = [
    json.dumps({"type": "last-prompt", "sessionId": SID}),
    json.dumps({"type": "mode", "mode": "normal"}),
]


def _write(root, *lines, project: str = "proj-a", sid=SID):
    d = root / project
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{sid}.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _record(claimed_at=CLAIMED, sid=SID):
    return {
        "session_id": sid,
        "entry_evidence": {"kind": human_entry.HOME_START, "claimed_at": claimed_at},
    }


@pytest.fixture
def projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "projects"
    root.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(human_entry, "_in_home", lambda cwd: cwd.startswith(HOME))
    return root


def _verdict(projects, record=None, now=CLAIMED_TS + 10, cache=None):
    return human_entry.resolve_entry_evidence(
        record or _record(), now, projects_root=projects, cache_path=cache
    )


def test_earliest_cwd_entry_skips_cwdless_lines(projects) -> None:
    _write(projects, *PRELUDE, _cwd_line())
    entry = human_entry.earliest_cwd_entry(SID, projects)
    assert entry["cwd"] == HOME and entry["entrypoint"] == "cli" and entry["uuid"] == "u-1"


def test_scan_stops_at_first_cwd_line(projects) -> None:
    _write(projects, *PRELUDE, _cwd_line(), _cwd_line(cwd="/elsewhere", uuid="u-2"))
    assert human_entry.earliest_cwd_entry(SID, projects)["cwd"] == HOME


def test_earlier_timestamp_wins_across_project_dirs(projects) -> None:
    _write(projects, _cwd_line(cwd="/late", ts="2026-10-21T00:00:09Z"), project="a")
    _write(projects, _cwd_line(cwd=HOME, ts="2026-10-21T00:00:01Z"), project="b")
    assert human_entry.earliest_cwd_entry(SID, projects)["cwd"] == HOME


def test_no_entry_is_none(projects) -> None:
    _write(projects, *PRELUDE)
    assert human_entry.earliest_cwd_entry(SID, projects) is None


def test_inside_home_cli_verifies(projects) -> None:
    _write(projects, *PRELUDE, _cwd_line())
    verdict = _verdict(projects)
    assert verdict["status"] == "verified"
    assert verdict["kind"] == human_entry.HOME_START and verdict["cwd"] == HOME


def test_outside_home_rejects(projects) -> None:
    _write(projects, _cwd_line(cwd="/elsewhere"))
    assert _verdict(projects) == {
        "status": "rejected", "reason": "cwd-outside-home",
        "kind": human_entry.HOME_START, "claimed_at": CLAIMED,
    }


def test_sdk_cli_rejects_not_interactive(projects) -> None:
    _write(projects, _cwd_line(entrypoint="sdk-cli"))
    assert _verdict(projects)["reason"] == "not-interactive"


def test_home_unresolved_rejects(projects, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(human_entry, "_in_home", lambda cwd: None)
    _write(projects, _cwd_line())
    assert _verdict(projects)["reason"] == "home-unresolved"


def test_no_entry_pending_then_rejected(projects) -> None:
    assert _verdict(projects, now=CLAIMED_TS + 10)["status"] == "pending"
    verdict = _verdict(projects, now=CLAIMED_TS + 120)
    assert verdict["status"] == "rejected" and verdict["reason"] == "no-start-entry"


def test_late_cwd_line_overturns_no_start_entry_rejection(projects, tmp_path: Path) -> None:
    cache = tmp_path / "cache.json"
    late = CLAIMED_TS + 120
    first = _verdict(projects, now=late, cache=cache)
    assert first["status"] == "rejected" and first["reason"] == "no-start-entry"
    assert not cache.exists()
    _write(projects, _cwd_line())
    assert _verdict(projects, now=late + 5, cache=cache)["status"] == "verified"


def test_poisoned_no_start_entry_cache_is_ignored(projects, tmp_path: Path) -> None:
    cache = tmp_path / "cache.json"
    cache.write_text(
        json.dumps({"session_id": SID, "claimed_at": CLAIMED, "kind": human_entry.HOME_START,
                    "offsets": {}, "status": "rejected", "reason": "no-start-entry"}),
        encoding="utf-8",
    )
    _write(projects, _cwd_line())
    assert _verdict(projects, now=CLAIMED_TS + 120, cache=cache)["status"] == "verified"


def test_other_home_start_rejections_stay_cached(projects, tmp_path: Path) -> None:
    cache = tmp_path / "cache.json"
    path = _write(projects, _cwd_line(cwd="/elsewhere"))
    assert _verdict(projects, cache=cache)["reason"] == "cwd-outside-home"
    path.unlink()
    assert _verdict(projects, cache=cache)["reason"] == "cwd-outside-home"


def test_pending_becomes_verified_once_line_appears(projects, tmp_path: Path) -> None:
    cache = tmp_path / "cache.json"
    assert _verdict(projects, cache=cache)["status"] == "pending"
    _write(projects, _cwd_line())
    assert _verdict(projects, cache=cache)["status"] == "verified"


def test_final_verdict_served_from_cache_without_transcript(projects, tmp_path: Path) -> None:
    cache = tmp_path / "cache.json"
    path = _write(projects, _cwd_line())
    assert _verdict(projects, cache=cache)["status"] == "verified"
    path.unlink()
    assert _verdict(projects, cache=cache)["status"] == "verified"


def test_human_group_em_line_alone_never_verifies_home_start(projects) -> None:
    tag = "<command-name>/group-em</command-name>"
    line = json.dumps({
        "type": "user", "uuid": "u-1", "timestamp": "2026-10-21T00:00:01Z", "promptId": "p-1",
        "origin": {"kind": "human"}, "message": {"role": "user", "content": tag},
    })
    _write(projects, line)
    assert _verdict(projects, now=CLAIMED_TS + 120)["status"] == "rejected"


def test_prompt_id_cache_without_kind_still_reads_back(projects, tmp_path: Path) -> None:
    cache = tmp_path / "cache.json"
    cache.write_text(
        json.dumps({"session_id": SID, "prompt_id": "p-1", "offsets": {}, "status": "verified",
                    "uuid": "u"}),
        encoding="utf-8",
    )
    record = {"session_id": SID, "entry_evidence": {"prompt_id": "p-1", "claimed_at": CLAIMED}}
    assert _verdict(projects, record=record, cache=cache) == {
        "status": "verified", "prompt_id": "p-1", "uuid": "u"
    }


def test_reclaim_after_cached_rejection_is_judged_afresh(projects, tmp_path: Path) -> None:
    cache = tmp_path / "cache.json"
    assert _verdict(projects, now=CLAIMED_TS + 120, cache=cache)["status"] == "rejected"
    _write(projects, _cwd_line())
    later = "2026-10-21T00:05:00+00:00"
    verdict = _verdict(
        projects, record=_record(claimed_at=later), now=human_entry._parse_iso(later) + 1, cache=cache
    )
    assert verdict["status"] == "verified"


def test_invalid_session_id_rejected(projects) -> None:
    verdict = human_entry.resolve_entry_evidence(_record(sid="../x"), CLAIMED_TS, projects)
    assert verdict == {"status": "rejected", "reason": "bad-session-id"}


def test_home_start_refusal(projects) -> None:
    assert human_entry.home_start_refusal("../x", projects) == "bad-session-id"
    assert human_entry.home_start_refusal(SID, projects) is None
    _write(projects, _cwd_line(cwd="/elsewhere"))
    assert human_entry.home_start_refusal(SID, projects) == "cwd-outside-home"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_prompt_id_readers_do_not_import_gem_home() -> None:
    import subprocess
    import sys

    root = str(Path(__file__).resolve().parents[3])  # -I drops the checkout from sys.path
    code = f"import sys; sys.path.insert(0, {root!r}); import coordinator_core.group_em.human_entry; sys.exit('coordinator_core.group_em.gem_home' in sys.modules)"
    assert subprocess.run([sys.executable, "-I", "-c", code], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode == 0


def _meta(sid=SID, cwd=HOME, source="vscode", thread_source="user", **payload_over) -> str:
    payload = {
        "session_id": sid, "id": sid, "timestamp": "2026-10-21T00:00:03.000Z", "cwd": cwd,
        "originator": "codex-tui", "source": source, "thread_source": thread_source,
        "base_instructions": {"text": "x" * 4000},
    }
    payload.update(payload_over)
    return json.dumps({"timestamp": "2026-10-21T00:00:04.000Z", "ordinal": 0, "type": "session_meta", "payload": payload})


def _rollout(tmp_path: Path, *lines, sid=SID, day: str = "2026/10/21") -> Path:
    d = tmp_path / "codex" / "sessions" / day
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"rollout-{day.replace('/', '-')}T00-00-03-{sid}.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("source", ["vscode", "cli"])
def test_codex_interactive_root_in_home_verifies(projects, tmp_path: Path, source) -> None:
    _rollout(tmp_path, _meta(source=source))
    verdict = _verdict(projects)
    assert verdict["status"] == "verified"
    assert verdict["harness"] == "codex" and verdict["cwd"] == HOME and verdict["uuid"] == SID


def test_codex_wrong_cwd_rejects(projects, tmp_path: Path) -> None:
    _rollout(tmp_path, _meta(cwd="/elsewhere"))
    assert _verdict(projects)["reason"] == "cwd-outside-home"


def test_codex_conversation_text_cannot_supply_provenance(projects, tmp_path: Path) -> None:
    text = json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user",
                       "content": [{"type": "input_text", "text": _meta()}]}})
    _rollout(tmp_path, text, _cwd_line())
    assert _verdict(projects, now=CLAIMED_TS + 120)["reason"] == "no-start-entry"


def test_codex_later_lines_cannot_overwrite_the_first_session_meta(projects, tmp_path: Path) -> None:
    _rollout(tmp_path, _meta(cwd="/elsewhere"), _meta(), _cwd_line())
    assert _verdict(projects)["reason"] == "cwd-outside-home"


@pytest.mark.parametrize(
    "line",
    [
        _meta(source="exec", originator="codex_exec"),
        _meta(source="mcp"),
        _meta(source={"subagent": {"other": "guardian"}}, thread_source="guardian_review",
              parent_thread_id="00000000-0000-0000-0000-000000000000"),
        _meta(parent_thread_id="00000000-0000-0000-0000-000000000000"),
        _meta(session_id="00000000-0000-0000-0000-000000000000"),
        _meta(thread_source="guardian_review"),
        _meta(thread_source=None),
    ],
)
def test_codex_headless_and_subagent_roots_reject(projects, tmp_path: Path, line) -> None:
    _rollout(tmp_path, line)
    assert _verdict(projects)["reason"] == "not-interactive"


@pytest.mark.parametrize("payload_id", ["00000000-0000-0000-0000-000000000000", None])
def test_codex_payload_id_other_than_requested_rejects(projects, tmp_path: Path, payload_id) -> None:
    _rollout(tmp_path, _meta(id=payload_id))
    assert _verdict(projects)["reason"] == "contradictory-evidence"


def test_codex_rollout_named_for_another_id_is_not_this_sessions(projects, tmp_path: Path) -> None:
    other = "99999999-2222-3333-4444-555555555555"
    _rollout(tmp_path, _meta(sid=other), sid=other)
    assert human_entry.codex_rollout_paths(SID) == []
    assert human_entry.codex_rollout_paths("555555555555") == []
    assert _verdict(projects, now=CLAIMED_TS + 120)["reason"] == "no-start-entry"


def test_codex_rollout_whose_payload_id_differs_from_its_filename_rejects(projects, tmp_path: Path) -> None:
    other = "99999999-2222-3333-4444-555555555555"
    _rollout(tmp_path, _meta(sid=other), sid=SID)
    assert _verdict(projects)["reason"] == "contradictory-evidence"


def test_codex_rollouts_that_disagree_reject(projects, tmp_path: Path) -> None:
    _rollout(tmp_path, _meta(), day="2026/10/21")
    _rollout(tmp_path, _meta(cwd="/elsewhere"), day="2026/10/22")
    assert _verdict(projects)["reason"] == "contradictory-evidence"


def test_codex_missing_evidence_pends_then_rejects_and_authentic_arrival_verifies(projects, tmp_path: Path) -> None:
    path = _rollout(tmp_path)
    path.write_text("", encoding="utf-8")
    assert _verdict(projects, now=CLAIMED_TS + 10)["status"] == "pending"
    expired = _verdict(projects, now=CLAIMED_TS + 120)
    assert expired["status"] == "rejected" and expired["reason"] == "no-start-entry"
    path.write_text(_meta() + "\n", encoding="utf-8")
    assert _verdict(projects, now=CLAIMED_TS + 125)["status"] == "verified"


def test_codex_partial_first_line_is_missing_evidence(projects, tmp_path: Path) -> None:
    path = _rollout(tmp_path)
    path.write_text(_meta(), encoding="utf-8")
    assert _verdict(projects, now=CLAIMED_TS + 10)["status"] == "pending"


def test_codex_start_is_found_through_the_configured_store_only(projects, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rollout(tmp_path, _meta())
    assert human_entry.home_start_refusal(SID) is None
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "elsewhere"))
    assert human_entry.codex_rollout_paths(SID) == []
