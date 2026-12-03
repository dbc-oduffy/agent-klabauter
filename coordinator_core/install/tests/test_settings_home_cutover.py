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

REPO = Path(__file__).resolve().parents[3]
OLD_NAME = cut.SOURCE_DIR_NAME
NEW_NAME = cut.SETTINGS_DIR_NAME
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="posix file modes and shebang forwarders")


class FakeRun:
    def __init__(self, ps_out="", getenv=None):
        self.ps_out = ps_out
        self.getenv = getenv or {}
        self.calls = []

    def __call__(self, argv, env=None, timeout=30):
        self.calls.append(list(argv))
        out = ""
        if argv[0] == "ps":
            out = self.ps_out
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
    proc = [{"pid": 77, "text": f"C:/x/{OLD_NAME}/bin/tool", "started": 1.0, "env_readable": True}]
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


def test_undo_without_journal_is_refused(tmp_path):
    assert cut.undo(make_ctx(tmp_path)) == cut.EXIT_REFUSED


@POSIX_ONLY
def test_undo_leaves_a_file_edited_after_the_rewrite(tmp_path):
    ctx = make_ctx(tmp_path)
    populate(ctx)
    assert cut.apply(ctx) == cut.EXIT_OK
    (ctx.base / ".zshrc").write_text("export EDITED=1\n")
    assert cut.undo(ctx) == cut.EXIT_STUCK
    assert (ctx.base / ".zshrc").read_text() == "export EDITED=1\n"
    assert "changed since the rewrite" in out(ctx)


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
        def __call__(self, argv, env=None, timeout=30):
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
        def __call__(self, argv, env=None, timeout=30):
            self.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, f"10\t100\tC:\\{OLD_NAME}\\bin\\t.exe\n11\t200\tcalc\n", "")

    ctx = make_ctx(tmp_path, platform="win32", run=Run(), hooks=_hooks())
    procs = cut._default_processes(ctx)
    assert [(p["pid"], p["started"], p["env_readable"]) for p in procs] == [(10, 100.0, False), (11, 200.0, False)]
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
