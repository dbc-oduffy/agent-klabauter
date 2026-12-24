"""Union assembly shares one deletion-history read per source repo, restamps an unchanged door image
instead of compiling it, and judges only the derived and held files a second time."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_union_assembly_cut_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()
publish._bootstrap_engine()

from coordinator_core.install import door_install  # noqa: E402
from coordinator_core.testing import git_setup


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _row(source_dir: Path) -> SimpleNamespace:
    return SimpleNamespace(name="row", source_dir=source_dir, allowlist="", source_map="")


@pytest.fixture
def history_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel in ("a/gone.py", "a/kept.py", "b/gone.py", "b/kept.py", "top-gone.txt"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(rel, encoding="utf-8")
    _commit_all(repo, "add")
    for rel in ("a/gone.py", "b/gone.py", "top-gone.txt"):
        (repo / rel).unlink()
    _commit_all(repo, "delete")
    monkeypatch.setattr(publish, "_source_repo", lambda: repo)
    from coordinator_core.percolate import engine

    monkeypatch.setattr(engine, "_transform_memo_dir", lambda: tmp_path / "memo")
    calls: list = []
    real = publish._git_capture

    def counting(path, *args):
        if args and args[0] == "log":
            calls.append(args)
        return real(path, *args)

    monkeypatch.setattr(publish, "_git_capture", counting)
    return repo, calls


def test_two_roots_make_one_history_call_and_each_sees_only_its_own_specs(history_repo):
    repo, calls = history_repo
    root_a, root_b = _row(repo / "a"), _row(repo / "b")

    memo = publish._RoundDeletedHistory([root_a, root_b])
    got_a = publish._source_deleted_paths([root_a], round_memo=memo)
    got_b = publish._source_deleted_paths([root_b], round_memo=memo)

    assert len(calls) == 1
    assert got_a == frozenset({"a/gone.py"})
    assert got_b == frozenset({"b/gone.py"})
    calls.clear()
    assert got_a == publish._source_deleted_paths([root_a])
    assert got_b == publish._source_deleted_paths([root_b])
    assert len(calls) == 2


def test_a_toplevel_spec_covers_every_path_and_does_not_widen_the_others(history_repo):
    repo, calls = history_repo
    top, root_a = _row(repo), _row(repo / "a")

    memo = publish._RoundDeletedHistory([top, root_a])

    assert publish._source_deleted_paths([top], round_memo=memo) == frozenset(
        {"a/gone.py", "b/gone.py", "top-gone.txt"}
    )
    assert publish._source_deleted_paths([root_a], round_memo=memo) == frozenset({"a/gone.py"})
    assert len(calls) == 1


def test_a_later_round_reads_only_new_commits(history_repo):
    repo, calls = history_repo
    root_a = _row(repo / "a")
    publish._source_deleted_paths([root_a], round_memo=publish._RoundDeletedHistory([root_a]))
    assert len(calls) == 1
    calls.clear()

    publish._source_deleted_paths([root_a], round_memo=publish._RoundDeletedHistory([root_a]))
    assert calls == []

    (repo / "a/kept.py").unlink()
    _commit_all(repo, "delete kept")
    got = publish._source_deleted_paths([root_a], round_memo=publish._RoundDeletedHistory([root_a]))
    assert got == frozenset({"a/gone.py", "a/kept.py"})
    assert len(calls) == 1 and any(".." in str(arg) for arg in calls[0])


def test_a_failed_history_call_removes_nothing(history_repo, monkeypatch):
    repo, _calls = history_repo
    monkeypatch.setattr(publish, "_git_capture", lambda path, *args: None)
    root_a = _row(repo / "a")

    memo = publish._RoundDeletedHistory([root_a])

    assert publish._source_deleted_paths([root_a], round_memo=memo) == frozenset()


def _pin_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the three configured roots into `tmp_path`, all empty; returns the build root."""
    from coordinator_core import run_scratch

    build = tmp_path / "build-root"
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(tmp_path / "scratch-root"))
    monkeypatch.setenv(run_scratch.BUILD_PIN_ENV, str(build))
    monkeypatch.setenv(run_scratch.env_name("paths.durable_root"), str(tmp_path / "durable-root"))
    return build


def test_the_history_read_marks_the_memo_folder_it_creates_as_standing(history_repo, tmp_path, monkeypatch):
    from coordinator_core import owner_mark
    from coordinator_core.percolate import engine

    repo, _calls = history_repo
    memo_dir = _pin_roots(monkeypatch, tmp_path) / "memo"
    monkeypatch.setattr(engine, "_transform_memo_dir", lambda: memo_dir)
    root_a = _row(repo / "a")

    publish._source_deleted_paths([root_a], round_memo=publish._RoundDeletedHistory([root_a]))

    mark = owner_mark.read_mark(memo_dir)
    assert mark is not None and mark["owner_kind"] == "engine" and mark["process_bound"] is False


