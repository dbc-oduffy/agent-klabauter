"""An XS run staged by sizing_path plus writes obeys one exact test list; with no list it keeps the default selection."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import ask_compose, ask_stage, exact_tests, op as op_module, reply_sidecar
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_xs_minimal_script import _compose

SIZING_REL = "state/sizings/2026-12-19-xs-exact.yaml"
SRC = "pkg/a.py"
DEFAULT_TEST = "pkg/tests/test_a.py"
LISTED = "pkg/tests/test_b.py"
OMITTED_WRITE = "pkg/tests/test_c.py"
LIST = [LISTED]
PIN = f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n'
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
MARK = (
    "from pathlib import Path\n\n\ndef _mark(name):\n"
    "    d = Path(__file__).parent / 'markers'\n    d.mkdir(exist_ok=True)\n    (d / name).write_text('ran')\n\n\n"
)
TESTS = {
    "test_a.py": MARK + "from pkg import a\n\n\ndef test_a():\n    _mark('a')\n",
    "test_b.py": MARK + "def test_b():\n    _mark('b')\n",
    "test_c.py": MARK + "def test_c():\n    _mark('c')\n",
}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for d in (".git", "state/sizings", "pkg/tests"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "coordinator.local.md").write_text(PIN, encoding="utf-8")
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / SRC).write_text("VALUE = 1\n", encoding="utf-8")
    for name, body in TESTS.items():
        (tmp_path / "pkg" / "tests" / name).write_text(body, encoding="utf-8")
    doc = {
        "schema": "sizing-object", "name": "xs exact", "intent": "Fix a",
        "estimate": {"tshirt": "XS", "provisional": True}, "route": "dispatch", "detents": [],
        "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-xs-exact-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "it works", "accepted": {"pm_quote": "yes", "on": "2026-12-19", "mode": "pm"}},
        "pm_verbatims": [{"turn": 1, "text": "fix a"}],
    }
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    return tmp_path


def _markers(root: Path) -> set[str]:
    d = root / "pkg" / "tests" / "markers"
    return {p.name for p in d.iterdir()} if d.is_dir() else set()


def _clear(root: Path) -> None:
    d = root / "pkg" / "tests" / "markers"
    for p in d.iterdir() if d.is_dir() else ():
        p.unlink()


def _leg(run_id: str, targets: list[str], out: Path) -> dict:
    code = tlr.main(["--run-id", run_id, "--out", str(out), "--", *targets])
    data = json.loads(out.read_text(encoding="utf-8"))
    data["_code"] = code
    return data


def _emit(root: Path, **extra: object) -> str:
    reply = op_module._dispatch_emit({"ask": True, "sizing_path": SIZING_REL, **extra}, repo_root=root)
    assert reply.get("run_id"), reply
    return reply["run_id"]


def _stage(root: Path, run_id: str, writes: list[str]) -> dict:
    write_run_scripts(root, run_id)
    reply = ask_stage._handler({"run_id": run_id, "sizing_path": SIZING_REL, "writes": writes}, repo_root=root)
    assert "error" not in reply, reply
    return reply_sidecar.read_reply(root, reply["manifest_handle"])


def test_emit_by_sizing_path_pins_the_list_under_the_minted_run_id(repo: Path) -> None:
    run_id = _emit(repo, exact_tests=LIST, writes=[SRC])
    assert exact_tests.read_pin(repo, run_id) == tuple(LIST)
    assert list((repo / RUN_DIR_ROOT).glob("*.workflow.mjs"))


def test_a_listed_xs_run_stages_the_list_not_the_default_and_the_leg_runs_only_it(repo: Path, tmp_path: Path) -> None:
    run_id = _emit(repo, exact_tests=LIST, writes=[SRC])
    writes = [SRC]
    manifest = _stage(repo, run_id, writes)
    assert [r["id"] for r in manifest["rows"]] == ["X1"]
    assert manifest["rows"][0]["writes"] == [*writes, DEFAULT_TEST]
    assert manifest["exact_tests"] == manifest["test_targets"] == LIST
    assert DEFAULT_TEST in manifest["exact_tests_not_run"]
    assert not manifest.get("no_test_target")

    again = _stage(repo, run_id, writes)
    assert again["exact_tests"] == again["test_targets"] == LIST
    assert tuple(again["exact_tests"]) == exact_tests.read_pin(repo, run_id)
    assert again["rows"][0]["writes"] == [*writes, DEFAULT_TEST]

    ok = _leg(run_id, list(again["test_targets"]), tmp_path / "ok.json")
    assert ok["_code"] == 0 and ok["status_after"] == "pass", ok
    assert _markers(repo) == {"b"}

    _clear(repo)
    drifted = _leg(run_id, [*again["test_targets"], DEFAULT_TEST], tmp_path / "drift.json")
    assert drifted["status"] == "error"
    assert drifted["zero_run_cause"] == exact_tests.DRIFT == "exact-list-drift"
    assert drifted["drift"] == [DEFAULT_TEST]
    assert _markers(repo) == set()


def test_a_test_file_in_the_writes_the_list_omits_is_not_run_and_the_writes_stay_as_given(repo: Path, tmp_path: Path) -> None:
    writes = [SRC, OMITTED_WRITE]
    run_id = _emit(repo, exact_tests=LIST, writes=writes)
    manifest = _stage(repo, run_id, writes)
    assert manifest["rows"][0]["writes"] == writes
    assert manifest["test_targets"] == LIST
    assert OMITTED_WRITE in manifest["exact_tests_not_run"]
    assert OMITTED_WRITE not in manifest["test_targets"]

    data = _leg(run_id, list(manifest["test_targets"]), tmp_path / "o.json")
    assert data["_code"] == 0, data
    assert _markers(repo) == {"b"}


def test_the_same_xs_run_with_no_list_still_gets_the_default_selection(repo: Path, tmp_path: Path) -> None:
    run_id = _emit(repo, writes=[SRC])
    assert exact_tests.read_pin(repo, run_id) is None
    manifest = _stage(repo, run_id, [SRC])
    assert not manifest.get("exact_tests") and not manifest.get("exact_tests_not_run")
    assert DEFAULT_TEST in manifest["test_targets"]
    assert LISTED not in manifest["test_targets"]

    data = _leg(run_id, list(manifest["test_targets"]), tmp_path / "o.json")
    assert data["_code"] == 0, data
    assert _markers(repo) == {"a"}


def test_the_xs_minimal_script_carries_the_exact_list_drift_halt(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "exact_tests_drift" in _compose(monkeypatch, "xs")
