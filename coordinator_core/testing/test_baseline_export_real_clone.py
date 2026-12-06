"""The default baseline-export run executes its runner in a real clone with a .git root."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.testing import baseline_cache as bc
from coordinator_core.testing import baseline_export as be
from coordinator_core.testing.tmp_git_repo import init_tmp_git_repo, tmp_git

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PROBE = (
    "import os, subprocess, sys;"
    "top = subprocess.run(['git', 'rev-parse', '--show-toplevel'], capture_output=True, text=True).stdout.strip();"
    "open(sys.argv[1], 'w').write(top + '\\n' + str(os.path.exists('.git')))"
)


@pytest.fixture(autouse=True)
def _settings_home(tmp_path, monkeypatch):
    home = tmp_path / "settings-home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    init_tmp_git_repo(root)
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    tmp_git(root, "add", "a.txt")
    tmp_git(root, "commit", "-q", "-m", "second")
    return Path(os.path.realpath(root))


def _run(repo, monkeypatch, capsys, argv):
    monkeypatch.chdir(repo)
    code = be.main(argv)
    out = capsys.readouterr().out.strip().splitlines()
    return code, json.loads(out[-1])["baseline_export"]


def _sha(repo):
    return tmp_git(repo, "rev-parse", "HEAD").stdout.strip()


def test_default_run_executes_the_runner_in_a_real_clone(repo, monkeypatch, capsys, tmp_path):
    out = tmp_path / "probe.txt"
    sha = _sha(repo)
    code, res = _run(repo, monkeypatch, capsys, ["--sha", sha, "--", sys.executable, "-c", _PROBE, str(out)])
    assert code == be.EXIT_OK and res["export"] == "ok" and res["runner_exit"] == 0
    toplevel, has_git = out.read_text(encoding="utf-8").splitlines()
    entry = bc.entry_path(str(repo), sha)
    assert os.path.realpath(toplevel) == os.path.realpath(entry)
    assert has_git == "True"


def test_shallow_export_reuses_cache_for_remote_tracking_only_commit(repo, monkeypatch, capsys, tmp_path):
    branch = tmp_git(repo, "branch", "--show-current").stdout.strip()
    tmp_git(repo, "checkout", "--detach")
    (repo / "a.txt").write_text("candidate\n", encoding="utf-8")
    tmp_git(repo, "commit", "-qam", "candidate")
    candidate = _sha(repo)
    shallow = tmp_path / "shallow"
    shallow.mkdir()
    tmp_git(shallow, "init")
    tmp_git(shallow, "fetch", "--depth=1", str(repo), branch)
    tmp_git(shallow, "checkout", "-b", branch, "FETCH_HEAD")
    tmp_git(shallow, "fetch", "--depth=1", str(repo), f"{candidate}:refs/remotes/origin/candidate")
    assert _sha(shallow) != candidate
    argv = ["--sha", candidate, "--", sys.executable, "-c",
            "from pathlib import Path; assert Path('a.txt').read_text() == 'candidate\\n'"]
    code, result = _run(shallow, monkeypatch, capsys, argv)
    assert code == be.EXIT_OK and result["runner_exit"] == 0
    entry = bc.entry_path(str(shallow.resolve()), candidate)
    assert _sha(entry) == candidate
    assert tmp_git(entry, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"

    monkeypatch.setattr(be, "clone_tree", lambda *_: pytest.fail("shallow cache entry rebuilt"))
    assert _run(shallow, monkeypatch, capsys, argv)[0] == be.EXIT_OK


def test_a_git_less_tree_exits_3_and_never_spawns_the_runner(repo, monkeypatch, capsys, tmp_path):
    marker = tmp_path / "ran"

    def archive_like(toplevel, sha40, root):
        (Path(root) / "a.txt").write_text("one\n", encoding="utf-8")

    monkeypatch.setattr(be, "clone_tree", archive_like)
    code, res = _run(
        repo, monkeypatch, capsys,
        ["--sha", _sha(repo), "--", sys.executable, "-c", "open(__import__('sys').argv[1], 'w')", str(marker)],
    )
    assert code == be.EXIT_EXPORT_FAILED
    assert res["export"] == "failed" and ".git" in res["why"]
    assert not marker.exists()


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def shallow_source(repo, tmp_path):
    _git(repo, "checkout", "-q", "-b", "cand")
    (repo / "cand.txt").write_text("candidate\n", encoding="utf-8")
    _git(repo, "add", "cand.txt")
    _git(repo, "commit", "-q", "-m", "candidate")
    cand = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    src = tmp_path / "shallow-src"
    _git(tmp_path, "clone", "-q", "--depth=1", "--no-tags", "--branch", "main", repo.as_uri(), str(src))
    _git(src, "fetch", "-q", "--depth=1", "--no-tags", "origin", "+refs/heads/cand:refs/remotes/origin/cand")
    _git(src, "config", "user.email", "t@agent-klabauter.test")
    _git(src, "config", "user.name", "t")
    return Path(os.path.realpath(src)), cand


def test_a_shallow_source_exports_a_sha_only_on_a_remote_tracking_ref(shallow_source, monkeypatch, capsys, tmp_path):
    src, cand = shallow_source
    out = tmp_path / "probe.txt"
    probe = "import sys, pathlib; open(sys.argv[1], 'w').write(str(pathlib.Path('cand.txt').read_text()))"
    code, res = _run(src, monkeypatch, capsys, ["--sha", cand, "--", sys.executable, "-c", probe, str(out)])
    assert code == be.EXIT_OK and res["export"] == "ok" and res["runner_exit"] == 0
    assert out.read_text(encoding="utf-8") == "candidate\n"


def test_an_unfetchable_sha_raises_export_error_naming_it(shallow_source, tmp_path):
    src, _ = shallow_source
    missing = "f" * 40
    root = tmp_path / "export"
    root.mkdir()
    with pytest.raises(be.ExportError, match=f"fetch of {missing}"):
        be.clone_tree(str(src), missing, root)


def test_a_present_object_spawns_only_clone_and_checkout(repo, monkeypatch, tmp_path):
    calls = []
    real = be._git_checked
    monkeypatch.setattr(be, "_git_checked", lambda args, cwd, what: (calls.append(args[0]), real(args, cwd, what))[1])
    root = tmp_path / "export"
    root.mkdir()
    be.clone_tree(str(repo), _sha(repo), root)
    assert calls == ["clone", "checkout"]
