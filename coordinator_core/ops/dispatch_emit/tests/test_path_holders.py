"""dispatch.path_holders: held_by names only runs the release_halted_path hold truth calls held."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from coordinator_core.ipc import get_op_handler
from coordinator_core.ops.dispatch_emit import halted_withheld_index, path_holders, release_halted_path
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

_STAMP = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
PATH = "src/stage_routes.py"
LIVE_HALTED = f"warp-demo-{_STAMP}-a00001"
LANDED = f"ask-{_STAMP}-a00002"
SUPERSEDED = f"ask-{_STAMP}-a00003"
RELEASED = f"ask-{_STAMP}-a00004"
NEVER = f"ask-{_STAMP}-a00005"
LIVE_DECLARING = f"ask-{_STAMP}-a00006"
OWN = f"ask-{_STAMP}-a00007"


def _marker(root: Path, run: str, marker: dict) -> None:
    rdir = record_dir(root, run)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")


def _halted(root: Path, run: str, *, withheld=None, released=None, status="halted", indexed=True) -> None:
    marker = {"status": status, "run_artifacts": {"withheld": withheld if withheld is not None else {PATH: "x"}}}
    if released:
        marker["released_paths"] = released
    _marker(root, run, marker)
    if indexed:
        halted_withheld_index.record_declared(root, run, [PATH])


def _fixture(root: Path) -> None:
    _halted(root, LIVE_HALTED)
    _halted(root, LANDED, status="landed")
    _halted(root, SUPERSEDED, status="superseded")
    _halted(root, RELEASED, withheld={}, released={PATH: {"reason": "done", "session": "", "at": "t"}})
    _halted(root, NEVER, withheld={"src/other.py": "x"})
    _halted(root, OWN)
    rdir = record_dir(root, LIVE_DECLARING)
    rdir.mkdir(parents=True)
    (rdir / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": [PATH]}]}), encoding="utf-8")


def test_op_is_registered() -> None:
    assert get_op_handler(path_holders.OP_NAME) is not None


def test_only_live_holders_are_named(tmp_path: Path) -> None:
    _fixture(tmp_path)

    out = path_holders.held_by(tmp_path, [PATH, "src/free.py"], own_run_ids=[OWN])

    assert out == {PATH: sorted([LIVE_HALTED, LIVE_DECLARING]), "src/free.py": []}
    for gone in (LANDED, SUPERSEDED, RELEASED, NEVER, OWN):
        assert gone not in out[PATH]


def test_terminal_runs_hold_nothing_but_the_live_one_does(tmp_path: Path) -> None:
    _fixture(tmp_path)

    assert release_halted_path.hold_reason(tmp_path, LANDED, PATH) == "recorded-landed"
    assert release_halted_path.hold_reason(tmp_path, SUPERSEDED, PATH) == "recorded-superseded"
    assert release_halted_path.hold_reason(tmp_path, RELEASED, PATH) == "done"
    assert release_halted_path.hold_reason(tmp_path, NEVER, PATH) == "not-held"
    assert release_halted_path.hold_reason(tmp_path, LIVE_HALTED, PATH) is None
    assert release_halted_path.hold_reason(tmp_path, LIVE_DECLARING, PATH) is None


def test_hold_reason_never_raises_and_writes_nothing(tmp_path: Path) -> None:
    assert release_halted_path.hold_reason(tmp_path, "../bad", PATH) is None
    assert not (tmp_path / "state").exists()


def test_non_run_tokens_are_never_named(tmp_path: Path) -> None:
    _halted(tmp_path, "withheld")
    _halted(tmp_path, "note")

    assert path_holders.held_by(tmp_path, [PATH]) == {PATH: []}


def test_op_reply_is_complete_and_excludes_own_run(tmp_path: Path) -> None:
    _fixture(tmp_path)

    out = path_holders._handler({"paths": [PATH], "own_run_id": LIVE_HALTED}, tmp_path / ".git")

    assert out == {"ok": True, "holders": {PATH: sorted([LIVE_DECLARING, OWN])}}
    assert path_holders._handler({"paths": "x"}, tmp_path / ".git")["ok"] is False
