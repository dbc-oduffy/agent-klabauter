"""A cold publish round removes a mirror file left under a past published name, keeps another publisher's.

The store file's history holds `src -> dst` rename pairs; a dst a past round published under is a name
the source history never held. `process_target` is the one fake: it stages the payload (renamed as the
store now says) and reports the destination's tracked orphans as removals, as the orphan sweep does.
Union, provenance filter, rename-history filter, live-source refusal and landing are the real code.

Run: python -m pytest coordinator/bin/tests/test_publish_round_removes_renamed_published_name.py -q
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SIG = "sig-0000000000000000000000000000000000000001"
_STORE_REL = "setup/percolate-hooks/percolate-store.yaml"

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

_STORE_BEFORE = """\
targets:
  basename_rename:
    - src: "tool-x.py"
      dst: "old-tool-x.py"
    - {src: "tool-z.py", dst: "old-tool-z.py"}
    - src: "tool-w.py"
      dst: "old-tool-w.py"
    - src: "tool-c.py"
      dst: "cur-tool-c.py"
    - src: "libdir/"
      dst: "oldlib/"
"""

_STORE_AFTER = """\
targets:
  basename_rename:
    # a comment between the pairs
    - src: "tool-x.py"
      dst: "new-tool-x.py"
    - {src: "tool-z.py", dst: "new-tool-z.py"}
    - src: "tool-w.py"
      dst: "new-tool-w.py"
    - src: "tool-c.py"
      dst: "cur-tool-c.py"
    - src: "libdir/"
      dst: "newlib/"
