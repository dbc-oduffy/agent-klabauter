"""Tests for coordinator_core.release_tag_prefix."""

from __future__ import annotations

import pytest

from coordinator_core.release_tag_prefix import (
    TagPrefixError,
    normalize_tag_prefix,
    parse_tag_prefix,
    read_tag_prefix,
    tag_stem,
)


def _write(tmp_path, text):
    (tmp_path / "coordinator.local.md").write_text(text, encoding="utf-8")


def test_absent_file_gives_empty(tmp_path):
    assert read_tag_prefix(tmp_path) == ""


def test_absent_key_gives_empty(tmp_path):
    _write(tmp_path, "---\nother: 1\n---\n")
    assert read_tag_prefix(tmp_path) == ""


def test_declared_prefix(tmp_path):
    _write(tmp_path, "---\ntag_prefix: agent-coordinator-\n---\nbody\n")
    assert read_tag_prefix(tmp_path) == "agent-coordinator-"


def test_v_form_is_normalized(tmp_path):
    _write(tmp_path, "---\ntag_prefix: agent-coordinator-v\n---\n")
    assert read_tag_prefix(tmp_path) == "agent-coordinator-"


def test_bare_v_gives_empty(tmp_path):
    _write(tmp_path, "---\ntag_prefix: v\n---\n")
    assert read_tag_prefix(tmp_path) == ""


def test_inline_comment_stripped(tmp_path):
    _write(tmp_path, "---\ntag_prefix: rel-   # note\n---\n")
    assert read_tag_prefix(tmp_path) == "rel-"


def test_second_frontmatter_block_ignored(tmp_path):
    _write(tmp_path, "---\nx: 1\n---\n---\ntag_prefix: late-\n---\n")
    assert read_tag_prefix(tmp_path) == ""


@pytest.mark.parametrize("val", ['"rel-"', "'rel-'"])
def test_quoted_value_raises(tmp_path, val):
    _write(tmp_path, f"---\ntag_prefix: {val}\n---\n")
    with pytest.raises(TagPrefixError):
        read_tag_prefix(tmp_path)


def test_parse_quoted_names_source():
    with pytest.raises(TagPrefixError, match="here.md"):
        parse_tag_prefix('---\ntag_prefix: "a-"\n---\n', "here.md")


def test_unreadable_present_file_raises(tmp_path):
    (tmp_path / "coordinator.local.md").write_bytes(b"---\ntag_prefix: \xff\xfe\n---\n")
    with pytest.raises(TagPrefixError):
        read_tag_prefix(tmp_path)


def test_directory_in_place_of_file_is_absent(tmp_path):
    (tmp_path / "coordinator.local.md").mkdir()
    assert read_tag_prefix(tmp_path) == ""


@pytest.mark.parametrize(
    "prefix,stem",
    [
        ("", "v"),
        ("v", "v"),
        ("agent-coordinator-", "agent-coordinator-v"),
        ("agent-coordinator-v", "agent-coordinator-v"),
        ("rel-", "rel-v"),
    ],
)
def test_tag_stem(prefix, stem):
    assert tag_stem(prefix) == stem


def test_normalize_keeps_inner_v():
    assert normalize_tag_prefix("dev-") == "dev-"
    assert normalize_tag_prefix("rev") == "rev"
