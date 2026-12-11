"""Pins the SessionStart bytes of the orientation-cache leg: zero when fresh, one line when stale or unverifiable."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.hooks import project_orientation as po

_HEAD_AT_GEN = "abc1234"
_CURRENT = "def5678" + "0" * 33
_FRESH_CACHE = f"---\ngenerated_at: 2020-01-01T00:00:00Z\ngit_head_at_generation: {_HEAD_AT_GEN}\n---\nHELLO\n"


def _leg_bytes(monkeypatch, tmp_path: Path, cache_text: str, current_sha: str) -> str:
    monkeypatch.setattr(po, "settings_home", lambda: tmp_path / "home")
    monkeypatch.setattr(po, "with_age", lambda value: f"AGE({value})")
    monkeypatch.setattr(po, "_sha_boot", lambda repo_root: current_sha)
    monkeypatch.setattr(po, "_head_drift_is_small_boot", lambda *a, **k: False)
    out: list = []
    po._orientation_cache_staleness_banner(out, {}, str(tmp_path), cache_text)
    po._handle_cache_present_boot(out, cache_text)
    return "".join(out)


def test_fresh_cache_emits_zero_bytes(monkeypatch, tmp_path):
    assert _leg_bytes(monkeypatch, tmp_path, _FRESH_CACHE, _HEAD_AT_GEN + "0" * 33) == ""


def test_stale_cache_emits_exactly_one_line(monkeypatch, tmp_path):
    cli = tmp_path / "home" / "bin" / "regenerate-orientation-cache"
    expected = (
        "\n"
        f"── Orientation cache STALE: {_HEAD_AT_GEN}→{_CURRENT[:len(_HEAD_AT_GEN)]} "
        f"(AGE(2020-01-01T00:00:00Z)) — refresh: {cli} --invoker workday-start"
        " · read: orientation.read_cache ──\n"
    )
    got = _leg_bytes(monkeypatch, tmp_path, _FRESH_CACHE, _CURRENT)
    assert got == expected
    assert len(got.strip().splitlines()) == 1


def test_unverifiable_cache_emits_exactly_one_line(monkeypatch, tmp_path):
    cli = tmp_path / "home" / "bin" / "regenerate-orientation-cache"
    expected = (
        "\n"
        f"── Orientation cache freshness UNVERIFIABLE — refresh: {cli} --invoker workday-start"
        " · read: orientation.read_cache ──\n"
    )
    got = _leg_bytes(monkeypatch, tmp_path, "---\ngenerated_at: 2020-01-01T00:00:00Z\n---\nHELLO\n", _CURRENT)
    assert got == expected


def test_cache_present_leg_never_names_path_or_pastes_text(monkeypatch, tmp_path):
    out: list = []
    assert po._handle_cache_present_boot(out, _FRESH_CACHE) is True
    assert out == []
    assert po._handle_cache_present_boot(out, None) is False
