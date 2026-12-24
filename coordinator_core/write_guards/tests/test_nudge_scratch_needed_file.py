"""nudge_scratch_needed_file: the guard, its join to the winning advisory, and the write hook."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.hooks import preuse_write_dispatch
from coordinator_core.write_guards import engine
from coordinator_core.write_guards import nudge_scratch_needed_file as guard

_MEMO = 'run(model_asset_path="scratch/likeness/models/face_landmarker.task")\n'
_OTHER = 'from pathlib import Path\nX = Path("scratch/other/weights.bin").read_bytes()\n'
_TAG = "[scratch-input]"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_SCRATCH_ROOT_PIN", str(tmp_path / "pinned-scratch-root"))
    return tmp_path


def _write(repo: Path, content: str, name: str = "probe.py", session: str = "scratch-s1") -> dict:
    return {
        "tool_name": "Write",
        "session_id": session,
        "cwd": str(repo),
        "tool_input": {"file_path": str(repo / name), "content": content},
    }


def _context(out) -> str:
    return ((out or {}).get("hookSpecificOutput") or {}).get("additionalContext") or ""


def _envelope(text: str, decision: str | None = None) -> dict:
    hso = {"hookEventName": "PreToolUse", "additionalContext": text}
    if decision:
        hso["permissionDecision"] = decision
    return {"hookSpecificOutput": hso}


def _with_winner(monkeypatch: pytest.MonkeyPatch, envelope: dict, cls: str) -> None:
    winner = engine._Guard("fake_winner", cls, ["Write"], 10, lambda _payload: envelope)
    scratch = engine._Guard("nudge_scratch_needed_file", "advisory", guard.MATCHERS, guard.PRIORITY, guard.check)
    monkeypatch.setattr(engine, "_discover_guards", lambda: ([winner, scratch], []))


def test_write_names_path_file_and_both_keys(repo):
    text = _context(guard.check(_write(repo, _MEMO)))
    assert text.startswith(f"{_TAG} probe.py:1 reads scratch/likeness/models/face_landmarker.task")
    assert "paths.durable_root" in text and "paths.build_root" in text
    assert "\n" not in text


@pytest.mark.parametrize("tool", ["Edit", "MultiEdit"])
def test_edit_reports_only_an_added_read(repo, tool):
    target = repo / "probe.py"
    target.write_text(_MEMO + "y = 1\n", encoding="utf-8")

    def payload(old: str, new: str) -> dict:
        pair = {"old_string": old, "new_string": new}
        body = pair if tool == "Edit" else {"edits": [pair]}
        return {"tool_name": tool, "cwd": str(repo), "tool_input": {"file_path": str(target), **body}}

    assert guard.check(payload("y = 1", "y = 2")) is None
    text = _context(guard.check(payload("y = 1\n", _OTHER)))
    assert "scratch/other/weights.bin" in text
    assert "face_landmarker" not in text and "more)" not in text


def test_rewriting_an_old_read_is_quiet_and_oversize_files_stay_quiet(repo):
    target = repo / "probe.py"
    target.write_text(_MEMO, encoding="utf-8")
    assert guard.check(_write(repo, _MEMO)) is None
    target.write_text("#" * (300 * 1024), encoding="utf-8")
    assert guard.check(_write(repo, _MEMO)) is None


def test_line_leads_the_winning_advisory(repo, monkeypatch):
    _with_winner(monkeypatch, _envelope("winner text"), "advisory")
    first, second = _context(engine.evaluate(_write(repo, _MEMO))).split("\n")
    assert first.startswith(_TAG) and second == "winner text"
    assert _context(engine.evaluate(_write(repo, "x = 1\n"))) == "winner text"


def test_line_joins_a_held_demoted_hard_deny(repo, monkeypatch):
    _with_winner(monkeypatch, _envelope("demoted warning"), "hard-deny")
    text = _context(engine.evaluate(_write(repo, _MEMO)))
    assert text.startswith(_TAG) and text.endswith("demoted warning")


@pytest.mark.parametrize("cls", ["hard-deny", "advisory"])
def test_a_deny_is_unchanged(repo, monkeypatch, cls):
    deny = _envelope("blocked", "deny")
    _with_winner(monkeypatch, deny, cls)
    monkeypatch.setattr(engine, "_annotate_unlock", lambda out, *a, **k: out)
    monkeypatch.setattr(engine, "_apply_level", lambda _n, out, *_a: out)
    assert engine.evaluate(_write(repo, _MEMO)) == _envelope("blocked", "deny")


def test_absolute_scratch_root_shows_beside_concrete_path_citations(repo):
    target = (repo / "pinned-scratch-root" / "models" / "m.task").as_posix()
    payload = _write(repo, f'from pathlib import Path\nX = Path("{target}").read_bytes()\n')
    text = _context(engine.evaluate(payload))
    assert text.count(_TAG) == 1 and target in text.split("\n")[0]


def test_hook_shows_the_line_when_em_code_dispatch_also_fires(repo, monkeypatch):
    monkeypatch.setattr(
        "coordinator_core.write_guards.nudge_em_code_dispatch._op", lambda _payload: _envelope("engine-first")
    )
    out = preuse_write_dispatch._handler(_write(repo, _MEMO, session="scratch-em"))
    assert _context(out).count(_TAG) == 1 and _context(out).endswith("engine-first")
    assert out["hookSpecificOutput"].get("permissionDecision") != "deny"


def test_a_repeated_use_instead_winner_does_not_silence_the_line(repo, monkeypatch):
    _with_winner(monkeypatch, _envelope("Use instead: something else"), "advisory")
    session = "scratch-dedupe"
    preuse_write_dispatch._handler(_write(repo, "x = 1\n", session=session))
    repeated = preuse_write_dispatch._handler(_write(repo, "x = 1\n", session=session))
    assert not _context(repeated)
    for body, path in ((_MEMO, "face_landmarker"), (_OTHER, "weights.bin")):
        assert path in _context(preuse_write_dispatch._handler(_write(repo, body, session=session)))


def test_an_unscanned_file_type_is_never_read(repo, monkeypatch) -> None:
    read: list = []
    monkeypatch.setattr("coordinator_core.write_guards._post_write_body.read_pre_image", read.append)
    assert guard.check(_write(repo, _MEMO, name="notes.md")) is None
    assert read == []


def test_no_process_is_spawned(repo, monkeypatch):
    def _refuse(*_args, **_kwargs):
        raise AssertionError("spawned a process")

    monkeypatch.setattr(subprocess, "Popen", _refuse)
    assert _TAG in _context(guard.check(_write(repo, _MEMO)))
