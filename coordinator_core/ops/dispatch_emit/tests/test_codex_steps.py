"""A codex leg's edits are journaled step by step, only when no record names another writer, and the run then lands."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import codex_steps, own_edit_journal, run_token, run_write_prints, shell_edit_window
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_refire_union import _gates  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_undeclared_and_created_files_land_only_with_proof import _stage
from coordinator_core.write_guards import _repo_root, record_run_own_edit

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_LIVE_RECORDS = run_token.live_records
REFIRE = "warp-2026-12-21-made-up-refire-20261221T010000-0e0dbb"
PEER = "ask-20261221T000000-9723ea"
FILES = ("pkg/wait.py", "pkg/main.py", "pkg/test_wait.py", "pkg/test_client.py")
WAIT, MAIN, TEST_WAIT, TEST_CLIENT = FILES


def _base(rel: str) -> str:
    return "".join(f"# {Path(rel).stem} line {i}\n" for i in range(1, 13))


def _with(rel: str, **lines: str) -> str:
    text = _base(rel)
    for key, new in lines.items():
        text = text.replace(f"# {Path(rel).stem} line {key[1:]}\n", "".join(f"# {part}\n" for part in new.split("\n")))
    return text


@pytest.fixture
def staged(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:  # noqa: F811
    """RUN is live and declares FILES, all committed; its refire is live too and holds a copy of its records."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(_repo_root, "resolve_repo_root", lambda cwd=None: str(repo))
    for rel in FILES:
        prod._write(repo, rel, _base(rel))
    prod._git(["add", "pkg"], repo)
    prod._git(["commit", "-q", "-m", "pkg"], repo)
    prod._record_dir(repo)
    _stage(repo, *FILES)
    records = [{"run_id": run, "session_id": prod.SELF} for run in (RUN, REFIRE)]
    monkeypatch.setattr(run_token, "live_records", lambda root: iter(records))
    monkeypatch.setattr(run_token, "test_records", records, raising=False)
    for run in (RUN, REFIRE):
        record_dir(repo, run).mkdir(parents=True, exist_ok=True)
        (record_dir(repo, run) / "run.json").write_text(
            json.dumps({"run_id": run, "sizing_rel": "state/sizings/made-up.yaml"}), encoding="utf-8",
        )
    run_write_prints.record(repo, REFIRE, FILES)
    return repo


def _land(root: Path) -> dict:
    """The landing reads the real live-run index; the made-up live runs only judge the writes."""
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(run_token, "live_records", _LIVE_RECORDS)
        return prod._land(root)


class Leg:
    def __init__(self, root: Path, agent: str) -> None:
        self.root, self.stream = root, root / ".git" / "legs" / agent / "stdout.jsonl"
        self.stream.parent.mkdir(parents=True)
        self.tailer = run_write_prints.CodexWriteTailer(root, RUN, self.stream)

    def patch(self, rel: str, text: str, *, drain: bool = True, kind: str = "update") -> None:
        prod._author(self.root, rel, text)
        self.event("item.completed", {"type": "file_change", "status": "completed",
                                      "changes": [{"path": str(self.root / rel), "kind": kind}]})
        if drain:
            self.tailer._drain()

    def event(self, kind: str, item: dict) -> None:
        with self.stream.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": kind, "item": item}) + "\n")

    def end(self) -> None:
        self.tailer._drain()
        run_write_prints.record_codex_writes(self.root, RUN, self.stream)


def _replayed(root: Path, rel: str) -> str:
    image, tracked = shell_edit_window.run_image(root, RUN, rel)
    assert tracked
    return image


def _entries(root: Path, rel: str) -> list:
    return own_edit_journal.entries(record_dir(root, RUN)).get(rel, [])


def _misses(root: Path) -> str:
    log = record_dir(root, RUN) / record_run_own_edit.MISS_FILE
    return log.read_text(encoding="utf-8") if log.exists() else ""


