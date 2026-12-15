"""A test leg whose budget is spent while every clean-mirror slot stays held is a `mirror_busy` zero-run, never zero-collected."""
import subprocess
import threading
from contextlib import contextmanager

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          creationflags=_NO_WINDOW).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_mod.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def busy(monkeypatch):
    def _busy(*_a, **_k):
        raise cov.MirrorBusy("all 4 clean-mirror slots held by pid 1")

    monkeypatch.setattr(cov, "_mirror_lock", _busy)


def _leg(repo, **kwargs):
    return tlr.run(["tests/test_mod.py"], base_sha=None, head_sha=None, base_export_out=None, budget_s=0.0,
                   cwd=str(repo), **kwargs)


@pytest.mark.parametrize("touched, measured", [
    ((), False),
    ((), True),
    (("tests/test_mod.py",), False),
    (("tests/test_mod.py",), True),
])
def test_budget_spent_while_mirror_busy_stamps_mirror_busy(repo, busy, touched, measured):
    verdict = _leg(repo, touched=touched, measured=measured)
    assert verdict["tests_run"] == 0
    assert verdict[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_MIRROR_BUSY == "mirror_busy"
    assert "clean mirror busy" in verdict["summary"]
    assert "own_tree_skipped" not in verdict
    assert ltt.is_zero_collected(verdict) is False


def test_mirror_busy_is_not_a_zero_collected_cause():
    assert ltt.ZERO_RUN_MIRROR_BUSY not in ltt.ZERO_COLLECTED_CAUSES
    assert ltt.is_zero_collected({"tests_run": 0, ltt.ZERO_RUN_CAUSE_KEY: ltt.ZERO_RUN_ZERO_COLLECTED}) is True


_HOLDER = {"slot": 0, "pid": 4242, "holder": "test-leg-run", "acquired_at": "2026-12-12T19:04:59Z"}


def test_awaiting_mirror_names_the_live_holder_each_repoll_pass(capsys):
    tries = {"n": 0}

    def call():
        tries["n"] += 1
        if tries["n"] <= 2:
            raise cov.MirrorBusy("clean mirror busy", [_HOLDER])
        return "slot"

    assert tlr._awaiting_mirror(call, lambda: 30.0) == "slot"
    lines = [ln for ln in capsys.readouterr().err.splitlines() if "waiting on" in ln]
    assert len(lines) == 2
    assert all("pid 4242" in ln and "test-leg-run" in ln for ln in lines)


def test_awaiting_mirror_raises_without_a_line_once_the_budget_is_spent(capsys):
    def call():
        raise cov.MirrorBusy("clean mirror busy", [_HOLDER])

    with pytest.raises(cov.MirrorBusy):
        tlr._awaiting_mirror(call, lambda: 0.0)
    assert "waiting on" not in capsys.readouterr().err


def test_stamp_mirror_busy_carries_holders_and_names_the_pid():
    result = {}
    tlr._stamp_mirror_busy(result, cov.MirrorBusy("clean mirror busy: all 4 slots held", [_HOLDER]))
    assert result["mirror_holders"] == [_HOLDER]
    assert "pid 4242" in result["summary"] and "test-leg-run" in result["summary"]
    assert result[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_MIRROR_BUSY


def test_stamp_mirror_busy_without_holders_has_no_holder_key():
    result = {}
    tlr._stamp_mirror_busy(result, cov.MirrorBusy("clean mirror busy"))
    assert "mirror_holders" not in result
    assert result["summary"] == "clean mirror busy"


def _overlay_result():
    return {
        "tests_run": 0,
        "import_error": {"path": "tests/test_mod.py", "run_id": None},
        "import_error_text": "E   ImportError: cannot import name 'x' from 'y'",
    }


def test_overlay_export_error_stays_a_skipped_rerun(repo, monkeypatch):
    monkeypatch.setattr(cov, "_mirror_lock", lambda *_a, **_k: (_ for _ in ()).throw(cov.ExportError("clone down")))
    result = _overlay_result()
    tlr._overlay_fallback(result, ["tests/test_mod.py"], "a" * 40, repo, lambda: 1.0)
    assert "overlay_rerun_skipped" in result
    assert result.get(ltt.ZERO_RUN_CAUSE_KEY) != ltt.ZERO_RUN_MIRROR_BUSY
    assert result["import_error_text"].startswith("E   ImportError")


def test_overlay_mirror_busy_stamps_mirror_busy_not_the_in_place_skip(repo, monkeypatch):
    monkeypatch.setattr(cov, "_mirror_lock", lambda *_a, **_k: (_ for _ in ()).throw(
        cov.MirrorBusy("all 4 clean-mirror slots held by pid 1")))
    result = _overlay_result()
    tlr._overlay_fallback(result, ["tests/test_mod.py"], "a" * 40, repo, lambda: 1.0)
    assert result["tests_run"] == 0
    assert result[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_MIRROR_BUSY == "mirror_busy"
    assert "clean mirror busy" in result["summary"]
    assert "overlay_rerun_skipped" not in result
    assert "import_error_text" not in result and "import_error" not in result
    assert ltt.is_zero_collected(result) is False


def _peer_slot(root):
    taken, release, out = threading.Event(), threading.Event(), {}

    def run():
        try:
            with cov._mirror_lock(root, "peer") as mroot:
                out["slot"] = mroot
                taken.set()
                release.wait(30)
        except Exception as exc:  # noqa: BLE001 -- the busy peer reports MirrorBusy to the caller
            out["error"] = exc
            taken.set()

    thread = threading.Thread(target=run)
    thread.start()
    assert taken.wait(30), "peer slot acquire did not finish"
    return thread, release, out


def _assert_exactly_one_slot(root, mine):
    """The process holds one slot, `mine`: a second thread of it takes no further slot and is answered busy."""
    extra = _peer_slot(root)
    try:
        assert isinstance(extra[2].get("error"), cov.MirrorBusy)
        assert "slot" not in extra[2]
        assert mine in {cov.mirror_root(root, slot) for slot in range(cov.MIRROR_SLOTS)}
    finally:
        extra[1].set()
        extra[0].join(30)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_reentry_while_own_tree_is_open_holds_one_slot(repo, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_WAIT_S", 0.0)
    monkeypatch.setattr(cov, "MIRROR_POLL_S", 0.01)
    monkeypatch.setattr(cov, "_commit_sha", lambda _root, _rev: "b" * 40)
    monkeypatch.setattr(tlr, "_prepare_live", lambda *a, **k: repo)
    leg = threading.get_ident()
    held = {}
    real_lock = cov._mirror_lock

    @contextmanager
    def wrapped(root, label="clean-overlay"):
        with real_lock(root, label) as mroot:
            if threading.get_ident() == leg:
                held.setdefault("slot", mroot)
            yield mroot

    monkeypatch.setattr(cov, "_mirror_lock", wrapped)
    saw = {"retry": 0, "overlay": 0}

    def fake_pytest(argv, dest, env):
        saw["overlay"] += 1
        _assert_exactly_one_slot(repo, held["slot"])
        return subprocess.CompletedProcess(argv, 0, "1 passed in 0.01s\n", "")

    monkeypatch.setattr(cov, "_run_pytest_retrying", fake_pytest)

    def phase(targets, cwd, left, all_reds, shown, red_non, batch=None):
        _assert_exactly_one_slot(repo, held["slot"])
        tries = {"n": 0}

        def call():
            tries["n"] += 1
            if tries["n"] == 1:
                raise cov.MirrorBusy("clean mirror busy")
            with cov._mirror_lock(repo, "test-leg-run") as inner:
                assert inner == held["slot"]
                saw["retry"] += 1
                _assert_exactly_one_slot(repo, held["slot"])
                return inner

        assert tlr._awaiting_mirror(call, lambda: 30.0) == held["slot"]
        fb = {"tests_run": 0, "not_a_test": [], "import_error": {"path": "tests/test_mod.py", "run_id": None}}
        tlr._overlay_fallback(fb, ["tests/test_mod.py"], "a" * 40, repo, lambda: 30.0)
        assert "overlay_rerun_skipped" not in fb
        _assert_exactly_one_slot(repo, held["slot"])
        return 0, ["1 passed in 0.01s"], [], "", "1 passed in 0.01s"

    monkeypatch.setattr(tlr, "_cwd_phase", phase)
    verdict = tlr.run(["tests/test_mod.py"], base_sha="b" * 40, head_sha=None, base_export_out=None,
                      budget_s=30, cwd=str(repo))
    assert saw == {"retry": 1, "overlay": 1}
    assert verdict["tests_run"] == 1 and verdict["status_after"] == "pass"
    assert held["slot"] in {cov.mirror_root(repo, slot) for slot in range(cov.MIRROR_SLOTS)}
