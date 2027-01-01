"""The content-transform sweep is narrowed to the source delta since the row's last published sha.

A destination landed without a trailer (`--no-commit`, `--no-publish`) has no publish base; the
row's recorded `last-published-<row>.sha` is then the base, and the seeded staging hands the sweep an
empty or small changed set. An unrecorded or unreachable sha is a full pass, with the reason named.

Run: python -m pytest coordinator/bin/tests/test_publish_diff_scaled_sweep.py -q
"""

from __future__ import annotations

import importlib.util
import inspect
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from coordinator_core.testing import git_setup

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_diff_scaled_sweep_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()
publish._bootstrap_engine()


def _git(repo: Path, *args: str) -> str:
    result = git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        capture_output=True, check=True, text=True, creationflags=_NO_WINDOW,
    )
    return result.stdout.strip()


def _commit(repo: Path, files: "dict[str, str | None]", message: str) -> str:
    for rel, text in files.items():
        path = repo / rel
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    return path


def _stage(root: Path, files: "dict[str, str]") -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))


@pytest.fixture
def world(tmp_path, monkeypatch):
    src = _repo(tmp_path / "src")
    base_files = {f"pkg/f{i:02d}.py": f"v = {i}\n" for i in range(20)}
    sha1 = _commit(src, base_files, "one")
    dest = _repo(tmp_path / "dest")
    target = SimpleNamespace(
        name="row", dest_dir=dest / "pkg", source_dir=src / "pkg", mode="mirror", source_map="", allowlist=""
    )
    pinned = {"sha": sha1}
    monkeypatch.setattr(publish, "_seed_eligible", lambda *a, **k: "")
    monkeypatch.setattr(publish, "_dest_repo_root", lambda _d: dest)
    monkeypatch.setattr(publish, "_resolve_show_toplevel", lambda _p: str(src))
    monkeypatch.setattr(publish, "_round_pin_source_sha", lambda *a, **k: pinned["sha"])
    monkeypatch.setattr(publish, "_row_rename_pairs", lambda *a, **k: ([], []))
    monkeypatch.setattr(publish, "_gate_state_dir", lambda _git_dir: tmp_path / "gate-state")
    return SimpleNamespace(src=src, dest=dest, target=target, pinned=pinned, sha1=sha1, base=base_files, tmp=tmp_path)


def _snapshot_round(w, name: str) -> None:
    """Cache the post-sweep staging for the world's currently pinned sha, as a landed round does."""
    staging = w.tmp / name
    files = {rel[len("pkg/"):]: text for rel, text in w.base.items()}
    _stage(staging, files)
    manifest, why = publish._snapshot_staging_seed(
        w.target, staging, signature="sig", round_pinned_shas={}, carry=None, renamed_dsts=frozenset()
    )
    assert why == "" and manifest is not None


def _seed(w, staging: Path):
    staging.mkdir(exist_ok=True)
    return publish._seed_staging_from_cache(
        w.target, staging, engine_ctx=None, signature="sig", round_pinned_shas={},
        publish_sync_module=object(), dest_prefix="pkg",
    )


def test_the_record_round_trips_and_only_a_full_sha_is_read_back(world):
    w = world
    assert publish._read_last_published_sha(w.target) is None
    assert publish._record_last_published_sha(w.target, {}) is True
    path = publish._last_published_sha_path(w.target)
    assert path is not None and path.name == "last-published-row.sha"
    assert publish._read_last_published_sha(w.target) == w.sha1
    path.write_text("not-a-sha\n", encoding="utf-8")
    assert publish._read_last_published_sha(w.target) is None


def test_recorded_sha_equal_to_the_round_sha_gives_an_empty_changed_set_and_keeps_every_file(world):
    w = world
    _snapshot_round(w, "round1")
    publish._record_last_published_sha(w.target, {})

    seed, why = _seed(w, w.tmp / "round2")
    assert why == "" and seed is not None
    assert seed.only_paths == frozenset()
    assert seed.base_sha == w.sha1
    for rel, text in w.base.items():
        assert (w.tmp / "round2" / rel[len("pkg/"):]).read_bytes() == text.encode("utf-8")
    assert set(seed.known_inputs) == {f"pkg/{rel[len('pkg/'):]}" for rel in w.base}
    assert seed.known_inputs["pkg/f03.py"] == publish._blob_sha1(b"v = 3\n")


def test_a_recorded_sha_behind_the_round_sha_narrows_the_changed_set_to_the_diff(world):
    w = world
    _snapshot_round(w, "round1")
    publish._record_last_published_sha(w.target, {})
    sha2 = _commit(w.src, {"pkg/f01.py": "v = 'new'\n", "pkg/f02.py": None, "pkg/f99.py": "v = 99\n"}, "two")
    w.pinned["sha"] = sha2

    seed, why = _seed(w, w.tmp / "round2")
    assert why == "" and seed is not None
    assert seed.only_paths == frozenset({"f01.py", "f02.py", "f99.py"})
    assert not {"pkg/f01.py", "pkg/f02.py", "pkg/f99.py"} & set(seed.known_inputs)
    assert (w.tmp / "round2" / "f03.py").read_bytes() == b"v = 3\n"
    assert not (w.tmp / "round2" / "f01.py").exists()


def test_an_unrecorded_sha_is_a_full_pass_naming_why_and_leaves_staging_empty(world):
    w = world
    _snapshot_round(w, "round1")
    staging = w.tmp / "round2"
    seed, why = _seed(w, staging)
    assert seed is None
    assert "last-published-unrecorded" in why
    assert not any(staging.iterdir())


def test_an_unreachable_recorded_sha_is_a_full_pass_naming_why(world):
    w = world
    _snapshot_round(w, "round1")
    path = publish._last_published_sha_path(w.target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("f" * 40 + "\n", encoding="utf-8")
    staging = w.tmp / "round2"
    seed, why = _seed(w, staging)
    assert seed is None
    assert "last-published-unreachable" in why
    assert not any(staging.iterdir())


def test_a_recorded_sha_without_a_cached_seed_is_a_full_pass(world):
    w = world
    publish._record_last_published_sha(w.target, {})
    seed, why = _seed(w, w.tmp / "round2")
    assert seed is None and "no seed cached" in why


def test_the_destination_trailer_base_still_wins_when_its_seed_is_cached(world, monkeypatch):
    w = world
    _snapshot_round(w, "round1")
    other = "e" * 40
    path = publish._last_published_sha_path(w.target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(other + "\n", encoding="utf-8")
    from percolate import source_delta as module

    monkeypatch.setattr(
        module,
        "source_delta",
        lambda *a, **k: SimpleNamespace(
            base_sha=w.sha1, head_sha=w.sha1, changed={}, deleted=frozenset(), unchanged_blob=lambda _r: None
        ),
    )
    seed, why = _seed(w, w.tmp / "round2")
    assert why == "" and seed is not None and seed.base_sha == w.sha1


def test_the_record_is_written_only_where_a_row_landed_with_gates_passing():
    source = inspect.getsource(publish._run_round)
    landed_block = source.index("write_lastsync_marker(")
    record_call = source.index("_record_last_published_sha(target, round_pinned_shas)")
    swap_gate = source.index("swap_ran = bool(gates_ok and landing_by_repo_root)")
    assert swap_gate < landed_block < record_call
    assert source.count("_record_last_published_sha(") == 1
