"""SharedCorpus: per-case file creation does not scale with the corpus, and detach restores the seed."""

import os
import shutil
from pathlib import Path

import pytest

from coordinator_core.benchmarks import record_corpus
from coordinator_core.benchmarks.record_corpus import SharedCorpus, shared_corpus

REL = "state/warp"
INDEX = ".coordinator-local/halt-withheld"
OLD = 1_600_000_000_000_000_000


def _source(tmp_path: Path, runs: int) -> Path:
    src = tmp_path / "src"
    for i in range(runs):
        run = src / REL / f"run-{i:04d}"
        run.mkdir(parents=True)
        (run / "run.json").write_text(f"{i}", encoding="utf-8")
        (run / "other.log").write_text("x", encoding="utf-8")
        os.utime(run, ns=(OLD + i * 1_000_000_000,) * 2)
    (src / INDEX / "a" / "b").mkdir(parents=True)
    (src / INDEX / "a" / "b" / "one").write_text("1", encoding="utf-8")
    os.utime(src / INDEX / "a" / "b", ns=(OLD, OLD))
    return src


def _tree(root: Path) -> dict:
    found = {}
    for dirpath, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(dirpath) / name
            st = path.lstat()
            found[path.relative_to(root).as_posix()] = (None if path.is_dir() else st.st_size, st.st_mtime_ns)
    return found