def _peer(root: Path) -> None:
    run_token.test_records.append({"run_id": PEER, "session_id": "S9"})


def test_a_writer_and_a_review_fix_leg_replay_to_the_last_bytes_and_land_beside_a_live_refire(staged: Path) -> None:
    """The shape of ask-20261223T211454-0617ac: two codex legs over four files HEAD tracks."""
    writer = Leg(staged, "9")
    writer.patch(WAIT, _with(WAIT, l2="first"))
    writer.patch(WAIT, _with(WAIT, l2="second", l9="ninth"))
    writer.patch(MAIN, _with(MAIN, l4="main four"))
    writer.patch(TEST_WAIT, _with(TEST_WAIT, l1="test one"))
    writer.patch(TEST_CLIENT, _with(TEST_CLIENT, l12="last\nadded"))
    writer.end()
    fixer = Leg(staged, "12")
    fixer.patch(WAIT, _with(WAIT, l2="second", l9="fixed ninth"))
    fixer.patch(TEST_WAIT, _with(TEST_WAIT, l1="test one", l5="fixed five"))
    fixer.end()

    final = {rel: (staged / rel).read_text(encoding="utf-8") for rel in FILES}
    assert {rel: _replayed(staged, rel) for rel in FILES} == final
    out = _land(staged)

    assert out["committed"] is True, out
    assert {rel: prod._git(["show", f"HEAD:{rel}"], staged) for rel in FILES} == final


def test_a_step_is_journaled_before_the_leg_ends(staged: Path) -> None:
    leg = Leg(staged, "9")
    leg.patch(WAIT, _with(WAIT, l2="first"))
    leg.patch(WAIT, _with(WAIT, l2="second"), drain=False)

    assert _replayed(staged, WAIT) == _with(WAIT, l2="first")


@pytest.mark.parametrize("peer", ["print", "hook_write", "named_command", "window"])
def test_a_step_another_writer_may_share_is_refused_with_path_reason_and_one_accept_call(staged: Path, peer: str) -> None:
    from coordinator_core.ops.dispatch_emit import restore_evicted_op
    from coordinator_core.ops.dispatch_emit.tests.test_write_proof import _accept_call

    leg = Leg(staged, "9")
    leg.patch(MAIN, _with(MAIN, l4="main four"))
    if peer == "print":
        _peer(staged)
        run_write_prints.log_prints(staged, PEER, {WAIT: "0" * 40})
    elif peer == "hook_write":
        shell_edit_window.note_writer(staged, "S9", "", "t1", paths=[WAIT])
    elif peer == "named_command":
        shell_edit_window.note_writer(staged, "S9", "", "t1", command=f"python fix.py {WAIT}", cwd=str(staged))
    else:
        shell_edit_window.open_window(staged, PEER, "agentP", "t1", f"sed -i s/a/b/ {WAIT}", str(staged))
    text = _with(WAIT, l2="codex", l8="maybe the peer's")
    leg.patch(WAIT, text)
    leg.end()

    assert _entries(staged, WAIT) == [] and _replayed(staged, MAIN) == _with(MAIN, l4="main four")
    out = _land(staged)
    assert "maybe the peer's" not in prod._git(["show", f"HEAD:{WAIT}"], staged)
    said = json.dumps(out, ensure_ascii=False)
    assert WAIT in said and "not journaled: " in said and "dispatch.restore_evicted" in said, out
    call = next(_accept_call(v) for v in _texts(out) if "dispatch.restore_evicted" in v)
    accepted = restore_evicted_op._handler(call, repo_root=staged)
    assert "refused" not in accepted, accepted
    again = _land(staged)
    assert prod._git(["show", f"HEAD:{WAIT}"], staged) == text, again


def _texts(value: object) -> list:
    if isinstance(value, str):
        return [value]
    parts = value.values() if isinstance(value, dict) else value if isinstance(value, (list, tuple)) else ()
    return [text for part in parts for text in _texts(part)]


