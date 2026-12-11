"""`recovery_checkout_assigned`: a scratch checkout write the run or a live conflict receipt assigns passes the shared verdict."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import run_scratch, warp_live
from coordinator_core.git import reconcile_manifest
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.tui_status.session_status import SessionStatusStore

SID = "11111111-2222-4333-8444-555555555555"
RUN = "ask-20261211T000000-abcdef"
MERGE_HEAD = "a" * 40


@pytest.fixture(autouse=True)
def _tmp_elsewhere(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    other = tmp_path / "_systmp"
    other.mkdir()
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(other))


def _repo(path: Path) -> Path:
    (path / ".git").mkdir(parents=True)
    return path


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A home repo with a staged run RUN bound to SID, and a checkout under a configured scratch root."""
    scratch = tmp_path / "scratch_root"
    scratch.mkdir()
    home = _repo(tmp_path / "home")
    checkout = _repo(scratch / "recovery")
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda self, sid, root: (None, RUN, None) if sid == SID and Path(root) == home else None)
    monkeypatch.setattr(warp_live, "run_is_over", lambda root, run_id: False)
    return {"scratch": scratch, "home": home, "checkout": checkout}


def _stage(home: Path, writes: list[str]) -> None:
    run = home / "scratch" / "warp" / RUN
    run.mkdir(parents=True, exist_ok=True)
    (run / "manifest.json").write_text(json.dumps({"rows": [{"writes": writes}]}))


def _payload(world: dict) -> dict:
    return {"cwd": str(world["checkout"]), "session_id": SID, "env": {"CLAUDE_PROJECT_DIR": str(world["home"])}}


def _assigned(world: dict, rel: str) -> bool:
    return leaf.recovery_checkout_assigned(str(world["checkout"] / rel), _payload(world))


def test_plan_assigned_write_in_scratch_checkout_passes(world: dict) -> None:
    _stage(world["home"], ["src/assigned.py"])
    assert _assigned(world, "src/assigned.py")


def test_unassigned_path_in_scratch_checkout_is_judged(world: dict) -> None:
    _stage(world["home"], ["src/assigned.py"])
    assert not _assigned(world, "src/other.py")


def test_key_unset_exempts_nothing(world: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(world["home"], ["src/assigned.py"])
    monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV)
    monkeypatch.setattr(run_scratch, "configured", lambda key: None)
    assert not _assigned(world, "src/assigned.py")


def test_checkout_outside_scratch_root_exempts_nothing(world: dict, tmp_path: Path) -> None:
    _stage(world["home"], ["src/assigned.py"])
    elsewhere = _repo(tmp_path / "elsewhere")
    assert not leaf.recovery_checkout_assigned(str(elsewhere / "src" / "assigned.py"), _payload(world))


