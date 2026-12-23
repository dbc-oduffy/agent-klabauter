"""run_pointers: put, drop and held round-trip; a reader never lists after the first read; a paused writer, a lost lock,
a corrupt file and two writer processes leave no token unseen."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from coordinator_core import locked_write
from coordinator_core.ops.dispatch_emit import run_pointers as rp

REPO = Path(__file__).resolve().parents[4]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git" / "objects").mkdir(parents=True)
    (repo / ".git" / "refs").mkdir()
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    rp._reconciled.clear()
    rp._cache.clear()
    monkeypatch.setattr(rp, "default_lister", None)
    return repo


def _fields(n: int = 1) -> dict:
    return {"sizing_rel": f"state/sizings/s{n}.yaml", "session_id": f"sess-{n}", "ask_sha256": f"{n:064x}", "minted_at": time.time()}


def _ids(root: Path, states=rp.STATES) -> list[str]:
    return [p["run_id"] for p in rp.held(root, states)]


def _child_env(home: Path) -> dict:
    """A child environment with `home` as settings and user home; `Path.home()` reads USERPROFILE on Windows."""
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "COORDINATOR_SETTINGS_HOME": str(home), "HOME": str(home), "USERPROFILE": str(home)}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def _child(root: Path, home: Path, body: str) -> subprocess.CompletedProcess:
    code = f"import sys; sys.path.insert(0, {str(REPO)!r})\nfrom pathlib import Path\nfrom coordinator_core.ops.dispatch_emit import run_pointers as rp\nroot = Path({str(root)!r})\n" + textwrap.dedent(body)
    env = _child_env(home)
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, creationflags=_NO_WINDOW, timeout=120)


def test_put_held_drop_round_trip_with_fields(root: Path) -> None:
    fields = _fields()
    assert rp.put(root, "run-a", "live", fields)
    assert rp.put(root, "run-b", "claimed", _fields(2))
    (got,) = rp.held(root, ["live"])
    assert got == {"run_id": "run-a", "state": "live", **fields}
    assert _ids(root) == ["run-a", "run-b"]
    assert rp.drop(root, "run-a", "live")
    assert _ids(root) == ["run-b"]


def test_an_unknown_state_is_refused(root: Path) -> None:
    with pytest.raises(ValueError):
        rp.put(root, "run-a", "bogus", {})


def test_the_reader_lists_once_then_never_again(root: Path) -> None:
    calls: list = []

    def lister(r: Path):
        calls.append(r)
        return [("live", "run-old", _fields(9))]

    assert _ids(root) == []  # no lister registered: nothing to list
    rp._reconciled.clear()
    assert [p["run_id"] for p in rp.held(root, lister=lister)] == ["run-old"]
    rp.put(root, "run-new", "live", _fields())
    assert [p["run_id"] for p in rp.held(root, lister=lister)] == ["run-new", "run-old"]
    rp.held(root, lister=lister)
    assert len(calls) == 1


def test_a_reader_in_a_second_process_sees_a_pointer_whose_token_is_not_published_yet(root: Path, tmp_path: Path) -> None:
    assert rp.put(root, "run-paused", "live", _fields())  # the writer paused between its put and the token publish
    done = _child(root, tmp_path / "home", "print(','.join(p['run_id'] for p in rp.held(root)))")
    assert done.stdout.strip() == "run-paused", done.stderr


def test_a_reader_in_a_second_process_sees_a_pointer_whose_token_is_gone(root: Path, tmp_path: Path) -> None:
    """The writer unlinked the token and paused before its drop: the pointer stays, and the reader skips it by the missing token."""
    assert rp.put(root, "run-gone", "live", _fields())
    done = _child(root, tmp_path / "home", "print(','.join(p['run_id'] for p in rp.held(root, ['live'])))")
    assert done.stdout.strip() == "run-gone", done.stderr
    assert rp.drop(root, "run-gone", "live")
    done = _child(root, tmp_path / "home", "print(','.join(p['run_id'] for p in rp.held(root, ['live'])))")
    assert done.stdout.strip() == "", done.stderr


def test_two_processes_put_fifty_runs_each_and_none_is_lost(root: Path, tmp_path: Path) -> None:
    body = "for i in range(50): assert rp.put(root, f'{TAG}-{i}', 'live', {'minted_at': 1e12}), i"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", f"TAG={tag!r}\n" + "import sys; sys.path.insert(0, " + repr(str(REPO)) + ")\nfrom pathlib import Path\nfrom coordinator_core.ops.dispatch_emit import run_pointers as rp\nroot = Path(" + repr(str(root)) + ")\n" + body],
            env=_child_env(tmp_path / "home"),
            creationflags=_NO_WINDOW,
        )
        for tag in ("p1", "p2")
    ]
    assert [p.wait(timeout=180) for p in procs] == [0, 0]
    ids = set(_ids(root, ["live"]))
    assert ids == {f"{t}-{i}" for t in ("p1", "p2") for i in range(50)}


def test_a_corrupt_file_rebuilds_once_from_the_listing(root: Path) -> None:
    rp.put(root, "run-a", "live", _fields())
    rp.pointer_path(root).write_text("{not json", encoding="utf-8")
    rp._reconciled.clear()
    rp._cache.clear()
    calls: list = []

    def lister(r: Path):
        calls.append(r)
        return [("live", "run-a", _fields()), ("spent", "run-b", _fields(2))]

    assert [p["run_id"] for p in rp.held(root, lister=lister)] == ["run-a", "run-b"]
    rp.held(root, lister=lister)
    assert len(calls) == 1


def test_a_put_that_cannot_take_the_lock_leaves_the_marker_and_the_next_read_finds_the_token(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = locked_write.held_lock

    def refuse(*a, **k):
        raise locked_write.LockTimeout("held elsewhere")

    monkeypatch.setattr(locked_write, "held_lock", refuse)
    assert rp.put(root, "run-lost", "live", _fields()) is False  # the mint goes on: no raise
    monkeypatch.setattr(locked_write, "held_lock", real)
    path = rp.pointer_path(root)
    assert rp._dirty_path(path).exists()
    rp._reconciled.add(str(path))  # a reconciled root: only the marker sends the reader to the listing
    seen = rp.held(root, lister=lambda r: [("live", "run-lost", _fields())])
    assert [p["run_id"] for p in seen] == ["run-lost"]
    assert not rp._dirty_path(path).exists()


def test_a_reconcile_never_overwrites_a_newer_put(root: Path) -> None:
    newer = _fields(5)
    rp.put(root, "run-a", "live", newer)
    rp.reconcile(root, lambda r: [("live", "run-a", _fields(1))])
    (got,) = rp.held(root, ["live"])
    assert got["sizing_rel"] == newer["sizing_rel"]


def test_a_pointer_file_lost_during_the_listing_is_rebuilt_from_a_second_listing(root: Path) -> None:
    rp.put(root, "kept", "live", _fields())

    def lister(r: Path) -> list:
        if rp.pointed(r):
            rp.pointer_path(r).unlink()
            return []
        return [("live", "kept", _fields())]

    assert rp.reconcile(root, lister)
    assert _ids(root) == ["kept"]


def test_writes_prune_past_the_ttl_and_the_retention_but_not_claimed_entries(root: Path) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    now = time.time()
    rp.put(root, "live-old", "live", {"minted_at": now - run_token.TTL_SECONDS - 10})
    rp.put(root, "spent-old", "spent", {"minted_at": now - run_token.RETENTION_SECONDS - 10})
    rp.put(root, "spent-new", "spent", {"minted_at": now - run_token.TTL_SECONDS - 10})
    rp.put(root, "claimed-old", "claimed", {"minted_at": now - run_token.RETENTION_SECONDS - 10})
    rp.put(root, "live-new", "live", {"minted_at": now})
    assert set(_ids(root)) == {"spent-new", "claimed-old", "live-new"}
