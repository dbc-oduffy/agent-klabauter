"""workflow.revise `move_widened` moves one widened path between two open plan rows, witnessed; every
refusal names its fact and leaves the plan and the widen records byte-identical."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.authoring_leaks import run_owner
from coordinator_core.testing import git_setup
from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
from coordinator_core.ops.dispatch_emit import in_run_widen
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

RUN = "warp-2026-12-19-x-6fcf46-20261219T200256-bf0de2"
PRED = "warp-2026-12-18-x-6fcf46-20261218T200256-aaaaaa"
SIZING_REL = "state/sizings/s.yaml"
PLAN_REL = "docs/plans/2026-12-19-p.md"
INSIDE = "pkg/inside.py"
OUTSIDE = "pkg/outside.py"
OTHER = "pkg/other.py"
SIB = "pkg/sibling.py"
WITNESS = "em-session-1"

_PLAN = f"""---
title: p
created: 2026-12-19
grouping_approvals:
  do:
    status: pending
  spun_off:
    status: pending
  defer:
    status: pending
  ruled_out:
    status: pending
---

# p

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  change_kind: script-edit
  surface: {INSIDE}
  writes:
    - {INSIDE}
- id: C2
  title: second
  change_kind: script-edit
  surface: {OTHER}
  writes:
    - {OTHER}
- id: C3
  title: third
  change_kind: script-edit
  surface: pkg/third.py
  writes:
    - pkg/third.py
