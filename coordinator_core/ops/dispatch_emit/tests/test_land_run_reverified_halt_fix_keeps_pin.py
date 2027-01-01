"""dispatch.land_run keeps the verdict pin for a halt-fix executor's edit that a clean re-verify
judged, with the re-verify record only under ``scratch/warp/<run>``, on a first land and on a
resumed one; a later edit, a red re-verify and an absent record still refuse."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, RUN_STAGE_FILE
from coordinator_core.ops.dispatch_emit.terminal_commit_review import reverified_agent_events
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo  # noqa: F401
from coordinator_core.session import core as session_core
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import session_dir_for

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SIDECAR = "reviewer-sidecar.md"
_PASS = {"status_after": "pass", "reverify_error": None, "failing": []}
_RED = {"status_after": "fail", "failing": ["t.py::x"], "pre_existing": [], "foreign": []}


def _set_mtime(path: Path, at: float) -> None:
    os.utime(path, (at, at))


def _halted_run(root: Path, *, resumed: bool, record: bool = True) -> float:
    """A run that first started 1000s ago: the session authored ``src/a.py``, review pinned it, a
    halt-fix executor rewrote it with no touch record, and the re-verify record was written after.
    ``resumed`` rewrites ``submission.json`` later than all of that. Returns the re-verify finish."""
    now = time.time()
    started, edited, finished = now - 1000, now - 800, now - 600
    journaled_write(root, prod.RUN, "src/a.py", "a = 1\n")
    touch_record.append_event(
        touch_record.sink_path(session_dir_for(root / ".git", prod.SELF)), session_id=prod.SELF, agent_id=None,
        verb="T", path="src/a.py", content_hash=touch_record.compute_content_hash(root / "src/a.py"), kind="w",
        timestamp=started + 50,
    )
    prod._declare(root, "src/a.py")
    prod._record_dir(root)
    stamp = datetime.fromtimestamp(started, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    prod._write(root, f"{RECORD_DIR_ROOT}/{prod.RUN}/{RUN_STAGE_FILE}", json.dumps({"started_at": stamp}))
    prod._write(
        root,
        f"{RUN_DIR_ROOT}/{prod.RUN}/submission.json",
        json.dumps({"submitted_at": now - 100 if resumed else started}),
    )
    (root / _SIDECAR).write_text(
        f"---\nverdict: PASS\njudged_sha256:\n  src/a.py: '{touch_record.compute_content_hash(root / 'src/a.py')}'\n---\n",
        encoding="utf-8", newline="\n",
    )
    ledger = Path(session_core.sessions_dir(str(root))) / prod.SELF / "dispatched-agents.txt"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(f"fixer\thost\tcoordinator:executor\t{started + 10}\n", encoding="utf-8", newline="\n")
    journaled_write(root, prod.RUN, "src/a.py", "a = 2\n")
    _set_mtime(root / "src/a.py", edited)
    if record:
        rel = f"{RUN_DIR_ROOT}/{prod.RUN}/halt-reverify-tests.json"
        prod._write(root, rel, json.dumps({"status_after": "pass"}))
        _set_mtime(root / rel, finished)
    return finished


def _land(root: Path, reverify: dict = _PASS) -> dict:
    return prod._land(
        root, inline_review={**prod.REVIEWED, "wave_sidecar_paths": [_SIDECAR], "reverify": dict(reverify)}
    )


def _assert_stale(out: dict) -> None:
    assert out["committed"] is False and out["refused"] == land_run.VERDICT_PIN_STALE, out
    assert out["paths"] == ["src/a.py"]


@pytest.mark.parametrize("resumed", [False, True])
def test_the_reverified_halt_fix_edit_lands(repo, resumed: bool) -> None:  # noqa: F811
    _halted_run(repo, resumed=resumed)

    out = _land(repo)

    assert out["committed"] is True and not out.get("refused"), out


@pytest.mark.parametrize("resumed", [False, True])
def test_an_edit_after_the_reverify_finished_refuses(repo, resumed: bool) -> None:  # noqa: F811
    finished = _halted_run(repo, resumed=resumed)
    journaled_write(repo, prod.RUN, "src/a.py", "a = 3\n")
    _set_mtime(repo / "src/a.py", finished + 30)

    _assert_stale(_land(repo))


@pytest.mark.parametrize("resumed", [False, True])
def test_a_red_reverify_refuses(repo, resumed: bool) -> None:  # noqa: F811
    _halted_run(repo, resumed=resumed)

    _assert_stale(_land(repo, _RED))


def test_an_absent_reverify_record_refuses(repo) -> None:  # noqa: F811
    _halted_run(repo, resumed=False, record=False)

    _assert_stale(_land(repo))


def test_reverified_agent_events_carry_only_writes_the_reverify_judged(repo) -> None:  # noqa: F811
    finished = _halted_run(repo, resumed=False)

    def events(reverify: dict) -> dict:
        inline_review = {**prod.REVIEWED, "wave_sidecar_paths": [_SIDECAR], "reverify": dict(reverify)}
        return reverified_agent_events(repo, prod.SELF, prod.RUN, inline_review, ["src/a.py"])

    assert list(events(_PASS)) == ["src/a.py"]
    assert events(_RED) == {}
    _set_mtime(repo / "src/a.py", finished + 30)
    assert events(_PASS) == {}


def test_an_edit_before_the_runs_first_start_refuses_on_a_resume(repo) -> None:  # noqa: F811
    _halted_run(repo, resumed=True)
    _set_mtime(repo / "src/a.py", time.time() - 2000)

    _assert_stale(_land(repo))
