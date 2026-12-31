"""A leg that writes for a run after its executor (review fix leg, codex leg) is recorded as the run's own.

Each case drives the hook entry points an executor and a fix leg really hit -- `record_run_own_edit.check`
(PreToolUse journal) and `run_write_prints.record_write` (PostToolUse print), or `record_codex_writes` for a
codex leg -- then reads the record back with `run_write_prints.read`, `own_edit_journal.entries` and
`hunk_provenance.recorded_own_delta` after `halted_record_commit._record_withheld_own_delta` ran.

Cause (a) as the plan words it (a same-session unbound fix leg) resolves at HEAD through the held-`rel`
branch, so its case is a green control. Cause (c) was red at HEAD and is green; cause (b) is xfail until Bash writes are observed.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    halt_refire,
    halted_record_commit,
    halted_run,
    halted_run_landed,
    halted_withheld_index,
    hunk_provenance,
    kept_work,
    own_edit_journal,
    run_token,
    run_write_prints,
)
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import joint_leg_verdict as jlv
from coordinator_core.ops.dispatch_emit import land_run_joint as joint
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_halted_record_withhold_own_delta import (  # noqa: F401
    RECORD,
    RUN,
    SHARED,
    _blob,
    _halted_run,
    _put,
    _text,
    repo,
)
from coordinator_core.write_guards import _repo_root, record_run_own_edit

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SESSION = "S1"
EXECUTOR = "agentA"
FIX_LEG = "agentB"
WITHHELD = {SHARED: "halt-record-only"}


@pytest.fixture
def live(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The run is live and the session minted it; HEAD holds SHARED as `_text({})`."""
    monkeypatch.setattr(_repo_root, "resolve_repo_root", lambda cwd=None: str(repo))
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([{"run_id": RUN, "session_id": SESSION}]))
    _halted_run(repo, pre=_text({}), tree=_text({}))
    for agent in (EXECUTOR, FIX_LEG):
        run_write_prints.bind_leg(repo, RUN, agent)
    return repo


def _hook(root: Path, agent: str, tool: str, tool_input: dict, session: str = SESSION, data: bytes | None = None) -> None:
    """One subagent tool call as the hooks see it: PreToolUse journal, the tool's own write of `data`, PostToolUse print."""
    payload = {"tool_name": tool, "tool_input": tool_input, "session_id": session, "agent_id": agent, "cwd": str(root)}
    record_run_own_edit.check(payload)
    if data is not None:
        Path(tool_input["file_path"]).write_bytes(data)
    run_write_prints.record_write(
        root, session, agent, tool_input["file_path"], tool_input if tool == "Edit" else None
    )


def _executor_writes(root: Path, text: bytes) -> None:
    _hook(root, EXECUTOR, "Write", {"file_path": str(root / SHARED), "content": text.decode("utf-8")}, data=text)


