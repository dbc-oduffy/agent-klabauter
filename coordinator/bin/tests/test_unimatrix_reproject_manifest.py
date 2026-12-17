"""Behavior pins for the reproject preimage manifest: exact capture and restore of links, trees, files, markers and doctrine blocks.

Tests named *_ntfs create real directory junctions and run only on win32; *_seam run everywhere through FakeLinkOps;
*_posix use real symlinks and are skipped on win32.
"""
import json
import os
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import reproject_manifest as rm  # noqa: E402

pytestmark = pytest.mark.complete

ntfs = pytest.mark.skipif(sys.platform != "win32", reason="real NTFS junctions exist only on win32")
posix = pytest.mark.skipif(sys.platform == "win32", reason="real symlinks need POSIX")

BEGIN_A = "<!-- BEGIN coordinator-doctrine (managed by unimatrix-install; edits inside are overwritten) -->"
END_A = "<!-- END coordinator-doctrine -->"
BEGIN_B = "<!-- BEGIN unimatrix-peer-doctrine (managed by unimatrix-install; edits inside are overwritten) -->"
END_B = "<!-- END unimatrix-peer-doctrine -->"
BLOCKS = [(BEGIN_A, END_A), (BEGIN_B, END_B)]
MARKER_BYTES = b"managed by unimatrix-install\n"


class FakeLinkOps(rm.LinkOps):
    """Records link creation in memory; each link is a placeholder directory so the path exists."""

    def __init__(self):
        self.links = {}
        self.calls = []

    def is_junction(self, path):
        return self.links.get(str(path), (None,))[0] == "junction" and os.path.isdir(path)

    def is_symlink(self, path):
        return self.links.get(str(path), (None,))[0] == "symlink" and os.path.isdir(path)

    def readlink(self, path):
        return self.links[str(path)][1]

    def make_junction(self, link, target):
        self.calls.append(("junction", str(link), str(target)))
        Path(link).mkdir()
        self.links[str(link)] = ("junction", str(target))

    def make_symlink(self, link, target, is_dir=None):
        self.calls.append(("symlink", str(link), str(target)))
        Path(link).mkdir()
        self.links[str(link)] = ("symlink", str(target))

    def remove_link(self, path):
        self.calls.append(("remove", str(path)))
        os.rmdir(path)
        self.links.pop(str(path), None)


def snapshot(root):
    out = {}
    for parent, dirs, files in os.walk(root):
        for d in dirs:
            out[os.path.relpath(os.path.join(parent, d), root)] = "<dir>"
        for f in files:
            out[os.path.relpath(os.path.join(parent, f), root)] = Path(parent, f).read_bytes()
    return out


def scribble(path):
    """Replace whatever is at `path` with a different regular file."""
    if os.path.islink(path) or (os.path.isdir(path) and not os.listdir(path)):
        if os.path.islink(path):
            os.unlink(path)
        else:
            os.rmdir(path)
    elif os.path.isdir(path):
        import shutil
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.unlink(path)
    Path(path).write_bytes(b"applied\n")


def junction_roundtrip(tmp_path, ops, make):
    skills = tmp_path / "skills"
    skills.mkdir()
    real = tmp_path / "real-pickup"
    real.mkdir()
    (real / "SKILL.md").write_text("legacy")
    pickup = skills / "pickup"
    make(pickup, real)
    (skills / "pickup.coordinator-managed").write_bytes(MARKER_BYTES)
    handoff = skills / "handoff"
    sentinel = skills / "unrelated"
    sentinel.mkdir()
    (sentinel / "SKILL.md").write_text("mine")
    before_sentinel = snapshot(sentinel)
    manifest = rm.capture([pickup, handoff], tmp_path / "rules.md", BLOCKS, ops=ops)
    entry = manifest["entries"][0]
    assert entry["kind"] == "junction"
    assert entry["target"] == ops.readlink(pickup)
    assert manifest["entries"][1]["kind"] == "absent"
    assert entry["marker"]["kind"] == "file"
    assert manifest["entries"][1]["marker"]["kind"] == "absent"

    ops.remove_link(pickup)
    scribble(pickup)
    (skills / "pickup.coordinator-managed").write_bytes(b"changed")
    handoff.mkdir()
    (handoff / "SKILL.md").write_text("new")
    (skills / "handoff.coordinator-managed").write_bytes(MARKER_BYTES)

    rm.restore(manifest, ops=ops)

    assert ops.is_junction(pickup)
    assert ops.readlink(pickup) == entry["target"]
    assert (real / "SKILL.md").read_text() == "legacy"
    assert (skills / "pickup.coordinator-managed").read_bytes() == MARKER_BYTES
    assert not os.path.lexists(handoff)
    assert not os.path.lexists(skills / "handoff.coordinator-managed")
    assert snapshot(sentinel) == before_sentinel
    assert not os.path.lexists(skills / "unrelated.coordinator-managed")


