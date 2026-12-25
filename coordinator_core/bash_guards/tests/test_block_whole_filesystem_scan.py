"""Whole-filesystem scan deny: root-shaped search roots deny, scoped searches allow."""

import pytest

from coordinator_core.bash_guards.block_whole_filesystem_scan import check as _check
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path


def check(*args, **kwargs):
    return envelope_of(_check(*args, **kwargs))


BS = chr(92)

DENY = [
    "find / -path *MetaHumanCharacterEditor*",
    "find / -iname *template_uv*",
    "find / -path /proc -prune -o -name plan-tasks.schema.json -print",
    "find -L / -name x",
    "find C:/ -name x",
    "find 'C:" + BS + "' -name x",
    "find C:" + BS + " -name x",
    "find /c -name x",
    "find /c/ -name x",
    "find /x -name x",
    "find X:" + BS + " -name x",
    "find ~ -name x",
    "find ~/ -name x",
    "cd a && find / -name x | head",
    "rg foo /",
    "rg -g '*.py' foo C:/",
    "rg -e foo /",
    "rg foo ~",
    "grep -r foo /",
    "grep -rn foo ~",
    "grep -R foo /c/",
    "grep --recursive foo /",
    "fd foo /",
    "fd foo C:/",
]

ALLOW = [
    "find C:/agent-klabauter -name x",
    "find . -name x",
    "find /x/foo -name x",
    "find . -path /x/y",
    "find . -name /",
    "find . -path / -prune",
    "grep foo /",
    "grep -E '^[A-Z_0-9]*=' file.txt",
    "rg / src",
    "fd / src",
    "fd /",
    "grep -r / src",
    "echo find /",
]


def _reason(out):
    return out["hookSpecificOutput"]["permissionDecisionReason"]


def _run(cmd, tool: str = "Bash"):
    return check({"tool_name": tool, "tool_input": {"command": cmd}})


@pytest.mark.parametrize("cmd", DENY)
def test_denies_root_scan(cmd) -> None:
    out = _run(cmd)
    assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("cmd", ALLOW)
def test_allows_scoped(cmd) -> None:
    assert _run(cmd) is None


def test_root_scan_deny_recommends_example_retrieval_repo() -> None:
    assert "code-index semantic search" in _reason(_run("grep -r foo /"))


def test_powershell_tool_is_matched() -> None:
    assert _run("find / -name x", tool="PowerShell")


def _repo(tmp_path, heavy: str | None = "scratch", git_file: bool = False):
    root = tmp_path / "repo"
    root.mkdir()
    if git_file:
        (root / ".git").write_text("gitdir: elsewhere")
    else:
        (root / ".git").mkdir()
    if heavy:
        (root / heavy).mkdir()
    (root / "src").mkdir()
    return root


def _run_cwd(cmd, cwd):
    return check({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(cwd)})


@pytest.mark.parametrize("heavy", ["scratch", "data", "toolchains", "node_modules"])
def test_repo_root_recursive_search_is_not_handled_here(tmp_path: Path, heavy) -> None:
    # Handled by rewrite_repo_root_search (git grep rewrite or advisory); this guard allows it.
    root = _repo(tmp_path, heavy)
    for cmd in (
        "grep -rn foo .",
        "grep -r foo",
        "grep -rn x . | grep -v y",
        "rg x",
        "find . -name '*.py'",
        f"cd {root.as_posix()} && grep -R foo .",
        f"grep -r foo {root.as_posix()}",
    ):
        assert _run_cwd(cmd, root) is None, cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "grep -rln foo --include=*.py --color=never .",
        "grep -rn --color=always foo .",
        "rg --hidden foo .",
        "grep -rln foo --include=*.py --exclude-dir=data --color=never .",
    ],
)
def test_repo_root_walk_of_scratch_denies(tmp_path: Path, cmd) -> None:
    root = _repo(tmp_path)
    (root / "data").mkdir()
    out = _run_cwd(cmd, root)
    assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd
    assert "project-rag semantic search" in _reason(out) and "scratch" in _reason(out)


