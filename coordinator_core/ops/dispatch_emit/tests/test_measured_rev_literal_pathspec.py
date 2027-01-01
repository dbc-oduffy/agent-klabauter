import subprocess

import pytest

from coordinator_core.git import commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import measured_rev as mr

_ROUTE = "src/app/(ddct)/ddct/e/[type]/[id]/page.tsx"


def _git(root, *args):
    return git_setup.run(["git", *args], cwd=root, check=True, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "keep.txt").write_text("keep\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_a_literal_pathspec_naming_a_bracketed_route_file_is_measured(repo):
    page = repo / _ROUTE
    page.parent.mkdir(parents=True)
    page.write_text("export default function Page() {}\n")
    out = mr.measured_rev("run-1", [":(literal)" + _ROUTE], repo_root=repo)
    assert out["paths"] == [_ROUTE]
    assert out["sha"] and commit._checkin_blob_sha_read(repo, _ROUTE)


def test_a_bracketed_path_with_no_file_and_no_literal_prefix_still_refuses_as_a_glob(repo):
    with pytest.raises(mr.MeasuredRevRefused, match="looks like a glob"):
        mr.measured_rev("run-1", ["src/[missing]/page.tsx"], repo_root=repo)