def test_junction_roundtrip_seam(tmp_path):
    ops = FakeLinkOps()
    junction_roundtrip(tmp_path, ops, ops.make_junction)
    assert any(c[0] == "junction" for c in ops.calls)


@ntfs
def test_junction_roundtrip_ntfs(tmp_path):
    ops = rm.default_link_ops()
    junction_roundtrip(tmp_path, ops, ops.make_junction)


def test_symlink_roundtrip_seam(tmp_path):
    ops = FakeLinkOps()
    skills = tmp_path / "skills"
    skills.mkdir()
    link = skills / "sizing"
    ops.make_symlink(link, "../elsewhere/sizing")
    manifest = rm.capture([link], tmp_path / "rules.md", BLOCKS, ops=ops)
    assert manifest["entries"][0]["kind"] == "symlink"
    assert manifest["entries"][0]["target"] == "../elsewhere/sizing"
    ops.remove_link(link)
    scribble(link)
    rm.restore(manifest, ops=ops)
    assert ops.is_symlink(link)
    assert ops.readlink(link) == "../elsewhere/sizing"


@posix
def test_symlink_roundtrip_posix(tmp_path):
    ops = rm.default_link_ops()
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "sizing"
    os.symlink("real", link)
    manifest = rm.capture([link], tmp_path / "rules.md", BLOCKS)
    assert manifest["entries"][0]["kind"] == "symlink"
    os.unlink(link)
    scribble(link)
    rm.restore(manifest)
    assert os.path.islink(link)
    assert os.readlink(link) == "real"
    assert ops.is_symlink(link)


def test_tree_roundtrip_seam(tmp_path):
    ops = FakeLinkOps()
    tree = tmp_path / "skills" / "pickup"
    (tree / "sub").mkdir(parents=True)
    (tree / "empty").mkdir()
    (tree / "SKILL.md").write_bytes(b"line1\r\nline2\x00\xff")
    (tree / "sub" / "a.txt").write_bytes(b"A")
    before = snapshot(tree)
    manifest = rm.capture([tree], tmp_path / "rules.md", BLOCKS, ops=ops)
    entry = manifest["entries"][0]
    assert entry["kind"] == "tree"
    assert set(entry["files"]) == {"SKILL.md", "sub/a.txt"}
    json.dumps(manifest)
    (tree / "SKILL.md").write_bytes(b"changed")
    (tree / "extra").write_bytes(b"x")
    os.unlink(tree / "sub" / "a.txt")
    rm.restore(manifest, ops=ops)
    assert snapshot(tree) == before


def test_file_and_absent_roundtrip_seam(tmp_path):
    ops = FakeLinkOps()
    present = tmp_path / "present"
    present.write_bytes(b"\x00bytes\r\n")
    absent = tmp_path / "absent"
    manifest = rm.capture([present, absent], tmp_path / "rules.md", BLOCKS, ops=ops)
    assert [e["kind"] for e in manifest["entries"]] == ["file", "absent"]
    present.write_bytes(b"other")
    absent.mkdir()
    (absent / "f").write_bytes(b"1")
    rm.restore(manifest, ops=ops)
    assert present.read_bytes() == b"\x00bytes\r\n"
    assert not os.path.lexists(absent)


