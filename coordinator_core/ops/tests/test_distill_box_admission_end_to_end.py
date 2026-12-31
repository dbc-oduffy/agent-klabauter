"""A run made by dispatch.emit carries its box into the commit, and distill.scope offers it only when that box is cleared.

Run: python -m pytest coordinator_core/ops/tests/test_distill_box_admission_end_to_end.py -q
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.group_em import box_registry
from coordinator_core.testing import git_setup
from coordinator_core.ops import distill_scope
from coordinator_core.ops.dispatch_emit import run_artifacts, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SIZING = "state/sizings/2026-11-14-slice.yaml"
_OTHER_BOX = "box-0ther000"
_SPARE_BOX = "box-spare000"
_SCOPE_ID = "2026-11-15-10h00"
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


def _end(root: Path, run_id: str) -> None:
    """A halted run ends by its tracked outcome alone; until then distill leaves it to whoever resumes it."""
    assert run_artifacts.write_tracked_outcome(root, run_id, "abandoned")


def _warp_ignore_block() -> str:
    lines = (_REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("# >>> state/warp run artifacts"))
    end = next(i for i, line in enumerate(lines) if line.startswith("# <<< state/warp run artifacts"))
    return "\n".join(lines[start : end + 1]) + "\n"


@pytest.fixture
def emitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """A git repo holding one run made by dispatch.emit, its record committed by a halt and then ended."""
    import yaml

    from coordinator_core.ops import sizing_intake_contract as contract
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    root = tmp_path / "repo"
    (root / "state" / "sizings").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / ".gitignore").write_text(".coordinator-local/\n" + _warp_ignore_block(), encoding="utf-8", newline="\n")
    doc = contract.intake_record(name="slice", turn={"text": "plan it", "turn": 4}, today="2026-11-14")
    (root / _SIZING).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")

    monkeypatch.chdir(root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setattr(
        ask_compose,
        "_read_plan_blitz",
        lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n",
    )
    reply = _dispatch_emit({"ask": True, "sizing_path": _SIZING, "target_root": str(root)})
    assert "error" not in reply, reply
    run_id = reply["run_id"]

    out = terminal_commit._handler(
        {
            "script_path": reply["path"],
            "run_id": run_id,
            HALTED_RECORD_PARAM: {"halted": "refusal", "reason": "end of the test run"},
        },
        repo_root=root / ".git",
    )
    assert out.get("committed") is True, out

    run_dir = root / RECORD_DIR_ROOT / run_id
    (run_dir / "run-outcome.json").write_text("{}\n", encoding="utf-8")
    (run_dir / "own-edits.jsonl").write_text("{}\n", encoding="utf-8")
    _end(root, run_id)
    return root, run_id


def _add_run(root: Path, name: str, *, box: str | None = None, journal: bool = False, halt_box: str | None = None) -> str:
    run_dir = root / RECORD_DIR_ROOT / name
    run_dir.mkdir(parents=True)
    record = {} if box is None else {"box_id": box}
    (run_dir / "run.json").write_text(json.dumps(record) + "\n", encoding="utf-8")
    (run_dir / "run-outcome.json").write_text("{}\n", encoding="utf-8")
    if journal:
        (run_dir / "own-edits.jsonl").write_text("{}\n", encoding="utf-8")
    if halt_box is not None:
        (run_dir / "halted.json").write_text(json.dumps({"writer_box": halt_box}) + "\n", encoding="utf-8")
        _end(root, name)
    return name


def _use_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleared_toml: str | None) -> None:
    """Point the machine registry at the test's own file; ``cleared_toml`` is the key's TOML value."""
    registry = tmp_path / "machine-registry"
    registry.mkdir(exist_ok=True)
    body = "" if cleared_toml is None else f'"distill.cleared_boxes" = {cleared_toml}\n'
    (registry / "registry.local.toml").write_text(body, encoding="utf-8", newline="\n")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.delenv("MACHINE_LOCAL_DISTILL_CLEARED_BOXES", raising=False)


def _scope(root: Path) -> tuple[set[str], dict[str, str]]:
    """(run names distill.scope offers, run name -> reason for each run its left-out file lists)."""
    reply = distill_scope._handler({"run_id": _SCOPE_ID}, repo_root=root / ".git")
    block = reply["warp_runs_left_out"]
    rows = json.loads((root / block["path"]).read_text(encoding="utf-8"))["runs"]
    left_out = {row["run"]: row["reason"] for row in rows}
    assert block["total"] == len(rows) == len(left_out)
    assert block["by_reason"] == {
        reason: list(left_out.values()).count(reason) for reason in ("box-not-cleared", "no-box-no-local-journal")
    }

    manifest = json.loads((root / reply["input_json_path"]).read_text(encoding="utf-8"))
    listed = list(manifest["cohorts"].get(distill_scope.WARP_RUNS_COHORT, []))
    listed += [row["path"] for row in manifest["deferred"] if row["cohort"] == distill_scope.WARP_RUNS_COHORT]
    offered = {Path(path).parent.name for path in listed}
    assert not offered & set(left_out)
    return offered, left_out


def test_the_committed_record_names_this_box(emitted) -> None:
    root, run_id = emitted

    record = json.loads(_git(root, "show", f"HEAD:{RECORD_DIR_ROOT}/{run_id}/run.json"))

    assert record.get("box_id") == box_registry.ensure_identity()


def test_with_no_cleared_list_this_boxs_own_run_is_left_out(emitted, tmp_path, monkeypatch) -> None:
    root, run_id = emitted
    _use_registry(tmp_path, monkeypatch, None)

    offered, left_out = _scope(root)

    assert offered == set()
    assert left_out == {run_id: "box-not-cleared"}


def test_a_halted_run_nobody_ended_is_neither_offered_nor_listed(emitted, tmp_path, monkeypatch) -> None:
    root, run_id = emitted
    (root / run_artifacts.outcome_locate(root, run_id)).unlink()
    _use_registry(tmp_path, monkeypatch, f'"{box_registry.ensure_identity()}"')

    assert _scope(root) == (set(), {})


@pytest.mark.parametrize("form", ["list", "string"])
def test_only_cleared_or_locally_proven_runs_are_offered(emitted, tmp_path, monkeypatch, form) -> None:
    root, run_id = emitted
    this_box = box_registry.ensure_identity()
    cleared = f'["{_SPARE_BOX}", "{this_box}"]' if form == "list" else f'"{_SPARE_BOX}, {this_box}"'
    _use_registry(tmp_path, monkeypatch, cleared)
    other = _add_run(root, "ask-20261114T000001-bbbbbb", box=_OTHER_BOX, journal=True)
    journalled = _add_run(root, "ask-20261114T000002-cccccc", journal=True)
    unproven = _add_run(root, "ask-20261114T000003-dddddd")
    halted_elsewhere = _add_run(root, "ask-20261114T000004-eeeeee", journal=True, halt_box=_OTHER_BOX)

    offered, left_out = _scope(root)

    assert offered == {run_id, journalled}
    assert left_out == {
        other: "box-not-cleared",
        unproven: "no-box-no-local-journal",
        halted_elsewhere: "box-not-cleared",
    }
    assert offered | set(left_out) == {run_id, other, journalled, unproven, halted_elsewhere}
