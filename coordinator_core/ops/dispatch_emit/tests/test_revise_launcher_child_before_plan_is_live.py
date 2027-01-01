"""workflow.revise on a minted launcher child: live only while its launcher is working."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core import launch_records, warp_live
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token

RUN = "ask-20261222T120516-111ecb"
PARENT = "ask-parent-20261222T120516-a2f733"
REL = "state/sizings/2026-12-22-launcher-child.yaml"
SESSION = "launcher-session"
CALL = "toolu_launch"
TASK = "wlaunch1"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: tmp_path / "legacy" / name)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda *_a: False)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (repo / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    rl.start(repo, RUN)
    rl.bind(repo, RUN, REL, ask_text="a raw ask")
    assert rl._run_never_started(repo, RUN)
    return repo


def _script(root: Path) -> str:
    return str(root / "scratch" / "warp" / f"{PARENT}.launcher.workflow.mjs")


def _transcript(root: Path) -> Path:
    return root.parent / "transcript.jsonl"


def _submit(root: Path) -> None:
    _transcript(root).write_text("{}\n", encoding="utf-8")
    warp_live.record_submission(
        root, RUN, session_id=SESSION, transcript_path=str(_transcript(root)),
        script_path=_script(root), sizing_rel=REL, tool_use_id=CALL,
    )


def _launch_record(root: Path, name: str = TASK, **extra: object) -> None:
    path = launch_records.record_path(str(root.parent / "managed"), SESSION, name)
    record = {"scriptPath": _script(root), "fired_at": 2_000_000_000, "tool_use_id": CALL, **extra}
    Path(path).write_text(json.dumps(record), encoding="utf-8")


def _append(root: Path, line: dict) -> None:
    with _transcript(root).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line) + "\n")


def _launch_result(root: Path) -> None:
    _append(root, {
        "message": {"content": [{"type": "tool_result", "tool_use_id": CALL}]},
        "toolUseResult": {"status": "async_launched", "taskId": TASK},
    })


def _end(root: Path) -> None:
    _append(root, {"type": "user", "message": {"content": (
        f"<task-notification>\n<task-id>{TASK}</task-id>\n<status>completed</status>\n"
        "<result>done</result>\n</task-notification>"
    )}})


def _revise(root: Path) -> dict:
    return rl._handler({"run_id": RUN, "note": "context only"}, repo_root=root)


def _assert_live(out: dict) -> None:
    assert out["run_live"] is True
    assert out.get("next", {}).get("kind") != "refire"


def test_working_launcher_reads_live(root: Path) -> None:
    _submit(root)
    _launch_record(root)
    _assert_live(_revise(root))


def test_launch_still_pending_capture_reads_live_from_the_transcript(root: Path) -> None:
    _submit(root)
    _launch_record(root, CALL, pending=True)
    _launch_result(root)
    _assert_live(_revise(root))


def test_ended_launcher_is_not_live(root: Path) -> None:
    _submit(root)
    _launch_record(root)
    _end(root)
    assert _revise(root)["run_live"] is False


def test_exited_launcher_owner_is_not_live(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _submit(root)
    _launch_record(root)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda *_a: True)
    assert _revise(root)["run_live"] is False


def test_submission_with_no_launch_is_not_live(root: Path) -> None:
    _submit(root)
    assert _revise(root)["run_live"] is False


def test_unreadable_transcript_is_not_live(root: Path) -> None:
    _submit(root)
    _launch_record(root)
    _transcript(root).unlink()
    assert _revise(root)["run_live"] is False


def test_token_only_is_not_live(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_token, "is_live", lambda *_a: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a: True)
    monkeypatch.setattr(run_token, "live_records", lambda _r: iter([{"run_id": PARENT, "sizing_rel": REL}]))
    assert _revise(root)["run_live"] is False