def test_marker_absent_and_created_marker_removed_seam(tmp_path):
    ops = FakeLinkOps()
    name = tmp_path / "handoff"
    marker = tmp_path / "handoff.coordinator-managed"
    manifest = rm.capture([name], tmp_path / "rules.md", BLOCKS, ops=ops)
    assert manifest["entries"][0]["marker"] == {"path": str(marker), "kind": "absent"}
    marker.write_bytes(MARKER_BYTES)
    rm.restore(manifest, ops=ops)
    assert not os.path.lexists(marker)


def test_marker_without_entry_rolled_back_seam(tmp_path):
    ops = FakeLinkOps()
    name = tmp_path / "sizing"
    marker = tmp_path / "sizing.coordinator-managed"
    manifest = rm.capture([name], tmp_path / "rules.md", BLOCKS, ops=ops)
    marker.write_bytes(MARKER_BYTES)
    rm.restore(manifest, ops=ops)
    assert not os.path.lexists(name)
    assert not os.path.lexists(marker)


def test_stale_managed_entry_and_marker_restored_seam(tmp_path):
    ops = FakeLinkOps()
    stale = tmp_path / "stale"
    stale.mkdir()
    (stale / "SKILL.md").write_bytes(b"old")
    marker = tmp_path / "stale.coordinator-managed"
    marker.write_bytes(MARKER_BYTES)
    manifest = rm.capture([stale], tmp_path / "rules.md", BLOCKS, ops=ops)
    import shutil
    shutil.rmtree(stale)
    marker.unlink()
    rm.restore(manifest, ops=ops)
    assert (stale / "SKILL.md").read_bytes() == b"old"
    assert marker.read_bytes() == MARKER_BYTES


def test_unrecorded_sibling_untouched_seam(tmp_path):
    ops = FakeLinkOps()
    mine = tmp_path / "mine"
    mine.write_bytes(b"1")
    sibling = tmp_path / "sibling"
    sibling.write_bytes(b"keep")
    sibling_marker = tmp_path / "sibling.coordinator-managed"
    sibling_marker.write_bytes(b"not captured")
    manifest = rm.capture([mine], tmp_path / "rules.md", BLOCKS, ops=ops)
    mine.write_bytes(b"2")
    sibling.write_bytes(b"keep2")
    rm.restore(manifest, ops=ops)
    assert mine.read_bytes() == b"1"
    assert sibling.read_bytes() == b"keep2"
    assert sibling_marker.read_bytes() == b"not captured"


def rules_text(operator, note="<!-- unimatrix-install: existing rules file -->"):
    return (
        f"{operator}\n"
        f"\n{BEGIN_A}\ndoctrine v1\n{END_A}\n{note}\n"
        f"\n{BEGIN_B}\npeer v1\n{END_B}\n{note}\n"
    ).encode()


def test_doctrine_roundtrip_byte_for_byte_seam(tmp_path):
    rules = tmp_path / "rules.md"
    original = rules_text("operator rules")
    rules.write_bytes(original)
    manifest = rm.capture([], rules, BLOCKS)
    spans = manifest["doctrine"]["block_spans"]
    assert spans[BEGIN_A] is not None and spans[BEGIN_B] is not None
    rules.write_bytes(original.replace(b"doctrine v1", b"doctrine v2 longer").replace(b"peer v1", b"p2"))
    rm.restore(manifest)
    assert rules.read_bytes() == original


def test_doctrine_restore_refuses_edit_outside_blocks_seam(tmp_path):
    rules = tmp_path / "rules.md"
    rules.write_bytes(rules_text("operator rules"))
    manifest = rm.capture([], rules, BLOCKS)
    edited = rules_text("operator rules").replace(b"operator rules", b"operator rules\nMY NEW RULE")
    rules.write_bytes(edited)
    with pytest.raises(rm.RestoreFailed) as err:
        rm.restore(manifest)
    assert str(rules) in err.value.paths
    assert rules.read_bytes() == edited


