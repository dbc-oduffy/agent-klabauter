"""Pins the bytes the coordinator contributes after a compaction: PreCompact steering, the
post-compaction PostToolUse advisory, and the compact SessionStart legs. Any growth fails here."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from coordinator_core.hooks import context_pressure_precompact as cpp  # noqa: E402
from coordinator_core.testing import git_setup
from coordinator_core.hooks import postuse_advisory_dispatch as pad  # noqa: E402
from coordinator_core.hooks import sessionstart_dispatch as sd  # noqa: E402
from coordinator_core.session_hub_path import session_dir_for  # noqa: E402
from coordinator_core.temp_layout import managed_tempdir  # noqa: E402
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402

pytestmark = [pytest.mark.spawns_process]

SESSION = "test-session-bytes-pin"
STATIC_STEERING_BYTES = 84
STATIC_ADVISORY_BYTES = 81
SKILL_BODY = "---\nname: fake-skill\ndescription: fake skill body marker\n---\nFAKE-SKILL-BODY-TEXT"
COMMAND_ARGS = "<command-args>old</command-args>"
_FIXTURE = Path(__file__).parent / "fixtures" / "pm_turns_two_directives.jsonl"
FORBIDDEN = ("FAKE-SKILL-BODY-TEXT", "fake skill body marker", "name: fake-skill",
             "<command-args>", "SKILL.md")


def _git(repo, *args):
    return git_setup.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True,
                          **no_console_creationflags())


def _populated_session(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    sdir = session_dir_for(repo / ".git", SESSION)
    sdir.mkdir(parents=True)
    notes = [f"carry-forward-note-{i} " + "x" * 200 for i in range(5)]
    (sdir / "baton.json").write_text(
        json.dumps({"session_id": SESSION, "carry_forward": notes}), encoding="utf-8")
    turns = _FIXTURE.read_text(encoding="utf-8").splitlines()
    turns += [json.dumps({"turn": i, "prompt": f"filler turn {i} " + "y" * 120})
              for i in range(len(turns), 50)]
    (sdir / "pm_turns.jsonl").write_text("\n".join(turns) + "\n", encoding="utf-8")
    return repo, sdir, notes


def _lines(text):
    return len(text.splitlines())


def _bytes(text):
    return len(text.encode("utf-8"))


@pytest.fixture
def compaction(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    repo, sdir, notes = _populated_session(tmp_path)
    monkeypatch.chdir(repo)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        (json.dumps({"type": "user", "message": {"content": SKILL_BODY + COMMAND_ARGS}}) + "\n") * 200,
        encoding="utf-8")
    payload = json.dumps({"session_id": SESSION, "cwd": str(repo), "trigger": "auto",
                          "transcript_path": str(transcript)})
    steering = cpp.run(payload)
    transcript.write_text("small\n", encoding="utf-8")
    advisory = pad._check_context_pressure_sync(SESSION, str(transcript))
    return {"steering": steering, "advisory": advisory, "repo": repo, "sdir": sdir, "notes": notes}


@pytest.fixture
def short_hub(monkeypatch):
    from coordinator_core.session_baton import store

    hub = Path("hub")
    monkeypatch.setattr(store, "baton_dir", lambda sid, cwd=None: hub / sid if sid else None)
    return hub / SESSION


def test_steering_within_caps_and_points_at_journal(compaction, short_hub):
    text = cpp.build_steering(SESSION, str(compaction["repo"]))
    assert _lines(text) == 1
    assert _bytes(text) < 200
    assert "pm_turns.jsonl" in text and str(short_hub) in text
    assert "carry-forward-note" not in text and "UNMAPPED" not in text
    assert "Compaction steering" not in text


def test_oversize_journal_path_falls_back_to_static_steering(compaction, monkeypatch):
    from coordinator_core.session_baton import store

    long_dir = Path("h" * 250) / SESSION
    monkeypatch.setattr(store, "baton_dir", lambda sid, cwd=None: long_dir if sid else None)
    text = cpp.build_steering(SESSION, str(compaction["repo"]))
    assert text == cpp._STEERING_RULES and _bytes(text) < 200


def test_advisory_within_caps_and_inlines_no_snapshot(compaction):
    text = compaction["advisory"]
    assert "COMPACTION OCCURRED" in text
    assert _lines(text) <= 3
    assert _bytes(text) <= pad.ADVISORY_MAX_BYTES
    snapshot = managed_tempdir() / f"compaction-state-{SESSION}.md"
    assert snapshot.is_file() and str(snapshot) in text
    body = snapshot.read_text(encoding="utf-8")
    assert body.strip() and body not in text
    assert "UNMAPPED PM directive" not in body and "UNMAPPED PM directive" not in text
    assert "PRE-COMPACTION STATE SNAPSHOT" not in text


def test_static_parts_have_exact_byte_counts():
    assert _bytes(cpp._STEERING_RULES) == STATIC_STEERING_BYTES
    assert STATIC_STEERING_BYTES < 200 and _lines(cpp._STEERING_RULES) == 1
    advisory = ("COMPACTION OCCURRED: re-orient with TaskList. "
                "Reload ToolSearch tools before use.")
    assert _bytes(advisory) == STATIC_ADVISORY_BYTES
    assert STATIC_ADVISORY_BYTES <= pad.ADVISORY_MAX_BYTES


def test_advisory_without_snapshot_is_the_static_text(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("small\n", encoding="utf-8")
    sentinel = os.path.join(str(managed_tempdir()), f"compaction-occurred-{SESSION}")
    Path(sentinel).write_text("100000", encoding="utf-8")

    text = pad._check_context_pressure_sync(SESSION, str(transcript))

    assert _bytes(text) == STATIC_ADVISORY_BYTES and "State snapshot" not in text


def test_stale_snapshot_from_earlier_compaction_is_not_cited(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("small\n", encoding="utf-8")
    tmp = str(managed_tempdir())
    sentinel = Path(tmp) / f"compaction-occurred-{SESSION}"
    sentinel.write_text("100000", encoding="utf-8")
    snapshot = Path(tmp) / f"compaction-state-{SESSION}.md"
    snapshot.write_text("old", encoding="utf-8")
    old = sentinel.stat().st_mtime - 3600
    os.utime(snapshot, (old, old))

    text = pad._check_context_pressure_sync(SESSION, str(transcript))

    assert "State snapshot" not in text and _bytes(text) == STATIC_ADVISORY_BYTES


def test_over_cap_advisory_falls_back_to_static_text(tmp_path, monkeypatch):
    long_dir = tmp_path / ("d" * 120) / ("e" * 120) / ("f" * 120)
    long_dir.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(long_dir))
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("small\n", encoding="utf-8")
    tmp = str(managed_tempdir())
    Path(tmp, f"compaction-occurred-{SESSION}").write_text("100000", encoding="utf-8")
    Path(tmp, f"compaction-state-{SESSION}.md").write_text("snap", encoding="utf-8")

    text = pad._check_context_pressure_sync(SESSION, str(transcript))

    assert _bytes(text) == STATIC_ADVISORY_BYTES and "State snapshot" not in text


def test_no_skill_body_or_command_args_in_any_output(compaction):
    for out in (compaction["steering"], compaction["advisory"]):
        for needle in FORBIDDEN:
            assert needle not in out


def test_sessionstart_compact_without_bound_run_carries_no_skill_text(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    from coordinator_core import warp_live

    monkeypatch.setattr(warp_live, "live_run_for_session", lambda root, sid, **kw: None)
    for _k, _s, fn_name in sd._LEGS:
        if fn_name != "_leg_objective_resume":
            monkeypatch.setattr(sd, fn_name, lambda payload: None)
    payload = {"source": "compact", "session_id": SESSION, "cwd": str(tmp_path)}

    res = asyncio.run(sd._handler({"payload": payload}))

    out = res.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert "DURABLE OBJECTIVE" not in out
    for needle in FORBIDDEN:
        assert needle not in out
