"""Pins the research-roots resolver: declared roots, defaults, and typed refusals."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import _research_roots as rr

REPO = Path(__file__).resolve().parents[3]


def _write(tmp_path: Path, payload) -> None:
    (tmp_path / ".coordinator").mkdir()
    text = payload if isinstance(payload, str) else json.dumps(payload)
    (tmp_path / rr.ROOTS_FILE).write_text(text, encoding="utf-8")


def test_this_repo_declares_both_roots():
    roots = rr.resolve(REPO)
    assert roots.working_root == "docs/research"
    assert roots.permanent_root == "docs/reference/research"


def test_missing_file_defaults_working_and_no_permanent(tmp_path):
    roots = rr.resolve(tmp_path)
    assert roots == rr.Roots("docs/research", None)
    with pytest.raises(rr.ResearchRootsError) as ei:
        roots.require_permanent()
    assert ei.value.key == "permanent_root"


def test_trailing_slash_normalised(tmp_path):
    _write(tmp_path, {"working_root": "docs/research/", "permanent_root": "docs/ref/"})
    assert rr.resolve(tmp_path) == rr.Roots("docs/research", "docs/ref")


@pytest.mark.parametrize("bad", ["/abs/ref", "D:ref", "a\\b", "docs/../x", "", 5])
def test_unsafe_permanent_root_names_key(tmp_path, bad):
    _write(tmp_path, {"permanent_root": bad})
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "permanent_root"
    assert "permanent_root" in str(ei.value)


@pytest.mark.parametrize("bad", ["/abs", "a\\b", "../x"])
def test_unsafe_working_root_names_key(tmp_path, bad):
    _write(tmp_path, {"working_root": bad})
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "working_root"


def test_non_default_working_root_refused(tmp_path):
    _write(tmp_path, {"working_root": "docs/elsewhere"})
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "working_root"


@pytest.mark.parametrize("perm", ["docs/research", "docs/research/served"])
def test_permanent_under_working_refused(tmp_path, perm):
    _write(tmp_path, {"permanent_root": perm})
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "permanent_root"


def test_sibling_prefix_is_not_under_working(tmp_path):
    _write(tmp_path, {"permanent_root": "docs/research-permanent"})
    assert rr.resolve(tmp_path).permanent_root == "docs/research-permanent"


def test_file_without_permanent_key_is_none(tmp_path):
    _write(tmp_path, {"working_root": "docs/research"})
    assert rr.resolve(tmp_path).permanent_root is None


@pytest.mark.parametrize("text", ["{not json", "[1]"])
def test_malformed_file_is_typed(tmp_path, text):
    _write(tmp_path, text)
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "file"
