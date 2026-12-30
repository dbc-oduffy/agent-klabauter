"""A run's first whole-file write over a file another writer left changed lands only what the run changed.

Both landing doors, both orders, single edits and whole writes, with and without the path under the halt
record's `withheld`; then the shapes where the edits meet the other writer's lines or cannot be built.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import land_run, own_edit_journal, shell_edit_window, stage_dirt_snapshot
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests import test_terminal_commit_two_runs_one_file as two
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

P, RUN_A, RUN_B = two.P, two.RUN_A, two.RUN_B


def _write_whole(root, run_id, rel, data) -> None:
    """The Write tool, journaled before the write as `record_run_own_edit` does it."""
    text = data if isinstance(data, str) else data.decode("utf-8")
    steps = shell_edit_window.whole_write_entries(root, run_id, rel, text)
    for step in steps if steps is not None else [{"kind": own_edit_journal.KIND_WRITE, "old": "", "new": text}]:
        own_edit_journal.append(record_dir(root, run_id), rel, step["kind"], step["old"], step["new"])
    (root / rel).write_bytes(text.encode("utf-8"))


def _land(root, monkeypatch) -> dict:
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    marker = root / two.RUN_DIR_ROOT / RUN_B / "commit-request.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t1", paths=(P,)),))
    marker.write_text(render_marker(request) + "\n", encoding="utf-8")
    (root / "run.mjs").write_text(f"{two.ASK_MANIFEST_MARKER}state/warp/{RUN_B}/manifest.json\n", encoding="utf-8")
    return land_run._handler(
        {"inline_review": reviewed(), "script_path": "run.mjs", "incomplete_chunks": [], "run_id": RUN_B,
         "session_id": two.SELF}, repo_root=root / ".git",
    )


def _head(root) -> bytes:
    return subprocess.run(
        ["git", "show", f"HEAD:{P}"], cwd=str(root), capture_output=True, check=True, **no_console_creationflags(),
    ).stdout


def _seeded(tmp_path, monkeypatch, body: bytes):
    """The two-run repo with `body` as P's committed content, run A halted without a withheld entry."""
    root = two._build(tmp_path, monkeypatch, withheld=False, kept=False, write=False)
    (root / P).write_bytes(body)
    two._git(["-c", "core.autocrlf=false", "add", P], root)
    two._git(["commit", "-q", "-m", "body"], root)
    return root


@pytest.mark.parametrize("withheld", [True, False], ids=["withheld", "halted-only"])
@pytest.mark.parametrize("b_write", [journaled_write, _write_whole], ids=["b-edits", "b-writes-whole"])
@pytest.mark.parametrize("a_write", [journaled_write, _write_whole], ids=["a-edits", "a-writes-whole"])
@pytest.mark.parametrize("a_first", [True, False], ids=["a-first", "a-second"])
@pytest.mark.parametrize("door", ["land_run", "terminal_commit"])
def test_the_halted_runs_line_never_lands(tmp_path, monkeypatch, door, a_first, a_write, b_write, withheld):
    root = two._build(tmp_path, monkeypatch, withheld=withheld, kept=withheld, write=False)
    seed, done = two._seed_of(root), {"a": False, "b": False}
    steps = [(a_write, RUN_A, "a"), (b_write, RUN_B, "b")]
    for write, run_id, key in steps if a_first else reversed(steps):
        done[key] = True
        write(root, run_id, P, two._body(**done))

    out = _land(root, monkeypatch) if door == "land_run" else two._fire_b(root)

    two._assert_only_b_lands_or_run_a_is_named(root, seed, out)
    if door == "land_run":
        assert two.B_MARK.encode() in _head(root), out


BODY = "".join(f"x_{i} = {i}\n" for i in range(1, 41))
B_LINE = ("x_30 = 30", "x_30 = 'B'")


@pytest.mark.parametrize(
    "body, a_change, b_change",
    [
        pytest.param(BODY, ("x_5 = 5\n", ""), B_LINE, id="a-deleted-a-line"),
        pytest.param(BODY, ("x_5 = 5\n", "x_5 = 'A'\n"), B_LINE, id="a-replaced-a-line"),
        pytest.param(BODY.rstrip("\n"), ("x_5 = 5\n", "x_5 = 'A'\n"), ("x_40 = 40", "x_40 = 'B'"), id="no-final-newline"),
    ],
)
def test_only_bs_change_lands(tmp_path, monkeypatch, body, a_change, b_change):
    root = _seeded(tmp_path, monkeypatch, body.encode())
    after_a = body.replace(*a_change)
    _write_whole(root, RUN_A, P, after_a)
    _write_whole(root, RUN_B, P, after_a.replace(*b_change))

    out = _land(root, monkeypatch)

    assert out["committed"] is True, out
    assert _head(root).decode() == body.replace(*b_change)
    assert (root / P).read_bytes().decode() == after_a.replace(*b_change)


