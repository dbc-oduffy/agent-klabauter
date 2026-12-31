"""End to end: distill.scope offers a run, a harvest commit logs it, and
`coordinator_core.invoke distill.apply_disposal` leaves a shell and one ask-index row."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.distill import manifest_schema as _schema
from coordinator_core.testing import git_setup
from coordinator_core.distill.run_shell import SHELL_MARK
from coordinator_core.ops.distill_scope import compute_scope
from coordinator_core.ops.distill_stamp_disposal import manifest_path_for_run
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_LANDED = "warp-2026-07-01-landed-20260701T100000"
_UNLOGGED = "warp-2026-07-01-unlogged-20260701T110000"
_LIVE = "warp-2026-07-01-live-20260701T120000"
_PARKED = "warp-2026-07-01-parked-20260701T130000"
_HALTED = "warp-2026-07-01-halted-20260701T140000"
_DIRTY = "warp-2026-07-01-dirty-20260701T150000"
_UNTOUCHED = (_UNLOGGED, _LIVE, _PARKED, _HALTED, _DIRTY)
_SIZING = "state/sizings/2026-07/landed.yaml"
_WIKI_PAGE = "docs/wiki/landed-run.md"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


_LONG = "keep every word of this requirement " * 20 + "to the very end"
_REVISION = "also do the late thing"


def _requirements(run: str) -> str:
    return (
        f"## R1 (pm)\n> words for {run}\n\n## R2 (ask)\n> {_LONG}\n\n"
        f"## R3 (revision, 2026-07-01T00:00:00Z)\n> {_REVISION}\n"
    )


def _mkrun(root: Path, run: str, *, outcome: bool = True, halted: str | None = None) -> None:
    base = f"state/warp/{run}"
    _write(root, f"{base}/ask.md", f"Ship the thing for {run}\n")
    _write(root, f"{base}/requirements.md", _requirements(run))
    _write(root, f"{base}/run.json", json.dumps({"sizing_rel": _SIZING}))
    if outcome:
        _write(root, f"{base}/run-outcome.json", "{}")
        _write(root, f"{base}/run-stage.json", json.dumps({"stage": "landed"}))
    if halted:
        _write(root, f"{base}/halted.json", json.dumps({"halted": halted}))


def _snapshot(root: Path, run: str) -> dict[str, bytes]:
    base = root / "state/warp" / run
    return {p.name: p.read_bytes() for p in base.iterdir() if p.name != "distill-record.md"}


def _build(root: Path) -> None:
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _write(root, ".gitignore", "distill-record.md\n/state/scratch/\n")
    _mkrun(root, _LANDED)
    edit = {"path": ".gitignore", "kind": "write", "old": "", "new": "distill-record.md\n/state/scratch/\n"}
    _write(root, f"state/warp/{_LANDED}/own-edits.jsonl", json.dumps(edit) + "\n")
    _mkrun(root, _UNLOGGED)
    _mkrun(root, _LIVE, outcome=False)
    _mkrun(root, _PARKED, halted="parked")
    _mkrun(root, _HALTED, halted="blocked")
    _mkrun(root, _DIRTY)
    _git(root, "add", "--", ".gitignore", "state/warp")
    _git(root, "commit", "-q", "-m", "runs")
    _write(root, f"state/warp/{_DIRTY}/requirements.md", "## R1 (pm)\n> edited, not committed\n")


def _sections(record: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for block in record.split("\n## ")[1:]:
        title, _, body = block.partition("\n")
        out[title.strip()] = body.strip()
    return out


def test_apply_disposal_shells_the_consumed_run_and_indexes_it(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _build(root)

    scoped = compute_scope(root, run_id="scope-run", admit=True)
    record_rel = f"state/warp/{_LANDED}/distill-record.md"
    assert record_rel in json.dumps(scoped.manifest, default=str)
    sections = _sections((root / record_rel).read_text(encoding="utf-8"))

    for words in (_LONG, _REVISION):
        assert f"> {words}\n" in (root / record_rel).read_text(encoding="utf-8")

    _write(root, _WIKI_PAGE, f"# Landed\n\n{sections['Asked']}\n\n{sections.get('Outcome', '')}\n")
    log_rows = "".join(
        f"- state/warp/{run}/distill-record.md -> DISTILLED, {_WIKI_PAGE} (run: h1)\n"
        for run in (_LANDED, _HALTED, _DIRTY)
    )
    _write(root, "state/distillation-log.md", f"## Run h1\n{log_rows}")
    _git(root, "add", "--", _WIKI_PAGE, "state/distillation-log.md")
    _git(root, "commit", "-q", "-m", "harvest")
    harvest = _git(root, "rev-parse", "HEAD")
    assert f"Ship the thing for {_LANDED}" in (root / _WIKI_PAGE).read_text(encoding="utf-8")

    manifest = _schema.make_disposal_manifest("e2e-run", [], _schema.make_scan_stats(0, 0, 0))
    manifest = _schema.apply_stamp(
        manifest, by="opus-em", at="2026-07-23T10:00:00Z",
        sha=_schema.compute_manifest_sha(manifest), note="Reviewed and cleared.",
    )
    manifest_path = manifest_path_for_run(root, "e2e-run")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    before = {run: _snapshot(root, run) for run in _UNTOUCHED}
    params = json.dumps({"run_id": "e2e-run", "harvest_committed_sha": harvest})
    env = {**os.environ, "PYTHONPATH": str(_REPO_ROOT)}
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "distill.apply_disposal", params,
         "--repo", str(root)],
        cwd=_REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    reply = json.loads(proc.stdout)
    cleanup = reply.get("result", reply)["warp_cleanup"]
    assert cleanup["shelled"] == [_LANDED], cleanup

    shell = (root / f"state/warp/{_LANDED}/requirements.md").read_text(encoding="utf-8")
    assert shell.startswith(SHELL_MARK)
    for fact in (_LANDED, "2026-07-01", _SIZING, "- outcome: ", _WIKI_PAGE):
        assert fact in shell
    assert (root / f"state/warp/{_LANDED}/ask.md").read_text(encoding="utf-8") == f"Ship the thing for {_LANDED}\n"

    index = root / "state/records/ask-index/2026-07/2026-07-01.md"
    rows = [ln for ln in index.read_text(encoding="utf-8").splitlines() if ln.startswith("| ")]
    assert len(rows) == 1 and rows[0].startswith(f"| {_LANDED} |")
    for run in _UNTOUCHED:
        assert _snapshot(root, run) == before[run], run
    assert _git(root, "status", "--porcelain", "--", "state/records", f"state/warp/{_LANDED}") == ""
