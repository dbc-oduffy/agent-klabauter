"""Tests for the per-box settings-home cutover tool (check, dry run, apply, undo) on a scratch base."""

from __future__ import annotations

import io
import json
import os
import plistlib
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

from coordinator_core.install import settings_home_cutover as cut
from coordinator_core.testing import git_setup

REPO = Path(__file__).resolve().parents[3]
OLD_NAME = cut.SOURCE_DIR_NAME
NEW_NAME = cut.SETTINGS_DIR_NAME
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="posix file modes and shebang forwarders")


class FakeRun:
    def __init__(self, ps_out="", getenv=None, argv_out=""):
        self.ps_out = ps_out
        self.argv_out = argv_out
        self.getenv = getenv or {}
        self.calls = []

    def __call__(self, argv, env=None, timeout=30, input=None):
        self.calls.append(list(argv))
        out = ""
        if argv[0] == "git":
            if getattr(self, "real_git", False):
                return cut._real_run(argv, env=env, timeout=timeout, input=input)
            out = "".join(f"{i} missing\n" for i in (input or "").split())
        elif argv[0] == "ps":
            out = self.ps_out if "pid=,ppid=,tty=,lstart=,command=" in argv else self.argv_out
        elif argv[:2] == ["launchctl", "getenv"]:
            out = self.getenv.get(argv[2], "")
        return subprocess.CompletedProcess(argv, 0, out, "")


def _hooks(**extra):
    hooks = {
        "preflight": lambda ctx: (True, "ok"),
        "stop_warm": lambda ctx: None,
        "regenerate": lambda ctx, names: [],
    }
    hooks.update(extra)
    return hooks


def make_ctx(tmp_path, platform="darwin", run=None, hooks=None, env=None, winreg=None):
    base = tmp_path / "home"
    base.mkdir(exist_ok=True)
    return cut.Ctx(
        base=base, env=env or {}, platform=platform, out=io.StringIO(), run=run or FakeRun(),
        winreg=winreg, uid=501, hooks=_hooks() if hooks is None else hooks,
        clock=iter(range(1000, 2000)).__next__,
    )


KEY_BODY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexample"


def populate(ctx):
    """A legacy box: directory with state, rc line, two launchd plists, authorized_keys, codex hooks."""
    old, base = ctx.old, ctx.base
    (old / "bin").mkdir(parents=True)
    (old / "bin" / "coordinator-settings-home").write_text(f"#!/bin/sh\nexec {old}/bin/real\n")
    (old / "machine-local").mkdir()
    (old / "machine-local" / "registry.toml").write_text(f'home = "{old}/x"\n')
    (old / "logs").mkdir()
    (old / "logs" / "engine.log").write_text(f"started in {old}\n")
    (old / "backup.json.bak").write_text(f'{{"p": "{old}"}}')
    (old / "secrets").mkdir()
    (old / "secrets" / "token").write_text("tok")
    (base / ".zshrc").write_text(f'export PATH="$HOME/{OLD_NAME}/bin:$PATH"\n')
    agents = base / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "com.unimatrix.autolink.plist").write_bytes(plistlib.dumps({
        "Label": "com.unimatrix.autolink", "ProgramArguments": ["/usr/bin/python3", f"{old}/unimatrix/autolink.py"],
    }))
    (agents / "com.project-rag.daemon.plist").write_bytes(plistlib.dumps({
        "Label": "com.project-rag.daemon",
        "ProgramArguments": ["/bin/sh", "-c", f"S={old}/example-retrieval-repo/serve; exec \"$S\" --flag"],
    }))
    ssh = base / ".ssh"
    ssh.mkdir()
    (ssh / "authorized_keys").write_text(
        f'# comment {OLD_NAME}\n'
        f'restrict,command="python3 {old}/unimatrix/unimatrix-file-relay.py" {KEY_BODY} a@box\n'
        f'restrict,command="python3 \\"{old}/unimatrix/unimatrix-relay.py\\" --x" {KEY_BODY}2 b@box\n'
        f'ssh-rsa AAAAplain keep@box\n'
    )
    os.chmod(ssh / "authorized_keys", 0o600)
    (base / ".codex").mkdir()
    (base / ".codex" / "hooks.json").write_text(json.dumps({"cmd": f"{old}/unimatrix/hook.py"}))