def test_doctrine_created_by_apply_removed_when_absent_at_capture_seam(tmp_path):
    rules = tmp_path / "rules.md"
    manifest = rm.capture([], rules, BLOCKS)
    assert manifest["doctrine"]["kind"] == "absent"
    created = ("\n" + BEGIN_A + "\nd\n" + END_A + "\n<!-- unimatrix-install: created rules file -->\n").encode()
    rules.write_bytes(created)
    rm.restore(manifest)
    assert not rules.exists()


def test_doctrine_absent_at_capture_refuses_operator_content_seam(tmp_path):
    rules = tmp_path / "rules.md"
    manifest = rm.capture([], rules, BLOCKS)
    rules.write_bytes(b"operator wrote this\n")
    with pytest.raises(rm.RestoreFailed):
        rm.restore(manifest)
    assert rules.read_bytes() == b"operator wrote this\n"


def test_block_added_by_apply_to_operator_file_restores_exact_seam(tmp_path):
    rules = tmp_path / "rules.md"
    original = b"operator only\n"
    rules.write_bytes(original)
    manifest = rm.capture([], rules, BLOCKS)
    assert manifest["doctrine"]["block_spans"] == {BEGIN_A: None, BEGIN_B: None}
    rules.write_bytes(original + (
        f"\n{BEGIN_A}\nd\n{END_A}\n<!-- unimatrix-install: existing rules file -->\n").encode())
    rm.restore(manifest)
    assert rules.read_bytes() == original


def test_restore_attempts_every_entry_and_names_failures_seam(tmp_path):
    ops = FakeLinkOps()
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.write_bytes(b"A")
    b.write_bytes(b"B")
    manifest = rm.capture([a, b], tmp_path / "rules.md", BLOCKS, ops=ops)
    a.write_bytes(b"A2")
    b.write_bytes(b"B2")
    manifest["entries"][0]["kind"] = "bogus"
    with pytest.raises(rm.RestoreFailed) as err:
        rm.restore(manifest, ops=ops)
    assert err.value.paths == [str(a)]
    assert b.read_bytes() == b"B"


def test_capture_refuses_nested_link_inside_tree_seam(tmp_path):
    ops = FakeLinkOps()
    tree = tmp_path / "tree"
    tree.mkdir()
    ops.make_junction(tree / "inner", str(tmp_path))
    with pytest.raises(rm.CaptureError):
        rm.capture([tree], tmp_path / "rules.md", BLOCKS, ops=ops)


def test_manifest_write_load_roundtrip_seam(tmp_path):
    ops = FakeLinkOps()
    f = tmp_path / "f"
    f.write_bytes(b"x")
    manifest = rm.capture([f], tmp_path / "rules.md", BLOCKS, ops=ops)
    root = tmp_path / "home" / "unimatrix" / "reproject-manifests"
    path = rm.write_manifest(manifest, root)
    again = rm.write_manifest(manifest, root)
    assert path.parent == root and path.suffix == ".json"
    assert path.name.endswith(f"-{os.getpid()}.json")
    assert again != path
    assert rm.load_manifest(path) == manifest
    assert [p.name for p in root.iterdir() if p.name.startswith(".")] == []


def test_load_manifest_rejects_foreign_file_seam(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    with pytest.raises(ValueError):
        rm.load_manifest(bad)
    with pytest.raises(ValueError):
        rm.load_manifest(tmp_path / "missing.json")


HOLDER = (
    "import sys\n"
    "sys.path.insert(0, sys.argv[2])\n"
    "from _unimatrix import transport\n"
    "fh = open(sys.argv[1], 'r+b')\n"
    "assert transport.lock_file(fh, windows=sys.platform == 'win32')\n"
    "print('ready', flush=True)\n"
    "sys.stdin.readline()\n"
)


@pytest.fixture
def held_lock():
    """Hold the lock at a path from a second process until the test ends."""
    import subprocess
    procs = []

    def hold(path):
        proc = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(path), str(BIN)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        procs.append(proc)
        assert proc.stdout.readline().strip() == "ready"
        return proc

    yield hold
    for proc in procs:
        proc.stdin.write("\n")
        proc.stdin.flush()
        proc.wait(timeout=10)


def test_lock_absent_created_by_apply_removed_by_undo_seam(tmp_path):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    assert manifest["lock"] == {"path": str(lock), "kind": "absent", "identity": None}
    assert rm.lock_check_line(lock).endswith("would create")
    lock.write_bytes(b"")
    rm.stamp_lock_identity(manifest)
    assert manifest["lock"]["identity"] is not None
    assert rm.lock_check_line(lock).endswith("present, unchanged")
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert not os.path.lexists(lock)
    assert residuals == []


def test_lock_existing_empty_keeps_name_and_bytes_seam(tmp_path):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    lock.write_bytes(b"")
    before = os.stat(lock)
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    assert manifest["lock"]["kind"] == "file" and manifest["lock"]["bytes"] == ""
    assert rm.lock_check_line(lock).endswith("present, unchanged")
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert lock.read_bytes() == b""
    assert os.stat(lock).st_ino == before.st_ino
    assert residuals == []


def test_lock_existing_with_bytes_changed_is_preserved_with_residual_seam(tmp_path):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    lock.write_bytes(b"pid 1\n")
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"other")
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert lock.read_bytes() == b"other"
    assert len(residuals) == 1 and "lock changed" in residuals[0] and "left in place" in residuals[0]


