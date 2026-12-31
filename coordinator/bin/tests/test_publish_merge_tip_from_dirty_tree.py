"""A pushed merge commit publishes from a dirty shared checkout that sits on another branch.

Real git throughout: a source repo with a bare origin, a `release` merge commit that `landing`
(the checked-out branch) does not contain, and a `landing` tree carrying a staged edit, an unstaged
edit, an untracked file, and an edited registry and store. Only the percolate registry/identity
plumbing and the end-of-run gates are stubbed; `process_target`, staging, removals and landing are
the real code.

Run: python -m pytest coordinator/bin/tests/test_publish_merge_tip_from_dirty_tree.py -q
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import io
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SIG = "sig-0000000000000000000000000000000000000001"

_STAGED = "SENTINEL-STAGED-EDIT"
_UNSTAGED = "SENTINEL-UNSTAGED-EDIT"
_UNTRACKED = "SENTINEL-UNTRACKED-FILE"
_REGISTRY = "SENTINEL-REGISTRY-EDIT"
_STORE = "SENTINEL-STORE-EDIT"
_SENTINELS = (_STAGED, _UNSTAGED, _UNTRACKED, _REGISTRY, _STORE)

_GATES = (
    "dispatch_end_of_run_identity_check",
    "dispatch_end_of_run_install_doc_payload_check",
    "dispatch_end_of_run_unscanned_published_check",
    "dispatch_end_of_run_function_gate",
    "dispatch_end_of_run_entrypoint_gate",
    "dispatch_end_of_run_argv_parity_gate",
    "dispatch_end_of_run_plugin_payload_gate",
    "dispatch_end_of_run_plugin_provenance_gate",
    "dispatch_end_of_run_plugin_version_stamp_gate",
)

_PKG = "plugin/pkg"
_REGISTRY_REL = "setup/publish-targets.portable"
_STORE_REL = "setup/percolate-hooks/percolate-store.yaml"
_ROUND_REL = "coordinator/bin/percolate-round.py"
_LOADER_REL = "coordinator/bin/lib/pinned_source.py"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _BIN_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load("publish_merge_tip_dirty_tree_under_test", "publish.py")
publish._bootstrap_engine()
from coordinator_core.git.git_state import format_source_sha_suffix  # noqa: E402
from coordinator_core.testing import git_setup


@pytest.fixture(autouse=True)
def _no_pin_left():
    """Each test loads its own pinned loader and leaves this process unpinned."""
    held = sys.modules.pop("pinned_source", None)
    yield
    loader = sys.modules.pop("pinned_source", None)
    if loader is not None:
        loader.deactivate()
    if held is not None:
        sys.modules["pinned_source"] = held


def _git(root: Path, *args: str, check: bool = True) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=check, creationflags=_NO_WINDOW
    ).stdout


def _git_bytes(root: Path, *args: str) -> bytes:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, check=True, creationflags=_NO_WINDOW
    ).stdout


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _configure(root: Path) -> None:
    for key, value in (("user.email", "t@t.test"), ("user.name", "t"), ("commit.gpgsign", "false"),
                       ("core.autocrlf", "false")):
        _git(root, "config", key, value)


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()


def _init_dest(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _configure(root)
    _write(root / ".gitkeep", "")
    _commit_all(root, "chore: init")
    _git(root, "remote", "add", "origin", str(root))
    _git(root, "fetch", "--no-tags", "origin")
    _git(root, "branch", "--set-upstream-to=origin/main", "main")
    with (root / ".git" / "info" / "exclude").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(".percolate/\n")


class Checkout:
    """`src` on branch `landing`, dirty, with a pushed two-parent merge on `release` that `landing` lacks."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        self.src = tmp / "src"
        self.dest = tmp / "dest"
        self.out = self.dest / "out"
        _git(tmp, "init", "--bare", "-b", "landing", str(self.origin))
        self.src.mkdir()
        _git(self.src, "init", "-b", "landing")
        _configure(self.src)
        _git(self.src, "remote", "add", "origin", str(self.origin))
        _write(self.src / _PKG / "keep.py", "keep = 'base'\n")
        _write(self.src / _PKG / "changed.py", "changed = 'base'\n")
        _write(self.src / _PKG / "gone.py", "gone = 'base'\n")
        _write(self.src / _ROUND_REL, "# round entry\n")
        _write(self.src / _LOADER_REL, (_BIN_DIR / "lib" / "pinned_source.py").read_text(encoding="utf-8"))
        _write(self.src / _REGISTRY_REL, f"row-a|mirror|repo:dest|plugin|out|||\n")
        _write(self.src / _STORE_REL, 'schema_version: "1.0.0"\n')
        self.base = _commit_all(self.src, "base")
        _git(self.src, "push", "-q", "origin", "landing")

        _git(self.src, "checkout", "-q", "-b", "side")
        _write(self.src / _PKG / "added.py", "added = 'merge'\n")
        _commit_all(self.src, "side: add added.py")
        _git(self.src, "checkout", "-q", "-b", "release", self.base)
        _write(self.src / _PKG / "changed.py", "changed = 'merge'\n")
        (self.src / _PKG / "gone.py").unlink()
        _commit_all(self.src, "release: change changed.py, delete gone.py")
        _git(self.src, "merge", "-q", "--no-ff", "-m", "release: merge side", "side")
        self.merge = _git(self.src, "rev-parse", "HEAD").strip()
        _git(self.src, "push", "-q", "origin", "release")
        _git(self.src, "checkout", "-q", "landing")
        _git(self.src, "branch", "-q", "-D", "side", "release")
        _write(self.src / _PKG / "landing_only.py", "landing = 1\n")
        _commit_all(self.src, "landing: own commit")
        _git(self.src, "fetch", "-q", "origin")
        self.landing = _git(self.src, "rev-parse", "HEAD").strip()

        _init_dest(self.dest)

    def assert_merge_shape(self) -> None:
        parents = _git(self.src, "rev-list", "--parents", "-n", "1", self.merge).split()
        assert len(parents) == 3
        assert _git(self.src, "merge-base", "--is-ancestor", self.merge, "HEAD", check=False) == ""
        assert subprocess.run(
            ["git", "merge-base", "--is-ancestor", self.merge, "HEAD"], cwd=str(self.src), creationflags=_NO_WINDOW
        ).returncode == 1
        assert _git(self.src, "branch", "-r", "--contains", self.merge).split() == ["origin/release"]

    def make_dirty(self) -> None:
        keep, changed = self.src / _PKG / "keep.py", self.src / _PKG / "changed.py"
        _write(keep, f"keep = '{_STAGED}'\n")
        _git(self.src, "add", "--", f"{_PKG}/keep.py")
        _write(changed, f"changed = '{_UNSTAGED}'\n")
        _write(self.src / _PKG / "untracked.py", f"untracked = '{_UNTRACKED}'\n")
        with (self.src / _REGISTRY_REL).open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"row-dirty|mirror|repo:dest|plugin|out|||  # {_REGISTRY}\n")
        with (self.src / _STORE_REL).open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"# {_STORE}\n")

    def snapshot(self) -> dict:
        """HEAD, branch, index bytes, status and worktree list; read after one status so the index is settled."""
        _git(self.src, "--no-optional-locks", "status", "--porcelain=v1", "-z")
        index = hashlib.sha256((self.src / ".git" / "index").read_bytes()).hexdigest()
        return {
            "head": _git(self.src, "rev-parse", "HEAD").strip(),
            "branch": _git(self.src, "symbolic-ref", "HEAD").strip(),
            "index": index,
            "status": _git_bytes(self.src, "--no-optional-locks", "status", "--porcelain=v1", "-z"),
            "worktrees": _git(self.src, "worktree", "list", "--porcelain"),
        }

    def publish_world(self, monkeypatch, capsys) -> "PublishWorld":
        return PublishWorld(self, monkeypatch, capsys)


