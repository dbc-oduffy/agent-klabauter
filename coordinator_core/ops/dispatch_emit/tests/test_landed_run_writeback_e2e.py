"""End to end: a landed run writes its result back to its plan, by its own landing, by a recorded
halted landing, and by ``plan.record_landed``. Each case reads the plan back from HEAD."""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path

import pytest
import yaml

import coordinator_core.git.commit as commit_mod
from coordinator_core import ipc
from coordinator_core.ops.ceremony import close_background as cb
from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.dispatch_emit import halted_run_landed
from coordinator_core.ops.dispatch_emit.ask_contract import (
    RUN_DIR_ROOT,
    RUN_OUTCOME_FILE,
    ManifestRow,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.tests.test_landing_parity import (  # noqa: F401 -- plan_repo is a fixture
    PLAN,
    _git,
    _plan_at,
    _plan_fire,
    plan_repo,
)
from coordinator_core.ops.tests.test_deliverable_cascade_kinds import _init_repo, _sizing_body

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RID = "warp-2026-12-20-writeback-abcdef-20261220T000000-abcdef"
DID = "dlv-writeback-000001"
PLAN_ID = "pln-writeback-abcdef"
SIZING = "state/sizings/2026-12-20-writeback-abcdef.yaml"
FILES = ("src/a.py", "src/b.py", "src/c.py", "src/d.py")
CHANGED, UNTOUCHED = FILES[:3], FILES[3]
MOVED_ON = ("landed", "implemented")


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root: Path, message: str) -> str:
    _git(["add", "-A", "--", ".", ":!.coordinator-local"], root)
    _git(["commit", "-q", "-m", message], root)
    return _git(["rev-parse", "HEAD"], root)


def _plan_text(rows: list, *, sizing: str) -> str:
    front = {
        "title": "writeback fixture", "status": "executing", "plan_id": PLAN_ID,
        "deliverable_id": DID, "sizing_object": sizing,
    }
    return (
        f"---\n{yaml.safe_dump(front, sort_keys=False)}---\n\n# p\n\n## Tasks\n\n"
        f"```yaml plan-tasks\n{yaml.safe_dump(rows, sort_keys=False)}```\n"
    )


def _front(text: str) -> dict:
    return yaml.safe_load(text.replace("\r\n", "\n").split("---\n")[1])


def _rows(text: str) -> dict:
    block = text.replace("\r\n", "\n").split("```yaml plan-tasks\n", 1)[1].split("```", 1)[0]
    return {r["id"]: r for r in yaml.safe_load(block)}


# --- case 1: the run's own landing ---------------------------------------------------------------


def test_own_landing_covering_every_open_row_moves_the_plan_on(plan_repo):  # noqa: F811
    root = plan_repo
    rows = [{"id": cid, "title": cid, "disposition": "open", "body": "b"} for cid in ("C1", "C2")]
    _write(root, PLAN, _plan_text(rows, sizing="state/sizings/2026-10-09-x.yaml"))
    _commit(root, "executing plan")
    _write(root, "a.py", "a = 1\n")
    _write(root, "b.py", "b = 1\n")

    out = _plan_fire("new", root, {"C1": ["a.py"], "C2": ["b.py"]})

    assert out["committed"] is True, out
    landed = _plan_at(root, "HEAD")
    assert {i: (r["disposition"], r.get("disposition_ref")) for i, r in _rows(landed).items()} == {
        "C1": ("coded", out["sha"]), "C2": ("coded", out["sha"]),
    }
    assert _front(landed)["status"] in MOVED_ON


# --- a halted run landed by a hand commit --------------------------------------------------------


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "00000000-0000-4000-8000-000000000000")
    monkeypatch.setattr(halted_run_landed, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: True)
    monkeypatch.setattr(cb, "_sweep_run_scratch_roots", lambda: (0, ""))
    root = tmp_path / "repo"
    _init_repo(root)
    return root