def test_lock_replaced_with_different_identity_left_byte_identical_seam(tmp_path):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    lock.write_bytes(b"")
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.unlink()
    other = tmp_path / "other"
    other.write_bytes(b"replacement")
    os.replace(other, lock)
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert lock.read_bytes() == b"replacement"
    assert len(residuals) == 1 and "lock replaced" in residuals[0] and "left in place" in residuals[0]


def test_lock_replaced_identity_wins_over_held_seam(tmp_path, held_lock):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    lock.write_bytes(b"")
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    manifest["lock"]["identity"] = [1, 20]
    lock.write_bytes(b"replacement")
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert lock.read_bytes() == b"replacement"
    assert len(residuals) == 1 and "lock replaced" in residuals[0]


def test_lock_held_during_undo_left_untouched_with_residual_seam(tmp_path, held_lock):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"")
    rm.stamp_lock_identity(manifest)
    held_lock(lock)
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert lock.exists() and lock.read_bytes() == b""
    assert len(residuals) == 1
    assert "lock busy" in residuals[0] and "lock held by" in residuals[0] and "left in place" in residuals[0]


def test_lock_existing_held_and_changed_never_modified_seam(tmp_path, held_lock):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    lock.write_bytes(b"orig")
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"live")
    held_lock(lock)
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert lock.read_bytes() == b"live"
    assert "lock busy" in residuals[0]


def test_lock_replaced_at_same_path_is_identity_mismatch_seam(tmp_path):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"")
    rm.stamp_lock_identity(manifest)
    keep = tmp_path / "keep"
    keep.write_bytes(b"")
    lock.unlink()
    lock.write_bytes(b"")
    manifest["lock"]["identity"] = [manifest["lock"]["identity"][0], manifest["lock"]["identity"][1] + 7919]
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert lock.exists()
    assert len(residuals) == 1 and "lock replaced" in residuals[0]


def test_lock_unstamped_identity_is_left_in_place_seam(tmp_path):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"")
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert lock.exists()
    assert "lock replaced" in residuals[0]


def test_lock_non_empty_left_with_residual_seam(tmp_path):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"")
    rm.stamp_lock_identity(manifest)
    lock.write_bytes(b"data")
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert lock.read_bytes() == b"data"
    assert "lock not empty" in residuals[0]


def test_lock_delete_happens_while_lock_still_held_seam(tmp_path, monkeypatch):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"")
    rm.stamp_lock_identity(manifest)
    seen = {}
    real = rm._delete_while_held

    def spy(path):
        with open(path, "r+b") as probe:
            seen["contended"] = not rm._transport().lock_file(probe, windows=sys.platform == "win32")
        real(path)

    monkeypatch.setattr(rm, "_delete_while_held", spy)
    rm.restore(manifest)
    assert seen == {"contended": True}
    assert not os.path.lexists(lock)


