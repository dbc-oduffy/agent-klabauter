"""dispatch.release_halted_path: a halted run's per-path release, with a reason."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

import pytest

from coordinator_core.ipc import get_op_handler
from coordinator_core.ops.dispatch_emit import halted_hold_release, release_halted_path
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_STAMP = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
RUN = f"ask-{_STAMP}-aaaaaa"
COMMITTING = f"ask-{_STAMP}-bbbbbb"
HELD = "src/held.py"
OTHER = "src/other.py"


def _repo(tmp_path, *, status: str = "halted", manifest=None):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, **no_console_creationflags())
    (tmp_path / OTHER).parent.mkdir(parents=True)
    (tmp_path / OTHER).write_text("wip\n", encoding="utf-8")  # dirty: a clean withheld path frees the run
    rdir = record_dir(tmp_path, RUN)
    rdir.mkdir(parents=True)
    marker = {"status": status, "run_artifacts": {"withheld": {HELD: "peer-held", OTHER: "peer-held"}}}
    (rdir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    if manifest is not None:
        (rdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def _call(root, **params):
    return release_halted_path._handler(params, root / ".git")


def _marker(root):
    return json.loads((record_dir(root, RUN) / "halted.json").read_text(encoding="utf-8"))


def test_op_is_registered() -> None:
    assert get_op_handler(release_halted_path.OP_NAME) is not None


def test_release_drops_only_that_path_and_records_the_reason(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    out = _call(root, run_id=RUN, path=HELD, reason="criterion met at HEAD")

    assert out == {"ok": True, "run_id": RUN, "path": HELD, "released": True, "reason": "criterion met at HEAD"}
    marker = _marker(root)
    assert marker["status"] == "halted"
    assert marker["run_artifacts"]["withheld"] == {OTHER: "peer-held"}
    assert marker["released_paths"][HELD]["reason"] == "criterion met at HEAD"
    assert halted_hold_release.held_paths(root, RUN, COMMITTING) == frozenset({OTHER})


def test_a_repeat_release_is_a_no_op_reply(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _call(root, run_id=RUN, path=HELD, reason="r")

    again = _call(root, run_id=RUN, path=HELD, reason="other words")

    assert again["ok"] is True and again["released"] is False and again["reason"] == "r"


def test_a_blank_reason_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    before = _marker(root)

    out = _call(root, run_id=RUN, path=HELD, reason="  ")

    assert out["ok"] is False and "reason" in out["error"]
    assert _marker(root) == before


def test_a_path_the_run_neither_withholds_nor_declares_is_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    before = _marker(root)

    out = _call(root, run_id=RUN, path="src/unrelated.py", reason="r")

    assert out["ok"] is False
    assert _marker(root) == before


def test_a_manifest_declared_path_released_per_path_is_dropped_from_holds(tmp_path: Path) -> None:
    root = _repo(tmp_path, manifest={"rows": [{"id": "C1", "writes": ["docs/declared.md"]}]})

    out = _call(root, run_id=RUN, path="docs/declared.md", reason="dirt is the landing run's")

    assert out["ok"] is True and out["released"] is True
    holds = [("docs/declared.md", RUN), (HELD, RUN)]
    assert halted_hold_release.without_released_paths(root, holds) == [(HELD, RUN)]


def test_a_landed_run_is_an_idempotent_ok_and_writes_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path, status="landed")
    before = _marker(root)

    first = _call(root, run_id=RUN, path=HELD, reason="r")
    again = _call(root, run_id=RUN, path=HELD, reason="r")

    expected = {"ok": True, "run_id": RUN, "path": HELD, "released": False, "reason": "recorded-landed"}
    assert first == expected and again == expected
    assert _marker(root) == before


def test_a_run_with_no_marker_whose_stage_reads_landed_is_ok(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (record_dir(root, RUN) / "halted.json").unlink()
    (record_dir(root, RUN) / "run-stage.json").write_text(json.dumps({"stage": "landed"}), encoding="utf-8")

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is True and out["released"] is False


def test_a_superseded_run_is_ok_released_false_and_its_marker_is_unchanged(tmp_path: Path) -> None:
    root = _repo(tmp_path, status="superseded")
    before = _marker(root)

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out == {
        "ok": True, "run_id": RUN, "path": HELD, "released": False, "reason": release_halted_path.RELEASE_RECORDED_SUPERSEDED,
    }
    assert _marker(root) == before


@pytest.mark.parametrize("status", ["resumed"])
def test_a_run_that_is_neither_halted_nor_landed_is_still_refused(tmp_path: Path, status) -> None:
    root = _repo(tmp_path, status=status)
    before = _marker(root)

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is False and "neither halted nor landed" in out["error"]
    assert f'dropped=["{HELD}"]' in out["error"] and "dispatch.record_halted_run_landed" in out["error"]
    assert _marker(root) == before


def test_a_markerless_run_is_refused_without_the_landing_hint(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (record_dir(root, RUN) / "halted.json").unlink()

    out = _call(root, run_id=RUN, path=HELD, reason="r")

    assert out["ok"] is False and "neither halted nor landed" in out["error"]
    assert "dropped=" not in out["error"] and "record_halted_run_landed" not in out["error"]


def test_a_run_with_no_marker_and_a_staged_stage_is_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (record_dir(root, RUN) / "halted.json").unlink()
    (record_dir(root, RUN) / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")

    assert _call(root, run_id=RUN, path=HELD, reason="r")["ok"] is False