@pytest.mark.parametrize("damage", ["missing", "torn"])
def test_missing_or_unreadable_writer_records_leave_a_print_only(staged: Path, damage: str) -> None:
    leg = Leg(staged, "9")
    folder = shell_edit_window._checkout_dir(staged)
    if damage == "missing":
        folder.rename(folder.with_name("lost"))
    else:
        (folder / f"{shell_edit_window.WRITER_PREFIX}x.jsonl").write_bytes(b'{"open": "t1", "at": 1')
    leg.patch(WAIT, _with(WAIT, l2="codex"))
    leg.end()

    assert _entries(staged, WAIT) == []
    assert "writer records unreadable" in _misses(staged)
    assert WAIT in run_write_prints.read(staged, RUN)


@pytest.mark.parametrize("order", ["ab", "ba", "a", "b"])
@pytest.mark.parametrize("line", ["l9", "l3"], ids=["apart", "adjacent"])
def test_two_legs_writing_one_file_at_once_journal_each_line_once(staged: Path, order: str, line: str) -> None:
    legs = {"a": Leg(staged, "9"), "b": Leg(staged, "12")}
    legs["a"].patch(WAIT, _with(WAIT, l2="from a\nfrom a too"), drain=False)
    both = _with(WAIT, l2="from a\nfrom a too", **{line: "from b"})
    legs["b"].patch(WAIT, both, drain=False)
    for name in order:
        legs[name].tailer._drain()
    for name in "ab":
        legs[name].end()

    assert _replayed(staged, WAIT) == both