def test_lock_delete_arm_failure_leaves_lock_with_residual_seam(tmp_path, monkeypatch):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"")
    rm.stamp_lock_identity(manifest)

    def refuse(path):
        raise PermissionError("denied")

    monkeypatch.setattr(rm, "_delete_while_held", refuse)
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert lock.exists()
    assert len(residuals) == 1 and "lock delete refused" in residuals[0] and "left in place" in residuals[0]


class FakeWinLockOps(rm._WinLockOps):
    """Windows lock seam over a POSIX file: records mark-delete and can refuse the open or the disposition."""

    def __init__(self, events, open_error=None, mark_error=None):
        self.events, self.open_error, self.mark_error = events, open_error, mark_error

    def open(self, path):
        if self.open_error:
            raise self.open_error
        handle = rm._open_lock(path)
        events = self.events
        real_close = handle.close

        def close():
            events.append("close")
            real_close()

        handle.close = close
        return handle

    def is_busy(self, exc):
        return getattr(exc, "fake_winerror", None) in (5, 32)

    def mark_delete(self, handle):
        self.events.append("mark-delete")
        if self.mark_error:
            raise self.mark_error


def _win_seam_manifest(tmp_path):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"")
    rm.stamp_lock_identity(manifest)
    return lock, manifest


def test_windows_removal_marks_delete_before_unlock_and_close_never_unlinks_seam(tmp_path, monkeypatch):
    lock, manifest = _win_seam_manifest(tmp_path)
    events = []
    real = rm._transport()

    class Spy:
        def lock_file(self, file, windows=None):
            events.append("lock")
            return real.lock_file(file, windows=False)

        def unlock_file(self, file, windows=None):
            events.append("unlock")
            real.unlock_file(file, windows=False)

    monkeypatch.setattr(rm, "_transport", lambda: Spy())
    monkeypatch.setattr(os, "unlink", lambda *a, **k: events.append("unlink"))
    residuals = []
    rm._restore_lock(manifest["lock"], residuals, win_ops=FakeWinLockOps(events))
    assert residuals == []
    assert events == ["lock", "mark-delete", "unlock", "close"]
    assert lock.exists()


def test_windows_failed_delete_disposition_leaves_lock_with_residual_seam(tmp_path):
    lock, manifest = _win_seam_manifest(tmp_path)
    events = []
    residuals = []
    rm._restore_lock(manifest["lock"], residuals,
                     win_ops=FakeWinLockOps(events, mark_error=PermissionError("denied")))
    assert lock.exists() and lock.read_bytes() == b""
    assert residuals == [f"{lock}: lock delete refused, left in place"]
    assert events == ["mark-delete", "close"]


def test_windows_open_sharing_violation_is_lock_busy_residual_seam(tmp_path):
    lock, manifest = _win_seam_manifest(tmp_path)
    error = PermissionError(13, "sharing violation")
    error.fake_winerror = 32
    residuals = []
    rm._restore_lock(manifest["lock"], residuals, win_ops=FakeWinLockOps([], open_error=error))
    assert lock.exists()
    assert len(residuals) == 1 and "lock busy" in residuals[0] and "left in place" in residuals[0]


def test_windows_open_file_not_found_means_nothing_to_remove_seam(tmp_path):
    lock, manifest = _win_seam_manifest(tmp_path)
    residuals = []
    rm._restore_lock(manifest["lock"], residuals, win_ops=FakeWinLockOps([], open_error=FileNotFoundError("gone")))
    assert residuals == []


def test_windows_other_open_error_propagates_seam(tmp_path):
    lock, manifest = _win_seam_manifest(tmp_path)
    with pytest.raises(OSError):
        rm._restore_lock(manifest["lock"], [], win_ops=FakeWinLockOps([], open_error=OSError(5, "other")))


@ntfs
def test_lock_removed_through_delete_on_close_handle_ntfs(tmp_path):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"")
    rm.stamp_lock_identity(manifest)
    residuals = []
    rm.restore(manifest, residuals=residuals)
    assert not os.path.lexists(lock)
    assert residuals == []


