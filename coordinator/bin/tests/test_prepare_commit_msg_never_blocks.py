"""The prepare-commit-msg hook is advisory: a trailer computation that outlives
its budget, or a dispatch the warm engine already gave up on, leaves the
message file untouched and exits 0; the index git names reaches the staged-set
read as an argument; the mirrored tier 0 opens only the head of Markdown."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from coordinator_core import dispatch_abandon

_HOOK = Path(__file__).resolve().parents[1] / "coordinator-prepare-commit-msg.py"
SID = "12121212-1212-4121-8121-121212121212"


@pytest.fixture
def real_hook():
    spec = importlib.util.spec_from_file_location("prepare_commit_msg_hook_never_blocks", _HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch, real_hook):
    module = real_hook
    module.spawned = []
    module.spawn_kwargs = []
    monkeypatch.setattr(
        module.subprocess, "run", lambda argv, **kw: module.spawned.append(list(argv)) or module.spawn_kwargs.append(kw)
    )
    monkeypatch.setattr(module, "_warn_hyphen_range_subject", lambda _path: None)
    for name in ("COORDINATOR_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    return module


@pytest.fixture
def message(tmp_path: Path) -> Path:
    path = tmp_path / "COMMIT_EDITMSG"
    path.write_text("subject\n", encoding="utf-8")
    return path


def test_an_overrunning_computation_leaves_the_message_alone(
    hook, message: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    release = threading.Event()
    monkeypatch.setattr(
        hook,
        "_compute_trailer_args",
        lambda _msg: release.wait(30) and ["--trailer", f"Session-Id: {SID}"],
    )
    monkeypatch.setattr(hook, "_TRAILER_BUDGET_SECS", 0.05)
    try:
        assert hook.main([str(message)]) == 0
    finally:
        release.set()

    assert hook.spawned == []
    assert message.read_text(encoding="utf-8") == "subject\n"
    assert "proceeds without" in capsys.readouterr().err


@pytest.mark.parametrize("already_there", [False, True])
def test_an_overrun_keeps_the_session_id_alone(hook, message: Path, monkeypatch, capsys, already_there) -> None:
    release = threading.Event()
    monkeypatch.setattr(hook, "_compute_trailer_args", lambda _msg: release.wait(30) and [])
    monkeypatch.setattr(hook, "_TRAILER_BUDGET_SECS", 0.05)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    if already_there:
        message.write_text("subject\n\nSession-Id: other\n", encoding="utf-8")
    try:
        assert hook.main([str(message)]) == 0
    finally:
        release.set()

    trailers = [arg for argv in hook.spawned for arg in argv if ": " in arg]
    assert trailers == ([] if already_there else [f"Session-Id: {SID}"])
    assert "proceeds without" in capsys.readouterr().err


def test_the_default_budgets_stay_under_the_hook_bar(real_hook) -> None:
    from coordinator_core.git import commit_trailers

    assert commit_trailers._DELIVERABLE_ID_BUDGET_SECS < real_hook._TRAILER_BUDGET_SECS < 0.5


def test_a_rewrite_that_times_out_says_so(hook, message: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(hook, "_compute_trailer_args", lambda _msg: ["--trailer", f"Session-Id: {SID}"])

    def _hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(hook.subprocess, "run", _hang)

    assert hook.main([str(message)]) == 0
    assert "proceeds without" in capsys.readouterr().err


def test_a_computation_in_budget_writes_its_trailers(hook, message: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        hook, "_compute_trailer_args", lambda _msg: ["--trailer", f"Session-Id: {SID}"]
    )

    assert hook.main([str(message)]) == 0
    assert [argv[1] for argv in hook.spawned] == ["interpret-trailers"]


def test_a_failing_computation_exits_zero(hook, message: Path, monkeypatch) -> None:
    def _boom(_msg):
        raise RuntimeError("engine fell over")

    monkeypatch.setattr(hook, "_compute_trailer_args", _boom)

    assert hook.main([str(message)]) == 0
    assert hook.spawned == []


def test_a_failure_outside_the_computation_exits_zero(hook, message: Path, monkeypatch) -> None:
    def _boom(_msg):
        raise RuntimeError("no thread for you")

    monkeypatch.setattr(hook, "_trailer_args_within_budget", _boom)

    assert hook.main([str(message)]) == 0
    assert hook.spawned == []


def test_an_abandoned_dispatch_never_writes_the_message(hook, message: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        hook, "_compute_trailer_args", lambda _msg: ["--trailer", f"Session-Id: {SID}"]
    )
    abandoned = threading.Event()
    abandoned.set()
    token = dispatch_abandon.ACTIVE.set(abandoned)
    try:
        assert hook.main([str(message)]) == 0
    finally:
        dispatch_abandon.ACTIVE.reset(token)

    assert hook.spawned == []


def _rewriting_engine(after: "threading.Event | None" = None, done: "threading.Event | None" = None):
    """A stand-in for `compute_missing_trailer_args` that rewrites its message file."""

    def _compute(path, _cwd, _paths):
        try:
            if after is not None:
                assert after.wait(30)
            Path(path).write_text("rewritten\n", encoding="utf-8")
            return []
        finally:
            if done is not None:
                done.set()

    return _compute


def test_an_attribution_rewrite_in_budget_reaches_the_message(hook, message: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        hook, "_compute_trailer_args",
        lambda msg: hook._compute_on_copy(_rewriting_engine(), msg, None),
    )

    assert hook.main([str(message)]) == 0
    assert message.read_text(encoding="utf-8") == "rewritten\n"


def test_an_attribution_rewrite_past_budget_never_reaches_the_message(
    hook, message: Path, monkeypatch
) -> None:
    release, done, finished = threading.Event(), threading.Event(), threading.Event()

    def _late(msg):
        try:
            return hook._compute_on_copy(_rewriting_engine(release, done), msg, None)
        finally:
            finished.set()

    monkeypatch.setattr(hook, "_compute_trailer_args", _late)
    monkeypatch.setattr(hook, "_TRAILER_BUDGET_SECS", 0.05)

    assert hook.main([str(message)]) == 0
    release.set()
    assert finished.wait(30)

    assert done.is_set()
    assert message.read_text(encoding="utf-8") == "subject\n"


@pytest.mark.parametrize("abandoned", [False, True])
def test_the_mirrored_attribution_rewrite_stops_once_abandoned(
    hook, message: Path, abandoned: bool
) -> None:
    text = "subject\n\nCo-Authored-By: Grok 4 <noreply@x.ai>\n"
    message.write_text(text, encoding="utf-8")
    event = threading.Event()
    if abandoned:
        event.set()
    token = dispatch_abandon.ACTIVE.set(event)
    try:
        hook._fallback_provider_attribution_present(str(message), "Grok <noreply@x.ai>")
    finally:
        dispatch_abandon.ACTIVE.reset(token)

    assert (message.read_text(encoding="utf-8") == text) is abandoned


def test_no_dispatch_budget_left_skips_the_computation(hook, message: Path, monkeypatch, capsys) -> None:
    calls = []
    monkeypatch.setattr(hook, "_compute_trailer_args", lambda _msg: calls.append(1) or [])
    token = dispatch_abandon.DEADLINE.set(time.monotonic() + dispatch_abandon.REPLY_MARGIN_SECS / 2)
    try:
        assert hook.main([str(message)]) == 0
    finally:
        dispatch_abandon.DEADLINE.reset(token)

    assert calls == []
    assert "proceeds without" in capsys.readouterr().err


def test_the_index_argument_reaches_the_staged_set_read(
    hook, message: Path, tmp_path: Path, monkeypatch
) -> None:
    from coordinator_core.hooks import commit_resolution

    seen = []

    def _names(git_dir, timeout=None, index_file=None, **_kw):
        seen.append(index_file)
        return ["plan.md"]

    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)
    monkeypatch.setattr(commit_resolution, "names", _names)
    monkeypatch.setattr(hook, "_resolve_git_dir", lambda: str(tmp_path / ".git"))
    monkeypatch.setattr(hook, "_compute_trailer_args", lambda _msg: hook._resolve_staged_paths() and [])
    index = str(tmp_path / ".git" / "next-index-1.lock")

    assert hook.main([str(message), "message", f"--git-index-file={index}"]) == 0
    assert seen == [index]


def test_the_index_argument_is_not_a_positional(hook, tmp_path: Path, monkeypatch) -> None:
    computed = []
    monkeypatch.setattr(hook, "_compute_trailer_args", lambda msg: computed.append(msg) or [])
    message = tmp_path / "MSG"
    message.write_text("subject\n", encoding="utf-8")

    assert hook.main([f"--git-index-file={tmp_path / 'idx'}", str(message)]) == 0
    assert computed == [str(message)]


def test_mirrored_tier0_reads_only_the_head_of_markdown(hook, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "plan.md").write_text(
        "---\ndeliverable_id: dlv-plan\n---\n" + "x" * (hook._FRONTMATTER_HEAD_BYTES * 2),
        encoding="utf-8",
    )
    (tmp_path / "module.py").write_text("---\ndeliverable_id: dlv-source\n---\n", encoding="utf-8")
    asked = []
    real_open = open

    def _open(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        if Path(path).name in ("plan.md", "module.py"):
            real_read = handle.read
            handle = _Reader(handle, lambda size=-1: asked.append((Path(path).name, size)) or real_read(size))
        return handle

    class _Reader:
        def __init__(self, inner, read):
            self._inner = inner
            self.read = read

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._inner.close()
            return False

    monkeypatch.setattr(hook, "open", _open, raising=False)

    assert hook._resolve_deliverable_id_from_paths(["module.py", "plan.md"]) == "dlv-plan"
    assert asked == [("plan.md", hook._FRONTMATTER_HEAD_BYTES)]


def _repo(root: Path, staged: str) -> Path:
    root.mkdir()
    for argv in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["commit", "-q", "--allow-empty", "-m", "base"]):
        subprocess.run(["git", *argv], cwd=root, check=True, capture_output=True)
    (root / staged).write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", staged], cwd=root, check=True, capture_output=True)
    return root


@pytest.mark.spawns_process
def test_an_overrun_that_outlives_its_request_reads_its_own_repo_and_saves_nothing(
    tmp_path: Path, monkeypatch, real_hook
) -> None:
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)
    mine, other = _repo(tmp_path / "a", "mine.txt"), _repo(tmp_path / "b", "other.txt")
    (mine / ".git" / "COMMIT_EDITMSG").write_text("subject\n", encoding="utf-8")
    request_over, finished = threading.Event(), threading.Event()
    seen: list = []

    def _late(_msg):
        try:
            assert request_over.wait(30)
            seen.append(real_hook._resolve_staged_paths())
        finally:
            finished.set()
        return []

    monkeypatch.setattr(real_hook, "_compute_trailer_args", _late)
    monkeypatch.setattr(real_hook, "_TRAILER_BUDGET_SECS", 0.05)
    monkeypatch.chdir(mine)
    assert real_hook.main([os.path.join(".git", "COMMIT_EDITMSG")]) == 0
    monkeypatch.chdir(other)
    request_over.set()
    assert finished.wait(30)

    assert seen == [["mine.txt"]]
    for root in (mine, other):
        assert not list((root / ".git").glob("coordinator-commit-resolution-*"))


def test_the_rewrite_gets_only_the_time_left_and_runs_in_its_own_repo(hook, message: Path, monkeypatch) -> None:
    monkeypatch.setattr(hook, "_compute_trailer_args", lambda _msg: ["--trailer", f"Session-Id: {SID}"])
    monkeypatch.chdir(message.parent)
    left = dispatch_abandon.REPLY_MARGIN_SECS + 1.0
    token = dispatch_abandon.DEADLINE.set(time.monotonic() + left)
    try:
        assert hook.main([message.name]) == 0
    finally:
        dispatch_abandon.DEADLINE.reset(token)

    assert 0 < hook.spawn_kwargs[0]["timeout"] < left
    assert hook.spawn_kwargs[0]["cwd"] == str(message.parent)
    assert hook.spawned[0][-1] == str(message)


def test_a_rewrite_with_no_time_left_is_skipped(hook, message: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(hook, "_trailer_args_within_budget", lambda _msg: ["--trailer", f"Session-Id: {SID}"])
    token = dispatch_abandon.DEADLINE.set(time.monotonic() + dispatch_abandon.REPLY_MARGIN_SECS / 4)
    try:
        assert hook.main([str(message)]) == 0
    finally:
        dispatch_abandon.DEADLINE.reset(token)

    assert hook.spawned == []
    assert "without them" in capsys.readouterr().err


@pytest.mark.spawns_process
def test_a_racing_rerun_never_lands_a_trailer_twice(real_hook, message: Path, monkeypatch) -> None:
    trailers = ["--trailer", f"Session-Id: {SID}", "--trailer", "Co-Authored-By: Claude <noreply@anthropic.com>"]
    monkeypatch.setattr(real_hook, "_compute_trailer_args", lambda _msg: list(trailers))

    assert real_hook.main([str(message)]) == 0
    assert real_hook.main([str(message)]) == 0

    text = message.read_text(encoding="utf-8")
    assert text.count("Session-Id:") == 1
    assert text.count("Co-Authored-By:") == 1
