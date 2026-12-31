"""`percolate-round --no-publish` performs no remote push of any ref and takes no remote slot.

Driven through the real `_cmd_round` with `--source-ref <sha> --door-prebuilt-out <dir>` against a
real source repo and bare origin; every `subprocess.run`/`Popen` spawn is recorded.
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.percolate import publish_slot as slot_mod
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

from . import test_percolate_round as base

pytestmark = pytest.mark.complete
REAL_SOURCE_PREFLIGHT = True
REAL_SHIPPED_SHA = True

_mod = base._mod
_NC = no_console_creationflags()
_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


_REAL_RUN = subprocess.run


def _git(cwd: Path, *args: str) -> str:
    kwargs = dict(capture_output=True, text=True, check=True, env={**os.environ, **_GIT_ENV}, **_NC)
    if args[0] == "for-each-ref":  # read while `subprocess.run` is patched
        return _REAL_RUN(["git", "-C", str(cwd), "for-each-ref", *args[1:]], **kwargs).stdout.strip()
    return git_setup.run(["git", "-C", str(cwd), *args], **kwargs).stdout.strip()


def _is_push(cmd) -> bool:
    argv = [str(c) for c in cmd]
    return bool(argv) and Path(argv[0]).stem == "git" and "push" in argv


class _Round:
    """Records every spawn; a git spawn inside the source repo runs for real, the rest hit the canned spy."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.spawns: list = []
        self.acquires: list = []
        self.locks_held_at_acquire: list = []
        self.lock_depth = 0
        self.lock_entries = 0

        origin = tmp_path / "origin.git"
        self.source = tmp_path / "source"
        git_setup.run(["git", "init", "-q", "--bare", str(origin)], check=True, **_NC)
        git_setup.run(["git", "init", "-q", "-b", "main", str(self.source)], check=True, **_NC)
        _git(self.source, "remote", "add", "origin", str(origin))
        (self.source / "f.txt").write_text("one\n", encoding="utf-8")
        _git(self.source, "add", "f.txt")
        _git(self.source, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "one")
        _git(self.source, "push", "-q", "-u", "origin", "main")
        self.sha = _git(self.source, "rev-parse", "HEAD")
        self.origin = origin

    def run(self, *, no_publish: bool, named: bool = True, dest_root: bool = False) -> int:
        tmp_path, monkeypatch = self.tmp_path, self.monkeypatch
        dest = tmp_path / "dest"
        self.real_roots = [str(self.source)]
        if dest_root:
            clone = tmp_path / "clone"
            for repo in (dest, clone):
                _REAL_RUN(["git", "clone", "-q", "-b", "main", str(self.origin), str(repo)], check=True, **_NC)
                self.real_roots += [str(repo), os.path.realpath(repo)]
        else:
            dest.mkdir()
        ci_dir = dest / ".github" / "scripts"
        ci_dir.mkdir(parents=True)
        (ci_dir / "run-all-checks.py").write_text("", encoding="utf-8")
        percolate_root = tmp_path / "percolate-root"
        (percolate_root / "setup").mkdir(parents=True)
        out_dir = tmp_path / "door-out"

        spy = base._SubprocessSpy(
            dryrun_stdout=base._dryrun_stdout(), real_stdout=base._real_stdout(),
            parse2_stdout=base._parse2_stdout(False),
        )
        base._install_manifest_stub(monkeypatch, spy)
        base._install_sibling_cli_stub(monkeypatch, spy)
        base._stub_destination_head(monkeypatch, dest)
        base._install_commit_pipeline_stub(monkeypatch)
        monkeypatch.setattr(Path, "exists", lambda self: True)

        real_run, real_popen = subprocess.run, subprocess.Popen
        import coordinator_core.percolate.source_preflight as preflight

        real_preflight = preflight.check_source_published
        in_preflight = []

        def _preflight(*a, **kw):
            in_preflight.append(True)
            try:
                return real_preflight(*a, **kw)
            finally:
                in_preflight.pop()

        monkeypatch.setattr(preflight, "check_source_published", _preflight)
        monkeypatch.setattr(preflight, "source_withholding", lambda *a, **k: preflight.Withholding())

        def _real(cmd, kw) -> bool:
            argv = [str(c) for c in cmd]
            at_source = str(kw.get("cwd") or "") in self.real_roots or (
                "-C" in argv and argv[argv.index("-C") + 1] in self.real_roots
            )
            return bool(in_preflight) or at_source or str(self.origin) in argv

        def _run(cmd, *a, **kw):
            self.spawns.append([str(c) for c in cmd])
            if _real(cmd, kw):
                return real_run(cmd, *a, **kw)
            return spy(cmd, **kw)

        def _popen(cmd, *a, **kw):
            self.spawns.append([str(c) for c in cmd])
            if _real(cmd, kw):
                return real_popen(cmd, *a, **kw)
            raise AssertionError(f"unexpected Popen: {cmd!r}")

        monkeypatch.setattr(subprocess, "run", _run)
        monkeypatch.setattr(subprocess, "Popen", _popen)
        monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(self.source))
        monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
        monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)
        monkeypatch.setattr(_mod, "_field7_preflight", lambda *a, **k: None)
        monkeypatch.setattr(_mod.sys.stdin, "isatty", lambda: True)

        monkeypatch.setattr(slot_mod, "slot_remote", lambda root: "origin")
        monkeypatch.setattr(slot_mod, "mirror_name", lambda root: "klabauter")

        def _acquire(root, holder, **kw):
            self.acquires.append(root)
            self.locks_held_at_acquire.append(self.lock_depth)
            return holder.token()

        monkeypatch.setattr(slot_mod, "acquire_slot", _acquire)
        monkeypatch.setattr(slot_mod, "confirm_slot", lambda *a, **k: None)
        monkeypatch.setattr(slot_mod, "release_slot", lambda *a, **k: True)
        monkeypatch.setattr(
            slot_mod, "make_holder", lambda sid: slot_mod.SlotHolder("box-a", 4242, "sess", "ab12cd34")
        )

        real_lock = _mod._round_held_lock

        @contextlib.contextmanager
        def _lock(*a, **kw):
            self.lock_entries += 1
            self.lock_depth += 1
            try:
                with real_lock(*a, **kw):
                    yield
            finally:
                self.lock_depth -= 1

        monkeypatch.setattr(_mod, "_round_held_lock", _lock)

        argv = [
            "alpha", "--percolate-root", str(percolate_root), "--yes",
            "--allow-source-rollback", "--door-prebuilt-out", str(out_dir),
        ]
        if named:
            argv += ["--source-ref", self.sha]
        if no_publish:
            argv.append("--no-publish")
        if dest_root:
            argv += ["--dest-root", str(clone)]
        args = _mod._build_parser().parse_args(argv)
        with contextlib.redirect_stdout(io.StringIO()):
            return _mod._cmd_round(args)

    def pushes(self) -> list:
        return [c for c in self.spawns if _is_push(c)]


