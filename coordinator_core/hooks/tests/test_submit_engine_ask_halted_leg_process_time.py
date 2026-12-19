"""The `halted` leg of a {sizing} submit answers inside the brightline on a repo holding many sibling halted runs.

Drives `hooks.submit_engine_ask.evaluate` at default arguments for a `{sizing}` refire on a tmp repo seeded with many
halted `warp-<stem>-*` and `ask-*` runs of the sizing plus unrelated halted runs, and asserts the recorded `halted` leg
and the `halted_run_to_resume` call's process time stay under 500ms.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.hooks.tests.test_submit_engine_ask_real_emit import repo  # noqa: F401 -- fixture
from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BRIGHTLINE_S = 0.5
_STEM = "2026-10-13-real-emit"
_OTHER = "state/sizings/2026-10-13-other.yaml"
_SIBLING_WARP = 60
_SIBLING_ASK = 60
_UNRELATED = 1500


def _stamp(n: int) -> str:
    return f"20261001T{n // 3600 % 24:02d}{n // 60 % 60:02d}{n % 60:02d}-{n:06x}"


def _seed(root: Path) -> list[str]:
    """Halted sibling runs of the sizing (warp and ask) and many unrelated halted runs; returns the sibling ids."""
    base = root / RECORD_DIR_ROOT
    siblings: list[str] = []
    for n in range(_SIBLING_WARP):
        d = base / f"warp-{_STEM}-{_stamp(n)}"
        d.mkdir(parents=True)
        hr.mark_halted(d, real.REL, {"halted": "x", "sizing_rel": real.REL})
        siblings.append(d.name)
    for n in range(_SIBLING_ASK):
        d = base / f"ask-{_stamp(10_000 + n)}"
        d.mkdir(parents=True)
        hr.mark_halted(d, real.REL, {"halted": "x", "sizing_rel": real.REL})
        siblings.append(d.name)
    for n in range(_UNRELATED):
        d = base / f"ask-{_stamp(20_000 + n)}"
        d.mkdir(parents=True)
        (d / hr.HALTED_FILE).write_text(json.dumps({"status": "halted", "halted": "x", "sizing_rel": _OTHER}), encoding="utf-8")
    return siblings


def _answer(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, list, list]:
    """`(envelope, legs, lookup_process_s)` of one default-argument evaluate of a {sizing} refire."""
    legs: list = []
    lookups: list = []
    note_leg = mod._note_leg

    def record(name: str, started: float) -> None:
        legs.append((name, time.monotonic() - started))
        note_leg(name, started)

    real_lookup = hr.halted_run_to_resume

    def timed_lookup(*args, **kwargs):
        cpu0 = time.process_time()
        try:
            return real_lookup(*args, **kwargs)
        finally:
            lookups.append(time.process_time() - cpu0)

    monkeypatch.setattr(mod, "_note_leg", record)
    monkeypatch.setattr(hr, "halted_run_to_resume", timed_lookup)
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda r, p, run_id: True)
    envelope = mod.evaluate(real._payload(root, {"sizing": real.REL}))
    return envelope, legs, lookups


def test_the_halted_leg_is_inside_the_brightline_with_many_sibling_halts(repo, monkeypatch):  # noqa: F811
    real._put_sizing(repo)
    siblings = _seed(repo)
    assert len(siblings) == _SIBLING_WARP + _SIBLING_ASK

    envelope, legs, lookups = _answer(repo, monkeypatch)

    halted = [spent for name, spent in legs if name == "halted"]
    assert halted, legs  # the lookup ran on the answer path and was timed
    assert lookups, "halted_run_to_resume was never called through evaluate"
    assert max(halted) <= _BRIGHTLINE_S, f"halted leg {max(halted):.3f}s, legs {legs}"
    assert max(lookups) <= _BRIGHTLINE_S, f"halted_run_to_resume process time {max(lookups):.3f}s"
    assert envelope["hookSpecificOutput"].get("permissionDecision") != "deny", envelope


def test_the_lookup_still_resolves_one_of_the_sibling_halts(repo):  # noqa: F811
    """The other side of the decision: the cut keeps resolving a sibling halt, never None."""
    real._put_sizing(repo)
    siblings = _seed(repo)
    found = hr.halted_run_to_resume(repo, real.REL)
    assert found in siblings, found


def _aged(path: Path) -> None:
    import os

    old = time.time() - 60
    os.utime(path, (old, old))


@pytest.fixture
def _clean_listings():
    hr._LISTINGS.clear()
    yield
    hr._LISTINGS.clear()


def test_an_aged_root_listing_is_cached_and_answers_by_prefix(tmp_path, _clean_listings):
    for name in ("warp-a-1", "warp-a-2", "warp-b-1", "ask-1"):
        (tmp_path / name).mkdir()
    _aged(tmp_path)
    assert hr._dir_names_with_prefix(tmp_path, "warp-a-") == ["warp-a-1", "warp-a-2"]
    assert str(tmp_path) in hr._LISTINGS
    assert hr._dir_names_with_prefix(tmp_path, "warp-b-") == ["warp-b-1"]
    assert hr._dir_names_with_prefix(tmp_path, "zzz-") == []


def test_a_root_mtime_change_invalidates_the_cached_listing(tmp_path, _clean_listings):
    (tmp_path / "warp-a-1").mkdir()
    _aged(tmp_path)
    assert hr._dir_names_with_prefix(tmp_path, "warp-a-") == ["warp-a-1"]
    (tmp_path / "warp-a-2").mkdir()
    _aged(tmp_path)
    import os

    os.utime(tmp_path, (time.time() - 30, time.time() - 30))
    assert hr._dir_names_with_prefix(tmp_path, "warp-a-") == ["warp-a-1", "warp-a-2"]


def test_a_freshly_modified_root_is_not_cached(tmp_path, _clean_listings):
    (tmp_path / "warp-a-1").mkdir()
    assert hr._dir_names_with_prefix(tmp_path, "warp-a-") == ["warp-a-1"]
    assert str(tmp_path) not in hr._LISTINGS
    (tmp_path / "warp-a-2").mkdir()
    assert hr._dir_names_with_prefix(tmp_path, "warp-a-") == ["warp-a-1", "warp-a-2"]


def test_the_listing_cache_is_capped_and_an_unreadable_root_is_none(tmp_path, _clean_listings):
    for i in range(hr._LISTINGS_CAP + 2):
        root = tmp_path / f"r{i}"
        root.mkdir()
        (root / "warp-a-1").mkdir()
        _aged(root)
        assert hr._dir_names_with_prefix(root, "warp-a-") == ["warp-a-1"]
        assert len(hr._LISTINGS) <= hr._LISTINGS_CAP
    assert hr._dir_names_with_prefix(tmp_path / "missing", "warp-") is None
