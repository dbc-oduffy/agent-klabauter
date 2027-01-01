"""shell_writes: in-repo write targets of a Bash command, with literal heredoc bodies."""

import os

from coordinator_core.bash_guards._shell_write_projection import ShellWrite, shell_writes
from pathlib import Path


def _root(tmp_path) -> str:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "sub").mkdir()
    return str(tmp_path)


def test_cat_quoted_heredoc_body(tmp_path: Path) -> None:
    root = _root(tmp_path)
    cmd = "cat > pkg/mod.py <<'EOF'\nx = 1\ny = 2\nEOF\n"
    assert shell_writes(cmd, root, root) == [
        ShellWrite(os.path.join(root, "pkg/mod.py"), "x = 1\ny = 2\n", False)
    ]


def test_cat_append(tmp_path: Path) -> None:
    root = _root(tmp_path)
    w = shell_writes("cat >> pkg/mod.py <<'EOF'\na\nEOF\n", root, root)
    assert len(w) == 1 and w[0].append is True and w[0].body == "a\n"


def test_tee_unquoted_literal(tmp_path: Path) -> None:
    root = _root(tmp_path)
    w = shell_writes("tee pkg/mod.py <<EOF\na\nb\nEOF\n", root, root)
    assert [x.body for x in w] == ["a\nb\n"]


def test_python_payload_target_has_no_body(tmp_path: Path) -> None:
    root = _root(tmp_path)
    cmd = "python3 - <<'EOF'\nopen('pkg/step_ledger.py','w').write('x')\nEOF\n"
    w = shell_writes(cmd, root, root)
    assert [os.path.basename(x.abs_path) for x in w] == ["step_ledger.py"]
    assert w[0].body is None


def test_unquoted_delimiter_with_expansion_is_not_literal(tmp_path: Path) -> None:
    root = _root(tmp_path)
    w = shell_writes("cat > pkg/mod.py <<EOF\nv=$X\nEOF\n", root, root)
    assert len(w) == 1 and w[0].body is None


def test_out_of_repo_target_absent(tmp_path: Path) -> None:
    root = _root(tmp_path)
    other = tmp_path.parent / (tmp_path.name + "-other")
    other.mkdir()
    assert shell_writes(f"cat > {other}/m.py <<'EOF'\na\nEOF\n", root, root) == []


def test_cd_resolves_against_sub(tmp_path: Path) -> None:
    root = _root(tmp_path)
    w = shell_writes("cd sub && cat > m.py <<EOF\na\nEOF\n", root, root)
    assert [x.abs_path for x in w] == [os.path.join(root, "sub", "m.py")]
    assert w[0].body == "a\n"


def _paths(cmd, root, cwd=None) -> list[str]:
    return [os.path.relpath(w.abs_path, root).replace(os.sep, "/") for w in shell_writes(cmd, cwd or root, root, with_git=True)]


