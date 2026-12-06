"""The persisted ignore record and its consultation by `watch.until_event` and the watch CLI."""

from __future__ import annotations

import io
from pathlib import Path
from unittest import mock

import pytest

from coordinator_core.group_em import watch, watch_ignore


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setattr(watch_ignore, "settings_home", lambda: home)
    return home


def _run_until_event(tmp_path: Path, ticks: list[list[str]], batch_seconds: float = 0.0):
    """Drive the real until_event over scripted tick output; return (rc, emitted lines, tick count)."""
    feed = iter(ticks)
    seen = {"n": 0}

    def fake_tick(repo_root, stream=None, **_k):
        seen["n"] += 1
        for line in next(feed):
            print(line, file=stream)
        return 0

    out = io.StringIO()
    with mock.patch.object(watch, "tick_once", side_effect=fake_tick), mock.patch.object(
        watch, "kick_remote_refresh"
    ), mock.patch.object(watch, "kick_admission_drain"), mock.patch.object(
        watch, "kick_fleet_refresh"
    ), mock.patch.object(watch, "_saturation_between_ticks", return_value=[]):
        rc = watch.until_event(
            str(tmp_path),
            stream=out,
            tick_interval_seconds=30.0,
            sleep_fn=lambda _s: None,
            max_iterations=len(ticks),
            batch_seconds=batch_seconds,
        )
    return rc, [ln for ln in out.getvalue().splitlines() if ln.strip()], seen["n"]


NOISE = "GONE session=vibe-3 absent from this repo's roster"
REAL = "PARKED session=peer-1 idle"


def test_a_pattern_entry_keeps_the_wait_going_and_only_the_real_line_is_emitted(tmp_path: Path) -> None:
    watch_ignore.add_ignore("pattern", r"^GONE session=vibe-", "known noise")
    rc, lines, ticks = _run_until_event(tmp_path, [[NOISE], [NOISE], [NOISE, REAL]])
    assert rc == 0
    assert lines == [REAL]
    assert ticks == 3


def test_without_an_entry_the_same_line_ends_the_wait(tmp_path: Path) -> None:
    rc, lines, ticks = _run_until_event(tmp_path, [[NOISE], [REAL]])
    assert lines == [NOISE]
    assert ticks == 1


def test_a_box_entry_silences_link_down_and_gone_for_that_box_only(tmp_path: Path) -> None:
    watch_ignore.add_ignore("box", "Gipsy", "powered off on purpose")
    down = "LINK-DOWN Gipsy: ssh timed out"
    gone = "GONE session=peer-9 on gipsy"
    other = "LINK-DOWN GipsyTwo: ssh timed out"
    rc, lines, ticks = _run_until_event(tmp_path, [[down], [gone], [other]])
    assert lines == [other]
    assert ticks == 3


def test_an_expired_entry_no_longer_suppresses(tmp_path: Path) -> None:
    watch_ignore.add_ignore("pattern", "GONE", "noise", ttl_s=60, now=1_000.0)
    assert watch_ignore.filter_lines([NOISE], now=1_030.0) == []
    assert watch_ignore.filter_lines([NOISE], now=1_061.0) == [NOISE]
    assert watch_ignore.read_ignores(now=1_061.0) == []


def test_the_ttl_is_capped(tmp_path: Path) -> None:
    entry = watch_ignore.add_ignore("box", "Gipsy", "off", ttl_s=10**9, now=0.0)
    assert entry.expires_at == watch_ignore.MAX_IGNORE_TTL_S


@pytest.mark.parametrize("content", ["not json", "{}", '[{"kind": "pattern"}]', '["x", 3, null]', ""])
def test_a_missing_or_corrupt_record_ignores_nothing(content: str) -> None:
    assert watch_ignore.filter_lines([NOISE]) == [NOISE]
    path = watch_ignore._ignore_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    assert watch_ignore.filter_lines([NOISE]) == [NOISE]


def test_a_bad_entry_does_not_spoil_a_good_one() -> None:
    path = watch_ignore._ignore_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[{"kind":"pattern","value":"(","reason":"","added_at":0,"expires_at":9e12},'
        '{"kind":"pattern","value":"GONE","reason":"","added_at":0,"expires_at":9e12}]',
        encoding="utf-8",
    )
    assert watch_ignore.filter_lines([NOISE, REAL], now=1.0) == [REAL]


def test_add_refuses_a_bad_regex_and_an_unknown_kind() -> None:
    with pytest.raises(ValueError):
        watch_ignore.add_ignore("pattern", "(", "x")
    with pytest.raises(ValueError):
        watch_ignore.add_ignore("host", "Gipsy", "x")
    with pytest.raises(ValueError):
        watch_ignore.add_ignore("box", "  ", "x")


def test_clear_by_value_and_clear_all() -> None:
    watch_ignore.add_ignore("box", "Gipsy", "a")
    watch_ignore.add_ignore("pattern", "vibe-", "b")
    assert watch_ignore.clear_ignores("Gipsy") == 1
    assert [e.value for e in watch_ignore.read_ignores()] == ["vibe-"]
    assert watch_ignore.clear_ignores() == 1
    assert watch_ignore.read_ignores() == []
    assert watch_ignore.clear_ignores() == 0


def test_cli_adds_lists_and_clears_and_default_until_event_applies_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert watch._cli(
        ["--repo-root", str(tmp_path), "--ignore-box", "Gipsy", "--ignore-reason", "off on purpose"]
    ) == 0
    assert "box 'Gipsy'" in capsys.readouterr().out
    assert watch._cli(["--repo-root", str(tmp_path), "--ignore-list"]) == 0
    assert "off on purpose" in capsys.readouterr().out

    rc, lines, ticks = _run_until_event(tmp_path, [["LINK-DOWN Gipsy: x"], [REAL]])
    assert (lines, ticks) == ([REAL], 2)

    assert watch._cli(["--repo-root", str(tmp_path), "--ignore-clear", "Gipsy"]) == 0
    assert "cleared 1 ignore entry" in capsys.readouterr().out
    assert watch_ignore.read_ignores() == []


def test_cli_refuses_a_bad_pattern(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert watch._cli(["--repo-root", str(tmp_path), "--ignore-pattern", "("]) == 2
    assert "not a valid regex" in capsys.readouterr().err
