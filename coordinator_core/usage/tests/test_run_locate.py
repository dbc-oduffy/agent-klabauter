"""run_locate: unique-or-None resolution of a run's wf_ dir on tmp_path trees."""

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.usage import run_locate as rl


def _wf(session: Path, wf_id, agents, settled=()):
    """agents: {agent_id: (description, run_id or None)}."""
    d = session / "subagents" / "workflows" / wf_id
    d.mkdir(parents=True)
    events = [{"type": "launched"}]
    for aid, (desc, run_id) in agents.items():
        (d / f"agent-{aid}.meta.json").write_text(json.dumps({"description": desc}), encoding="utf-8")
        prompt = f"x coordinator-invoke dispatch.land_run --params-file repo\\\\scratch/warp/{run_id}/terminal-commit-params.json" if run_id else "nothing"
        (d / f"agent-{aid}.jsonl").write_text(json.dumps({"message": {"content": prompt}}) + "\n", encoding="utf-8")
        events.append({"type": "started", "agentId": aid, "label": desc})
        if aid in settled:
            events.append({"type": "result", "agentId": aid})
    (d / "journal.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return d


@pytest.mark.parametrize("sid", ["f3dca0d5-7375-4313-83e8-a173943c2733", "C--weird_Shape-01"])
def test_unique_unsettled_commit_agent_resolves(tmp_path, sid):
    root = tmp_path / "projects"
    session = root / "E--proj" / sid
    target = _wf(session, "wf_a", {"a1": ("commit", "run-1")})
    _wf(session, "wf_b", {"b1": ("commit", "run-2")})
    assert rl.session_dir_for(sid, root) == session
    assert rl.locate_run_dir(session, "run-1") == target


def test_settled_agent_is_none(tmp_path):
    session = tmp_path / "s"
    _wf(session, "wf_a", {"a1": ("commit", "run-1")}, settled={"a1"})
    assert rl.locate_run_dir(session, "run-1") is None


def test_refire_picks_only_the_unsettled_agent(tmp_path):
    session = tmp_path / "s"
    target = _wf(session, "wf_a", {"a1": ("halt-commit", "run-1"), "a2": ("commit", "run-1")}, settled={"a1"})
    assert rl.locate_run_dir(session, "run-1") == target


def test_two_unsettled_matches_is_ambiguous(tmp_path):
    session = tmp_path / "s"
    _wf(session, "wf_a", {"a1": ("commit", "run-1")})
    _wf(session, "wf_b", {"b1": ("commit", "run-1")})
    assert rl.locate_run_dir(session, "run-1") is None


def test_wrong_description_and_absent_dir_are_none(tmp_path):
    session = tmp_path / "s"
    _wf(session, "wf_a", {"a1": ("work:C1", "run-1")})
    assert rl.locate_run_dir(session, "run-1") is None
    assert rl.locate_run_dir(session, "run-1", agent_descriptions=("work:C1",)) is not None
    assert rl.locate_run_dir(tmp_path / "missing", "run-1") is None


def test_stale_dirs_never_open_metas_and_live_dir_with_older_journal_is_found(tmp_path, monkeypatch):
    import os
    session = tmp_path / "s"
    for i in range(300):
        _wf(session, f"wf_stale{i}", {f"s{i}": ("commit", "run-1")}, settled={f"s{i}"})
    live = _wf(session, "wf_live", {"L": ("commit", "run-1")})
    old = (live / "journal.jsonl").stat().st_mtime - 1000
    os.utime(live / "journal.jsonl", (old, old))
    opened = []
    real = Path.read_text

    def spy(self, *a, **k):
        if self.name.endswith(".meta.json"):
            opened.append(self)
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", spy)
    assert rl.locate_run_dir(session, "run-1") == live
    assert [p for p in opened if "wf_stale" in str(p)] == []


def test_dirs_older_than_the_run_stamp_are_never_read(tmp_path, monkeypatch):
    import os
    import time
    session = tmp_path / "s"
    run = time.strftime("ask-%Y%m%dT%H%M%S-abc123", time.gmtime())
    old = time.time() - 10 * 86400
    for i in range(50):
        d = _wf(session, f"wf_old{i}", {f"o{i}": ("commit", run)})
        os.utime(d / "journal.jsonl", (old, old))
    live = _wf(session, "wf_live", {"L": ("commit", run)})
    read = []
    real = Path.read_text

    def spy(self, *a, **k):
        read.append(self)
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", spy)
    assert rl.locate_run_dir(session, run) == live
    assert [p for p in read if "wf_old" in str(p)] == []
    # No stamp in the id: no floor, every journal is a candidate.
    assert rl.locate_run_dir(session, "run-1") is None


def _journal_reads(monkeypatch) -> list:
    reads: list = []
    real = Path.read_text

    def spy(self, *a, **k):
        if self.name == "journal.jsonl":
            reads.append(self.parent.name)
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", spy)
    return reads


def test_wf_id_key_reads_only_that_dirs_journal(tmp_path, monkeypatch):
    session = tmp_path / "s"
    for i in range(300):
        _wf(session, f"wf_other{i}", {f"o{i}": ("commit", "run-1")})
    live = _wf(session, "wf_live", {"L": ("commit", "run-2")})
    reads = _journal_reads(monkeypatch)
    assert rl.locate_run_dir(session, "run-2", wf_id="wf_live") == live
    assert reads == ["wf_live"]


def test_wf_id_key_refuses_a_dir_that_is_not_the_runs_and_never_widens(tmp_path, monkeypatch):
    session = tmp_path / "s"
    _wf(session, "wf_a", {"a1": ("commit", "run-1")})
    _wf(session, "wf_b", {"b1": ("commit", "run-2")})
    reads = _journal_reads(monkeypatch)
    assert rl.locate_run_dir(session, "run-1", wf_id="wf_b") is None
    assert rl.locate_run_dir(session, "run-1", wf_id="../wf_a") is None
    assert rl.locate_run_dir(session, "run-1", wf_id="nope") is None
    assert reads == ["wf_b"]


def test_resolved_dir_is_reused_without_a_rescan_and_dropped_when_it_stops_naming_the_run(tmp_path, monkeypatch):
    session = tmp_path / "s"
    for i in range(50):
        _wf(session, f"wf_other{i}", {f"o{i}": ("commit", "run-9")})
    live = _wf(session, "wf_live", {"L": ("commit", "run-1")})
    assert rl.locate_run_dir(session, "run-1") == live
    reads = _journal_reads(monkeypatch)
    assert rl.locate_run_dir(session, "run-1") == live
    assert reads == ["wf_live"]
    (live / "journal.jsonl").write_text(
        json.dumps({"type": "started", "agentId": "L"}) + "\n" + json.dumps({"type": "result", "agentId": "L"}) + "\n",
        encoding="utf-8",
    )
    assert rl.locate_run_dir(session, "run-1") is None


def test_run_dirs_spans_sessions_and_skips_dirs_older_than_the_run(tmp_path):
    root = tmp_path / "projects"
    run = time.strftime("ask-%Y%m%dT%H%M%S-abc123", time.gmtime())
    one = _wf(root / "p" / "s1", "wf_a", {"a": ("commit", run)})
    two = _wf(root / "p" / "s2", "wf_b", {"b": ("commit", run)})
    stale = _wf(root / "p" / "s1", "wf_old", {"o": ("commit", run)})
    old = time.time() - 10 * 86400
    os.utime(stale / "journal.jsonl", (old, old))
    assert rl.run_dirs(["s1", "s2", "s1", "absent", None], run, root) == [one, two]
    assert rl.run_dirs(["s1"], "../x", root) == []


def test_path_shaped_ids_are_refused(tmp_path):
    assert rl.locate_run_dir(tmp_path, "../x") is None
    assert rl.session_dir_for("../x", tmp_path) is None


def test_projects_root_honours_env(tmp_path):
    assert rl.projects_root({"CLAUDE_CONFIG_DIR": str(tmp_path)}) == tmp_path / "projects"
