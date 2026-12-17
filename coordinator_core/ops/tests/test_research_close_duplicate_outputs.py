"""A run that keeps byte-identical copies of its outputs under outputs/ closes; two that differ name themselves."""

from __future__ import annotations

import pytest

from coordinator_core.ops.tests.test_research_close import _close, _count, _git, _run, _trail_files, repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture
def scratch(tmp_path):
    s = tmp_path / "scratch"
    (s / "outputs").mkdir(parents=True)
    for name, text in (("synthesis.md", "body\n"), ("advisory.md", "advice\n")):
        (s / name).write_text(text)
        (s / "outputs" / name).write_text(text)
    return s


def test_identical_copies_are_kept_once(repo, scratch):  # noqa: F811
    out = _close(repo, scratch, "deep")
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert f"{_run()}/outputs/advisory.md" in _trail_files(repo)
    assert _git(repo, "show", f"HEAD:{_run()}/outputs/advisory.md") == "advice"


def test_copies_that_differ_refuse_and_name_both_files(repo, scratch):  # noqa: F811
    (scratch / "outputs" / "advisory.md").write_text("other\n")
    before = _count(repo)
    out = _close(repo, scratch, "deep")
    assert out["exit_code"] == 1 and _count(repo) == before
    assert "advisory.md and outputs/advisory.md" in str(out)
