"""The reconcile op's git children are bounded and a tripped bound prints a typed line."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import workday_start_step0_reconcile as mod
from coordinator_core.ops.test_workday_start_step0_reconcile import _git, _make_origin_and_clone
from coordinator_core.win_portability import no_console_passthrough_kwargs

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _proc(returncode: int, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["git"], returncode=returncode, stdout=stdout, stderr="")


@pytest.mark.parametrize("hung_step", ["fetch", "merge-base", "merge"])
def test_a_git_step_past_its_bound_prints_a_typed_line_and_exits_1(monkeypatch, capsys, hung_step):
    def fake_run(args, env=None):
        if args[0] == hung_step:
            raise subprocess.TimeoutExpired(["git", *args], mod.GIT_STEP_TIMEOUT_S)
        if args[0] == "merge-base":
            return _proc(1)
        return _proc(0)

    monkeypatch.setattr(mod, "_run", fake_run)
    monkeypatch.setattr(mod, "_current_branch_or_none", lambda: "work/x")

    rc = mod.main([])
    out = capsys.readouterr().out

    assert rc == 1
    assert f"RECONCILE-GIT-TIMEOUT step={hung_step} timeout_s=" in out


def test_every_git_child_carries_a_timeout_and_the_branch_is_not_spawned(tmp_path, capsys, monkeypatch):
    origin, clone = _make_origin_and_clone(tmp_path)
    _git(clone, "checkout", "-q", "-b", "work/testmachine/2026-01-01")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True, **no_console_passthrough_kwargs())
    _git(other, "config", "user.email", "test@example.com")
    _git(other, "config", "user.name", "Test")
    (other / "new.txt").write_text("ahead\n")
    _git(other, "add", "new.txt")
    _git(other, "commit", "-q", "-m", "ahead")
    _git(other, "push", "-q", "origin", "main")

    seen: list[tuple[list[str], object]] = []
    real_run = subprocess.run

    def spy(cmd, *args, **kwargs):
        seen.append((list(cmd), kwargs.get("timeout")))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", spy)
    monkeypatch.chdir(clone)

    rc = mod.main([])
    out = capsys.readouterr().out

    assert rc == 0
    assert "RECONCILED-FF branch=work/testmachine/2026-01-01" in out
    assert seen and all(timeout == mod._timeout_for_step(cmd[1:]) for cmd, timeout in seen)
    assert not any(cmd[1:3] == ["branch", "--show-current"] for cmd, _t in seen)


@pytest.mark.parametrize(
    "head_text,expected",
    [
        ("ref: refs/heads/work/a/b\n", "work/a/b"),
        ("0123456789abcdef0123456789abcdef01234567\n", ""),
        ("ref: refs/remotes/odd\n", None),
    ],
)
def test_current_branch_reads_head_without_git(tmp_path: Path, head_text, expected):
    gitdir = tmp_path / ".git"
    gitdir.mkdir()
    (gitdir / "HEAD").write_text(head_text, encoding="utf-8")
    assert mod._current_branch(tmp_path) == expected
