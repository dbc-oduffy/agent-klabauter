"""run-own-edit-replay.py over a temp repo with one run commit holding one file per verdict group."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

BIN = Path(__file__).resolve().parents[1]
RUN = "ask-20261220T000000-aaaaaa"
SESSION = "replaysession"
AGENT = "a0000000000000001"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load(monkeypatch):
    monkeypatch.syspath_prepend(str(BIN))
    spec = importlib.util.spec_from_file_location("run_own_edit_replay", BIN / "run-own-edit-replay.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._bootstrap()
    return module


def _git(root: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    git_setup.run(["git", "-C", str(root), "-c", "core.autocrlf=false", "-c", "core.hooksPath=none", *args],
                   check=True, capture_output=True, env=env, creationflags=_NO_WINDOW)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _call(number: int, name: str, tool_input: dict, cwd: Path) -> dict:
    return {"timestamp": f"2026-12-20T00:00:{number:02d}Z", "cwd": str(cwd), "message": {
        "content": [{"type": "tool_use", "id": f"t{number}", "name": name, "input": tool_input}]}}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    names = ["held.py", "fixed.py", "still.py", "opaque.py"]
    for name in names:
        _write(root / name, "one\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    for name in names:
        _write(root / name, "two\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", f"C1: work\n\nInline-Review: applies {RUN}.review-wave-bookkeeping\n"
                                f"Session-Id: {SESSION}")

    record = root / "state" / "warp" / RUN
    _write(record / "manifest.json", json.dumps({"rows": [{"id": "C1", "writes": names}]}))
    _write(record / "run-stage.json", json.dumps({"session_id": SESSION}))
    _write(record / "own-edits.jsonl", json.dumps(
        {"path": "held.py", "kind": "edit", "old": "one", "new": "two", "replace_all": False}) + "\n")

    calls = [
        _call(1, "Edit", {"file_path": str(root / "held.py"), "old_string": "one", "new_string": "two"}, root),
        _call(2, "Bash", {"command": "cat > fixed.py <<'EOF'\ntwo\nEOF\n"}, root),
        _call(3, "Edit", {"file_path": str(root / "still.py"), "old_string": "one", "new_string": "other"}, root),
        _call(4, "Bash", {"command": "python3 - <<'EOF'\nopen('opaque.py','w').write('two\\n')\nEOF\n"}, root),
    ]
    prompt = {"type": "user", "message": {"role": "user", "content": f"Work for run {RUN}."}}
    slug = "".join(c if c.isalnum() else "-" for c in str(root))
    agents = tmp_path / "config" / "projects" / slug / SESSION / "subagents"
    # a forked transcript repeats the same call ids; each call is rebuilt once.
    for agent in (AGENT, "a0000000000000002"):
        _write(agents / f"agent-{agent}.jsonl",
               "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in [prompt, *calls]))
    return root


def test_one_file_per_group(repo, capsys, monkeypatch):
    tool = _load(monkeypatch)
    assert tool.main(["--repo-root", str(repo), "--since", "2000-01-01"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:7] == [
        "run commits: 1",
        "declared files: 4",
        "refused before: 3",
        "refused after: 1",
        "not reconstructable: 1",
        "refused before, accepted after: 1",
        "accepted before, refused after: 0",
    ]
    assert not (repo / "state" / "warp" / RUN / "agent_runs.json").exists()


def test_refused_needs_the_exact_recorded_hunks(monkeypatch):
    tool = _load(monkeypatch)
    entry = {"kind": "edit", "old": "one", "new": "two", "replace_all": False}
    assert not tool.refused("f", b"one\nx\n", b"two\nx\n", [entry])
    assert tool.refused("f", b"one\nx\n", b"two\ny\n", [entry])
    assert tool.refused("f", b"one\nx\n", b"two\nx\n", [])
