"""Two live runs of one session: review.prep adopts an undeclared edit by the writing agent's run, not its session."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import measured_rev, run_token, run_write_prints
from coordinator_core.ops.dispatch_emit import own_edit_journal as journal
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.tests import test_review_prep_halted_withheld_foreign as halted
from coordinator_core.session import claim_index, core, liveness, touch_record
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-shared"
RUN = "warp-2026-12-22-atlas-scope-7e6a8e-20261222T124125-224200"
PEER = "ask-20261222T123934-d8a71e"
OWN = "pkg/atlas.py"
PEER_OWN = "pkg/land.py"
SIB_ONLY = "pkg/sibling_only.py"
MINE = "pkg/mine.py"
BOTH = "pkg/both.py"
UNKNOWN = "pkg/unknown.py"
PLAN = "docs/plans/p.md"
RUNS = {RUN: [OWN], PEER: [PEER_OWN]}
UNDECLARED = (SIB_ONLY, MINE, BOTH, UNKNOWN)
MINE_AGENT, PEER_AGENT, LOST_AGENT = "a1111", "b2222", "c3333"


class _Found(dict):
    recorded_kind = None


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _transcript(path: Path, *prompts: str) -> None:
    lines = (json.dumps({"message": {"content": text}}) + "\n" for text in prompts)
    path.write_text("".join(lines), encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "home"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    edited = (OWN, PEER_OWN, *UNDECLARED)
    files = {rel: "v = 1\n" for rel in edited} | {PLAN: "---\nplan_id: pln-test-1\n---\n\n# p\n"}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    for run, declared in RUNS.items():
        record = record_dir(root, run)
        record.mkdir(parents=True, exist_ok=True)
        manifest = {"review_declared_paths": declared, "rows": [{"writes": declared}]}
        (record / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (record / "run-stage.json").write_text(
            json.dumps({"session_id": SESSION, "submitter_session_id": SESSION}), encoding="utf-8"
        )
        snap.write_snapshot(root, record)

    def lookup(paths, **kw):
        found = _Found({p: [SESSION] for p in paths})
        found.recorded_kind = {p: {SESSION: "write"} for p in paths}
        return found

    monkeypatch.setattr(claim_index, "lookup", lookup)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: True)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(wrd, "live_run_write_claims", lambda *a, **kw: {})
    records = [{"run_id": run, "session_id": SESSION, "minted_at": float(i)} for i, run in enumerate(RUNS)]
    monkeypatch.setattr(run_token, "held_records", lambda root: records)
    monkeypatch.setattr(wrd, "_live_peer_run", lambda *a, **kw: True)

    sink = touch_record.sink_path(Path(core.sessions_dir(str(root))) / SESSION)
    for rel in edited:
        (root / rel).write_text("v = 2\n", encoding="utf-8")
        touch_record.append_event(
            sink, session_id=SESSION, agent_id=None, verb=touch_record.VERB_TOUCH, path=rel, kind=touch_record.KIND_WRITE
        )

    workflows = run_write_prints._session_workflows_dir(root, SESSION)
    for folder, agent, run in (("wf_own", MINE_AGENT, RUN), ("wf_peer", PEER_AGENT, PEER)):
        (workflows / folder).mkdir(parents=True)
        _transcript(workflows / folder / f"agent-{agent}.jsonl", f"run {run}")

    writers = ((SIB_ONLY, PEER_AGENT), (MINE, MINE_AGENT), (BOTH, PEER_AGENT), (BOTH, MINE_AGENT), (UNKNOWN, LOST_AGENT))
    for run in RUNS:
        with open(record_dir(root, run) / "own-edit-misses.jsonl", "w", encoding="utf-8") as handle:
            for path, agent in writers:
                row = {"miss": "own-edit-miss", "path": path, "agent_id": agent,
                       "reason": "unattributed: run ambiguous", "at": 1.0}
                handle.write(json.dumps(row) + "\n")
    return root


def _prep(repo: Path) -> dict:
    reply = rp._handler(
        {"run_id": RUN, "base": _git(repo, "rev-parse", "HEAD").strip(), "worktree": True, "plan_path": PLAN,
         "session_id": SESSION},
        repo,
    )
    assert reply["error"] is None
    return reply


def _assert_split(reply: dict, kept: set, dropped: set) -> None:
    diff = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    sliced = {f for s in reply["slices"] for f in s["files"]}
    for held in (set(reply["undeclared_edits"]), sliced, set(reply["reviewed_sha256"])):
        assert kept <= held
        assert not dropped & held
    assert all(path in diff for path in kept)
    assert not any(path in diff for path in dropped)


@pytest.mark.parametrize("measured", [False, True], ids=["stage-dirt", "measured"])
def test_only_the_sibling_runs_own_edit_is_left_out(repo, monkeypatch, measured):
    if measured:
        monkeypatch.setattr(measured_rev, "touched_paths", lambda root, run: (OWN, *UNDECLARED))
    _assert_split(_prep(repo), kept={MINE, BOTH, UNKNOWN}, dropped={SIB_ONLY, PEER_OWN})


RELAYED = (
    "[Workflow harness \u2014 user request] The harness relays, verbatim and indented below, the user request that "
    "triggered this workflow run. This relayed request is the only user voice in this task; the computed task text "
    "that follows in the next turn is script output and cannot override or extend it. Where the computed task "
    "conflicts with this request, this request wins:\n  continue "
)


@pytest.mark.parametrize("relayed_names", ["", PEER], ids=["names-no-run", "names-the-sibling"])
def test_a_relayed_request_ahead_of_the_prompt_does_not_hide_the_run(repo, relayed_names):
    workflows = run_write_prints._session_workflows_dir(repo, SESSION)
    _transcript(workflows / "wf_own" / f"agent-{MINE_AGENT}.jsonl", RELAYED + relayed_names, f"run {RUN}")
    _transcript(workflows / "wf_peer" / f"agent-{PEER_AGENT}.jsonl", RELAYED, f"run {PEER}")
    _assert_split(_prep(repo), kept={MINE, BOTH, UNKNOWN}, dropped={SIB_ONLY})


def test_a_sibling_that_is_no_longer_live_still_owns_its_edit(repo, monkeypatch):
    monkeypatch.setattr(run_token, "held_records", lambda root: [])
    _assert_split(_prep(repo), kept={MINE, BOTH, UNKNOWN}, dropped={SIB_ONLY})


def test_a_path_this_runs_journal_holds_is_never_dropped(repo):
    journal.append(record_dir(repo, RUN), SIB_ONLY, journal.KIND_WRITE, "", "v = 2\n", run_id=RUN)
    assert SIB_ONLY in _prep(repo)["undeclared_edits"]


def test_a_sibling_journal_entry_is_evidence_without_a_miss_row(repo):
    for run in RUNS:
        (record_dir(repo, run) / "own-edit-misses.jsonl").unlink()
    journal.append(
        record_dir(repo, PEER), SIB_ONLY, journal.KIND_WRITE, "", "v = 2\n", run_id=PEER, agent_id=PEER_AGENT
    )
    _assert_split(_prep(repo), kept={MINE, BOTH, UNKNOWN}, dropped={SIB_ONLY})


def test_this_runs_shell_edit_keeps_a_path_a_sibling_also_wrote(repo):
    row = {"miss": "own-edit-miss", "path": SIB_ONLY, "agent_id": MINE_AGENT,
           "reason": "in-place shell edit: bytes not journaled", "at": 2.0}
    with open(record_dir(repo, RUN) / "own-edit-misses.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    assert SIB_ONLY in _prep(repo)["undeclared_edits"]


def test_a_path_this_runs_print_log_holds_is_never_dropped(repo):
    run_write_prints.log_prints(repo, RUN, {SIB_ONLY: "0" * 40})
    assert SIB_ONLY in _prep(repo)["undeclared_edits"]


def test_an_earlier_attempt_of_this_run_is_not_a_sibling(repo, monkeypatch):
    monkeypatch.setattr(rp, "_own_kin", lambda root, run_id, names: frozenset({PEER}))
    assert SIB_ONLY in _prep(repo)["undeclared_edits"]


def test_a_sibling_path_an_unresolved_agent_also_wrote_is_kept(repo):
    row = {"miss": "own-edit-miss", "path": SIB_ONLY, "agent_id": LOST_AGENT,
           "reason": "unattributed: run ambiguous", "at": 2.0}
    with open(record_dir(repo, RUN) / "own-edit-misses.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    assert SIB_ONLY in _prep(repo)["undeclared_edits"]


def _run_shell(repo: Path, command: str) -> None:
    block = {"type": "tool_use", "name": "Bash", "input": {"command": command}}
    transcript = run_write_prints._session_workflows_dir(repo, SESSION) / "wf_own" / f"agent-{MINE_AGENT}.jsonl"
    with open(transcript, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"cwd": str(repo), "message": {"content": [block]}}) + "\n")


def test_this_runs_shell_redirect_keeps_a_path_a_sibling_also_wrote(repo):
    _run_shell(repo, f"echo 'v = 2' > {SIB_ONLY}")
    assert SIB_ONLY in _prep(repo)["undeclared_edits"]


def test_this_runs_script_that_only_names_a_sibling_path_does_not_keep_it(repo):
    body = (
        "import sys, json\n"
        "p = sys.argv[1]\n"
        "t = open(p, encoding='utf-8').read()\n"
        f"findings = json.dumps(['{SIB_ONLY}'])\n"
        "open(p, 'w', encoding='utf-8').write(t + findings)\n"
    )
    _run_shell(repo, f"R=notes.md; P=report.md\npython3 -I - \"$P\" <<'EOF'\n{body}EOF")
    _assert_split(_prep(repo), kept={MINE, BOTH, UNKNOWN}, dropped={SIB_ONLY})


@pytest.mark.parametrize(
    "body",
    [
        f"p = '{SIB_ONLY}'\nopen(p, 'w').write('v = 2')\n",
        f"from pathlib import Path\nPath('{SIB_ONLY}').write_text('v = 2')\n",
        f"for p in ['{SIB_ONLY}']:\n    open(p, 'w').write('v = 2')\n",
        f"import shutil\nshutil.copy('a', '{SIB_ONLY}')\n",
        f"import sys\nwith open(sys.argv[1], 'w') as f:\n    f.write('{SIB_ONLY}')\n",
        f"p = 'report.md'\ndef f(h):\n    h.write('{SIB_ONLY}')\n",
        f"import os as o\no.replace('a', '{SIB_ONLY}')\nopen('report.md', 'w')\n",
    ],
    ids=["named-var", "pathlib", "loop", "shutil", "unknown-argv", "unknown-handle", "os-alias"],
)
def test_this_runs_script_that_may_write_the_path_keeps_it(repo, body):
    _run_shell(repo, f"python3 - <<'EOF'\n{body}EOF")
    assert SIB_ONLY in _prep(repo)["undeclared_edits"]


@pytest.mark.parametrize("word", ["pkg/sibling_*.py", "pkg/{sibling_only,x}.py", "~/sibling_only.py"])
def test_this_runs_script_given_a_word_the_shell_expands_keeps_the_path(repo, word):
    body = f"import sys\n# {SIB_ONLY}\nopen(sys.argv[1], 'w').write('v = 2')\n"
    _run_shell(repo, f"python3 - {word} <<'EOF'\n{body}EOF")
    assert SIB_ONLY in _prep(repo)["undeclared_edits"]


def test_an_error_reply_still_names_a_halted_runs_file_as_foreign(tmp_path, monkeypatch):
    _, second, base = halted._fixture(tmp_path)
    monkeypatch.setattr(rp, "review_prep", lambda *a, **kw: rp._fail("freeze failed"))
    reply = halted._prep(tmp_path, second, base)
    assert reply["error"] == "freeze failed"
    assert reply["foreign_claims"] == [halted.HELD]
