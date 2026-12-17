"""A round that published from another clone updates this box's running engine; any other round does not."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "percolate-round.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("percolate_round_roll_under_test", _SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def started(mod, monkeypatch, tmp_path):
    from coordinator_core import _agent_klabauter_root

    live, pub = tmp_path / "live", tmp_path / "pub"
    (live / "coordinator_core").mkdir(parents=True)
    (live / "coordinator_core" / "_engine_stamp").write_text("x", encoding="utf-8")
    (pub / "coordinator_core").mkdir(parents=True)
    calls: list = []
    origins = {str(live): "url", str(pub): "url"}
    monkeypatch.setattr(_agent_klabauter_root, "_machine_local_get", lambda key: str(live))
    monkeypatch.setattr(mod, "_resolve_repo_root", lambda dest: str(Path(dest).parent))
    monkeypatch.setattr(mod, "_origin_url", lambda repo: origins[repo])
    monkeypatch.setattr(
        mod.subprocess, "run", lambda argv, **k: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "{}", "")
    )
    return live, pub, calls, origins


def test_a_round_from_another_clone_rolls_the_registered_engine(mod, started):
    live, pub, calls, _ = started
    mod._roll_live_engine(str(pub / "coordinator_core"))
    assert len(calls) == 1 and calls[0][-2:] == ["--clone", str(live)]
    assert calls[0][1].replace("\\", "/").endswith("coordinator_core/warm/engine_roll.py")


def test_a_round_into_the_engine_itself_or_another_origin_rolls_nothing(mod, started):
    live, pub, calls, origins = started
    mod._roll_live_engine(str(live / "coordinator_core"))
    origins[str(pub)] = "other"
    mod._roll_live_engine(str(pub / "coordinator_core"))
    assert calls == []
