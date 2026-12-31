"""review.prep names the files a run agent changed from the shell, with the hunks no record attributes.

The run has an agent transcript and no journal entry for the edit. The stage snapshot holds the edited bytes,
so the run's own view of those files is HEAD.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.git import git_objects
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops import review_prep as rp
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import own_edit_journal, own_edit_recover, run_token, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261222T100000-aaaaaa"
PEER = "ask-20261222T100001-bbbbbb"
SESSION = "sess-own"
EXEC, FIX = "agent-exec", "agent-fix"
HOOK = "pkg/hook.py"
GATE = "pkg/gate.py"
OTHER = "pkg/other.py"

HEAD = ["A = 1", "B = 2", "C = 3", "D = 4", "E = 5", "F = 6", "G = 7", "H = 8"]
HOOK_TREE = [*HEAD, "def run_hook_helper():", "    return 'hook'"]
PEER_LINE = "A = 'peer-owned'"
GATE_TREE = [PEER_LINE, *HEAD[1:], "def run_gate_helper():", "    return 'gate'"]
OTHER_TREE = [*HEAD, "I = 9"]
RUN_MARKS = ("run_hook_helper", "run_gate_helper")

PY_HEREDOC = (
    "cd pkg; python3 - <<'EOF'\n"
    "for f in ('hook.py', 'gate.py'):\n"
    "    open(f, 'a').write('x')\n"
    "EOF"
)
SHELL_FORMS = {
    "sed": ["sed -i '' 's/a/b/' pkg/hook.py pkg/gate.py"],
    "cat": ["cd pkg && cat >> hook.py <<'EOF'\nx\nEOF", "cd pkg && cat >> gate.py <<'EOF'\nx\nEOF"],
}


class _Found(dict):
    recorded_kind = None


def _text(lines: list) -> str:
    return "\n".join(lines) + "\n"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _put(repo: Path, rel: str, lines: list) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_bytes(_text(lines).encode("utf-8"))


def _init(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "core.autocrlf", "false")
    for rel in (HOOK, GATE, OTHER):
        _put(repo, rel, HEAD)
    _put(repo, "docs/plans/p.md", ["---", "plan_id: pln-test-1", "---", "", "# p"])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")


def _declare(repo: Path, *paths: str) -> None:
    rdir = record_dir(repo, RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": sorted(paths)}), encoding="utf-8")


def _stage_dirt(repo: Path, *paths: str) -> None:
    rdir = record_dir(repo, RUN)
    (rdir / "stage-dirt-blobs").mkdir(exist_ok=True)
    shas = {}
    for rel in paths:
        data = (repo / rel).read_bytes()
        shas[rel] = git_objects.write_object(resolve_git_common_dir(repo), b"blob", data)
        (rdir / "stage-dirt-blobs" / shas[rel]).write_bytes(data)
    (rdir / "stage-dirt.json").write_text(
        json.dumps({"marker_ns": 1, "pre_stage": shas, "schema": 3}), encoding="utf-8"
    )


def _halted_peer_claims_gate_line(repo: Path) -> None:
    rdir = record_dir(repo, PEER)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": [GATE]}), encoding="utf-8")
    (rdir / "halted.json").write_text(json.dumps({"status": "halted", "halted": "x"}), encoding="utf-8")
    own_edit_journal.append(rdir, GATE, own_edit_journal.KIND_EDIT, "A = 1\n", PEER_LINE + "\n", run_id=PEER)


def _transcripts(repo: Path, config: Path, agents: dict) -> None:
    """Each of ``agents`` is bound to the run and ran its Bash commands from the repo root."""
    previous = os.environ.get("CLAUDE_CONFIG_DIR")
    os.environ["CLAUDE_CONFIG_DIR"] = str(config)
    try:
        rdir = record_dir(repo, RUN)
        (rdir / "run-stage.json").write_text(json.dumps({"session_id": SESSION}), encoding="utf-8")
        folder = run_write_prints._session_workflows_dir(repo, SESSION) / "wf_1"
        folder.mkdir(parents=True, exist_ok=True)
        for agent, commands in agents.items():
            assert run_write_prints.bind_leg(repo, RUN, agent)
            rows = [{"message": {"content": f"run {RUN}"}}]
            rows += [
                {"cwd": str(repo), "message": {"content": [
                    {"type": "tool_use", "id": str(i), "name": "Bash", "input": {"command": c}}
                ]}}
                for i, c in enumerate(commands)
            ]
            (folder / f"agent-{agent}.jsonl").write_text(
                "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows), encoding="utf-8"
            )
    finally:
        if previous is None:
            os.environ.pop("CLAUDE_CONFIG_DIR")
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = previous


def _isolate(monkeypatch: pytest.MonkeyPatch, config: Path) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: False)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _init(root)
    _isolate(monkeypatch, tmp_path / "claude")
    return root


def _build(repo: Path, agents: dict) -> None:
    """HOOK and GATE are run-edited and pre-stage, GATE also holds a halted peer's line, OTHER slices normally."""
    _put(repo, HOOK, HOOK_TREE)
    _put(repo, GATE, GATE_TREE)
    _put(repo, OTHER, OTHER_TREE)
    _declare(repo, HOOK, GATE, OTHER)
    _stage_dirt(repo, HOOK, GATE)
    _halted_peer_claims_gate_line(repo)
    _transcripts(repo, repo.parent / "claude", agents)


