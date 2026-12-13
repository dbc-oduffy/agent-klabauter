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


def test_this_repo_declares_both_audience_roots():
    roots = rr.resolve(REPO)
    assert roots.working_root == "docs/research"
    assert roots.permanent_for("client") == "docs/reference/research"
    assert roots.permanent_for("internal") == "docs/reference/research"


def test_missing_file_defaults_working_and_no_permanent(tmp_path):
    roots = rr.resolve(tmp_path)
    assert roots == rr.Roots("docs/research")
    for audience in ("client", "internal"):
        with pytest.raises(rr.ResearchRootsError) as ei:
            roots.permanent_for(audience)
        assert ei.value.key == f"permanent_root.{audience}"


def test_each_audience_resolves_its_own_root(tmp_path):
    _write(tmp_path, {"permanent_root": {"client": "corpus/research/", "internal": "docs/ref"}})
    roots = rr.resolve(tmp_path)
    assert roots.permanent_for("client") == "corpus/research"
    assert roots.permanent_for("internal") == "docs/ref"


def test_a_lacking_audience_key_yields_a_typed_refusal_naming_it(tmp_path):
    _write(tmp_path, {"permanent_root": {"internal": "docs/ref"}})
    roots = rr.resolve(tmp_path)
    assert roots.permanent_for("internal") == "docs/ref"
    with pytest.raises(rr.ResearchRootsError) as ei:
        roots.permanent_for("client")
    assert ei.value.key == "permanent_root.client"
    assert "permanent_root.client" in str(ei.value)


@pytest.mark.parametrize("audience", ["other", "", None])
def test_permanent_for_refuses_an_unknown_audience(tmp_path, audience):
    roots = rr.resolve(tmp_path)
    with pytest.raises(rr.ResearchRootsError) as ei:
        roots.permanent_for(audience)
    assert ei.value.key == "audience"


@pytest.mark.parametrize("invalid", ["", 5, ["a"], True])
def test_an_invalid_permanent_root_is_refused(tmp_path, invalid):
    _write(tmp_path, {"permanent_root": invalid})
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "permanent_root"


def test_a_string_permanent_root_serves_every_audience(tmp_path):
    _write(tmp_path, {"permanent_root": "docs/reference/research/"})
    roots = rr.resolve(tmp_path)
    assert roots.permanent_for("client") == "docs/reference/research"
    assert roots.permanent_for("internal") == "docs/reference/research"


@pytest.mark.parametrize("bad", ["/abs", "a\\b", "docs/../x", "docs/research/served"])
def test_an_unsafe_string_permanent_root_names_its_key(tmp_path, bad):
    _write(tmp_path, {"permanent_root": bad})
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "permanent_root"


def test_an_unknown_audience_key_is_refused(tmp_path):
    _write(tmp_path, {"permanent_root": {"client": "a", "public": "b"}})
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "permanent_root.public"


@pytest.mark.parametrize("bad", ["/abs/ref", "D:ref", "a\\b", "docs/../x", "", 5])
def test_unsafe_permanent_root_names_its_audience_key(tmp_path, bad):
    _write(tmp_path, {"permanent_root": {"internal": bad}})
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "permanent_root.internal"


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


def test_permanent_root_equal_to_working_is_allowed(tmp_path):
    _write(tmp_path, {"permanent_root": {"internal": "docs/research"}})
    assert rr.resolve(tmp_path).permanent_for("internal") == "docs/research"


def test_permanent_strictly_under_working_refused(tmp_path):
    _write(tmp_path, {"permanent_root": {"client": "docs/research/served"}})
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "permanent_root.client"


def test_sibling_prefix_is_not_under_working(tmp_path):
    _write(tmp_path, {"permanent_root": {"client": "docs/research-permanent"}})
    assert rr.resolve(tmp_path).permanent_for("client") == "docs/research-permanent"


def test_file_without_permanent_key_leaves_both_undeclared(tmp_path):
    _write(tmp_path, {"working_root": "docs/research"})
    assert rr.resolve(tmp_path).permanent_root == {"client": None, "internal": None}


@pytest.mark.parametrize("text", ["{not json", "[1]"])
def test_malformed_file_is_typed(tmp_path, text):
    _write(tmp_path, text)
    with pytest.raises(rr.ResearchRootsError) as ei:
        rr.resolve(tmp_path)
    assert ei.value.key == "file"