def snapshot(ctx):
    snap = {}
    for root in (ctx.old, ctx.new, ctx.base / ".zshrc", ctx.base / "Library", ctx.base / ".ssh", ctx.base / ".codex"):
        paths = [root] if root.is_file() else sorted(root.rglob("*")) if root.exists() else []
        for p in paths:
            if p.is_file():
                snap[str(p)] = (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
    return snap


def out(ctx):
    return ctx.out.getvalue()


def test_check_unmoved_and_neither_exit_3(tmp_path):
    ctx = make_ctx(tmp_path)
    assert cut.check(ctx) == cut.EXIT_UNMOVED
    populate(ctx)
    assert cut.check(ctx) == cut.EXIT_UNMOVED
    assert "state: unmoved" in out(ctx)


def test_check_moved_clean_exit_0(tmp_path):
    ctx = make_ctx(tmp_path)
    (ctx.new / "bin").mkdir(parents=True)
    assert cut.check(ctx) == cut.EXIT_OK
    assert "clean" in out(ctx)


def test_check_capped_scan_exits_dirty_and_stops_walking(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    (ctx.new / "bin").mkdir(parents=True)
    for i in range(5):
        (ctx.new / f"f{i}.txt").write_text("x")
    monkeypatch.setattr(cut, "_MAX_SCAN_FILES", 2)
    assert cut.check(ctx) == cut.EXIT_DIRTY
    assert ctx.scan_capped
    assert "scan capped" in out(ctx)


def test_check_uncapped_scan_stays_clean(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    (ctx.new / "bin").mkdir(parents=True)
    (ctx.new / "f.txt").write_text("x")
    monkeypatch.setattr(cut, "_MAX_SCAN_FILES", 2)
    assert cut.check(ctx) == cut.EXIT_OK
    assert not ctx.scan_capped


def test_check_owned_holder_exit_1_and_reported_process_exit_0(tmp_path):
    ps = f"  42 Mon Nov 30 18:49:48 2026 /usr/bin/python3 {Path.home()}/{OLD_NAME}/x.py\n"
    ctx = make_ctx(tmp_path, run=FakeRun(ps_out=ps))
    (ctx.new / "bin").mkdir(parents=True)
    assert cut.check(ctx) == cut.EXIT_OK
    assert "HOLDER reported process pid 42" in out(ctx)
    (ctx.base / ".zshrc").write_text(f"export P={ctx.base}/{OLD_NAME}/bin\n")
    ctx.out = io.StringIO()
    assert cut.check(ctx) == cut.EXIT_DIRTY
    assert "HOLDER owned file" in out(ctx) and ".zshrc" in out(ctx)


def test_component_match_is_exact(tmp_path):
    ctx = make_ctx(tmp_path)
    (ctx.new / "bin").mkdir(parents=True)
    (ctx.base / ".zshrc").write_text(f"x={ctx.base}/{OLD_NAME}-backup/bin {ctx.base}/{OLD_NAME}.bak-1\n")
    assert cut.check(ctx) == cut.EXIT_OK


def test_logs_backups_and_bak_are_excluded(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    paths = {h.where for h in cut.scan(ctx)}
    assert not any("engine.log" in p or ".bak" in p for p in paths)
    assert any("registry.toml" in p for p in paths)


def test_legacy_beside_new_lists_files_and_exits_1(tmp_path):
    ctx = make_ctx(tmp_path)
    (ctx.new / "bin").mkdir(parents=True)
    (ctx.old / "sub").mkdir(parents=True)
    (ctx.old / "sub" / "recreated.txt").write_text("x")
    assert cut.check(ctx) == cut.EXIT_DIRTY
    assert "recreated.txt" in out(ctx)


def test_empty_legacy_husk_beside_new_is_not_content(tmp_path):
    ctx = make_ctx(tmp_path)
    (ctx.new / "bin").mkdir(parents=True)
    ctx.old.mkdir()
    assert cut.check(ctx) == cut.EXIT_OK


def test_unreadable_env_process_started_before_move_is_reported_holder(tmp_path):
    procs = [
        {"pid": 7, "text": "svc", "started": 500.0, "env_readable": False},
        {"pid": 8, "text": "svc", "started": 1500.0, "env_readable": False},
        {"pid": 9, "text": "svc", "started": 500.0, "env_readable": True},
    ]
    ctx = make_ctx(tmp_path, hooks=_hooks(processes=lambda c: procs))
    (ctx.new / "bin").mkdir(parents=True)
    assert [h.where for h in cut._scan_processes(ctx, 1000.0)] == ["pid 7"]
    assert cut._scan_processes(ctx, None) == []


def test_ps_output_is_parsed_with_inline_env_on_darwin(tmp_path):
    ps = (
        f"  11 Mon Nov 30 18:49:48 2026 /bin/zsh PATH=/x:{ctx_home()}/{OLD_NAME}/bin:/y\n"
        "  12 Tue Dec  1 01:02:03 2026 /bin/ls\n"
    )
    ctx = make_ctx(tmp_path, run=FakeRun(ps_out=ps))
    holders = cut._scan_processes(ctx, None)
    assert [h.where for h in holders] == ["pid 11"]
    assert all(not h.owned for h in holders)


def ctx_home():
    return "/Users/x"


def test_authorized_keys_rewrites_only_relay_forced_command_path(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    keys = ctx.base / ".ssh" / "authorized_keys"
    before = keys.read_bytes()
    after = cut._rewrite_keys(before)
    b_lines, a_lines = before.decode().splitlines(), after.decode().splitlines()
    assert b_lines[0] == a_lines[0] and b_lines[3] == a_lines[3]
    for i in (1, 2):
        assert OLD_NAME not in a_lines[i] and NEW_NAME in a_lines[i]
        assert a_lines[i].replace(NEW_NAME, OLD_NAME) == b_lines[i]
        assert KEY_BODY in a_lines[i]


def test_authorized_keys_non_relay_command_is_untouched():
    line = f'restrict,command="/opt/{OLD_NAME}/other.sh" ssh-ed25519 AAAA x@y\n'.encode()
    assert cut._rewrite_keys(line) == line


def test_plist_sh_c_argument_shape_is_rewritten_by_component():
    old = f"/Users/u/{OLD_NAME}"
    data = plistlib.dumps({
        "Label": "lan-gate-code",
        "ProgramArguments": ["/bin/sh", "-c", f"S={old}/example-retrieval-repo/serve; exec \"$S\" --keep {old}-bak"],
    })
    out_data = plistlib.loads(cut._transform("plist", data))
    arg = out_data["ProgramArguments"][2]
    assert arg.startswith(f"S=/Users/u/{NEW_NAME}/example-retrieval-repo/serve;")
    assert f"{old}-bak" in arg


def test_binary_plist_is_rewritten_and_stays_binary():
    data = plistlib.dumps({"a": f"/h/{OLD_NAME}/x"}, fmt=plistlib.FMT_BINARY)
    new = cut._transform("plist", data)
    assert new[:8] == b"bplist00" and plistlib.loads(new) == {"a": f"/h/{NEW_NAME}/x"}


@POSIX_ONLY
def test_apply_leaves_a_compiled_bin_door_byte_exact(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    door = b"\xcf\xfa\xed\xfe\0\0" + f"{ctx.new.name}\0{OLD_NAME}\0".encode() + b"\0" * 16
    (ctx.old / "bin" / "hook-run").write_bytes(door)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert (ctx.new / "bin" / "hook-run").read_bytes() == door


@POSIX_ONLY
def test_apply_end_to_end(tmp_path):
    run = FakeRun()
    ctx = make_ctx(tmp_path, run=run)
    populate(ctx)
    before_files = sorted(p.relative_to(ctx.old).as_posix() for p in ctx.old.rglob("*") if p.is_file())
    keys_mode = stat.S_IMODE((ctx.base / ".ssh" / "authorized_keys").stat().st_mode)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert ctx.new.is_dir() and not os.path.lexists(ctx.old)
    assert sorted(p.relative_to(ctx.new).as_posix() for p in ctx.new.rglob("*") if p.is_file()) == before_files
    assert OLD_NAME not in (ctx.base / ".zshrc").read_text()
    assert NEW_NAME in (ctx.new / "machine-local" / "registry.toml").read_text()
    assert "S=" + str(ctx.new) in plistlib.loads(
        (ctx.base / "Library/LaunchAgents/com.project-rag.daemon.plist").read_bytes())["ProgramArguments"][2]
    assert stat.S_IMODE((ctx.base / ".ssh" / "authorized_keys").stat().st_mode) == keys_mode
    assert (ctx.new / "logs" / "engine.log").read_text().count(OLD_NAME) == 1
    journal = json.loads((ctx.journal_dir / "journal.json").read_text())
    assert journal["status"] == "applied" and journal["moved_at"]
    assert not str(ctx.journal_dir).startswith((str(ctx.old), str(ctx.new)))
    assert any(c[:2] == ["launchctl", "bootout"] for c in run.calls)
    assert [c for c in run.calls if c[:2] == ["launchctl", "bootstrap"]]
    assert len(run.calls) <= cut.APPLY_FIXED_SPAWNS + 2 * 2


def test_apply_rewrites_ssh_config_identity_files(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    config = ctx.base / ".ssh" / "config"
    config.write_text(
        f"Host far-lan\n    IdentityFile ~/{OLD_NAME}/.secrets/ssh/unimatrix-far-lan\n"
        f"Host other\n    IdentityFile {ctx.old}/.secrets/ssh/other\n    User {OLD_NAME}x\n"
    )
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    text = config.read_text()
    assert f"~/{NEW_NAME}/.secrets/ssh/unimatrix-far-lan" in text
    assert f"{ctx.new}/.secrets/ssh/other" in text
    assert f"User {OLD_NAME}x" in text


@POSIX_ONLY
def test_apply_is_idempotent_once_moved(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK
    journal_before = (ctx.journal_dir / "journal.json").read_bytes()
    snap = snapshot(ctx)
    ctx.out = io.StringIO()
    assert cut.apply(ctx) == cut.EXIT_OK
    assert "already moved and clean" in out(ctx)
    assert snapshot(ctx) == snap and (ctx.journal_dir / "journal.json").read_bytes() == journal_before


@POSIX_ONLY
def test_apply_after_a_bare_move_rewrites_holders_without_renaming(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    os.rename(ctx.old, ctx.new)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert OLD_NAME not in (ctx.base / ".zshrc").read_text()
    assert cut.undo(ctx) == cut.EXIT_OK
    assert ctx.new.is_dir() and not ctx.old.exists()
    assert OLD_NAME in (ctx.base / ".zshrc").read_text()


def test_dry_run_changes_nothing_and_spawns_no_quiesce(tmp_path):
    run = FakeRun()
    ctx = make_ctx(tmp_path, run=run)
    populate(ctx)
    snap = snapshot(ctx)
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_OK
    assert snapshot(ctx) == snap and not ctx.journal_dir.exists()
    assert "would rename" in out(ctx) and "would rewrite file" in out(ctx)
    assert not [c for c in run.calls if c[0] == "launchctl" and c[1] in ("bootout", "bootstrap")]


def test_apply_refuses_when_preflight_fails_and_changes_nothing(tmp_path):
    ctx = make_ctx(tmp_path, hooks=_hooks(preflight=lambda c: (False, "installed engine does not resolve")))
    populate(ctx)
    snap = snapshot(ctx)
    assert cut.apply(ctx) == cut.EXIT_REFUSED
    assert snapshot(ctx) == snap and not ctx.journal_dir.exists()
    assert "refused: installed engine does not resolve" in out(ctx)


def test_apply_refuses_when_both_directories_hold_content(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    (ctx.new / "x").mkdir(parents=True)
    (ctx.new / "x" / "f").write_text("1")
    snap = snapshot(ctx)
    assert cut.apply(ctx) == cut.EXIT_REFUSED
    assert snapshot(ctx) == snap and "both directories hold content" in out(ctx)


def test_apply_refuses_when_neither_exists(tmp_path):
    assert cut.apply(make_ctx(tmp_path)) == cut.EXIT_REFUSED


@POSIX_ONLY
@pytest.mark.parametrize("step", ["after_journal", "after_quiesce", "after_rename", "after_rewrite", "after_unquiesce"])
def test_failure_at_each_step_undoes_to_the_original_bytes(tmp_path, step):
    def boom(ctx, *a):
        raise RuntimeError(f"injected at {step}")

    ctx = make_ctx(tmp_path, hooks=_hooks(**{step: boom}))
    populate(ctx)
    snap = snapshot(ctx)
    assert cut.apply(ctx) == cut.EXIT_UNDONE, out(ctx)
    assert snapshot(ctx) == snap
    assert not ctx.new.exists() or not _has_files(ctx.new)
    assert not os.path.islink(ctx.old)
    assert json.loads((ctx.journal_dir / "journal.json").read_text())["status"] == "undone"


def _has_files(path):
    return any(p.is_file() for p in path.rglob("*"))


@POSIX_ONLY
def test_failed_post_check_undoes(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    (ctx.base / ".bashrc").write_text("# nothing\n")
    snap = snapshot(ctx)
    orig = cut._rewrite

    def partial(c, journal):
        orig(c, journal)
        (c.base / ".bashrc").write_text(f"export P={c.base}/{OLD_NAME}/bin\n")

    monkeypatch.setattr(cut, "_rewrite", partial)
    assert cut.apply(ctx) == cut.EXIT_UNDONE
    assert "post-move check exited 1" in out(ctx)
    assert (ctx.base / ".zshrc").read_bytes() == snap[str(ctx.base / ".zshrc")][0]
    assert ctx.old.is_dir() and not ctx.new.exists()


@POSIX_ONLY
def test_windows_style_rename_failure_names_holders_and_moves_nothing(tmp_path, monkeypatch):
    proc = [{"pid": 77, "text": f"tool PATH=C:/x/{OLD_NAME}/bin", "started": 1.0, "env_readable": True}]
    ctx = make_ctx(tmp_path, hooks=_hooks(processes=lambda c: proc))
    populate(ctx)
    snap = snapshot(ctx)

    def deny(src, dst):
        raise PermissionError("in use")

    monkeypatch.setattr(cut.os, "rename", deny)
    assert cut.apply(ctx) == cut.EXIT_UNDONE
    monkeypatch.undo()
    assert "nothing moved" in out(ctx) and "pid 77" in out(ctx)
    assert snapshot(ctx) == snap


@POSIX_ONLY
def test_recreated_legacy_directory_is_flagged_and_set_aside_by_undo(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    snap = snapshot(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK
    ctx.old.mkdir()
    (ctx.old / "stray.txt").write_text("recreated by a stale client")
    ctx.out = io.StringIO()
    assert cut.check(ctx) == cut.EXIT_DIRTY and "stray.txt" in out(ctx)
    assert cut.undo(ctx) == cut.EXIT_OK, out(ctx)
    assert snapshot(ctx) == snap
    aside = list((ctx.journal_dir / "setaside").glob(f"*-{OLD_NAME}"))
    assert len(aside) == 1 and (aside[0] / "stray.txt").read_text() == "recreated by a stale client"
    assert cut.undo(ctx) == cut.EXIT_OK and "already undone" in out(ctx)


@POSIX_ONLY
def test_a_file_its_stopped_service_deletes_is_skipped_and_apply_completes(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    record = ctx.old / "project-rag" / "sessions" / "by-pid" / "1037.json"
    record.parent.mkdir(parents=True)
    record.write_text(f'{{"home": "{ctx.old}"}}')
    gone = ctx.new / "project-rag" / "sessions" / "by-pid" / "1037.json"

    def daemon_exit(c, *a):
        gone.unlink()

    ctx.hooks["after_rename"] = daemon_exit
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert "gone before rewrite, skipped" in out(ctx) and not gone.exists()
    assert cut.undo(ctx) == cut.EXIT_OK, out(ctx)
    assert not record.exists() and OLD_NAME in (ctx.base / ".zshrc").read_text()


def test_undo_without_journal_is_refused(tmp_path):
    assert cut.undo(make_ctx(tmp_path)) == cut.EXIT_REFUSED


@POSIX_ONLY
def test_undo_settles_a_file_its_writer_rewrote_after_the_rewrite(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK
    (ctx.base / ".zshrc").write_text("export EDITED=1\n")
    assert cut.undo(ctx) == cut.EXIT_OK, out(ctx)
    assert (ctx.base / ".zshrc").read_text() == "export EDITED=1\n"
    assert f"settled, rewritten since by its own writer and nothing to swap back: {ctx.base / '.zshrc'}" in out(ctx)
    journal = json.loads((ctx.journal_dir / "journal.json").read_text())
    assert journal["status"] == "undone"
    assert [e["path"] for e in journal["files"] if e.get("settled")] == [str(ctx.base / ".zshrc")]


def _gipsy_codex_config(old):
    return (
        'model = "gpt-5"\n'
        'approval_policy = "never"\n'
        '\n'
        '# launchers\n'
        '[mcp_servers."project-rag"]\n'
        f'command = "/home/example-operator/{OLD_NAME}/example-retrieval-repo/mcp-launcher/project-rag-mcp"\n'
        'args = []\n'
        'tool_timeout_sec = 120\n'
        '\n'
        '[mcp_servers.other]\n'
        'command = "/usr/bin/other"\n'
    )


@POSIX_ONLY
def test_codex_config_toml_launcher_path_is_rewritten_and_undo_restores_bytes(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    cfg = ctx.base / ".codex" / "config.toml"
    original = _gipsy_codex_config(ctx.old)
    cfg.write_text(original)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    rewritten = cfg.read_text()
    assert OLD_NAME not in rewritten
    assert rewritten == original.replace(OLD_NAME, NEW_NAME)
    for line in original.splitlines(keepends=True):
        if OLD_NAME not in line:
            assert line in rewritten
    assert cut.undo(ctx) == cut.EXIT_OK, out(ctx)
    assert cfg.read_bytes() == original.encode()


@POSIX_ONLY
def test_codex_config_toml_absent_is_a_noop(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    assert not (ctx.base / ".codex" / "config.toml").exists()
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert not (ctx.base / ".codex" / "config.toml").exists()


def test_codex_config_toml_is_a_scan_candidate_and_reported_when_legacy(tmp_path):
    ctx = make_ctx(tmp_path)
    (ctx.base / ".codex").mkdir()
    cfg = ctx.base / ".codex" / "config.toml"
    cfg.write_text(_gipsy_codex_config(ctx.old))
    assert ("text", cfg) in cut._file_candidates(ctx, ctx.base / "nonexistent-root")
    assert cut._count_refs("text", cfg.read_bytes()) == 1


def test_codex_config_toml_component_match_stays_exact(tmp_path):
    data = f'command = "/x/{OLD_NAME}-other/launcher"\n'.encode()
    assert cut._transform("text", data) == data


def resolve_in_subprocess(base):
    env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_SETTINGS_HOME"}
    env.update(CLAUDE_HOME=str(base), PYTHONPATH=str(REPO))
    r = subprocess.run(
        [sys.executable, "-c", "from coordinator_core._settings_home import settings_home; print(settings_home())"],
        env=env, cwd=REPO, capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    return Path(r.stdout.strip())


@POSIX_ONLY
def test_readers_see_old_only_or_new_only_never_neither_never_both(tmp_path):
    seen = []

    def watch(ctx, *a):
        home = resolve_in_subprocess(ctx.base)
        seen.append((home, ctx.old.exists(), ctx.new.exists(), sorted(p.name for p in home.iterdir())))

    ctx = make_ctx(tmp_path, hooks=_hooks(after_rename=watch, after_rewrite=watch, after_journal=watch))
    populate(ctx)
    first = resolve_in_subprocess(ctx.base)
    files_before = sorted(p.name for p in first.iterdir())
    assert first == ctx.old
    assert cut.apply(ctx) == cut.EXIT_OK
    final = resolve_in_subprocess(ctx.base)
    assert final == ctx.new and sorted(p.name for p in final.iterdir()) == files_before
    assert [(h == ctx.old, o, n) for h, o, n, _ in seen] == [(True, True, False), (False, False, True), (False, False, True)]
    assert all(names == files_before for *_, names in seen)


def _forwarder_script(path, base_env_name="CLAUDE_HOME"):
    path.write_text(
        f"#!{sys.executable}\nimport os\nfrom pathlib import Path\n"
        f"b = Path(os.environ['{base_env_name}'])\n"
        f"print(b / '{NEW_NAME}' if (b / '{NEW_NAME}').exists() else b / '{OLD_NAME}')\n"
    )
    path.chmod(0o755)


@POSIX_ONLY
def test_default_preflight_runs_installed_forwarder_and_checks_door_bytes(tmp_path):
    ctx = make_ctx(tmp_path, env=dict(os.environ), hooks={}, run=cut._real_run)
    (ctx.old / "bin").mkdir(parents=True)
    _forwarder_script(ctx.old / "bin" / "coordinator-settings-home")
    (ctx.old / "bin" / "coordinator-invoke").write_bytes(b"\x00MZ" + NEW_NAME.encode() + b"\x00")
    ok, msg = cut._default_preflight(ctx)
    assert ok, msg
    (ctx.old / "bin" / "coordinator-invoke").write_bytes(b"\x00MZ" + OLD_NAME.encode())
    ok, msg = cut._default_preflight(ctx)
    assert not ok and "door binary" in msg
    (ctx.old / "bin" / "coordinator-invoke").write_bytes(NEW_NAME.encode())
    (ctx.old / "bin" / "coordinator-settings-home").write_text(f"#!/bin/sh\necho {ctx.old}\n")
    (ctx.old / "bin" / "coordinator-settings-home").chmod(0o755)
    ok, msg = cut._default_preflight(ctx)
    assert not ok and "does not resolve" in msg


def test_default_preflight_refuses_without_installed_forwarder(tmp_path):
    ctx = make_ctx(tmp_path, env={}, hooks={})
    (ctx.old / "bin").mkdir(parents=True)
    ok, msg = cut._default_preflight(ctx)
    assert not ok and "no installed" in msg


class FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 1
    KEY_SET_VALUE = 2

    def __init__(self, keys):
        self.keys = keys

    def OpenKey(self, root, sub, reserved, access):
        if sub not in self.keys:
            raise FileNotFoundError(sub)
        outer = self

        class _K:
            def __enter__(s):
                return sub

            def __exit__(s, *a):
                return False

        return _K()

    def EnumValue(self, key, i):
        items = list(self.keys[key].items())
        if i >= len(items):
            raise OSError("no more")
        name, (value, typ) = items[i]
        return name, value, typ

    def SetValueEx(self, key, name, reserved, typ, value):
        self.keys[key][name] = (value, typ)


def test_windows_registry_task_and_admin_keys_holders_and_undo(tmp_path):
    old = r"C:\Users\u\.coordinator-claude-settings"
    reg = FakeWinreg({
        "Environment": {
            "COORDINATOR_SETTINGS_HOME": (old, 1),
            "PATH": (rf"C:\bin;{old}\bin;D:\x", 2),
            "OTHER": (old, 1),
        },
        cut._RUN_KEY: {"UnimatrixAutolink": (rf'"C:\py\pythonw.exe" "{old}\unimatrix\autolink.py"', 1)},
    })
    xml = (
        f'<?xml version="1.0"?><Task><RegistrationInfo><URI>\\CoordinatorPruner</URI></RegistrationInfo>'
        f'<Actions><Exec><WorkingDirectory>{old}</WorkingDirectory></Exec></Actions></Task>'
        f'<?xml version="1.0"?><Task><RegistrationInfo><URI>\\Example-Game-Repo-restore</URI></RegistrationInfo>'
        f'<Actions><Exec><Command>{old}\\x.cmd</Command></Exec></Actions></Task>'
    )

    class Run(FakeRun):
        def __call__(self, argv, env=None, timeout=30, input=None):
            self.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, xml if argv[0] == "schtasks.exe" else "", "")

    ctx = make_ctx(tmp_path, platform="win32", run=Run(), winreg=reg, env={"ProgramData": str(tmp_path / "pd")})
    (ctx.new / "bin").mkdir(parents=True)
    admin = tmp_path / "pd" / "ssh" / "administrators_authorized_keys"
    admin.parent.mkdir(parents=True)
    admin.write_text(f'restrict,command="py {ctx.base}/{OLD_NAME}/unimatrix/unimatrix-file-relay.py" {KEY_BODY} z\n')
    holders = {(h.kind, h.where.split("\\")[-1] if h.kind != "file" else Path(h.where).name): h.owned for h in cut.scan(ctx)}
    assert holders[("winenv", "COORDINATOR_SETTINGS_HOME")] and holders[("winenv", "PATH")]
    assert ("winenv", "OTHER") not in holders
    assert holders[("winrun", "UnimatrixAutolink")]
    assert holders[("task", "CoordinatorPruner")] is True and holders[("task", "Example-Game-Repo-restore")] is False
    assert holders[("file", "administrators_authorized_keys")]
    assert len(ctx.spawned) <= cut.CHECK_SPAWN_BOUND
    assert cut.check(ctx) == cut.EXIT_DIRTY
    before = {k: dict(v) for k, v in reg.keys.items()}
    admin_before = admin.read_bytes()
    journal = {
        "status": "applied", "renamed": False, "files": [], "agents": [], "setaside": [],
        "values": [{"kind": h.kind, "where": h.where, "after": None, **h.data} for h in cut.scan(ctx) if h.kind in ("winenv", "winrun")],
    }
    cut._rewrite(ctx, journal)
    assert OLD_NAME not in reg.keys["Environment"]["PATH"][0] and reg.keys["Environment"]["PATH"][1] == 2
    assert reg.keys[cut._RUN_KEY]["UnimatrixAutolink"][0].count(NEW_NAME) == 1
    assert reg.keys["Environment"]["OTHER"] == (old, 1)
    cut._save_journal(ctx, journal)
    assert cut.undo(ctx) == cut.EXIT_OK
    assert reg.keys == before and admin.read_bytes() == admin_before


def test_windows_authorized_keys_is_rewritten_in_place_keeping_the_inode(tmp_path):
    keys = tmp_path / "administrators_authorized_keys"
    keys.write_text(f'restrict,command="py /h/{OLD_NAME}/unimatrix/unimatrix-file-relay.py" {KEY_BODY} z\n')
    inode = keys.stat().st_ino
    data = cut._transform("keys", keys.read_bytes())
    cut._write_file(keys, data, "win32")
    assert NEW_NAME in keys.read_text() and keys.stat().st_ino == inode


def test_windows_process_listing_parses_tab_output(tmp_path):
    class Run(FakeRun):
        def __call__(self, argv, env=None, timeout=30, input=None):
            self.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, f"10\t4\t100\tC:\\{OLD_NAME}\\bin\\t.exe\n11\t\t200\tcalc\n", "")

    ctx = make_ctx(tmp_path, platform="win32", run=Run(), hooks=_hooks())
    procs = cut._default_processes(ctx)
    assert [(p["pid"], p["started"], p["env_readable"]) for p in procs] == [(10, 100.0, False), (11, 200.0, False)]
    assert [p["ppid"] for p in procs] == [4, None]
    assert "ParentProcessId" in ctx.spawned[0][-1]
    assert [h.where for h in cut._scan_processes(ctx, 150.0)] == ["pid 10"]


def test_check_spawn_count_is_bounded_per_platform(tmp_path):
    ctx = make_ctx(tmp_path, run=FakeRun())
    populate(ctx)
    cut.check(ctx)
    assert 0 < len(ctx.spawned) <= cut.CHECK_SPAWN_BOUND


def test_cli_default_verb_is_check_and_exits_3_when_not_moved(tmp_path):
    base = tmp_path / "clihome"
    base.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_SETTINGS_HOME"}
    env.update(CLAUDE_HOME=str(base), HOME=str(base), PYTHONPATH=str(REPO))
    r = subprocess.run(
        [sys.executable, "-m", "coordinator_core.install.settings_home_cutover"],
        env=env, cwd=REPO, capture_output=True, text=True, timeout=120,
    )
    assert r.returncode == cut.EXIT_UNMOVED, r.stdout + r.stderr
    assert "state: neither" in r.stdout


def test_main_dispatches_verbs(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    assert cut.main([], ctx=ctx) == cut.EXIT_UNMOVED
    assert cut.main(["apply", "--dry-run"], ctx=ctx) == cut.EXIT_OK
    assert cut.main(["undo"], ctx=ctx) == cut.EXIT_REFUSED


def test_no_link_is_ever_left_at_the_old_path(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    cut.apply(ctx)
    assert not os.path.lexists(ctx.old)


def test_authorized_keys_ambiguous_reference_is_warned_and_left_untouched(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    keys = ctx.base / ".ssh" / "authorized_keys"
    ambiguous = f'restrict,environment="X={ctx.old}/y",command="/bin/other.sh" {KEY_BODY}3 c@box\n'
    keys.write_text(keys.read_text() + ambiguous)
    assert cut.check(ctx, quiet=True) == cut.EXIT_UNMOVED
    holders = cut.scan(ctx, "unmoved")
    assert [h for h in holders if h.kind == "keys-ambiguous" and not h.owned]
    assert "WARNING" in out(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert ambiguous.replace(str(ctx.old), str(ctx.new)) not in keys.read_text()
    assert ambiguous in keys.read_text()
    assert OLD_NAME not in keys.read_text().splitlines()[1]


def test_authorized_keys_is_backed_up_byte_exact_before_rewrite(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    keys = ctx.base / ".ssh" / "authorized_keys"
    before = keys.read_bytes()
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    journal = json.loads((ctx.journal_dir / "journal.json").read_text())
    entry = next(e for e in journal["files"] if e["fkind"] == "keys")
    assert (ctx.journal_dir / "backups" / entry["backup"]).read_bytes() == before
    assert keys.read_bytes() != before


def test_default_scan_cap_covers_a_large_home_and_skips_data_trees(tmp_path):
    assert cut._MAX_SCAN_FILES >= 250_000
    assert {"index-clones", "addon-build", "engine-records"} <= cut._SKIP_DIRS
    ctx = make_ctx(tmp_path)
    (ctx.new / "index-clones" / "r").mkdir(parents=True)
    (ctx.new / "index-clones" / "r" / "a.json").write_text(f'{{"p": "{ctx.old}"}}')
    assert cut.check(ctx) == cut.EXIT_OK
    assert not ctx.scan_capped


def test_capped_scan_is_never_reported_clean(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    (ctx.new / "bin").mkdir(parents=True)
    for i in range(4):
        (ctx.new / f"f{i}.txt").write_text("x")
    monkeypatch.setattr(cut, "_MAX_SCAN_FILES", 1)
    assert cut.check(ctx) == cut.EXIT_DIRTY
    assert "clean" not in out(ctx).splitlines()


def test_disabled_marker_and_group_em_home_move_with_the_home(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    (ctx.old / "DISABLED").write_text("disabled by operator\n")
    (ctx.old / "group-em" / "state").mkdir(parents=True)
    (ctx.old / "group-em" / "state" / "s.json").write_text(json.dumps({"home": f"{ctx.old}/group-em"}))
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert (ctx.new / "DISABLED").read_text() == "disabled by operator\n"
    assert not (ctx.old / "DISABLED").exists()
    moved = json.loads((ctx.new / "group-em" / "state" / "s.json").read_text())
    assert moved["home"] == f"{ctx.new}/group-em"
    assert not os.path.lexists(ctx.old)


def test_apply_never_signals_a_live_holder(tmp_path, monkeypatch):
    ps = f"  4242 Mon Nov 30 18:49:48 2026 /usr/bin/python3 {Path.home()}/{OLD_NAME}/router.py\n"
    run = FakeRun(ps_out=ps)
    ctx = make_ctx(tmp_path, run=run)
    populate(ctx)
    ctx.old.joinpath("router.py").write_text("x")

    def _no_signal(*a, **k):
        raise AssertionError(f"signal sent: {a}")

    monkeypatch.setattr(os, "kill", _no_signal)
    monkeypatch.setattr(os, "killpg", _no_signal, raising=False)
    holders = cut.scan(ctx, "unmoved")
    assert any(h.kind == "process" and not h.owned for h in holders)
    cut.apply(ctx)
    assert not [c for c in run.calls if c and c[0] in ("kill", "pkill", "killall", "taskkill", "taskkill.exe")]
    assert not [c for c in run.calls if "-9" in c or "SIGKILL" in c or "/F" in c]


PS_PINNED = f"  4242 Mon Nov 30 18:49:48 2026 /usr/bin/python3 /Users/x/{OLD_NAME}/router.py --serve\n"
PS_ENV_ONLY = f"  4243 Mon Nov 30 18:49:48 2026 /bin/zsh -l PATH=/x:/Users/x/{OLD_NAME}/bin:/y\n"


@POSIX_ONLY
def test_live_holder_argv_pinned_refuses_up_front_and_changes_nothing(tmp_path):
    ctx = make_ctx(tmp_path, run=FakeRun(ps_out=PS_PINNED + PS_ENV_ONLY))
    populate(ctx)
    snap = snapshot(ctx)
    assert cut.apply(ctx) == cut.EXIT_REFUSED
    text = out(ctx)
    assert "RESTART pid 4242 /usr/bin/python3" in text and "4243" not in text.split("RESTART", 1)[1]
    assert "heuristic" in text
    assert snapshot(ctx) == snap and not ctx.new.exists() and not ctx.journal_dir.exists()


@POSIX_ONLY
def test_live_holder_dry_run_prints_restart_lines_and_exits_2(tmp_path):
    ctx = make_ctx(tmp_path, run=FakeRun(ps_out=PS_PINNED))
    populate(ctx)
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_REFUSED
    assert "RESTART pid 4242" in out(ctx)


@POSIX_ONLY
def test_live_holder_env_only_is_tolerated_and_apply_completes(tmp_path):
    ctx = make_ctx(tmp_path, run=FakeRun(ps_out=PS_ENV_ONLY), hooks=_hooks(sleep=lambda s: None))
    populate(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert ctx.new.is_dir() and not os.path.lexists(ctx.old)


@POSIX_ONLY
def test_live_holder_exact_argv_view_overrides_the_heuristic_on_darwin(tmp_path):
    line = f"  4244 Mon Nov 30 18:49:48 2026 /usr/bin/env FOO=1 /Users/x/{OLD_NAME}/tool\n"
    heuristic = make_ctx(tmp_path, run=FakeRun(ps_out=line))
    assert [h.data["pinned"] for h in cut._scan_processes(heuristic, None)] == [False]
    exact_run = FakeRun(ps_out=line, argv_out=f"  4244 /usr/bin/env FOO=1 /Users/x/{OLD_NAME}/tool\n")
    exact = make_ctx(tmp_path, run=exact_run)
    holders = cut._scan_processes(exact, None)
    assert [(h.data["pinned"], h.data["exact"]) for h in holders] == [(True, True)]


def test_live_holder_argv_split_per_platform(tmp_path):
    linux = make_ctx(tmp_path, platform="linux", run=FakeRun(ps_out=PS_PINNED))
    assert [h.data["pinned"] for h in cut._scan_processes(linux, None)] == [True]
    win = make_ctx(tmp_path, platform="win32", run=FakeRun(ps_out=""))
    proc = [{"pid": 5, "text": f"C:\\{OLD_NAME}\\bin\\t.exe --x", "started": 1.0, "env_readable": False}]
    win.hooks["processes"] = lambda c: proc
    assert [h.data["pinned"] for h in cut._scan_processes(win, None)] == [True]
    proc[0]["text"] = f"t.exe PATH=C:\\{OLD_NAME}\\bin"
    assert [h.data["pinned"] for h in cut._scan_processes(win, None)] == [False]


@POSIX_ONLY
def test_live_holder_recreated_legacy_directory_is_folded_and_apply_returns_0(tmp_path):
    def recreate(ctx):
        (ctx.old / "state").mkdir(parents=True)
        (ctx.old / "state" / "live.json").write_text("written by a live session")

    ctx = make_ctx(tmp_path, run=FakeRun(ps_out=PS_ENV_ONLY), hooks=_hooks(after_rename=recreate, sleep=lambda s: None))
    populate(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert not os.path.lexists(ctx.old)
    assert (ctx.new / "state" / "live.json").read_text() == "written by a live session"
    assert "folded 1 file(s)" in out(ctx)


@POSIX_ONLY
def test_live_holder_persistent_recreator_undoes_naming_the_pid(tmp_path):
    def recreate(ctx, *_):
        ctx.old.mkdir(exist_ok=True)
        (ctx.old / "again.txt").write_text("again")

    ctx = make_ctx(tmp_path, run=FakeRun(ps_out=PS_ENV_ONLY), hooks=_hooks(sleep=lambda s: recreate(ctx)))
    populate(ctx)
    snap = snapshot(ctx)
    assert cut.apply(ctx) == cut.EXIT_UNDONE, out(ctx)
    assert "pid(s) 4243" in out(ctx) and "keeps being recreated" in out(ctx)
    assert {k: v for k, v in snapshot(ctx).items() if not k.endswith("again.txt")} == snap
    assert not os.path.islink(ctx.old)


@POSIX_ONLY
def test_live_holder_fold_never_clobbers_a_differing_file(tmp_path):
    ctx = make_ctx(tmp_path)
    ctx.new.mkdir()
    (ctx.new / "a.txt").write_text("new")
    (ctx.new / "same.txt").write_text("same")
    ctx.old.mkdir()
    (ctx.old / "a.txt").write_text("stray")
    (ctx.old / "same.txt").write_text("same")
    left = cut._fold_legacy(ctx, {})
    assert left == [str(ctx.old / "a.txt")]
    assert (ctx.new / "a.txt").read_text() == "new" and (ctx.old / "a.txt").read_text() == "stray"
    assert not (ctx.old / "same.txt").exists()


def _git_tree(ctx, git_as_file=False):
    repo = ctx.old / "group-em"
    (repo / "docs").mkdir(parents=True)
    if git_as_file:
        (repo / ".git").write_text("gitdir: /elsewhere\n")
    else:
        (repo / ".git").mkdir()
    body = f"PM said: keep {ctx.old}/bin as is\n"
    (repo / "docs" / "pm-rulings.md").write_text(body)
    (repo / "docs" / "nested").mkdir()
    (repo / "docs" / "nested" / "log.md").write_text(body)
    return repo, body


@POSIX_ONLY
@pytest.mark.parametrize("git_as_file", [False, True])
def test_git_tree_file_is_reported_not_owned_and_keeps_its_bytes_through_apply(tmp_path, git_as_file):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    repo, body = _git_tree(ctx, git_as_file)
    holders = cut.scan(ctx, "unmoved")
    git_holders = [h for h in holders if h.kind == "git-tree"]
    assert {Path(h.where).name for h in git_holders} == {"pm-rulings.md", "log.md"}
    assert not any(h.owned for h in git_holders)
    assert not any(h.kind == "file" and "group-em" in h.where for h in holders)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    moved = ctx.new / "group-em" / "docs"
    assert (moved / "pm-rulings.md").read_text() == body
    assert (moved / "nested" / "log.md").read_text() == body
    journal = json.loads((ctx.journal_dir / "journal.json").read_text())
    assert not any("group-em" in e["path"] for e in journal["files"])
    assert "HOLDER reported git-tree" in out(ctx)
    assert cut.check(ctx) == cut.EXIT_OK


@POSIX_ONLY
def test_git_tree_dry_run_prints_it_as_a_non_owned_holder(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    _git_tree(ctx)
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_OK
    assert f"reported only git-tree {ctx.old}/group-em/docs/pm-rulings.md" in out(ctx)


@POSIX_ONLY
def test_git_tree_lookup_stops_at_the_home_root_and_leaves_plain_files_owned(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    (tmp_path / ".git").mkdir()
    (ctx.old / ".git").mkdir()
    assert any(h.kind == "file" and h.where.endswith("registry.toml") for h in cut.scan(ctx, "unmoved"))
    cache: dict = {}
    assert cut._in_git_tree(ctx.old, ctx.old / "machine-local", cache) is False
    assert str(ctx.old / "machine-local") in cache


def test_project_folder_encoding_posix_and_windows_paths():
    assert cut._encode_project_path("/Users/x/.coordinator-claude-settings") == "-Users-x--coordinator-claude-settings"
    assert cut._encode_project_path("C:\\Users\\x\\.coordinator-claude-settings") == "C--Users-x--coordinator-claude-settings"


def _project_dirs(ctx):
    enc_old = cut._encode_project_path(str(ctx.old))
    enc_new = cut._encode_project_path(str(ctx.new))
    projects = ctx.base / ".claude" / "projects"
    return projects, enc_old, enc_new


@POSIX_ONLY
def test_project_folder_moves_on_apply_and_undo_restores_it(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    projects, enc_old, enc_new = _project_dirs(ctx)
    for name in (enc_old, enc_old + "-group-em", enc_old + "x", "-Users-other"):
        (projects / name).mkdir(parents=True)
        (projects / name / "t.jsonl").write_text(name)
    codex = ctx.base / ".codex" / "projects" / (enc_old + "-sub")
    codex.mkdir(parents=True)
    (codex / "m.md").write_text("codex memory")
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert (projects / enc_new / "t.jsonl").read_text() == enc_old
    assert (projects / (enc_new + "-group-em") / "t.jsonl").read_text() == enc_old + "-group-em"
    assert (ctx.base / ".codex" / "projects" / (enc_new + "-sub") / "m.md").read_text() == "codex memory"
    assert not (projects / enc_old).exists() and not codex.exists()
    assert (projects / (enc_old + "x")).is_dir() and (projects / "-Users-other").is_dir()
    assert len(json.loads((ctx.journal_dir / "journal.json").read_text())["projects"]) == 3
    assert cut.undo(ctx) == cut.EXIT_OK, out(ctx)
    assert (projects / enc_old / "t.jsonl").read_text() == enc_old
    assert (projects / (enc_old + "-group-em")).is_dir() and codex.is_dir()
    assert not (projects / enc_new).exists() and not (projects / (enc_new + "-group-em")).exists()


@POSIX_ONLY
def test_project_folder_dry_run_prints_a_carry_line_and_moves_nothing(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    projects, enc_old, enc_new = _project_dirs(ctx)
    (projects / (enc_old + "-x")).mkdir(parents=True)
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_OK
    assert f"would carry project folder {projects / (enc_old + '-x')} -> {projects / (enc_new + '-x')}" in out(ctx)
    assert (projects / (enc_old + "-x")).is_dir() and not (projects / (enc_new + "-x")).exists()


@POSIX_ONLY
def test_project_folder_existing_destination_is_reported_not_clobbered(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    projects, enc_old, enc_new = _project_dirs(ctx)
    (projects / enc_old).mkdir(parents=True)
    (projects / enc_old / "t.jsonl").write_text("old")
    (projects / enc_new).mkdir()
    (projects / enc_new / "t.jsonl").write_text("already here")
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_OK
    assert "would not carry project folder, destination exists" in out(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert "project folder not carried, destination exists" in out(ctx)
    assert (projects / enc_new / "t.jsonl").read_text() == "already here"
    assert (projects / enc_old / "t.jsonl").read_text() == "old"


@POSIX_ONLY
def test_project_folder_recreated_by_a_live_session_is_folded_into_the_carried_one(tmp_path):
    ctx0 = make_ctx(tmp_path)
    projects, enc_old, enc_new = _project_dirs(ctx0)

    def recreate(ctx):
        (projects / enc_old).mkdir()
        (projects / enc_old / "live.jsonl").write_text("written after the move")

    ctx = make_ctx(tmp_path, run=FakeRun(ps_out=PS_ENV_ONLY), hooks=_hooks(after_rename=recreate, sleep=lambda s: None))
    populate(ctx)
    (projects / enc_old).mkdir(parents=True)
    (projects / enc_old / "t.jsonl").write_text("before")
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert (projects / enc_new / "t.jsonl").read_text() == "before"
    assert (projects / enc_new / "live.jsonl").read_text() == "written after the move"
    assert not (projects / enc_old).exists()


@POSIX_ONLY
def test_project_folder_undo_reads_a_journal_written_before_the_carry_existed(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    path = ctx.journal_dir / "journal.json"
    journal = json.loads(path.read_text())
    del journal["projects"]
    path.write_text(json.dumps(journal))
    assert cut.undo(ctx) == cut.EXIT_OK, out(ctx)


def _over_cap_git_home(ctx, monkeypatch):
    populate(ctx)
    for i in range(3):
        (ctx.old / "extra").mkdir(exist_ok=True)
        (ctx.old / "extra" / f"o{i}.md").write_text(f"see {ctx.old}/bin\n")
    repo = ctx.old / "group-em"
    (repo / "a").mkdir(parents=True)
    (repo / ".git").mkdir()
    for i in range(14):
        (repo / "a" / f"r{i}.md").write_text(f"PM: {ctx.old}/bin\n")
    monkeypatch.setattr(cut, "_MAX_SCAN_FILES", 6)
    return repo


@POSIX_ONLY
def test_scan_cap_git_tree_files_do_not_count_and_the_ordinary_files_are_all_checked(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    repo = _over_cap_git_home(ctx, monkeypatch)
    holders = cut.scan(ctx, "unmoved")
    assert not ctx.scan_capped and "scan capped" not in out(ctx)
    owned = {Path(h.where).name for h in holders if h.kind == "file"}
    assert {"o0.md", "o1.md", "o2.md", "registry.toml"} <= owned
    roots = [h for h in holders if h.kind == "git-tree" and h.where == str(repo)]
    assert len(roots) == 1 and not roots[0].owned and "past the scan cap" in roots[0].detail
    assert len([h for h in holders if h.kind == "git-tree" and h.where != str(repo)]) <= 6


@POSIX_ONLY
def test_scan_cap_dry_run_over_a_big_git_tree_prints_no_warning_and_exits_0(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    _over_cap_git_home(ctx, monkeypatch)
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_OK, out(ctx)
    assert "scan capped" not in out(ctx)
    assert "would rewrite file" in out(ctx) and "o2.md" in out(ctx)


@POSIX_ONLY
def test_scan_cap_still_applies_to_non_git_files_beside_a_git_tree(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    _over_cap_git_home(ctx, monkeypatch)
    monkeypatch.setattr(cut, "_MAX_SCAN_FILES", 3)
    cut.scan(ctx, "unmoved")
    assert ctx.scan_capped and "scan capped" in out(ctx)


def _cwd_proc(pid, cwd):
    return {"pid": pid, "text": "/bin/zsh -l", "started": 1.0, "env_readable": True, "cwd": cwd}


@POSIX_ONLY
def test_cwd_pinned_process_refuses_apply_up_front_naming_the_pid(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    ctx.hooks["processes"] = lambda c: [_cwd_proc(77, str(c.old / "group-em")), _cwd_proc(78, str(c.base))]
    snap = snapshot(ctx)
    assert cut.apply(ctx) == cut.EXIT_REFUSED
    text = out(ctx)
    assert f"RESTART pid 77 /bin/zsh -l (working directory {ctx.old}/group-em)" in text
    assert "pid 78" not in text
    assert snapshot(ctx) == snap and not ctx.new.exists() and not ctx.journal_dir.exists()


@POSIX_ONLY
def test_cwd_pinned_process_dry_run_exits_2_and_a_sibling_prefix_is_not_inside(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    ctx.hooks["processes"] = lambda c: [_cwd_proc(77, str(c.old))]
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_REFUSED
    assert "RESTART pid 77" in out(ctx)
    (tmp_path / "other").mkdir()
    ctx2 = make_ctx(tmp_path / "other", hooks=_hooks(sleep=lambda s: None))
    populate(ctx2)
    ctx2.hooks["processes"] = lambda c: [_cwd_proc(77, str(c.old) + "-sibling")]
    assert cut.apply(ctx2) == cut.EXIT_OK, out(ctx2)


@POSIX_ONLY
def test_cwd_pinned_process_is_read_in_process_on_darwin_and_only_for_apply(tmp_path, monkeypatch):
    reads: list = []
    spawns: list = []

    def fake_cwds(deadline_s=10.0, reader=None):
        reads.append(deadline_s)
        return {91: f"{ctx.old}/example-retrieval-repo", 92: "/tmp"}

    monkeypatch.setattr(cut.proc_read, "cwds", fake_cwds)
    monkeypatch.setattr(cut.proc_read, "spawn_abandoned", lambda argv, timeout: spawns.append(argv))
    ps = "  91 Mon Nov 30 18:49:48 2026 /bin/zsh -l\n  92 Mon Nov 30 18:49:48 2026 /bin/zsh -l\n"
    ctx = make_ctx(tmp_path, run=FakeRun(ps_out=ps))
    populate(ctx)
    cut.check(ctx)
    assert not reads
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_REFUSED
    assert len(reads) == 1 and not spawns
    text = out(ctx)
    assert "RESTART pid 91" in text and "pid 92" not in text.split("RESTART", 1)[1]


@POSIX_ONLY
def test_darwin_cwds_fall_back_to_abandoned_lsof_when_in_process_read_is_unavailable(tmp_path, monkeypatch):
    def unavailable(deadline_s=10.0, reader=None):
        raise cut.proc_read.ProcReadUnavailable("psutil is not installed")

    seen: list = []

    def fake_spawn(argv, timeout):
        seen.append((list(argv), timeout))
        return "p91\nn/work/a\np92\nn/work/b\n"

    monkeypatch.setattr(cut.proc_read, "cwds", unavailable)
    monkeypatch.setattr(cut.proc_read, "spawn_abandoned", fake_spawn)
    ctx = make_ctx(tmp_path, platform="darwin")
    assert cut._darwin_cwds(ctx) == {91: "/work/a", 92: "/work/b"}
    assert seen == [(["lsof", "-a", "-d", "cwd", "-Fpn"], 30)]


@POSIX_ONLY
def test_default_processes_degrade_when_psutil_is_absent_and_lsof_never_exits(tmp_path, monkeypatch):
    import signal
    import time

    pidfile = tmp_path / "lsof.pids"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "lsof"
    fake.write_text(f'#!/bin/sh\necho $$ >> "{pidfile}"\nsleep 600 &\nexec sleep 600\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(cut.proc_read, "psutil", None)
    real_spawn = cut.proc_read.spawn_abandoned
    budgets: list = []

    def short(argv, timeout):
        budgets.append(timeout)
        return real_spawn(argv, 0.5)

    monkeypatch.setattr(cut.proc_read, "spawn_abandoned", short)
    ps = "  91 1 ?? Mon Nov 30 18:49:48 2026 /bin/zsh -l\n"
    ctx = make_ctx(tmp_path, platform="darwin", run=FakeRun(ps_out=ps))
    try:
        t0 = time.monotonic()
        procs = cut._default_processes(ctx, with_cwd=True)
        assert time.monotonic() - t0 < 30
        assert budgets == [30]
        assert procs and all("cwd" not in p for p in procs)
        assert "lsof unavailable" in out(ctx)
    finally:
        if pidfile.exists():
            for line in pidfile.read_text().split():
                try:
                    os.killpg(int(line), signal.SIGKILL)
                except (OSError, ValueError):
                    pass


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc/<pid>/cwd")
def test_cwd_pinned_process_is_read_from_proc_on_linux(tmp_path, monkeypatch):
    ps = f"  {os.getpid()} Mon Nov 30 18:49:48 2026 /usr/bin/python3 x\n"
    ctx = make_ctx(tmp_path, platform="linux", run=FakeRun(ps_out=ps))
    populate(ctx)
    monkeypatch.chdir(ctx.old / "bin")
    procs = cut._default_processes(ctx, with_cwd=True)
    assert [Path(p["cwd"]).resolve() for p in procs] == [(ctx.old / "bin").resolve()]
    assert "cwd" not in cut._default_processes(ctx)[0]


def _many_repos_home(ctx, n):
    for i in range(n):
        repo = ctx.new / f"repo{i}"
        (repo / ".git").mkdir(parents=True)
        (repo / "a.md").write_text("x")


@POSIX_ONLY
def test_scan_repo_cap_stops_walking_and_is_never_reported_clean(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    _many_repos_home(ctx, 5)
    monkeypatch.setattr(cut, "_MAX_SCAN_REPOS", 2)
    assert cut.check(ctx) == cut.EXIT_DIRTY
    assert ctx.scan_capped and "git repos" in out(ctx)


@POSIX_ONLY
def test_scan_repo_cap_not_hit_stays_clean(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    _many_repos_home(ctx, 2)
    monkeypatch.setattr(cut, "_MAX_SCAN_REPOS", 2)
    assert cut.check(ctx) == cut.EXIT_OK
    assert not ctx.scan_capped


def test_ps_listing_carries_ppid_on_darwin_and_linux(tmp_path):
    ps = f"  21 7 Mon Nov 30 18:49:48 2026 /usr/bin/python3 /x/{OLD_NAME}/a.py\n  22 Tue Dec  1 01:02:03 2026 /bin/ls\n"
    for platform in ("darwin", "linux"):
        run = FakeRun(ps_out=ps)
        ctx = make_ctx(tmp_path, platform=platform, run=run)
        procs = cut._default_processes(ctx)
        assert [(p["pid"], p.get("ppid")) for p in procs] == [(21, 7), (22, None)]
        assert ["ps", "-axeww" if platform == "darwin" else "-axww", "-o", "pid=,ppid=,tty=,lstart=,command="] in run.calls
        holder = cut._scan_processes(ctx, None)[0]
        assert holder.data["ppid"] == 7 and holder.data["pid"] == 21
        assert "tty" not in holder.data


@pytest.mark.parametrize("platform,none_tty,term_tty", [("darwin", "??", "ttys003"), ("linux", "?", "pts/0")])
def test_ps_listing_records_tty_and_normalises_no_terminal_to_empty(tmp_path, platform, none_tty, term_tty):
    ps = (
        f"  31583     1 {none_tty}  Mon Nov 30 18:49:48 2026 /usr/bin/python3 /x/{OLD_NAME}/scripts/lsp_front.py --serve\n"
        f"  31600   500 {term_tty}  Mon Nov 30 18:49:49 2026 /x/{OLD_NAME}/bin/grok-coordinator\n"
    )
    run = FakeRun(ps_out=ps)
    ctx = make_ctx(tmp_path, platform=platform, run=run)
    holders = cut._scan_processes(ctx, None)
    assert [(h.data["pid"], h.data["tty"]) for h in holders] == [(31583, ""), (31600, term_tty)]
    assert sum(1 for c in run.calls if c[0] == "ps") <= (2 if platform == "darwin" else 1)


def _owned_ctx(tmp_path, procs, platform="darwin"):
    """A populated box whose pinned holders are `procs` (pid, ppid, argv), stoppable through injected hooks."""
    run = FakeRun()
    ctx = make_ctx(tmp_path, platform=platform, run=run, hooks=_hooks(sleep=lambda s: None))
    populate(ctx)
    live = {pid for pid, _pp, _argv in procs}
    signals = []

    def listing(c):
        if not c.old.exists():
            return []
        return [
            {"pid": pid, "ppid": pp, "text": argv, "argv": argv, "argv_exact": True, "started": 1.0,
             "env_readable": True}
            for pid, pp, argv in procs if pid in live
        ]

    def sig(c, pid, name):
        signals.append((pid, name))
        live.discard(pid)

    ctx.hooks.update(processes=listing, alive=lambda c, pids: [p for p in pids if p in live], signal=sig)
    return ctx, run, live, signals


def _owned_argv(ctx, tail=""):
    return f"/usr/bin/python3 {ctx.old}/unimatrix/autolink.py{tail}"


@POSIX_ONLY
def test_apply_and_undo_own_the_services_and_their_child_pids(tmp_path):
    ctx, run, live, signals = _owned_ctx(tmp_path, [])
    procs = [(5001, 1, _owned_argv(ctx)), (5002, 5001, f"/bin/helper {ctx.old}/x")]
    live.update({5001, 5002})
    ctx.hooks["processes"] = lambda c: [
        {"pid": pid, "ppid": pp, "text": a, "argv": a, "argv_exact": True, "started": 1.0, "env_readable": True}
        for pid, pp, a in procs if pid in live and c.old.exists()
    ]
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_OK, out(ctx)
    text = out(ctx)
    assert "would stop launchd com.unimatrix.autolink" in text and "would stop pid 5001 (started by" in text
    assert "would start launchd com.project-rag.daemon from the new home" in text
    assert not signals and not ctx.journal_dir.exists()
    ctx.out = io.StringIO()
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert sorted(p for p, _n in signals) == [5001, 5002] and {n for _p, n in signals} == {"TERM"}
    boots = [c for c in run.calls if c[:2] == ["launchctl", "bootout"]]
    assert sorted(c[2] for c in boots) == ["gui/501/com.project-rag.daemon", "gui/501/com.unimatrix.autolink"]
    starts = [c for c in run.calls if c[:2] == ["launchctl", "bootstrap"]]
    assert len(starts) == 2
    for c in starts:
        assert NEW_NAME in Path(c[3]).read_text(errors="replace") or NEW_NAME in str(plistlib.loads(Path(c[3]).read_bytes()))
    journal = json.loads((ctx.journal_dir / "journal.json").read_text())
    assert [a["label"] for a in journal["agents"] if a["kind"] == "launchd" and a["owned"]] and journal["status"] == "applied"
    assert ctx.new.is_dir() and not os.path.lexists(ctx.old)
    run.calls.clear()
    assert cut.main(["undo"], ctx) == cut.EXIT_OK, out(ctx)
    assert ctx.old.is_dir() and not ctx.new.exists()
    assert len([c for c in run.calls if c[:2] == ["launchctl", "bootout"]]) == 2
    restarts = [c for c in run.calls if c[:2] == ["launchctl", "bootstrap"]]
    assert len(restarts) == 2
    for c in restarts:
        assert OLD_NAME in str(plistlib.loads(Path(c[3]).read_bytes()))


@POSIX_ONLY
def test_a_foreign_pinned_pid_refuses_before_anything_is_stopped(tmp_path):
    ctx, run, live, signals = _owned_ctx(tmp_path, [])
    procs = [
        (5001, 1, _owned_argv(ctx)),
        (6001, 1, f"/usr/bin/python3 {ctx.old}/router.py"),
        (6002, None, f"/usr/bin/python3 {ctx.old}/unimatrix/orphan-less.py"),
    ]
    ctx.hooks["processes"] = lambda c: [
        {"pid": pid, "ppid": pp, "text": a, "argv": a, "argv_exact": True, "started": 1.0, "env_readable": True}
        for pid, pp, a in procs
    ]
    snap = snapshot(ctx)
    for dry in (True, False):
        ctx.out = io.StringIO()
        assert cut.apply(ctx, dry_run=dry) == cut.EXIT_REFUSED
        text = out(ctx)
        assert "RESTART pid 6001" in text and "RESTART pid 5001" not in text
    assert not signals and snapshot(ctx) == snap and not ctx.journal_dir.exists()
    assert not [c for c in run.calls if c[0] == "launchctl" and c[1] in ("bootout", "bootstrap")]


def _lifecycle_procs(ctx, with_foreign):
    py = "/usr/bin/python3"
    procs = [
        (7001, 1, f"{py} {ctx.old}/scripts/lsp_front.py --serve --runtime {ctx.old}/runtime/lsp-front", ""),
        (7002, 1, f"{ctx.old}/bin/grok-coordinator", ""),
        (7003, 7100, f"{py} {ctx.old}/scripts/rag_fleet_register.py", ""),
    ]
    if with_foreign:
        procs.append((6001, 1, f"{py} {ctx.old}/router.py", ""))
    return procs


def _install_lifecycle_listing(ctx, procs, live):
    ctx.hooks["processes"] = lambda c: [
        {"pid": pid, "ppid": pp, "text": a, "argv": a, "argv_exact": True, "started": 1.0,
         "env_readable": True, "tty": tty}
        for pid, pp, a, tty in procs if pid in live and c.old.exists()
    ]


@POSIX_ONLY
def test_dry_run_plans_daemons_and_transient_child_and_refuses_only_the_foreign_pid(tmp_path):
    ctx, run, live, signals = _owned_ctx(tmp_path, [])
    sleeps = []
    ctx.hooks["sleep"] = sleeps.append
    procs = _lifecycle_procs(ctx, with_foreign=True)
    live.update(p[0] for p in procs)
    _install_lifecycle_listing(ctx, procs, live)
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_REFUSED
    restarts = [ln for ln in out(ctx).splitlines() if ln.startswith("RESTART")]
    assert len(restarts) == 1 and "pid 6001 " in restarts[0]
    live.discard(6001)
    ctx.out = io.StringIO()
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_OK, out(ctx)
    text = out(ctx)
    assert not [ln for ln in text.splitlines() if ln.startswith("RESTART")]
    assert not [ln for ln in text.splitlines() if ln.startswith("would start") and "pid" in ln]
    assert text.count("(on-demand, respawns from the new home)") == 2
    assert "would wait out pid 7003 (transient child)" in text
    assert not signals and not sleeps and not ctx.journal_dir.exists()


@POSIX_ONLY
def test_real_apply_stops_daemons_waits_out_transient_and_relaunches_nothing(tmp_path):
    ctx, run, live, signals = _owned_ctx(tmp_path, [])
    sleeps = []
    ctx.hooks["sleep"] = sleeps.append
    procs = _lifecycle_procs(ctx, with_foreign=False)
    live.update(p[0] for p in procs)
    _install_lifecycle_listing(ctx, procs, live)
    ticks = iter(range(1, 10000))
    ctx.clock = lambda: float(next(ticks))
    ctx.hooks["alive"] = lambda c, pids: [p for p in pids if p in live and not (p == 7003 and len(sleeps) >= 2)]
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    assert sorted(p for p, _n in signals) == [7001, 7002] and {n for _p, n in signals} == {"TERM"}
    assert len(sleeps) >= 2
    journal = json.loads((ctx.journal_dir / "journal.json").read_text())
    entries = [a for a in journal["agents"] if a["kind"] == "process"]
    assert sorted(a["pid"] for a in entries) == [7001, 7002, 7003] and all(a["owned"] for a in entries)
    assert not [c for c in run.calls if any(str(p) in " ".join(c) for p in (7001, 7002, 7003))]


def test_owned_service_that_survives_the_stop_undoes_and_restarts_from_the_old_home(tmp_path):
    ctx, run, live, signals = _owned_ctx(tmp_path, [])
    procs = [(5001, 1, _owned_argv(ctx))]
    live.add(5001)
    ctx.hooks["processes"] = lambda c: [
        {"pid": 5001, "ppid": 1, "text": procs[0][2], "argv": procs[0][2], "argv_exact": True, "started": 1.0, "env_readable": True}
    ] if c.old.exists() else []
    ctx.hooks["signal"] = lambda c, pid, name: signals.append((pid, name))
    ctx.clock = iter(x * 0.1 for x in range(1, 10000)).__next__
    assert cut.apply(ctx) == cut.EXIT_UNDONE, out(ctx)
    assert ("5001", "KILL") == (str(signals[-1][0]), signals[-1][1])
    assert ctx.old.is_dir() and not ctx.new.exists()
    assert [c for c in run.calls if c[:2] == ["launchctl", "bootstrap"]]


def test_check_and_apply_print_the_authorized_keys_line_to_change(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    keys = ctx.base / ".ssh" / "authorized_keys"
    ambiguous = f'restrict,environment="X={ctx.old}/y",command="/bin/other.sh" {KEY_BODY}3 c@box\n'
    keys.write_text(keys.read_text() + ambiguous)
    cut.check(ctx, quiet=True)
    assert f"{keys}:5: restrict,environment" in out(ctx) and "...example3 c@box" in out(ctx)
    assert KEY_BODY not in out(ctx)
    ctx.out = io.StringIO()
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_OK
    assert f"{keys}:5:" in out(ctx) and f"change {OLD_NAME} to {NEW_NAME} by hand" in out(ctx)


@pytest.mark.skipif(sys.platform != "darwin", reason="launchd definitions and the real ps listing")
def test_cli_dry_run_live_children_owned_pass_and_foreign_refuses(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    _forwarder_script(ctx.old / "bin" / "coordinator-settings-home")
    (ctx.old / "bin" / "coordinator-invoke").write_bytes(NEW_NAME.encode())
    sleeper = "import time; time.sleep(60)"
    env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_SETTINGS_HOME"}
    env.update(CLAUDE_HOME=str(ctx.base), HOME=str(ctx.base), PYTHONPATH=str(REPO))
    kids = []

    def spawn(*tail):
        p = subprocess.Popen([sys.executable, "-c", sleeper, *tail], env={"PATH": os.environ["PATH"]})
        kids.append(p)
        return p

    def cli():
        return subprocess.run(
            [sys.executable, "-m", "coordinator_core.install.settings_home_cutover", "apply", "--dry-run"],
            env=env, cwd=REPO, capture_output=True, text=True, timeout=120,
        )

    try:
        owned = spawn(f"{ctx.old}/unimatrix/autolink.py")
        r = cli()
        restarts = [ln for ln in r.stdout.splitlines() if ln.startswith("RESTART")]
        assert not [ln for ln in restarts if f"pid {owned.pid} " in ln], r.stdout
        if not restarts:
            assert r.returncode == 0, r.stdout + r.stderr
            assert "would stop" in r.stdout and "would start launchd" in r.stdout
        foreign = spawn(f"{ctx.old}/router.py")
        r = cli()
        assert r.returncode == cut.EXIT_REFUSED, r.stdout + r.stderr
        restarts = [ln for ln in r.stdout.splitlines() if ln.startswith("RESTART")]
        assert [ln for ln in restarts if f"pid {foreign.pid} " in ln]
        assert not [ln for ln in restarts if f"pid {owned.pid} " in ln]
        assert owned.poll() is None and foreign.poll() is None
    finally:
        for p in kids:
            p.kill()
            p.wait()


def _engine_repo(tmp_path, *blobs):
    """A throwaway git repo whose object store holds exactly `blobs`."""
    repo = tmp_path / "engine"
    git_setup.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    for blob in blobs:
        subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"], input=blob, check=True, capture_output=True)
    return repo


def _real_git_run():
    run = FakeRun()
    run.real_git = True
    return run


def _shipped_source():
    return f'new, legacy = base / "{NEW_NAME}", base / "{OLD_NAME}"\n'.encode()


def _git_calls(run):
    return [c for c in run.calls if c[0] == "git"]


@POSIX_ONLY
def test_shipped_source_reinstalled_after_the_rewrite_is_not_a_holder(tmp_path):
    shipped = _shipped_source()
    repo = _engine_repo(tmp_path, shipped)
    run = _real_git_run()

    def reinstall(c):
        (c.new / "unimatrix" / "paths.py").write_bytes(shipped)

    ctx = make_ctx(tmp_path, run=run, hooks=_hooks(engine_clone=lambda c: repo, after_unquiesce=reinstall))
    populate(ctx)
    (ctx.old / "unimatrix").mkdir(exist_ok=True)
    (ctx.old / "unimatrix" / "paths.py").write_bytes(shipped)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    journal = json.loads((ctx.journal_dir / "journal.json").read_text())
    assert not [e for e in journal["files"] if e["path"].endswith("paths.py")]
    assert (ctx.new / "unimatrix" / "paths.py").read_bytes() == shipped
    assert cut.check(ctx) == cut.EXIT_OK
    assert "shipped-source file(s)" in out(ctx)
    assert len(_git_calls(run)) == 3


@POSIX_ONLY
def test_a_locally_edited_copy_of_shipped_source_stays_a_holder_and_crlf_folds(tmp_path):
    shipped = _shipped_source()
    repo = _engine_repo(tmp_path, shipped)
    ctx = make_ctx(tmp_path, run=_real_git_run(), hooks=_hooks(engine_clone=lambda c: repo))
    populate(ctx)
    (ctx.old / "unimatrix").mkdir(exist_ok=True)
    (ctx.old / "unimatrix" / "paths.py").write_bytes(shipped + b"# edited here\n")
    (ctx.old / "unimatrix" / "crlf.py").write_bytes(shipped.replace(b"\n", b"\r\n"))
    owned = {Path(h.where).name for h in cut.scan(ctx) if h.kind == "file"}
    assert "paths.py" in owned and "crlf.py" not in owned


@POSIX_ONLY
def test_shipped_source_from_a_second_source_clone_is_not_a_holder(tmp_path):
    shipped = _shipped_source()
    engine = _engine_repo(tmp_path)
    other = tmp_path / "other"
    git_setup.run(["git", "init", "-q", str(other)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(other), "hash-object", "-w", "--stdin"], input=shipped, check=True, capture_output=True)
    ctx = make_ctx(tmp_path, run=_real_git_run(), hooks=_hooks(engine_clone=lambda c: [engine, other]))
    populate(ctx)
    (ctx.old / "unimatrix").mkdir(exist_ok=True)
    (ctx.old / "unimatrix" / "paths.py").write_bytes(shipped)
    (ctx.old / "unimatrix" / "local.py").write_bytes(shipped + b"# edited here\n")
    owned = {Path(h.where).name for h in cut.scan(ctx) if h.kind == "file"}
    assert "paths.py" not in owned and "local.py" in owned


def test_a_file_inside_a_serve_snapshot_is_not_a_holder(tmp_path):
    def no_clone(c):
        raise OSError("no checkout")

    ctx = make_ctx(tmp_path, hooks=_hooks(engine_clone=no_clone))
    populate(ctx)
    snap = ctx.old / "project-rag" / "serve" / "abc123"
    (snap / "pkg").mkdir(parents=True)
    (snap / "SERVE_SNAPSHOT.json").write_text('{"schema": 1}')
    (snap / "pkg" / "reader.py").write_bytes(_shipped_source())
    (ctx.old / "loose.py").write_bytes(_shipped_source())
    owned = {Path(h.where).name for h in cut.scan(ctx) if h.kind == "file"}
    assert "reader.py" not in owned and "loose.py" in owned


@POSIX_ONLY
def test_the_shipped_filter_fails_closed_without_an_engine_checkout(tmp_path):
    def no_clone(c):
        raise OSError("no checkout")

    ctx = make_ctx(tmp_path, hooks=_hooks(engine_clone=no_clone))
    populate(ctx)
    (ctx.old / "unimatrix").mkdir(exist_ok=True)
    (ctx.old / "unimatrix" / "paths.py").write_bytes(_shipped_source())
    assert "paths.py" in {Path(h.where).name for h in cut.scan(ctx) if h.kind == "file"}
    assert "shipped-source filter unavailable" in out(ctx)


@POSIX_ONLY
@pytest.mark.parametrize("fmt", [plistlib.FMT_XML, plistlib.FMT_BINARY])
def test_undo_swaps_the_home_back_in_a_plist_rewritten_after_the_rewrite(tmp_path, fmt):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    plist = ctx.base / "Library" / "LaunchAgents" / "com.unimatrix.autolink.plist"
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    plist.write_bytes(plistlib.dumps({
        "Label": "com.unimatrix.autolink", "RunAtLoad": True,
        "ProgramArguments": ["/usr/bin/python3", f"{ctx.new}/unimatrix/autolink.py"],
    }, fmt=fmt))
    assert cut.undo(ctx) == cut.EXIT_OK, out(ctx)
    args = plistlib.loads(plist.read_bytes())["ProgramArguments"]
    assert args[1] == f"{ctx.old}/unimatrix/autolink.py"
    assert ctx.old.is_dir() and not ctx.new.exists()


@POSIX_ONLY
def test_undo_swap_back_in_authorized_keys_touches_only_relay_forced_commands(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    keys = ctx.base / ".ssh" / "authorized_keys"
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    plain = f"ssh-rsa AAAAplain keep@box # {ctx.new}\n"
    keys.write_text(keys.read_text() + plain)
    assert cut.undo(ctx) == cut.EXIT_OK, out(ctx)
    text = keys.read_text()
    assert plain in text
    assert f"python3 {ctx.old}/unimatrix/unimatrix-file-relay.py" in text
    assert f"{ctx.new}/unimatrix/unimatrix-relay.py" not in text


@POSIX_ONLY
def test_undo_leaves_a_reinstalled_shipped_blob_unswapped_and_swaps_an_unshipped_one(tmp_path):
    ctx0 = make_ctx(tmp_path)
    shipped = f'{{"cmd": "{ctx0.new}/unimatrix/hook.py", "v": 2}}'.encode()
    repo = _engine_repo(tmp_path, shipped)
    ctx = make_ctx(tmp_path, run=_real_git_run(), hooks=_hooks(engine_clone=lambda c: repo))
    populate(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    hooks_json, zshrc = ctx.base / ".codex" / "hooks.json", ctx.base / ".zshrc"
    hooks_json.write_bytes(shipped)
    zshrc.write_text(f"export P={ctx.new}/bin\n")
    assert cut.undo(ctx) == cut.EXIT_OK, out(ctx)
    assert hooks_json.read_bytes() == shipped
    assert zshrc.read_text() == f"export P={ctx.old}/bin\n"


@POSIX_ONLY
def test_apply_reruns_undo_on_a_leftover_undo_incomplete_journal(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    zshrc = ctx.base / ".zshrc"
    before = zshrc.read_bytes()
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    zshrc.unlink()
    zshrc.mkdir()
    assert cut.undo(ctx) == cut.EXIT_STUCK
    status = lambda: json.loads((ctx.journal_dir / "journal.json").read_text())["status"]
    assert status() == "undo-incomplete"

    ctx.out = io.StringIO()
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_REFUSED
    assert "would refuse" in out(ctx) and f"could not restore {zshrc}" in out(ctx)
    assert status() == "undo-incomplete" and not (ctx.journal_dir / "archive").exists()

    assert cut.apply(ctx) == cut.EXIT_REFUSED
    assert f"could not restore {zshrc}" in out(ctx).split("still incomplete", 1)[1]
    assert "nothing was changed" not in out(ctx)
    assert status() == "undo-incomplete" and ctx.old.is_dir() and not ctx.new.exists()

    zshrc.rmdir()
    zshrc.write_bytes(before)
    ctx.out = io.StringIO()
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_OK
    assert "would re-run undo" in out(ctx) and status() == "undo-incomplete"
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    archived = list((ctx.journal_dir / "archive").iterdir())
    assert len(archived) == 1 and archived[0].name.endswith("-undo-incomplete")
    assert json.loads((archived[0] / "journal.json").read_text())["status"] == "undone"
    assert (archived[0] / "backups").is_dir()
    assert status() == "applied"


class LaunchctlRun(FakeRun):
    """A FakeRun that tracks which launchd labels are loaded; `refuse` labels never bootstrap."""

    def __init__(self, loaded, refuse=()):
        super().__init__()
        self.loaded = set(loaded)
        self.refuse = set(refuse)

    def __call__(self, argv, env=None, timeout=30, input=None):
        if argv[0] == "launchctl" and argv[1] in ("bootout", "bootstrap", "print"):
            label = argv[-1].replace("\\", "/").rsplit("/", 1)[-1] if argv[1] != "bootstrap" else json_label(argv[-1])
            self.calls.append(list(argv))
            if argv[1] == "bootout":
                self.loaded.discard(label)
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv[1] == "bootstrap":
                ok = label not in self.refuse
                if ok:
                    self.loaded.add(label)
                return subprocess.CompletedProcess(argv, 0 if ok else 5, "", "")
            return subprocess.CompletedProcess(argv, 0 if label in self.loaded else 113, "", "")
        return super().__call__(argv, env=env, timeout=timeout, input=input)


def json_label(plist_path):
    return plistlib.loads(Path(plist_path).read_bytes())["Label"]


OWNED_LABELS = {"com.unimatrix.autolink", "com.project-rag.daemon"}


def _launchctl_ctx(tmp_path, refuse=("com.other.agent",)):
    run = LaunchctlRun(OWNED_LABELS | {"com.other.agent"}, refuse)
    ctx = make_ctx(tmp_path, run=run, hooks=_hooks(sleep=lambda s: None))
    populate(ctx)
    (ctx.base / "Library" / "LaunchAgents" / "com.other.agent.plist").write_bytes(plistlib.dumps({
        "Label": "com.other.agent", "ProgramArguments": ["/bin/sh", f"{ctx.old}/other.sh"],
    }))
    procs = [(5001, 1, _owned_argv(ctx))]
    live = {5001}
    ctx.hooks.update(
        processes=lambda c: [
            {"pid": pid, "ppid": pp, "text": a, "argv": a, "argv_exact": True, "started": 1.0, "env_readable": True}
            for pid, pp, a in procs if pid in live and c.old.exists()
        ],
        alive=lambda c, pids: [p for p in pids if p in live],
        signal=lambda c, pid, name: live.discard(pid),
    )
    return ctx, run


def test_a_dry_run_over_a_malformed_leftover_journal_refuses_without_crashing(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    jpath = ctx.journal_dir / "journal.json"
    journal = json.loads(jpath.read_text())
    journal["status"] = "undo-incomplete"
    del journal["files"]
    jpath.write_text(json.dumps(journal))
    ctx.out = io.StringIO()
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_REFUSED
    assert "would refuse" in out(ctx) and "could not read the leftover journal" in out(ctx)


@POSIX_ONLY
def test_a_refused_leftover_journal_apply_leaves_every_service_loaded(tmp_path):
    ctx, run = _launchctl_ctx(tmp_path, refuse=())
    zshrc = ctx.base / ".zshrc"
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    run.refuse = {"com.other.agent"}
    zshrc.unlink()
    zshrc.mkdir()
    assert cut.undo(ctx) == cut.EXIT_STUCK
    run.loaded.clear()
    ctx.out = io.StringIO()
    assert cut.apply(ctx) == cut.EXIT_REFUSED
    assert OWNED_LABELS <= run.loaded, out(ctx)
    assert "nothing was changed" not in out(ctx)
    assert "com.other.agent" in out(ctx)


@POSIX_ONLY
def test_a_leftover_journal_with_a_live_rewritten_file_settles_and_apply_proceeds(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    zshrc = ctx.base / ".zshrc"
    zshrc.write_text("export WRITER=1\n")
    journal = json.loads((ctx.journal_dir / "journal.json").read_text())
    journal["status"] = "undo-incomplete"
    journal["errors"] = ["left as is, changed since the rewrite"]
    (ctx.journal_dir / "journal.json").write_text(json.dumps(journal))
    ctx.out = io.StringIO()
    assert cut.apply(ctx, dry_run=True) == cut.EXIT_OK, out(ctx)
    ctx.out = io.StringIO()
    assert cut.apply(ctx) == cut.EXIT_OK, out(ctx)
    archived = list((ctx.journal_dir / "archive").iterdir())
    assert json.loads((archived[0] / "journal.json").read_text())["status"] == "undone"
    assert ctx.new.is_dir() and not ctx.old.exists()


@POSIX_ONLY
@pytest.mark.parametrize("refusal", ["neither", "both", "preflight"])
def test_every_early_refusal_leaves_each_launchd_label_loaded(tmp_path, refusal):
    run = LaunchctlRun(OWNED_LABELS)
    hooks = _hooks(preflight=lambda c: (refusal != "preflight", "no"))
    ctx = make_ctx(tmp_path, run=run, hooks=hooks)
    if refusal != "neither":
        populate(ctx)
    if refusal == "both":
        ctx.new.mkdir()
        (ctx.new / "x").write_text("x")
    assert cut.apply(ctx) == cut.EXIT_REFUSED
    assert run.loaded == OWNED_LABELS, out(ctx)
