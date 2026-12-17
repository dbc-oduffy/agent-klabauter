"""adopt_or_surface: header script_path adoption and release of a positively-dead submitter's unlaunchable orphan."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, minted_bound, record
from coordinator_core.ask_spool.tests.test_minted_bound import _marker, _minted
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, read_run_stage
from coordinator_core.session import external_registry

DEAD_SID = "sess-dead"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(external_registry, "host_gone", lambda sid, directory=None: sid == DEAD_SID)
    monkeypatch.setattr(external_registry, "terminal_receipt_dead", lambda sid, directory=None, **kw: False)
    monkeypatch.setattr(drain, "_gem_session", lambda: "gem-1")


def _stage(root, run_id, session):
    return {**read_run_stage(root, run_id), "session_id": session}


def _set_script_path(root, sid, rel):
    path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "script_path": rel}, payload)
    return {**header, "script_path": rel}


def _default_script(root, run_id):
    return root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"


def test_header_script_path_is_adopted_when_the_default_script_is_absent(tmp_path):
    sid, run_id, _ = _minted(tmp_path)
    assert not _default_script(tmp_path, run_id).exists()
    rel = "elsewhere/launch.workflow.mjs"
    header = _set_script_path(tmp_path, sid, rel)
    (tmp_path / rel).parent.mkdir(parents=True)
    (tmp_path / rel).write_text("// wf", encoding="utf-8")
    assert minted_bound.adopt_or_surface(tmp_path, run_id, _stage(tmp_path, run_id, DEAD_SID), header, time.time()) == "adopted"
    assert sid in drain._owed_fires(str(tmp_path))
    assert _marker(tmp_path, run_id) is None


def test_dead_submitter_orphan_without_a_script_is_halted_and_its_minted_entry_cleared(tmp_path):
    sid, run_id, header = _minted(tmp_path)
    stage = _stage(tmp_path, run_id, DEAD_SID)
    assert minted_bound.adopt_or_surface(tmp_path, run_id, stage, header, time.time()) == "released"
    marker = _marker(tmp_path, run_id)
    assert marker is not None and minted_bound.DEAD_SUBMITTER_ORPHAN in json.dumps(marker)
    assert not Path(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX)).exists()
    assert sid not in drain._owed_fires(str(tmp_path))


def test_dead_submitter_orphan_with_no_spool_entry_is_released(tmp_path):
    sid, run_id, _ = _minted(tmp_path)
    Path(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX)).unlink()
    assert minted_bound.adopt_or_surface(tmp_path, run_id, _stage(tmp_path, run_id, DEAD_SID), None, time.time()) == "released"
    assert minted_bound.DEAD_SUBMITTER_ORPHAN in json.dumps(_marker(tmp_path, run_id))


def test_live_or_unknown_submitter_is_surfaced_never_released(tmp_path):
    sid, run_id, header = _minted(tmp_path)
    for session in ("sess-alive", None):
        stage = _stage(tmp_path, run_id, session)
        assert minted_bound.adopt_or_surface(tmp_path, run_id, stage, header, time.time()) == "surfaced"
        assert _marker(tmp_path, run_id) is None
        assert Path(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX)).exists()


def test_dead_submitter_run_already_started_is_surfaced_never_released(tmp_path):
    sid, run_id, header = _minted(tmp_path)
    stage = {**_stage(tmp_path, run_id, DEAD_SID), "plan_started_at": "2026-12-04T00:00:00Z"}
    assert minted_bound.adopt_or_surface(tmp_path, run_id, stage, header, time.time()) == "surfaced"
    assert _marker(tmp_path, run_id) is None
