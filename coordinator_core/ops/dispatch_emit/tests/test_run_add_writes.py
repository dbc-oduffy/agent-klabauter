"""Pure tests for run_add_writes: validate, witness, foreign_owned, record, read, add_writes_call."""

import json

import pytest

from coordinator_core.authoring_leaks import run_owner
from coordinator_core.ops.dispatch_emit import run_add_writes as raw
from coordinator_core.session import core as session_core


def test_validate_normalises() -> None:
    out = raw.validate([{"chunk": " C1 ", "path": ".\\a\\b.py", "reason": " reuse "}, {"chunk": "C2", "path": "./c.py", "reason": "x"}])
    assert out == [
        {"chunk": "C1", "path": "a/b.py", "reason": "reuse"},
        {"chunk": "C2", "path": "c.py", "reason": "x"},
    ]


@pytest.mark.parametrize(
    "bad",
    [
        "nope",
        ["a"],
        [{"path": "a.py", "reason": "r"}],
        [{"chunk": " ", "path": "a.py", "reason": "r"}],
        [{"chunk": "C1", "reason": "r"}],
        [{"chunk": "C1", "path": "../a.py", "reason": "r"}],
        [{"chunk": "C1", "path": "/abs/a.py", "reason": "r"}],
        [{"chunk": "C1", "path": "a.py"}],
        [{"chunk": "C1", "path": "a.py", "reason": " "}],
        [{"chunk": "C1", "path": "state/warp/x/run.json", "reason": "r"}],
        [{"chunk": "C1", "path": f"f{i}.py", "reason": "r"} for i in range(raw.MAX_ENTRIES + 1)],
    ],
)
def test_validate_refuses(bad) -> None:
    with pytest.raises(ValueError):
        raw.validate(bad)


def test_validate_names_first_bad_entry() -> None:
    with pytest.raises(ValueError, match=r"add_writes\[1\]"):
        raw.validate([{"chunk": "C1", "path": "a", "reason": "r"}, {"chunk": "C1", "path": "..", "reason": "r"}])


def test_witness_none_when_unresolvable(monkeypatch, tmp_path) -> None:
    def boom(cwd=None):
        raise RuntimeError("no session")

    monkeypatch.setattr(session_core, "resolve_session_id", boom)
    assert raw.witness(tmp_path) is None
    monkeypatch.setattr(session_core, "resolve_session_id", lambda cwd=None: "")
    assert raw.witness(tmp_path) is None


