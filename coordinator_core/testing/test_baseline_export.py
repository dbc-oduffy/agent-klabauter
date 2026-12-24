"""Behavior of baseline_export: it resolves a sha and refuses; it builds no tree and spawns no runner."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.testing import baseline_export as be
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ENGINE_ROOT = Path(__file__).resolve().parents[2]
_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _git(repo, *args):
    return git_setup.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=repo, check=True, capture_output=True, text=True, **_NO_CONSOLE,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    _git(root, "init", "-q", ".")
    (root / "a.txt").write_text("one\n")
    (root / "pkg" / "b.txt").write_text("bee\n")
    _git(root, "add", "a.txt", "pkg/b.txt")
    _git(root, "commit", "-q", "-m", "first")
    (root / "a.txt").write_text("two\n")
    _git(root, "commit", "-q", "-am", "second")
    return Path(os.path.realpath(root))


def _base(repo):
    return _git(repo, "rev-parse", "HEAD~1")


def _run(repo, argv, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    code = be.main(argv)
    cap = capsys.readouterr()
    last = cap.out.strip().splitlines()[-1] if cap.out.strip() else ""
    result = json.loads(last)["baseline_export"] if last.startswith("{") else None
    return code, result, cap.err


def _scratch_names(repo):
    scratch = repo / "scratch"
    return sorted(p.name for p in scratch.iterdir()) if scratch.is_dir() else []


def _py(code, *args):
    return ["--", sys.executable, "-c", code, *args]


def test_a_resolvable_sha_is_refused_with_no_tree_and_no_runner(repo, monkeypatch, capsys, tmp_path):
    sha = _base(repo)
    marker = tmp_path / "ran"
    code, res, err = _run(repo, ["--sha", sha[:8], *_py("import sys; open(sys.argv[1], 'w')", str(marker))], monkeypatch, capsys)
    assert code == be.EXIT_REFUSED == 5
    assert res == {"sha": sha, "export": "refused", "why": be.NO_SECOND_TREE, "runner_exit": None, "removed": True}
    assert "working tree" in err
    assert not marker.exists() and _scratch_names(repo) == []


def test_a_link_run_is_refused_the_same_way(repo, monkeypatch, capsys):
    (repo / "node_modules").mkdir()
    code, res, _ = _run(repo, ["--sha", _base(repo), "--link", "node_modules", *_py("pass")], monkeypatch, capsys)
    assert code == be.EXIT_REFUSED and res["export"] == "refused" and _scratch_names(repo) == []


@pytest.mark.parametrize("sha", ["zzzz", "0123abcd", "abc"])
def test_bad_sha_exits_3_and_leaves_no_directory(repo, monkeypatch, capsys, sha):
    code, res, _ = _run(repo, ["--sha", sha, *_py("pass")], monkeypatch, capsys)
    assert code == be.EXIT_EXPORT_FAILED
    assert res["export"] == "failed" and res["why"] and res["runner_exit"] is None and res["sha"] == sha
    assert _scratch_names(repo) == []


def test_non_hex_sha_spawns_no_git(repo, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(be, "_git_popen", lambda *a, **k: calls.append(a) or pytest.fail("git spawned"))
    code, _, _ = _run(repo, ["--sha", "main", *_py("pass")], monkeypatch, capsys)
    assert code == be.EXIT_EXPORT_FAILED and calls == []


def test_a_refusal_costs_one_rev_parse_and_no_clone_or_checkout(repo, monkeypatch, capsys):
    real = be._git_popen
    seen = []

    def counting(args, cwd, **kw):
        seen.append(args[0])
        return real(args, cwd, **kw)

    monkeypatch.setattr(be, "_git_popen", counting)
    code, _, _ = _run(repo, ["--sha", _base(repo), *_py("pass")], monkeypatch, capsys)
    assert code == be.EXIT_REFUSED and seen == ["rev-parse"]


def test_no_ref_index_or_head_write(repo, monkeypatch, capsys):
    def snap():
        return (
            (repo / ".git" / "HEAD").read_bytes(),
            (repo / ".git" / "index").read_bytes(),
            _git(repo, "for-each-ref"),
        )

    before = snap()
    _run(repo, ["--sha", _base(repo), *_py("pass")], monkeypatch, capsys)
    assert snap() == before


def test_the_module_exposes_no_tree_builder():
    assert not hasattr(be, "clone_tree") and not hasattr(be, "resolve_runner")


def test_runs_as_a_module_process(repo):
    env = {**os.environ, "PYTHONPATH": str(ENGINE_ROOT)}
    done = subprocess.run(
        [sys.executable, "-m", "coordinator_core.testing.baseline_export", "--sha", _base(repo), *_py("pass")],
        cwd=repo, env=env, capture_output=True, text=True, **_NO_CONSOLE,
    )
    assert done.returncode == be.EXIT_REFUSED
    assert json.loads(done.stdout.strip().splitlines()[-1])["baseline_export"]["export"] == "refused"
    assert _scratch_names(repo) == []


def test_dead_pid_trees_are_reaped_and_live_ones_kept(repo, monkeypatch, capsys):
    dead = subprocess.Popen([sys.executable, "-c", "pass"], **_NO_CONSOLE)
    dead.wait()
    scratch = repo / "scratch"
    orphan = scratch / f"{be.ROOT_PREFIX}abcdef12-{dead.pid}"
    live = scratch / f"{be.ROOT_PREFIX}abcdef12-{os.getppid()}"
    other = scratch / "keep-me"
    for d in (orphan, live, other):
        (d / "sub").mkdir(parents=True)
        (d / "sub" / "f.txt").write_text("x")
    code, _, _ = _run(repo, ["--sha", _base(repo), *_py("pass")], monkeypatch, capsys)
    assert code == be.EXIT_REFUSED
    assert not orphan.exists() and live.exists() and other.exists()


def test_link_links_a_directory_and_remove_unlinks_it_without_following(tmp_path):
    src = tmp_path / "src"
    (src / "node_modules" / "dep").mkdir(parents=True)
    (src / "node_modules" / "dep" / "index.js").write_text("module.exports = 1\n")
    root = tmp_path / "root"
    root.mkdir()
    try:
        be.link(str(src), root, ("node_modules",))
    except be.ExportError as exc:
        pytest.skip(f"link privilege not held: {exc}")
    assert (root / "node_modules" / "dep" / "index.js").read_text() == "module.exports = 1\n"
    assert be.remove(root) is True
    assert (src / "node_modules" / "dep" / "index.js").read_text() == "module.exports = 1\n"


def test_link_to_missing_target_raises(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(be.ExportError, match="nope"):
        be.link(str(tmp_path), root, ("nope",))


def test_remove_tree_does_not_follow_links(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("k")
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ro.txt").write_text("r")
    os.chmod(root / "sub" / "ro.txt", 0o444)
    try:
        os.symlink(target, root / "sub" / "lnk", target_is_directory=True)
        os.symlink(target / "keep.txt", root / "flnk")
    except OSError as exc:
        pytest.skip(f"symlink privilege not held: {exc}")
    assert be.remove(root) is True
    assert (target / "keep.txt").read_text() == "k"


def test_require_git_root_refuses_a_git_less_tree(tmp_path):
    (tmp_path / "x.txt").write_text("x")
    with pytest.raises(be.ExportError, match="gate tree has no .git"):
        be.require_git_root(tmp_path)
    (tmp_path / ".git").mkdir()
    be.require_git_root(tmp_path)


def test_export_env_lets_a_child_import_coordinator_core_from_an_export_without_it(tmp_path):
    export = tmp_path / "export"
    export.mkdir()
    env = be.export_env(export, {"PYTHONPATH": "keep-me"})
    assert env["PYTHONPATH"].split(os.pathsep) == [str(ENGINE_ROOT), "keep-me"]
    probe = "import coordinator_core, pathlib; print(pathlib.Path(coordinator_core.__file__).resolve().parent.parent)"
    out = subprocess.run(
        [sys.executable, "-c", probe], cwd=export, env=env, capture_output=True, text=True, **_NO_CONSOLE
    )
    assert out.returncode == 0, out.stderr
    assert Path(out.stdout.strip()) == ENGINE_ROOT


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_removing_a_tree_leaves_the_mode_of_a_hardlinked_live_file(tmp_path):
    from coordinator_core.testing import baseline_cache as bc

    live = tmp_path / "live.py"
    live.write_text("x = 1\n", encoding="utf-8")
    live.chmod(0o644)
    tree = tmp_path / "tree"
    tree.mkdir()
    os.link(live, tree / "live.py")
    (tree / "sealed").write_text("s", encoding="utf-8")
    (tree / "sealed").chmod(0o444)

    assert bc._unseal_and_remove(tree)

    assert live.stat().st_mode & 0o777 == 0o644
