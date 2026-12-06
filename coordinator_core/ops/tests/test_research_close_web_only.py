"""research_close._web_only_research: the web-only exemption holds only for records that name web alone."""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.ops.research_close import _web_only_research


def _sizing(tmp_path, research):
    path = tmp_path / "sizing.yaml"
    path.write_text(yaml.safe_dump({"research": research}), encoding="utf-8")
    return path


def _ask(tmp_path, text):
    (tmp_path / "ask.md").write_text(text, encoding="utf-8")


def test_web_ask_line_alone_is_web_only(tmp_path):
    _ask(tmp_path, "Question text\nTarget: web\n")
    assert _web_only_research(tmp_path, None) is True


def test_web_sizing_and_web_ask_is_web_only(tmp_path):
    _ask(tmp_path, "Target: web\n")
    sizing = _sizing(tmp_path, {"sources": ["web"], "targets": [{"source": "web"}]})
    assert _web_only_research(tmp_path, sizing) is True


@pytest.mark.parametrize("text", ["Target: web\nTarget: repo\n", "Target: repo\n", "Target: web\nrepo target: src/x\n"])
def test_non_web_or_mixed_ask_lines_refuse(tmp_path, text):
    _ask(tmp_path, text)
    assert _web_only_research(tmp_path, None) is False


def test_sizing_naming_a_repo_source_refuses(tmp_path):
    _ask(tmp_path, "Target: web\n")
    sizing = _sizing(tmp_path, {"sources": ["web", "repo"]})
    assert _web_only_research(tmp_path, sizing) is False


def test_sizing_with_repo_primary_refuses(tmp_path):
    sizing = _sizing(tmp_path, {"sources": ["web"], "primary": "repo"})
    assert _web_only_research(tmp_path, sizing) is False


def test_unreadable_ask_refuses(tmp_path):
    (tmp_path / "ask.md").write_bytes(b"\xff\xfe\x00Target: web\n\x80")
    assert _web_only_research(tmp_path, None) is False


def test_no_records_refuse(tmp_path):
    assert _web_only_research(tmp_path, None) is False


def test_ask_without_target_line_refuses(tmp_path):
    _ask(tmp_path, "Just a question\n")
    assert _web_only_research(tmp_path, None) is False
