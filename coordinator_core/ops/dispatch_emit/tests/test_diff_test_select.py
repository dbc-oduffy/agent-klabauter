"""Tests for diff_test_select: pure `select` cases; the real-git `main()` cases live in test_diff_test_select_spawns."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import diff_test_select as d
from pathlib import Path

SURFACE = ["pkg"]
GREP = "pkg/tests/test_a.py:from pkg.a import x\npkg/tests/test_b.py:import pkg.b\n"


def _sel(edited, passed_at=None, unchanged=lambda s: False):
    return d.select(edited, SURFACE, GREP, passed_at or {}, unchanged)


def test_test_file_maps_to_itself() -> None:
    assert _sel(["pkg/tests/test_z.py"]).tests == ("pkg/tests/test_z.py",)


def test_source_maps_to_referencers() -> None:
    assert _sel(["pkg/a.py"]).tests == ("pkg/tests/test_a.py",)


def test_out_of_surface_dropped() -> None:
    s = _sel(["other/a.py", "other/tests/test_q.py"])
    assert s.tests == () and s.skipped == ()


def test_passed_and_unchanged_skipped() -> None:
    s = _sel(["pkg/a.py", "pkg/b.py"], {"pkg/tests/test_a.py": "abc"}, lambda sha: sha == "abc")
    assert s.tests == ("pkg/tests/test_b.py",)
    assert s.skipped == ("pkg/tests/test_a.py",)


def test_passed_but_changed_still_runs() -> None:
    s = _sel(["pkg/a.py"], {"pkg/tests/test_a.py": "abc"}, lambda sha: False)
    assert s.tests == ("pkg/tests/test_a.py",) and s.skipped == ()


def test_reasons_cover_every_selected_and_skipped_test() -> None:
    s = _sel(
        ["pkg/a.py", "pkg/b.py", "pkg/tests/test_z.py"],
        {"pkg/tests/test_a.py": "abc"},
        lambda sha: sha == "abc",
    )
    assert s.reasons == {
        "pkg/tests/test_a.py": "skipped:passed-at:abc",
        "pkg/tests/test_b.py": "imports:pkg/b.py",
        "pkg/tests/test_z.py": "edited-test",
    }
    assert set(s.reasons) == set(s.tests) | set(s.skipped)


def test_edited_test_reason_wins_over_import() -> None:
    s = _sel(["pkg/a.py", "pkg/tests/test_a.py"])
    assert s.reasons == {"pkg/tests/test_a.py": "edited-test"}


def test_main_prints_reasons(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    def fake_git(root, args):
        return "pkg/a.py\npkg/tests/test_z.py\n" if args[0] == "diff" else GREP

    monkeypatch.setattr(d, "_git", fake_git)
    assert d.main(["--base", "HEAD~1", "--surface", "pkg", "--repo-root", str(tmp_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["reasons"] == {"pkg/tests/test_a.py": "imports:pkg/a.py", "pkg/tests/test_z.py": "edited-test"}
    assert set(out["reasons"]) == set(out["tests"]) | set(out["skipped"])


@pytest.mark.parametrize("bad,reason", [("not json", "not valid JSON"), ("[1]", "must be a JSON object")])
def test_main_refuses_malformed_passed_at(tmp_path: Path, capsys: pytest.CaptureFixture[str], bad, reason) -> None:
    rc = d.main(["--base", "HEAD", "--surface", "pkg", "--passed-at", bad, "--repo-root", str(tmp_path)])
    cap = capsys.readouterr()
    assert rc == 2
    assert cap.out == ""
    assert reason in cap.err
