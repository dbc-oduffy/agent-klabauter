"""review.prep and review.partition_slices name every file whose non-UTF-8 bytes a frozen diff replaced."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep
from coordinator_core.testing import git_setup
from coordinator_core.ops.review_partition_slices import partition_slices
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PLAN = "docs/plans/p.md"
LATIN1 = b"caf\xe9 au lait\n"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _commit(root: Path, files: dict[str, bytes], message: str) -> str:
    for rel, data in files.items():
        (root / rel).write_bytes(data)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / "docs/plans").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    monkeypatch.setattr(review_prep, "_peer_bases", lambda *a, **k: {})
    return root


def _prep(root: Path, base: str, paths: list[str], prefix: str, **kw) -> dict:
    return review_prep.review_prep(
        root, base=base, paths=paths, slice_prefix=prefix, plan_path=PLAN, session_id="s-replaced", **kw
    )


def test_plain_freeze_names_the_replaced_file_and_a_stored_reply_serves_it_again(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _commit(repo, {"a.txt": b"one\n", "b.txt": b"one\n", PLAN: b"---\ntitle: p\n---\n\nbody\n"}, "seed")
    (repo / "a.txt").write_bytes(LATIN1)
    (repo / "b.txt").write_bytes(b"two\n")

    reply = _prep(repo, base, ["a.txt", "b.txt"], "plain-prep")
    assert reply["error"] is None, reply
    assert reply["replaced_paths"] == ["a.txt"]
    diff = Path(reply["whole_diff_path"]).read_bytes().decode("utf-8")
    assert "+two" in diff

    def refreeze(*a, **k):
        raise AssertionError("a served reply must not freeze again")

    monkeypatch.setattr(review_prep, "freeze_diff", refreeze)
    again = _prep(repo, base, ["a.txt", "b.txt"], "plain-prep")
    assert again["error"] is None and again["replaced_paths"] == ["a.txt"]


def test_per_base_freeze_joins_diffs_and_names_the_replaced_file(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _commit(repo, {"a.txt": b"one\n", "b.txt": b"one\n", PLAN: b"---\ntitle: p\n---\n\nbody\n"}, "seed")
    peer = _commit(repo, {"b.txt": b"one\npeer\n"}, "peer edit")
    head = _commit(repo, {"a.txt": LATIN1, "b.txt": b"one\npeer\nown\n"}, "own edits")
    monkeypatch.setattr(review_prep, "_peer_bases", lambda *a, **k: {"b.txt": peer})

    reply = _prep(repo, base, ["a.txt", "b.txt"], "perbase-prep", head=head)
    assert reply["error"] is None, reply
    assert reply["replaced_paths"] == ["a.txt"]
    diff = Path(reply["whole_diff_path"]).read_bytes().decode("utf-8")
    assert "+own" in diff and "+peer" not in diff


def test_nothing_replaced_is_an_empty_list_and_an_old_stored_reply_still_serves(repo: Path) -> None:
    base = _commit(repo, {"a.txt": b"one\n", PLAN: b"---\ntitle: p\n---\n\nbody\n"}, "seed")
    (repo / "a.txt").write_bytes(b"two\n")
    first = _prep(repo, base, ["a.txt"], "clean-prep")
    assert first["error"] is None and first["replaced_paths"] == []

    sidecar = repo / first["sidecar_path"]
    text = sidecar.read_text(encoding="utf-8")
    assert "\nreplaced_paths: []\n" in text
    sidecar.write_text(text.replace("\nreplaced_paths: []\n", "\n"), encoding="utf-8")
    again = _prep(repo, base, ["a.txt"], "clean-prep")
    assert again["error"] is None and again["replaced_paths"] == []
    assert again["whole_diff_path"] == first["whole_diff_path"]


def test_partition_slices_freezing_its_own_slices_names_the_replaced_file(repo: Path) -> None:
    base = _commit(repo, {"seed.py": b"x = 1\n"}, "seed")
    rels = [f"pkg{i % 8}/sub{i % 3}/mod{i}.py" for i in range(19)]
    for i, rel in enumerate(rels):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"v = 1\n" * 29 + (b"# caf\xe9\n" if i == 4 else b"v = 2\n"))

    result = partition_slices(repo, base, rels, "part-prep")
    assert result["error"] is None
    assert result["verdict"] == "PARTITION-MANDATORY"
    assert result["replaced_paths"] == [rels[4]]
    for s in result["slices"]:
        Path(s["diff_path"]).read_bytes().decode("utf-8")