class PublishWorld:
    """`publish.main` over the checkout with the real `process_target`; the store holds no transforms."""

    def __init__(self, checkout: Checkout, monkeypatch, capsys) -> None:
        self.co, self.mp, self.capsys = checkout, monkeypatch, capsys
        self.row_out = io.StringIO()
        self.real_process_target = publish.process_target
        self.real_agent_klabauter = publish._import_agent_klabauter_percolate()

    def activate(self) -> None:
        mp, tmp, co = self.mp, self.co.tmp, self.co
        from coordinator_core.ops import percolate_run
        from coordinator_core.percolate import engine
        from percolate import publish_sync as real_publish_sync

        section = {"hooks": [], "file_surface": {}}
        row = f"row-a|mirror|{co.src / 'plugin'}|{co.out}||pkg"
        mp.setenv("COORDINATOR_SETTINGS_HOME", str(tmp))
        mp.setattr(publish, "_REPO_ROOT", co.src)
        mp.setattr(publish, "_resolve_percolate_root_and_rung", lambda **kw: (co.src, "test-rung"))
        mp.setattr(publish, "load_targets", lambda setup_dir, target_filter=None, **_: [row])
        mp.setattr(publish, "_seed_published_engine_pin", lambda *a, **k: None)
        mp.setattr(engine, "_transform_memo_dir", lambda: tmp / "memo")
        mp.setattr(percolate_run, "load_store", lambda path: {})
        mp.setattr(percolate_run, "resolve_target", lambda store, name: section)
        engine_agent_klabauter = dataclasses.replace(self.real_agent_klabauter, resolve_target=lambda store, name: section)
        mp.setattr(publish, "_import_agent_klabauter_percolate", lambda: engine_agent_klabauter)
        mp.setattr(publish, "_import_percolate_store_resolve_target", lambda: (lambda store, name: section))
        rewrite_basename = publish._import_percolate_rewrite_basename_module()
        mp.setattr(rewrite_basename, "rename_ledger_path", lambda *_a, **_k: tmp / "ledger.json")
        mp.setattr(publish, "assert_percolate_store_ready", lambda engine_agent_klabauter, path: {})
        mp.setattr(publish, "resolve_percolate_identity_path", lambda setup_dir: tmp / "id")
        mp.setattr(publish, "check_identity_file_present", lambda path, setup_dir: tmp / "id")
        mp.setattr(publish, "check_identity_file_safe", lambda path: None)
        mp.setattr(publish, "parse_percolate_identity", lambda path: publish.PercolateIdentity(review=["dummy"]))
        mp.setattr(publish, "_resolve_publish_sync_module_path", lambda setup_dir: tmp / "publish_sync.py")
        mp.setattr(publish, "_import_publish_sync", lambda setup_dir: real_publish_sync)
        mp.setattr(publish, "check_publish_sync_contract", lambda *a, **k: None)
        mp.setattr(publish, "write_publish_provenance_record", lambda **kwargs: None)
        mp.setattr(publish, "compute_delta_invalidation_signature", lambda store_path, ctx: _SIG)
        mp.setattr(publish, "_field7_declaration_check", lambda *a, **k: (True, "", None))
        mp.setattr(publish, "assert_dest_on_declared_ref", lambda *a, **k: True)
        mp.setattr(publish, "assert_dest_engine_root_viable", lambda *a, **k: True)
        mp.setattr(publish, "dispatch_standalone_guards", lambda *a, **k: None)
        mp.setattr(publish, "assert_authored_parity", lambda *a, **k: None)
        mp.setattr(publish, "_door_emission_is_reportable", lambda *a, **k: False)
        mp.setattr(publish, "emit_door_name_map_for_publish_row", lambda *a, **k: None)
        mp.setattr(publish, "dispatch_percolate_inject", lambda *a, **k: ())
        mp.setattr(publish, "dispatch_percolate_pre_ci", lambda *a, **k: None)
        mp.setattr(publish, "dispatch_preswap_function_gate", lambda *a, **k: True)
        mp.setattr(publish, "dispatch_preswap_payload_parity_gate", lambda *a, **k: True)
        for gate in _GATES:
            mp.setattr(publish, gate, lambda *a, **k: True)
        real, world = self.real_process_target, self

        def teeing_process_target(*args, **kwargs):
            kwargs["out"] = world.row_out
            return real(*args, **kwargs)

        mp.setattr(publish, "process_target", teeing_process_target)

    def run(self, *argv: str) -> "tuple[int, str]":
        self.activate()
        rc = publish.main(["row-a", *argv])
        out, err = self.capsys.readouterr()
        row_text, self.row_out = self.row_out.getvalue(), io.StringIO()
        return rc, out + err + row_text