def test_mkdir_operands_are_never_write_targets(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert _paths("mkdir -p pkg/cp-tools", root) == []
    assert _paths("mkdir -p out/run && mv probe.py scratch/", root) == ["scratch"]
    assert _paths("mkdir -p pkg/new && mv probe.py pkg/new/", root) == ["pkg/new"]
    assert _paths("mkdir -p pkg && echo x > pkg/mod.py", root) == ["pkg/mod.py"]
    assert _paths("mkdir -v pkg/new > pkg/log.py", root) == ["pkg/log.py"]


def test_target_directory_flag_judges_the_directory_and_real_destinations(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert _paths("cp -t scratch probe.py", root) == ["scratch"]
    assert _paths("install -oroot probe.py pkg/mod.py", root) == ["pkg/mod.py"]
    assert "pkg/mod.py" in _paths("mv -t scratch pkg/mod.py && mv new.py pkg/mod.py", root)
    for newlines in ("\n", "\n\n\n"):
        assert "pkg/mod.py" in _paths(f"mv -t scratch probe.py{newlines}mv new.py pkg/mod.py", root)


def test_git_targets_are_opt_in(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert shell_writes("git checkout -- pkg/a.py", root, root) == []


def test_git_add_and_commit_are_never_write_targets(tmp_path: Path) -> None:
    root = _root(tmp_path)
    for cmd in ('git add pkg/a.py', 'git add -A', 'git commit -m msg', 'git commit -am msg', 'git commit -m msg -- pkg/a.py', 'git -C . add -- pkg/a.py && git commit -F msg.txt'):
        assert _paths(cmd, root) == [], cmd


def test_git_checkout_only_after_double_dash(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert _paths("git checkout -- pkg/a.py", root) == ["pkg/a.py"]
    assert _paths("git checkout main", root) == []
    assert _paths("git restore pkg/a.py", root) == ["pkg/a.py"]
    assert _paths("git restore --staged pkg/a.py", root) == []


def test_git_apply_reads_patch_headers(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (tmp_path / "x.patch").write_text(
        "--- a/pkg/a.py\n+++ b/pkg/a.py\n@@ -1 +1 @@\n-a\n+b\n+++ /dev/null\n--- a/sub/c.py\n+++ b/sub/c.py\n"
    )
    assert _paths("git apply x.patch", root) == ["pkg/a.py", "sub/c.py"]
    assert _paths("git apply --check x.patch", root) == []


def test_git_apply_unreadable_patch_is_root(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert _paths("git apply missing.patch", root) == ["."]
    assert _paths("git apply -", root) == ["."]


def test_git_tag_push_log_yield_nothing(tmp_path: Path) -> None:
    root = _root(tmp_path)
    for c in ("git tag -a v1 -m x", "git push origin main", "git log --oneline -3", "git status 2>&1"):
        assert _paths(c, root) == []


def test_sed_i_has_no_body(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (tmp_path / "pkg" / "m.py").write_text("a\n")
    w = shell_writes("sed -i 's/a/b/' pkg/m.py", root, root)
    assert len(w) == 1 and w[0].body is None


def test_git_targets_cross_the_boundary_with_forward_slashes(tmp_path: Path) -> None:
    root = _root(tmp_path)
    for w in shell_writes("git add pkg/a.py sub/b.py", root, root, with_git=True):
        assert os.sep == "/" or os.sep not in w.abs_path


def test_a_python_heredoc_given_a_directory_argument_projects_no_write(tmp_path: Path) -> None:
    root = _root(tmp_path)
    plan = tmp_path / "docs" / "plans" / "2026-12" / "p-d8e848"
    plan.mkdir(parents=True)
    body = "import os, sys\nfor n in os.listdir(sys.argv[1]):\n    print(n)\n"
    cmd = f"python3 - {plan.as_posix()} <<'EOF'\n{body}EOF"
    assert not shell_writes(cmd, root, root, with_git=True)


def test_a_temp_index_reconstruction_reading_a_plan_dir_projects_no_plan_write(tmp_path: Path) -> None:
    root = _root(tmp_path)
    plan = tmp_path / "docs" / "plans" / "2026-12" / "p-d8e848"
    plan.mkdir(parents=True)
    body = (
        "import os, subprocess, sys, tempfile\n"
        "tmp = tempfile.mkdtemp()\n"
        "env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, 'index'))\n"
        "for n in os.listdir(sys.argv[1]):\n"
        "    subprocess.run(['git', 'update-index', '--add', n], env=env, cwd=sys.argv[1])\n"
        "subprocess.run(['git', 'write-tree'], env=env)\n"
    )
    cmd = f"python3 - {plan.as_posix()} <<'EOF'\n{body}EOF"
    assert not [w for w in shell_writes(cmd, root, root, with_git=True) if "plans" in w.abs_path]
    redirected = f"{cmd}\ncat > {plan.as_posix()}/x.md <<'EOF'\nx\nEOF"
    assert any(w.abs_path.endswith("x.md") for w in shell_writes(redirected, root, root, with_git=True))
