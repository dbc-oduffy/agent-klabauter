"""A headless Claude child's argv admits Write/Edit on its own declared sidecar dir and report files, nothing broader."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core.codex_runner import workflow
from coordinator_core.ops.dispatch_emit import agent_sidecar

WIN_DRIVE = "C"
WIN_ROOT = WIN_DRIVE +":\\Users\\dev\\repo"
DIR = ".coordinator-local/workflow-sidecars/ask/run-1/reviewer-a/"
PRIOR_DIR = ".coordinator-local/workflow-sidecars/ask/run-1/prior-art/"


class _FakeOs:
    def __init__(self, name: str) -> None:
        self.name = name

    def __getattr__(self, attr):
        return getattr(os, attr)


def _rules(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, flag in enumerate(argv) if flag == "--allowedTools"]


def _prompt(sidecar_dir: str, extra: str = "") -> str:
    return f"Review the plan.{extra}\n\nsidecar_dir: {sidecar_dir}"


@pytest.mark.parametrize("sidecar_dir", [DIR, PRIOR_DIR])
def test_windows_child_admits_its_own_dir_in_each_spelling_and_not_a_sibling(monkeypatch, sidecar_dir):
    monkeypatch.setattr(workflow, "os", _FakeOs("nt"))
    rules = _rules(workflow._sidecar_write_allow({}, _prompt(sidecar_dir), WIN_ROOT))
    fwd = f"C:/Users/dev/repo/{sidecar_dir}**"
    expected = {fwd, fwd.replace("/", "\\"), f"//c/Users/dev/repo/{sidecar_dir}**"}
    assert {r[r.index("(") + 1:-1] for r in rules} == expected
    assert {r.split("(")[0] for r in rules} == {"Write", "Edit"}
    other = DIR if sidecar_dir == PRIOR_DIR else PRIOR_DIR
    assert not any(other in r.replace("\\", "/") for r in rules)
    assert not any(r.endswith(("(**)", "(*)")) or "/**" not in r.replace("\\", "/") for r in rules)


def test_posix_child_gains_only_its_one_form(monkeypatch, tmp_path):
    monkeypatch.setattr(workflow, "os", _FakeOs("posix"))
    rules = _rules(workflow._sidecar_write_allow({}, _prompt(DIR), tmp_path))
    root = str(Path(tmp_path).absolute()).replace("\\", "/")
    base = f"/{root}" if root.startswith("/") else root
    assert rules == [f"Write({base}/{DIR}**)", f"Edit({base}/{DIR}**)"]


def test_declared_report_files_are_admitted_exactly():
    report = ".coordinator-local/subagent-share/dispatch-reports/p/C2.md"
    rules = agent_sidecar.own_write_rules(f"sidecar_path: {report}\n", "/r", windows=False)
    assert rules == [f"Write(//r/{report})", f"Edit(//r/{report})"]


@pytest.mark.parametrize("declared", [
    "sidecar_dir: .coordinator-local/workflow-sidecars/../../x/",
    "sidecar_dir: .coordinator-local/",
    "sidecar_dir: /etc/",
    "sidecar_dir: C:/Windows/",
    "sidecar_dir: .coordinator-local/workflow-sidecars/*/",
    "sidecar_path: ../outside.md",
    "sidecar_path: /abs/outside.md",
    "sidecar_path: docs/*.md",
    "output_path: some/dir/",
])
def test_a_declared_path_that_would_widen_the_grant_is_ignored(declared):
    assert agent_sidecar.own_write_rules(declared + "\n", "/r", windows=False) == []
    assert agent_sidecar.own_write_rules(declared + "\n", "C:/r", windows=True) == []


def test_no_declaration_means_no_rules_and_read_only_gets_none(monkeypatch):
    assert workflow._sidecar_write_allow({}, "no marker here", "/r") == []
    assert workflow._sidecar_write_allow({"read_only": True}, _prompt(DIR), "/r") == []


def test_claude_child_argv_carries_the_rules(monkeypatch, tmp_path):
    monkeypatch.setattr(workflow, "os", _FakeOs("nt"))
    argv = workflow._sidecar_write_allow({"op_id": "dispatch.emit"}, _prompt(DIR), WIN_ROOT)
    assert f"Edit(C:/Users/dev/repo/{DIR}**)" in _rules(argv)