@pytest.mark.parametrize(
    "cmd",
    [
        "grep -rln foo --include=*.py --exclude-dir={scratch,data} --color=never .",
        "grep -rln foo --include=*.py --exclude-dir=scratch --exclude-dir=data --color=never .",
        "rg --hidden -g '!scratch' -g '!data' foo .",
        "grep -rln foo --include=*.py --color=never src",
        "grep -rln foo --include=*.py --color=never scratch/run-1",
        "grep -rn foo .",
    ],
)
def test_repo_root_walk_allows_excluded_subdir_or_git_grep_rewrite(tmp_path: Path, cmd) -> None:
    root = _repo(tmp_path)
    (root / "data").mkdir()
    assert _run_cwd(cmd, root) is None, cmd


def test_repo_root_walk_with_no_heavy_tree_allows(tmp_path: Path) -> None:
    root = _repo(tmp_path, heavy=None)
    assert _run_cwd("rg --hidden foo .", root) is None


def test_non_repo_dir_walk_allows(tmp_path: Path) -> None:
    d = tmp_path / "plain"
    (d / "scratch").mkdir(parents=True)
    assert _run_cwd("rg --hidden foo .", d) is None


def test_scoped_grep_passes_untouched(tmp_path: Path) -> None:
    root = _repo(tmp_path, heavy=None)
    assert _check({"tool_name": "Bash", "tool_input": {"command": "grep -rn x coordinator/hooks"}, "cwd": str(root)}) is None


def test_whole_drive_scan_still_denies_from_a_repo_root(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    assert _run_cwd("grep -rn foo ~", root)["hookSpecificOutput"]["permissionDecision"] == "deny"


UE = "/opt/UE_5.8"

HUGE_DENY = [
    f'grep -rn "class X" "{UE}/Engine/Plugins"',
    f"grep -rl foo {UE}/Engine/Source",
    f"rg foo {UE}",
    f"rg foo {UE}/Engine",
    f"grep -rn foo {UE}/Engine/Plugins/Runtime/GroomPlugin",
    f"find {UE}/Engine/Plugins -name '*.h' -exec grep -l foo {{}} +",
    f"du -sh {UE}/Engine/Source",
    "grep -rln relb example-retrieval-repo-ue-addon/scratch",
    "grep -rl 45ac1e scratch --include=*.log",
    "rg foo scratch",
    "find scratch -name x -exec cat {} +",
]

HUGE_ALLOW = [
    "grep -rn foo scratch/run-1",
    "rg foo scratch/warp/ask-1/briefs",
    "du -sh scratch/run-1",
    "du -sh scratch",
    "du -s --block-size=1M scratch/*",
    "du -s --block-size=1M scratch",
    "du -sm scratch-hold",
    "du -d1 scratch",
    "find scratch -name x",
    "grep -n foo scratch",
    f"grep -rn foo {UE}/Engine/Content",
    f"grep -n foo {UE}/Engine/Source/a.h",
    "grep -rn foo src",
]


@pytest.mark.parametrize("cmd", HUGE_DENY)
def test_denies_recursive_scan_of_engine_or_scratch_root(cmd) -> None:
    out = _run(cmd)
    assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd
    reason = _reason(out)
    assert "project_engine_type_hierarchy" in reason or "scratch/<run>" in reason


@pytest.mark.parametrize("cmd", HUGE_ALLOW)
def test_allows_scoped_run_dir_and_non_recursive(cmd) -> None:
    assert _run(cmd) is None, cmd


def _engine_file(tmp_path):
    src = tmp_path / "UE_5.8" / "Engine" / "Plugins" / "MetaHuman" / "Source"
    (src / "Pal" / "Public").mkdir(parents=True)
    (src / "Pal" / "Public" / "Inst.h").write_text("x")
    return src


def test_engine_single_regular_file_passes_by_absolute_and_cd_relative_path(tmp_path: Path) -> None:
    src = _engine_file(tmp_path)
    f = src / "Pal" / "Public" / "Inst.h"
    for cmd in (
        f"rg -n foo {f.as_posix()}",
        f"cd {src.as_posix()} && rg -n 'a|b' Pal/Public/Inst.h",
        f"cd {src.as_posix()} && grep -rn foo Pal/Public/Inst.h",
        f"rg -n foo {f.as_posix()} {f.as_posix()}",
    ):
        assert _run(cmd) is None, cmd


def test_engine_directory_glob_variable_and_missing_file_still_deny(tmp_path: Path) -> None:
    src = _engine_file(tmp_path)
    for cmd in (
        f"cd {src.as_posix()} && rg -n foo Pal",
        f"cd {src.as_posix()} && rg -n foo Pal/Public",
        f"cd {src.as_posix()} && rg -n foo Pal/Public/*.h",
        f"cd {src.as_posix()} && rg -n foo $D",
        f"cd {src.as_posix()} && rg -n foo Pal/Public/Missing.h",
        f"cd {src.as_posix()} && rg -n foo Pal/Public/Inst.h {src.as_posix()}",
        f"cd {src.as_posix()} && grep -rn foo Pal",
    ):
        out = _run(cmd)
        assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd


def test_scratch_cwd_with_bare_recursive_target_denies(tmp_path: Path) -> None:
    d = tmp_path / "scratch"
    d.mkdir()
    assert _run_cwd("grep -rn foo .", d)
    assert _run_cwd("rg foo", d)
    assert _run_cwd("du -sh", d) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "find / -maxdepth 2 -name x",
        "find /c -maxdepth 4 -iname '*x*'",
        "sh -c 'find / -maxdepth 1 -name x'",
    ],
)
def test_runaway_find_bounded_root_warns(cmd) -> None:
    from coordinator_core.bash_guards import _dc_rewrites as dc

    rec = dc.check_runaway_find(cmd, "s")
    assert rec is not None and rec.verdict_kind == "advisory"
    assert rec.updated_input is None


