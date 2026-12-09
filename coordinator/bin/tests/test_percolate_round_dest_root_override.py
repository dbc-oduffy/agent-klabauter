"""percolate-round --dest-root: the clone is validated, dest is relocated into it,
publish.py is handed the override flags, and the live checkout is never written.

Hermetic: a bare origin, a "live" clone and a scratch clone, all under tmp_path.

Run: python -m pytest coordinator/bin/tests/test_percolate_round_dest_root_override.py -q
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import CompletedProcess
    from types import ModuleType

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_LIB_DIR = _BIN_DIR.parent / "lib"
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

from percolate.targets import (  # noqa: E402
    PUBLISH_DEST_ROOT_LIVE_FLAG,
    PUBLISH_DEST_ROOT_OVERRIDE_FLAG,
)

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "percolate_round_dest_root", _BIN_DIR / "percolate-round.py"
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_mod = _load_module()

REAL_SOURCE_PREFLIGHT = True


def _git(cwd, *args) -> str:
    out = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True,
        env={**os.environ, **_GIT_ENV}, check=True,
    )
    return out.stdout.strip()


class _Repos:
    def __init__(self, root: Path) -> None:
        self.origin = root / "origin.git"
        self.live = root / "live"
        self.clone = root / "scratch"
        seed = self.seed = root / "seed"
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], check=True)
        subprocess.run(["git", "init", "-q", str(seed)], check=True)
        (seed / "coordinator_core").mkdir()
        (seed / "coordinator_core" / "a.txt").write_text("a\n")
        _git(seed, "add", ".")
        _git(seed, "commit", "-q", "-m", "seed")
        _git(seed, "push", "-q", str(self.origin), "HEAD:refs/heads/candidate")
        for dest in (self.live, self.clone):
            subprocess.run(["git", "clone", "-q", str(self.origin), str(dest)], check=True)
            _git(dest, "checkout", "-q", "candidate")

    @property
    def live_dest(self) -> str:
        return str(self.live / "coordinator_core")


@pytest.fixture
def repos(tmp_path: Path) -> _Repos:
    return _Repos(tmp_path)


def _live_state(live: Path) -> tuple[str, str, int]:
    return (
        _git(live, "rev-parse", "HEAD"),
        _git(live, "--no-optional-locks", "status", "--porcelain"),
        (live / ".git" / "index").stat().st_mtime_ns,
    )


def test_valid_clone_relocates_dest_under_the_clone(repos) -> None:
    dest, override = _mod._resolve_dest_override(repos.live_dest, str(repos.clone))
    assert override is not None
    assert Path(dest) == Path(os.path.realpath(repos.clone)) / "coordinator_core"
    assert override.live_root == Path(os.path.realpath(repos.live))
    assert override.clone_root == Path(os.path.realpath(repos.clone))


def test_valid_clone_with_same_local_url_does_not_touch_live(repos) -> None:
    before = _live_state(repos.live)
    _mod._resolve_dest_override(repos.live_dest, str(repos.clone))
    assert _live_state(repos.live) == before


def _refused(repos, clone, capsys):
    dest, override = _mod._resolve_dest_override(repos.live_dest, str(clone))
    assert (dest, override) == (None, None)
    return capsys.readouterr().err


def test_refuses_the_live_checkout(repos, capsys: pytest.CaptureFixture[str]) -> None:
    assert "percolate-round: refused:" in _refused(repos, repos.live, capsys)


def test_refuses_a_non_repo_dir(repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert "percolate-round: refused:" in _refused(repos, plain, capsys)


def test_refuses_a_subdir_of_the_clone(repos, capsys: pytest.CaptureFixture[str]) -> None:
    err = _refused(repos, repos.clone / "coordinator_core", capsys)
    assert "not the root" in err


def test_refuses_a_shallow_clone(repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    shallow = tmp_path / "shallow"
    _git(tmp_path, "-c", "protocol.file.allow=always", "clone", "-q", "--depth", "1",
         f"file://{repos.origin}", str(shallow))
    # A file:// URL differs textually from the live path origin; shallow is checked first.
    assert "shallow" in _refused(repos, shallow, capsys)


def test_refuses_a_clone_whose_origin_is_the_live_checkout(repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pushes_to_live = tmp_path / "from-live"
    subprocess.run(["git", "clone", "-q", str(repos.live), str(pushes_to_live)], check=True)
    assert "different origin" in _refused(repos, pushes_to_live, capsys)


def test_refuses_a_clone_with_a_different_origin(repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    other = tmp_path / "other.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repos.origin), str(other)], check=True)
    foreign = tmp_path / "foreign"
    subprocess.run(["git", "clone", "-q", str(other), str(foreign)], check=True)
    _git(foreign, "checkout", "-q", "candidate")
    assert "different origin" in _refused(repos, foreign, capsys)


def _drive_cmd_round(monkeypatch, repos, *, dest_root, extra=(), source=None, real_preflight=False):
    """`_cmd_round` with every collaborator but the override resolution stubbed;
    returns the (dest, override-or-None) `_cmd_round_default` received."""
    import coordinator_core.percolate.source_preflight as preflight

    source = str(repos.live if source is None else source)
    seen = {}
    monkeypatch.setattr(_mod, "_resolve_percolate_root", lambda root: source)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda t, r, *_: source)
    monkeypatch.setattr(_mod, "_resolve_dest", lambda t, r, *_: repos.live_dest)
    monkeypatch.setattr(_mod, "_field7_preflight", lambda *a, **k: None)
    if not real_preflight:
        monkeypatch.setattr(preflight, "check_source_published", lambda *a, **k: None)

    def fake_default(args, target, percolate_root, source_dir, dest, tmp, **kwargs) -> int:
        seen["dest"] = dest
        seen["override"] = kwargs.get("override")
        seen["kwargs"] = kwargs
        # The stubbed round: write and commit one file in the dest.
        root = Path(_mod._resolve_repo_root(dest))
        (root / "coordinator_core" / "new.txt").write_text("n\n")
        _git(root, "add", ".")
        _git(root, "commit", "-q", "-m", "round")
        return 0

    monkeypatch.setattr(_mod, "_cmd_round_default", fake_default)
    argv = ["agent-klabauter", *extra]
    if dest_root is not None:
        argv += ["--dest-root", str(dest_root)]
    return _mod._cmd_round(_mod._build_parser().parse_args(argv)), seen


def test_cmd_round_commits_in_the_clone_and_leaves_live_untouched(monkeypatch: pytest.MonkeyPatch, repos) -> None:
    before = _live_state(repos.live)
    clone_head = _git(repos.clone, "rev-parse", "HEAD")
    rc, seen = _drive_cmd_round(monkeypatch, repos, dest_root=repos.clone)
    assert rc == 0
    assert Path(seen["dest"]).is_relative_to(Path(os.path.realpath(repos.clone)))
    assert seen["override"] is not None
    assert _live_state(repos.live) == before
    assert _git(repos.clone, "rev-list", "--count", f"{clone_head}..HEAD") == "1"


def test_absent_live_mirror_relocates_dest_into_the_clone(repos, capsys: pytest.CaptureFixture[str]) -> None:
    shutil.rmtree(repos.live)
    dest, override = _mod._resolve_dest_override(repos.live_dest, str(repos.clone))
    assert override is not None
    assert Path(dest) == Path(os.path.realpath(repos.clone)) / "coordinator_core"
    err = capsys.readouterr().err
    assert "live mirror" in err and "absent; origin comparison skipped" in err
    assert not repos.live.exists()


def test_cmd_round_with_absent_live_mirror_writes_only_the_clone(monkeypatch: pytest.MonkeyPatch, repos) -> None:
    shutil.rmtree(repos.live)
    clone_head = _git(repos.clone, "rev-parse", "HEAD")
    rc, seen = _drive_cmd_round(monkeypatch, repos, dest_root=repos.clone, source=repos.seed)
    assert rc == 0
    assert Path(seen["dest"]).is_relative_to(Path(os.path.realpath(repos.clone)))
    assert seen["override"] is not None
    assert not repos.live.exists()
    assert _git(repos.clone, "rev-list", "--count", f"{clone_head}..HEAD") == "1"


def test_absent_live_mirror_still_refuses_a_bad_dest_root(
    monkeypatch: pytest.MonkeyPatch, repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.rmtree(repos.live)
    plain = tmp_path / "plain"
    plain.mkdir()
    (repos.seed / "coordinator_core" / "c.txt").write_text("c\n")
    _git(repos.seed, "add", ".")
    _git(repos.seed, "commit", "-q", "-m", "second")
    _git(repos.seed, "push", "-q", str(repos.origin), "HEAD:refs/heads/candidate")
    shallow = tmp_path / "shallow"
    _git(tmp_path, "-c", "protocol.file.allow=always", "clone", "-q", "--depth", "1",
         "--branch", "candidate", f"file://{repos.origin}", str(shallow))
    assert _git(shallow, "rev-parse", "--is-shallow-repository") == "true"
    for bad in (plain, shallow):
        assert _mod._resolve_dest_override(repos.live_dest, str(bad)) == (None, None)
        err = capsys.readouterr().err
        assert "percolate-round: refused:" in err
        assert ("is a shallow clone" in err) == (bad is shallow)
        rc, _ = _drive_cmd_round(monkeypatch, repos, dest_root=bad, source=repos.seed)
        assert rc == _mod._EXIT_USAGE


def test_absent_live_mirror_root_dest_relocates_to_the_clone_root(repos) -> None:
    shutil.rmtree(repos.live)
    dest, override = _mod._resolve_dest_override(str(repos.live), str(repos.clone))
    assert override is not None
    assert Path(dest) == Path(os.path.realpath(repos.clone))


def test_absent_live_mirror_untracked_remainder_lands_at_the_clone_root(
    repos, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.rmtree(repos.live)
    dest, override = _mod._resolve_dest_override(str(repos.live / "untracked_dir"), str(repos.clone))
    assert override is not None
    assert Path(dest) == Path(os.path.realpath(repos.clone))
    assert "origin comparison skipped" in capsys.readouterr().err


def test_absent_live_mirror_accepts_a_different_origin_worktree(
    repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.rmtree(repos.live)
    other = tmp_path / "other_origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
    _git(repos.seed, "push", "-q", str(other), "HEAD:refs/heads/candidate")
    foreign = tmp_path / "foreign"
    subprocess.run(["git", "clone", "-q", str(other), str(foreign)], check=True)
    _git(foreign, "checkout", "-q", "candidate")
    dest, override = _mod._resolve_dest_override(repos.live_dest, str(foreign))
    assert override is not None
    assert Path(dest) == Path(os.path.realpath(foreign)) / "coordinator_core"
    assert "origin comparison skipped" in capsys.readouterr().err


def test_cmd_round_without_dest_root_passes_no_override(monkeypatch: pytest.MonkeyPatch, repos) -> None:
    rc, seen = _drive_cmd_round(monkeypatch, repos, dest_root=None)
    assert rc == 0
    assert seen["dest"] == repos.live_dest
    assert seen["override"] is None


def test_cmd_round_refusal_returns_usage_and_never_reaches_the_round(monkeypatch: pytest.MonkeyPatch, repos) -> None:
    reached = []
    monkeypatch.setattr(_mod, "_cmd_round_default", lambda *a, **k: reached.append(1) or 0)
    monkeypatch.setattr(_mod, "_resolve_percolate_root", lambda root: str(repos.live))
    monkeypatch.setattr(_mod, "_branch0_gate", lambda t, r, *_: str(repos.live))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda t, r, *_: repos.live_dest)
    args = _mod._build_parser().parse_args(["agent-klabauter", "--dest-root", str(repos.live)])
    assert _mod._cmd_round(args) == _mod._EXIT_USAGE
    assert reached == []


def _capture_publish_argv(monkeypatch, tmp_path, dest, override):
    cmds = []

    def fake_run(cmd, *, timeout, **kwargs) -> CompletedProcess[str]:
        cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "stop")

    monkeypatch.setattr(_mod, "_run", fake_run)
    monkeypatch.setattr(_mod, "_round_held_lock", lambda *a, **k: contextlib.nullcontext(),
                        raising=False)
    args = _mod._build_parser().parse_args(["agent-klabauter", "--no-publish"])
    kwargs = {"override": override} if override is not None else {}
    _mod._cmd_round_default(args, "agent-klabauter", str(tmp_path), str(tmp_path), dest,
                            tmp_path, **kwargs)
    return next(c for c in cmds if str(_mod._PUBLISH) in c)


def test_publish_argv_carries_both_flags_with_realpaths(monkeypatch: pytest.MonkeyPatch, repos, tmp_path: Path) -> None:
    dest, override = _mod._resolve_dest_override(repos.live_dest, str(repos.clone))
    argv = _capture_publish_argv(monkeypatch, tmp_path, dest, override)
    assert argv[argv.index(PUBLISH_DEST_ROOT_OVERRIDE_FLAG) + 1] == os.path.realpath(repos.clone)
    assert argv[argv.index(PUBLISH_DEST_ROOT_LIVE_FLAG) + 1] == os.path.realpath(repos.live)


def test_publish_argv_without_override_has_neither_flag(monkeypatch: pytest.MonkeyPatch, repos, tmp_path: Path) -> None:
    argv = _capture_publish_argv(monkeypatch, tmp_path, repos.live_dest, None)
    assert PUBLISH_DEST_ROOT_OVERRIDE_FLAG not in argv
    assert PUBLISH_DEST_ROOT_LIVE_FLAG not in argv


def test_notice_under_override_names_the_clone_push(capsys: pytest.CaptureFixture[str]) -> None:
    _mod._print_push_notice("t", clone_root="/c/clone")
    out = capsys.readouterr().out
    assert "git -C /c/clone -c credential.interactive=never push" in out
    assert "percolate-push" not in out


def test_notice_under_override_refusal_names_no_push(capsys: pytest.CaptureFixture[str]) -> None:
    _mod._print_push_notice("t", refusal_reason="review warnings", clone_root="/c/clone")
    out = capsys.readouterr().out
    assert "uncertified commit" in out
    assert "push\n" not in out and "percolate-push" not in out


def test_notice_without_override_is_unchanged(capsys: pytest.CaptureFixture[str]) -> None:
    _mod._print_push_notice("t")
    assert capsys.readouterr().out == (
        "\nPublish committed. Push is the operator's step:\n\n    percolate-push t\n"
    )


def _push_from_clone(repos) -> None:
    (repos.clone / "coordinator_core" / "b.txt").write_text("b\n")
    _git(repos.clone, "add", ".")
    _git(repos.clone, "commit", "-q", "-m", "ahead of live")
    _git(repos.clone, "push", "-q", "origin", "candidate")
    _git(repos.live, "fetch", "-q", "origin")


def test_live_dest_divergence_reports_behind_and_dirty(repos) -> None:
    _push_from_clone(repos)
    (repos.live / "coordinator_core" / "a.txt").write_text("edited\n")
    (repos.live / "coordinator_core" / "u.txt").write_text("u\n")
    line = _mod._live_dest_divergence_line(repos.live)
    assert line.endswith("behind 1, ahead 0, dirty 2")
    assert line.startswith(f"live-dest: {repos.live}")


def test_live_dest_divergence_clean_and_current(repos) -> None:
    assert _mod._live_dest_divergence_line(repos.live).endswith("behind 0, ahead 0, dirty 0")


def test_live_dest_divergence_unreadable_never_raises(tmp_path: Path) -> None:
    line = _mod._live_dest_divergence_line(tmp_path / "nowhere")
    assert line.startswith("live-dest: ") and " unreadable: " in line


def test_live_dest_divergence_no_upstream_is_unreadable(repos) -> None:
    _git(repos.live, "checkout", "-q", "-b", "loose")
    line = _mod._live_dest_divergence_line(repos.live)
    assert " unreadable: " in line and "behind" not in line


def test_live_dest_divergence_does_not_touch_live(repos) -> None:
    before = _live_state(repos.live)
    _mod._live_dest_divergence_line(repos.live)
    assert _live_state(repos.live) == before


def test_round_verdict_prints_live_dest_divergence_under_dest_root(
    monkeypatch: pytest.MonkeyPatch, repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drives `_cmd_round` through `_round_default_body` to the real-run verdict print."""
    import json

    import coordinator_core.percolate.source_preflight as preflight

    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)
    (repos.live / "dirty.txt").write_text("d\n")
    clone_dest = Path(os.path.realpath(repos.clone)) / "coordinator_core"
    (clone_dest / "a.txt").write_text("changed\n")
    rel = "coordinator_core/a.txt"
    manifest = _mod._RoundManifest(
        round_id="test", added_or_updated=frozenset({rel}), removed=frozenset(),
        declared_payload=frozenset({rel}), published_dest_dirs=frozenset({"coordinator_core"}),
    )
    monkeypatch.setattr(_mod, "_read_fresh_round_manifest", lambda _r, _n: manifest)
    real_run = _mod._run
    monkeypatch.setattr(
        _mod, "_run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", "")
        if str(_mod._PUBLISH) in [str(c) for c in cmd] else real_run(cmd, **kw),
    )
    payloads = {
        "scan-secrets": json.dumps({"schema": "scan-secrets.v1", "counts": {"high": 0, "medium_informational": 0, "medium_gating": 0, "low": 0}, "render": "(none)\n"}),
        "inverse-drift": "anchor_mode: 30day-fallback\n",
        "parse-dryrun": json.dumps({"gates": {"step3_gate_fires": False}, "judgment_points": []}),
    }
    monkeypatch.setattr(_mod, "_run_step", lambda script, argv: subprocess.CompletedProcess(argv, 0, payloads[argv[0]], ""))
    monkeypatch.setattr(_mod, "_resolve_percolate_root", lambda root: str(percolate_root))
    monkeypatch.setattr(_mod, "_branch0_gate", lambda t, r, *_: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda t, r, *_: repos.live_dest)
    monkeypatch.setattr(_mod, "_field7_preflight", lambda *a, **k: None)
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)
    monkeypatch.setattr(preflight, "check_source_published", lambda *a, **k: None)
    args = _mod._build_parser().parse_args(
        ["agent-klabauter", "--dest-root", str(repos.clone), "--percolate-root", str(percolate_root), "--yes", "--no-publish"]
    )
    rc = _mod._cmd_round(args)
    out = capsys.readouterr().out
    assert rc == _mod._EXIT_OK, out
    assert f"live-dest: {repos.live} behind 0, ahead 0, dirty 1" in out


