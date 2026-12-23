"""Halt and land commits carry only the cross-box record files of a run dir; the rest stays local."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import halt_tree_evict, run_artifacts
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.run_record_set import run_record_set
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    RUN,
    _call,
    _git,
    _landed,
    _write_record,
    repo,
)
from coordinator_core.ops.state_commit_policy import CROSS_BOX_RECORD_FILES

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_DIR = f"{RECORD_DIR_ROOT}/{RUN}"
ENDED = "ask-20261128T000001-aaaaaa"
LOCAL_ONLY = ("run-stage.json", "prompts/x.md", "withheld-blobs/abc123", "evicted.json", "briefs/deep/b.md")


@pytest.fixture
def open_repo(repo):
    (repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")
    return repo


def _fill_run_dir(root, run_id: str = RUN) -> None:
    base = root / RECORD_DIR_ROOT / run_id
    for name in (*CROSS_BOX_RECORD_FILES, *LOCAL_ONLY):
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")


def test_the_halt_commit_stages_only_halted_and_kept_from_the_record_dir(open_repo):
    _fill_run_dir(open_repo)

    out = _call(open_repo)

    assert out["committed"] is True, out
    in_dir = {p for p in _landed(open_repo, out, "--name-only") if p.startswith(RUN_DIR + "/")}
    assert in_dir == {f"{RUN_DIR}/{name}" for name in CROSS_BOX_RECORD_FILES}
    left = set(_git(["ls-files", "--others", "--exclude-standard", "--", RUN_DIR], open_repo).split())
    assert {f"{RUN_DIR}/{name}" for name in LOCAL_ONLY} <= left
    assert not left & {f"{RUN_DIR}/{name}" for name in CROSS_BOX_RECORD_FILES}


def test_candidate_paths_and_the_run_record_set_admit_only_the_cross_box_files(open_repo):
    _fill_run_dir(open_repo)
    allowed = {f"{RUN_DIR}/{name}" for name in CROSS_BOX_RECORD_FILES}

    art = run_artifacts.candidate_paths(open_repo, RUN)
    owed = run_record_set(open_repo, RUN, ignored_among=lambda paths: [])

    assert set(art.by_class["record-dir"]) == allowed
    assert set(owed.untracked) == allowed
    assert owed.dirty_tracked == ()


def test_a_tracked_local_record_file_that_changed_is_not_owed(open_repo):
    _fill_run_dir(open_repo)
    _git(["add", "-f", f"{RUN_DIR}/run-stage.json"], open_repo)
    _git(["commit", "-q", "-m", "legacy tracked run file"], open_repo)
    (open_repo / RUN_DIR / "run-stage.json").write_text('{"changed": true}\n', encoding="utf-8")

    owed = run_record_set(open_repo, RUN, ignored_among=lambda paths: [])

    assert f"{RUN_DIR}/run-stage.json" not in {*owed.untracked, *owed.dirty_tracked}


def test_a_peer_runs_dir_in_the_tree_never_lands_with_this_runs_halt_commit(open_repo):
    _fill_run_dir(open_repo, ENDED)
    _fill_run_dir(open_repo)

    out = _call(open_repo)

    assert out["committed"] is True, out
    landed = set(_landed(open_repo, out, "--name-only"))
    assert not {p for p in landed if "/" + ENDED + "/" in p and p.startswith(RECORD_DIR_ROOT)} - {
        f"{RECORD_DIR_ROOT}/{ENDED}/{name}" for name in CROSS_BOX_RECORD_FILES
    }
    left = set(_git(["ls-files", "--others", "--exclude-standard", "--", f"{RECORD_DIR_ROOT}/{ENDED}"], open_repo).split())
    assert {f"{RECORD_DIR_ROOT}/{ENDED}/{name}" for name in LOCAL_ONLY} <= left


def test_restore_on_a_box_without_the_blobs_refuses_with_a_named_reason_and_never_raises(tmp_path):
    root = tmp_path / "repo"
    record = root / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    (root / "pkg").mkdir()

    bare = halt_tree_evict.restore(root, record, owned_paths=["pkg/mod.py"], run_id=RUN)
    assert bare == {"restored": [], "drift": {}, "refused": {}}

    (record / halt_tree_evict.EVICTED_FILE).write_text(
        json.dumps({"pkg/mod.py": {"blob": "a" * 40, "head": None}}), encoding="utf-8"
    )
    got = halt_tree_evict.restore(root, record, owned_paths=["pkg/mod.py"], run_id=RUN)

    assert got["restored"] == []
    assert got["drift"] == {"pkg/mod.py": "restore-drift"}
    assert not (root / "pkg" / "mod.py").exists()


IGNORE_PATTERNS = ("state/warp/*/prompts/", "state/warp/*/withheld-blobs/")


def _ignore_local_run_dirs(root) -> None:
    (root / ".git" / "info" / "exclude").write_text(
        ".coordinator-local/\n" + "\n".join(IGNORE_PATTERNS) + "\n", encoding="utf-8"
    )


def test_a_halt_commit_is_not_refused_when_the_repo_ignores_prompts_and_withheld_blobs(repo):
    _ignore_local_run_dirs(repo)
    _fill_run_dir(repo)

    out = _call(repo)

    assert out["committed"] is True, out
    in_dir = {p for p in _landed(repo, out, "--name-only") if p.startswith(RUN_DIR + "/")}
    assert in_dir == {f"{RUN_DIR}/{name}" for name in CROSS_BOX_RECORD_FILES}
    assert (repo / RUN_DIR / "prompts" / "x.md").is_file()
    assert (repo / RUN_DIR / "withheld-blobs" / "abc123").is_file()


def test_the_withheld_own_delta_blob_resolves_on_a_box_that_ignores_the_blob_dirs(repo):
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import halted_record_commit
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    _ignore_local_run_dirs(repo)
    _fill_run_dir(repo)
    (repo / "newmod.py").write_text("y = 1\n", encoding="utf-8")
    paths: list = []

    halted_record_commit._record_withheld_own_delta(
        repo, RUN_DIR, {"newmod.py": "halt-record-only"}, paths, RUN, own=["newmod.py"], declared=["newmod.py"]
    )

    delta_file = repo / RUN_DIR / WITHHELD_OWN_DELTA_FILE
    assert delta_file.is_file()
    blob = json.loads(delta_file.read_text(encoding="utf-8"))["paths"]["newmod.py"]["blob"]
    kind, data = read_object(resolve_git_common_dir(repo), blob)
    assert (kind, data) == ("blob", b"y = 1\n")
    out = _call(repo)
    assert out["committed"] is True, out
    assert delta_file.is_file()
    assert read_object(resolve_git_common_dir(repo), blob) == ("blob", b"y = 1\n")
