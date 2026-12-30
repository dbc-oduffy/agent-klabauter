"""End to end: a default bug-blitz run clones nothing, edits and tests in the shared tree, and lands only its own paths.

Submit through the default `submit_bug_blitz` hook entry (real mint and emit), image the row's path, fix it in the
repo root, run `targeted_run.main` there, PAUSE before landing and read the index and worktree through plain git,
then land with the params the composed terminal commit emits while a peer's dirty file sits untouched.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from pathlib import Path

import pytest

from coordinator_core.backlog_grind_assemble import grind_rows
from coordinator_core.testing import git_setup
from coordinator_core.bug_blitz import targeted_run
from coordinator_core.bug_blitz.contract import FailingTest, ParseResult, TargetSpec
from coordinator_core.hooks import submit_bug_blitz as hook
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN_ID = "20261130T120000Z"
SESSION = "sess-blitz-shared-e2e"
MOD = "pkg_e2e/mod.py"
TEST = "pkg_e2e/test_mod.py"
PEER = "other_e2e/peer.py"
FIXED_MOD = "def add(a, b):\n    return a + b\n"
PEER_DIRTY = "NAME = 'peer dirty'\n"
_FIXTURE_PROFILE = (
    Path(__file__).resolve().parents[2] / "ops" / "dispatch_emit" / "tests" / "fixtures" / "queue-profiles" / "fixture.yaml"
)
_TESTS = (FailingTest(file=TEST, name="test_add", message="assert -1 == 5"),)


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout


def _tracked_state(root: Path) -> dict:
    """`{path: (index mode+blob, sha256 of the worktree bytes or None)}` read through git plumbing, never the run."""
    out = _git(root, "ls-files", "-s", "-z")
    state = {}
    for entry in filter(None, out.split("\0")):
        meta, path = entry.split("\t", 1)
        mode, blob, _stage = meta.split(" ")
        target = root / path
        digest = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
        state[path] = (f"{mode} {blob}", digest)
    return state


def _differing(before: dict, after: dict) -> set:
    return {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}


@pytest.fixture
def git_argv(monkeypatch: pytest.MonkeyPatch) -> list:
    """Every `git` argv spawned through `subprocess.Popen` while the test runs."""
    seen: list = []
    real = subprocess.Popen.__init__

    def record(self, args, *a, **kw):
        argv = [args] if isinstance(args, (str, Path)) else list(args)
        if argv and Path(str(argv[0])).stem == "git":
            seen.append([str(x) for x in argv])
        real(self, args, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", record)
    return seen


@pytest.fixture
def blitz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID", "QUEUE_APPEND_OUTPUT_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    root = tmp_path / "real"
    root.mkdir()
    _git(root, "init", "-q", "-b", "work/box/2026-11-30")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    (root / "pkg_e2e").mkdir()
    (root / "other_e2e").mkdir()
    (root / "state" / "bug-backlog").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["pkg_e2e"]\n', encoding="utf-8")
    (root / MOD).write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (root / PEER).write_text("NAME = 'seed'\n", encoding="utf-8")
    (root / TEST).write_text(
        "from pathlib import Path\n\nfrom pkg_e2e import mod\n\n\n"
        "def test_add():\n    assert mod.add(2, 3) == 5\n"
        "    assert Path.cwd().resolve() == Path(__file__).resolve().parents[1]\n",
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    profiles = tmp_path / "queue-profiles"
    profiles.mkdir()
    (profiles / "bug.yaml").write_text(_FIXTURE_PROFILE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(hook, "_profile_dir", lambda: str(profiles))
    return root


def _mint(root: Path) -> dict:
    """The submission through the default hook entry; returns the allow envelope's `updatedInput`."""
    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:bug-blitz", "args": {"targets": "red-set"}},
        "session_id": SESSION,
        "cwd": str(root),
    }
    env = hook.evaluate(
        payload,
        resolve=lambda raw, r: TargetSpec(kind="dir", path=raw),
        parse=lambda spec: ParseResult(tests=_TESTS),
        run_id=RUN_ID,
    )
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    return hso["updatedInput"]


def _image(root: Path, row_id: str, phase: str, *paths: str) -> None:
    argv = ["image", "--run-id", RUN_ID, "--row-id", row_id, "--phase", phase, "--repo-root", str(root)]
    for p in paths:
        argv += ["--path", p]
    assert grind_rows.main(argv) == 0


def _land_params(updated: dict, row_id: str) -> dict:
    """The params the composed terminal commit sends: `_terminalCommit` in `grind_compose`."""
    args = updated["args"]
    return {
        "script_path": args["script_path"],
        "run_id": args["run_stamp"],
        "run_token": args["run_token"],
        "grind": {
            "profile": hook.PROFILE,
            "rows": [{"row_id": row_id, "outcome": "fixed", "paths": [MOD], "deleted_paths": []}],
            "halted": None,
            "per_row": True,
        },
    }


def test_a_default_blitz_clones_nothing_and_lands_only_its_own_paths_from_the_shared_tree(
    blitz: Path, git_argv: list, tmp_path: Path
) -> None:
    root = blitz
    updated = _mint(root)
    assert "work_root" not in updated["args"]
    decisions = json.loads((Path(updated["scriptPath"]).parent / hook.DECISIONS_FILE).read_text(encoding="utf-8"))
    assert "work_root" not in decisions
    row_id = Path(decisions["minted"][0]).stem
    row_path = root / decisions["minted"][0]
    head_before = _git(root, "rev-parse", "HEAD").strip()

    (root / PEER).write_text(PEER_DIRTY, encoding="utf-8")
    peer_state = _tracked_state(root)[PEER]
    before = _tracked_state(root)

    _image(root, row_id, "pre", MOD)
    (root / MOD).write_text(FIXED_MOD, encoding="utf-8")
    _image(root, row_id, "post", MOD)

    record = tmp_path / "record.json"
    code = targeted_run.main(["--repo", str(root), "--row", str(row_path), "--touched", MOD, "--record", str(record)])
    rec = json.loads(record.read_text(encoding="utf-8"))
    assert code == 0 and rec["outcome"] == "passed", rec
    assert rec["selected"] == [TEST]

    assert _git(root, "rev-parse", "HEAD").strip() == head_before
    assert _differing(before, _tracked_state(root)) == {MOD}
    dirty = {line[3:] for line in _git(root, "status", "--porcelain", "-uno").splitlines()}
    assert dirty == {MOD, PEER}

    reply = land_run._handler(_land_params(updated, row_id), repo_root=root / ".git")

    assert reply.get("committed") is True, reply
    assert _git(root, "rev-list", "--count", f"{head_before}..HEAD").strip() == "1"
    assert set(_git(root, "show", "--name-only", "--no-renames", "--format=", "HEAD").split()) == {MOD}
    assert _git(root, "show", f"HEAD:{MOD}") == FIXED_MOD
    assert _git(root, "show", f"HEAD:{PEER}") == "NAME = 'seed'\n"
    assert (root / PEER).read_text(encoding="utf-8") == PEER_DIRTY
    assert _tracked_state(root)[PEER] == peer_state

    assert git_argv, "no git spawn was recorded"
    cloned = [a for a in git_argv if {"clone", "sparse-checkout"} & set(a)]
    assert cloned == []
