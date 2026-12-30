"""The preview names what the sweep would start, by the sweep's own checks, and leaves every byte as it was."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core._settings_home import settings_home
from coordinator_core.ask_spool.tests.test_minted_never_launched import _ask
from coordinator_core.ops.dispatch_emit import auto_resume_gate, auto_resume_preview
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

pytestmark = pytest.mark.auto_resume_live


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(auto_resume_gate, "assumed_since", None)
    path = tmp_path / "quiet"
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    return path


def _files(root: Path) -> dict:
    return {str(p): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else b"") for p in root.rglob("*")}


def _switched_on(at: float) -> None:
    path = settings_home().joinpath(*auto_resume_gate.SINCE_PARTS)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))}), encoding="utf-8")


def test_a_run_from_before_and_a_held_one_stay_and_a_new_one_would_start(repo, tmp_path, capsys):
    now = time.time()
    _switched_on(now - 5000)
    old, held = _ask(repo, 1), _ask(repo, 2)
    (repo / RECORD_DIR_ROOT / held / "held.json").write_text("{}", encoding="utf-8")
    new = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(now - 1000))}-0000aa"
    (repo / RECORD_DIR_ROOT / _ask(repo, 3)).rename(repo / RECORD_DIR_ROOT / new)
    (repo / "scratch/warp/ask-20261120T100003-000003.workflow.mjs").rename(repo / f"scratch/warp/{new}.workflow.mjs")
    for name in (old, held, new):
        os.utime(repo / RECORD_DIR_ROOT / name, (now - 1000, now - 1000))
    before = _files(tmp_path)
    assert auto_resume_preview.main(["--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert _files(tmp_path) == before
    lines = {name: next(line for line in out.splitlines() if name in line) for name in (old, held, new)}
    assert "START" in lines[new] and "total: 1 would start" in out
    assert auto_resume_gate.OLD_CAUSE in lines[old] and "it is held" in lines[held]


def test_a_box_not_switched_on_starts_nothing_and_gets_no_moment_written(repo, tmp_path, capsys):
    run = _ask(repo)
    os.utime(repo / RECORD_DIR_ROOT / run, (time.time() - 1000,) * 2)
    before = _files(tmp_path)
    auto_resume_preview.main(["--repo", str(repo)])
    assert _files(tmp_path) == before and "total: 0 would start" in capsys.readouterr().out


def test_an_excluded_repo_is_not_opened(repo, capsys, monkeypatch):
    monkeypatch.setattr(auto_resume_preview, "rows", lambda *_: pytest.fail("opened"))
    auto_resume_preview.main(["--repo", str(repo), "--exclude", "QUIET"])
    assert "skipped" in capsys.readouterr().out
