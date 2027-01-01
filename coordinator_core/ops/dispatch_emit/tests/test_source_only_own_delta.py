"""Own-delta, frozen review diff and re-verify measure a source-only row from work entry."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import own_delta_live, reverify_delivery
from coordinator_core.ops.dispatch_emit import source_only_contract as soc
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261222T000000-abcdef"
SHARED = "src/shared.py"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _lines(*extra: str, head: str = "line1") -> bytes:
    return "".join(f"{t}\n" for t in (head, *[f"line{i}" for i in range(2, 21)], *extra)).encode("utf-8")


BASE = _lines()
COMMITTED = _lines(head="committed-after-base")
ENTRY = COMMITTED.replace(b"line10\n", b"line10\nuncommitted-at-entry\n")
POST = ENTRY + b"row-line\n"


def _put(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _commit(root: Path, message: str) -> str:
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", message], root)
    return _git(["rev-parse", "HEAD"], root)


@pytest.fixture
def repo(tmp_path: Path):
    """Run base holds BASE; COMMITTED lands after it; the file holds ENTRY at work entry."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / ".git" / "info" / "exclude").write_text("state/warp/\n.coordinator-local/\n", encoding="utf-8")
    _put(root, SHARED, BASE)
    base = _commit(root, "base")
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/halted.json", json.dumps({"status": "halted", "run_base_sha": base}).encode())
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"rows": [], "write_baseline": {}}).encode())
    _put(root, SHARED, COMMITTED)
    _commit(root, "lands between run base and work entry")
    return root, base


def _drain(root: Path, entry: dict, post: dict) -> None:
    """Record a source-only result: ``entry`` on disk at work entry, then ``post`` (None: absent)."""
    from coordinator_core.git import git_objects
    from coordinator_core.ops.dispatch_emit import kept_work, write_baseline

    common = write_baseline.common_dir_for(root)
    paths = {}
    for path in entry:
        blobs = []
        for data in (entry[path], post[path]):
            if data is not None:
                write_baseline.persist_raw(common, data)
                assert git_objects.read_object(common, kept_work.blob_sha(data)) is not None
            blobs.append(None if data is None else kept_work.blob_sha(data))
        paths[path] = {"entry_blob": blobs[0], "post_blob": blobs[1]}
        if post[path] is None:
            (root / path).unlink(missing_ok=True)
        else:
            _put(root, path, post[path])
    (record_dir(root, RUN) / soc.RESULT_NAME).write_text(json.dumps({"paths": paths}), encoding="utf-8")


def _derive(root: Path, path: str = SHARED):
    return own_delta_live.derive_own_delta(root, RUN, [path], declared=[path])[path]


def _changed(section: str) -> list:
    return [ln for ln in section.splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]


def test_the_own_image_holds_only_the_rows_delta_over_head(repo) -> None:
    root, _ = repo
    _drain(root, {SHARED: ENTRY}, {SHARED: POST})

    got = _derive(root)

    assert got.source == own_delta_live.SOURCE_ENTRY
    assert got.image == COMMITTED + b"row-line\n"


def test_a_file_committed_after_the_run_base_is_not_credited_whole(repo) -> None:
    root, _ = repo
    _put(root, "src/later.py", BASE)
    _commit(root, "a new file after the run base")
    _drain(root, {"src/later.py": BASE}, {"src/later.py": BASE + b"row-line\n"})

    got = _derive(root, "src/later.py")

    assert (got.source, got.image) == (own_delta_live.SOURCE_ENTRY, BASE + b"row-line\n")


def test_a_created_file_is_the_rows_and_a_peers_head_file_is_never_overwritten(repo) -> None:
    root, _ = repo
    _drain(root, {"src/new.py": None}, {"src/new.py": b"row\n"})
    assert _derive(root, "src/new.py").image == b"row\n"

    _put(root, "src/new.py", b"peer\n")
    _commit(root, "peer lands the same path")
    _put(root, "src/new.py", b"row\n")

    got = _derive(root, "src/new.py")

    assert got.image is None and "different file" in got.reason


@pytest.mark.parametrize(
    "post,tree,why",
    [(None, None, "deleted"), (POST, POST + b"later\n", "finished with")],
)
def test_a_deleted_or_moved_file_names_no_image(repo, post, tree, why) -> None:
    root, _ = repo
    _drain(root, {SHARED: ENTRY}, {SHARED: post})
    if tree is not None:
        _put(root, SHARED, tree)

    got = _derive(root)

    assert got.image is None and why in got.reason


def test_a_delta_colliding_with_head_names_no_image(repo) -> None:
    root, _ = repo
    _drain(root, {SHARED: ENTRY}, {SHARED: ENTRY.replace(b"committed-after-base", b"row-rewrite")})
    _put(root, SHARED, COMMITTED.replace(b"committed-after-base", b"head-moved"))
    _commit(root, "head moves under the row")
    _put(root, SHARED, ENTRY.replace(b"committed-after-base", b"row-rewrite"))

    got = _derive(root)

    assert got.image is None and "collides" in got.reason


