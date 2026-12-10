"""The deferred-emit relay prompt asks the agent to return the engine's relay_argv stamp, which the script requires.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_deferred_emit_relay_returns_relay_argv.py -q
"""

from __future__ import annotations

import re
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "deferred_emit_script.py"


def test_emit_prompt_names_relay_argv_among_verbatim_returns() -> None:
    src = _SRC.read_text(encoding="utf-8")
    m = re.search(r"'return ([^']*) from its JSON reply verbatim;", src)
    assert m is not None
    assert "relay_argv" in m.group(1)
    assert "no engine relay_argv MATCH stamp on the reply" in src
