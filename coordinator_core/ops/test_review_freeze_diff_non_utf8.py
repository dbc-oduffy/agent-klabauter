"""review.freeze_diff over non-UTF-8 files, exclusion pathspecs and typed batch git failures."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

import coordinator_core.ops.review_freeze_diff as review_freeze_diff
from coordinator_core.testing import git_setup
from coordinator_core.git.run import GitResult
from coordinator_core.ops.review_freeze_diff import FreezeGitError, freeze_diff, freeze_diffs_batch

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

LATIN1 = b"caf\xe9 au lait\nna\xefve\n"
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    return repo


def _commit(repo: Path, files: dict[str, bytes], message: str) -> str:
    for rel, data in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _sections(diff: str) -> dict[str, str]:
    parts = re.split(r"(?m)^(?=diff --git )", diff)
    return {p.split("\n", 1)[0].split(" b/", 1)[1]: p for p in parts if p.startswith("diff --git ")}


def _assert_hunk_counts_match_headers(section: str) -> None:
    lines = section.split("\n")
    i = 0
    while i < len(lines):
        m = _HUNK.match(lines[i])
        if m is None:
            i += 1
            continue
        old, new = int(m.group(1) or 1), int(m.group(2) or 1)
        i += 1
        while (old > 0 or new > 0) and i < len(lines):
            tag = lines[i][:1]
            if tag == " ":
                old, new = old - 1, new - 1
            elif tag == "-":
                old -= 1
            elif tag == "+":
                new -= 1
            i += 1
        assert old == 0 and new == 0, section


def _read(result: dict) -> str:
    return Path(result["diff_path"]).read_bytes().decode("utf-8")


def test_range_with_latin1_file_beside_utf8_change_freezes_and_names_the_file(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = _commit(repo, {"seed.txt": b"seed\n"}, "base")
    _commit(repo, {"code.py": "def f():\n    return 'é'\n".encode("utf-8"), "data/legacy.txt": LATIN1}, "both")
    out = freeze_diff(repo, f"{base}..HEAD", "mixed")
    assert out["error"] is None, out
    assert out["replaced_paths"] == ["data/legacy.txt"]
    text = _read(out)
    sections = _sections(text)
    assert "\ufffd" in sections["data/legacy.txt"]
    assert "\ufffd" not in sections["code.py"] and "return 'é'" in sections["code.py"]
    for section in sections.values():
        _assert_hunk_counts_match_headers(section)
    only_code = freeze_diff(repo, f"{base}..HEAD", "code-only", ["code.py"])
    assert only_code["replaced_paths"] == []
    assert _sections(_read(only_code))["code.py"] == sections["code.py"]


def test_ordinary_freeze_and_real_replacement_character_name_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = _commit(repo, {"seed.txt": b"seed\n"}, "base")
    _commit(repo, {"real.txt": "already \ufffd here\n".encode("utf-8")}, "fffd")
    out = freeze_diff(repo, f"{base}..HEAD", "fffd")
    assert out["error"] is None and out["replaced_paths"] == []


def test_batch_names_the_file_only_in_the_request_that_holds_it(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = _commit(repo, {"seed.txt": b"seed\n"}, "base")
    mid = _commit(repo, {"code.py": b"x = 1\n"}, "code")
    head = _commit(repo, {"legacy.txt": LATIN1}, "latin")
    results = freeze_diffs_batch(repo, [
        {"slice_id": "b-code", "range": f"{base}..{mid}"},
        {"slice_id": "b-latin", "range": f"{mid}..{head}"},
    ])
    assert [r["error"] for r in results] == [None, None], results
    assert results[0]["replaced_paths"] == []
    assert results[1]["replaced_paths"] == ["legacy.txt"]
    assert "x = 1" in _read(results[0]) and "\ufffd" not in _read(results[0])
    _assert_hunk_counts_match_headers(_read(results[1]))


def test_worktree_untracked_latin1_file_freezes_and_is_named(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = _commit(repo, {"seed.txt": b"seed\n"}, "base")
    (repo / "new_latin.txt").write_bytes(LATIN1)
    out = freeze_diff(repo, base, "wt", ["new_latin.txt"], worktree=True)
    assert out["error"] is None, out
    assert out["replaced_paths"] == ["new_latin.txt"]
    text = _read(out)
    assert "@@ -0,0 +1,2 @@" in text and "\ufffd" in text
    assert freeze_diff(repo, base, "wt", ["new_latin.txt"], worktree=True)["error"] is None


def test_worktree_tracked_latin1_change_is_named(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = _commit(repo, {"t.txt": b"one\n"}, "base")
    (repo / "t.txt").write_bytes(b"one\n" + LATIN1)
    out = freeze_diff(repo, base, "wt-tracked", ["t.txt"], worktree=True)
    assert out["replaced_paths"] == ["t.txt"]
    _assert_hunk_counts_match_headers(_read(out))


def test_error_reply_carries_no_replaced_paths(tmp_path: Path) -> None:
    out = freeze_diff(_repo(tmp_path), "", "x")
    assert out["error"] and out["replaced_paths"] is None


def _state_and_code_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = _repo(tmp_path)
    base = _commit(repo, {"seed.txt": b"seed\n"}, "base")
    head = _commit(repo, {"state/rec.txt": LATIN1, "src/code.py": b"y = 2\n"}, "both")
    return repo, base, head


def test_exclude_pathspec_drops_the_tree_for_a_single_range(tmp_path: Path) -> None:
    repo, base, head = _state_and_code_repo(tmp_path)
    out = freeze_diff(repo, f"{base}..{head}", "ex-single", [":(exclude)state/"])
    assert out["error"] is None, out
    sections = _sections(_read(out))
    assert list(sections) == ["src/code.py"]
    assert out["replaced_paths"] == []
    plain = freeze_diff(repo, f"{base}..{head}", "ex-plain")
    assert set(_sections(_read(plain))) == {"src/code.py", "state/rec.txt"}
    assert plain["replaced_paths"] == ["state/rec.txt"]


def test_exclude_pathspec_drops_the_tree_for_a_batch(tmp_path: Path) -> None:
    repo, base, head = _state_and_code_repo(tmp_path)
    results = freeze_diffs_batch(repo, [
        {"slice_id": "ex-b1", "range": f"{base}..{head}", "paths": [":(exclude)state/"]},
        {"slice_id": "ex-b2", "range": f"{base}..{head}", "paths": [":(exclude)state/"]},
    ])
    for r in results:
        assert r["error"] is None, r
        assert list(_sections(_read(r))) == ["src/code.py"]
        assert r["replaced_paths"] == []


def test_batch_timeout_names_cause_and_exit_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    base = _commit(repo, {"seed.txt": b"seed\n"}, "base")
    head = _commit(repo, {"a.txt": b"a\n"}, "a")
    real = review_freeze_diff.run_git

    def timing_out(args, **kw):
        if "diff-tree" in args:
            return GitResult(returncode=-1, stdout="", stderr="", timed_out=True)
        return real(args, **kw)

    monkeypatch.setattr(review_freeze_diff, "run_git", timing_out)
    with pytest.raises(FreezeGitError) as exc:
        freeze_diff(repo, f"{base}..{head}", "slow")
    assert exc.value.cause == "timeout" and exc.value.returncode == -1
    assert "cause timeout" in str(exc.value) and "exit -1" in str(exc.value) and "(no stderr)" in str(exc.value)


def test_batch_rev_parse_failure_is_typed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _commit(repo, {"seed.txt": b"seed\n"}, "base")
    with pytest.raises(FreezeGitError) as exc:
        freeze_diff(repo, "nosuchrev..HEAD", "bad")
    assert exc.value.cause == "exit" and "cause exit" in str(exc.value)
