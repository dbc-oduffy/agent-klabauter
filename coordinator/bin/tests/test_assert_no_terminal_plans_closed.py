"""assert-no-terminal-plans-in-live treats a `closed` plan as terminal, like `abandoned`."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

_SCRIPT = Path(__file__).resolve().parent.parent / "assert-no-terminal-plans-in-live.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("assert_no_terminal_plans_in_live", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _plan(plans: Path, name: str, status: str, body: str = "") -> None:
    plans.joinpath(name).write_text(
        "---\nstatus: %s\n---\n%s\n" % (status, body), encoding="utf-8"
    )


def _run(mod, monkeypatch, tmp_path, holder_status: str) -> int:
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    _plan(plans, "2026-01-01-target.md", "abandoned")
    _plan(plans, "2026-01-02-holder.md", holder_status, "see 2026-01-01-target.md")
    monkeypatch.setattr(mod, "_query_terminal_paths", lambda: ["docs/plans/2026-01-01-target.md"])
    monkeypatch.setattr(mod, "_coordinator_state_root", lambda: None)
    return mod.main(["--root", str(tmp_path)])


def test_closed_is_in_the_shared_terminal_tuple() -> None:
    mod = _load()
    assert "closed" in mod._TERMINAL_PLAN_STATUSES
    assert "abandoned" in mod._TERMINAL_PLAN_STATUSES


def test_closed_plan_is_excluded_from_live_plan_refs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert _run(_load(), monkeypatch, tmp_path, "closed") == 1


def test_abandoned_plan_is_excluded_from_live_plan_refs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert _run(_load(), monkeypatch, tmp_path, "abandoned") == 1


def test_active_plan_still_holds_its_reference(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert _run(_load(), monkeypatch, tmp_path, "active") == 0


@pytest.mark.parametrize("folder", ["", "2026-01"])
def test_a_live_handoff_holds_the_plan_it_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, folder: str) -> None:
    mod = _load()
    assert _run(mod, monkeypatch, tmp_path, "closed") == 1
    handoffs = tmp_path / "state" / "handoffs" / folder
    handoffs.mkdir(parents=True)
    _plan(handoffs, "2026-01-03-live.md", "open", "see 2026-01-01-target.md")
    monkeypatch.setattr(mod, "_coordinator_state_root", lambda: str(tmp_path / "state"))
    assert mod.main(["--root", str(tmp_path)]) == 0