def _hand_landed(root: Path, *, withheld: bool = False) -> str:
    """A halted run (marker names no plan, its sizing does) whose one row declares four files, three
    of them changed by a later hand commit; the outcome reads met with tests passing."""
    row = {
        "id": "C1", "title": "one", "change_kind": "code-edit", "surface": FILES[0],
        "writes": list(FILES), "disposition": "open",
    }
    _write(root, PLAN, _plan_text([row], sizing=SIZING))
    _write(root, SIZING, _sizing_body(status="routed", deliverable_id=DID, plan=PLAN))
    for rel in FILES:
        _write(root, rel, "base\n")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RID}",
        rows=(ManifestRow(
            id="C1", agent_type="coordinator:executor", model="sonnet", brief_path="b.md",
            writes=FILES, wave=0,
        ),),
        review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RID}/commit-request.txt",
        write_baseline={},
    )
    _write(root, f"state/warp/{RID}/manifest.json", json.dumps({**manifest.to_json(), "plan_id": PLAN_ID}))
    base = _commit(root, "base")

    marker = {"status": "halted", "halted": "commit-stage", "sizing_rel": SIZING, "run_base_sha": base}
    if withheld:
        marker["run_artifacts"] = {"withheld": {UNTOUCHED: "halt-record-only"}}
    _write(root, f"state/warp/{RID}/halted.json", json.dumps(marker))
    review = {"criterion": {"status": "met", "observation": "o"}, "tests": {"status": "pass"}}
    _write(root, f"state/warp/{RID}/{RUN_OUTCOME_FILE}", json.dumps({"inline_review": review}))
    _commit(root, "halt record")

    for rel in CHANGED:
        _write(root, rel, "landed\n")
    return _commit(root, "hand land")


def _record_and_close(root: Path, sha: str, monkeypatch) -> str:
    """Record the landing and pay the queued close job in process; returns the plan at HEAD."""
    before = _plan_at(root, "HEAD")
    real = commit_mod.commit_paths
    seen: list = []

    def reading(*args, **kwargs):
        seen.append(_plan_at(root, "HEAD"))
        return real(*args, **kwargs)

    monkeypatch.setattr(commit_mod, "commit_paths", reading)
    out = halted_run_landed._handler({"run_id": RID, "sha": sha}, root)
    assert out["ok"] is True, out
    assert out["close"].get("launched") is True, out

    paid = cb._handler({"run_id": RID}, repo_root=root / ".git")
    assert "error" not in paid, paid
    assert paid["legs"]["coded-stamp"]["status"] == "ran", paid
    after = _plan_at(root, "HEAD")
    assert set(seen) <= {before, after}, "HEAD held a partly written plan between commits"
    return after


def test_hand_landed_halted_run_codes_a_partly_changed_row_and_lands_the_plan(repo, monkeypatch):
    sha = _hand_landed(repo)

    landed = _record_and_close(repo, sha, monkeypatch)

    row = _rows(landed)["C1"]
    assert (row["disposition"], row.get("disposition_ref")) == ("coded", sha)
    assert _front(landed)["status"] in MOVED_ON


def test_hand_landed_halted_run_leaves_a_row_with_a_withheld_file_open(repo, monkeypatch):
    sha = _hand_landed(repo, withheld=True)

    landed = _record_and_close(repo, sha, monkeypatch)

    assert _rows(landed)["C1"]["disposition"] == "open"
    assert _front(landed)["status"] == "executing"


# --- case 4: the catch-up op ---------------------------------------------------------------------


def _snapshot(root: Path) -> tuple:
    files = {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not {".git", ".coordinator-local"} & set(p.relative_to(root).parts)
    }
    return _git(["rev-parse", "HEAD"], root), files


def _record_landed(root: Path, **params) -> dict:
    handler = ipc.get_op_handler("plan.record_landed")
    assert handler is not None, "method not found: plan.record_landed"
    out = handler(params, repo_root=root / ".git")
    return asyncio.run(out) if inspect.isawaitable(out) else out


def test_record_landed_lists_without_writing_then_writes_with_apply(repo):
    sha = _hand_landed(repo)
    _write(repo, f"state/warp/{RID}/halted.json", json.dumps({
        "status": "landed", "halted": "commit-stage", "sizing_rel": SIZING, "sha": sha,
    }))
    _commit(repo, "recorded before the writeback existed")
    before = _snapshot(repo)

    listed = _record_landed(repo, targets=[RID])

    assert listed["ok"] is True and listed["applied"] is False, listed
    assert [e["run_id"] for e in listed["groups"]["mark"]] == [RID], listed
    assert listed["commit_sha"] is None
    assert _snapshot(repo) == before

    applied = _record_landed(repo, targets=[RID], apply=True)

    assert applied["ok"] is True and applied["commit_sha"], applied
    landed = _plan_at(repo, "HEAD")
    row = _rows(landed)["C1"]
    assert (row["disposition"], row.get("disposition_ref")) == ("coded", sha)
    assert _front(landed)["status"] in MOVED_ON
