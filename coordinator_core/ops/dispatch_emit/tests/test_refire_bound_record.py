"""A refire's `refire-launches.jsonl` line exists only once its fire is bound; an unbound launch is parked in
`refire-pending.json`, stays visible to the readers (`latest_launcher`), and is promoted by `stamp_run_fire`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stamp_run_fire
from coordinator_core.warm import live_runs

RUN = "warp-2026-12-14-refire-bound-20261214T000000-aaaaaa"


@pytest.fixture
def launch(tmp_path: Path):
    (tmp_path / ".git").mkdir()
    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    script = tmp_path / "launcher.workflow.mjs"
    script.write_text("// launcher\n", encoding="utf-8")
    return tmp_path, rd, script


def _lines(rd: Path) -> list:
    path = rd / hrr.REFIRE_LOG_FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_a_refire_that_never_binds_leaves_no_log_line_but_stays_visible(launch):
    root, rd, script = launch
    hook._record_refire(rd, script, "launcher", None, "toolu_1")
    assert _lines(rd) == []
    assert (rd / hrr.REFIRE_PENDING_FILE).is_file()
    launcher = hrr.latest_launcher(rd)
    assert launcher is not None and launcher["kind"] == "launcher" and launcher["script_path"] == script.as_posix()


def test_a_refire_that_binds_leaves_exactly_one_line_and_no_pending_file(launch):
    root, rd, script = launch
    hook._record_refire(rd, script, "launcher", None, "toolu_1")
    assert stamp_run_fire(root, RUN, "fire-1") is True
    (line,) = _lines(rd)
    assert line["fire_id"] == "fire-1" and line["tool_use_id"] == "toolu_1" and line["kind"] == "launcher"
    assert not (rd / hrr.REFIRE_PENDING_FILE).exists()
    assert hrr.latest_launcher(rd)["script_path"] == script.as_posix()
    assert stamp_run_fire(root, RUN, "fire-1") is True  # a second bind appends nothing
    assert len(_lines(rd)) == 1


def test_a_refused_launch_is_never_promoted(launch):
    root, rd, script = launch
    hook._record_refire(rd, script, "launcher", None, "toolu_1")
    assert hrr.mark_refire_refused(rd, "toolu_1") is True
    assert hrr.mark_refire_refused(rd, "toolu_1") is False
    assert stamp_run_fire(root, RUN, "fire-1") is True
    assert _lines(rd) == []


def test_a_newer_launch_replaces_the_parked_one(launch):
    root, rd, script = launch
    hook._record_refire(rd, script, "launcher", None, "toolu_1")
    hook._record_refire(rd, script, "stored", "c" * 40, "toolu_2")
    assert stamp_run_fire(root, RUN, "fire-2") is True
    (line,) = _lines(rd)
    assert line["tool_use_id"] == "toolu_2" and line["kind"] == "stored"


def test_an_unbound_launch_still_reads_as_unattached_to_the_wedge_repair(launch, monkeypatch):
    root, rd, script = launch
    monkeypatch.setattr(halted_run, "fire_live", lambda r, run_id, since=None: False)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda r, run_id: False)
    assert halted_run.refire_unattached(rd, root) is False  # no launch recorded at all
    hook._record_refire(rd, script, "launcher", None, "toolu_1")
    assert halted_run.refire_unattached(rd, root) is True
