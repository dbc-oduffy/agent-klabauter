"""op_dispatch_nag: over-bound non-Claude EM nagged; others silent; zero spawns, throttled, one claimant."""

import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.session import op_dispatch_nag as nag

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True, creationflags=_NO_WINDOW)


_HEADS = {}


def _head(root):
    key = str(root)
    if key not in _HEADS:
        _HEADS[key] = subprocess.run(["git", "-C", key, "rev-parse", "HEAD"], check=True, capture_output=True,
                                     text=True, creationflags=_NO_WINDOW).stdout.strip()
    return _HEADS[key]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for i in range(3):
        (root / f"f{i}.txt").write_text("a\n" * 5)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    _head(root)
    monkeypatch.setattr(nag.xs_lane_budget, "lane_path",
                        lambda repo_root, sid: tmp_path / "hub" / sid / "lane.json")
    monkeypatch.setattr(
        warp_fire, "nag_text",
        lambda sid, sizing_rel=None, state_dir=None, host=None, edit_size=None, edit_size_truncated=False, repeat=False, *, codex_env=None: f"NAG[{host}]",
    )
    return root


def _own(root, sid, *rels):
    """Record `rels` as the session's own hand-edited paths (the lane record the write guard keeps)."""
    lane = root.parent / "hub" / sid / "lane.json"
    lane.parent.mkdir(parents=True, exist_ok=True)
    lane.write_text(json.dumps({"kind": "xs", "state": "open", "base_sha": _head(root), "paths": list(rels)}),
                    encoding="utf-8")


def _edit(root, files, lines_each, sid=None):
    for i in range(files):
        (root / f"f{i}.txt").write_text("b\n" * lines_each)
    if sid:
        _own(root, sid, *(f"f{i}.txt" for i in range(files)))


_ALL3 = ("f0.txt", "f1.txt", "f2.txt")


def _env(family):
    return {"COORDINATOR_AGENT_PROVIDER": family}


@pytest.mark.parametrize("family", ["codex", "grok", "agy"])
def test_over_bound_returns_nag(repo, family):
    _edit(repo, 3, 7, "sid1")
    assert nag.advisory_for_dispatch(repo, "sid1", _env(family)) == f"NAG[{family}]"


def test_nag_receives_measured_size_without_extra_spawn(repo, monkeypatch):
    seen = {}

    def spy(sid, sizing_rel=None, state_dir=None, host=None, edit_size=None, edit_size_truncated=False, repeat=False, *, codex_env=None):
        seen["size"] = edit_size
        seen["truncated"] = edit_size_truncated
        return "N"
    monkeypatch.setattr(warp_fire, "nag_text", spy)
    _edit(repo, 3, 7, "sid-size")
    assert nag.advisory_for_dispatch(repo, "sid-size", _env("codex")) == "N"
    assert seen["size"] == (3, 36)
    assert seen["truncated"] is False


def test_zero_op_hand_edit_session_nagged_on_first_non_op_call(repo, tmp_path):
    """Replay: codex hand-edits 3 tracked files and adds 2 new ones, never invoking an op; the
    first call from any other surface (no stamp, no lane) still gets the advisory, once."""
    _edit(repo, 3, 100)
    for i in range(2):
        (repo / f"new{i}.py").write_text("x\n" * 150)
    _own(repo, "never-invoked", *_ALL3, "new0.py", "new1.py")
    assert not (tmp_path / "hub" / "never-invoked" / nag._STAMP_FILENAME).exists()
    assert nag.advisory_for_dispatch(repo, "never-invoked", _env("codex")) == "NAG[codex]"
    nag.mark_nag_emitted(repo, "never-invoked")
    assert nag.advisory_for_dispatch(repo, "never-invoked", _env("codex")) is None


def test_under_bound_returns_none(repo):
    (repo / "f0.txt").write_text("a\na\nb\nb\nb\n")
    _own(repo, "sid1", "f0.txt")
    assert nag.advisory_for_dispatch(repo, "sid1", _env("codex")) is None


@pytest.mark.parametrize("env", [
    {"COORDINATOR_AGENT_PROVIDER": "claude"},
    {},
    {"COORDINATOR_AGENT_PROVIDER": "codex", "COORDINATOR_AGENT_ROLE": "worker"},
    {"COORDINATOR_AGENT_VENDOR": "grok", "COORDINATOR_AGENT_ROLE": "reviewer"},
])
def test_claude_subagent_unmarked_return_none(repo, env):
    _edit(repo, 3, 7, "sid1")
    assert nag.advisory_for_dispatch(repo, "sid1", env) is None


