"""Behavior of baseline_export's run path against throwaway repos built under tmp_path."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.testing import baseline_export as be

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ENGINE_ROOT = Path(__file__).resolve().parents[2]
_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="POSIX process-group semantics")


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=repo, check=True, capture_output=True, text=True, **_NO_CONSOLE,
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _slots_home(tmp_path, monkeypatch):
    home = tmp_path / "settings-home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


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
    root = Path(os.path.realpath(root))
    return root


def _base(repo):
    return _git(repo, "rev-parse", "HEAD~1")


def _run(repo, argv, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    code = be.main(argv)
    cap = capsys.readouterr()
    last = cap.out.strip().splitlines()[-1] if cap.out.strip() else ""
    result = json.loads(last)["baseline_export"] if last.startswith("{") else None
    return code, result, cap.err


def _exports(repo):
    scratch = repo / "scratch"
    return [p.name for p in scratch.iterdir() if p.name.startswith(be.ROOT_PREFIX)] if scratch.is_dir() else []


def _py(code, *args):
    return ["--", sys.executable, "-c", code, *args]


def test_green_and_red_runner(repo, monkeypatch, capsys):
    sha = _base(repo)
    code, res, _ = _run(repo, ["--sha", sha[:8], *_py("import sys; sys.exit(0)")], monkeypatch, capsys)
    assert code == 0
    assert res == {"sha": sha, "export": "ok", "why": None, "runner_exit": 0, "removed": True}
    code, res, _ = _run(repo, ["--sha", sha, *_py("import sys; sys.exit(7)")], monkeypatch, capsys)
    assert code == 0 and res["runner_exit"] == 7 and res["removed"] is True
    assert _exports(repo) == []


def test_export_holds_base_content_in_counterpart_cwd(repo, monkeypatch, capsys, tmp_path):
    out = tmp_path / "seen.json"
    probe = (
        "import json, os, sys\n"
        "json.dump({'cwd': os.getcwd(), 'a': open('../a.txt').read(), 'b': open('b.txt').read()}, open(sys.argv[1], 'w'))\n"
    )
    monkeypatch.chdir(repo / "pkg")
    code = be.main(["--sha", _base(repo), *_py(probe, str(out))])
    capsys.readouterr()
    assert code == 0
    seen = json.loads(out.read_text())
    assert seen["a"] == "one\n" and seen["b"] == "bee\n"
    parts = Path(seen["cwd"]).parts
    assert parts[-1] == "pkg" and parts[-3] == "baseline-cache" and parts[-2] == _base(repo)
    assert _exports(repo) == []


@pytest.mark.parametrize("sha", ["zzzz", "0123abcd", "abc"])
def test_bad_sha_exits_3_and_leaves_no_directory(repo, monkeypatch, capsys, sha):
    code, res, err = _run(repo, ["--sha", sha, *_py("pass")], monkeypatch, capsys)
    assert code == be.EXIT_EXPORT_FAILED
    assert res["export"] == "failed" and res["why"] and res["runner_exit"] is None and res["sha"] == sha
    assert _exports(repo) == []


def test_non_hex_sha_spawns_no_git(repo, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(be, "_git_popen", lambda *a, **k: calls.append(a) or pytest.fail("git spawned"))
    code, _, _ = _run(repo, ["--sha", "main", *_py("pass")], monkeypatch, capsys)
    assert code == be.EXIT_EXPORT_FAILED and calls == []


def _count_spawns(monkeypatch):
    real = be._git_popen
    seen = []

    def counting(args, cwd, **kw):
        seen.append(args[0] if args[0] != "--no-optional-locks" else args[1])
        return real(args, cwd, **kw)

    monkeypatch.setattr(be, "_git_popen", counting)
    return seen


def test_a_miss_is_three_git_spawns_and_a_hit_is_one(repo, monkeypatch, capsys):
    seen = _count_spawns(monkeypatch)
    code, res, _ = _run(repo, ["--sha", _base(repo), *_py("pass")], monkeypatch, capsys)
    assert code == 0 and res["export"] == "ok"
    assert seen == ["rev-parse", "clone", "checkout"]
    seen.clear()
    code, res, _ = _run(repo, ["--sha", _base(repo), *_py("pass")], monkeypatch, capsys)
    assert code == 0 and res["export"] == "ok" and res["removed"] is True
    assert seen == ["rev-parse"]


def test_link_run_builds_a_clone_every_time_in_a_per_pid_root(repo, monkeypatch, capsys, tmp_path):
    (repo / "node_modules").mkdir()
    seen = _count_spawns(monkeypatch)
    out = tmp_path / "cwd.txt"
    probe = "import os, sys; open(sys.argv[1], 'w').write(os.getcwd())"
    for _ in range(2):
        code, res, _ = _run(repo, ["--sha", _base(repo), "--link", "node_modules", *_py(probe, str(out))], monkeypatch, capsys)
        assert code == 0 and res["removed"] is True
        assert Path(out.read_text()).parent.name == "scratch" and Path(out.read_text()).name.startswith(be.ROOT_PREFIX)
    assert seen == ["rev-parse", "clone", "checkout", "rev-parse", "clone", "checkout"]
    assert _exports(repo) == [] and not (repo / "scratch" / "baseline-cache").exists()


def test_runner_in_the_cache_entry_gets_write_redirects_and_read_only_files(repo, monkeypatch, capsys, tmp_path):
    out = tmp_path / "env.json"
    probe = (
        "import json, os, sys\n"
        "try:\n"
        "    open('a.txt', 'w')\n"
        "    refused = False\n"
        "except PermissionError:\n"
        "    refused = True\n"
        "json.dump({'bc': os.environ.get('PYTHONDONTWRITEBYTECODE'), 'opts': os.environ.get('PYTEST_ADDOPTS'),"
        " 'refused': refused}, open(sys.argv[1], 'w'))\n"
    )
    monkeypatch.setenv("PYTEST_ADDOPTS", "-q")
    code, _, _ = _run(repo, ["--sha", _base(repo), *_py(probe, str(out))], monkeypatch, capsys)
    assert code == 0
    seen = json.loads(out.read_text())
    assert seen["bc"] == "1" and seen["opts"] == "-q -p no:cacheprovider" and seen["refused"] is True


def test_a_run_that_adds_a_file_deep_in_the_entry_evicts_it(repo, monkeypatch, capsys, tmp_path):
    sha = _base(repo)
    seen = _count_spawns(monkeypatch)
    entry = repo / "scratch" / "baseline-cache" / sha
    code, _, _ = _run(repo, ["--sha", sha, *_py("open('pkg/new.txt', 'w').write('x')")], monkeypatch, capsys)
    assert code == 0
    assert not entry.exists()
    seen.clear()
    code, _, _ = _run(repo, ["--sha", sha, *_py("pass")], monkeypatch, capsys)
    assert code == 0 and seen == ["rev-parse", "clone", "checkout"] and entry.is_dir()


def _break_clone(monkeypatch):
    def boom(*a, **k):
        raise be.ExportError("stream broke")

    from coordinator_core.testing import baseline_cache as bc

    monkeypatch.setattr(be, "clone_tree", boom)
    monkeypatch.setattr(bc, "_take_donor", lambda root, sha40, partial: False, raising=False)


def test_clone_failure_exits_3_without_spawning_runner(repo, monkeypatch, capsys, tmp_path):
    marker = tmp_path / "ran"
    _break_clone(monkeypatch)
    code, res, _ = _run(repo, ["--sha", _base(repo), *_py("import sys; open(sys.argv[1], 'w')", str(marker))], monkeypatch, capsys)
    assert code == be.EXIT_EXPORT_FAILED
    assert res["export"] == "failed" and res["removed"] is True and "stream broke" in res["why"]
    assert not marker.exists() and _exports(repo) == []


def test_removal_failure_exits_4_naming_the_path(repo, monkeypatch, capsys):
    (repo / "node_modules").mkdir()
    monkeypatch.setattr(be, "_remove_tree", lambda root: None)
    code, res, err = _run(repo, ["--sha", _base(repo), "--link", "node_modules", *_py("pass")], monkeypatch, capsys)
    left = [repo / "scratch" / n for n in _exports(repo)]
    try:
        assert code == be.EXIT_REMOVAL_FAILED
        assert len(left) == 1 and str(left[0]) in err
        assert res["removed"] is False
    finally:
        for p in left:
            shutil.rmtree(p, ignore_errors=True)


def test_removal_failure_after_export_failure_is_still_exit_4(repo, monkeypatch, capsys):
    (repo / "node_modules").mkdir()
    _break_clone(monkeypatch)
    monkeypatch.setattr(be, "_remove_tree", lambda root: None)
    code, res, err = _run(repo, ["--sha", _base(repo), "--link", "node_modules", *_py("pass")], monkeypatch, capsys)
    left = [repo / "scratch" / n for n in _exports(repo)]
    try:
        assert code == be.EXIT_REMOVAL_FAILED and res["export"] == "failed" and str(left[0]) in err
    finally:
        for p in left:
            shutil.rmtree(p, ignore_errors=True)


def test_existing_root_is_refused_and_untouched(repo, monkeypatch, capsys):
    sha = _base(repo)
    root = be.export_root(repo, sha, os.getpid())
    root.mkdir(parents=True)
    (root / "keep.txt").write_text("x")
    (repo / "node_modules").mkdir()
    code, res, _ = _run(repo, ["--sha", sha, "--link", "node_modules", *_py("pass")], monkeypatch, capsys)
    assert code == be.EXIT_EXPORT_FAILED and res["export"] == "failed"
    assert (root / "keep.txt").read_text() == "x"


def test_unspawnable_runner_is_export_ok(repo, monkeypatch, capsys):
    code, res, _ = _run(repo, ["--sha", _base(repo), "--", "definitely-not-a-program-xyz"], monkeypatch, capsys)
    assert code == 0
    assert res["export"] == "ok" and res["runner_exit"] is None and res["removed"] is True
    assert "definitely-not-a-program-xyz" in res["why"]
    assert _exports(repo) == []


def test_unresolvable_interpreter_name_resolves_to_the_pinned_test_python(repo, monkeypatch, capsys):
    from coordinator_core import pyresolve

    monkeypatch.setattr(pyresolve, "pytest_python", lambda root: sys.executable)
    code, res, _ = _run(repo, ["--sha", _base(repo), "--", "python9.99", "-c", "raise SystemExit(7)"],
                        monkeypatch, capsys)
    assert code == 0 and res["export"] == "ok" and res["runner_exit"] == 7 and res["why"] is None


def test_a_foreign_repo_without_a_pin_or_path_pytest_runs_no_runner_and_reports_the_defect_as_why(repo, monkeypatch, capsys):
    from coordinator_core.ops.dispatch_emit import interpreter_pin

    monkeypatch.setattr(interpreter_pin, "_path_python", lambda name: None)
    code, res, err = _run(repo, ["--sha", _base(repo), "--", "python9.99", "-c", "raise SystemExit(7)"], monkeypatch, capsys)
    assert res["runner_exit"] is None and res["removed"] is True
    assert "interpreter-pin-defect" in res["why"] and "targeted_test_python" in res["why"]
    assert "interpreter-pin-defect" in err
    assert _exports(repo) == []


def test_runner_resolution_tries_cwd_relative_path_then_path_then_pin(tmp_path, monkeypatch):
    exe = tmp_path / "bin" / "tool.exe"
    exe.parent.mkdir()
    exe.write_text("x")
    other = tmp_path / "other"
    other.mkdir()
    assert be.resolve_runner(("bin/tool.exe", "a"), tmp_path, other, tmp_path) == (str(exe), "a")
    assert be.resolve_runner(("bin/tool.exe",), other, other, tmp_path) == ("bin/tool.exe",)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "/found/" + name)
    assert be.resolve_runner(("tool",), tmp_path, tmp_path, tmp_path) == ("/found/tool",)


def test_unresolvable_non_interpreter_runner_stays_reported_unspawned(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda *a, **k: None)
    assert be.resolve_runner(("no-such-tool-xyz", "1"), tmp_path, tmp_path, tmp_path) == ("no-such-tool-xyz", "1")


def test_link_is_visible_to_runner_and_removed_as_a_link(repo, monkeypatch, capsys, tmp_path):
    nm = repo / "node_modules"
    (nm / "dep").mkdir(parents=True)
    (nm / "dep" / "index.js").write_text("module.exports = 1\n")
    out = tmp_path / "link.json"
    probe = (
        "import json, os, sys\n"
        "json.dump({'islink': os.path.islink('node_modules') or os.path.isdir('node_modules'),"
        " 'body': open('node_modules/dep/index.js').read()}, open(sys.argv[1], 'w'))\n"
    )
    code, res, _ = _run(repo, ["--sha", _base(repo), "--link", "node_modules", *_py(probe, str(out))], monkeypatch, capsys)
    assert code == 0 and res["removed"] is True
    seen = json.loads(out.read_text())
    assert seen == {"islink": True, "body": "module.exports = 1\n"}
    assert (nm / "dep" / "index.js").read_text() == "module.exports = 1\n"
    assert _exports(repo) == []


def test_link_to_missing_target_exits_3(repo, monkeypatch, capsys):
    code, res, _ = _run(repo, ["--sha", _base(repo), "--link", "nope", *_py("pass")], monkeypatch, capsys)
    assert code == be.EXIT_EXPORT_FAILED and "nope" in res["why"] and _exports(repo) == []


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


def test_no_ref_index_or_head_write(repo, monkeypatch, capsys):
    def snap():
        return (
            (repo / ".git" / "HEAD").read_bytes(),
            (repo / ".git" / "index").read_bytes(),
            _git(repo, "for-each-ref"),
        )

    before = snap()
    code, _, _ = _run(repo, ["--sha", _base(repo), *_py("pass")], monkeypatch, capsys)
    assert code == 0
    assert snap() == before


@POSIX_ONLY
def test_sigterm_runs_the_finally_and_kills_the_group(repo, tmp_path):
    (repo / "node_modules").mkdir()
    pidfile = tmp_path / "grandchild.pid"
    runner = (
        "import subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "open(sys.argv[1], 'w').write(str(g.pid))\n"
        "time.sleep(60)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(ENGINE_ROOT)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "coordinator_core.testing.baseline_export", "--sha", _base(repo), "--link", "node_modules", *_py(runner, str(pidfile))],
        cwd=repo, env=env, stdout=subprocess.PIPE, text=True, **_NO_CONSOLE,
    )
    try:
        deadline = time.monotonic() + 20
        while not pidfile.exists() or not pidfile.read_text():
            assert time.monotonic() < deadline and proc.poll() is None, "runner never started"
            time.sleep(0.05)
        grandchild = int(pidfile.read_text())
        assert len(_exports(repo)) == 1
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 128 + signal.SIGTERM
    result = json.loads(out.strip().splitlines()[-1])["baseline_export"]
    assert result["removed"] is True and result["why"] == "interrupted: SIGTERM"
    assert _exports(repo) == []
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(grandchild, signal.SIGKILL)
        pytest.fail("grandchild outlived the CLI")


def test_clone_tree_builds_a_real_detached_clone_at_the_sha(repo, tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    sha = _git(repo, "rev-parse", "HEAD~1")
    be.clone_tree(str(repo), sha, root)
    be.require_git_root(root)
    assert (root / "a.txt").read_text() == "one\n"
    assert (root / "pkg" / "b.txt").read_text() == "bee\n"
    assert Path(os.path.realpath(_git(root, "rev-parse", "--show-toplevel"))) == Path(os.path.realpath(root))
    assert _git(root, "rev-parse", "HEAD") == sha
    assert _git(root, "status", "--porcelain") == ""


def test_clone_tree_never_checks_out_data_dirs_and_links_read_clean(repo, tmp_path):
    (repo / "state").mkdir()
    (repo / "state" / "row.yaml").write_text("at-base\n")
    _git(repo, "add", "state/row.yaml")
    _git(repo, "commit", "-q", "-m", "state")
    root = tmp_path / "out"
    root.mkdir()
    be.clone_tree(str(repo), _git(repo, "rev-parse", "HEAD"), root)
    assert not (root / "state").exists() and (root / "a.txt").exists()
    be.link(str(repo), root, ("state",))
    assert (root / "state" / "row.yaml").read_text() == "at-base\n"
    assert _git(root, "status", "--porcelain") == ""
    assert be.remove(root) is True
    assert (repo / "state" / "row.yaml").read_text() == "at-base\n"


def test_clone_tree_failure_names_gits_stderr(repo, tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    with pytest.raises(be.ExportError, match="checkout of .* failed"):
        be.clone_tree(str(repo), "0" * 40, root)


def test_require_git_root_refuses_a_git_less_tree(tmp_path):
    (tmp_path / "x.txt").write_text("x")
    with pytest.raises(be.ExportError, match="gate tree has no .git"):
        be.require_git_root(tmp_path)
    (tmp_path / ".git").mkdir()
    be.require_git_root(tmp_path)


@pytest.mark.parametrize("link", [[], ["node_modules"]])
def test_main_refuses_a_git_less_tree_without_spawning_the_runner(repo, monkeypatch, capsys, tmp_path, link):
    (repo / "node_modules").mkdir()
    marker = tmp_path / "ran"

    def archive_like(toplevel, sha40, root):
        (Path(root) / "a.txt").write_text("x")

    monkeypatch.setattr(be, "clone_tree", archive_like)
    argv = ["--sha", _base(repo)]
    for p in link:
        argv += ["--link", p]
    code, res, _ = _run(repo, [*argv, *_py("import sys; open(sys.argv[1], 'w')", str(marker))], monkeypatch, capsys)
    assert code == be.EXIT_EXPORT_FAILED
    assert res["export"] == "failed" and "gate tree has no .git" in res["why"] and res["runner_exit"] is None
    assert not marker.exists() and _exports(repo) == []


def test_runner_sees_a_git_root_at_the_run_root(repo, monkeypatch, capsys, tmp_path):
    out = tmp_path / "git.json"
    probe = (
        "import json, os, subprocess, sys\n"
        "top = subprocess.run(['git', 'rev-parse', '--show-toplevel'], capture_output=True, text=True).stdout.strip()\n"
        "json.dump({'top': os.path.realpath(top), 'cwd': os.path.realpath(os.getcwd()), 'dotgit': os.path.isdir('.git')},"
        " open(sys.argv[1], 'w'))\n"
    )
    code, _, _ = _run(repo, ["--sha", _base(repo), *_py(probe, str(out))], monkeypatch, capsys)
    assert code == 0
    seen = json.loads(out.read_text())
    assert seen["dotgit"] is True and seen["top"] == seen["cwd"]


def test_a_runner_git_status_in_the_entry_does_not_evict_it(repo, monkeypatch, capsys):
    sha = _base(repo)
    entry = repo / "scratch" / "baseline-cache" / sha
    probe = "import subprocess; subprocess.run(['git', 'status'], capture_output=True)"
    code, _, _ = _run(repo, ["--sha", sha, *_py(probe)], monkeypatch, capsys)
    assert code == 0 and entry.is_dir()


def test_a_hit_with_a_dead_alternates_store_is_evicted_and_rebuilt(repo, monkeypatch, capsys):
    sha = _base(repo)
    code, _, _ = _run(repo, ["--sha", sha, *_py("pass")], monkeypatch, capsys)
    entry = repo / "scratch" / "baseline-cache" / sha
    (entry / ".git" / "objects" / "info" / "alternates").write_text(str(repo / "gone" / "objects") + "\n")
    seen = _count_spawns(monkeypatch)
    code, res, _ = _run(repo, ["--sha", sha, *_py("pass")], monkeypatch, capsys)
    assert code == 0 and res["export"] == "ok"
    assert seen == ["rev-parse", "clone", "checkout"]
    assert be._alternates_ok(entry)


def test_a_hit_without_a_dot_git_is_a_stale_entry_and_is_rebuilt(repo, monkeypatch, capsys):
    from coordinator_core.testing import baseline_cache as bc

    sha = _base(repo)
    code, _, _ = _run(repo, ["--sha", sha, *_py("pass")], monkeypatch, capsys)
    entry = repo / "scratch" / "baseline-cache" / sha
    bc._unseal_and_remove(entry / ".git")
    code, res, _ = _run(repo, ["--sha", sha, *_py("pass")], monkeypatch, capsys)
    assert code == 0 and res["export"] == "ok" and (entry / ".git").is_dir()


def test_runs_as_a_module_process(repo):
    env = {**os.environ, "PYTHONPATH": str(ENGINE_ROOT)}
    done = subprocess.run(
        [sys.executable, "-m", "coordinator_core.testing.baseline_export", "--sha", _base(repo), *_py("pass")],
        cwd=repo, env=env, capture_output=True, text=True, **_NO_CONSOLE,
    )
    assert done.returncode == 0
    assert json.loads(done.stdout.strip().splitlines()[-1])["baseline_export"]["runner_exit"] == 0
    assert _exports(repo) == []


def test_data_dirs_are_linked_from_the_live_tree_not_extracted(repo, monkeypatch, capsys, tmp_path):
    (repo / "state").mkdir()
    (repo / "state" / "row.yaml").write_text("at-base\n")
    _git(repo, "add", "state/row.yaml")
    _git(repo, "commit", "-q", "-m", "state")
    (repo / "state" / "row.yaml").write_text("live\n")
    out = tmp_path / "data.json"
    probe = (
        "import json, os, sys\n"
        "json.dump({'linked': os.path.islink('state') or os.path.isjunction('state'),"
        " 'row': open('state/row.yaml').read(), 'code': open('a.txt').read()}, open(sys.argv[1], 'w'))\n"
    )
    sha = _git(repo, "rev-parse", "HEAD")
    code, res, _ = _run(repo, ["--sha", sha, "--link", "state/row.yaml", *_py(probe, str(out))], monkeypatch, capsys)
    assert code == 0 and res["removed"] is True
    assert json.loads(out.read_text()) == {"linked": True, "row": "live\n", "code": "two\n"}
    assert (repo / "state" / "row.yaml").read_text() == "live\n"
    assert _exports(repo) == []


def _hold_all_slots():
    held = [be._acquire_slot() for _ in range(be.EXPORT_SLOT_CAP)]
    assert all(held)
    return held


def test_a_miss_with_the_slot_held_is_refused_without_a_tree_or_git_clone(repo, monkeypatch, capsys, tmp_path):
    assert be.EXPORT_SLOT_CAP == 1
    held = _hold_all_slots()
    marker = tmp_path / "ran"
    calls = []
    real = be._git_popen
    monkeypatch.setattr(be, "_git_popen", lambda a, *r, **k: calls.append(a[0]) or real(a, *r, **k))
    code, res, _ = _run(repo, ["--sha", _base(repo), *_py("import sys; open(sys.argv[1], 'w')", str(marker))], monkeypatch, capsys)
    assert code == be.EXIT_REFUSED == 5
    assert res["export"] == "refused" and "no free export slot" in res["why"]
    assert res["runner_exit"] is None
    assert not marker.exists() and _exports(repo) == []
    assert "clone" not in calls
    assert os.listdir(repo / "scratch" / "baseline-cache") == []
    for s in held:
        be._release_slot(s)


def test_a_hit_runs_while_the_slot_is_held(repo, monkeypatch, capsys, tmp_path):
    code, _, _ = _run(repo, ["--sha", _base(repo), *_py("pass")], monkeypatch, capsys)
    assert code == 0
    held = _hold_all_slots()
    try:
        seen = _count_spawns(monkeypatch)
        marker = tmp_path / "ran"
        code, res, _ = _run(repo, ["--sha", _base(repo), *_py("import sys; open(sys.argv[1], 'w')", str(marker))], monkeypatch, capsys)
        assert code == 0 and res["export"] == "ok" and marker.exists()
        assert seen == ["rev-parse"]
    finally:
        for s in held:
            be._release_slot(s)


def test_slot_is_released_after_a_run_and_after_an_export_failure(repo, monkeypatch, capsys):
    code, _, _ = _run(repo, ["--sha", _base(repo), *_py("pass")], monkeypatch, capsys)
    assert code == 0
    for s in _hold_all_slots():
        be._release_slot(s)
    _break_clone(monkeypatch)
    for _ in range(be.EXPORT_SLOT_CAP + 1):
        code, _, _ = _run(repo, ["--sha", _git(repo, "rev-parse", "HEAD"), *_py("pass")], monkeypatch, capsys)
        assert code == be.EXIT_EXPORT_FAILED
    held = _hold_all_slots()
    for s in held:
        be._release_slot(s)


def test_dead_holder_slot_is_reclaimed(repo, monkeypatch, capsys):
    from coordinator_core.testing import suite_mutex

    dead = subprocess.Popen([sys.executable, "-c", "pass"], **_NO_CONSOLE)
    dead.wait()
    for i in range(be.EXPORT_SLOT_CAP):
        path = be._slot_path(i)
        path.parent.mkdir(parents=True, exist_ok=True)
        assert suite_mutex.acquire(f"dead#{i}", "x", 0.0, pid=dead.pid, path=path)
    code, res, _ = _run(repo, ["--sha", _base(repo), *_py("pass")], monkeypatch, capsys)
    assert code == 0 and res["export"] == "ok"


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
    assert code == 0
    assert not orphan.exists() and live.exists() and other.exists()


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


def _dead_pid():
    import psutil

    pid = 4_000_000
    while psutil.pid_exists(pid):
        pid += 1
    return pid


def _plant_next_index_locks(repo, pid):
    named = repo / ".git" / f"next-index-{pid}.lock.lock"
    base = repo / ".git" / f"next-index-{pid}.lock"
    named.write_text("")
    base.write_text("")
    return named, base


def _lock_error_on_first_checkout(monkeypatch, named):
    real = be._git_checked
    state = {"n": 0}

    def flaky(args, cwd, what):
        if args[0] == "checkout":
            state["n"] += 1
            if state["n"] == 1:
                raise be.ExportError(f"{what} failed: fatal: Unable to create '{named}': File exists.")
        return real(args, cwd, what)

    monkeypatch.setattr(be, "_git_checked", flaky)
    return state


def test_clone_tree_reclaims_a_dead_pid_next_index_lock_and_retries_once(repo, tmp_path, monkeypatch):
    named, base = _plant_next_index_locks(repo, _dead_pid())
    state = _lock_error_on_first_checkout(monkeypatch, named)
    root = tmp_path / "out"
    root.mkdir()
    be.clone_tree(str(repo), _git(repo, "rev-parse", "HEAD"), root)
    assert state["n"] == 2
    assert not named.exists() and not base.exists()
    assert (root / "a.txt").read_text() == "two\n"


def test_clone_tree_leaves_a_live_pid_next_index_lock_and_names_the_holder(repo, tmp_path, monkeypatch):
    named, base = _plant_next_index_locks(repo, os.getpid())
    _lock_error_on_first_checkout(monkeypatch, named)
    root = tmp_path / "out"
    root.mkdir()
    with pytest.raises(be.ExportError, match=f"live pid {os.getpid()}"):
        be.clone_tree(str(repo), _git(repo, "rev-parse", "HEAD"), root)
    assert named.exists() and base.exists()


def test_a_checkout_error_naming_no_next_index_lock_reclaims_nothing(tmp_path):
    other = tmp_path / "index.lock"
    other.write_text("")
    assert be._reclaim_dead_next_index_lock(f"fatal: Unable to create '{other}': File exists.") is False
    assert other.exists()


def test_clone_tree_ignores_an_inherited_git_index_file_into_the_live_repo(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git" / "next-index-1.lock"))
    root = tmp_path / "out"
    root.mkdir()
    be.clone_tree(str(repo), _git(repo, "rev-parse", "HEAD"), root)
    assert (root / "a.txt").read_text() == "two\n"
    assert not (repo / ".git" / "next-index-1.lock").exists()