def test_a_line_typed_before_the_step_is_not_codexs(staged: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    leg = Leg(staged, "9")
    monkeypatch.setattr(codex_steps, "SETTLE_S", 0.0)
    prod._write(staged, WAIT, _with(WAIT, l11="HAND"))
    leg.tailer._drain()
    time.sleep(0.02)
    leg.tailer._drain()
    leg.patch(WAIT, _with(WAIT, l2="codex", l11="HAND"))

    assert _replayed(staged, WAIT) == _with(WAIT, l2="codex")


def test_an_opaque_command_elsewhere_does_not_hold_back_a_step_seen_as_it_happened(staged: Path) -> None:
    shell_edit_window.note_writer(staged, "S9", "", "t1", command="python long_job.py", cwd=str(staged))
    leg = Leg(staged, "9")
    leg.patch(WAIT, _with(WAIT, l2="codex"))

    assert _replayed(staged, WAIT) == _with(WAIT, l2="codex")


@pytest.mark.parametrize("other", [False, True], ids=["alone", "another-session-ran-something"])
def test_a_leg_nobody_tailed_is_compared_with_the_stage(staged: Path, other: bool) -> None:
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    stage_dirt_snapshot.write_snapshot(staged, record_dir(staged, RUN))
    shell_edit_window.note_writer(
        staged, "S9", "", "t1", command="python long_job.py" if other else "python -V", cwd=str(staged),
    )
    shell_edit_window.end_writer(staged, "S9", "", "t1")
    if not other:
        folder = shell_edit_window._checkout_dir(staged)
        for log in folder.glob(f"{shell_edit_window.WRITER_PREFIX}*"):
            log.write_bytes(b"")
    prod._author(staged, WAIT, _with(WAIT, l2="codex"))
    stream = staged / ".git" / "stdout.jsonl"
    stream.write_text(json.dumps({"item": {
        "type": "file_change", "status": "completed", "changes": [{"path": str(staged / WAIT), "kind": "update"}],
    }}) + "\n", encoding="utf-8")

    run_write_prints.record_codex_writes(staged, RUN, stream)

    assert bool(_entries(staged, WAIT)) is not other
    assert ("not journaled: overlapping" in _misses(staged)) is other


def test_codexs_own_command_is_logged_as_a_writer_and_ends_with_the_leg(staged: Path) -> None:
    leg = Leg(staged, "9")
    leg.event("item.started", {"id": "item_1", "type": "command_execution", "command": f"/bin/bash -lc 'python fix.py {WAIT}'"})
    leg.tailer._drain()
    since = time.time()
    assert "overlapping" in shell_edit_window.foreign_write(staged, PEER, WAIT, since, True)

    leg.tailer._steps.close()
    time.sleep(0.02)
    assert shell_edit_window.foreign_write(staged, PEER, WAIT, time.time(), True) == ""


# ---- files HEAD lacks

NEW = "pkg/helper.py"


def test_a_file_codex_adds_is_journaled_whole(staged: Path) -> None:
    leg = Leg(staged, "9")
    leg.patch(NEW, "# one\n", kind="add")
    leg.patch(NEW, "# one\n# two\n")

    assert shell_edit_window.run_image(staged, RUN, NEW) == ("# one\n# two\n", False)


def test_a_patch_in_a_new_file_another_session_created_is_not_journaled(staged: Path) -> None:
    leg = Leg(staged, "9")
    shell_edit_window.note_writer(staged, "S9", "", "t1", paths=[NEW])
    prod._write(staged, NEW, "# theirs\n# more of theirs\n")
    leg.patch(NEW, "# theirs\n# codex\n")
    leg.end()

    assert _entries(staged, NEW) == []
    assert NEW in _misses(staged)


@pytest.mark.parametrize("declared", [True, False])
def test_a_late_add_event_does_not_take_in_what_a_session_appended_before_it(
    staged: Path, declared: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if declared:
        _stage(staged, *FILES, NEW)
    leg = Leg(staged, "9")
    monkeypatch.setattr(codex_steps, "SETTLE_S", 0.0)
    prod._write(staged, NEW, "# codex\n")
    shell_edit_window.note_writer(staged, "S9", "", "t1", paths=[NEW])
    prod._write(staged, NEW, "# codex\n# theirs\n")
    shell_edit_window.end_writer(staged, "S9", "", "t1")
    for _ in range(3):
        time.sleep(0.05)
        leg.tailer._drain()
    leg.event("item.completed", {"type": "file_change", "status": "completed",
                                 "changes": [{"path": str(staged / NEW), "kind": "add"}]})
    leg.tailer._drain()

    assert _entries(staged, NEW) == []
    assert "overlapping write" in _misses(staged)


def test_lines_a_session_adds_between_two_codex_patches_of_a_new_file_are_not_journaled(staged: Path) -> None:
    leg = Leg(staged, "9")
    leg.patch(NEW, "# one\n", kind="add")
    shell_edit_window.note_writer(staged, "S9", "", "t1", paths=[NEW])
    prod._write(staged, NEW, "# one\n# theirs\n")
    leg.patch(NEW, "# one\n# theirs\n# codex\n")

    assert shell_edit_window.run_image(staged, RUN, NEW)[0] == "# one\n"
    assert "overlapping write" in _misses(staged)


@pytest.mark.parametrize("known", [True, False], ids=["baseline-says-absent", "nothing-recorded"])
def test_a_new_file_nobody_tailed_counts_only_when_the_stage_saw_none(staged: Path, known: bool) -> None:
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    _stage(staged, *FILES, NEW)
    home = record_dir(staged, RUN)
    if known:
        doc = json.loads((home / "manifest.json").read_text(encoding="utf-8"))
        (home / "manifest.json").write_text(json.dumps({**doc, "write_baseline": {NEW: None}}), encoding="utf-8")
    stage_dirt_snapshot.write_snapshot(staged, home)
    shell_edit_window._checkout_dir(staged).mkdir(parents=True, exist_ok=True)
    prod._write(staged, NEW, "# codex\n")

    codex_steps.settle_leg(staged, RUN, [NEW], set())

    assert bool(_entries(staged, NEW)) is known


# ---- writer records older than the kept windows, and calls of runs that do not declare the path


def test_a_state_older_than_the_kept_windows_is_unknown(staged: Path) -> None:
    shell_edit_window._checkout_dir(staged).mkdir(parents=True, exist_ok=True)
    now = time.time()

    assert shell_edit_window.foreign_write(staged, RUN, WAIT, now - 5, False) == ""
    old = now - shell_edit_window.CLOSED_TTL_S - 60
    assert shell_edit_window.foreign_write(staged, RUN, WAIT, old, False) != ""


@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize("how", ["call", "window"])
def test_an_opaque_call_of_a_run_that_does_not_declare_the_path(staged: Path, declared: bool, how: str) -> None:
    """Ruled out, and named for the reply, only when this run's own manifest declares the path."""
    prod._write(staged, f"state/warp/{PEER}/manifest.json", json.dumps({"rows": [{"id": "C1", "writes": ["pkg/other.py"]}]}))
    rel, since, beside = WAIT if declared else "pkg/undeclared.py", time.time(), set()
    command = "python long_job.py"
    if how == "call":
        shell_edit_window.note_writer(staged, "S9", "agentP", "t1", PEER, command=command, cwd=str(staged))
    else:
        shell_edit_window.open_window(staged, PEER, "agentP", "t1", command, str(staged))

    why = shell_edit_window.foreign_write(staged, RUN, rel, since, False, beside)

    assert (why, beside) == ("", {PEER}) if declared else "overlapping" in why and not beside


def test_the_landing_reply_names_a_run_whose_opaque_call_was_open_beside_a_settled_leg(staged: Path) -> None:
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    prod._write(staged, f"state/warp/{PEER}/manifest.json", json.dumps({"rows": [{"id": "C1", "writes": ["pkg/other.py"]}]}))
    stage_dirt_snapshot.write_snapshot(staged, record_dir(staged, RUN))
    shell_edit_window.note_writer(staged, "S9", "agentP", "t1", PEER, command="python long_job.py", cwd=str(staged))
    prod._author(staged, WAIT, _with(WAIT, l2="codex"))

    codex_steps.settle_leg(staged, RUN, [WAIT], set())
    out = _land(staged)

    assert out["committed"] is True, out
    assert out["shell_overlaps"] == [f"{WAIT}: overlapped by run {PEER}, not declared there"], out


# ---- a later whole-file Write by a hooked agent


def _write_tool(root: Path, text: str) -> None:
    call = {"session_id": prod.SELF, "agent_id": "agentA", "cwd": str(root), "tool_name": "Write", "tool_use_id": "t",
            "tool_input": {"file_path": str(root / WAIT), "content": text}}
    record_run_own_edit.check(call)
    prod._author(root, WAIT, text)
    run_write_prints.record_write(root, prod.SELF, "agentA", WAIT)


def test_a_second_whole_write_replays_to_the_last_one_and_lands(staged: Path) -> None:
    run_write_prints.bind_leg(staged, RUN, "agentA")
    _write_tool(staged, _with(WAIT, l2="first"))
    _write_tool(staged, _with(WAIT, l2="second", l9="ninth"))

    assert _replayed(staged, WAIT) == _with(WAIT, l2="second", l9="ninth")
    assert _land(staged)["committed"] is True
    assert prod._git(["show", f"HEAD:{WAIT}"], staged) == _with(WAIT, l2="second", l9="ninth")


def test_a_second_whole_write_over_a_foreign_line_is_not_proven_and_the_refusal_names_the_path(staged: Path) -> None:
    run_write_prints.bind_leg(staged, RUN, "agentA")
    _write_tool(staged, _with(WAIT, l2="first"))
    prod._write(staged, WAIT, _with(WAIT, l2="first", l11="HAND"))
    _write_tool(staged, _with(WAIT, l2="second", l11="HAND"))

    assert _replayed(staged, WAIT) is None
    said = json.dumps(_land(staged), ensure_ascii=False)
    assert "HAND" not in prod._git(["show", f"HEAD:{WAIT}"], staged)
    assert WAIT in said and "dispatch.restore_evicted" in said, said
