"""The door starts `warm-engine-stop.py --restart`; the script must take that as its default, a handover,
unless a server answers by now."""

from __future__ import annotations

import importlib.util
import types
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, pair_stop

_SCRIPT = Path(__file__).resolve().parents[1] / "warm-engine-stop.py"


@pytest.mark.parametrize("answers, asked_for", [(False, 1), (True, 0)])
def test_the_doors_restart_word_hands_over_unless_a_server_answers(monkeypatch, answers, asked_for):
    spec = importlib.util.spec_from_file_location("warm_engine_stop", _SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    asked = []

    def restart(root):
        asked.append(root)
        return types.SimpleNamespace(outcome="restarted", engine_stamp="x", detail="", pid=1)

    monkeypatch.setattr(pair_stop, "restart_warm_pair", restart)
    monkeypatch.setattr(breadcrumb, "_breadcrumb_pair_answers", lambda _: answers)
    assert script.main(["--restart"]) == 0
    assert len(asked) == asked_for