def _equal_lines_b(text: str) -> str:
    lines = text.splitlines(True)
    return "".join([*lines[:20], "B = 1\n", *lines[21:]])


@pytest.mark.parametrize(
    "body, after_a, b_text",
    [
        pytest.param(BODY.encode(), BODY.replace("x_5 = 5", "x_5 = 'A'").encode(), lambda t: t.replace("'A'", "'AB'"), id="both-changed-one-line"),
        pytest.param(b"pass\n" * 40, b"A = 1\n" + b"pass\n" * 39, _equal_lines_b, id="many-equal-lines"),
        pytest.param(("\u00e9 = 1\n" + BODY).encode("latin-1"), ("\u00e9 = 1\n" + BODY.replace("x_5 = 5", "x_5 = 'A'")).encode("latin-1"),
                     lambda t: t.replace(*B_LINE), id="not-utf-8"),
        pytest.param(BODY.encode(), BODY.replace("x_5 = 5", "x_5 = 'A'").encode(), lambda t: t, id="b-writes-the-same-text"),
    ],
)
def test_a_change_that_cannot_be_told_apart_is_refused_by_name(tmp_path, monkeypatch, body, after_a, b_text):
    root = _seeded(tmp_path, monkeypatch, body)
    (root / P).write_bytes(after_a)
    text = after_a.decode("utf-8") if after_a.isascii() else after_a.decode("latin-1")
    _write_whole(root, RUN_B, P, b_text(text))

    out = _land(root, monkeypatch)

    assert out["committed"] is False and out["refused"] == "no-record-of-a-run-write", out
    assert out["unlanded_paths"] == [P] and '"accept_blobs"' in out["error"], out
    assert _head(root) == body
    assert all(e["kind"] == own_edit_journal.KIND_EDIT for e in own_edit_journal.entries(record_dir(root, RUN_B)).get(P, []))


@pytest.mark.parametrize("b_above", [True, False], ids=["b-above-a", "b-below-a"])
def test_two_inserts_at_one_place_land_only_bs(tmp_path, monkeypatch, b_above):
    root = _seeded(tmp_path, monkeypatch, BODY.encode())
    anchor = "x_20 = 20\n"
    _write_whole(root, RUN_A, P, BODY.replace(anchor, anchor + "a_new = 1\n"))
    both = "b_new = 1\na_new = 1\n" if b_above else "a_new = 1\nb_new = 1\n"
    _write_whole(root, RUN_B, P, BODY.replace(anchor, anchor + both))

    out = _land(root, monkeypatch)

    head = _head(root).decode()
    assert "a_new" not in head, out
    assert (root / P).read_bytes().decode() == BODY.replace(anchor, anchor + both)
    assert head == BODY.replace(anchor, anchor + "b_new = 1\n") if out["committed"] else P in out["unlanded_paths"], out


def test_the_runs_own_unrecorded_line_stays_and_is_named_with_the_accepting_call(tmp_path, monkeypatch):
    root = _seeded(tmp_path, monkeypatch, BODY.encode())
    unrecorded = BODY.replace("x_5 = 5", "x_5 = 'U'")
    (root / P).write_bytes(unrecorded.encode())
    _write_whole(root, RUN_B, P, unrecorded.replace(*B_LINE))

    out = _land(root, monkeypatch)

    assert _head(root).decode() == BODY.replace(*B_LINE), out
    assert "'U'" in (root / P).read_text(encoding="utf-8")
    assert "x_5 = 'U'" in out["unlanded_lines"] and "dispatch.restore_evicted" in out["unlanded_lines"], out


def test_a_resumed_run_keeps_its_predecessors_lines(tmp_path, monkeypatch):
    root = _seeded(tmp_path, monkeypatch, BODY.encode())
    first = BODY.replace("x_5 = 5", "x_5 = 'A'")
    _write_whole(root, RUN_A, P, first)
    (record_dir(root, RUN_B) / "run.json").write_text(json.dumps({"run_id": RUN_B, "resumed_from": RUN_A}), encoding="utf-8")
    _write_whole(root, RUN_B, P, first.replace(*B_LINE))

    assert shell_edit_window.run_image(root, RUN_B, P) == (first.replace(*B_LINE), True)