@pytest.fixture
def checkout(tmp_path) -> Checkout:
    co = Checkout(tmp_path)
    co.assert_merge_shape()
    return co


def _dest_head_files(dest: Path) -> "set[str]":
    return set(_git(dest, "ls-tree", "-r", "--name-only", "HEAD").split("\n")) - {""}


def _round_over(checkout: Checkout, tmp_path: Path, monkeypatch, name: str):
    """(round module over `checkout`, runs): the pin is real; the pinned entry's run is captured as
    (sha its code is read from, entry, argv, the entry's text as read then)."""
    rnd = _load(name, "percolate-round.py")
    ran: "list[tuple[str, str, list[str], str]]" = []
    monkeypatch.setattr(rnd, "_REPO_ROOT", checkout.src)
    monkeypatch.setattr(rnd, "_bootstrap_engine", lambda: None)
    monkeypatch.setattr(rnd, "_resolve_percolate_root", lambda override: "root")
    monkeypatch.setattr(rnd, "_branch0_gate", lambda target, root, source_ref=None: str(checkout.src))
    monkeypatch.setattr(rnd, "_live_repo_root", lambda: tmp_path / "round-log-root")
    loader = rnd._load_pinned_source(checkout.src, "HEAD")

    def capture(root, sha, entry, argv) -> int:
        assert rnd._publisher_head() == sha
        ran.append((sha, entry, argv, (checkout.src / entry).read_text(encoding="utf-8")))
        return 0

    monkeypatch.setattr(loader, "run_entry", capture)
    return rnd, ran


