"""dispatch.emit's ask branch writes every prompts/<name>.md complete-or-absent: a reader never sees a partial stage brief."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import atomic_replace, warp_fire
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops import baton_pm_turns as PT
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import PROMPTS_DIR
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
from coordinator_core.session_baton import store

pytestmark = pytest.mark.complete

SID = "sid-atomic"
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / ".git" / "objects").mkdir(parents=True)
    (root / ".git" / "refs").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / "state" / "sizings").mkdir(parents=True)
    (tmp_path / "hub" / SID).mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: tmp_path / "hub" / s)
    assert PT.append_turn("split these two jobs please", session_id=SID)["ok"]
    monkeypatch.chdir(root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    return root


def _emit(root: Path) -> dict:
    seen: list[dict] = []

    def capture(params, _root):
        seen.append(params)
        return {"ok": True, "path": "scratch/x.mjs", "run_id": "ask-20261106T000000-aaaaaa", "fire_args": {}}

    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": {"ask": "build it", "source": "relayed"}},
        "session_id": "sess-1",
        "transcript_path": str(root / "transcript.jsonl"),
        "cwd": str(root),
    }
    mod.evaluate(payload, emit=capture)
    params = {**seen[0], "target_root": root.as_posix(), "session_id": SID}
    return _dispatch_emit(params, repo_root=root)


def _prompts_dir(result: dict, root: Path) -> Path:
    return next((root / "state" / "warp").glob("*")) / PROMPTS_DIR


def test_staged_prompt_is_absent_until_whole_and_never_partial(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    real_replace = atomic_replace._replace_with_retry
    at_swap: list[tuple[bool, bytes]] = []

    def spy(src, dst):
        dst_p = Path(dst)
        if dst_p.parent.name == PROMPTS_DIR:
            at_swap.append((dst_p.exists(), Path(src).read_bytes()))
        return real_replace(src, dst)

    monkeypatch.setattr(atomic_replace, "_replace_with_retry", spy)
    result = _emit(repo)
    assert result.get("ok", True) is not False, result
    staged = sorted(_prompts_dir(result, repo).glob("*.md"))
    assert staged, "the default emit staged no prompt"
    assert len(at_swap) >= len(staged)
    for existed, body in at_swap:
        assert not existed, "a staged prompt was visible before its complete bytes were swapped in"
    for path in staged:
        assert path.read_bytes() in {body for _, body in at_swap}
    assert not [p for p in _prompts_dir(result, repo).iterdir() if p.suffix != ".md" and p.name != "manifest.json"]


def test_staged_write_runs_inline_on_the_caller_thread_with_no_worker_hop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from coordinator_core.ops.dispatch_emit import halt_resume_record, op

    idents: list = []
    real = halt_resume_record.atomic_write_bytes
    monkeypatch.setattr(halt_resume_record, "atomic_write_bytes", lambda p, d, *a, **k: (idents.append(threading.get_ident()), real(p, d, *a, **k))[1])
    monkeypatch.setattr(halt_resume_record, "_run_on_worker", lambda job: pytest.fail("a staged write must not hop to a worker"))
    monkeypatch.setattr(threading.Thread, "start", lambda self: pytest.fail("a staged write must not spawn a thread"))
    target = tmp_path / "p.md"
    op._write_staged_prompt(target, b"x")
    assert target.read_bytes() == b"x"
    assert idents == [threading.get_ident()]


def test_staged_write_error_propagates_to_the_caller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record, op

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(halt_resume_record, "atomic_write_bytes", boom)
    with pytest.raises(OSError):
        op._write_staged_prompt(tmp_path / "p.md", b"x")


def test_equal_prompt_on_disk_is_not_rewritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record, op

    target = tmp_path / "p.md"
    target.write_bytes(b"same")
    monkeypatch.setattr(halt_resume_record, "atomic_write_bytes", lambda *a, **k: pytest.fail("an equal prompt was rewritten"))
    op._write_staged_prompt(target, b"same")
    target.write_bytes(b"diff")
    monkeypatch.undo()
    op._write_staged_prompt(target, b"same")
    assert target.read_bytes() == b"same"


def test_unstalled_staged_write_still_lands(repo) -> None:
    result = _emit(repo)
    assert result.get("error") != "staged-prompt-write-indeterminate", result
    assert sorted(_prompts_dir(result, repo).glob("*.md"))


def test_failed_write_leaves_no_partial_prompt(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    real = atomic_replace._replace_with_retry

    def boom(src, dst):
        if Path(dst).parent.name == PROMPTS_DIR:
            raise OSError("disk full")
        return real(src, dst)

    monkeypatch.setattr(atomic_replace, "_replace_with_retry", boom)
    try:
        _emit(repo)
    except OSError:
        pass
    leftovers = [p for d in (repo / "state" / "warp").glob("*/" + PROMPTS_DIR) for p in d.iterdir()]
    assert leftovers == [], f"a failed staged write left {leftovers}"


def test_staged_budget_is_per_file_not_cumulative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from coordinator_core.ops.dispatch_emit import halt_resume_record, op

    real = halt_resume_record.atomic_write_bytes

    def slow(path, data, *a, **k):
        time.sleep(op.STAGED_WRITE_DEADLINE_MS * 0.6 / 1000.0)
        return real(path, data, *a, **k)

    monkeypatch.setattr(halt_resume_record, "atomic_write_bytes", slow)
    for i in range(3):
        op._write_staged_prompt(tmp_path / f"p{i}.md", b"x")
    assert sorted(p.name for p in tmp_path.glob("*.md")) == ["p0.md", "p1.md", "p2.md"]


def test_larger_prompt_on_disk_is_rewritten_unread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import op

    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("a file of another size must not be read"))
    target = tmp_path / "p.md"
    target.write_bytes(b"longer than the new bytes")
    op._write_staged_prompt(target, b"new")
    monkeypatch.undo()
    assert target.read_bytes() == b"new", "the larger on-disk prompt was not replaced"


@pytest.mark.skipif(__import__("os").name == "nt", reason="POSIX mode bits")
def test_staged_prompt_lands_owner_only_and_stays_readable_to_the_reader(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import op

    target = tmp_path / "p.md"
    target.write_bytes(b"old")
    target.chmod(0o644)
    op._write_staged_prompt(target, b"new!")
    assert target.stat().st_mode & 0o777 == 0o600
    assert target.read_bytes() == b"new!"


def _run_blocked(fn, started, release, box):
    import threading
    import time

    def target():
        t0 = time.monotonic()
        try:
            box["result"] = fn()
        except BaseException as exc:
            box["error"] = exc
        box["elapsed_ms"] = (time.monotonic() - t0) * 1000.0

    th = threading.Thread(target=target)
    th.start()
    assert started.wait(5), "the blocked syscall was never reached"
    return th


def test_blocked_replacement_in_dispatch_emit_does_not_stall_a_concurrent_request(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from coordinator_core.ops.dispatch_emit import op

    started, release, box = threading.Event(), threading.Event(), {}
    real = atomic_replace._replace_with_retry

    def held(src, dst):
        if Path(dst).parent.name == PROMPTS_DIR and not started.is_set():
            started.set()
            release.wait(10)
        return real(src, dst)

    monkeypatch.setattr(atomic_replace, "_replace_with_retry", held)
    th = _run_blocked(lambda: _emit(repo), started, release, box)
    try:
        other = tmp_path / "concurrent.md"
        op._write_staged_prompt(other, b"warm")
        assert other.read_bytes() == b"warm"
        assert th.is_alive(), "the blocked emit returned before its syscall was released"
    finally:
        release.set()
        th.join(10)
    assert "error" not in box, box
    assert sorted(_prompts_dir(box["result"], repo).glob("*.md"))
    assert box["result"].get("error") != "staged-prompt-write-indeterminate"
    assert _emit(repo).get("error") != "staged-prompt-write-indeterminate"


def test_blocked_pre_read_does_not_stall_a_concurrent_request_and_refire_converges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from coordinator_core.ops.dispatch_emit import op

    target = tmp_path / "p.md"
    target.write_bytes(b"old!")
    started, release, box = threading.Event(), threading.Event(), {}
    real_open = Path.open

    def held(self, *a, **k):
        if self == target and not started.is_set():
            started.set()
            release.wait(10)
        return real_open(self, *a, **k)

    monkeypatch.setattr(Path, "open", held)
    th = _run_blocked(lambda: op._write_staged_prompt(target, b"new!"), started, release, box)
    try:
        other = tmp_path / "concurrent.md"
        op._write_staged_prompt(other, b"warm")
        assert other.read_bytes() == b"warm"
        assert th.is_alive()
    finally:
        release.set()
        th.join(10)
    assert "error" not in box, box
    assert target.read_bytes() == b"new!"
    op._write_staged_prompt(target, b"new!")
    assert target.read_bytes() == b"new!"