def _case(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir()
    return root


@pytest.mark.parametrize("runs", [40, 400])
def test_second_case_creates_no_corpus_files(tmp_path: Path, runs: int) -> None:
    src = _source(tmp_path, runs)
    corpus = SharedCorpus(src, tmp_path / "work", (REL, INDEX))
    with corpus.attached(_case(tmp_path, "c1")):
        pass
    before = record_corpus.copy_count()
    with corpus.attached(_case(tmp_path, "c2")) as root:
        kept = root / REL / "run-0000" / "run.json"
        inode = kept.stat().st_ino
    assert record_corpus.copy_count() == before
    with corpus.attached(_case(tmp_path, "c3")) as root:
        assert (root / REL / "run-0000" / "run.json").stat().st_ino == inode


@pytest.mark.parametrize("runs", [40, 400])
def test_detach_restores_after_add_edit_delete_at_a_cost_independent_of_runs(tmp_path: Path, runs: int) -> None:
    src = _source(tmp_path, runs)
    corpus = SharedCorpus(src, tmp_path / "work", (REL, INDEX))
    first = _case(tmp_path, "c1")
    with corpus.attached(first):
        seeded = {rel: _tree(first / rel) for rel in (REL, INDEX)}
        folder_mtimes = {rel: (first / rel).stat().st_mtime_ns for rel in (REL, INDEX)}
    assert seeded[REL] == _tree(src / REL)

    before = record_corpus.copy_count()
    with corpus.attached(_case(tmp_path, "c2")) as root:
        (root / REL / "run-0001" / "run.json").write_text("edited", encoding="utf-8")
        (root / REL / "run-0002" / "other.log").unlink()
        (root / REL / "run-0003" / "added").write_text("a", encoding="utf-8")
        (root / REL / "new-run").mkdir()
        (root / REL / "new-run" / "run.json").write_text("n", encoding="utf-8")
        shutil.rmtree(root / INDEX / "a")
    assert record_corpus.copy_count() - before == 3

    with corpus.attached(_case(tmp_path, "c3")) as root:
        for rel in (REL, INDEX):
            assert _tree(root / rel) == seeded[rel]
            assert (root / rel).stat().st_mtime_ns == folder_mtimes[rel]
    assert not (tmp_path / "c3" / REL).exists()


def test_named_folders_take_only_those_files_and_keep_seed_mtimes(tmp_path: Path) -> None:
    src = _source(tmp_path, 3)
    corpus = SharedCorpus(src, tmp_path / "work", (REL,), names=("run.json",))
    with corpus.attached(_case(tmp_path, "c1")) as root:
        assert sorted(p.name for p in (root / REL / "run-0000").iterdir()) == ["run.json"]
        seeded = (root / REL / "run-0000").stat().st_mtime_ns
        assert seeded != (src / REL / "run-0000").stat().st_mtime_ns
        (root / REL / "run-0000" / "x").write_text("x", encoding="utf-8")
    with corpus.attached(_case(tmp_path, "c2")) as root:
        assert (root / REL / "run-0000").stat().st_mtime_ns == seeded
        assert not (root / REL / "run-0000" / "x").exists()


def test_recopy_follows_the_live_source(tmp_path: Path) -> None:
    src = _source(tmp_path, 2)
    corpus = SharedCorpus(src, tmp_path / "work", (REL,))
    (src / REL / "run-0000" / "run.json").write_text("changed live", encoding="utf-8")
    (src / REL / "run-0001" / "run.json").unlink()
    with corpus.attached(_case(tmp_path, "c1")) as root:
        (root / REL / "run-0000" / "run.json").unlink()
        (root / REL / "run-0001" / "run.json").unlink()
    before = record_corpus.copy_count()
    with corpus.attached(_case(tmp_path, "c2")) as root:
        assert (root / REL / "run-0000" / "run.json").read_text(encoding="utf-8") == "changed live"
        assert not (root / REL / "run-0001" / "run.json").exists()
    assert record_corpus.copy_count() == before


def test_attach_refuses_an_existing_target_and_moves_nothing(tmp_path: Path) -> None:
    corpus = SharedCorpus(_source(tmp_path, 2), tmp_path / "work", (REL, INDEX))
    root = _case(tmp_path, "c1")
    (root / INDEX).mkdir(parents=True)
    with pytest.raises(FileExistsError):
        corpus.attach(root)
    assert not (root / REL).exists()
    with corpus.attached(_case(tmp_path, "c2")) as other:
        assert (other / REL).is_dir()
        with pytest.raises(RuntimeError):
            corpus.attach(_case(tmp_path, "c3"))


@pytest.mark.parametrize("partial", [False, True])
def test_source_removed_mid_copy_is_dropped_from_the_corpus(tmp_path: Path, monkeypatch, partial: bool) -> None:
    src = _source(tmp_path, 2)
    corpus = SharedCorpus(src, tmp_path / "work", (REL,))
    record = src / REL / "run-0000" / "run.json"
    real_copy = shutil.copy2

    def vanish(source, target):
        if Path(source) != record:
            return real_copy(source, target)
        if partial:
            Path(target).write_text("half", encoding="utf-8")
        record.unlink()
        return real_copy(source, target)

    with corpus.attached(_case(tmp_path, "c1")) as root:
        (root / REL / "run-0000" / "run.json").write_text("edited", encoding="utf-8")
        (root / REL / "run-0001" / "run.json").write_text("edited", encoding="utf-8")
        monkeypatch.setattr(record_corpus.shutil, "copy2", vanish)
    monkeypatch.undo()
    assert not record.exists()

    before = record_corpus.copy_count()
    with corpus.attached(_case(tmp_path, "c2")) as root:
        assert not (root / REL / "run-0000" / "run.json").exists()
        assert (root / REL / "run-0001" / "run.json").read_text(encoding="utf-8") == "1"
    assert record_corpus.copy_count() == before


def test_a_copy_failure_other_than_a_removed_source_is_raised(tmp_path: Path, monkeypatch) -> None:
    corpus = SharedCorpus(_source(tmp_path, 1), tmp_path / "work", (REL,))

    def denied(source, target):
        raise PermissionError(source)

    with pytest.raises(PermissionError):
        with corpus.attached(_case(tmp_path, "c1")) as root:
            (root / REL / "run-0000" / "run.json").write_text("edited", encoding="utf-8")
            monkeypatch.setattr(record_corpus.shutil, "copy2", denied)


def test_folder_absent_from_the_source_is_not_attached(tmp_path: Path) -> None:
    corpus = SharedCorpus(_source(tmp_path, 1), tmp_path / "work", (REL, "nope"))
    with corpus.attached(_case(tmp_path, "c1")) as root:
        assert not (root / "nope").exists()


def test_shared_corpus_shares_the_volume_of_a_fixture_case_root(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core import temp_layout
    from coordinator_core.benchmarks import isolated_clone

    monkeypatch.setenv("COORDINATOR_SCRATCH_ROOT_PIN", str(tmp_path / "box"))
    monkeypatch.setattr(record_corpus, "_SHARED", {})
    src = _source(tmp_path, 1)
    corpus = shared_corpus(src, (INDEX,))
    # The case root `record_fixture_repo` mints, without its git spawns.
    case = isolated_clone._mint(src, "rfr-", same_volume=False)
    assert case.parent == temp_layout.throwaway_dir(src)
    with corpus.attached(case) as root:
        assert (root / INDEX).exists()


def test_shared_corpus_is_one_instance_per_source_and_rels(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SCRATCH_ROOT_PIN", str(tmp_path / "box"))
    monkeypatch.setattr(record_corpus, "_SHARED", {})
    src = _source(tmp_path, 1)
    first = shared_corpus(src, (INDEX,))
    before = record_corpus.copy_count()
    assert shared_corpus(src, (INDEX,)) is first
    assert record_corpus.copy_count() == before
    assert shared_corpus(src, (REL,)) is not first