def test_round_entry_runs_from_the_pushed_merge_while_the_checkout_stays_dirty_on_landing(
    checkout, tmp_path, monkeypatch, capsys
):
    rnd, ran = _round_over(checkout, tmp_path, monkeypatch, "percolate_round_merge_tip_under_test")
    checkout.make_dirty()
    _write(checkout.src / _ROUND_REL, f"# {_UNSTAGED}\n")

    rc = rnd.main(["row-a", "--source-ref", "origin/release"])

    err = capsys.readouterr().err
    assert rc == 0, err
    assert len(ran) == 1, err
    sha, entry, argv, entry_text = ran[0]
    assert sha == checkout.merge
    assert (entry, entry_text) == (_ROUND_REL, "# round entry\n")
    last_ref = len(argv) - 1 - argv[::-1].index("--source-ref")
    assert argv[last_ref + 1] == checkout.merge


def test_publish_entry_ships_the_merge_bytes_and_no_uncommitted_byte(checkout, monkeypatch, capsys):
    world = checkout.publish_world(monkeypatch, capsys)
    rc, out = world.run("--source-ref", checkout.base)
    assert rc == 0, out
    assert "pkg/gone.py" in " ".join(_dest_head_files(checkout.dest)), out
    seeded = _git(checkout.dest, "rev-parse", "HEAD").strip()
    checkout.make_dirty()

    rc, out = world.run("--source-ref", checkout.merge)

    assert rc == 0, out
    assert _git(checkout.dest, "rev-parse", "HEAD").strip() != seeded, out
    shipped = [p for p in _git(checkout.src, "ls-tree", "-r", "--name-only", checkout.merge, "--", _PKG).split("\n") if p]
    assert sorted(Path(p).name for p in shipped) == ["added.py", "changed.py", "keep.py"]
    for rel in shipped:
        dest_rel = "out/pkg/" + Path(rel).name
        want = _git_bytes(checkout.src, "show", f"{checkout.merge}:{rel}")
        assert _git_bytes(checkout.dest, "show", f"HEAD:{dest_rel}") == want, dest_rel
        assert (checkout.dest / dest_rel).read_bytes() == want, dest_rel
    assert "out/pkg/gone.py" not in _dest_head_files(checkout.dest)
    assert not (checkout.dest / "out" / "pkg" / "gone.py").exists()
    assert "out/pkg/landing_only.py" not in _dest_head_files(checkout.dest)
    assert "out/pkg/untracked.py" not in _dest_head_files(checkout.dest)
    for path in checkout.dest.rglob("*"):
        if path.is_file() and ".git" not in path.relative_to(checkout.dest).parts:
            text = path.read_bytes().decode("utf-8", "replace")
            assert not any(s in text for s in _SENTINELS), path
    for rel in _dest_head_files(checkout.dest):
        text = _git_bytes(checkout.dest, "show", f"HEAD:{rel}").decode("utf-8", "replace")
        assert not any(s in text for s in _SENTINELS), rel
    assert format_source_sha_suffix(checkout.merge) in _git(checkout.dest, "log", "-1", "--format=%s")


def test_neither_entry_moves_the_checkout(checkout, tmp_path, monkeypatch, capsys):
    rnd, _ran = _round_over(checkout, tmp_path, monkeypatch, "percolate_round_merge_tip_unmoved_under_test")
    world = checkout.publish_world(monkeypatch, capsys)
    rc, out = world.run("--source-ref", checkout.base)
    assert rc == 0, out
    checkout.make_dirty()
    before = checkout.snapshot()
    assert before["status"], "the checkout must be dirty for this test to mean anything"

    # A refusal must leave the checkout alone too, so this test does not depend on either call succeeding.
    rnd.main(["row-a", "--source-ref", "origin/release"])
    capsys.readouterr()
    try:
        world.run("--source-ref", checkout.merge)
    except Exception:  # noqa: BLE001 - the unmoved check below is the assertion
        pass

    assert checkout.snapshot() == before
    assert before["branch"] == "refs/heads/landing"
    assert len(before["worktrees"].split("worktree ")) == 2