def test_lock_manifest_roundtrip_through_json_seam(tmp_path):
    lock = tmp_path / ".skills.unimatrix-skill.lock"
    manifest = rm.capture([], tmp_path / "rules.md", BLOCKS, lock=lock)
    lock.write_bytes(b"")
    rm.stamp_lock_identity(manifest)
    path = rm.write_manifest(manifest, tmp_path / "m")
    rm.restore(rm.load_manifest(path))
    assert not os.path.lexists(lock)


def test_validate_undo_scope_accepts_own_manifest_and_refuses_foreign_paths_seam(tmp_path):
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "a").mkdir()
    lock = skills.with_name(f".{skills.name}.unimatrix-skill.lock")
    manifest = rm.capture([skills / "a"], tmp_path / "AGENTS.md", BLOCKS, lock=lock)
    rm.validate_undo_scope(manifest)
    for mutate in (
        lambda m: m["entries"].append({"path": str(tmp_path / "elsewhere" / "x"), "kind": "absent"}),
        lambda m: m["entries"][0]["marker"].update(path=str(tmp_path / "victim")),
        lambda m: m["doctrine"].update(path=str(tmp_path / "id_rsa")),
        lambda m: m["lock"].update(path=str(tmp_path / "victim.lock")),
        lambda m: m["doctrine"].update(path=str(tmp_path / "notes.md")),
    ):
        import copy
        bad = copy.deepcopy(manifest)
        mutate(bad)
        with pytest.raises(ValueError):
            rm.validate_undo_scope(bad)


def test_validate_undo_scope_refuses_entries_outside_a_skills_dir_seam(tmp_path):
    other = tmp_path / "documents"
    other.mkdir()
    (other / "a").mkdir()
    manifest = rm.capture([other / "a"], tmp_path / "AGENTS.md", BLOCKS)
    with pytest.raises(ValueError):
        rm.validate_undo_scope(manifest)


def _skills(tmp_path, names):
    root = tmp_path / "skills"
    for n in names:
        (root / n).mkdir(parents=True)
        (root / n / "SKILL.md").write_text(f"# {n}\n")
    return root


def _dirs(root, names):
    return [root / n for n in names]


def test_source_listed_but_missing_tree_refuses_seam(tmp_path):
    root = _skills(tmp_path, ["a", "b", "c"])
    with pytest.raises(rm.SourceIncomplete, match="reproject-source-incomplete.*handoff"):
        rm.bind_source_inventory(root, ["a", "b", "c", "handoff"], _dirs(root, ["a", "b", "c"]))


def test_source_listed_with_skill_md_missing_refuses_seam(tmp_path):
    root = _skills(tmp_path, ["a", "b"])
    (root / "handoff").mkdir()
    with pytest.raises(rm.SourceIncomplete, match="reproject-source-incomplete.*handoff"):
        rm.bind_source_inventory(root, ["a", "b", "handoff"], _dirs(root, ["a", "b"]))


def test_source_removed_from_list_is_not_refused_seam(tmp_path):
    root = _skills(tmp_path, ["a", "b"])
    bound = rm.bind_source_inventory(root, ["a"], _dirs(root, ["a"]))
    assert bound["names"] == ["a"]


def test_source_complete_binds_with_parity_seam(tmp_path):
    root = _skills(tmp_path, ["a", "b"])
    bound = rm.bind_source_inventory(root, ["a", "b"], _dirs(root, ["a", "b"]), destinations=["b", "a"])
    assert bound["names"] == ["a", "b"] and set(bound["trees"]) == {"a", "b"}
    with pytest.raises(rm.SourceIncomplete, match="destinations"):
        rm.bind_source_inventory(root, ["a", "b"], _dirs(root, ["a", "b"]), destinations=["a"])


def test_inventory_unchanged_verifies_seam(tmp_path):
    root = _skills(tmp_path, ["a", "b"])
    bound = rm.bind_source_inventory(root, ["a", "b"], _dirs(root, ["a", "b"]))
    rm.verify_source_inventory(bound, root, ["a", "b"], _dirs(root, ["a", "b"]))