def _fix_leg_edits(root: Path, old: str, new: str, session: str = SESSION) -> None:
    path = root / SHARED
    path.write_text(path.read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8")
    _hook(root, FIX_LEG, "Edit", {"file_path": str(path), "old_string": old, "new_string": new}, session)


def _delta(root: Path, own=()) -> dict:
    halted_record_commit._record_withheld_own_delta(root, RECORD, WITHHELD, [], RUN, own=own)
    return hunk_provenance.recorded_own_delta(root, RUN)


def test_same_session_unbound_fix_leg_edit_after_the_executor_is_the_runs_own(live: Path) -> None:
    """Control for cause (a): a fix leg of the driving session, unbound in agent_runs.json, edits what the
    executor wrote; `resolve_run` credits it by the held-`rel` branch, so this passes at HEAD."""
    _executor_writes(live, _text({8: "OWN"}))

    _fix_leg_edits(live, "OWN", "FIXED")

    worktree = (live / SHARED).read_bytes()
    assert run_write_prints.read(live, RUN)[SHARED] == kept_work.blob_sha(worktree)
    assert {e.get("agent_id") for e in own_edit_journal.entries(record_dir(live, RUN))[SHARED]} == {EXECUTOR, FIX_LEG}
    assert _blob(live, _delta(live)[SHARED]) == worktree


def test_a_fix_leg_of_a_session_that_does_not_own_the_run_is_not_credited(live: Path) -> None:
    """AC4 side of (a): a session that neither minted nor drives the run never gets its write printed or
    journaled as the run's, so the print stays at the executor's bytes."""
    _executor_writes(live, _text({8: "OWN"}))
    executor_print = run_write_prints.read(live, RUN)[SHARED]

    _fix_leg_edits(live, "OWN", "STRANGER", session="S2")

    assert run_write_prints.read(live, RUN)[SHARED] == executor_print
    assert FIX_LEG not in {e.get("agent_id") for e in own_edit_journal.entries(record_dir(live, RUN))[SHARED]}


NEW_FILE = "src/created_by_the_run.py"


def test_a_file_the_executor_created_and_the_fix_leg_edited_is_the_runs_own_with_the_post_fix_blob(live: Path) -> None:
    """N1: a path absent from HEAD and from the write baseline, created by the executor and then edited by the
    review fix leg, is printed at the post-fix bytes, journaled for both agents, and the run's withheld-own-delta
    carries the post-fix blob (never `unlandable`)."""
    path = live / NEW_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    _hook(live, EXECUTOR, "Write", {"file_path": str(path), "content": "alpha\nOWN\nomega\n"}, data=b"alpha\nOWN\nomega\n")
    path.write_text("alpha\nFIXED\nomega\n", encoding="utf-8")
    _hook(live, FIX_LEG, "Edit", {"file_path": str(path), "old_string": "OWN", "new_string": "FIXED"})

    post_fix = path.read_bytes()
    assert run_write_prints.read(live, RUN)[NEW_FILE] == kept_work.blob_sha(post_fix)
    entries = own_edit_journal.entries(record_dir(live, RUN))[NEW_FILE]
    assert [e.get("agent_id") for e in entries] == [EXECUTOR, FIX_LEG]
    halted_record_commit._record_withheld_own_delta(live, RECORD, {NEW_FILE: "halt-record-only"}, [], RUN)
    delta = hunk_provenance.recorded_own_delta(live, RUN)
    assert _blob(live, delta[NEW_FILE]) == post_fix


OTHER_RUN = "ask-20261015T000001-bbbbbb"
OTHER_FILE = "src/other_run.py"


def _git(root: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, **no_console_creationflags(),
    )
    return done.stdout.decode("utf-8")


@pytest.fixture
def joint_env(live: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """`live` plus a second halted run, so `dispatch.land_run`'s joint mode lands both; the test leg and its
    launch are stubbed to a fresh green verdict."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "t")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "t@t")
    monkeypatch.setattr(halted_run_landed, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(joint, "confirm_cycle", lambda root, ids: True)
    monkeypatch.setattr(joint, "run_leg", lambda *a, **k: (_ for _ in ()).throw(AssertionError("leg ran in the op")))
    monkeypatch.setattr(jlv, "launch", lambda root, ids, key, spawn=None: True)
    real_key = jlv.leg_key

    def keyed(head_sha, ids, union, composed, root, seeds):
        key = real_key(head_sha, ids, union, composed, root, seeds)
        jlv._write_record(root, ids, {"key": key, "verdict": "green", "detail": "detail"})
        return key

    monkeypatch.setattr(jlv, "leg_key", keyed)
    return live


def _halt_both(root: Path) -> None:
    """RUN withholds NEW_FILE (absent from its base) and OTHER_RUN withholds OTHER_FILE; both are halted
    `co_tenant_wait` runs with a recorded base commit."""
    head = _git(root, "rev-parse", "HEAD").strip()
    _put(root, OTHER_FILE, b"other = 1\n")
    for run_id, rel in ((RUN, NEW_FILE), (OTHER_RUN, OTHER_FILE)):
        rd = record_dir(root, run_id)
        rd.mkdir(parents=True, exist_ok=True)
        halted_run.write_halt_marker(rd, halted="co_tenant_wait", sizing_rel=None, run_base_sha=head)
        halted_run.record_withheld(rd, {rel: "hunks"})
        (rd / "manifest.json").write_text(json.dumps({"write_baseline": {}}), encoding="utf-8")
        if run_id == OTHER_RUN:
            blob = _git(root, "hash-object", "-w", "--", OTHER_FILE).strip()
            (rd / halt_refire.WITHHELD_OWN_DELTA_FILE).write_text(
                json.dumps({"paths": {OTHER_FILE: {"blob": blob}}}), encoding="utf-8"
            )
        halted_withheld_index.add_run(root, run_id, [rel])


def _land_both(root: Path) -> dict:
    _halt_both(root)
    return joint.land_now(root, root, {"joint": [RUN, OTHER_RUN]})


def _executor_creates_then_fix_leg_edits(root: Path, *, executor_observed: bool) -> bytes:
    path = root / NEW_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("alpha\nOWN\nomega\n", encoding="utf-8")
    if executor_observed:
        _hook(root, EXECUTOR, "Write", {"file_path": str(path), "content": "alpha\nOWN\nomega\n"})
    path.write_text("alpha\nFIXED\nomega\n", encoding="utf-8")
    _hook(root, FIX_LEG, "Edit", {"file_path": str(path), "old_string": "OWN", "new_string": "FIXED"})
    return path.read_bytes()


@pytest.mark.parametrize("executor_observed", [True, False], ids=["journaled", "executor-write-unjournaled"])
def test_n1_land_lands_the_file_the_executor_created_and_the_fix_leg_edited_with_the_post_fix_blob(
    joint_env: Path, executor_observed: bool
) -> None:
    """N1 land leg: the run's base lacks NEW_FILE; the executor creates it (its Write journaled, or a write no
    hook saw), the review fix leg edits it, the run halts; `dispatch.land_run` commits the post-fix bytes."""
    post_fix = _executor_creates_then_fix_leg_edits(joint_env, executor_observed=executor_observed)

    reply = _land_both(joint_env)

    assert reply["committed"] is True, reply
    assert _git(joint_env, "show", f"HEAD:{NEW_FILE}").encode("utf-8") == post_fix
    assert b"FIXED" in post_fix and b"OWN" not in post_fix


_BASH_REWRITE_UNOBSERVED = pytest.mark.xfail(
    strict=True,
    reason="a Bash write is observed by no hook, so it reads as a peer edit; needs postuse_advisory_dispatch.py",
)


def _bash_rewrites(root: Path, old: str, new: str) -> None:
    """A write no hook sees (formatter, `sed`, a script): neither a print nor a journal entry records it."""
    path = root / SHARED
    path.write_text(path.read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8")


@_BASH_REWRITE_UNOBSERVED
def test_fix_leg_edit_after_an_unprinted_bash_rewrite_of_the_runs_bytes_is_printed(live: Path) -> None:
    """Cause (b), AC1: the executor's bytes were rewritten by a Bash route, so the fix leg's Edit started from
    bytes other than the run's last print; `_peer_edit_since_last_print` reads that as a peer and `drop`s the
    print. Red at HEAD: the print is absent, not the worktree's blob."""
    _executor_writes(live, _text({8: "OWN"}))
    _bash_rewrites(live, "line3", "FORMATTED")

    _fix_leg_edits(live, "OWN", "FIXED")

    assert run_write_prints.read(live, RUN).get(SHARED) == kept_work.blob_sha((live / SHARED).read_bytes())


def test_fix_leg_edit_after_an_unprinted_bash_rewrite_is_journaled_with_the_fix_legs_agent_id(live: Path) -> None:
    """Cause (b), AC1 journal side: the Edit is journaled for the fix leg whichever way the print goes (the
    PreToolUse recorder does not read prints), so this passes at HEAD and must stay passing."""
    _executor_writes(live, _text({8: "OWN"}))
    _bash_rewrites(live, "line3", "FORMATTED")

    _fix_leg_edits(live, "OWN", "FIXED")

    assert own_edit_journal.entries(record_dir(live, RUN))[SHARED][-1]["agent_id"] == FIX_LEG


@pytest.mark.xfail(
    strict=True,
    reason="cause (b): an unobserved Bash rewrite cannot be told from a peer's edit in a shared file; crediting it "
    "swept a peer's hunks into example-retrieval-repo-ue-addon SC08 (a2a6901729). Needs a Bash/formatter write observer.",
)
def test_withheld_own_delta_after_a_bash_rewrite_and_a_fix_leg_edit_carries_the_worktree_blob(live: Path) -> None:
    """Cause (b), AC2: the run's withheld-own-delta must carry the post-fix bytes. The Bash rewrite is in
    neither the prints nor the journal, so the replayed journal omits it. Red at HEAD."""
    _executor_writes(live, _text({8: "OWN"}))
    _bash_rewrites(live, "line3", "FORMATTED")
    _fix_leg_edits(live, "OWN", "FIXED")

    assert _blob(live, _delta(live)[SHARED]) == (live / SHARED).read_bytes()


def _codex_stream(root: Path, rel: str) -> Path:
    stream = root / "codex-stdout.jsonl"
    event = {"item": {"type": "file_change", "status": "completed", "changes": [{"path": str(root / rel), "kind": "update"}]}}
    stream.write_text(json.dumps(event) + "\n", encoding="utf-8")
    return stream


def _codex_leg(root: Path, data: bytes) -> None:
    """One codex leg as the headless host runs it: the tailer starts, codex writes SHARED, the stream names it."""
    stream = root / "codex-stdout.jsonl"
    tailer = run_write_prints.CodexWriteTailer(root, RUN, stream)
    (root / SHARED).write_bytes(data)
    _codex_stream(root, SHARED)
    tailer._drain()
    run_write_prints.record_codex_writes(root, RUN, stream)


def test_codex_leg_write_is_printed(live: Path) -> None:
    """Cause (c), print side: `record_codex_writes` prints the codex leg's bytes; passes at HEAD."""
    (live / SHARED).write_bytes(_text({5: "CODEX"}))

    got = run_write_prints.record_codex_writes(live, RUN, _codex_stream(live, SHARED))

    assert got == [SHARED]
    assert run_write_prints.read(live, RUN) == {SHARED: kept_work.blob_sha(_text({5: "CODEX"}))}


def test_codex_leg_write_appends_to_the_own_edit_journal(live: Path) -> None:
    """Cause (c), AC3: a codex-backend leg's write is in `own-edits.jsonl` as well as the prints.
    Red at HEAD: `record_codex_writes` calls `record` only, so the journal holds nothing."""
    _codex_leg(live, _text({5: "CODEX"}))

    journaled = own_edit_journal.entries(record_dir(live, RUN)).get(SHARED, [])
    assert [e["kind"] for e in journaled] == ["edit"]
    assert own_edit_journal.replay(_text({}), journaled) == _text({5: "CODEX"})
    assert [e.get("agent_id") for e in journaled] == ["codex"]


def test_withheld_own_delta_carries_the_codex_legs_blob(live: Path) -> None:
    """Cause (c), AC2: the run's withheld-own-delta of a HEAD-tracked path only a codex leg wrote carries
    the codex bytes. Red at HEAD: no journal and no baseline entry make the path `unlandable`."""
    _codex_leg(live, _text({5: "CODEX"}))

    assert _blob(live, _delta(live, own=[SHARED])[SHARED]) == _text({5: "CODEX"})