def _params(repo: Path) -> dict:
    return {
        "run_id": RUN, "base": _git(repo, "rev-parse", "HEAD").strip(), "worktree": True,
        "plan_path": "docs/plans/p.md", "session_id": SESSION,
    }


def _frozen(reply: dict) -> str:
    return "".join(Path(s["diff_path"]).read_text(encoding="utf-8") for s in reply["slices"])


def _entries(reply: dict) -> dict:
    return {e["path"]: e for e in reply.get("unattributed_edits") or []}


def _hunk_text(entry: dict) -> str:
    return "\n".join(h["text"] for h in entry["hunks"])


def _assert_both_named(reply: dict) -> None:
    entries = _entries(reply)
    assert set(entries) == {HOOK, GATE}, reply
    for path, mark in zip((HOOK, GATE), RUN_MARKS):
        assert mark in _hunk_text(entries[path]), entries[path]
        assert all(h["lines"] for h in entries[path]["hunks"])
    assert not [x for x in reply["excluded"] if x["reason"] == "no-delta" and x["path"] in entries]


@pytest.mark.parametrize(
    "agents",
    [
        {EXEC: [PY_HEREDOC]},
        {EXEC: SHELL_FORMS["sed"]},
        {EXEC: SHELL_FORMS["cat"]},
        {EXEC: ["git status"], FIX: [PY_HEREDOC]},
    ],
    ids=["python-heredoc", "sed-i", "cat-append", "fix-leg"],
)
def test_shell_edited_files_are_named_with_their_hunks(repo: Path, agents: dict) -> None:
    _build(repo, agents)

    reply = rp._handler(_params(repo), repo)

    assert reply["error"] is None, reply
    assert [s["files"] for s in reply["slices"]] == [[OTHER]], reply
    _assert_both_named(reply)
    assert not any(mark in _frozen(reply) for mark in RUN_MARKS)


def test_a_peer_claimed_hunk_is_neither_sliced_nor_listed(repo: Path) -> None:
    _build(repo, {EXEC: [PY_HEREDOC]})

    reply = rp._handler(_params(repo), repo)

    assert "peer-owned" not in _frozen(reply)
    assert not any("peer-owned" in _hunk_text(e) for e in reply["unattributed_edits"])


def test_a_shell_edited_file_equal_to_head_is_named_with_no_hunk(repo: Path) -> None:
    _put(repo, OTHER, OTHER_TREE)
    _declare(repo, HOOK, OTHER)
    _transcripts(repo, repo.parent / "claude", {EXEC: [PY_HEREDOC]})

    reply = rp._handler(_params(repo), repo)

    assert reply["error"] is None, reply
    assert reply["unattributed_edits"] == [
        {"path": HOOK, "hunks": [], "cause": "written from the shell; the file equals HEAD"}
    ]


