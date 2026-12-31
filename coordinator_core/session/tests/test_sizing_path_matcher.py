"""The shared sizing-path matcher accepts both layouts, and no other
coordinator_core module re-declares the pattern."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from coordinator_core.session import record_homes

_REPO = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    "path",
    [
        "state/sizings/x.yaml",
        "state/sizings/x.yml",
        "state/sizings/2026-12/x.yaml",
        "state/sizings/2026-12/x.yml",
        "state\\sizings\\2026-12\\x.yaml",
        "state\\sizings\\x.yaml",
    ],
)
def test_accepts_flat_and_month_layout(path):
    assert record_homes.is_sizing_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "state/sizings/a/b/x.yaml",
        "state/sizings/notamonth/x.yaml",
        "state/sizings/x.md",
        "state/sizings/2026-12/x.md",
        "state/sizings/2026-12/",
        "state/handoffs/2026-12/x.yaml",
        "/abs/state/sizings/2026-12/x.yaml",
    ],
)
def test_rejects_other_shapes(path):
    assert not record_homes.is_sizing_path(path)


def test_anywhere_accepts_absolute_and_case():
    assert record_homes.is_sizing_path("/abs/state/sizings/2026-12/X.YAML", anywhere=True)
    assert record_homes.is_sizing_path("C:\\r\\State\\Sizings\\x.yaml", anywhere=True)
    assert not record_homes.is_sizing_path("/abs/state/sizings/a/b/x.yaml", anywhere=True)
    assert not record_homes.is_sizing_path("/abs/state/sizings/notamonth/x.yaml", anywhere=True)


def test_no_module_redeclares_the_sizing_pattern():
    flat = "state/sizings/" + "[^/]+"
    spelled = re.compile(r"sizings/(?:\(|\[\^)")
    assign = re.compile(r"^\s*_SIZING_PATH_RE\s*=", re.MULTILINE)
    out = subprocess.run(
        ["git", "ls-files", "--", "coordinator_core/*.py"],
        cwd=_REPO, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.split()
    offenders = []
    for rel in out:
        if rel in (
            "coordinator_core/session/record_homes.py",
            "coordinator_core/session/tests/test_sizing_path_matcher.py",
        ):
            continue
        p = _REPO / rel
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if flat in text or assign.search(text) or spelled.search(text):
            offenders.append(rel)
    assert not offenders, f"use record_homes.is_sizing_path instead: {offenders}"