def test_a_clean_file_is_journaled_whole(tmp_path, monkeypatch):
    root = _seeded(tmp_path, monkeypatch, BODY.encode())

    assert shell_edit_window.whole_write_entries(root, RUN_B, P, BODY.replace(*B_LINE)) is None


NEW = "pkg/new.py"


def _new_file_repo(tmp_path, monkeypatch, *, at_stage: bytes | None, baseline: bool = True):
    """The two-run repo where B declares NEW, which HEAD lacks; `at_stage` is what stood there at B's stage."""
    root = two._build(tmp_path, monkeypatch, withheld=False, kept=False, write=False)
    if at_stage is not None:
        (root / NEW).write_bytes(at_stage)
    two._declare(root, RUN_B, (NEW,), two.wb.capture(root, [NEW]) if baseline else None)
    if baseline:
        stage_dirt_snapshot.write_snapshot(root, record_dir(root, RUN_B))
    return root


def _land_new(root, monkeypatch) -> dict:
    monkeypatch.setattr(two, "P", NEW)
    monkeypatch.setitem(globals(), "P", NEW)
    return _land(root, monkeypatch)


def _in_head(root) -> bool:
    return bool(two._git(["ls-tree", "HEAD", "--", NEW], root).strip())


@pytest.mark.parametrize("origin", ["at-stage", "halted-run-later", "no-stage-record"])
def test_a_new_file_of_another_writer_never_lands_with_bs_whole_write(tmp_path, monkeypatch, origin):
    root = _new_file_repo(tmp_path, monkeypatch, at_stage=BODY.encode() if origin == "at-stage" else None, baseline=origin != "no-stage-record")
    if origin == "halted-run-later":
        _write_whole(root, RUN_A, NEW, BODY)
    (root / NEW).write_bytes(BODY.encode())
    _write_whole(root, RUN_B, NEW, BODY.replace(*B_LINE))

    out = _land_new(root, monkeypatch)

    assert out["committed"] is False and not _in_head(root), out
    assert NEW in out["unlanded_paths"] and '"accept_blobs"' in out["error"], out
    assert "not declared by the run" not in out["error"], out
    assert (root / NEW).read_bytes().decode() == BODY.replace(*B_LINE)


@pytest.mark.parametrize("before", [None, BODY.encode()], ids=["absent", "made-by-the-runs-own-shell"])
def test_a_file_that_came_after_the_stage_and_nobody_else_names_lands_whole(tmp_path, monkeypatch, before):
    root = _new_file_repo(tmp_path, monkeypatch, at_stage=None)
    if before is not None:
        (root / NEW).write_bytes(before)
    _write_whole(root, RUN_B, NEW, BODY.replace(*B_LINE))

    out = _land_new(root, monkeypatch)

    assert out["committed"] is True and _in_head(root), out
    assert two._git(["show", f"HEAD:{NEW}"], root).splitlines() == BODY.replace(*B_LINE).splitlines()


def test_a_resumed_run_keeps_the_new_file_its_predecessor_wrote(tmp_path, monkeypatch):
    root = _new_file_repo(tmp_path, monkeypatch, at_stage=None)
    _write_whole(root, RUN_A, NEW, BODY)
    two._declare(root, RUN_B, (NEW,), two.wb.capture(root, [NEW]))
    (record_dir(root, RUN_B) / "run.json").write_text(json.dumps({"run_id": RUN_B, "resumed_from": RUN_A}), encoding="utf-8")
    _write_whole(root, RUN_B, NEW, BODY.replace(*B_LINE))

    assert shell_edit_window.run_image(root, RUN_B, NEW)[0] == BODY.replace(*B_LINE)


def test_the_refusal_names_a_new_file_the_run_never_declared(tmp_path, monkeypatch):
    """A file the run's shell command made and no record names is not told apart from another writer's."""
    root = _new_file_repo(tmp_path, monkeypatch, at_stage=None)
    two._declare(root, RUN_B, (two.Q,), two.wb.capture(root, [two.Q]))
    (root / NEW).write_bytes(BODY.encode())
    _write_whole(root, RUN_B, NEW, BODY.replace(*B_LINE))

    out = _land_new(root, monkeypatch)

    assert out["committed"] is False and not _in_head(root), out
    assert f"{NEW}: new and not declared by the run" in out["error"] and '"accept_blobs"' in out["error"], out
