"""dispatch.terminal_commit landing a source-only run: owed tests, the run's own images, no test start."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.dispatch_emit import execute_selected_rows_op as op
from coordinator_core.ops.dispatch_emit import peer_hunk_gate
from coordinator_core.ops.dispatch_emit import source_only_contract as soc
from coordinator_core.ops.dispatch_emit import stage_selected_rows_op as stage_op
from coordinator_core.ops.dispatch_emit import staged_stall, terminal_commit, tripwire_rerun
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.terminal_commit_refusals import (
    REFUSED_SOURCE_ONLY,
    REFUSED_TESTS_NOT_RUN,
    _landing_integrity_gate,
    _tests_not_run_refusal,
    load_source_only,
)
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_landing_integrity import (  # noqa: F401
    _git,
    _review_verdict_present,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PLAN_REL = "docs/plans/2026-12-22-source-only.md"
SIZING_REL = "state/sizings/2026-12-22-source-only.yaml"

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
    - tests/test_c0.py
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
def _no_fires(monkeypatch):
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: [])


@pytest.fixture
def no_test_starts(monkeypatch):
    """Records every detached start and tripwire launch made while a test runs."""
    started: list = []
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: started.append(a) or True)
    monkeypatch.setattr(tripwire_rerun, "launch", lambda *a, **k: started.append(a))
    return started


def _write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8", newline="\n")


def _commit(root: Path, message: str) -> str:
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", message], root)
    return _git(["rev-parse", "HEAD"], root)


def _sha(root: Path, name: str) -> str:
    return hashlib.sha256((record_dir(root, "r1") / name).read_bytes()).hexdigest()


def _repin_run_base(root: Path, base: str) -> None:
    record = record_dir(root, "r1")
    manifest = json.loads((record / "manifest.json").read_text(encoding="utf-8"))
    manifest["run_base_sha"] = base
    raw = (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8")
    (record / "manifest.json").write_bytes(raw)
    receipt = json.loads((record / "stage-receipt.json").read_text(encoding="ascii"))
    receipt["manifest_handle"].update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
    (record / "stage-receipt.json").write_text(json.dumps(receipt, sort_keys=True) + "\n", encoding="ascii")


def _landable(root: Path, *, earlier: str = "", uncommitted: str = "", edit=None) -> tuple[dict, dict]:
    """Stage C0, edit, drain, compose the land script and seal. Returns (params, seal reply)."""
    for rel, text in (
        (".gitignore", "scratch/\n"), (PLAN_REL, PLAN), (SIZING_REL, SIZING), ("pkg/c0.py", "one = 1\ntwo = 2\n"),
    ):
        _write(root, rel, text)
    base = _commit(root, "fixture")
    if earlier:
        _write(root, "pkg/c0.py", "one = 1\ntwo = 2\n" + earlier)
        _commit(root, "earlier work")
    if uncommitted:
        _write(root, "pkg/c0.py", "one = 1\ntwo = 2\n" + uncommitted)
    reply = stage_op.stage_selected(root, {"run_id": "r1", "plan_path": PLAN_REL, "rows": ["C0"]})
    assert reply.get("ok") is True, reply
    _write(root, "state/warp/r1/run.json", json.dumps({"sizing_rel": SIZING_REL}))
    if earlier:
        _repin_run_base(root, base)
    shas = {
        "run_id": "r1", "session_id": "sess-1",
        "receipt_sha256": _sha(root, "stage-receipt.json"), "manifest_sha256": _sha(root, "manifest.json"),
    }

    def _step(step: str, **extra) -> dict:
        out = op.execute_selected_rows(root, {**shas, "step": step, **extra})
        assert out.get("ok") is True, out
        return out

    _step("source")
    before = (root / "pkg/c0.py").read_text(encoding="utf-8")
    _write(root, "pkg/c0.py", edit(before) if edit else before + "three = 3\n")
    _write(root, "tests/test_c0.py", "def test_c0():\n    assert True\n")
    paths = ["pkg/c0.py", "tests/test_c0.py"]
    _step("drain", rows=[{"id": "C0", "status": "done", "paths": paths, "detail": ""}])
    land = _step("land")
    seal = _step("seal")
    owed = soc.read_record(root, "r1").record["owed"]
    params = {
        "script_path": Path(land["script_path"]).relative_to(root).as_posix(),
        "run_id": "r1", "run_token": land["fire_args"]["runToken"], "incomplete_chunks": [],
        "inline_review": {
            "integration_stem": "rev-stem", "slices": 1, "fixes": 0,
            "tests": {
                "status": "owed", "owed_to": "em", "rows": owed["rows"], "tests": owed["tests"],
                "measured": seal["measured"],
            },
        },
    }
    return params, seal


def _fire(root: Path, params: dict) -> dict:
    return terminal_commit._handler(params, repo_root=root / ".git")


def _head_text(root: Path, rel: str) -> str:
    return _git(["show", f"HEAD:{rel}"], root) + "\n"


def _assert_row_not_committed(root: Path) -> None:
    assert _head_text(root, "pkg/c0.py") == "one = 1\ntwo = 2\n"
    assert not _git(["ls-files", "tests/test_c0.py"], root)


def test_a_py_write_with_a_declared_test_lands_as_owed_and_starts_nothing(repo, no_test_starts):
    root = repo.resolve()
    params, _seal = _landable(root)

    out = _fire(root, params)

    assert out.get("committed") is True, out
    assert [r["id"] for r in out["owed_to_em"]["rows"]] == ["C1"]
    assert "tests/test_c1.py" in [t["target"] for t in out["owed_to_em"]["tests"]]
    assert "owed to the EM: rows C1" in out["landed"]
    assert _head_text(root, "pkg/c0.py") == "one = 1\ntwo = 2\nthree = 3\n"
    assert "verified by: no test ids recorded" in out["landed"]
    assert "Requirement-Open: R1" in _git(["log", "-10", "--format=%B"], root)
    scripts = [Path(a[1]).name if len(a) > 1 else str(a) for a in no_test_starts]
    assert not [s for s in scripts if s != "close_background.py"], no_test_starts


@pytest.mark.parametrize("change", [
    lambda t: t.update(status="pass"),
    lambda t: t.update(tests_run=3),
    lambda t: t.update(tests=t["tests"][:-1]),
    lambda t: t.update(owed_to="nobody"),
])
def test_a_claim_other_than_the_recorded_owed_list_is_refused(repo, change):
    root = repo.resolve()
    params, _seal = _landable(root)
    change(params["inline_review"]["tests"])

    out = _fire(root, params)

    assert out.get("refused") == REFUSED_TESTS_NOT_RUN, out
    _assert_row_not_committed(root)


def test_a_met_ledger_item_is_refused(repo):
    root = repo.resolve()
    params, _seal = _landable(root)
    params["ledger_verdict"] = {"items": [{"id": "R1", "status": "met", "evidence": "x"}]}

    out = _fire(root, params)

    assert out["committed"] is False and "closes no requirement" in out["error"], out


@pytest.mark.parametrize("victim", ["manifest.json", "stage-receipt.json", soc.RECORD_NAME])
def test_a_changed_binding_refuses_before_any_write(repo, victim):
    root = repo.resolve()
    params, _seal = _landable(root)
    path = record_dir(root, "r1") / victim
    path.write_bytes(path.read_bytes() + (b"{" if victim == soc.RECORD_NAME else b" "))

    out = _fire(root, params)

    assert out.get("refused") == REFUSED_SOURCE_ONLY, out
    _assert_row_not_committed(root)


def test_a_path_outside_the_fence_is_refused(repo):
    root = repo.resolve()
    params, _seal = _landable(root)
    refusal, source = load_source_only(root, "r1", root / params["script_path"])
    assert refusal is None
    _write(root, "pkg/c1.py", "x = 1\n")

    out = _landing_integrity_gate(root, ["pkg/c1.py"], [], None, {}, "r1", PLAN_REL, source=source)

    assert out["targeted_tests_check"] == "owed"
    assert "outside-selected-rows" in [f["reason"] for f in out["integrity"]]


@pytest.mark.parametrize("edit, landed", [
    (lambda text: text + "three = 3\n", "one = 1\ntwo = 2\nearlier = 0\nthree = 3\n"),
    (lambda text: text.replace("earlier = 0", "earlier = 9"), "one = 1\ntwo = 2\nearlier = 9\n"),
])
def test_lines_committed_before_work_entry_stay_and_may_be_edited(repo, edit, landed):
    root = repo.resolve()
    params, _seal = _landable(root, earlier="earlier = 0\n", edit=edit)

    out = _fire(root, params)

    assert out.get("committed") is True, out
    assert _head_text(root, "pkg/c0.py") == landed


def test_lines_uncommitted_at_work_entry_are_not_committed(repo):
    root = repo.resolve()
    params, _seal = _landable(
        root, uncommitted="\n\nmine = 0\n", edit=lambda text: text.replace("one = 1", "one = 11")
    )

    out = _fire(root, params)

    assert out.get("committed") is True, out
    assert _head_text(root, "pkg/c0.py") == "one = 11\ntwo = 2\n"
    assert "mine = 0" in (root / "pkg/c0.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("holder, withheld", [("peer-run", True), ("unknown", False)])
def test_only_an_unattributed_hold_on_a_fenced_path_is_released(repo, monkeypatch, holder, withheld):
    root = repo.resolve()
    params, _seal = _landable(root)
    monkeypatch.setattr(peer_hunk_gate, "landing_holds", lambda *a, **k: {"pkg/c0.py": holder})

    out = _fire(root, params)

    expected = "one = 1\ntwo = 2\n" + ("" if withheld else "three = 3\n")
    assert _head_text(root, "pkg/c0.py") == expected, out
    assert out.get("sibling_withheld", {}).get("pkg/c0.py") == (holder if withheld else None), out


def test_a_run_with_no_record_is_untouched_and_may_not_claim_owed(tmp_path):
    from types import SimpleNamespace

    script = tmp_path / "run.mjs"
    script.write_text("x\n", encoding="utf-8")
    assert load_source_only(tmp_path, "r1", script) == (None, None)

    request = SimpleNamespace(chunks=[SimpleNamespace(id="c1", paths=["pkg/a.py"], prefixes=[])])
    assert _tests_not_run_refusal(None, {}, request, {"tests": {"status": "pass"}}) is None
    owed = _tests_not_run_refusal(None, {}, request, {"tests": {"status": "owed", "owed_to": "em"}})
    assert owed["refused"] == REFUSED_TESTS_NOT_RUN