def test_inventory_source_list_changed_is_stale_seam(tmp_path):
    root = _skills(tmp_path, ["a", "b", "c"])
    bound = rm.bind_source_inventory(root, ["a", "b"], _dirs(root, ["a", "b"]))
    with pytest.raises(rm.InventoryStale, match="reproject-inventory-stale.*list changed"):
        rm.verify_source_inventory(bound, root, ["a", "c"], _dirs(root, ["a", "c"]))


def test_inventory_tree_byte_change_is_stale_seam(tmp_path):
    root = _skills(tmp_path, ["a", "b"])
    bound = rm.bind_source_inventory(root, ["a", "b"], _dirs(root, ["a", "b"]))
    (root / "b" / "SKILL.md").write_text("# changed\n")
    with pytest.raises(rm.InventoryStale, match="reproject-inventory-stale.*bytes.*b"):
        rm.verify_source_inventory(bound, root, ["a", "b"], _dirs(root, ["a", "b"]))


def test_capture_lock_refuses_symlinked_lock_and_accepts_regular(tmp_path):
    real = tmp_path / "real.lock"
    real.write_text("x")
    link = tmp_path / "link.lock"
    os.symlink(real, link)
    with pytest.raises(rm.CaptureError):
        rm._capture_lock(link)
    assert rm._capture_lock(real)["kind"] == "file"


@posix
def test_holder_pid_reads_in_process_and_never_spawns_lsof(tmp_path, monkeypatch):
    from coordinator_core import proc_read

    lock = tmp_path / "x.lock"
    lock.write_text("not-a-pid")
    spawned: list = []
    monkeypatch.setattr(proc_read, "holders", lambda path, deadline_s: [os.getpid(), 4242])
    monkeypatch.setattr(proc_read, "spawn_abandoned", lambda argv, timeout: spawned.append(argv))
    assert rm._holder_pid(lock) == "4242"
    monkeypatch.setattr(proc_read, "holders", lambda path, deadline_s: [])
    assert rm._holder_pid(lock) == "unknown"
    assert spawned == []


@posix
def test_holder_pid_falls_back_to_abandoned_lsof_and_degrades_to_unknown(tmp_path, monkeypatch):
    from coordinator_core import proc_read

    lock = tmp_path / "x.lock"
    lock.write_text("not-a-pid")

    def unavailable(path, deadline_s):
        raise proc_read.ProcReadUnavailable("timed out")

    monkeypatch.setattr(proc_read, "holders", unavailable)
    monkeypatch.setattr(rm.shutil, "which", lambda name: "/usr/sbin/lsof")
    calls = []

    def fake_spawn(argv, timeout):
        calls.append((list(argv), timeout))
        return "777\n"

    monkeypatch.setattr(proc_read, "spawn_abandoned", fake_spawn)
    assert rm._holder_pid(lock) == "777"
    assert calls == [(["lsof", "-t", "--", str(lock)], 3)]
    monkeypatch.setattr(proc_read, "spawn_abandoned", lambda argv, timeout: None)
    assert rm._holder_pid(lock) == "unknown (lsof unavailable)"
    monkeypatch.setattr(proc_read, "spawn_abandoned", lambda argv, timeout: "")
    assert rm._holder_pid(lock) == "unknown"
    monkeypatch.setattr(rm.shutil, "which", lambda name: None)
    assert rm._holder_pid(lock) == "unknown (lsof unavailable)"


@posix
def test_holder_pid_returns_unknown_within_budget_when_psutil_absent_and_lsof_never_exits(tmp_path, monkeypatch):
    import signal
    import time

    from coordinator_core import proc_read

    pidfile = tmp_path / "lsof.pids"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "lsof"
    fake.write_text(f'#!/bin/sh\necho $$ >> "{pidfile}"\nsleep 600 &\nexec sleep 600\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(proc_read, "psutil", None)
    lock = tmp_path / "x.lock"
    lock.write_text("not-a-pid")
    try:
        t0 = time.monotonic()
        assert rm._holder_pid(lock) == "unknown (lsof unavailable)"
        assert time.monotonic() - t0 < 3.5
        assert pidfile.exists()
    finally:
        if pidfile.exists():
            for line in pidfile.read_text().split():
                try:
                    os.killpg(int(line), signal.SIGKILL)
                except (OSError, ValueError):
                    pass
