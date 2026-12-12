"""A warm slot is repaired in place for a full request, an unreadable closure or an interrupted advance, never refilled whole-tree."""
from __future__ import annotations

import subprocess
import tempfile
import threading
from contextlib import contextmanager

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

MOD_TEST = "tests/test_mod.py"
SCOPED = frozenset({"pkg/__init__.py", "pkg/mod.py", MOD_TEST})
EXCLUDED = cov._SPARSE_EXCLUDE[0] + "run.json"
GITLINK = "vendor/sub"
MISSING = sorted(["docs/more/unrelated2.txt", "docs/unrelated.txt", "pkg/other.py", EXCLUDED, GITLINK])


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


@contextmanager
def _thread_slot(root, label="peer"):
    """Another thread holding one pool slot of `root` for the scope (one thread holds one slot); yields its slot holder."""
    taken, release, out = threading.Event(), threading.Event(), {}

    def run():
        try:
            with cov._mirror_lock(root, label) as mroot:
                out["slot"] = mroot
                taken.set()
                release.wait(60)
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc
            taken.set()

    thread = threading.Thread(target=run)
    thread.start()
    assert taken.wait(60)
    if "error" in out:
        thread.join(60)
        raise out["error"]
    try:
        yield out["slot"]
    finally:
        release.set()
        thread.join(60)


def _git(root, *args):
    out = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    )
    return out.stdout.strip()


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _commit(root, message, *paths):
    _git(root, "add", *(paths or ("-A",)))
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/mod.py", "VALUE = 1\n")
    _write(root, "pkg/other.py", "OTHER = 2\n")
    _write(root, MOD_TEST, "from pkg import mod\n")
    _write(root, "docs/unrelated.txt", "unrelated\n")
    _write(root, "docs/more/unrelated2.txt", "unrelated\n")
    _write(root, EXCLUDED, "{}\n")
    _commit(root, "init")
    _git(root, "update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},{GITLINK}")
    _git(root, "commit", "-q", "-m", "gitlink")
    return root


def _dest(mroot, root):
    return mroot / root.resolve().name


def _leg_log():
    notes: list = []

    @contextmanager
    def leg(name):
        extra: dict = {}
        yield extra
        notes.append((name, extra))

    return leg, notes


def _checkout(notes):
    return next(extra for name, extra in notes if name == "checkout")


@pytest.fixture
def spawns(monkeypatch):
    seen: list = []
    real = cov._run

    def spy(argv, cwd, timeout, *a, **k):
        seen.append((tuple(argv[1:]), timeout))
        return real(argv, cwd, timeout, *a, **k)

    monkeypatch.setattr(cov, "_run", spy)
    return seen


@pytest.fixture
def staged(monkeypatch):
    seen: list = []
    real = cov._stage_and_write

    def spy(dest, put, *a, **k):
        seen.append(sorted(p for p, _, _ in put))
        return real(dest, put, *a, **k)

    monkeypatch.setattr(cov, "_stage_and_write", spy)
    return seen


def _argvs(spawns):
    return [argv for argv, _ in spawns]


def _read_tree_spawns(spawns):
    return [a for a in _argvs(spawns) if a[0] == "read-tree"]


def _single_sha_read_tree(spawns):
    return [a for a in _read_tree_spawns(spawns) if a[1:3] == ("-m", "-u") and len(a) == 4]


def _scoped_slot(tmp_path, closure=SCOPED):
    root = _repo(tmp_path)
    mroot = tmp_path / "m"
    sha = _git(root, "rev-parse", "HEAD")
    leg, _ = _leg_log()
    cov._prepare(root, mroot, sha, leg, closure=closure)
    return root, mroot, sha


def _full_slot(tmp_path):
    root = _repo(tmp_path)
    mroot = tmp_path / "m"
    sha = _git(root, "rev-parse", "HEAD")
    leg, _ = _leg_log()
    cov._prepare(root, mroot, sha, leg, closure=None)
    return root, mroot, sha


def _index(dest):
    return _git(dest, "ls-files", "-s", "-t")


def _tree_bytes(dest):
    return {
        p.relative_to(dest).as_posix(): p.read_bytes()
        for p in dest.rglob("*") if p.is_file() and ".git" not in p.relative_to(dest).parts
    }


