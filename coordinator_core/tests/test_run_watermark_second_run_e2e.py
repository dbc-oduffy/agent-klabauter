"""E2E: a second distill / learn-lessons run after a committed run scopes only the delta.

Drives the registered ``distill.scope`` / ``distill.apply_disposal`` ops through
``ipc.dispatch_message`` at default scope params, and the learn-lessons ``brief`` + ``apply``
entry points with the real ``d-stamp-run-complete`` dispatch (the three external CLI leaves are
recorded stubs). The watermark advances only at the run's commit point.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import subprocess
from pathlib import Path

import pytest

import coordinator_core.ipc as ipc
from coordinator_core.testing import git_setup
import coordinator_core.ops  # noqa: F401  (registers the ops)
from coordinator_core import run_watermark
from coordinator_core.distill import manifest_schema as schema
from coordinator_core.learn_lessons_pipeline import apply as llp_apply
from coordinator_core.learn_lessons_pipeline import brief

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

# Above one run's byte budget (it binds before the file budget), below two runs' worth.
TOTAL = 400
FIRST_DAY = _dt.date(2024, 1, 1)
DISTILL_RUN = "2026-11-13-01h00"


def _git(root: Path, *argv: str) -> str:
    done = git_setup.run(
        ["git", *argv], cwd=root, check=True, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    return (done.stdout or "").strip()


def _rel(day: _dt.date) -> str:
    return f"state/cross-repo/archive/{day.isoformat()}-memo.md"


def _memo(text: str) -> str:
    return f"---\ndistill_fate: ratification\n---\n- {text}\n"


def _days() -> list[_dt.date]:
    return [FIRST_DAY + _dt.timedelta(days=i) for i in range(TOTAL)]


@pytest.fixture()
def distill_repo(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(run_watermark, "registry_get", lambda _key: None)
    root = tmp_path / "repo"
    (root / "state").mkdir(parents=True)
    (root / "state" / "distillation-log.md").write_text("## Run seed\n", encoding="utf-8")
    (root / "state" / "cross-repo" / "archive").mkdir(parents=True)
    for day in _days():
        (root / _rel(day)).write_text(_memo("a quiet day"), encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _dispatch(method: str, params: dict, root: Path) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params, "_origin_worktree": str(root)}
    out = asyncio.run(ipc.dispatch_message(msg))
    assert "result" in out, out.get("error")
    return out["result"]


def _scope(root: Path, run_id: str, monkeypatch) -> tuple[set[str], int]:
    """Scoped (batched) paths of a default-params ``distill.scope`` call, plus the number of
    ``git diff`` spawns the watermark delta source made."""
    spawns: list[list[str]] = []
    real = run_watermark.git_out

    def counting(argv, *a, **kw):
        if "diff" in argv:
            spawns.append(list(argv))
        return real(argv, *a, **kw)

    monkeypatch.setattr(run_watermark, "git_out", counting)
    try:
        result = _dispatch("distill.scope", {"run_id": run_id}, root)
    finally:
        monkeypatch.setattr(run_watermark, "git_out", real)
    manifest = json.loads((root / result["input_json_path"]).read_text(encoding="utf-8"))
    return {p for batch in manifest["batches"] for p in batch}, len(spawns)


def _apply_disposal(root: Path, run_id: str) -> None:
    manifest = schema.make_disposal_manifest(
        run_id=run_id, rows=[], scan_stats=schema.make_scan_stats(0, 0, 0), mass_throttle=False
    )
    stamped = schema.apply_stamp(
        manifest, by="pm", at="2026-11-13T10:00:00Z", sha=schema.compute_manifest_sha(manifest), note="approved"
    )
    path = root / "state" / "scratch" / "artifact-distillation" / run_id / "disposal-manifest.json"
    path.write_text(json.dumps(stamped, indent=2), encoding="utf-8")
    harvest_sha = _git(root, "log", "-1", "--format=%H", "--", "state/distillation-log.md")
    result = _dispatch("distill.apply_disposal", {"run_id": run_id, "harvest_committed_sha": harvest_sha}, root)
    assert result["failed"] == []


def _stored(root: Path) -> Path:
    return root / "state" / "run-watermarks" / "distill.json"


def test_distill_second_run_scopes_changed_files_plus_next_backlog_slice(distill_repo, monkeypatch):
    root, days = distill_repo, _days()

    first, first_spawns = _scope(root, DISTILL_RUN, monkeypatch)
    covered = len(first)
    assert 10 < covered < TOTAL
    assert first == {_rel(d) for d in days[:covered]}
    assert first_spawns == 0
    assert not _stored(root).exists()

    _apply_disposal(root, DISTILL_RUN)
    assert _stored(root).is_file()
    assert _git(root, "status", "--porcelain", "--", "state/run-watermarks") == ""
    assert _git(root, "log", "-1", "--format=%s", "--", "state/run-watermarks/distill.json").startswith("distill: apply disposal")

    edited = [days[3], days[covered - 7]]
    for day in edited:
        (root / _rel(day)).write_text(_memo("edited after the first run"), encoding="utf-8")

    second, second_spawns = _scope(root, "2026-11-13-02h00", monkeypatch)
    assert {_rel(d) for d in edited} <= second
    slice_ = second - {_rel(d) for d in edited}
    assert 10 < len(slice_) < TOTAL - covered
    assert slice_ == {_rel(d) for d in days[covered : covered + len(slice_)]}
    assert second_spawns == 1


def test_distill_scope_bounds_changed_files_by_the_run_budget_and_loses_none(distill_repo, monkeypatch):
    root, days = distill_repo, _days()
    first, _ = _scope(root, DISTILL_RUN, monkeypatch)
    _apply_disposal(root, DISTILL_RUN)

    changed = {_rel(d) for d in days}
    for day in days:
        (root / _rel(day)).write_text(_memo("edited after the first run"), encoding="utf-8")

    scanned: set[str] = set()
    for hour in range(2, 12):
        run_id = f"2026-11-13-{hour:02d}h00"
        result = _dispatch("distill.scope", {"run_id": run_id}, root)
        assert all(result["budget"]["within"].values()), result["budget"]
        manifest = json.loads((root / result["input_json_path"]).read_text(encoding="utf-8"))
        batched = {p for batch in manifest["batches"] for p in batch}
        deferred = {row["path"] for row in manifest["deferred"]}
        assert changed <= batched | deferred
        assert not batched & scanned, "an unchanged file was scanned twice while others were owed"
        scanned |= batched
        _apply_disposal(root, run_id)
        if scanned == changed:
            break
    # Every edited file (which includes the whole backlog) was scanned after its edit.
    assert len(first) < len(changed) and scanned == changed


def test_distill_run_skipped_at_apply_leaves_the_watermark_byte_identical(distill_repo, monkeypatch):
    root, days = distill_repo, _days()
    _scope(root, DISTILL_RUN, monkeypatch)
    _apply_disposal(root, DISTILL_RUN)
    committed = _stored(root).read_bytes()

    (root / _rel(days[5])).write_text(_memo("edited"), encoding="utf-8")
    skipped, _ = _scope(root, "2026-11-13-02h00", monkeypatch)
    assert _stored(root).read_bytes() == committed

    rerun, _ = _scope(root, "2026-11-13-03h00", monkeypatch)
    assert rerun == skipped
    assert _stored(root).read_bytes() == committed


def test_distill_run_that_appends_no_log_header_still_dates_the_threshold_gate(distill_repo, monkeypatch):
    from coordinator_core.ops import updatedocs_gates as udg

    root = distill_repo
    log = root / "state" / "distillation-log.md"
    _scope(root, DISTILL_RUN, monkeypatch)
    assert udg._last_distillation_days_ago(log, root) is None
    _apply_disposal(root, DISTILL_RUN)
    assert log.read_text(encoding="utf-8") == "## Run seed\n"
    assert udg._last_distillation_days_ago(log, root) == 0
    assert udg._last_distillation_days_ago(log) is None


class _FixedDate(_dt.date):
    today_value = _dt.date(2026, 11, 13)

    @classmethod
    def today(cls):
        return cls.today_value


@pytest.fixture()
def lessons_env(tmp_path: Path, monkeypatch):
    import coordinator_core.learn_lessons_pipeline as pkg

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(pkg, "date", _FixedDate)
    calls: list[tuple[str, list[str]]] = []
    state = {"fail": False}

    def stub(name):
        def leaf(args, repo_root):
            if state["fail"]:
                raise RuntimeError(f"{name} failed")
            calls.append((name, list(args)))
            return {"exit_code": 0}

        return leaf

    for name in ("extract-lessons", "lessons-outbox-drain", "age-sweep-lessons"):
        monkeypatch.setitem(llp_apply._DISPATCH_TABLE, name, stub(name))
    root = tmp_path / "repo"
    (root / "state").mkdir(parents=True)
    (root / "state" / "seed.md").write_text("seed\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root, calls, state


def _since(root: Path) -> str | None:
    args = next(d for d in brief(root, roots=[])["directives"] if d["id"] == "d-extract-lessons")["args"]
    return args[args.index("--since") + 1] if "--since" in args else None


def _lessons_watermark(root: Path) -> Path:
    return root / "state" / "run-watermarks" / "learn-lessons.json"


def test_lessons_second_run_scopes_by_the_committed_watermark_and_stamp_alone_advances_it(lessons_env, tmp_path):
    root, calls, state = lessons_env
    runs_dir = tmp_path / "home" / ".claude" / "tasks"

    assert _since(root) is None
    code, report = llp_apply.apply(root, roots=[])
    assert code == 0, report
    assert _lessons_watermark(root).is_file()
    committed = _lessons_watermark(root).read_bytes()
    assert json.loads(committed)["cursor"] == "2026-11-13"

    # The COMPLETE sentinel would give the same date; removing it proves the watermark drives --since.
    for sentinel in runs_dir.rglob("COMPLETE"):
        sentinel.unlink()
    assert _since(root) == "2026-11-13"
    extract = next(args for name, args in calls if name == "extract-lessons")
    assert "--since" not in extract

    _FixedDate.today_value = _dt.date(2026, 11, 14)
    try:
        state["fail"] = True
        code, _report = llp_apply.apply(root, roots=[])
        assert code != 0
        assert _lessons_watermark(root).read_bytes() == committed
        assert _since(root) == "2026-11-13"

        state["fail"] = False
        calls.clear()
        code, report = llp_apply.apply(root, roots=[])
        assert code == 0, report
        extract = next(args for name, args in calls if name == "extract-lessons")
        assert extract[extract.index("--since") + 1] == "2026-11-13"
        assert json.loads(_lessons_watermark(root).read_bytes())["cursor"] == "2026-11-14"
    finally:
        _FixedDate.today_value = _dt.date(2026, 11, 13)
