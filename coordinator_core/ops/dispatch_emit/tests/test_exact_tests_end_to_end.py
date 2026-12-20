"""One exact test list through the real ops: emit pins it, stage and restage carry it, the leg runs only it."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import emit as emit_module, exact_tests, op as op_module
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_wave_test_targets import _repo

PLAN_REL = "docs/plans/2026-10-01-wave-targets.md"
CHAIN = [("C1", "pkg/a.py", None), ("C2", "pkg/b.py", "C1"), ("C3", "pkg/c.py", "C2")]
LIST = ["pkg/tests/test_a.py", "pkg/tests/test_b.py::test_two"]
PIN = f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n'
MARK = (
    "from pathlib import Path\n\n\ndef _mark(name):\n"
    "    d = Path(__file__).parent / 'markers'\n    d.mkdir(exist_ok=True)\n    (d / name).write_text('ran')\n\n\n"
)
SOURCES = {
    "test_a.py": MARK + "def test_one():\n    _mark('a')\n",
    "test_b.py": MARK + "def test_two():\n    _mark('b-two')\n\n\ndef test_three():\n    _mark('b-three')\n",
    "test_c.py": MARK + "def test_four():\n    _mark('c')\n",
}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = _repo(tmp_path, CHAIN)
    (root / ".git").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(PIN, encoding="utf-8")
    for name, body in SOURCES.items():
        (root / "pkg" / "tests" / name).write_text(body, encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def _markers(root: Path) -> set[str]:
    d = root / "pkg" / "tests" / "markers"
    return {p.name for p in d.iterdir()} if d.is_dir() else set()


def _clear(root: Path) -> None:
    d = root / "pkg" / "tests" / "markers"
    for p in d.iterdir() if d.is_dir() else ():
        p.unlink()


def _leg(root: Path, run_id: str, targets: list[str], out: Path) -> dict:
    code = tlr.main(["--run-id", run_id, "--out", str(out), "--", *targets])
    data = json.loads(out.read_text(encoding="utf-8"))
    data["_code"] = code
    return data


def _emit(root: Path, **extra: object) -> tuple[dict, str]:
    out = root / "docs" / "plans" / "wave-targets.workflow.mjs"
    reply = op_module._dispatch_emit(
        {"plan_path": str(root / PLAN_REL), "output_path": str(out), "target_root": str(root), **extra}, root
    )
    return reply, emit_module._belt_run_id(str(out), str(root / PLAN_REL))


def test_a_listed_run_executes_only_the_list_at_every_step(repo: Path, tmp_path: Path) -> None:
    reply, run_id = _emit(repo, exact_tests=LIST)
    assert reply.get("path"), reply
    assert exact_tests.read_pin(repo, run_id) == tuple(LIST)

    first = stage(repo, run_id=run_id, plan_rel=PLAN_REL)
    assert first.exact_tests == tuple(LIST)
    assert first.test_targets == tuple(LIST)
    assert "pkg/tests/test_c.py" in first.exact_tests_not_run

    again = stage(repo, run_id=run_id, plan_rel=PLAN_REL)
    assert again.exact_tests == first.exact_tests == tuple(LIST)
    manifest = json.loads((record_dir(repo, run_id) / "manifest.json").read_text(encoding="utf-8"))
    assert tuple(manifest["exact_tests"]) == tuple(LIST) == exact_tests.read_pin(repo, run_id)

    data = _leg(repo, run_id, list(again.test_targets), tmp_path / "ok.json")
    assert data["_code"] == 0 and data["status_after"] == "pass", data
    assert _markers(repo) == {"a", "b-two"}

    _clear(repo)
    drifted = _leg(repo, run_id, [*again.test_targets, "pkg/tests/test_c.py"], tmp_path / "drift.json")
    assert drifted["status"] == "error"
    assert drifted["zero_run_cause"] == exact_tests.DRIFT == "exact-list-drift"
    assert drifted["drift"] == ["pkg/tests/test_c.py"]
    assert _markers(repo) == set()


def test_a_file_entry_does_not_license_a_sibling_node_the_list_did_not_name(repo: Path, tmp_path: Path) -> None:
    _reply, run_id = _emit(repo, exact_tests=LIST)
    data = _leg(repo, run_id, ["pkg/tests/test_b.py"], tmp_path / "o.json")
    assert data["zero_run_cause"] == exact_tests.DRIFT
    assert _markers(repo) == set()


def test_a_run_with_no_list_still_runs_all_three_files(repo: Path, tmp_path: Path) -> None:
    reply, run_id = _emit(repo)
    assert reply.get("path"), reply
    assert exact_tests.read_pin(repo, run_id) is None

    m = stage(repo, run_id=run_id, plan_rel=PLAN_REL)
    assert m.exact_tests == () and m.exact_tests_not_run == ()
    assert {"pkg/tests/test_a.py", "pkg/tests/test_b.py", "pkg/tests/test_c.py"} <= set(m.test_targets)

    data = _leg(repo, run_id, list(m.test_targets), tmp_path / "o.json")
    assert data["_code"] == 0, data
    assert _markers(repo) == {"a", "b-two", "b-three", "c"}


def test_an_xs_run_with_exact_writes_runs_only_the_list_not_the_default_selection(repo: Path, tmp_path: Path) -> None:
    sizing_rel = "state/sizings/2026-10-01-xs-exact.yaml"
    doc = {"intent": "Fix a", "exit_criterion": {"statement": "it works"}, "deliverable_id": "dlv-xs-abc123"}
    (repo / sizing_rel).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    run_id = "xs-exact"
    write_run_scripts(repo, run_id)
    assert exact_tests.validate(repo, LIST) == tuple(LIST)
    exact_tests.write_pin(repo, run_id, LIST)

    first = stage(repo, run_id=run_id, sizing_rel=sizing_rel, writes=["pkg/a.py", "pkg/c.py"])
    assert [r.id for r in first.rows] == ["X1"]
    assert first.exact_tests == first.test_targets == tuple(LIST)
    assert "pkg/tests/test_c.py" in first.exact_tests_not_run

    again = stage(repo, run_id=run_id, sizing_rel=sizing_rel, writes=["pkg/a.py", "pkg/c.py"])
    assert again.exact_tests == tuple(LIST) == exact_tests.read_pin(repo, run_id)

    data = _leg(repo, run_id, list(again.test_targets), tmp_path / "ok.json")
    assert data["_code"] == 0 and data["status_after"] == "pass", data
    assert _markers(repo) == {"a", "b-two"}

    _clear(repo)
    drifted = _leg(repo, run_id, [*again.test_targets, "pkg/tests/test_c.py"], tmp_path / "drift.json")
    assert drifted["zero_run_cause"] == exact_tests.DRIFT
    assert _markers(repo) == set()