@pytest.fixture
def no_spawn(monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(a)
        raise AssertionError("spawned")
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    return calls


def test_zero_spawns_then_throttled(repo, no_spawn):
    _edit(repo, 3, 7, "sid1")
    t0 = time.process_time()
    assert nag.advisory_for_dispatch(repo, "sid1", _env("codex")) == "NAG[codex]"
    assert time.process_time() - t0 < 0.2
    nag.mark_nag_emitted(repo, "sid1")
    assert nag.advisory_for_dispatch(repo, "sid1", _env("codex")) is None
    assert no_spawn == []


def test_over_bound_own_edit_with_an_untracked_file_nags_with_no_spawn(repo, no_spawn):
    (repo / "f0.txt").write_text("b\n" * 7)
    (repo / "f1.txt").write_text("b\n" * 7)
    (repo / "new.txt").write_text("n\n" * 12)
    _own(repo, "sid-untracked", "f0.txt", "f1.txt", "new.txt")
    assert nag.advisory_for_dispatch(repo, "sid-untracked", _env("codex")) == "NAG[codex]"
    assert no_spawn == []


def test_binary_row_counts_as_file(repo):
    for i in range(3):
        (repo / f"f{i}.txt").write_bytes(b"\0\1\2" * 100)
    assert nag._measure(str(repo), _head(repo), list(_ALL3))[0] == 3
    _own(repo, "sid1", *_ALL3)
    assert nag.advisory_for_dispatch(repo, "sid1", _env("agy")) == "NAG[agy]"


def test_untracked_new_files_count_toward_bound(repo):
    rels = [f"new{i}.txt" for i in range(3)]
    for rel in rels:
        (repo / rel).write_text("n\n" * 12)
    assert nag._measure(str(repo), _head(repo), rels) == (3, 36)
    _own(repo, "sid1", *rels)
    assert nag.advisory_for_dispatch(repo, "sid1", _env("codex")) == "NAG[codex]"


def test_small_untracked_file_stays_under_bound(repo):
    (repo / "new.txt").write_text("n\n" * 5)
    assert nag._measure(str(repo), _head(repo), ["new.txt"]) == (1, 5)
    _own(repo, "sid1", "new.txt")
    assert nag.advisory_for_dispatch(repo, "sid1", _env("codex")) is None


def test_a_gitignored_path_in_the_lane_record_is_the_sessions_edit_and_counts(repo):
    (repo / ".gitignore").write_text("*.log\n")
    rels = [f"x{i}.log" for i in range(5)]
    for rel in rels:
        (repo / rel).write_text("n\n" * 50)
    assert nag._measure(str(repo), _head(repo), [".gitignore", *rels]) == (6, 251)


def test_coordinator_local_engine_output_not_counted(repo):
    (repo / ".coordinator-local").mkdir()
    rels = [f".coordinator-local/e{i}.txt" for i in range(5)]
    for rel in rels:
        (repo / rel).write_text("n\n" * 50)
    assert nag._measure(str(repo), _head(repo), rels) == (0, 0)


def test_state_records_not_counted(repo):
    (repo / "state").mkdir()
    rels = [f"state/r{i}.yaml" for i in range(5)]
    for rel in rels:
        (repo / rel).write_text("n\n" * 50)
    assert nag._measure(str(repo), _head(repo), rels) == (0, 0)


def test_binary_untracked_file_is_a_file(repo):
    (repo / "blob.bin").write_bytes(b"\0\1\2" * 100)
    assert nag._measure(str(repo), _head(repo), ["blob.bin"])[0] == 1


def test_measure_spawns_nothing(repo, no_spawn):
    (repo / "new.txt").write_text("n\n")
    nag._measure(str(repo), _head(repo), ["new.txt"])
    assert no_spawn == []


def test_unreadable_base_sha_fails_open_with_no_nag(repo):
    _edit(repo, 3, 7, "sid1")
    assert nag._measure(str(repo), "0" * 40, list(_ALL3)) == (0, 0)
    lane = repo.parent / "hub" / "sid1" / "lane.json"
    rec = json.loads(lane.read_text(encoding="utf-8"))
    rec["base_sha"] = "0" * 40
    lane.write_text(json.dumps(rec), encoding="utf-8")
    assert nag.advisory_for_dispatch(repo, "sid1", _env("codex")) is None


def test_foreign_session_dirt_over_the_bound_is_not_this_sessions_edit(repo, no_spawn):
    """Replay of the live 1b pass: a shared worktree dirty with other sessions' edits (26 files / 437 lines)
    nagged an EM that had made none. Same dirt nags its owner."""
    _edit(repo, 3, 40, "peer-sid")
    for i in range(3):
        (repo / f"peer{i}.py").write_text("x\n" * 50)
    assert nag.advisory_for_dispatch(repo, "own-sid", _env("codex")) is None
    assert no_spawn == []
    assert nag.advisory_for_dispatch(repo, "peer-sid", _env("codex")) == "NAG[codex]"


def test_nag_size_is_the_sessions_own_edit_not_the_worktree_dirt(repo, monkeypatch):
    seen = {}

    def spy(sid, sizing_rel=None, state_dir=None, host=None, edit_size=None, edit_size_truncated=False, repeat=False, *, codex_env=None):
        seen["size"], seen["truncated"] = edit_size, edit_size_truncated
        return "N"
    monkeypatch.setattr(warp_fire, "nag_text", spy)
    _edit(repo, 3, 40)
    (repo / "f0.txt").write_text("a\n" * 5 + "c\n" * 20)
    (repo / "mine.txt").write_text("m\n" * 4)
    (repo / "mine2.txt").write_text("m\n" * 8)
    _own(repo, "own-sid", "f0.txt", "mine.txt", "mine2.txt")
    assert nag.advisory_for_dispatch(repo, "own-sid", _env("codex")) == "N"
    assert seen == {"size": (3, 32), "truncated": False}


def test_own_paths_outside_the_repo_or_a_corrupt_record_count_nothing(repo, tmp_path):
    _own(repo, "odd", "../outside.txt", "C" + ":/abs.txt", "/abs.txt", "")
    assert nag._own_paths(repo, "odd") == []
    lane = tmp_path / "hub" / "bad" / "lane.json"
    lane.parent.mkdir(parents=True)
    lane.write_text("{not json", encoding="utf-8")
    assert nag._own_paths(repo, "bad") == []
    assert nag._own_paths(repo, "absent") == []


def test_under_bound_check_does_not_swallow_later_nag(repo, monkeypatch):
    """Replay of grok C3: an early under-bound check must not hold the nag window for the edit that
    crosses the bound once the short check window has passed."""
    clock = [1000.0]
    monkeypatch.setattr(nag.time, "time", lambda: clock[0])
    assert nag.advisory_for_dispatch(repo, "sid-late", _env("grok")) is None
    _edit(repo, 3, 7, "sid-late")
    clock[0] += nag.CHECK_SECONDS - 1
    assert nag.advisory_for_dispatch(repo, "sid-late", _env("grok")) is None
    clock[0] += 2
    assert nag.advisory_for_dispatch(repo, "sid-late", _env("grok")) == "NAG[grok]"
    nag.mark_nag_emitted(repo, "sid-late")
    clock[0] += nag.CHECK_SECONDS + 1
    assert nag.advisory_for_dispatch(repo, "sid-late", _env("grok")) is None
    clock[0] += nag.THROTTLE_SECONDS
    assert nag.advisory_for_dispatch(repo, "sid-late", _env("grok")) == "NAG[grok]"


def test_advisory_leaves_the_nag_window_open_until_the_writer_marks(repo, tmp_path):
    """The window is stamped by the writer that put the nag on the wire, so a dropped nag is not throttled."""
    _edit(repo, 3, 7, "sid-w")
    stamp = tmp_path / "hub" / "sid-w" / nag._STAMP_FILENAME
    assert nag.advisory_for_dispatch(repo, "sid-w", _env("grok")) == "NAG[grok]"
    assert not stamp.exists()
    nag.mark_nag_emitted(repo, "sid-w")
    assert stamp.exists()


def test_concurrent_claims_on_one_fresh_stamp_yield_exactly_one_winner(tmp_path):
    stamp = tmp_path / "hub" / "op-dispatch-nag.checked"
    barrier = threading.Barrier(12)

    def go(_):
        barrier.wait()
        return nag._claim(stamp, time.time(), nag.CHECK_SECONDS)
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(go, range(12)))
    assert results.count(True) == 1


def test_claim_is_refused_inside_the_window_and_regranted_after_it(tmp_path):
    stamp = tmp_path / "hub" / "op-dispatch-nag.checked"
    assert nag._claim(stamp, 1000.0, 5) is True
    assert nag._claim(stamp, 1002.0, 5) is False
    assert nag._claim(stamp, 1006.0, 5) is True


def test_nag_module_source_imports_no_subprocess():
    assert "import subprocess" not in Path(nag.__file__).read_text(encoding="utf-8")


def test_nag_module_import_does_not_load_the_git_object_reader():
    """The hook path reads the lane record only; the object reader loads when a budget measure needs it."""
    code = (
        "import sys; from coordinator_core.session import op_dispatch_nag; "
        "print('coordinator_core.git.git_objects' in sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, creationflags=_NO_WINDOW)
    assert out.stdout.strip() == "False", out.stderr