def test_ended_run_assigns_nothing(world: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(world["home"], ["src/assigned.py"])
    monkeypatch.setattr(warp_live, "run_is_over", lambda root, run_id: True)
    assert not _assigned(world, "src/assigned.py")


def test_unbound_session_assigns_nothing(world: dict) -> None:
    _stage(world["home"], ["src/assigned.py"])
    payload = {**_payload(world), "session_id": "99999999-2222-4333-8444-555555555555"}
    assert not leaf.recovery_checkout_assigned(str(world["checkout"] / "src" / "assigned.py"), payload)


def test_missing_manifest_exempts_nothing(world: dict) -> None:
    assert not _assigned(world, "src/assigned.py")


@pytest.mark.parametrize(
    "entry", ["/abs/assigned.py", "\\abs\\assigned.py", "C:/abs/assigned.py", "C:abs.py", "../assigned.py", "a/../../b.py"]
)
def test_absolute_or_parent_writes_entries_exempt_nothing(world: dict, entry: str) -> None:
    assert not leaf._writes_entry_safe(entry)
    _stage(world["home"], [entry])
    assert not leaf.recovery_checkout_assigned(str(world["checkout"] / "assigned.py"), _payload(world))
    assert not leaf.recovery_checkout_assigned(str(world["checkout"] / "abs" / "assigned.py"), _payload(world))


def test_relative_entries_are_safe() -> None:
    assert leaf._writes_entry_safe("src/a.py") and leaf._writes_entry_safe("a..b/c.py")


def _bind_conflict(checkout: Path, paths: list[str]) -> None:
    (checkout / ".git" / "MERGE_HEAD").write_text(MERGE_HEAD + "\n")
    reconcile_manifest.write(checkout, merge_head=MERGE_HEAD, branch="main", paths=paths)


def test_live_conflict_receipt_path_passes_and_only_it(world: dict) -> None:
    _bind_conflict(world["checkout"], ["pkg/conflicted.py"])
    assert _assigned(world, "pkg/conflicted.py")
    assert not _assigned(world, "pkg/clean.py")


def test_receipt_voids_when_merge_head_changes(world: dict) -> None:
    _bind_conflict(world["checkout"], ["pkg/conflicted.py"])
    (world["checkout"] / ".git" / "MERGE_HEAD").unlink()
    assert not _assigned(world, "pkg/conflicted.py")


def test_receipt_outside_scratch_root_exempts_nothing(world: dict, tmp_path: Path) -> None:
    other = _repo(tmp_path / "other")
    _bind_conflict(other, ["pkg/conflicted.py"])
    assert not leaf.recovery_checkout_assigned(str(other / "pkg" / "conflicted.py"), _payload(world))


def test_shell_write_budget_skips_the_lane_for_an_assigned_path(world: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(world["home"], ["src/assigned.py"])
    reached: list[str] = []
    monkeypatch.setattr(leaf, "_budget_core", lambda payload, sid, path, project, shell=False: (reached.append(path) or (True, {"deny": 1})))
    monkeypatch.setattr(leaf, "_outside_session_repo", lambda payload, path: False)
    monkeypatch.setattr(_em_post_fire, "fired", lambda sid, root: False)
    payload = _payload(world)
    assigned = str(world["checkout"] / "src" / "assigned.py")
    other = str(world["checkout"] / "src" / "other.py")
    assert leaf.shell_write_budget(payload, SID, assigned, "x", None) is None
    assert reached == []
    assert leaf.shell_write_budget(payload, SID, other, "x", None) == {"deny": 1}
    assert reached == [other]


def test_advised_deny_envelope_admits_only_assigned_paths(world: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import xs_lane_budget as xlb

    _stage(world["home"], ["src/assigned.py"])
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(world["home"]))
    monkeypatch.setattr(xlb, "read_lane", lambda root, sid: {})
    monkeypatch.setattr(xlb, "is_advised", lambda rec: True)
    monkeypatch.setattr(_em_post_fire, "fired", lambda sid, root: False)
    monkeypatch.setattr(_em_post_fire, "is_product_path", lambda p, root, sid: True)
    monkeypatch.setattr(leaf, "apply_guard_level", lambda name, env, **kw: env)
    root = str(world["checkout"])
    assert leaf.advised_deny_envelope(root, SID, (str(world["checkout"] / "src" / "assigned.py"),)) is None
    assert leaf.advised_deny_envelope(root, SID, (str(world["checkout"] / "src" / "other.py"),)) is not None


def test_hand_write_deny_admits_assigned_path_and_judges_the_rest(world: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(world["home"], ["src/assigned.py"])
    reached: list[str] = []
    monkeypatch.setattr(_em_post_fire, "hand_work_admitted", lambda root, sid, cwd: reached.append("judged") or True)
    payload = _payload(world)
    assert leaf.hand_write_deny(payload, SID, str(world["checkout"] / "src" / "assigned.py")) is None
    assert reached == []
    assert leaf.hand_write_deny(payload, SID, str(world["checkout"] / "src" / "other.py")) is None
    assert reached == ["judged"]