def _fresh_full(tmp_path, root, sha):
    leg, _ = _leg_log()
    fresh = tmp_path / "fresh"
    cov._prepare(root, fresh, sha, leg, closure=None)
    return _dest(fresh, root)


def test_a_full_request_widens_a_warm_scoped_slot_in_place(tmp_path, spawns, staged):
    root, mroot, sha = _scoped_slot(tmp_path)
    assert not (_dest(mroot, root) / "docs" / "unrelated.txt").exists()
    spawns.clear()
    staged.clear()
    leg, notes = _leg_log()

    cov._prepare(root, mroot, sha, leg, closure=None)

    dest = _dest(mroot, root)
    assert not _read_tree_spawns(spawns) and not any(a[0] == "clone" for a in _argvs(spawns))
    assert [name for name, _ in notes] == ["checkout"] and "cold_cause" not in _checkout(notes)
    assert _checkout(notes)["warm_repair"] == "closure-to-full"
    assert staged == [MISSING]
    assert (dest / "docs" / "unrelated.txt").is_file() and (dest / "pkg" / "other.py").is_file()
    assert not (dest / EXCLUDED).exists()
    assert cov._mirror_closure(mroot) is None and cov._state_read(mroot) == sha
    assert _checkout(notes)["files_written"] == 4


def test_a_widened_slot_ends_with_the_index_and_files_of_a_fresh_full_fill(tmp_path):
    root, mroot, sha = _scoped_slot(tmp_path)
    leg, _ = _leg_log()
    cov._prepare(root, mroot, sha, leg, closure=None)
    dest = _dest(mroot, root)

    fresh = _fresh_full(tmp_path, root, sha)

    assert _index(dest) == _index(fresh)
    assert f"H 160000 {'a' * 40} 0\t{GITLINK}" in _index(dest)
    assert any(line.startswith("S ") and line.endswith(EXCLUDED) for line in _index(dest).splitlines())
    assert _tree_bytes(dest) == _tree_bytes(fresh)


def test_a_widened_slot_advances_as_a_full_mirror_and_a_second_full_request_writes_nothing(tmp_path, spawns, staged):
    root, mroot, sha = _scoped_slot(tmp_path)
    leg, _ = _leg_log()
    cov._prepare(root, mroot, sha, leg, closure=None)
    _write(root, "docs/unrelated.txt", "changed\n")
    head = _commit(root, "second", "docs/unrelated.txt")
    spawns.clear()
    staged.clear()
    leg, notes = _leg_log()

    cov._prepare(root, mroot, head, leg, closure=None)

    assert (_dest(mroot, root) / "docs" / "unrelated.txt").read_text(encoding="utf-8") == "changed\n"
    assert not _read_tree_spawns(spawns) and staged == []
    assert "warm_repair" not in _checkout(notes) and cov._state_read(mroot) == head


def test_the_widen_runs_at_the_flat_budget_with_no_path_term(tmp_path, monkeypatch, spawns):
    root, mroot, sha = _scoped_slot(tmp_path)
    monkeypatch.setattr(cov, "EXPORT_STEP_S_PER_PATH", 50.0)
    flat = cov.export_step_timeout_s()
    assert cov.export_step_timeout_s(len(MISSING)) > flat
    spawns.clear()
    leg, _ = _leg_log()

    cov._prepare(root, mroot, sha, leg, closure=None)

    budgets = {argv[0]: timeout for argv, timeout in spawns if argv[0] in ("update-index", "checkout-index", "ls-tree")}
    assert budgets["update-index"] == flat and budgets["checkout-index"] == flat and budgets["ls-tree"] == flat
    assert len([argv for argv, _ in spawns if argv[0] == "ls-tree"]) == 1


