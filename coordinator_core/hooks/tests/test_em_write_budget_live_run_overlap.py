"""`hand_write_deny`'s live-run branch denies only when a live run of the session declares the judged path."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.hooks import _em_write_budget as hook
from coordinator_core.hooks.tests.test_em_write_budget_sizing_attribution import (  # noqa: F401
    OWN,
    SID,
    _payload,
    _sizing,
    _touch,
    root,
)

RUN = "ask-20261210T000000-aaaaaa"
OTHER_RUN = "ask-20261210T000001-bbbbbb"


def _stage(root: Path, run_id: str, writes: list[str]) -> None:
    run = root / "scratch" / "warp" / run_id
    run.mkdir(parents=True, exist_ok=True)
    (run / "manifest.json").write_text(json.dumps({"rows": [{"writes": writes}]}))


@pytest.fixture
def live(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The session minted OWN, its run RUN is live, and RUN has staged no manifest yet."""
    _sizing(root, OWN)
    _touch(root, OWN)
    run = root / "state" / "warp" / RUN
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"sizing_rel": OWN}))
    monkeypatch.setattr(warp_live, "live_run_for_sizing", lambda repo, rel, **kw: RUN if rel == OWN else None)
    return root


def _verdict(root: Path, rel: str) -> dict | None:
    return hook.hand_write_deny(_payload(root), SID, str(root / rel))


def _decision(envelope: dict | None) -> str | None:
    return ((envelope or {}).get("hookSpecificOutput") or {}).get("permissionDecision")


def _warned(envelope: dict | None) -> bool:
    """The would-be deny, let through and logged: an EM hand write is nagged, never denied."""
    return bool(envelope) and envelope.get("guardLevel") == "log" and _decision(envelope) == "allow"


def _context(envelope: dict | None) -> str:
    return ((envelope or {}).get("hookSpecificOutput") or {}).get("additionalContext") or ""


def test_a_write_the_live_run_declares_is_warned_about(live: Path) -> None:
    _stage(live, RUN, ["src/fold_merge.py", "src/other.py"])
    out = _verdict(live, "src/fold_merge.py")
    assert _warned(out)
    text = _context(out)
    assert "Its engine run is live and declares this path" in text and RUN in text
    assert "Judged write: src/fold_merge.py." in text


def test_a_write_under_a_declared_directory_is_warned_about(live: Path) -> None:
    _stage(live, RUN, ["src"])
    assert _warned(_verdict(live, "src/fold_merge.py"))


def test_a_write_the_live_run_does_not_declare_is_an_advisory_not_a_deny(live: Path) -> None:
    _stage(live, RUN, ["src/other.py"])
    out = _verdict(live, "src/fold_merge.py")
    assert out is not None and _decision(out) is None
    assert RUN in _context(out) and "src/fold_merge.py" in _context(out) and "allowed" in _context(out)


def test_a_run_that_staged_no_manifest_advises_and_says_its_writes_were_unreadable(live: Path) -> None:
    out = _verdict(live, "src/fold_merge.py")
    assert _decision(out) is None
    assert "could not be read" in _context(out)


def test_a_corrupt_manifest_advises_never_denies(live: Path) -> None:
    run = live / "scratch" / "warp" / RUN
    run.mkdir(parents=True)
    (run / "manifest.json").write_text("{not json")
    assert _decision(_verdict(live, "src/fold_merge.py")) is None


def test_with_many_live_runs_only_the_declaring_one_warns(live: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    second = "state/sizings/2026-12/2026-12-08-second-bbbbbb.yaml"
    _sizing(live, second)
    _touch(live, second)
    (live / "state" / "warp" / OTHER_RUN).mkdir(parents=True)
    (live / "state" / "warp" / OTHER_RUN / "run.json").write_text(json.dumps({"sizing_rel": second}))
    monkeypatch.setattr(
        warp_live, "live_run_for_sizing", lambda repo, rel, **kw: {OWN: RUN, second: OTHER_RUN}.get(rel)
    )
    _stage(live, RUN, ["src/other.py"])
    _stage(live, OTHER_RUN, ["src/fold_merge.py"])
    out = _verdict(live, "src/fold_merge.py")
    assert _warned(out) and OTHER_RUN in str(out) and RUN not in str(out)
    assert _decision(_verdict(live, "src/unrelated.py")) is None


def test_touched_sizings_that_resolve_to_no_live_run_advise_never_deny(live: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(warp_live, "live_run_for_sizing", lambda repo, rel, **kw: None)
    _stage(live, RUN, ["src/fold_merge.py"])
    out = _verdict(live, "src/fold_merge.py")
    assert out is not None and _decision(out) is None
    assert "cannot tell" in _context(out) and "src/fold_merge.py" in _context(out)


def test_a_live_run_lookup_that_raises_advises_never_denies_and_a_raising_matcher_admits(live: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise OSError("record unreadable")

    monkeypatch.setattr(warp_live, "live_run_for_sizing", boom)
    out = _verdict(live, "src/fold_merge.py")
    assert out is not None and _decision(out) is None and "cannot tell" in _context(out)
    monkeypatch.setattr(hook, "_declaring_runs", boom)
    _stage(live, RUN, ["src/other.py"])
    monkeypatch.setattr(warp_live, "live_run_for_sizing", lambda repo, rel, **kw: RUN)
    assert _verdict(live, "src/fold_merge.py") is None


def test_the_unfired_branch_still_warns(root: Path) -> None:
    _sizing(root, OWN)
    _touch(root, OWN)
    out = _verdict(root, "src/fold_merge.py")
    assert _warned(out) and "its engine run has not fired" in _context(out)