def _count_preflight_pushes(monkeypatch, repos, extra) -> tuple[int, list[str]]:
    """Drive `_cmd_round` through the real named-source preflight; returns (rc, git push argvs)."""
    import coordinator_core.percolate.source_preflight as preflight

    sha = _git(repos.live, "rev-parse", "HEAD")
    pushes: list[str] = []
    real_git = preflight._git

    def spy(args, cwd):
        if args and args[0] == "push":
            pushes.append(" ".join(args))
        return real_git(args, cwd)

    for name in ("_fold_bar_refusal", "_registry_integrity_refusal"):
        monkeypatch.setattr(_mod, name, lambda *a, **k: None)
    monkeypatch.setattr(_mod, "_resolve_shipped_sha", lambda *a, **k: sha)

    def run() -> int:
        monkeypatch.setattr(preflight, "_git", spy)
        rc, _ = _drive_cmd_round(
            monkeypatch, repos, dest_root=repos.clone,
            extra=["--source-ref", sha, "--allow-source-rollback", *extra],
            real_preflight=True,
        )
        return rc

    return run(), pushes


def test_no_publish_source_ref_preflight_spawns_no_push(monkeypatch: pytest.MonkeyPatch, repos) -> None:
    rc, pushes = _count_preflight_pushes(monkeypatch, repos, ["--no-publish"])
    assert rc == 0
    assert pushes == []


def test_publishing_source_ref_preflight_still_pushes_the_pin_ref(monkeypatch: pytest.MonkeyPatch, repos) -> None:
    rc, pushes = _count_preflight_pushes(monkeypatch, repos, [])
    assert rc == 0
    assert len(pushes) == 1 and "refs/percolate/source-heads/" in pushes[0]
