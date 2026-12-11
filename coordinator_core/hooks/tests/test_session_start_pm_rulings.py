"""Pins the session-start bytes the PM-rulings source contributes."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from coordinator_core.hooks import session_start_pm_rulings as mod
from coordinator_core.hooks import sessionstart_dispatch as sd

_SECRET_TEXT = "RULING-TEXT-MUST-NOT-LEAK"


def _repo(tmp_path: Path, name: str, scopes: "list[list[str]]", status: str = "accepted") -> Path:
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    reg = root / "state" / "pm-rulings"
    reg.mkdir(parents=True)
    for i, scope in enumerate(scopes):
        body = "\n".join(
            [
                f"id: r{i}",
                "pm_turn: some/sizing.yaml R1",
                "scope:",
                *[f"  - {s}" for s in scope],
                f"text: {_SECRET_TEXT}",
                f"status: {status}",
                "recorded: '2026-12-01'",
            ]
        )
        (reg / f"r{i}.yaml").write_text(body + "\n", encoding="utf-8")
    return root


def test_zero_bytes_when_no_ruling_applies(tmp_path: Path) -> None:
    root = _repo(tmp_path, "alpha", [["unrelated topic"]])
    assert mod.pm_rulings_line(root) is None


def test_zero_bytes_with_empty_register(tmp_path: Path) -> None:
    root = _repo(tmp_path, "alpha", [])
    assert mod.pm_rulings_line(root) is None


def test_zero_bytes_for_superseded_match(tmp_path: Path) -> None:
    root = _repo(tmp_path, "alpha", [["alpha"]], status="superseded")
    assert mod.pm_rulings_line(root) is None


def test_zero_bytes_without_repo_root() -> None:
    assert mod.pm_rulings_line(None) is None


def test_one_line_naming_count_and_op(tmp_path: Path) -> None:
    root = _repo(tmp_path, "alpha", [["alpha"], ["Alpha"], ["other"]])
    line = mod.pm_rulings_line(root)
    assert line is not None
    assert "\n" not in line
    assert "2" in line and "rulings.index" in line
    assert _SECRET_TEXT not in line


def _dispatch(payload: dict) -> str:
    result = asyncio.run(sd._handler({"payload": payload}))
    return result.get("hookSpecificOutput", {}).get("additionalContext", "")


@pytest.fixture
def quiet_legs(monkeypatch):
    for _k, _s, fn_name in sd._LEGS:
        monkeypatch.setattr(sd, fn_name, lambda payload: None)
    monkeypatch.setattr(sd, "_leg_owed_legs", lambda payload: None)
    monkeypatch.setattr(sd, "_leg_paused_runs", lambda payload: None)


def test_dispatch_contributes_zero_bytes_when_nothing_applies(tmp_path: Path, quiet_legs) -> None:
    root = _repo(tmp_path, "alpha", [["unrelated"]])
    assert _dispatch({"source": "startup", "cwd": str(root)}) == ""


def test_dispatch_contributes_exactly_the_one_line(tmp_path: Path, quiet_legs) -> None:
    root = _repo(tmp_path, "alpha", [["alpha"]])
    ctx = _dispatch({"source": "startup", "cwd": str(root)})
    assert ctx.endswith(mod.pm_rulings_line(root))
    assert "\n" not in ctx
    assert len(ctx.encode("utf-8")) < 200
    assert _SECRET_TEXT not in ctx


def test_dispatch_skips_resume_source(tmp_path: Path, quiet_legs) -> None:
    root = _repo(tmp_path, "alpha", [["alpha"]])
    assert _dispatch({"source": "resume", "cwd": str(root)}) == ""