def test_an_uncreatable_memo_folder_does_not_fail_the_history_read(history_repo, tmp_path, monkeypatch):
    from coordinator_core.percolate import engine

    repo, _calls = history_repo
    blocker = _pin_roots(monkeypatch, tmp_path)
    blocker.write_text("a file where the build root should be", encoding="utf-8")
    monkeypatch.setattr(engine, "_transform_memo_dir", lambda: blocker / "memo")
    root_a = _row(repo / "a")

    got = publish._source_deleted_paths([root_a], round_memo=publish._RoundDeletedHistory([root_a]))

    assert got == frozenset({"a/gone.py"})


# --- door and second judgement -------------------------------------------------------------------

_DOOR_SOURCES = {rel: f"source:{rel}".encode() for rel in publish._DOOR_INPUT_RELS}


def _provenance(sources: "dict[str, bytes]", image: bytes, stamp: str) -> bytes:
    return json.dumps(
        {
            "engine_stamp": stamp,
            "image_sha256": hashlib.sha256(image).hexdigest(),
            "sources": {
                Path(rel).name: hashlib.sha256(data).hexdigest()
                for rel, data in sources.items()
                if not rel.endswith(".py")
            },
        }
    ).encode()


def _door_files(sources: "dict[str, bytes]", image_tag: str, stamp: str) -> "dict[str, bytes]":
    files = dict(sources)
    for image_rel in publish._DOOR_IMAGE_RELS:
        image = f"{image_tag}:{image_rel}".encode()
        files[image_rel] = image
        files[f"{image_rel}.provenance.json"] = _provenance(sources, image, stamp)
    return files


def _write_tree(root: Path, files: "dict[str, bytes]") -> None:
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _fake_restamp(mirror_root, engine_root, *, engine_stamp, python_bin=None, compiler=None) -> bool:
    for image_rel in publish._DOOR_IMAGE_RELS:
        path = Path(mirror_root) / f"{image_rel}.provenance.json"
        doc = json.loads(path.read_bytes())
        doc["engine_stamp"] = engine_stamp
        path.write_bytes(json.dumps(doc).encode())
    return True


class _Round:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, staged_sources, head_sources=None):
        self.repo = tmp_path / "dest"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        head_sources = head_sources if head_sources is not None else _DOOR_SOURCES
        self.head_files = {**_door_files(head_sources, "head-image", "sha:old"), "a.txt": b"old"}
        _write_tree(self.repo, self.head_files)
        _commit_all(self.repo, "head")
        self.staging = tmp_path / "staging"
        _write_tree(self.staging, {**_door_files(staged_sources, "row-image", "sha:old"), "a.txt": b"new"})
        self.union = tmp_path / "union"
        self.union.mkdir()
        self.compiles: list = []
        self.full_judgement: "dict[str, object]" = {}
        real_surviving = publish._surviving_writes

        def surviving(repo_root, entries, deletions, declared=None, unchanged_out=None, trusted=None, only=None):
            if only is not None:
                self.full_judgement = {
                    "entries": dict(entries), "deletions": list(deletions), "declared": declared, "trusted": trusted
                }
            return real_surviving(repo_root, entries, deletions, declared, unchanged_out, trusted, only=only)

        self.real_surviving = real_surviving
        monkeypatch.setattr(publish, "_surviving_writes", surviving)
        monkeypatch.setattr(publish, "_source_deleted_paths", lambda _targets: frozenset())
        monkeypatch.setattr(publish, "_PastPublishedNames", lambda _repo: object())
        monkeypatch.setattr(publish, "_source_repo", lambda: tmp_path)
        monkeypatch.setattr(publish, "_row_publish_form", lambda _ctx: None)
        monkeypatch.setattr(publish, "_create_publish_staging_dir", lambda _root: self.union)
        monkeypatch.setattr(publish, "_source_declared_modes", lambda *a, **k: {})
        monkeypatch.setattr(publish, "_ignore_reaped_dest_rels", lambda *a, **k: set())
        monkeypatch.setattr(publish, "_reconcile_stale_shipped_dest", lambda *a, **k: None)
        monkeypatch.setattr(publish, "_round_engine_stamp", lambda *a, **k: "sha:new")
        monkeypatch.setattr(publish, "_door_restamp_platform", lambda: True)
        monkeypatch.setattr(door_install, "restamp_mirror_door", _fake_restamp)

        def compile_door(repo_root, union_root, **kwargs):
            self.compiles.append(kwargs)
            return False, {}, frozenset()

        monkeypatch.setattr(publish, "_rebuild_round_door", compile_door)

    def assemble(self):
        target = SimpleNamespace(name="row", dest_dir=self.repo, source_dir=self.repo, allowlist="", source_map="")
        staged = SimpleNamespace(staging_dir=self.staging, row_removed_files=set(), seed_manifest=None)
        plan = publish._RootPlan(cold=object(), warm=None, toplevel=None, head="h", signature=None)
        return publish._assemble_root_union(
            self.repo, plan, [(target, staged)], root_targets=[], succeeded_row_names=[],
            rows_feeding_root=None, round_pinned_shas={},
        )


