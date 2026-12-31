"""dispatch.ask_stage for the second run of one split parks while the first run is still landing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import ask_stage, run_token, stage_wait
from coordinator_core.ops.dispatch_emit.tests import split_overlap_fixture as fixture
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.spawns_process


@pytest.fixture(autouse=True)
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "managed"
    home.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: home)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: home / name)


def _build(tmp_path: Path, **kwargs) -> tuple[Path, dict]:
    root = (tmp_path / "repo").resolve()
    kwargs.setdefault("holder_pid", os.getpid())
    return root, fixture.build(root, **kwargs)


def _call(root: Path, params: dict) -> dict:
    reply = ask_stage._handler(dict(params), repo_root=root)
    assert "error" not in reply, reply
    return reply


def _live(root: Path, run_id: str) -> bool:
    return any(r["run_id"] == run_id for r in run_token.live_records(root))


def _spooled_resumes(root: Path) -> list[str]:
    paths = [spool.entry_path(str(root), spool_id) for spool_id in spool.list_pending(str(root))]
    bodies = [spool.read_entry(path)[1] for path in paths]
    return [json.loads(body)["tool_input"]["args"]["resume_run_id"] for body in bodies]


@pytest.mark.parametrize("deadline_offset", [-60.0, 600.0], ids=["deadline-past", "deadline-ahead"])
def test_second_run_parks_behind_the_landing_run(tmp_path: Path, deadline_offset: float) -> None:
    root, params = _build(tmp_path, deadline_offset=deadline_offset)
    reply = _call(root, params)
    assert reply["parked"] == ask_stage.STAGE_WAIT_PARKED
    assert reply["waiting"]["blockers"] == ["first"]
    assert _live(root, "second")


def test_parked_run_is_woken_by_the_first_runs_end_and_then_stages(tmp_path: Path) -> None:
    root, params = _build(tmp_path)
    _call(root, params)

    assert stage_wait.sweep_terminal(root) == []
    assert stage_wait.read(root, "second")["started"] is False
    assert _live(root, "second")

    run_token.consume(root, "first")
    assert not _live(root, "second")
    assert _spooled_resumes(root) == ["second"]

    run_token.mint(
        root, "second", fixture.script_rel("second"), sizing_rel=fixture.sizing_rel("second")
    )
    reply = _call(root, params)
    assert "parked" not in reply
    assert reply["manifest_handle"]


@pytest.mark.parametrize("deadline_offset", [-60.0, 600.0], ids=["deadline-past", "deadline-ahead"])
def test_a_dead_holder_does_not_block(tmp_path: Path, deadline_offset: float) -> None:
    exited = subprocess.Popen([sys.executable, "-c", ""], **no_console_creationflags())
    exited.wait()
    root, params = _build(tmp_path, holder_pid=exited.pid, deadline_offset=deadline_offset)
    reply = _call(root, params)
    assert "parked" not in reply
    assert reply["manifest_handle"]


def test_disjoint_writes_both_stage(tmp_path: Path) -> None:
    root, params = _build(tmp_path)
    plan = root / params["plan_path"]
    text = plan.read_text(encoding="utf-8").replace("pkg/", "other/")
    plan.write_text(text, encoding="utf-8", newline="\n")
    reply = _call(root, params)
    assert "parked" not in reply
    assert reply["manifest_handle"]
