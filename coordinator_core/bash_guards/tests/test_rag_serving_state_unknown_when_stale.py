"""A stale or absent example-retrieval-repo serving verdict is unknown, never not-serving (example-game-repo d6e4d0 fire da4ae171 halted
example_retrieval_repo_not_serving at plan while example-retrieval-repo served: the verdict file was 62 minutes old against a 30 minute bound)."""

from __future__ import annotations

import json
import os
import time

from coordinator_core.bash_guards import _rag_serving
from coordinator_core.ops.dispatch_emit import rag_use


def _verdict(tmp_path, monkeypatch, data, age_s=0):
    p = tmp_path / "rag-nudge-server.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    t = time.time() - age_s
    os.utime(p, (t, t))
    monkeypatch.setattr(_rag_serving, "_verdict_path", lambda: p)
    _rag_serving._parsed.clear()
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    return str(repo)


def test_stale_verdict_is_unknown_and_never_halts(tmp_path, monkeypatch):
    repo = _verdict(tmp_path, monkeypatch, {"reachable": True, "sources": ["myrepo"]}, age_s=3704)
    assert _rag_serving.serving_state(repo) is None
    assert rag_use.agent_rag_halt([], tier=rag_use.TIER_UE, roles={}, serving=None) is None


def test_absent_verdict_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(_rag_serving, "_verdict_path", lambda: tmp_path / "missing.json")
    assert _rag_serving.serving_state(str(tmp_path)) is None


def test_fresh_verdict_serving_and_not(tmp_path, monkeypatch):
    repo = _verdict(tmp_path, monkeypatch, {"reachable": True, "sources": ["myrepo"]})
    assert _rag_serving.serving_state(repo) is True
    repo = _verdict(tmp_path, monkeypatch, {"reachable": True, "sources": ["other"]})
    assert _rag_serving.serving_state(repo) is False
    repo = _verdict(tmp_path, monkeypatch, {"reachable": False, "sources": []})
    assert _rag_serving.serving_state(repo) is False