def test_a_row_door_pair_over_unchanged_door_sources_restamps_and_compiles_nothing(
    tmp_path, monkeypatch, capsys
):
    rnd = _Round(tmp_path, monkeypatch, staged_sources=_DOOR_SOURCES)

    result = rnd.assemble()

    assert result.door_ok and rnd.compiles == []
    assert "Door restamped" in capsys.readouterr().out
    read = lambda rel: (result.union_root / rel).read_bytes()  # noqa: E731
    publish._validate_door_artifact_stamps("sha:new", lambda rel: read(rel))
    for image_rel in publish._DOOR_IMAGE_RELS:
        assert read(image_rel) == rnd.head_files[image_rel]
        assert image_rel not in result.survivors
        assert f"{image_rel}.provenance.json" in result.survivors
    assert "a.txt" in result.survivors


def test_the_merged_judgement_equals_a_full_second_pass(tmp_path, monkeypatch):
    rnd = _Round(tmp_path, monkeypatch, staged_sources=_DOOR_SOURCES)

    result = rnd.assemble()

    seen = rnd.full_judgement
    assert seen, "the second judgement was not called with `only`"
    unchanged: list = []
    survivors, dels = rnd.real_surviving(
        rnd.repo, seen["entries"], seen["deletions"], seen["declared"], unchanged, seen["trusted"]
    )
    assert result.survivors == survivors
    assert result.deletions == dels
    assert sorted(result.converge, key=lambda w: w.rel) == sorted(unchanged, key=lambda w: w.rel)


def test_a_door_source_change_compiles(tmp_path, monkeypatch):
    changed = {**_DOOR_SOURCES, publish._DOOR_INPUT_RELS[0]: b"changed source"}
    rnd = _Round(tmp_path, monkeypatch, staged_sources=changed)

    rnd.assemble()

    assert len(rnd.compiles) == 1


def test_a_refused_restamp_compiles_and_puts_the_rows_pair_back(tmp_path, monkeypatch):
    rnd = _Round(tmp_path, monkeypatch, staged_sources=_DOOR_SOURCES)
    monkeypatch.setattr(door_install, "restamp_mirror_door", lambda *a, **k: False)

    result = rnd.assemble()

    assert len(rnd.compiles) == 1
    for image_rel in publish._DOOR_IMAGE_RELS:
        assert (result.union_root / image_rel).read_bytes() == f"row-image:{image_rel}".encode()


def test_off_windows_the_restamp_does_not_apply(tmp_path, monkeypatch):
    rnd = _Round(tmp_path, monkeypatch, staged_sources=_DOOR_SOURCES)
    monkeypatch.setattr(publish, "_door_restamp_platform", lambda: False)
    monkeypatch.setattr(
        door_install, "restamp_mirror_door", lambda *a, **k: pytest.fail("restamp tried off Windows")
    )

    rnd.assemble()

    assert len(rnd.compiles) == 1


def test_a_prebuilt_handoff_never_tries_the_restamp(tmp_path, monkeypatch):
    rnd = _Round(tmp_path, monkeypatch, staged_sources=_DOOR_SOURCES)
    monkeypatch.setattr(
        door_install, "restamp_mirror_door", lambda *a, **k: pytest.fail("restamp tried over a prebuilt")
    )
    target = SimpleNamespace(name="row", dest_dir=rnd.repo, source_dir=rnd.repo, allowlist="", source_map="")
    staged = SimpleNamespace(staging_dir=rnd.staging, row_removed_files=set(), seed_manifest=None)
    plan = publish._RootPlan(cold=object(), warm=None, toplevel=None, head="h", signature=None)

    publish._assemble_root_union(
        rnd.repo, plan, [(target, staged)], root_targets=[], succeeded_row_names=[],
        rows_feeding_root=None, round_pinned_shas={}, door_prebuilt={},
    )

    assert len(rnd.compiles) == 1 and rnd.compiles[0]["prebuilt"] == {}


def test_only_judges_the_named_entries_and_no_deletions(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write_tree(repo, {"keep.txt": b"same", "edit.txt": b"old", "gone.txt": b"x"})
    _commit_all(repo, "head")
    files = tmp_path / "files"
    _write_tree(files, {"keep.txt": b"same", "edit.txt": b"new", "other.txt": b"added"})
    entries = {rel: files / rel for rel in ("keep.txt", "edit.txt", "other.txt")}

    full, full_dels = publish._surviving_writes(repo, entries, ["gone.txt"])
    only, only_dels = publish._surviving_writes(repo, entries, ["gone.txt"], only=["edit.txt", "missing.txt"])

    assert set(full) == {"edit.txt", "other.txt"} and full_dels == ["gone.txt"]
    assert set(only) == {"edit.txt"} and only[ "edit.txt"] == full["edit.txt"]
    assert only_dels == []