@pytest.mark.parametrize("damage", ["garbage", "missing", "digest-mismatch"])
def test_a_damaged_closure_file_is_re_derived_from_the_slot_index_and_stays_warm(tmp_path, spawns, staged, damage):
    root, mroot, sha = _scoped_slot(tmp_path)
    closure_file = mroot / cov._CLOSURE_FILE
    if damage == "garbage":
        closure_file.write_text("{not json", encoding="utf-8")
    elif damage == "missing":
        closure_file.unlink()
    else:
        closure_file.write_text('["pkg/mod.py"]', encoding="utf-8")
    spawns.clear()
    staged.clear()
    leg, notes = _leg_log()

    cov._prepare(root, mroot, sha, leg, closure=SCOPED)

    assert [name for name, _ in notes] == ["checkout"] and "cold_cause" not in _checkout(notes)
    assert _checkout(notes)["warm_repair"] == "closure-unreadable"
    assert not _read_tree_spawns(spawns) and staged == []
    assert cov._mirror_closure(mroot) == SCOPED
    assert cov._state_digest(mroot) == cov._closure_digest(SCOPED)
    assert not (_dest(mroot, root) / "docs" / "unrelated.txt").exists()


def test_a_damaged_closure_and_a_full_request_repair_then_widen_with_no_whole_tree_read(tmp_path, spawns, staged):
    root, mroot, sha = _scoped_slot(tmp_path)
    (mroot / cov._CLOSURE_FILE).write_text("{not json", encoding="utf-8")
    spawns.clear()
    staged.clear()
    leg, notes = _leg_log()

    cov._prepare(root, mroot, sha, leg, closure=None)

    assert _checkout(notes)["warm_repair"] == "closure-unreadable,closure-to-full"
    assert not _read_tree_spawns(spawns)
    assert staged == [MISSING]
    assert cov._mirror_closure(mroot) is None


def test_a_widen_that_fails_mid_write_leaves_the_slot_without_state(tmp_path, monkeypatch):
    root, mroot, sha = _scoped_slot(tmp_path)
    assert cov._state_read(mroot) == sha

    def boom(dest, put, *a, **k):
        raise RuntimeError("write failed")

    monkeypatch.setattr(cov, "_stage_and_write", boom)

    with pytest.raises(RuntimeError):
        cov._widen_to_full(_dest(mroot, root), mroot, sha, SCOPED)

    assert cov._state_read(mroot) is None


@pytest.mark.parametrize("damage", ["garbage", "missing"])
def test_an_unreadable_slot_index_stays_cold_with_its_named_cause(tmp_path, damage):
    root, mroot, sha = _scoped_slot(tmp_path)
    (mroot / cov._CLOSURE_FILE).write_text("{not json", encoding="utf-8")
    index = _dest(mroot, root) / ".git" / "index"
    if damage == "garbage":
        index.write_bytes(b"not an index")
    else:
        index.unlink()
    leg, notes = _leg_log()

    cov._prepare(root, mroot, sha, leg, closure=SCOPED)

    assert [name for name, _ in notes] == ["clone", "checkout"]
    assert _checkout(notes)["cold_cause"] == "closure-unreadable"
    assert cov._mirror_closure(mroot) == SCOPED