def test_witness_returns_session(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(session_core, "resolve_session_id", lambda cwd=None: "sess-1")
    assert raw.witness(tmp_path) == "sess-1"


def test_foreign_owned_excludes_this_run(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        run_owner, "owning_runs", lambda root, paths, **kw: {"a.py": "run-other", "b.py": "run-self"}
    )
    assert raw.foreign_owned(tmp_path, "run-self", ["a.py", "b.py"]) == {"a.py": "run-other"}


def test_record_read_round_trip(tmp_path) -> None:
    entries = raw.validate([{"chunk": "C1", "path": "a.py", "reason": "r"}, {"chunk": "C2", "path": "b.py", "reason": "r"}])
    sink = raw.record(tmp_path, entries, "sess-1")
    rows = [json.loads(line) for line in sink.read_text(encoding="utf-8").splitlines()]
    assert [(r["chunk"], r["path"], r["reason"], r["witness"]) for r in rows] == [
        ("C1", "a.py", "r", "sess-1"),
        ("C2", "b.py", "r", "sess-1"),
    ]
    assert all(r["at"] for r in rows)
    raw.record(tmp_path, entries[:1], "sess-2")
    assert raw.read([tmp_path, tmp_path / "missing"]) == ["a.py", "b.py"]


def test_read_skips_garbage(tmp_path) -> None:
    (tmp_path / raw.ADD_WRITES_FILE).write_text('not json\n[1]\n{"path": "ok.py"}\n{"path": 3}\n', encoding="utf-8")
    assert raw.read([tmp_path]) == ["ok.py"]


def test_validate_verb_labels_every_message() -> None:
    good = {"chunk": "C1", "path": "a.py", "reason": "r"}
    bad_cases = [
        ("nope", r"widen_row must be a list"),
        ([good, "x"], r"widen_row\[1\] is not an object"),
        ([{"path": "a.py", "reason": "r"}], r"widen_row\[0\]\.chunk is empty"),
        ([{"chunk": "C1", "path": "../a", "reason": "r"}], r"widen_row\[0\]\.path"),
        ([{"chunk": "C1", "path": "state/warp/x/run.json", "reason": "r"}], r"widen_row\[0\]\.path .* is under"),
        ([{"chunk": "C1", "path": "a.py"}], r"widen_row\[0\]\.reason is empty"),
        ([good] * (raw.MAX_ENTRIES + 1), r"widen_row holds"),
    ]
    for bad, pattern in bad_cases:
        with pytest.raises(ValueError, match=pattern) as exc:
            raw.validate(bad, verb="widen_row")
        assert "add_writes" not in str(exc.value)
    assert raw.validate([good], verb="widen_row") == [good]
    with pytest.raises(ValueError, match=r"add_writes\[0\]\.reason"):
        raw.validate([{"chunk": "C1", "path": "a.py"}])


def test_widen_row_record_read_round_trip_writes_widen_row_only(tmp_path) -> None:
    entries = raw.validate([{"chunk": "C1", "path": "a.py", "reason": "r"}, {"chunk": "C2", "path": "b.py", "reason": "r"}], verb="widen_row")
    sink = raw.record_widen_row(tmp_path, entries, "sess-1")
    assert sink.name == raw.WIDEN_ROW_FILE == "widen_row.jsonl"
    rows = [json.loads(line) for line in sink.read_text(encoding="utf-8").splitlines()]
    assert [(r["chunk"], r["path"], r["reason"], r["witness"]) for r in rows] == [
        ("C1", "a.py", "r", "sess-1"),
        ("C2", "b.py", "r", "sess-1"),
    ]
    assert all(r["at"] for r in rows)
    assert not (tmp_path / raw.ADD_WRITES_FILE).exists()
    raw.record_widen_row(tmp_path, entries[:1], "sess-2")
    assert raw.read_widen_row([tmp_path, tmp_path / "missing"]) == ["a.py", "b.py"]
    assert raw.read([tmp_path]) == []


def test_read_ignores_widen_row_and_read_widen_row_ignores_add_writes(tmp_path) -> None:
    raw.record(tmp_path, [{"chunk": "C1", "path": "added.py", "reason": "r"}], "s")
    raw.record_widen_row(tmp_path, [{"chunk": "C1", "path": "widened.py", "reason": "r"}], "s")
    assert raw.read([tmp_path]) == ["added.py"]
    assert raw.read_widen_row([tmp_path]) == ["widened.py"]


def test_add_writes_call_text() -> None:
    call = raw.add_writes_call("run-1", [{"chunk": "C1", "path": "a.py", "reason": "r"}])
    assert call.startswith("coordinator-invoke workflow.revise '")
    payload = json.loads(call[len("coordinator-invoke workflow.revise '") : -1])
    assert payload == {"run_id": "run-1", "add_writes": [{"chunk": "C1", "path": "a.py", "reason": "r"}]}


def test_add_writes_call_survives_a_single_quote_in_the_path() -> None:
    import shlex

    entry = {"chunk": "C1", "path": "it's/a.py", "reason": "r"}
    argv = shlex.split(raw.add_writes_call("run-1", [entry]))

    assert argv[:2] == ["coordinator-invoke", "workflow.revise"] and len(argv) == 3
    assert json.loads(argv[2])["add_writes"] == [entry]


DIFF = (
    "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
    "@@ -2 +2 @@ def f():\n-old2\n+new2\n"
    "@@ -9,0 +10,2 @@\n+x\n+y\n"
)
H1 = "@@ -2,1 +2,1 @@"
H2 = "@@ -9,0 +10,2 @@"


def _entry(**extra) -> dict:
    return {"chunk": "C1", "path": "a.py", "reason": "r", **extra}


def test_validate_accepts_hunks_and_patch_sha_and_normalises_headers() -> None:
    out = raw.validate([_entry(hunks=["@@ -2 +2 @@", H2], patch_sha="A" * 64)])
    assert out[0]["hunks"] == [H1, H2] and out[0]["patch_sha"] == "a" * 64


@pytest.mark.parametrize(
    "extra",
    [{"hunks": []}, {"hunks": ["nope"]}, {"hunks": "x"}, {"patch_sha": "abc"}, {"patch_sha": 5}],
)
def test_validate_refuses_malformed_scope(extra) -> None:
    with pytest.raises(ValueError):
        raw.validate([_entry(**extra)])


def test_widen_row_refuses_scope() -> None:
    with pytest.raises(ValueError, match="only add_writes"):
        raw.validate([_entry(hunks=[H1])], verb="widen_row")


def test_live_hunks_sha_is_per_hunk_and_patch_digest_is_file_order() -> None:
    live = raw.live_hunks(DIFF)
    assert [h["header"] for h in live] == [H1, H2]
    assert live[0]["text"] == H1 + "\n-old2\n+new2\n"
    assert live[0]["sha"] != live[1]["sha"]
    assert raw.patch_digest(live) != raw.patch_digest(live[::-1])


def _git_diff(monkeypatch, text: str = DIFF, rc: int = 0) -> None:
    import types

    from coordinator_core.git import run as git_run

    monkeypatch.setattr(git_run, "run_git", lambda args, cwd=None, **kw: types.SimpleNamespace(stdout=text, returncode=rc))


def test_resolve_scope_pins_named_hunks_with_per_hunk_sha(monkeypatch, tmp_path) -> None:
    _git_diff(monkeypatch)
    live = raw.live_hunks(DIFF)
    (out,) = raw.resolve_scope(tmp_path, raw.validate([_entry(hunks=[H2])]))
    assert [p["header"] for p in out["hunks"]] == [H2]
    assert out["hunks"][0]["sha"] == live[1]["sha"] and out["hunks"][0]["old_start"] == 9
    assert out["patch_sha"] == raw.patch_digest(live[1:])


def test_resolve_scope_refuses_unknown_header(monkeypatch, tmp_path) -> None:
    _git_diff(monkeypatch)
    with pytest.raises(ValueError, match=r"@@ -5,1 \+5,1 @@"):
        raw.resolve_scope(tmp_path, raw.validate([_entry(hunks=["@@ -5 +5 @@"])]))


def test_patch_sha_must_equal_the_named_hunks_hash_and_pass_when_equal(monkeypatch, tmp_path) -> None:
    _git_diff(monkeypatch)
    live = raw.live_hunks(DIFF)
    good = raw.patch_digest(live[:1])
    (out,) = raw.resolve_scope(tmp_path, raw.validate([_entry(hunks=[H1], patch_sha=good)]))
    assert out["patch_sha"] == good
    with pytest.raises(ValueError, match="expected " + "0" * 64):
        raw.resolve_scope(tmp_path, raw.validate([_entry(hunks=[H1], patch_sha="0" * 64)]))


def test_patch_sha_alone_adopts_every_hunk_or_refuses(monkeypatch, tmp_path) -> None:
    _git_diff(monkeypatch)
    live = raw.live_hunks(DIFF)
    (out,) = raw.resolve_scope(tmp_path, raw.validate([_entry(patch_sha=raw.patch_digest(live))]))
    assert len(out["hunks"]) == 2
    with pytest.raises(ValueError, match="live hunks hash to " + raw.patch_digest(live)):
        raw.resolve_scope(tmp_path, raw.validate([_entry(patch_sha=raw.patch_digest(live[:1]))]))


def test_resolve_scope_refuses_an_unreadable_or_empty_diff(monkeypatch, tmp_path) -> None:
    _git_diff(monkeypatch, rc=1)
    with pytest.raises(ValueError, match="cannot read"):
        raw.resolve_scope(tmp_path, raw.validate([_entry(hunks=[H1])]))
    _git_diff(monkeypatch, text="")
    with pytest.raises(ValueError, match="no hunk"):
        raw.resolve_scope(tmp_path, raw.validate([_entry(hunks=[H1])]))


def test_whole_path_entry_spawns_nothing_and_is_unchanged(monkeypatch, tmp_path) -> None:
    def boom(*a, **k):
        raise AssertionError("spawned")

    from coordinator_core.git import run as git_run

    monkeypatch.setattr(git_run, "run_git", boom)
    entries = raw.validate([_entry()])
    assert raw.resolve_scope(tmp_path, entries) == entries


def test_record_and_read_hunk_pins_round_trip_and_read_still_lists_the_path(monkeypatch, tmp_path) -> None:
    _git_diff(monkeypatch)
    entries = raw.resolve_scope(tmp_path, raw.validate([_entry(hunks=[H1]), {"chunk": "C1", "path": "b.py", "reason": "r"}]))
    sink = raw.record(tmp_path, entries, "sess")
    line = json.loads(sink.read_text(encoding="utf-8").splitlines()[0])
    assert line["hunks"][0]["header"] == H1 and line["patch_sha"]
    assert raw.read([tmp_path]) == ["a.py", "b.py"]
    pins = raw.read_hunk_pins([tmp_path])
    assert list(pins) == ["a.py"] and pins["a.py"] == entries[0]["hunks"]
    raw.record(tmp_path, entries[:1], "sess")
    assert len(raw.read_hunk_pins([tmp_path])["a.py"]) == 1


def test_a_later_whole_path_admission_clears_the_pins(tmp_path) -> None:
    (tmp_path / raw.ADD_WRITES_FILE).write_text(
        json.dumps({"path": "a.py", "hunks": [{"sha": "s", "old_start": 1, "old_len": 1}]}) + "\n" + json.dumps({"path": "a.py"}) + "\n",
        encoding="utf-8",
    )
    assert raw.read_hunk_pins([tmp_path]) == {}
    assert raw.read([tmp_path]) == ["a.py"]


def test_add_writes_call_carries_hunks_and_patch_sha() -> None:
    import shlex

    entry = _entry(hunks=[{"header": H1, "sha": "s"}], patch_sha="a" * 64)
    payload = json.loads(shlex.split(raw.add_writes_call("run-1", [entry]))[2])
    assert payload["add_writes"][0]["hunks"] == [H1] and payload["add_writes"][0]["patch_sha"] == "a" * 64


def _scratch(monkeypatch, root) -> None:
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: root if key == "paths.scratch_root" else None)