def test_every_declared_path_unattributed_errors_with_each_file_and_hunk(repo: Path) -> None:
    _put(repo, HOOK, HOOK_TREE)
    _put(repo, GATE, GATE_TREE)
    _declare(repo, HOOK, GATE)
    _stage_dirt(repo, HOOK, GATE)
    _transcripts(repo, repo.parent / "claude", {EXEC: [PY_HEREDOC]})

    reply = rp._handler(_params(repo), repo)

    assert all(part in reply["error"] for part in (HOOK, GATE, *RUN_MARKS)), reply
    assert not reply.get("verdict") and not reply.get("review_skip"), reply


def test_a_refused_attribution_still_names_the_shell_edit(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(repo, HOOK, HOOK_TREE)
    _declare(repo, HOOK)
    _transcripts(repo, repo.parent / "claude", {EXEC: [PY_HEREDOC]})
    monkeypatch.setattr(rp, "_peer_evidence", lambda *a, **kw: {HOOK: (PEER,)})
    refused = rp._PathView(None, False, False, (("refused", PEER),))
    monkeypatch.setattr(rp, "_own_hunk_views", lambda *a, **kw: {HOOK: refused})

    reply = rp._handler(_params(repo), repo)

    assert HOOK in reply["error"] and "run_hook_helper" in reply["error"], reply
    assert [e["path"] for e in reply["unattributed_edits"]] == [HOOK]


def test_a_read_only_command_leaves_a_no_delta_file_as_no_delta(repo: Path) -> None:
    _put(repo, OTHER, OTHER_TREE)
    _declare(repo, HOOK, OTHER)
    reads = ["sed -n 1,5p pkg/hook.py", "git diff -- pkg/hook.py > out.txt", "cd pkg && grep -n A hook.py 2>/dev/null"]
    _transcripts(repo, repo.parent / "claude", {EXEC: reads})

    reply = rp._handler(_params(repo), repo)

    assert "unattributed_edits" not in reply, reply
    assert {"path": HOOK, "reason": "no-delta"} in reply["excluded"], reply


def test_a_second_call_returns_the_same_entries(repo: Path) -> None:
    _build(repo, {EXEC: [PY_HEREDOC]})

    first = rp._handler(_params(repo), repo)
    second = rp._handler(_params(repo), repo)

    assert second["unattributed_edits"] == first["unattributed_edits"]
    stored = rp.stored_reply_for_run(repo, SESSION, _params(repo)["base"], run_key=RUN)
    assert stored["unattributed_edits"] == first["unattributed_edits"]


def test_a_here_string_does_not_swallow_the_write_after_it(repo: Path) -> None:
    _declare(repo, HOOK)
    _transcripts(repo, repo.parent / "claude", {EXEC: ["grep -c x <<< word\necho x >> pkg/hook.py"]})

    assert own_edit_recover.shell_writes(repo, RUN, [HOOK]) == {HOOK}


def test_hunk_text_and_hunk_count_are_capped(repo: Path) -> None:
    head = [f"line_{i} = {i}" for i in range(4 * rp._HUNKS_PER_PATH_CAP)]
    tree = [f"changed_{i} = {i}" if i % 2 == 0 else line for i, line in enumerate(head)]
    tree[0] = "x" * (2 * rp._HUNK_TEXT_CAP)
    head_bytes, tree_bytes = _text(head).encode("utf-8"), _text(tree).encode("utf-8")

    hunks = rp._unattributed_hunks(repo, RUN, HOOK, head_bytes, tree_bytes, head_bytes)

    assert len(hunks) == rp._HUNKS_PER_PATH_CAP
    assert len(hunks[0]["text"]) == rp._HUNK_TEXT_CAP and hunks[0]["cut"]
    assert hunks[-1]["cut"]


def test_the_invoke_cli_reply_carries_unattributed_edits(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _init(root)
    _build(root, {EXEC: [PY_HEREDOC]})
    engine = Path(__file__).resolve().parents[3]
    env = dict(os.environ, CLAUDE_CONFIG_DIR=str(tmp_path / "claude"))
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(engine), env.get("PYTHONPATH")]))

    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "--repo", str(root), "review.prep",
         json.dumps(_params(root))],
        capture_output=True, text=True, cwd=str(root), timeout=300, env=env, **no_console_creationflags(),
    )

    assert proc.returncode == 0, (proc.returncode, proc.stdout[-2000:], proc.stderr[-2000:])
    out = json.loads(proc.stdout[proc.stdout.index("{"):])
    _assert_both_named(out.get("result", out))