@pytest.fixture
def rnd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Round:
    return _Round(tmp_path, monkeypatch)


def test_no_publish_named_source_round_spawns_zero_push_and_takes_no_slot(rnd: _Round) -> None:
    rc = rnd.run(no_publish=True)
    assert rc == _mod._EXIT_OK
    assert rnd.pushes() == []
    assert rnd.acquires == []
    assert rnd.lock_entries == 1
    assert _git(rnd.source, "for-each-ref", "refs/percolate") == ""
    assert _git(rnd.origin, "for-each-ref", "refs/percolate") == ""


def test_no_publish_child_publish_command_is_told_to_publish_nothing(rnd: _Round) -> None:
    rnd.run(no_publish=True)
    child = [c for c in rnd.spawns if str(_mod._PUBLISH) in " ".join(c)]
    assert child and "--no-publish" in child[0]


def test_no_publish_unpushed_head_round_pushes_nothing(rnd: _Round) -> None:
    (rnd.source / "f.txt").write_text("two\n", encoding="utf-8")
    _git(rnd.source, "-c", "commit.gpgsign=false", "commit", "-q", "-am", "two")
    rc = rnd.run(no_publish=True, named=False)
    assert rc == _mod._EXIT_FAIL
    assert rnd.pushes() == []
    assert rnd.acquires == []


def test_no_publish_pushed_head_round_pushes_nothing(rnd: _Round) -> None:
    rc = rnd.run(no_publish=True, named=False)
    assert rc == _mod._EXIT_OK
    assert rnd.pushes() == []
    assert rnd.acquires == []


def test_publishing_round_still_takes_the_slot_and_pushes_the_pin_ref(rnd: _Round) -> None:
    rc = rnd.run(no_publish=False)
    assert rc == _mod._EXIT_OK
    assert len(rnd.acquires) == 1
    assert rnd.locks_held_at_acquire == [1]
    assert any(c[-1].startswith(f"{rnd.sha}:refs/percolate/source-heads/") for c in rnd.pushes())


def test_no_publish_named_source_dest_root_round_spawns_zero_push(rnd: _Round) -> None:
    rc = rnd.run(no_publish=True, dest_root=True)
    assert rc == _mod._EXIT_OK
    assert rnd.pushes() == []
    assert rnd.acquires == []
    assert _git(rnd.source, "for-each-ref", "refs/percolate") == ""
    assert _git(rnd.origin, "for-each-ref", "refs/percolate") == ""
    child = [c for c in rnd.spawns if str(_mod._PUBLISH) in " ".join(c)]
    assert child and "--no-publish" in child[0]
    assert any("dest-root" in a for a in child[0])
