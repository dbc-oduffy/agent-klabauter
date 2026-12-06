"""statusline-copy prints each live registered session's full line and, on a tty, the same text as OSC 52."""
import base64
import importlib.util
import io
import sys
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from _unimatrix import status_bar_line as sbl  # noqa: E402

_spec = importlib.util.spec_from_file_location("statusline_copy", BIN_DIR / "statusline-copy.py")
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

LONG = "wf 0123456789abcdef0123456789abcdef running"


class FakeRegistry:
    def __init__(self, rows):
        self.rows = {r["session_id"]: r for r in rows}

    def snapshot(self):
        return dict(self.rows)


@pytest.fixture
def lines(monkeypatch):
    seen = []

    def fake_line(vendor, pid, render=None):
        seen.append((vendor, pid))
        return f"{vendor}-{pid} · {LONG}"

    rows = [
        {"session_id": "s1", "provider": "codex", "pid": 11},
        {"session_id": "s2", "provider": "grok", "pid": 22},
        {"session_id": "s3", "provider": "codex", "pid": 11},
        {"session_id": "s4", "provider": "agy", "pid": None},
    ]
    monkeypatch.setattr(sbl, "_registry", lambda: FakeRegistry(rows))
    monkeypatch.setattr(sbl, "line_for_pid", fake_line)
    return seen


def test_every_live_session_line_is_full_and_deduplicated(lines):
    out = sc.session_lines()
    assert out == [f"codex-11 · {LONG}", f"grok-22 · {LONG}"]
    assert lines == [("codex", 11), ("grok", 22)]


def test_pid_narrows_the_set(lines):
    assert sc.session_lines({22}) == [f"grok-22 · {LONG}"]
    assert sc.session_lines({999}) == []


def test_unreadable_registry_yields_nothing(monkeypatch):
    def boom():
        raise RuntimeError("x")

    monkeypatch.setattr(sbl, "_registry", boom)
    assert sc.session_lines() == []


class _Tty(io.StringIO):
    def isatty(self):
        return True


def test_non_tty_prints_plain_text_only(lines, monkeypatch, capsys):
    assert sc.main([]) == 0
    out = capsys.readouterr().out
    assert LONG in out
    assert "\x1b]52" not in out


def test_tty_also_emits_osc52_of_the_same_text(lines, monkeypatch):
    buf = _Tty()
    monkeypatch.setattr(sys, "stdout", buf)
    assert sc.main([]) == 0
    text = buf.getvalue()
    plain, _, tail = text.partition("\x1b]52;c;")
    assert tail.endswith("\x07")
    assert base64.b64decode(tail[:-1]).decode() == plain.rstrip("\n")
    assert LONG in plain


def test_no_sessions_exits_nonzero_and_prints_nothing(monkeypatch, capsys):
    monkeypatch.setattr(sbl, "_registry", lambda: FakeRegistry([]))
    assert sc.main([]) == 1
    assert capsys.readouterr().out == ""
