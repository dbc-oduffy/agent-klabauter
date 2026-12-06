"""prep_gate's DR-number check names a missing docs/decisions directory as absent, never as unreadable."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.roadmap import prep_gate as pg

pytestmark = pytest.mark.complete


def _dr_row(path: str) -> SimpleNamespace:
    return SimpleNamespace(id="R1", writes=[path])


def test_an_absent_decisions_dir_is_reported_absent_not_unreadable(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    assert not (tmp_path / "docs" / "decisions").exists()
    result = pg._new_dr_number_pinned([_dr_row("docs/decisions/DR-001-x.md")], tmp_path)
    err = capsys.readouterr().err
    assert result is None
    assert "absent" in err, err
    assert "unreadable" not in err, err
    assert str(tmp_path / "docs" / "decisions") in err


def test_a_stalled_decisions_listing_is_still_reported_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    (tmp_path / "docs" / "decisions").mkdir(parents=True)
    real = pg.run_bounded
    monkeypatch.setattr(pg, "run_bounded", lambda k, f, **kw: real(k, f, **{**kw, "deadline": 0.05}))
    release: list = []

    def slow_iterdir(self: Path):
        while not release:
            time.sleep(0.01)
        return iter(())

    monkeypatch.setattr(Path, "iterdir", slow_iterdir)
    try:
        result = pg._new_dr_number_pinned([_dr_row("docs/decisions/DR-001-x.md")], tmp_path)
    finally:
        release.append(1)
    err = capsys.readouterr().err
    assert result is None
    assert "unreadable" in err, err
    assert "absent" not in err, err


def test_a_permission_error_listing_is_still_reported_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    (tmp_path / "docs" / "decisions").mkdir(parents=True)

    def denied(self: Path):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "iterdir", denied)
    assert pg._new_dr_number_pinned([_dr_row("docs/decisions/DR-001-x.md")], tmp_path) is None
    err = capsys.readouterr().err
    assert "unreadable" in err, err
    assert "absent" not in err, err
