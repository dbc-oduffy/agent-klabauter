"""strip_html_comments in coordinator/bin/export-catering-resolution.py removes every comment span."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_SCRIPT = Path(__file__).resolve().parents[1] / "export-catering-resolution.py"
_spec = importlib.util.spec_from_file_location("export_catering_resolution_under_test", _SCRIPT)
export = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = export
_spec.loader.exec_module(export)


def test_single_and_multiline_comments_are_stripped() -> None:
    block = (
        "# Heading\n"
        "<!-- whole-line note -->\n"
        "Keep this <!-- inline --> text.\n"
        "<!--\nmulti\nline\n-->\n"
        "Tail <!-- a --> and <!-- b -->end\n"
    )
    out = export.strip_html_comments(block)
    assert "<!--" not in out and "-->" not in out
    assert out == "# Heading\nKeep this  text.\nTail  and end\n"


def test_text_between_two_comments_is_kept() -> None:
    assert export.strip_html_comments("<!-- a --> keep <!-- b -->\n") == " keep \n"


def test_text_without_comments_is_unchanged() -> None:
    text = "no comments here\n\n- item\n"
    assert export.strip_html_comments(text) == text