def _ext(path: str, **extra) -> list[dict]:
    return [{"chunk": "C1", "path": path, "reason": "probe", **extra}]


@pytest.mark.parametrize("root", ["/Users/dev/scratch", "D:/Scratch", "D:\\Scratch\\"])
def test_widen_row_admits_absolute_path_under_scratch_root_as_external(monkeypatch, root) -> None:
    import hashlib

    _scratch(monkeypatch, root)
    base = root.replace("\\", "/").rstrip("/")
    path = base + "/held/slice-1"
    (item,) = raw.validate(_ext(path), verb="widen_row")
    assert item["path"] == path and item["scope"] == "external"
    assert item["receipt"] == "ext-" + hashlib.sha256(f"C1|{path}|probe".encode()).hexdigest()[:16]
    assert "author" not in item
    (back,) = raw.validate(_ext(path.replace("/", "\\") if ":" in path else path), verb="widen_row")
    assert back["path"] == path


def test_drive_scratch_root_matches_case_insensitively(monkeypatch) -> None:
    _scratch(monkeypatch, "D:/Scratch")
    assert raw.validate(_ext("d:/scratch/x"), verb="widen_row")[0]["scope"] == "external"


@pytest.mark.parametrize("path", ["/Users/dev/scratch", "/Users/dev/scratch/", "/Users/dev/scratch-evil/x", "/etc/x", "/Users/dev/scratch/../x", "/Users/dev/scratch/a/../../x", "/Users/dev/scratch/a/"])
def test_widen_row_refuses_root_outside_and_escaping_paths_naming_the_key(monkeypatch, path) -> None:
    _scratch(monkeypatch, "/Users/dev/scratch")
    with pytest.raises(ValueError, match=r"widen_row\[0\]\.path.*paths\.scratch_root"):
        raw.validate(_ext(path), verb="widen_row")


