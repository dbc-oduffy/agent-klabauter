"""box.root_inventory: rows, in-use marks, unchecked citations, fail-closed partials, cursor resume and read-only behaviour."""
import json
import ntpath
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core import owner_mark, run_scratch
from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import box_root_inventory as bri

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def box(tmp_path, monkeypatch):
    values = {f"paths.{n}_root": str(tmp_path / n) for n in ("scratch", "build", "durable")}
    for name in ("scratch", "build", "durable"):
        (tmp_path / name).mkdir()
    repos = {"repos.repo_a": str(tmp_path / "repo-a"), "distill.refused_words": []}
    monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV, raising=False)
    monkeypatch.delenv(run_scratch.BUILD_PIN_ENV, raising=False)
    monkeypatch.setattr(run_scratch, "configured", values.get)
    monkeypatch.setattr(bri, "_registry", lambda: dict(repos))

    class Box:
        scratch, build, durable = (tmp_path / n for n in ("scratch", "build", "durable"))

    Box.values, Box.repos, Box.tmp = values, repos, tmp_path
    return Box


def _file(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _chain(**kw):
    replies = [bri.inventory(**kw)]
    while not replies[-1]["complete"]:
        assert len(replies) < 2000
        replies.append(bri.inventory(cursor=replies[-1]["cursor"], **kw))
    return replies


def _by_name(reply):
    return {Path(r["path"]).name: r for r in reply["rows"]}


def test_default_call_lists_every_entry_with_every_field(box):
    _file(box.scratch / "small" / "a.bin", b"x" * 10)
    _file(box.build / "big" / "deep" / "b.bin", b"x" * 500)
    _file(box.durable / "loose.txt", b"x" * 3)

    reply = bri.root_inventory({})

    rows = _by_name(reply)
    assert set(rows) == {"small", "big", "loose.txt"}
    assert reply["complete"] is True and reply["cursor"] is None
    assert rows["big"]["size_bytes"] == 500 and rows["big"]["size_partial"] is False
    for row in [*reply["rows"], *reply["owner_not_found"]]:
        assert row["cited"] is True and row["citations_partial"] is True
        assert row["citations_checked"] is False and row["cited_count"] is None and row["cited_by"] == []
    assert rows["small"]["owner_status"] == "unowned" and rows["small"]["in_use"] is False
    assert rows["loose.txt"]["kind"] == "file" and rows["loose.txt"]["size_bytes"] == 3
    assert [Path(r["path"]).name for r in reply["owner_not_found"]] == ["big", "small", "loose.txt"]
    assert reply["note"] == bri.NOTE and reply["process_ms"] <= 500
    assert reply["note"].startswith("Citations were not checked. This is not a delete list.")
    assert set(rows["small"]) >= {"root", "age_s", "owner", "owner_live", "repo_name", "cited_by"}


@pytest.mark.parametrize("mark", [
    "IN-USE-DO-NOT-DELETE.md", "in-use.txt", "Do-Not-Delete", "sub/IN-USE", "a/b/do-not-delete.md",
    "a/b/c/d/IN-USE",
])
def test_in_use_mark_at_any_depth(box, mark):
    _file(box.build / "held" / mark, b"Player Preview uses this\nmore\n")

    reply = _chain()[-1]
    row = _by_name(reply)["held"]

    assert row["in_use"] is True and row["owner_status"] == "in_use" and row["cited"] is True
    assert row["in_use_reason"] == "Player Preview uses this"
    assert Path(row["in_use_path"]) == box.build / "held" / Path(mark)
    assert row["cited_by"] == [{"repo": None, "record": row["in_use_path"]}]
    assert row["citations_checked"] is False and row["cited_count"] is None
    assert reply["owner_not_found"] == []


def test_two_level_mark_is_found_before_any_size_work(box, monkeypatch):
    _file(box.build / "held" / "hair" / "stage" / "IN-USE", b"why")
    monkeypatch.setattr(bri, "_measure", lambda *a: None)

    reply = bri.inventory()

    assert _by_name(reply)["held"]["in_use"] is True
    assert reply["owner_not_found"] == []


def test_empty_mark_still_counts(box):
    _file(box.build / "held" / "IN-USE", b"")
    row = _by_name(bri.inventory())["held"]
    assert row["in_use"] is True and row["in_use_reason"] == ""


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs file modes")
def test_unreadable_mark_and_unreadable_folder(box):
    mark = _file(box.build / "held" / "IN-USE", b"secret")
    closed = _file(box.build / "closed" / "inner" / "f").parent
    mark.chmod(0)
    closed.chmod(0)
    try:
        rows = _by_name(bri.inventory())
    finally:
        mark.chmod(0o644)
        closed.chmod(0o755)

    assert rows["held"]["in_use"] is True and rows["held"]["in_use_reason"] == "unreadable"
    assert rows["closed"]["in_use"] is None and rows["closed"]["size_partial"] is True
    assert rows["closed"]["owner_status"] == "unknown"


def test_owner_states_and_unknown_shape(box):
    standing = box.scratch / "standing"
    run_scratch.ensure_root_entry(standing, "test")
    gone = _file(box.scratch / "gone" / "f").parent
    owner_mark.write_mark(gone, "pid", 2**22 + 12345)
    _file(box.scratch / "odd" / owner_mark.MARK_FILE, b'{"owner_kind": "martian"}')

    reply = bri.inventory()
    rows = _by_name(reply)

    assert rows["standing"]["owner_status"] == "owned" and rows["standing"]["owner_live"] is True
    assert rows["gone"]["owner_status"] == "dead" and rows["gone"]["owner_live"] is False
    assert rows["odd"]["owner_status"] == "unknown" and rows["odd"]["owner"] is None
    assert [Path(r["path"]).name for r in reply["owner_not_found"]] == ["gone"]


def test_unset_missing_and_shared_roots(box):
    del box.values["paths.durable_root"]
    box.values["paths.build_root"] = box.values["paths.scratch_root"]
    _file(box.scratch / "one" / "f")

    reply = bri.inventory()

    states = {tuple(r["keys"]): r["state"] for r in reply["roots"]}
    assert states[("paths.scratch_root", "paths.build_root")] == "ok"
    assert states[("paths.durable_root",)] == "unset"
    assert [r["root"] for r in reply["rows"]] == ["paths.scratch_root,paths.build_root"]
    box.values["paths.scratch_root"] = str(box.tmp / "nowhere")
    assert bri.inventory()["roots"][0]["state"] == "missing"


class _StatFails:
    def __init__(self, entry):
        self.name, self.path = entry.name, entry.path

    def stat(self, **kw):
        raise PermissionError(self.path)


def test_entry_whose_stat_fails_is_still_listed(box, monkeypatch):
    _file(box.scratch / "locked" / "f")
    _file(box.scratch / "open" / "f")
    scan = bri._scan
    monkeypatch.setattr(bri, "_scan", lambda d: [_StatFails(e) if e.name == "locked" else e for e in scan(d)])

    reply = bri.inventory()
    rows = _by_name(reply)

    locked = rows["locked"]
    assert locked["size_partial"] is True and locked["in_use"] is None and locked["age_s"] is None
    assert locked["owner_status"] == "unknown"
    assert rows["open"]["size_partial"] is False and rows["open"]["in_use"] is False
    assert [Path(r["path"]).name for r in reply["owner_not_found"]] == ["open"]
    assert reply["in_use_unchecked"] == 1 and reply["complete"] is True


def test_repo_name_is_the_registered_repo_the_entry_is_named_after(box):
    _file(box.scratch / "repo-a" / "f")
    assert bri.inventory()["rows"][0]["repo_name"] == "repo_a"


def test_a_refused_folder_is_named_and_never_opened(box, monkeypatch):
    box.repos.update({
        "distill.refused_senders": ["Secret-Repo"], "distill.refused_words": ["some-repo:hushed"],
        "distill.refused_repos": ["${repos.gone}", "/elsewhere/third"], "repos.gone": "/elsewhere/fourth",
    })
    refused = ("secret-repo", "old-Hushed-copy", "THIRD", "fourth")
    for name in refused:
        _file(box.scratch / name / "IN-USE")
        _file(box.build / "outer" / "deep" / "er" / name / "f", b"x" * 9)
    _file(box.build / "outer" / "f", b"x" * 5)
    opened = []
    scan, read = bri._scan, owner_mark.read_mark
    monkeypatch.setattr(bri, "_scan", lambda d: opened.append(str(d)) or scan(d))
    monkeypatch.setattr(owner_mark, "read_mark", lambda d: opened.append(str(d)) or read(d))

    replies = _chain(budget_ms=1)
    rows = _by_name(replies[-1])

    assert not [d for d in opened if Path(d).name in refused]
    for name in refused:
        row = rows[name]
        assert row["withheld"] is True and row["size_partial"] is True and row["size_bytes"] == 0
        assert row["in_use"] is None and row["owner_status"] == "unknown"
    outer = rows["outer"]
    assert outer["withheld"] is False and outer["size_bytes"] == 5 and outer["size_partial"] is True
    assert outer["in_use"] is None and outer["owner_status"] == "unknown"
    assert replies[-1]["owner_not_found"] == [] and replies[-1]["size_unfinished"] == 0


def _opens(monkeypatch):
    """Every path the op lists, reads an owner mark from, or opens."""
    opened = []
    scan, read, real_open = bri._scan, owner_mark.read_mark, os.open
    monkeypatch.setattr(bri, "_scan", lambda d: opened.append(str(d)) or scan(d))
    monkeypatch.setattr(owner_mark, "read_mark", lambda d: opened.append(str(d)) or read(d))
    monkeypatch.setattr(os, "open", lambda p, *a, **k: opened.append(str(p)) or real_open(p, *a, **k))
    return opened


def _raise(exc):
    raise exc


@pytest.mark.parametrize("state, registry", [
    ("missing", lambda: {}),
    ("unreadable", lambda: _raise(PermissionError("registry"))),
    ("unreadable", lambda: _raise(ValueError("not toml"))),
    ("unreadable", lambda: {"distill.refused_words": [7]}),
])
def test_without_the_refusal_lists_nothing_is_opened(box, monkeypatch, state, registry):
    _file(box.build / "hushed" / "IN-USE", b"why")
    _file(box.build / "plain" / "f")
    _file(box.build / "IN-USE-file", b"why")
    owner_mark.write_mark(box.build / "plain", "pid", 1)
    monkeypatch.setattr(bri, "_registry", registry)
    opened = _opens(monkeypatch)

    reply = bri.inventory()

    assert reply["refusal_lists"] == state and state in reply["note"] and reply["complete"] is True
    assert set(opened) == {str(box.scratch), str(box.build), str(box.durable)}
    rows = _by_name(reply)
    assert set(rows) == {"hushed", "plain", "IN-USE-file"}
    for row in rows.values():
        assert row["withheld"] is True and row["size_partial"] is True and row["owner"] is None
        assert row["in_use"] is not False and row["in_use_reason"] in (None, "withheld")
    assert reply["owner_not_found"] == []


def _layers(monkeypatch, tmp_path, **files):
    for name, text in files.items():
        (tmp_path / f"{name.replace('_', '.')}.toml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(bri.machine_resolver, "registry_dirs_checked", lambda: [tmp_path])


def test_refusal_lists_are_joined_over_every_layer_and_read_strictly(tmp_path, monkeypatch):
    _layers(
        monkeypatch, tmp_path, registry='"distill.refused_words" = ["one"]\n',
        registry_local='[distill]\nrefused_words = ["two"]\n', distill_local='refused_senders = ["three"]\n',
    )
    assert bri._refusals()[1:] == (("one", "three", "two"), "ok")

    for broken in ("not = = toml", '[distill.refused_words]\nx = "one"\n'):
        _layers(monkeypatch, tmp_path, registry_local=broken)
        assert bri._refusals() == ({}, None, "unreadable")

    _layers(monkeypatch, tmp_path, registry="", registry_local="", distill_local="")
    assert bri._refusals()[1:] == (None, "missing")
    _layers(monkeypatch, tmp_path, registry='"distill.refused_words" = []\n')
    assert bri._refusals()[1:] == ((), "ok")


@pytest.mark.parametrize("linked", [False, True])
def test_a_root_inside_a_refused_folder_is_not_opened(box, monkeypatch, linked):
    box.repos["distill.refused_words"] = ["hushed"]
    root = _file(box.tmp / "Hushed-repo" / "scratch" / "one" / "f").parent.parent
    if linked:
        try:
            os.symlink(root, box.tmp / "alias", target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable")
        root = box.tmp / "alias"
    box.values["paths.scratch_root"] = str(root)
    opened = _opens(monkeypatch)

    reply = bri.inventory()

    assert reply["roots"][0]["state"] == "refused" and reply["rows"] == []
    assert str(root) not in opened


def _forged(box, mark):
    cursor = bri._pack({
        "v": 2, "k": bri._fingerprint(bri._roots(), False), "n": [[1, "held", {"m": mark, "t": 1, "d": 1}]],
    })
    entry = next(e for e in bri._enumerate(bri._roots(), ()) if e["name"] == "held")
    payload = json.loads(bri.zlib.decompress(bri.base64.urlsafe_b64decode(cursor)))
    payload["n"][0][2].update(i=entry["same"], w=entry["changed"])
    return bri._pack(payload)


@pytest.mark.parametrize("mark", ["/etc/IN-USE", "../IN-USE", "a/../../IN-USE", "a//IN-USE", "notes.txt", "", "a/./IN-USE"])
def test_a_forged_cursor_mark_outside_the_entry_is_refused(box, mark):
    _file(box.build / "held" / "f")
    with pytest.raises(CallerFacingValidationError, match="malformed"):
        bri.inventory(cursor=_forged(box, mark))


def test_a_windows_mark_path_is_one_plain_name_per_part():
    for bad in (r"C:\x\IN-USE", r"a\..\IN-USE", "C:/IN-USE", r"\\host\share\IN-USE", "IN-USE:stream"):
        assert bri._is_mark_path(bad, ntpath) is False
    assert bri._is_mark_path("a/b/IN-USE.md", ntpath) is True


def test_a_mark_is_not_read_through_a_link(box):
    secret = _file(box.tmp / "elsewhere" / "IN-USE", b"secret").parent
    _file(box.build / "held" / "f")
    try:
        os.symlink(secret, box.build / "held" / "way", target_is_directory=True)
        os.symlink(secret / "IN-USE", box.build / "held" / "IN-USE-link")
        os.symlink(secret / "IN-USE", box.scratch / "IN-USE-top")
        (box.scratch / "own").mkdir()
        os.symlink(_file(secret / "o.json", b'{"owner_kind":"pid","owner_id":"1"}'), box.scratch / "own" / owner_mark.MARK_FILE)
    except OSError:
        pytest.skip("symlinks unavailable")

    rows = _by_name(bri.inventory())
    forged = _by_name(bri.inventory(cursor=_forged(box, "way/IN-USE")))["held"]

    assert rows["held"]["in_use"] is True and rows["held"]["in_use_reason"] == "unreadable"
    assert rows["IN-USE-top"]["in_use"] is True and rows["IN-USE-top"]["in_use_reason"] == "unreadable"
    assert rows["own"]["owner"] is None and rows["own"]["owner_status"] == "unknown"
    assert forged["in_use_reason"] == "unreadable"


def test_a_checkout_of_a_refused_repo_under_another_name_is_not_walked(box, monkeypatch):
    box.repos["distill.refused_words"] = ["hushed"]
    _file(box.build / "tree" / ".git", b"gitdir: /x/Hushed-repo/.git/worktrees/tree\n")
    _file(box.build / "clone" / ".git" / "config", b'[remote "origin"]\nurl = git@host:me/hushed.git\n')
    _file(box.build / "outer" / "in" / "copy" / ".git", b"gitdir: /x/hushed/.git/worktrees/copy\n")
    _file(box.build / "fine" / ".git", b"gitdir: /x/other/.git/worktrees/fine\n")
    for name in ("tree", "clone", "outer/in/copy", "fine"):
        _file(box.build / name / "src" / "f", b"x" * 100)
    opened = _opens(monkeypatch)

    rows = _by_name(_chain()[-1])

    assert rows["tree"]["withheld"] is True and rows["clone"]["withheld"] is True
    assert rows["outer"]["size_bytes"] == 0 and rows["outer"]["size_partial"] is True
    assert rows["outer"]["in_use"] is None
    assert rows["fine"]["withheld"] is False and rows["fine"]["size_bytes"] > 100
    assert [d for d in opened if d.endswith("src")] == [str(box.build / "fine" / "src")] * 2


def test_another_file_system_is_listed_and_not_walked(box, monkeypatch):
    _file(box.build / "top" / "f")
    _file(box.build / "outer" / "deep" / "f", b"x" * 9)
    mounts = {(box.build / "top").stat().st_ino, (box.build / "outer" / "deep").stat().st_ino}
    monkeypatch.setattr(bri, "_other_device", lambda info, device: info.st_ino in mounts)
    if os.name == "nt":
        pytest.skip("mounts are junctions on Windows")

    reply = _chain()[-1]
    rows = _by_name(reply)

    assert rows["top"]["kind"] == "mount" and rows["top"]["in_use"] is None and rows["top"]["size_partial"] is True
    assert rows["outer"]["size_bytes"] == 0 and rows["outer"]["in_use"] is None
    assert reply["owner_not_found"] == []


def _resume_fixture(box):
    for i in range(6):
        for j in range(4):
            _file(box.build / f"e{i}" / f"d{j}" / "f.bin", b"x" * (i + 1))
    _file(box.build / "e5" / "d3" / "x" / "y" / "IN-USE", b"deep")


def _final(reply):
    return [
        (r["path"], r["size_bytes"], r["size_partial"], r["in_use"], r["cited_by"])
        for r in reply["rows"]
    ]


def test_tiny_budget_chain_matches_an_unbounded_pass(box):
    _resume_fixture(box)
    whole = _chain(budget_ms=400)[-1]

    replies = _chain(budget_ms=1)

    assert _final(replies[-1]) == _final(whole)
    assert all(r["note"] == bri.NOTE for r in replies)


def test_slow_flat_listing_does_not_advance_one_file_per_call(box, monkeypatch):
    for i in range(300):
        _file(box.build / "flat" / f"f{i:03d}")
    scan = bri._scan

    def slow(directory):
        children = scan(directory)
        time.sleep(0.02)
        return children

    monkeypatch.setattr(bri, "_scan", slow)

    replies = _chain(budget_ms=1)

    assert len(replies) <= 5
    assert _by_name(replies[-1])["flat"]["size_bytes"] == 300


def test_entry_appearing_mid_pass_reads_partial(box, monkeypatch):
    _resume_fixture(box)
    monkeypatch.setattr(bri, "_walk_size", lambda *a: None)
    first = bri.inventory(budget_ms=1)
    _file(box.build / "late" / "f")

    row = _by_name(bri.inventory(cursor=first["cursor"]))["late"]

    assert row["size_partial"] is True and row["in_use"] is None


def test_cursor_followed_in_a_fresh_process_each_time(box):
    _resume_fixture(box)
    whole = _chain(budget_ms=400)[-1]
    script = (
        "import json,sys\n"
        "from coordinator_core import run_scratch\n"
        "from coordinator_core.ops import box_root_inventory as b\n"
        "values, repos, cursor = json.load(sys.stdin)\n"
        "run_scratch.configured = values.get\n"
        "b._registry = lambda: repos\n"
        "json.dump(b.inventory(cursor, 1), sys.stdout)\n"
    )
    cursor, calls = None, 0
    while True:
        done = subprocess.run(
            [sys.executable, "-c", script], input=json.dumps([box.values, box.repos, cursor]),
            capture_output=True, text=True, check=True, cwd=REPO_ROOT, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        reply = json.loads(done.stdout)
        calls += 1
        cursor = reply["cursor"]
        if reply["complete"]:
            break
        assert calls < 100
    assert _final(reply) == _final(whole)


def test_tampered_or_stale_cursor_is_refused(box, monkeypatch):
    _resume_fixture(box)
    monkeypatch.setattr(bri, "_walk_size", lambda *a: None)
    cursor = bri.inventory(budget_ms=1)["cursor"]
    for bad in ("nonsense", cursor[:-8], cursor[:40] + ("A" if cursor[40] != "A" else "B") + cursor[41:]):
        with pytest.raises(CallerFacingValidationError, match="start again"):
            bri.inventory(cursor=bad)
    box.repos["repos.other"] = str(box.tmp / "other")
    assert bri.inventory(cursor=cursor)["rows"]
    box.values["paths.scratch_root"] = str(box.tmp / "elsewhere")
    with pytest.raises(CallerFacingValidationError, match="changed"):
        bri.inventory(cursor=cursor)


def test_cursor_over_the_cap_drops_entries_as_partial_and_still_ends(box):
    for i in range(1500):
        _file(box.scratch / f"{i:05d}-{os.urandom(12).hex()}" / "f")

    replies = _chain(budget_ms=20)

    assert all(len(r["cursor"] or "") <= bri.CURSOR_CAP for r in replies)
    assert len(replies) > 1
    last = replies[-1]["rows"]
    assert len(last) == 1500
    unmeasured = [r for r in last if r["size_partial"]]
    assert unmeasured and all(r["in_use"] is None for r in unmeasured)
    assert replies[-1]["size_unfinished"] == len(unmeasured)
    assert not {r["path"] for r in unmeasured} & {r["path"] for r in replies[-1]["owner_not_found"]}


def _finished_then(box, monkeypatch, change):
    """The reply after a page that finished ``held`` and left ``other`` unfinished, with ``change`` in between."""
    _file(box.build / "held" / "f", b"x" * 7)
    _file(box.build / "other" / "f")
    walk = bri._walk_size
    with monkeypatch.context() as patch:
        patch.setattr(bri, "_walk_size", lambda path, *a: walk(path, *a) if path.endswith("held") else None)
        first = bri.inventory()
    assert _by_name(first)["held"]["in_use"] is False and not first["complete"]
    change(box.build / "held")
    return bri.inventory(cursor=first["cursor"])


def test_a_mark_added_after_the_entry_was_finished_is_seen(box, monkeypatch):
    reply = _finished_then(box, monkeypatch, lambda held: _file(held / "IN-USE", b"mine"))
    row = _by_name(reply)["held"]
    assert row["in_use"] is True and row["in_use_reason"] == "mine"
    assert "held" not in {Path(r["path"]).name for r in reply["owner_not_found"]}


def test_a_mark_added_in_the_same_clock_tick_is_seen(box, monkeypatch):
    def add(held):
        before = held.stat()
        _file(held / "IN-USE", b"mine")
        os.utime(held, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert held.stat().st_mtime_ns == before.st_mtime_ns

    assert _by_name(_finished_then(box, monkeypatch, add))["held"]["in_use"] is True


@pytest.mark.parametrize("offset_s, again", [(-3600, False), (3600, False), (0, True)])
def test_only_a_just_changed_folder_is_checked_again(box, monkeypatch, offset_s, again):
    held = _file(box.build / "held" / "f").parent
    when = time.time_ns() + offset_s * 1_000_000_000
    os.utime(held, ns=(when, when))
    entry = next(e for e in bri._enumerate(bri._roots(), ()) if e["name"] == "held")
    record = bri._resumed(entry, {**bri._fresh(entry), "t": 1, "d": 1})
    assert ("t" not in record) is again

    # Once the stamp is old enough the check is repeated one last time, then trusted.
    entry["young"] = False
    record = bri._resumed(entry, {**record, "t": 1})
    assert ("t" not in record) is again
    assert bri._resumed(entry, {**record, "t": 1})["t"] == 1


def test_folders_that_never_stop_changing_do_not_hold_the_pass_open(box, monkeypatch):
    names = [f"busy{i}" for i in range(6)]
    for name in names:
        _file(box.build / name / "f")
    checked = bri._two_level
    monkeypatch.setattr(bri, "_two_level", lambda *a: (time.sleep(0.002), checked(*a))[1])
    reply = bri.inventory(budget_ms=1)
    pages = 1
    while not reply["complete"]:
        assert pages < 200
        for i, name in enumerate(names):
            _file(box.build / name / f"n{pages}")
            when = 1_600_000_000_000_000_000 + (pages * 10 + i) * 1_000_000_000
            os.utime(box.build / name, ns=(when, when))
        reply = bri.inventory(cursor=reply["cursor"], budget_ms=1)
        pages += 1
    # A change nobody had time to check reads unknown, never free.
    unknown = {n for n, row in _by_name(reply).items() if row["in_use"] is None}
    assert unknown and not unknown & {Path(r["path"]).name for r in reply["owner_not_found"]}


def test_a_folder_replaced_under_the_same_name_is_measured_again(box, monkeypatch):
    def replace(held):
        held.rename(box.tmp / "moved-away")
        _file(held / "a" / "b" / "c" / "d" / "IN-USE", b"new owner")

    row = _by_name(_finished_then(box, monkeypatch, replace))["held"]
    assert row["in_use"] is True and row["size_bytes"] == len(b"new owner")


def test_junction_is_recognised_without_isjunction(tmp_path, monkeypatch):
    monkeypatch.delattr(os.path, "isjunction", raising=False)
    assert bri._is_junction(str(tmp_path)) is False
    assert bri._is_junction(str(tmp_path / "absent")) is False

    class Info:
        st_reparse_tag = 0xA0000003

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", lambda path: Info)
        found = bri._is_junction(str(tmp_path))
    assert found is True


def test_process_time_over_a_large_fixture(box):
    for i in range(400):
        for j in range(5):
            _file(box.build / f"e{i}" / f"d{j}" / "f")

    reply = bri.inventory()
    seen = [reply["process_ms"]]
    while not reply["complete"]:
        reply = bri.inventory(cursor=reply["cursor"])
        seen.append(reply["process_ms"])
        assert len(seen) < 500

    assert max(seen) <= 500


def _snapshot(box):
    return sorted(
        (str(p), p.lstat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
        for root in (box.scratch, box.build, box.durable)
        for p in [root, *root.rglob("*")]
    )


def test_roots_are_unchanged_and_links_are_not_followed(box):
    _resume_fixture(box)
    outside = _file(box.tmp / "outside" / "IN-USE").parent
    try:
        os.symlink(outside, box.scratch / "link", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    before = _snapshot(box)

    reply = _chain(budget_ms=1)[-1]
    row = _by_name(reply)["link"]

    assert row["kind"] == "symlink" and row["in_use"] is None and row["owner_status"] == "unknown"
    assert "link" not in {Path(r["path"]).name for r in reply["owner_not_found"]}
    assert _snapshot(box) == before


@pytest.mark.parametrize("params", [{"nope": 1}, {"budget_ms": 0}, {"budget_ms": 401}, {"cursor": 3}])
def test_bad_params_are_refused(params):
    with pytest.raises(CallerFacingValidationError):
        bri.root_inventory(params)


def test_op_is_registered_read_only():
    from coordinator_core.op_scopes import _OP_KEY_SCOPE
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_CLASSIFICATION["box.root_inventory"] is OpClass.COMPUTE_ONLY
    assert _OP_KEY_SCOPE["box.root_inventory"] == "none"
    assert OP_MODULE_MAP["box.root_inventory"] == bri.__name__