@pytest.mark.parametrize(
    "cmd",
    [
        "find / -name x",
        "find / -maxdepth -name x",
        "find / -maxdepth 2 -name x; find / -name y",
        "sh -c 'find / -name x'",
        "find /../.. -name x",
        "find /usr/.. -name x",
        "find /a/b/../.. -name x",
        "find //../ -name x",
        "find C:/Windows/.. -name x",
        "find C:" + BS + ".." + BS + ".. -name x",
    ],
)
def test_runaway_find_unbounded_root_still_denies(cmd) -> None:
    from coordinator_core.bash_guards import _dc_rewrites as dc

    rec = dc.check_runaway_find(cmd, "s")
    assert rec is not None and rec.verdict_kind == "deny"


def test_deny_is_a_floor_and_survives_a_warn_level() -> None:
    from coordinator_core import machine_profile

    assert "block-whole-filesystem-scan" in machine_profile.FLOOR_GUARDS


PIPED_RG = (
    "ps -axo pid,etime,command | rg -i 'claude|codex|agy|gemini' | rg -v 'rg -i' | head -40; echo ---; "
    "for p in $(pgrep -f '(^|/)claude( |$)'); do echo \"$p $(lsof -a -p $p -d cwd -Fn 2>/dev/null | rg '^n' )\"; done"
)


def test_rg_reading_piped_stdin_is_not_a_repo_root_scan(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "scratch")
    assert _run_cwd(PIPED_RG, repo) is None
    assert _run_cwd("echo x | rg foo", repo) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "rg --files state/warp/run-1",
        "rg --files --hidden src",
        "rg --files -g '*.py' scratch/run-1",
        "find src -name '*.py'",
        "find scratch/run-1 -type f -exec ls {} +",
        "ls scratch/run-1",
        "ls -R scratch/run-1",
    ],
)
def test_explicit_subdir_scan_is_not_a_repo_root_walk(tmp_path: Path, cmd) -> None:
    root = _repo(tmp_path)
    (root / "state" / "warp" / "run-1").mkdir(parents=True)
    (root / "scratch" / "run-1").mkdir()
    assert _run_cwd(cmd, root) is None, cmd


@pytest.mark.parametrize("cmd", ["rg --files", "rg --files .", "rg --files --hidden ."])
def test_rg_files_over_repo_root_still_denies(tmp_path: Path, cmd) -> None:
    root = _repo(tmp_path)
    out = _run_cwd(cmd, root)
    assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd


def test_rg_files_over_engine_root_still_denies() -> None:
    out = _run("rg --files /d/UE_5.4/Engine/Source")
    assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_rg_remedy_names_only_supported_flags(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    reason = _reason(_run_cwd("rg --hidden foo .", root))
    assert "-g '!scratch'" in reason
    assert "--exclude-dir" not in reason


def test_grep_remedy_still_names_exclude_dir(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    assert "--exclude-dir" in _reason(_run_cwd("grep -rln foo --color=never .", root))


def test_bare_rg_and_piped_rg_with_path_still_deny(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "scratch")
    assert _run_cwd("rg --hidden foo", repo) is not None
    assert _run_cwd("echo x | rg --hidden foo .", repo) is not None
