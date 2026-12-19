"""The publish leg of a round carries no priority class, so a busy box cannot starve it.

Run: python -m pytest coordinator/bin/tests/test_percolate_round_publish_priority.py -q
"""

from __future__ import annotations

import ast
import types
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "percolate-round.py"
_WIN_PRIORITY_CLASSES = {
    "IDLE_PRIORITY_CLASS": 0x40, "BELOW_NORMAL_PRIORITY_CLASS": 0x4000, "NORMAL_PRIORITY_CLASS": 0x20,
    "ABOVE_NORMAL_PRIORITY_CLASS": 0x8000, "HIGH_PRIORITY_CLASS": 0x80, "REALTIME_PRIORITY_CLASS": 0x100,
}
_CREATE_NO_WINDOW = 0x08000000


def test_the_real_publish_leg_is_spawned_with_the_publish_flags() -> None:
    tree = ast.parse(_SCRIPT.read_text(encoding="utf-8"))
    legs = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_run"
            and any(k.arg == "timeout" and getattr(k.value, "id", "") == "_PUBLISH_LEG_TIMEOUT_SECS"
                    for k in n.keywords)]
    assert legs, "no publish leg found"
    for call in legs:
        flags = [k for k in call.keywords if k.arg == "creationflags"]
        assert flags and getattr(flags[0].value, "id", "") == "_PUBLISH_CHILD_CREATIONFLAGS"


def test_the_flags_hide_the_console_and_set_no_priority_class() -> None:
    src = _SCRIPT.read_text(encoding="utf-8")
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.Assign)
                and getattr(n.targets[0], "id", "") == "_PUBLISH_CHILD_CREATIONFLAGS")
    windows = types.SimpleNamespace(CREATE_NO_WINDOW=_CREATE_NO_WINDOW, **_WIN_PRIORITY_CLASSES)
    ns: dict = {"subprocess": windows}
    exec(ast.get_source_segment(src, node), ns)
    assert ns["_PUBLISH_CHILD_CREATIONFLAGS"] == _CREATE_NO_WINDOW
