"""record_run_own_edit: a subagent's edit for a live run is journaled at PreToolUse; the verdict stays no_advisory."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import event_dispatch
from coordinator_core.ops.dispatch_emit import own_edit_journal, run_token, run_write_prints, shell_edit_window
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.write_guards import _repo_root, engine, record_run_own_edit

RUN = "runA"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(_repo_root, "resolve_repo_root", lambda cwd=None: str(tmp_path))
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([{"run_id": RUN, "session_id": "S1"}]))
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    for agent in ("agent1", "fixleg"):
        run_write_prints.bind_leg(tmp_path, RUN, agent)
    return tmp_path


def _payload(repo: Path, tool: str, tool_input: dict, **extra) -> dict:
    base = {"tool_name": tool, "tool_input": tool_input, "session_id": "S1", "agent_id": "agent1", "cwd": str(repo)}
    base.update(extra)
    return base


def _journal(repo: Path) -> dict:
    return own_edit_journal.entries(record_dir(repo, RUN))


def test_edit_appends_one_entry_to_the_runs_journal(repo: Path) -> None:
    out = record_run_own_edit.check(
        _payload(repo, "Edit", {"file_path": str(repo / "a.py"), "old_string": "x = 1", "new_string": "x = 2"})
    )

    assert out is None
    assert _journal(repo) == {
        "a.py": [
            {
                "path": "a.py",
                "kind": "edit",
                "old": "x = 1",
                "new": "x = 2",
                "replace_all": False,
                "run_id": RUN,
                "agent_id": "agent1",
            }
        ]
    }


def test_write_and_multiedit_journal_in_order(repo: Path) -> None:
    record_run_own_edit.check(
        _payload(repo, "Write", {"file_path": str(repo / "n.py"), "content": "whole\n"})
    )
    record_run_own_edit.check(
        _payload(
            repo,
            "MultiEdit",
            {
                "file_path": "a.py",
                "edits": [
                    {"old_string": "x", "new_string": "y"},
                    {"old_string": "1", "new_string": "2", "replace_all": True},
                ],
            },
        )
    )

    journal = _journal(repo)
    assert [(e["kind"], e["new"]) for e in journal["n.py"]] == [("write", "whole\n")]
    assert [(e["old"], e["new"], e["replace_all"]) for e in journal["a.py"]] == [("x", "y", False), ("1", "2", True)]


@pytest.mark.parametrize(
    "tool, tool_input",
    [("Edit", {"old_string": "x = 1", "new_string": "x = 2"}), ("Write", {"content": "x = 3\n"})],
)
def test_with_two_live_runs_the_edit_is_journaled_in_the_run_the_agents_prompt_names_only(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tool: str, tool_input: dict
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(repo / "claude"))
    monkeypatch.setattr(
        run_token, "live_records", lambda root: iter([{"run_id": r, "session_id": "S1"} for r in (RUN, "runB")])
    )
    transcript = run_write_prints._session_workflows_dir(repo, "S1").parent / "agent-spawned.jsonl"
    transcript.parent.mkdir(parents=True)
    record = {"type": "user", "message": {"content": f"Read state/warp/{RUN}/ask.md"}}
    transcript.write_text(json.dumps(record) + "\n", encoding="utf-8")

    record_run_own_edit.check(
        _payload(repo, tool, {"file_path": str(repo / "a.py"), **tool_input}, agent_id="spawned")
    )

    assert [e["agent_id"] for e in _journal(repo)["a.py"]] == ["spawned"]
    assert own_edit_journal.entries(record_dir(repo, "runB")) == {}


def test_a_session_with_no_run_appends_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x", "new_string": "y"}
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([{"run_id": RUN, "session_id": "OTHER"}]))
    assert record_run_own_edit.check(_payload(repo, "Edit", tool_input, agent_id="unbound")) is None
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([{"run_id": RUN, "session_id": "S1"}]))
    assert record_run_own_edit.check(_payload(repo, "Edit", tool_input, session_id="")) is None
    assert _journal(repo) == {}
    assert _misses(repo) == []


def test_an_edit_with_no_agent_id_is_journaled_under_em_for_the_sessions_run(repo: Path) -> None:
    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x = 1", "new_string": "x = 2"}

    assert record_run_own_edit.check(_payload(repo, "Edit", tool_input, agent_id="")) is None

    [entry] = _journal(repo)["a.py"]
    assert (entry["run_id"], entry["agent_id"], entry["new"]) == (RUN, "em", "x = 2")


def test_an_edit_with_no_agent_id_for_an_unresolvable_run_logs_a_miss(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x", "new_string": "y"}
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([]))

    assert record_run_own_edit.check(_payload(repo, "Edit", tool_input, agent_id="", run_id=RUN)) is None

    assert _journal(repo) == {}
    [miss] = _misses(repo)
    assert (miss["miss"], miss["run_id"], miss["path"], miss["agent_id"]) == ("own-edit-miss", RUN, "a.py", "em")


def test_an_edit_with_no_agent_id_and_no_run_anywhere_appends_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x", "new_string": "y"}
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([{"run_id": RUN, "session_id": "OTHER"}]))

    assert record_run_own_edit.check(_payload(repo, "Edit", tool_input, agent_id="")) is None

    assert _journal(repo) == {}
    assert _misses(repo) == []


def _misses(repo: Path, run_id: str = RUN) -> list:
    path = record_dir(repo, run_id) / record_run_own_edit.MISS_FILE
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_an_unattributable_edit_of_a_known_run_emits_the_named_miss_line(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x", "new_string": "y"}
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([]))

    assert record_run_own_edit.check(_payload(repo, "Edit", tool_input, run_id=RUN)) is None

    assert _journal(repo) == {}
    [miss] = _misses(repo)
    assert (miss["miss"], miss["run_id"], miss["path"], miss["agent_id"]) == ("own-edit-miss", RUN, "a.py", "agent1")
    assert miss["reason"] == "unattributed: run not live"


def test_an_ambiguous_edit_names_each_candidate_run(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x", "new_string": "y"}
    monkeypatch.setattr(
        run_token, "live_records",
        lambda root: iter([{"run_id": RUN, "session_id": "S1"}, {"run_id": "runB", "session_id": "S1"}]),
    )
    for run in (RUN, "runB"):
        (record_dir(repo, run)).mkdir(parents=True, exist_ok=True)
        (record_dir(repo, run) / "manifest.json").write_text(json.dumps({"rows": [{"writes": ["a.py"]}]}), encoding="utf-8")
    run_write_prints.bind_leg(repo, "runB", "agent1")

    assert record_run_own_edit.check(_payload(repo, "Edit", tool_input)) is None

    assert [m["run_id"] for m in _misses(repo, RUN) + _misses(repo, "runB")] == [RUN, "runB"]
    assert _journal(repo) == {}


def test_a_binding_that_contradicts_the_dispatching_workflow_names_both_runs_in_the_miss(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import run_write_prints

    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x", "new_string": "y"}
    monkeypatch.setattr(
        run_token, "live_records",
        lambda root: iter([{"run_id": RUN, "session_id": "S1"}, {"run_id": "runB", "session_id": "S1"}]),
    )
    home = tmp_path_factory.mktemp("workflows")
    monkeypatch.setattr(run_write_prints, "_session_workflows_dir", lambda root, sid: home)
    (home / "wf_1").mkdir()
    line = json.dumps({"type": "user", "message": {"role": "user", "content": f"stage run {RUN}"}})
    (home / "wf_1" / "agent-agent1.jsonl").write_text(line + "\n", encoding="utf-8")
    assert run_write_prints.bind_leg(repo, "runB", "agent1")

    assert record_run_own_edit.check(_payload(repo, "Edit", tool_input)) is None

    assert _journal(repo) == {}
    assert [m["run_id"] for m in _misses(repo, RUN) + _misses(repo, "runB")] == [RUN, "runB"]


def test_a_failing_miss_log_never_raises(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x", "new_string": "y"}
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([]))

    def boom(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(record_run_own_edit, "open", boom, raising=False)
    assert record_run_own_edit.check(_payload(repo, "Edit", tool_input, run_id=RUN)) is None
    assert _misses(repo) == []


def test_a_path_outside_the_repo_appends_nothing(repo: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    outside = tmp_path_factory.mktemp("elsewhere") / "z.py"
    record_run_own_edit.check(_payload(repo, "Edit", {"file_path": str(outside), "old_string": "a", "new_string": "b"}))
    assert _journal(repo) == {}


def test_a_git_dir_path_journals_nothing_while_a_work_tree_path_still_does(repo: Path) -> None:
    for name in (".git/HEAD", ".GIT/index", "sub/.git/config"):
        record_run_own_edit.check(_payload(repo, "Write", {"file_path": str(repo / name), "content": "ref\n"}))
    assert _journal(repo) == {}
    record_run_own_edit.check(_payload(repo, "Write", {"file_path": str(repo / ".gitignore"), "content": "x\n"}))
    assert list(_journal(repo)) == [".gitignore"]


def test_a_failing_journal_never_raises(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(own_edit_journal, "append", boom)
    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x", "new_string": "y"}
    assert record_run_own_edit.check(_payload(repo, "Edit", tool_input)) is None


def test_engine_verdict_is_no_advisory_and_the_edit_is_journaled(repo: Path) -> None:
    payload = _payload(
        repo, "Edit", {"file_path": str(repo / "a.py"), "old_string": "x = 1", "new_string": "x = 2"}
    )
    guards, _ = engine._discover_guards()
    mine = [g for g in guards if g.name == "record_run_own_edit"]

    assert mine and mine[0].cls == "advisory"
    assert all(g.priority >= mine[0].priority for g in guards if g.cls == "advisory")
    assert mine[0].check(payload) is None
    assert len(_journal(repo)["a.py"]) == 1


def test_an_unbound_fix_leg_after_the_executor_is_journaled_under_its_own_agent_id(repo: Path) -> None:
    record_run_own_edit.check(
        _payload(repo, "Edit", {"file_path": str(repo / "a.py"), "old_string": "x = 1", "new_string": "x = 2"})
    )

    record_run_own_edit.check(
        _payload(
            repo,
            "Edit",
            {"file_path": str(repo / "a.py"), "old_string": "x = 2", "new_string": "x = 3"},
            agent_id="fixleg",
        )
    )

    assert [e["agent_id"] for e in _journal(repo)["a.py"]] == ["agent1", "fixleg"]


def test_a_fix_leg_of_a_session_naming_no_link_to_the_run_is_not_journaled(repo: Path) -> None:
    record_run_own_edit.check(
        _payload(
            repo,
            "Edit",
            {"file_path": str(repo / "a.py"), "old_string": "x = 1", "new_string": "x = 2"},
            session_id="S2",
            agent_id="fixleg",
        )
    )

    assert _journal(repo) == {}


def test_a_fix_leg_of_a_recorded_driver_session_is_journaled(repo: Path) -> None:
    import json

    stage = record_dir(repo, RUN)
    stage.mkdir(parents=True, exist_ok=True)
    (stage / "run-stage.json").write_text(json.dumps({"session_id": "S1", "driver_session_ids": ["S2"]}), encoding="utf-8")

    record_run_own_edit.check(
        _payload(
            repo,
            "Edit",
            {"file_path": str(repo / "a.py"), "old_string": "x = 1", "new_string": "x = 2"},
            session_id="S2",
            agent_id="fixleg",
        )
    )

    assert [e["agent_id"] for e in _journal(repo)["a.py"]] == ["fixleg"]


def test_an_agent_of_no_run_leaves_nothing_even_with_one_live_run(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_write_prints, "_agent_prompt", lambda root, sid, agent: "tidy the readme")
    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x = 1", "new_string": "x = 2"}

    record_run_own_edit.check(_payload(repo, "Edit", tool_input, agent_id="stranger"))

    assert _journal(repo) == {}
    assert _misses(repo) == []


@pytest.mark.parametrize("new,inline", [("x = 2", True), ("y" * 5000, False)])
def test_a_miss_row_carries_the_hash_and_the_text_or_a_blob(
    repo: Path, monkeypatch: pytest.MonkeyPatch, new: str, inline: bool
) -> None:
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([]))
    (repo / ".git").mkdir()
    tool_input = {"file_path": str(repo / "a.py"), "old_string": "x = 1", "new_string": new}

    record_run_own_edit.check(_payload(repo, "Edit", tool_input, run_id=RUN))

    [miss] = _misses(repo)
    assert len(miss["sha"]) == 40
    assert (miss.get("text") == new) is inline and ("blob" in miss) is not inline


def test_a_call_costs_under_five_ms_of_process_time(repo: Path) -> None:
    payload = _payload(repo, "Edit", {"file_path": str(repo / "a.py"), "old_string": "x", "new_string": "y"})
    record_run_own_edit.check(payload)
    start = time.process_time()
    for _ in range(20):
        record_run_own_edit.check(payload)
    assert (time.process_time() - start) / 20 < 0.005


@pytest.mark.parametrize("agent, journaled", [("agent1", True), ("stranger", False)])
def test_a_notebook_edit_is_journaled_once_the_agent_settles(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: str, journaled: bool
) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for sub in (".git/objects", ".git/refs"):
        (repo / sub).mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    book = repo / "n.ipynb"
    book.write_bytes(b'{\n "cells": [1]\n}\n')
    base = book.read_bytes()
    payload = _payload(
        repo, "NotebookEdit", {"notebook_path": str(book), "new_source": "2"}, agent_id=agent, tool_use_id="n1"
    )

    assert engine.evaluate(payload) is None
    book.write_bytes(b'{\n "cells": [2]\n}\n')
    record_run_own_edit.settle_shell_windows(payload)
    book.write_bytes(b'{\n "cells": [3]\n}\n')
    record_run_own_edit.settle_shell_windows(payload)

    replayed = own_edit_journal.replay(base, _journal(repo).get("n.ipynb", []))
    assert replayed == (b'{\n "cells": [2]\n}\n' if journaled else base)


_BOOK_BEFORE = b'{\n "cells": [1]\n}\n'
_BOOK_AFTER = b'{\n "cells": [2]\n}\n'


def _two_run_notebook(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, peer_window: bool = True
) -> Path:
    """A git-shaped repo with a notebook, run B bound to agent ``agentB``, and (by default) an opaque
    window of run B open over it."""
    # outside the repo (which is ``tmp_path``), so run B's sweep never sees the window records.
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path.parent / f"{tmp_path.name}-settings"))
    records = [{"run_id": RUN, "session_id": "S1"}, {"run_id": "runB", "session_id": "S1"}]
    monkeypatch.setattr(run_token, "live_records", lambda root: iter(records))
    run_write_prints.bind_leg(repo, "runB", "agentB")
    for sub in (".git/objects", ".git/refs"):
        (repo / sub).mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    book = repo / "n.ipynb"
    book.write_bytes(_BOOK_BEFORE)
    if peer_window:
        shell_edit_window.open_window(repo, "runB", "agentB", "b1", "python tool.py", str(repo))
    return book


def _notebook_event(repo: Path, event: str, book: Path, agent: str = "agent1", **extra) -> dict:
    payload = _payload(
        repo, "NotebookEdit", {"notebook_path": str(book), "new_source": "2"}, agent_id=agent, tool_use_id="n1",
        hook_event_name=event, **extra,
    )
    return event_dispatch.dispatch_event(payload)


def _book_replay(repo: Path, run: str) -> bytes:
    lines = own_edit_journal.entries(record_dir(repo, run)).get("n.ipynb", [])
    return own_edit_journal.replay(_BOOK_BEFORE, lines)


@pytest.mark.parametrize("peer_window", [False, True])
def test_a_notebook_edit_is_in_its_runs_journal_when_the_call_returns(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, peer_window: bool
) -> None:
    book = _two_run_notebook(repo, monkeypatch, tmp_path, peer_window)

    _notebook_event(repo, "PreToolUse", book)
    book.write_bytes(_BOOK_AFTER)
    _notebook_event(repo, "PostToolUse", book, tool_response={"new_source": "2"})

    assert _book_replay(repo, RUN) == _BOOK_AFTER
    assert own_edit_journal.entries(record_dir(repo, "runB")) == {}
    assert not (record_dir(repo, RUN) / record_run_own_edit.MISS_FILE).exists()

    # the peer's later settle gets no credit, and nothing is journaled a second time.
    record_run_own_edit.settle_shell_windows(_payload(repo, "NotebookEdit", {}, agent_id="agentB"))
    record_run_own_edit.settle_shell_windows(_payload(repo, "NotebookEdit", {}))
    assert own_edit_journal.entries(record_dir(repo, "runB")) == {}
    assert len(_journal(repo)["n.ipynb"]) == 1


@pytest.mark.parametrize("response", [None, {"error": "cell not found"}], ids=["no-post", "refused"])
def test_a_notebook_call_without_a_successful_return_is_not_proven(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, response: dict | None
) -> None:
    book = _two_run_notebook(repo, monkeypatch, tmp_path)

    _notebook_event(repo, "PreToolUse", book)
    book.write_bytes(_BOOK_AFTER)
    if response is not None:
        _notebook_event(repo, "PostToolUse", book, tool_response=response)
    record_run_own_edit.settle_shell_windows(_payload(repo, "NotebookEdit", {}))

    assert _journal(repo) == {}
    misses = (record_dir(repo, RUN) / record_run_own_edit.MISS_FILE).read_text(encoding="utf-8")
    assert "runB" in misses


def test_a_notebook_edit_by_an_agent_of_no_run_leaves_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    book = _two_run_notebook(repo, monkeypatch, tmp_path, peer_window=False)
    # a readable prompt naming no run; an unreadable one is a miss, not an agent of no run.
    monkeypatch.setattr(run_write_prints, "_agent_prompt", lambda *a: "tidy the notebook")

    _notebook_event(repo, "PreToolUse", book, agent="stranger")
    book.write_bytes(_BOOK_AFTER)
    _notebook_event(repo, "PostToolUse", book, agent="stranger", tool_response={"new_source": "2"})

    for run in (RUN, "runB"):
        assert own_edit_journal.entries(record_dir(repo, run)) == {}
        assert not (record_dir(repo, run) / record_run_own_edit.MISS_FILE).exists()
