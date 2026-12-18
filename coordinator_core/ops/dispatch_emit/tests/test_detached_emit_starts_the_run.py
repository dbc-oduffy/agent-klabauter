"""A detached emit that writes the run script starts the run through the drain's fire path; nothing else would."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import detached_emit, minted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, RUN_STAGE_FILE, record_dir

RUN = "warp-starts-the-run-20261218T114845-eb19bc"


@pytest.fixture
def root(tmp_path):
    (tmp_path / ".git").mkdir()
    d = record_dir(tmp_path, RUN)
    d.mkdir(parents=True)
    (d / RUN_STAGE_FILE).write_text('{"stage": "minted"}', encoding="utf-8")
    return tmp_path


def _params(root: Path, **extra) -> Path:
    path = root / "scratch" / "warp" / "defer-params-x.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ask": "x", "session_id": "sess-1", **extra}), encoding="utf-8")
    return path


def _emit_writing_script(params, root):
    path = root / RUN_DIR_ROOT / f"{RUN}{minted_run.RUN_SCRIPT_SUFFIX}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("// script\n", encoding="utf-8")
    return {}


def test_the_emitted_run_is_fired_with_its_session_script_and_args(root):
    fired: list = []
    fire = lambda r, run_id, **kw: fired.append((r, run_id, kw)) or {"fire_id": "f"}  # noqa: E731
    assert detached_emit.run(root, RUN, 0, _params(root), emit=_emit_writing_script, fire=fire, poll_s=0.01) == 0
    assert len(fired) == 1
    _, run_id, kw = fired[0]
    assert run_id == RUN
    assert kw["script"] == root / RUN_DIR_ROOT / f"{RUN}{minted_run.RUN_SCRIPT_SUFFIX}"
    assert kw["spool_header"]["session_id"] == "sess-1"
    assert kw["spool_header"]["fire_args"]["repoRoot"] == root.as_posix()


def test_the_default_fire_is_the_drains(root, monkeypatch):
    from coordinator_core.ask_spool import drain

    fired: list = []
    monkeypatch.setattr(drain, "_default_fire", lambda r, run_id, **kw: fired.append(run_id) or {})
    assert detached_emit.run(root, RUN, 0, _params(root), emit=_emit_writing_script, poll_s=0.01) == 0
    assert fired == [RUN]


def test_a_run_started_meanwhile_is_not_fired_again(root):
    (record_dir(root, RUN) / RUN_STAGE_FILE).write_text('{"stage": "executing"}', encoding="utf-8")
    fired: list = []
    fire = lambda r, run_id, **kw: fired.append(run_id)  # noqa: E731
    assert detached_emit.run(root, RUN, 0, _params(root), emit=_emit_writing_script, fire=fire, poll_s=0.01) == 0
    assert fired == []


def test_a_failing_fire_leaves_the_emit_successful_and_logs_it(root):
    def boom(*a, **k):
        raise RuntimeError("no engine")

    assert detached_emit.run(root, RUN, 0, _params(root), emit=_emit_writing_script, fire=boom, poll_s=0.01) == 0
    log = (root / "state" / "housekeeping-failures.log").read_text(encoding="utf-8")
    assert RUN in log and "could not start it" in log