```
"""


@pytest.fixture(autouse=True)
def _witnessed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_core, "resolve_session_id", lambda cwd=None: WITNESS)
    monkeypatch.setattr(run_owner, "owning_runs", lambda root, paths: {})


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    )


def _make(tmp_path: Path, *, manifest_rows=None) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    for rel in (INSIDE, OUTSIDE, OTHER, SIB, "pkg/third.py"):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / PLAN_REL).write_text(_PLAN, encoding="utf-8", newline="\n")
    (tmp_path / SIZING_REL).parent.mkdir(parents=True)
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump({"schema": "sizing-object", "intent": "x", "plan": PLAN_REL}), encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, SIZING_REL)
    rows = manifest_rows or [{"id": "C1", "writes": [INSIDE], "writes_under": []}]
    (rl.run_dir(tmp_path, RUN) / "manifest.json").write_text(json.dumps({"doc_writes": [], "rows": rows}), encoding="utf-8")
    return tmp_path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _make(tmp_path)


def _plan_text(repo: Path) -> str:
    return (repo / PLAN_REL).read_text(encoding="utf-8")


def _rows(repo: Path) -> dict:
    located = locate_fenced_block(_plan_text(repo))
    assert located.status is LocateStatus.LOCATED
    return {r["id"]: r for r in yaml.safe_load(located.body)}


def _edit_rows(repo: Path, fn) -> None:
    text = _plan_text(repo)
    located = locate_fenced_block(text)
    rows = yaml.safe_load(located.body)
    fn(rows)
    start, end = located.span
    (repo / PLAN_REL).write_text(text[:start] + yaml.safe_dump(rows, sort_keys=False) + text[end:], encoding="utf-8", newline="\n")


def _dir(repo: Path) -> Path:
    return rl.run_dir(repo, RUN)


def _record(repo: Path) -> Path:
    return _dir(repo) / in_run_widen.WIDEN_RECORD_NAME


def _record_text(repo: Path) -> str:
    return _record(repo).read_text(encoding="utf-8") if _record(repo).exists() else ""


def _call(repo: Path, **params) -> dict:
    return rl._handler({"run_id": RUN, **params}, repo)


def _move(repo: Path, path: str = OUTSIDE, src: str = "C1", dst: str = "C2", reason: str = "C2 owns it", **extra) -> dict:
    return _call(repo, move_widened={"path": path, "from": src, "to": dst, "reason": reason}, **extra)


def _widen_row(repo: Path, chunk: str = "C1", path: str = OUTSIDE) -> None:
    reply = _call(repo, widen_row=[{"chunk": chunk, "path": path, "reason": "r"}])
    assert reply.get("ok") is True, reply


def _footprint(repo: Path) -> set:
    got = rl.run_footprint(repo, _dir(repo), SIZING_REL)
    assert got is not None
    return got[0]


def _refused(repo: Path, reply: dict, *needles: str, before: tuple) -> None:
    assert "error" in reply, reply
    assert reply["error"].startswith("move_widened refused") or "move_widened" in reply["error"], reply
    for needle in needles:
        assert needle in reply["error"], reply["error"]
    assert (_plan_text(repo), _record_text(repo)) == before


def _snap(repo: Path) -> tuple:
    return (_plan_text(repo), _record_text(repo))


def test_widen_row_then_move_names_the_new_row_in_plan_record_and_footprint(repo) -> None:
    _widen_row(repo)
    assert OUTSIDE in _rows(repo)["C1"]["writes"]
    record_before = _record_text(repo)
    reply = _move(repo)
    assert reply.get("ok") is True, reply
    assert reply["move_widened"] == {"path": OUTSIDE, "from": "C1", "to": "C2", "reason": "C2 owns it", "witness": WITNESS, "retired_row": None}
    rows = _rows(repo)
    assert OUTSIDE in rows["C2"]["writes"] and OUTSIDE not in rows["C1"]["writes"]
    assert rows["C1"]["writes"] == [INSIDE] and rows["C2"]["writes"] == [OTHER, OUTSIDE]
    assert in_run_widen.widened_by_row(_dir(repo)) == {"C2": [OUTSIDE]}
    assert OUTSIDE in _footprint(repo)
    new = _record_text(repo)
    assert new.startswith(record_before) and len(new.splitlines()) == len(record_before.splitlines()) + 1
    line = json.loads(new.splitlines()[-1])
    assert line["move"] == OUTSIDE and line["from"] == "C1" and line["to"] == "C2" and line["witness"] == WITNESS and line["retired"] is False


def test_a_path_added_by_widened_moves_and_the_sibling_stays(repo) -> None:
    assert _call(repo, widened=[{"row": "C1", "path": OUTSIDE}, {"row": "C1", "path": SIB}]).get("ok") is True
    assert _move(repo).get("ok") is True
    assert in_run_widen.widened_by_row(_dir(repo)) == {"C1": [SIB], "C2": [OUTSIDE]}
    rows = _rows(repo)
    assert SIB in rows["C1"]["writes"] and OUTSIDE in rows["C2"]["writes"] and OUTSIDE not in rows["C1"]["writes"]


def test_moving_the_only_path_of_an_engine_row_retires_it_and_keeps_the_path_covered(repo) -> None:
    reply = _call(repo, add_paths=[OUTSIDE])
    assert reply["footprint_widened"][0]["row"] == "W1"
    moved = _move(repo, src="W1")
    assert moved.get("ok") is True, moved
    assert moved["move_widened"]["retired_row"] == "W1"
    assert "W1" not in _rows(repo) and OUTSIDE in _rows(repo)["C2"]["writes"]
    assert json.loads(_record_text(repo).splitlines()[-1])["retired"] is True
    assert OUTSIDE in _footprint(repo)
    assert _call(repo, add_paths=[SIB])["footprint_widened"][0]["row"] == "W2"


def test_moving_one_of_two_engine_row_paths_then_unwiden_keeps_the_moved_path(repo) -> None:
    assert _call(repo, add_paths=[OUTSIDE, SIB])["ok"] is True
    assert _move(repo, src="W1").get("ok") is True
    assert "W1" in _rows(repo) and _rows(repo)["W1"]["writes"] == [SIB]
    assert _call(repo, unwiden=[{"row": "W1", "reason": "r"}])["ok"] is True
    assert OUTSIDE in _rows(repo)["C2"]["writes"]
    assert OUTSIDE in _footprint(repo)
    assert in_run_widen.widened_by_row(_dir(repo)) == {"C2": [OUTSIDE]}


def _link_pred(repo: Path) -> Path:
    rl.start(repo, PRED)
    pred = rl.run_dir(repo, PRED)
    run = rl.read_run(_dir(repo))
    rl._write_run(_dir(repo), {**run, rl.RESUMED_FROM_FIELD: PRED})
    return pred


def test_a_path_widened_in_a_predecessor_and_listed_by_the_resumed_manifest_moves(tmp_path) -> None:
    repo = _make(tmp_path, manifest_rows=[{"id": "C1", "writes": [INSIDE], "writes_under": []}])
    pred = _link_pred(repo)
    (pred / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": [INSIDE]}]}), encoding="utf-8")
    in_run_widen.record_widen(pred, "C1", OUTSIDE)
    in_run_widen.record_widen(_dir(repo), "C1", OUTSIDE)
    _edit_rows(repo, lambda rows: rows[0]["writes"].append(OUTSIDE))
    assert _move(repo).get("ok") is True
    assert in_run_widen.widened_by_row(_dir(repo)) == {"C2": [OUTSIDE]}


def test_a_planned_write_that_ask_stage_recorded_as_a_widen_is_refused_as_planned(tmp_path) -> None:
    repo = _make(tmp_path, manifest_rows=[{"id": "C1", "writes": [INSIDE], "writes_under": []}])
    in_run_widen.record_widen(_dir(repo), "C1", INSIDE)
    before = _snap(repo)
    _refused(repo, _move(repo, path=INSIDE), "planned write", INSIDE, "C1", before=before)


def test_a_row_the_manifest_lacks_proves_nothing_about_a_recorded_path(repo) -> None:
    in_run_widen.record_widen(_dir(repo), "C2", OTHER)
    before = _snap(repo)
    _refused(repo, _move(repo, path=OTHER, src="C2", dst="C3"), "planned write", before=before)


def test_a_target_that_plans_the_path_keeps_it_planned_so_a_second_move_refuses(tmp_path) -> None:
    rows = [
        {"id": "C1", "writes": [INSIDE], "writes_under": []},
        {"id": "C2", "writes": [OTHER, OUTSIDE], "writes_under": []},
    ]
    repo = _make(tmp_path, manifest_rows=rows)
    _edit_rows(repo, lambda r: r[1]["writes"].append(OUTSIDE))
    _widen_row(repo, "C1", OUTSIDE)
    assert _move(repo).get("ok") is True
    before = _snap(repo)
    _refused(repo, _move(repo, src="C2", dst="C3"), "planned write", "C2", before=before)


def test_widen_row_on_a_coded_row_the_manifest_does_not_stage_moves(repo) -> None:
    _edit_rows(repo, lambda r: r[1].update({"disposition": "coded", "disposition_ref": "0123abc"}))
    _widen_row(repo, "C2", OUTSIDE)
    assert _move(repo, src="C2", dst="C3").get("ok") is True
    assert OUTSIDE in _rows(repo)["C3"]["writes"] and OUTSIDE not in _rows(repo)["C2"]["writes"]


def test_the_moved_plan_rows_put_the_path_under_the_new_row_only(repo) -> None:
    _widen_row(repo)
    assert _move(repo).get("ok") is True
    files, _ = rl._plan_row_writes(repo, SIZING_REL)
    assert OUTSIDE in files
    assert [i for i, r in _rows(repo).items() if OUTSIDE in r["writes"]] == ["C2"]


def test_a_scratch_twin_record_holding_the_source_names_the_new_row(repo) -> None:
    _widen_row(repo)
    in_run_widen.record_widen(_dir(repo), "C1", OUTSIDE)
    twin = repo / "scratch" / "warp" / RUN
    twin.mkdir(parents=True, exist_ok=True)
    in_run_widen.record_widen(twin, "C1", OUTSIDE)
    assert _move(repo).get("ok") is True
    assert in_run_widen.widened_by_row(twin) == {"C2": [OUTSIDE]}
    assert len((twin / in_run_widen.WIDEN_RECORD_NAME).read_text(encoding="utf-8").splitlines()) == 2


def test_move_back_and_forth_then_a_repeat_of_a_finished_move_names_the_holder(repo) -> None:
    _widen_row(repo)
    assert _move(repo).get("ok") is True
    before = _snap(repo)
    _refused(repo, _move(repo), "never held", "C2", before=before)
    assert _move(repo, src="C2", dst="C1", reason="back").get("ok") is True
    assert in_run_widen.widened_by_row(_dir(repo)) == {"C1": [OUTSIDE]}
    assert _move(repo).get("ok") is True
    assert in_run_widen.widened_by_row(_dir(repo)) == {"C2": [OUTSIDE]}


def _fail_record_move(monkeypatch) -> None:
    def boom(*a, **k):
        raise OSError("disk gone")

    monkeypatch.setattr(in_run_widen, "record_move", boom)


def test_an_interrupted_move_is_finished_by_the_same_call_for_a_plain_row(repo, monkeypatch) -> None:
    _widen_row(repo)
    in_run_widen.record_widen(_dir(repo), "C1", OUTSIDE)
    with monkeypatch.context() as m:
        _fail_record_move(m)
        with pytest.raises(OSError):
            _move(repo)
    assert OUTSIDE in _rows(repo)["C2"]["writes"]
    assert in_run_widen.widened_by_row(_dir(repo)) == {"C1": [OUTSIDE]}
    assert OUTSIDE in _footprint(repo)
    assert _move(repo).get("ok") is True
    assert in_run_widen.widened_by_row(_dir(repo)) == {"C2": [OUTSIDE]}


def test_an_interrupted_move_is_finished_for_an_engine_row_that_keeps_another_path(repo, monkeypatch) -> None:
    assert _call(repo, add_paths=[OUTSIDE, SIB])["ok"] is True
    with monkeypatch.context() as m:
        _fail_record_move(m)
        with pytest.raises(OSError):
            _move(repo, src="W1")
    assert _rows(repo)["W1"]["writes"] == [SIB]
    assert OUTSIDE in _footprint(repo)
    assert _move(repo, src="W1").get("ok") is True
    assert in_run_widen.widened_by_row(_dir(repo)) == {"W1": [SIB], "C2": [OUTSIDE]}


def test_an_interrupted_move_is_finished_for_a_retired_engine_row(repo, monkeypatch) -> None:
    assert _call(repo, add_paths=[OUTSIDE])["ok"] is True
    with monkeypatch.context() as m:
        _fail_record_move(m)
        with pytest.raises(OSError):
            _move(repo, src="W1")
    assert "W1" not in _rows(repo) and OUTSIDE in _rows(repo)["C2"]["writes"]
    assert OUTSIDE in _footprint(repo)
    reply = _move(repo, src="W1")
    assert reply.get("ok") is True, reply
    assert reply["move_widened"]["retired_row"] == "W1"
    assert json.loads(_record_text(repo).splitlines()[-1])["retired"] is True
    assert in_run_widen.widened_by_row(_dir(repo)) == {"C2": [OUTSIDE]}


def test_never_held_is_refused_and_names_the_row_that_holds_it(repo) -> None:
    _widen_row(repo, "C2", OUTSIDE)
    before = _snap(repo)
    _refused(repo, _move(repo, src="C1", dst="C3"), "row C1 never held widened path", OUTSIDE, "C2 holds it now", before=before)


def test_a_path_no_row_holds_is_refused_never_held(repo) -> None:
    before = _snap(repo)
    _refused(repo, _move(repo), "row C1 never held widened path", before=before)


def test_a_closed_source_and_a_closed_target_are_refused(repo) -> None:
    _widen_row(repo)
    _edit_rows(repo, lambda r: r[2].__setitem__("disposition", "wont_do"))
    before = _snap(repo)
    _refused(repo, _move(repo, dst="C3"), "row C3 is closed", before=before)
    _edit_rows(repo, lambda r: r[2].__setitem__("disposition", "open"))
    _edit_rows(repo, lambda r: r[0].__setitem__("disposition", "wont_do"))
    before = _snap(repo)
    _refused(repo, _move(repo), "row C1 is closed", before=before)


def test_a_row_off_the_spine_and_a_pseudo_row_are_refused(repo) -> None:
    _widen_row(repo)
    before = _snap(repo)
    _refused(repo, _move(repo, dst="C9"), "row C9 is not on the plan spine", before=before)
    _refused(repo, _move(repo, src="revise"), "row revise is not on the plan spine", before=before)


def test_a_repeated_row_id_is_refused(repo) -> None:
    _widen_row(repo)
    _edit_rows(repo, lambda r: r.append(dict(r[1])))
    before = _snap(repo)
    _refused(repo, _move(repo), "appears more than once", before=before)


def test_the_same_row_twice_is_refused_before_any_read(repo) -> None:
    before = _snap(repo)
    reply = _move(repo, dst="C1")
    assert "same row" in reply["error"], reply
    assert _snap(repo) == before


@pytest.mark.parametrize("unresolvable", ["raise", "empty"])
def test_no_move_without_a_witness(repo, monkeypatch, unresolvable) -> None:
    _widen_row(repo)

    def boom(cwd=None):
        raise RuntimeError("no session")

    monkeypatch.setattr(session_core, "resolve_session_id", boom if unresolvable == "raise" else (lambda cwd=None: ""))
    before = _snap(repo)
    _refused(repo, _move(repo), "needs a witness", before=before)


def test_a_path_owned_by_another_live_run_is_refused(repo, monkeypatch) -> None:
    _widen_row(repo)
    monkeypatch.setattr(run_owner, "owning_runs", lambda root, paths: {p: "warp-other-run" for p in paths})
    before = _snap(repo)
    _refused(repo, _move(repo), "owned by live run warp-other-run", before=before)


@pytest.mark.parametrize(
    "entry",
    [
        {},
        {"from": "C1", "to": "C2", "reason": "r"},
        {"path": OUTSIDE, "to": "C2", "reason": "r"},
        {"path": OUTSIDE, "from": "C1", "reason": "r"},
        {"path": OUTSIDE, "from": "C1", "to": "C2"},
        {"path": OUTSIDE, "from": "C1", "to": "C2", "reason": "  "},
        {"path": OUTSIDE, "from": "C1", "to": "C2", "reason": 3},
        {"path": "/abs/x.py", "from": "C1", "to": "C2", "reason": "r"},
        {"path": "../x.py", "from": "C1", "to": "C2", "reason": "r"},
        {"path": OUTSIDE, "from": "C1", "to": "C2", "reason": "r", "extra": 1},
    ],
)
def test_a_malformed_entry_is_refused_with_nothing_written(repo, entry) -> None:
    _widen_row(repo)
    before = _snap(repo)
    reply = _call(repo, move_widened=entry)
    assert "move_widened" in reply["error"], reply
    assert _snap(repo) == before


@pytest.mark.parametrize(
    "other",
    [{"verbatim": "also fix pkg/other.py"}, {"add_paths": [SIB]}, {"widen_row": [{"chunk": "C1", "path": SIB, "reason": "r"}]}, {"unwiden": [{"row": "W1", "reason": "r"}]}],
)
def test_a_combination_with_another_field_is_refused(repo, other) -> None:
    _widen_row(repo)
    before = _snap(repo)
    reply = _move(repo, **other)
    assert "combines with note only" in reply["error"], reply
    assert _snap(repo) == before


def test_unwiden_beside_move_widened_is_refused(repo) -> None:
    _widen_row(repo)
    before = _snap(repo)
    reply = _call(repo, unwiden=[{"row": "W1", "reason": "r"}], move_widened={"path": OUTSIDE, "from": "C1", "to": "C2", "reason": "r"})
    assert "combines with note only" in reply["error"], reply
    assert _snap(repo) == before


def test_a_held_run_is_refused(repo) -> None:
    reply = rl._handler(
        {"run_id": "warp-2026-12-19-held-6fcf46-20261219T200256-cccccc", "move_widened": {"path": OUTSIDE, "from": "C1", "to": "C2", "reason": "r"}}, repo
    )
    assert "move_widened refused" in reply["error"], reply


def test_describe_params_and_applied_keys_name_move_widened() -> None:
    assert any(f.name == "move_widened" for f in rl._PARAMS)
    assert "move_widened" in rl._APPLIED_KEYS
    assert "move_widened" in (rl._handler.__doc__ or "")


def test_cli_move_reaches_the_new_row(repo) -> None:
    _widen_row(repo)
    env = {**os.environ, "CLAUDE_SESSION_ID": WITNESS, "COORDINATOR_SESSION_ID": WITNESS}
    payload = json.dumps({"run_id": RUN, "move_widened": {"path": OUTSIDE, "from": "C1", "to": "C2", "reason": "C2 owns it"}})
    engine = Path(__file__).resolve().parents[4]
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "workflow.revise", payload, "--repo", str(repo)],
        capture_output=True, text=True, cwd=str(engine), env=env, **no_console_creationflags(),
    )
    out = proc.stdout.strip()
    reply = json.loads(out[out.index("{"):out.rindex("}") + 1]) if "{" in out else {}
    reply = reply.get("result", reply)
    if "witness" in json.dumps(reply) and reply.get("error"):
        pytest.skip(f"no resolvable session id in the subprocess: {reply['error']}")
    assert reply.get("ok") is True, (proc.stdout, proc.stderr)
    assert reply["move_widened"]["to"] == "C2" and reply["move_widened"]["path"] == OUTSIDE
    assert OUTSIDE in _rows(repo)["C2"]["writes"] and OUTSIDE not in _rows(repo)["C1"]["writes"]
    assert in_run_widen.widened_by_row(_dir(repo)) == {"C2": [OUTSIDE]}