def test_an_unreadable_result_names_no_own_delta(repo) -> None:
    root, _ = repo
    _put(root, SHARED, POST)
    (record_dir(root, RUN) / soc.RESULT_NAME).write_text("{", encoding="utf-8")

    got = _derive(root)

    assert got.image is None and "SourceOnlyUnreadable" in got.reason


def test_a_run_without_a_result_is_measured_as_before(repo) -> None:
    root, _ = repo
    _put(root, "src/new.py", b"x = 1\n")

    got = _derive(root, "src/new.py")

    assert (got.source, got.image) == (own_delta_live.SOURCE_NEW_FILE, b"x = 1\n")


def test_the_frozen_diff_shows_only_the_rows_lines(repo) -> None:
    root, base = repo
    _drain(root, {SHARED: ENTRY, "src/new.py": None}, {SHARED: POST, "src/new.py": b"row\n"})
    diff = root / "frozen.diff"
    diff.write_text(_git(["diff", base, "--", SHARED], root) + "\n", encoding="utf-8", newline="\n")

    review_prep._narrow_frozen_diff(root, base, diff, {SHARED: POST, "src/new.py": b"row\n"}, run_id=RUN)

    text = diff.read_text(encoding="utf-8")
    assert _changed(text) == ["+row-line", "+row"]
    assert "new file mode 100644\n--- /dev/null" in text


def test_a_deleted_file_gets_a_deletion_header(repo) -> None:
    root, base = repo
    _drain(root, {SHARED: ENTRY}, {SHARED: None})
    diff = root / "frozen.diff"
    diff.write_text("", encoding="utf-8")

    review_prep._narrow_frozen_diff(root, base, diff, {SHARED: b""}, run_id=RUN)

    text = diff.read_text(encoding="utf-8")
    assert "deleted file mode 100644\n" in text and "+++ /dev/null\n" in text


def test_review_prep_freezes_an_edited_row_file_from_work_entry(repo) -> None:
    root, base = repo
    _drain(root, {SHARED: ENTRY}, {SHARED: POST})

    _put(root, "docs/plans/p.md", b"---\nplan_id: pln-x\n---\n# p\n")
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/run.json", json.dumps({"run_id": RUN, "run_base_sha": base}).encode())
    _put(
        root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json",
        json.dumps({"rows": [], "write_baseline": {}, "review_declared_paths": [SHARED]}).encode(),
    )
    reply = review_prep._handle(
        {"run_id": RUN, "worktree": True, "base": base, "session_id": "s1", "plan_path": "docs/plans/p.md"}, root
    )

    assert reply["error"] is None, reply["error"]
    assert reply["run_base_sha"] == base
    assert _changed((root / reply["whole_diff_path"]).read_text(encoding="utf-8")) == ["+row-line"]
    assert reply["slices"]


def _record(root: Path, rel: str, body: str) -> None:
    _put(root, rel, f"---\n{body}---\n".encode("utf-8"))


def test_reverify_names_the_entry_to_post_changes_through_superseded_records(repo) -> None:
    root, _ = repo
    _drain(root, {SHARED: ENTRY}, {SHARED: POST})
    _record(root, "state/run.md", f"run_id: {RUN}\n")
    _record(root, "state/verdict.md", "supersedes: state/run.md\n")
    held = json.loads((record_dir(root, RUN) / soc.RESULT_NAME).read_text(encoding="utf-8"))["paths"][SHARED]

    got = reverify_delivery._source_only_work(root, {"supersedes": "state/verdict.md"})

    assert f"git diff {held['entry_blob']} {held['post_blob']}" in got
    assert _changed(_git(["diff", held["entry_blob"], held["post_blob"]], root)) == ["+row-line"]


def test_reverify_adds_nothing_without_a_result_and_refuses_an_unreadable_one(repo) -> None:
    root, _ = repo
    assert reverify_delivery._source_only_work(root, {"run_id": RUN}) == ""

    (record_dir(root, RUN) / soc.RESULT_NAME).write_text("{", encoding="utf-8")
    with pytest.raises(reverify_delivery.ReverifyRefused):
        reverify_delivery._source_only_work(root, {"run_id": RUN})


def test_only_the_source_only_image_is_proof_that_the_run_wrote_a_path(repo) -> None:
    from coordinator_core.ops.dispatch_emit import write_proof

    root, _base = repo
    _drain(root, {SHARED: ENTRY}, {SHARED: POST})
    image = COMMITTED + b"row-line\n"

    def left(data: bytes) -> set:
        return write_proof.unproven(root, RUN, [SHARED], whole=True, landing={SHARED: data})

    assert left(image) == set()
    assert left(POST) == {SHARED}
    assert left(image + b"typed-later\n") == {SHARED}