"""


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_removes_renamed_name_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, creationflags=_NO_WINDOW
    ).stdout


def _init_repo(root: Path, *, self_origin: bool) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    for key, value in (("user.email", "t@t.test"), ("user.name", "t"), ("commit.gpgsign", "false"),
                       ("core.autocrlf", "false")):
        _git(root, "config", key, value)
    (root / ".gitkeep").write_text("", encoding="utf-8")
    _git(root, "add", ".gitkeep")
    _git(root, "commit", "-m", "chore: init")
    if self_origin:
        _git(root, "remote", "add", "origin", str(root))
        _git(root, "fetch", "--no-tags", "origin")
        _git(root, "branch", "--set-upstream-to=origin/main", "main")


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


class World:
    """A mirror at `dest`, a default root, and a agent-klabauter-like repo whose `coordinator/` is the routed root."""

    def __init__(self, tmp_path: Path, monkeypatch, capsys):
        self.tmp = tmp_path
        self.capsys = capsys
        self.default_repo = tmp_path / "default-repo"
        self.engine_repo = tmp_path / "agent-klabauter"
        self.routed = self.engine_repo / "coordinator"
        self.dest = tmp_path / "dest-repo"
        _init_repo(self.default_repo, self_origin=False)
        _init_repo(self.engine_repo, self_origin=False)
        _init_repo(self.dest, self_origin=True)
        with (self.dest / ".git" / "info" / "exclude").open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(".percolate/\n")
        self.default_root = self.default_repo / "plugin"
        _write(self.default_root / "README.md", "readme\n")
        _write(self.default_root / ".gitkeep", "")
        _commit_all(self.default_repo, "default: seed")

        _write(self.routed / "bin" / "keep-me.py", "keep = 1\n")
        _write(self.routed / "bin" / "tool-x.py", "x = 1\n")
        _write(self.routed / "bin" / "tool-z.py", "z = 1\n")
        _write(self.routed / "bin" / "tool-c.py", "c = 1\n")
        _write(self.routed / "bin" / "libdir" / "a.py", "a = 1\n")
        _write(self.engine_repo / _STORE_REL, _STORE_BEFORE)
        _commit_all(self.engine_repo, "agent-klabauter: seed bin and store")
        _write(self.engine_repo / _STORE_REL, _STORE_AFTER)
        (self.routed / "bin" / "tool-z.py").unlink()
        _commit_all(self.engine_repo, "agent-klabauter: rename published names, delete tool-z.py")

        for rel, text in (
            ("README.md", "readme\n"),
            (".gitkeep", ""),
            ("bin/keep-me.py", "keep = 1\n"),
            ("bin/old-tool-x.py", "x = 1\n"),
            ("bin/old-tool-z.py", "z = 1\n"),
            ("bin/old-tool-w.py", "w = 1\n"),
            ("bin/cur-tool-c.py", "c = 1\n"),
            ("bin/oldlib/a.py", "a = 1\n"),
            ("bin/foreign.txt", "another publisher's file\n"),
        ):
            _write(self.dest / rel, text)
        self.seed_head = _commit_all(self.dest, "mirror: seed")

        self.renames = {"bin/tool-x.py": "bin/new-tool-x.py", "bin/libdir/a.py": "bin/newlib/a.py"}
        self._wire(monkeypatch)

    def _wire(self, monkeypatch) -> None:
        tmp = self.tmp
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp))
        publish._bootstrap_engine()
        monkeypatch.setattr(publish, "_REPO_ROOT", self.engine_repo)
        row = f"row-a|mirror|{self.default_root}|{self.dest}|||{self.routed}=bin"
        monkeypatch.setattr(publish, "_resolve_percolate_root_and_rung", lambda **kw: (tmp, "test-rung"))
        monkeypatch.setattr(publish, "load_targets", lambda setup_dir, target_filter=None, **_: [row])

        class _FakeAgentKlabauter:
            def resolve_target(self, store, name):
                raise KeyError(name)

        publish._bootstrap_engine()
        from percolate import publish_sync as real_publish_sync

        monkeypatch.setattr(publish, "_import_agent_klabauter_percolate", lambda: _FakeAgentKlabauter())
        monkeypatch.setattr(publish, "assert_percolate_store_ready", lambda engine_agent_klabauter, path: {})
        monkeypatch.setattr(publish, "locate_percolate_store", lambda setup_dir: tmp / "store.yaml")
        monkeypatch.setattr(publish, "resolve_percolate_identity_path", lambda setup_dir: tmp / "id")
        monkeypatch.setattr(publish, "check_identity_file_present", lambda path, setup_dir: tmp / "id")
        monkeypatch.setattr(publish, "check_identity_file_safe", lambda path: None)
        monkeypatch.setattr(
            publish, "parse_percolate_identity", lambda path: publish.PercolateIdentity(review=["dummy"])
        )
        monkeypatch.setattr(publish, "_resolve_publish_sync_module_path", lambda setup_dir: tmp / "publish_sync.py")
        monkeypatch.setattr(publish, "_import_publish_sync", lambda setup_dir: real_publish_sync)
        monkeypatch.setattr(publish, "check_publish_sync_contract", lambda *a, **k: None)
        monkeypatch.setattr(publish, "write_publish_provenance_record", lambda **kwargs: None)
        monkeypatch.setattr(publish, "compute_delta_invalidation_signature", lambda store_path, ctx: _SIG)
        for gate in _GATES:
            monkeypatch.setattr(publish, gate, lambda *a, **k: True)
        monkeypatch.setattr(publish, "process_target", self._process_target)

    def _payload(self) -> "dict[str, bytes]":
        payload: "dict[str, bytes]" = {}
        for base, prefix in ((self.default_root, ""), (self.routed / "bin", "bin/")):
            for p in base.rglob("*"):
                if p.is_file():
                    rel = prefix + p.relative_to(base).as_posix()
                    payload[self.renames.get(rel, rel)] = p.read_bytes()
        return payload

    def _process_target(self, target, setup_dir, totals, **kwargs):
        payload = self._payload()
        staging = Path(tempfile.mkdtemp(prefix=".publish-staging-", dir=str(target.dest_dir.parent)))
        for rel, data in payload.items():
            _write(staging / rel, data.decode("utf-8"))
        head_files = set(_git(self.dest, "ls-tree", "-r", "--name-only", "HEAD").split())
        removed = {rel for rel in head_files if rel not in payload}
        totals.processed += 1
        return publish.StagedRowResult(
            staging_dir=staging,
            row_visited={Path(r) for r in payload},
            row_changed_files=set(payload),
            row_removed_files=removed,
            row_published_files={Path(r) for r in payload},
            report_text="",
            synced=len(payload),
            deleted=len(removed),
        )

    def run(self, *argv: str) -> "tuple[int, str]":
        rc = publish.main(["row-a", *argv])
        out, err = self.capsys.readouterr()
        return rc, out + err

    def head_files(self) -> "set[str]":
        return set(_git(self.dest, "ls-tree", "-r", "--name-only", "HEAD").split())


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    return World(tmp_path, monkeypatch, capsys)


def test_a_file_pair_whose_source_is_still_live_is_removed_from_the_mirror(world):
    rc, out = world.run()

    assert rc == 0, out
    assert "bin/new-tool-x.py" in world.head_files()
    assert "bin/old-tool-x.py" not in world.head_files()
    assert not (world.dest / "bin" / "old-tool-x.py").exists()


def test_a_directory_pair_removes_the_files_under_the_old_directory(world):
    rc, out = world.run()

    assert rc == 0, out
    assert "bin/newlib/a.py" in world.head_files()
    assert "bin/oldlib/a.py" not in world.head_files()


def test_a_pair_whose_source_was_since_deleted_is_removed(world):
    rc, out = world.run()

    assert rc == 0, out
    assert "bin/old-tool-z.py" not in world.head_files()


def test_another_publishers_file_and_a_name_this_repo_never_held_stay(world):
    rc, out = world.run()

    assert rc == 0, out
    files = world.head_files()
    assert "bin/foreign.txt" in files
    assert "bin/old-tool-w.py" in files
    assert "bin/cur-tool-c.py" in files
    assert "bin/keep-me.py" in files
    kept_report = out.split("another publisher's", 1)[1]
    assert "bin/foreign.txt" in kept_report or "bin/old-tool-w.py" in kept_report
    assert "bin/old-tool-x.py" not in kept_report
    assert "bin/oldlib/a.py" not in kept_report
    assert "bin/old-tool-z.py" not in kept_report


def test_a_current_pair_dst_with_a_live_source_absent_from_the_payload_is_kept(world):
    rc, out = world.run()

    assert rc == 0, out
    assert (world.dest / "bin" / "cur-tool-c.py").exists()


def test_the_mirror_tree_is_clean_after_a_renamed_removal_round(world):
    rc, out = world.run()

    assert rc == 0, out
    assert _git(world.dest, "status", "--porcelain").strip() == ""