def test_widen_row_unset_scratch_root_refuses_naming_the_key(monkeypatch) -> None:
    _scratch(monkeypatch, None)
    with pytest.raises(ValueError, match=r"paths\.scratch_root is unset"):
        raw.validate(_ext("/Users/dev/scratch/x"), verb="widen_row")


def test_widen_row_refuses_a_symlink_escape(monkeypatch, tmp_path) -> None:
    root, outside = tmp_path / "scratch", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    _scratch(monkeypatch, root.as_posix())
    with pytest.raises(ValueError, match=r"paths\.scratch_root"):
        raw.validate(_ext(root.as_posix() + "/link/x"), verb="widen_row")
    assert raw.validate(_ext(root.as_posix() + "/real/x"), verb="widen_row")[0]["scope"] == "external"


def test_add_writes_still_refuses_absolute_paths_even_under_scratch_root(monkeypatch) -> None:
    _scratch(monkeypatch, "/Users/dev/scratch")
    with pytest.raises(ValueError, match=r"add_writes\[0\]\.path"):
        raw.validate(_ext("/Users/dev/scratch/x"))


def test_relative_widen_row_entry_is_not_external(monkeypatch) -> None:
    _scratch(monkeypatch, "/Users/dev/scratch")
    assert raw.validate(_ext("a.py"), verb="widen_row") == [{"chunk": "C1", "path": "a.py", "reason": "probe"}]


def test_author_is_accepted_on_widen_row_only_and_must_be_non_empty() -> None:
    assert raw.validate(_ext("a.py", author=" coordinator:executor "), verb="widen_row")[0]["author"] == "coordinator:executor"
    for bad in ("", "  ", 3, None):
        with pytest.raises(ValueError, match=r"widen_row\[0\]\.author"):
            raw.validate(_ext("a.py", author=bad), verb="widen_row")
    with pytest.raises(ValueError, match=r"add_writes\[0\].*author"):
        raw.validate(_ext("a.py", author="x"))


def test_widen_row_record_persists_scope_receipt_and_author(monkeypatch, tmp_path) -> None:
    _scratch(monkeypatch, "/Users/dev/scratch")
    entries = raw.validate(_ext("/Users/dev/scratch/x", author="coordinator:executor"), verb="widen_row")
    sink = raw.record_widen_row(tmp_path, entries, "sess-1")
    row = json.loads(sink.read_text(encoding="utf-8").splitlines()[0])
    assert (row["scope"], row["receipt"], row["author"]) == ("external", entries[0]["receipt"], "coordinator:executor")
    assert raw.read_widen_row([tmp_path]) == ["/Users/dev/scratch/x"]