def test_a_non_plain_file_change_on_a_scoped_slot_still_rebuilds_with_its_named_cause(tmp_path):
    root, mroot, sha = _scoped_slot(tmp_path, SCOPED | {"pkg/link"})
    blob = subprocess.run(
        ["git", "-C", str(root), "hash-object", "-w", "--stdin"], input="pkg/mod.py", check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()
    _git(root, "update-index", "--add", "--cacheinfo", f"120000,{blob},pkg/link")
    _git(root, "commit", "-q", "-m", "link")
    head = _git(root, "rev-parse", "HEAD")
    leg, notes = _leg_log()

    cov._prepare(root, mroot, head, leg, closure=SCOPED | {"pkg/link"})

    assert [name for name, _ in notes] == ["clone", "checkout"]
    assert _checkout(notes)["cold_cause"] == "rebuild-after-stale"


def _interrupted_full_slot(tmp_path):
    """A full slot whose advance to a second commit was killed: `at` null, a dirty file, a stray, a stale lock."""
    root, mroot, sha = _full_slot(tmp_path)
    _write(root, "pkg/mod.py", "VALUE = 2\n")
    _write(root, "docs/added.txt", "added\n")
    head = _commit(root, "second", "pkg/mod.py", "docs/added.txt")
    dest = _dest(mroot, root)
    cov._state_write(mroot, None)
    _write(dest, "pkg/other.py", "scribbled\n")
    _write(dest, "stray/untracked.txt", "stray\n")
    (dest / ".git" / "index.lock").write_text("", encoding="utf-8")
    return root, mroot, head


def test_a_full_slot_left_at_null_resumes_with_one_reset_read_tree_at_the_flat_budget(tmp_path, spawns, staged):
    root, mroot, head = _interrupted_full_slot(tmp_path)
    spawns.clear()
    leg, notes = _leg_log()

    cov._prepare(root, mroot, head, leg, closure=None)

    dest = _dest(mroot, root)
    assert [name for name, _ in notes] == ["checkout"] and "cold_cause" not in _checkout(notes)
    assert _checkout(notes)["warm_repair"] == "no-state"
    resets = [(a, t) for a, t in spawns if a[0] == "read-tree"]
    assert resets == [(("read-tree", "--reset", "-u", head), cov.export_step_timeout_s())]
    assert not _single_sha_read_tree(spawns) and not any(a[0] == "clone" for a in _argvs(spawns))
    assert cov._state_read(mroot) == head and cov._mirror_closure(mroot) is None
    assert not (dest / "stray").exists() and not (dest / ".git" / "index.lock").exists()
    fresh = _fresh_full(tmp_path, root, head)
    assert _index(dest) == _index(fresh) and _tree_bytes(dest) == _tree_bytes(fresh)


def test_a_slot_with_no_index_is_not_resumed_and_is_named_no_state(tmp_path):
    root, mroot, head = _interrupted_full_slot(tmp_path)
    (_dest(mroot, root) / ".git" / "index").unlink()
    leg, notes = _leg_log()

    cov._prepare(root, mroot, head, leg, closure=None)

    assert [name for name, _ in notes] == ["clone", "checkout"]
    assert _checkout(notes)["cold_cause"] == "no-state" and "warm_repair" not in _checkout(notes)
    assert cov._state_read(mroot) == head


def test_a_scoped_request_does_not_resume_a_full_slot_left_at_null(tmp_path):
    root, mroot, head = _interrupted_full_slot(tmp_path)
    leg, notes = _leg_log()

    cov._prepare(root, mroot, head, leg, closure=SCOPED)

    assert _checkout(notes)["cold_cause"] == "no-state"


def test_a_scoped_slot_left_at_null_stays_cold(tmp_path):
    root, mroot, sha = _scoped_slot(tmp_path)
    cov._state_write(mroot, None)
    leg, notes = _leg_log()

    cov._prepare(root, mroot, sha, leg, closure=None)

    assert _checkout(notes)["cold_cause"] == "no-state"


def test_a_resume_the_git_refuses_is_rebuilt_with_its_named_cause(tmp_path):
    root, mroot, head = _interrupted_full_slot(tmp_path)
    (_dest(mroot, root) / ".git" / "index").write_bytes(b"not an index")
    leg, notes = _leg_log()

    cov._prepare(root, mroot, head, leg, closure=None)

    assert [name for name, _ in notes] == ["clone", "checkout"]
    assert _checkout(notes)["cold_cause"] == "rebuild-after-stale"


def _slot_state(root, slot, at, scoped):
    mroot = cov.mirror_root(root, slot)
    if at is None:
        mroot.mkdir(parents=True)
        return mroot
    cov._state_write(mroot, at, SCOPED if scoped else None)
    return mroot


def test_a_full_request_takes_the_warm_full_slot_before_a_scoped_one(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _slot_state(root, 0, "a" * 40, scoped=True)
    full = _slot_state(root, 1, "a" * 40, scoped=False)

    with cov._mirror_lock(root) as taken:
        assert taken == full


def test_slots_are_taken_warm_full_then_warm_scoped_then_cold_stable_by_number(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    cold = _slot_state(root, 0, None, scoped=False)
    scoped = _slot_state(root, 1, "a" * 40, scoped=True)
    full = _slot_state(root, 2, "a" * 40, scoped=False)
    full_late = _slot_state(root, 3, "a" * 40, scoped=False)
    order = []

    with _thread_slot(root) as first:
        order.append(first)
        with _thread_slot(root) as second:
            order.append(second)
            with _thread_slot(root) as third:
                order.append(third)
                with _thread_slot(root) as fourth:
                    order.append(fourth)

    assert order == [full, full_late, scoped, cold]
