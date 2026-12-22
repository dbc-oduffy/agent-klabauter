"""`dispatch.execute_selected_rows`: the source, test, drain, land and seal steps over a real selected-rows stage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import execute_selected_rows_op as op
from coordinator_core.ops.dispatch_emit import failed_fire_halt, run_token, staged_stall
from coordinator_core.ops.dispatch_emit import source_only_contract as soc
from coordinator_core.ops.dispatch_emit import stage_selected_rows_op as stage_op
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire.receipt import verify_fire_receipt

PLAN_REL = "docs/plans/2026-12-22-source-only.md"
SIZING_REL = "state/sizings/2026-12-22-source-only.yaml"
EXACT = "tests/test_exact.py"
DECLARED = [EXACT] + [f"tests/test_wide{i}.py" for i in range(5)]

SIZING = """schema: sizing-object
name: source-only
estimate:
  tshirt: M
route: plan
requirement_register:
  rows:
  - id: R1
    source_text: first
    anchor: relayed
    surface: internal
    status: open
    claimed_by: []
"""

PLAN = f"""---
title: fixture
status: approved
sizing_object: {SIZING_REL}
register_claims:
  sizing: {SIZING_REL}
  rows: [R1]
---
# Fixture

## Tasks

```yaml plan-tasks
- id: C0
  title: selected row
  change_kind: code-edit
  surface: pkg/c0.py
  writes:
    - pkg/c0.py
    - pkg/new.py
  register_rows: [R1]
- id: C1
  title: unselected row
  change_kind: code-edit
  surface: pkg/c1.py
  writes:
    - pkg/c1.py
    - tests/test_c1.py
  register_rows: [R1]
```
"""


@pytest.fixture(autouse=True)
def _no_fires(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: [])


def _fires(monkeypatch: pytest.MonkeyPatch, state: str, script: str) -> None:
    records = [(Path("fire.json"), {"state": state, "script_path": script, "run_id": "r1"})]
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: records)


def _write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8", newline="\n")


def _sha(root: Path, name: str) -> str:
    return hashlib.sha256((record_dir(root, "r1") / name).read_bytes()).hexdigest()


def _repo(tmp_path: Path, exact: bool = False) -> tuple[Path, dict]:
    root = tmp_path.resolve()
    (root / ".git" / "objects").mkdir(parents=True)
    _write(root, ".git/HEAD", "ref: refs/heads/main\n")
    _write(root, ".git/refs/heads/main", "a" * 40 + "\n")
    for rel, text in ((PLAN_REL, PLAN), (SIZING_REL, SIZING), ("pkg/c0.py", "one\ntwo\n")):
        _write(root, rel, text)
    params = {"run_id": "r1", "plan_path": PLAN_REL, "rows": ["C0"]}
    if exact:
        for rel in DECLARED:
            _write(root, rel, "")
        params["exact_tests"] = [EXACT]
    reply = stage_op.stage_selected(root, params)
    assert reply.get("ok") is True, reply
    if exact:
        _widen_declared(root)
    shas = {
        "run_id": "r1", "session_id": "sess-1",
        "receipt_sha256": _sha(root, "stage-receipt.json"), "manifest_sha256": _sha(root, "manifest.json"),
    }
    return root, shas


def _widen_declared(root: Path) -> None:
    """Give the manifest six declared test modules and re-vouch it in the receipt."""
    record = record_dir(root, "r1")
    manifest = json.loads((record / "manifest.json").read_text(encoding="utf-8"))
    manifest["declared_test_targets"] = manifest["test_targets"] = DECLARED
    raw = (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8")
    (record / "manifest.json").write_bytes(raw)
    receipt = json.loads((record / "stage-receipt.json").read_text(encoding="ascii"))
    receipt["manifest_handle"].update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
    (record / "stage-receipt.json").write_text(json.dumps(receipt, sort_keys=True) + "\n", encoding="ascii")


def _run(root: Path, shas: dict, step: str = "source", **extra) -> dict:
    return op.execute_selected_rows(root, {**shas, "step": step, **extra})


def _ok(reply: dict) -> dict:
    assert reply.get("ok") is True, reply
    return reply


def _nothing_written(root: Path) -> None:
    assert not list((root / "scratch" / "warp").glob("r1.source-only*"))
    assert not (record_dir(root, "r1") / soc.RECORD_NAME).exists()
    assert run_token._read_rec(root, "r1") is None


def _outcomes(status: str = "done") -> list[dict]:
    return [{"id": "C0", "status": status, "paths": ["pkg/c0.py"], "detail": ""}]


def _leg(monkeypatch: pytest.MonkeyPatch, status: str = "pass") -> list:
    """Capture the test leg spawn and write its result file at once."""
    calls: list = []

    def _spawn(repo_root, script, args):
        calls.append(args)
        out = Path(args[args.index("--out") + 1])
        failed = 0 if status == "pass" else 1
        out.write_text(json.dumps({"status": status, "tests_run": 1, "tests_failed": failed}), encoding="utf-8")
        return True

    monkeypatch.setattr(op, "spawn_detached", _spawn)
    return calls


def _drained(root: Path, shas: dict, monkeypatch: pytest.MonkeyPatch, *, status: str = "pass") -> dict:
    """Source, edit, (test), drain; returns the source reply."""
    source = _ok(_run(root, shas))
    _write(root, "pkg/c0.py", "one\ntwo\nthree\n")
    if source["exact_tests"]:
        _leg(monkeypatch, status)
        _ok(_run(root, shas, "test"))
        assert _ok(_run(root, shas, "test"))["done"] is True
    assert _ok(_run(root, shas, "drain", rows=_outcomes()))["drained"] is True
    return source


def test_missing_shas_are_refused_with_the_current_values(tmp_path: Path) -> None:
    root, shas = _repo(tmp_path)
    reply = op.execute_selected_rows(root, {"run_id": "r1"})
    assert reply["ok"] is False
    assert shas["receipt_sha256"] in reply["refusal"] and shas["manifest_sha256"] in reply["refusal"]
    _nothing_written(root)


@pytest.mark.parametrize("name", ["stage-receipt.json", "manifest.json"])
def test_one_changed_byte_is_refused_and_writes_nothing(tmp_path: Path, name: str) -> None:
    root, shas = _repo(tmp_path)
    path = record_dir(root, "r1") / name
    path.write_bytes(path.read_bytes() + b" ")
    reply = _run(root, shas)
    assert reply["ok"] is False and name in reply["refusal"]
    _nothing_written(root)


def test_a_staged_file_changed_after_the_stage_is_refused(tmp_path: Path) -> None:
    root, shas = _repo(tmp_path)
    _write(root, "pkg/c0.py", "changed\n")
    reply = _run(root, shas)
    assert reply["ok"] is False and "pkg/c0.py" in reply["refusal"]
    _nothing_written(root)


def test_source_writes_a_matching_script_and_record(tmp_path: Path) -> None:
    root, shas = _repo(tmp_path)
    reply = _ok(_run(root, shas))
    script = Path(reply["script_path"])
    assert verify_fire_receipt(script)["verdict"] == "MATCH"
    assert reply["next_action"]["params"]["expected"] == hashlib.sha256(script.read_bytes()).hexdigest()
    assert reply["fire_args"]["runToken"] not in script.read_text(encoding="utf-8")
    assert reply["tests_status"] == "owed"
    assert [r["id"] for r in reply["owed_to_em"]["rows"]] == ["C1"]
    assert soc.read_record(root, "r1").state == soc.RECORD_VALID
    again = _ok(_run(root, shas))
    assert again["next_action"]["params"]["expected"] == reply["next_action"]["params"]["expected"]


def test_a_live_fire_refuses_source_but_not_verify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, shas = _repo(tmp_path)
    reply = _ok(_run(root, shas))
    _fires(monkeypatch, "running", reply["script_path"])
    assert "live" in _run(root, shas)["refusal"]
    _ok(_run(root, shas, "verify"))


def test_the_test_step_argv_names_only_the_exact_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, shas = _repo(tmp_path, exact=True)
    source = _ok(_run(root, shas))
    script = Path(source["script_path"]).read_text(encoding="utf-8")
    assert source["rows"] == ["C0"] and source["exact_tests"] == [EXACT]
    assert script.count("] = _runRow(") == 1 and script.count("_step('test')") == 1
    assert "_step('drain'" in script
    assert "dispatch.terminal_commit" not in script and "phase('Review" not in script
    calls = _leg(monkeypatch)
    assert _ok(_run(root, shas, "test"))["done"] is False
    assert _ok(_run(root, shas, "test"))["done"] is True
    assert len(calls) == 1
    argv = calls[0]
    assert argv[argv.index("--") + 1:] == [EXACT]
    assert argv[argv.index("--run-id") + 1] == "r1"
    assert "--touched" not in argv and "--base-sha" not in argv


def test_the_test_step_is_refused_without_a_pin(tmp_path: Path) -> None:
    root, shas = _repo(tmp_path)
    _ok(_run(root, shas))
    assert _run(root, shas, "test")["ok"] is False


def test_drain_refuses_a_row_that_changed_nothing(tmp_path: Path) -> None:
    root, shas = _repo(tmp_path)
    _ok(_run(root, shas))
    reply = _run(root, shas, "drain", rows=_outcomes())
    assert reply["drained"] is False and "changed none" in reply["reason"]
    assert soc.read_result(root, "r1") is None


def test_drain_refuses_an_unfinished_row(tmp_path: Path) -> None:
    root, shas = _repo(tmp_path)
    _ok(_run(root, shas))
    _write(root, "pkg/c0.py", "one\ntwo\nthree\n")
    assert _run(root, shas, "drain", rows=_outcomes("blocked"))["drained"] is False


def test_drain_records_work_entry_bytes_and_keeps_the_run_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, shas = _repo(tmp_path)
    manifest = json.loads((record_dir(root, "r1") / "manifest.json").read_text(encoding="utf-8"))
    _drained(root, shas, monkeypatch)
    assert soc.entry_and_post(root, "r1", "pkg/c0.py") == (b"one\ntwo\n", b"one\ntwo\nthree\n")
    assert soc.read_result(root, "r1")["run_base_sha"] == manifest.get("run_base_sha", "a" * 40)


def test_land_refuses_with_no_result(tmp_path: Path) -> None:
    root, shas = _repo(tmp_path)
    _ok(_run(root, shas))
    reply = _run(root, shas, "land")
    assert reply["ok"] is False and soc.RESULT_NAME in reply["refusal"]


def test_land_refuses_a_failed_exact_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, shas = _repo(tmp_path, exact=True)
    _drained(root, shas, monkeypatch, status="fail")
    reply = _run(root, shas, "land")
    assert reply["ok"] is False and "did not pass" in reply["refusal"]


def test_land_passes_after_the_source_fire_exited_and_seal_records_a_review_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, shas = _repo(tmp_path, exact=True)
    source = _drained(root, shas, monkeypatch)
    _fires(monkeypatch, "exited", source["script_path"])
    assert _run(root, shas, "seal")["ok"] is False
    land = _ok(_run(root, shas, "land"))
    script = Path(land["script_path"])
    assert script.name == "r1.source-only-land.workflow.mjs"
    assert verify_fire_receipt(script)["verdict"] == "MATCH"
    assert soc.read_record(root, "r1").record["source_script_path"] == source["script_path"]
    _ok(_run(root, shas, "verify"))
    _write(root, "pkg/c0.py", "one\ntwo\nthree reviewed\n")
    seal = _ok(_run(root, shas, "seal"))
    assert seal["measured"]["before_review_edits"] is True
    assert _run(root, shas, "seal") == seal
    assert soc.entry_and_post(root, "r1", "pkg/c0.py")[1] == b"one\ntwo\nthree reviewed\n"


def test_an_unlanded_drained_source_fire_owes_no_halt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, shas = _repo(tmp_path)
    source = _ok(_run(root, shas))
    fire = {"script_path": source["script_path"], "run_id": "r1"}
    assert failed_fire_halt._skip_reason(root, "r1", fire, check_live=False) is None
    _write(root, "pkg/c0.py", "one\ntwo\nthree\n")
    _ok(_run(root, shas, "drain", rows=_outcomes()))
    assert failed_fire_halt._skip_reason(root, "r1", fire, check_live=False) == "source-only drained, landing owed"
    land = _ok(_run(root, shas, "land"))
    land_fire = {"script_path": land["script_path"], "run_id": "r1"}
    assert failed_fire_halt._skip_reason(root, "r1", land_fire, check_live=False) is None
