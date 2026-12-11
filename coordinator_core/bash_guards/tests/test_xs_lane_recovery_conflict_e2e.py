"""End to end: `reconcile.bind_conflict_paths` on a real conflicted merge in a scratch clone makes the
`xs-lane-shell-write` dispatch admit exactly the bound paths there, and nothing else."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import pytest

import coordinator_core.machine_profile as mp
from coordinator_core import ipc, run_scratch
from coordinator_core.bash_guards import dispatch as _dispatch
from coordinator_core.git import reconcile_manifest as rm
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as hook
from coordinator_core.session import xs_lane_budget as xb

pytestmark = pytest.mark.spawns_process

SID = "sess-xs-e2e"
OP = "reconcile.bind_conflict_paths"
BOUND = ["pkg/a.py", "pkg/b.py"]
CLEAN = "pkg/c.py"


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd), capture_output=True, text=True, check=check,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _lines(n: int, tag: str) -> str:
    return "".join(f"{tag}{i}\n" for i in range(n))


def _conflicted_clone(parent: Path) -> Path:
    """A repo whose `git merge other` stops on conflicts in pkg/a.py and pkg/b.py; pkg/c.py and the
    budget-spending lane files are clean on both sides."""
    repo = parent / "clone"
    (repo / "pkg").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    for rel in (*BOUND, CLEAN, "lane1.py", "lane2.py"):
        (repo / rel).write_text("one\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "other")
    for rel in BOUND:
        (repo / rel).write_text("other\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "other")
    _git(repo, "checkout", "-q", "main")
    for rel in BOUND:
        (repo / rel).write_text("main\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "main")
    _git(repo, "merge", "other", check=False)
    return repo


def _open_spent_lane(repo: Path) -> None:
    """Open the XS lane at HEAD and spend its budget on two other files, so any further path is over budget."""
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert xb.open_xs_lane(repo, SID, sha)
    for rel in ("lane1.py", "lane2.py"):
        (repo / rel).write_text(_lines(10, "changed"))
        xb.add_path(repo, SID, rel)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    scratch = tmp_path / "scratch_root"
    scratch.mkdir()
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    monkeypatch.setattr(hook, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (True, False))
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: True)
    return {"scratch": scratch, "outside": tmp_path / "elsewhere"}


def _bind(repo: Path) -> dict:
    handler = ipc.get_op_handler(OP)
    assert handler is not None, f"{OP} is not registered"
    return handler({"repo_root": str(repo)})


def _verdict(repo: Path, rel: str) -> dict:
    """The decision the Bash guard dispatch returns for a main-EM heredoc write to `rel` in `repo`
    (a heredoc body is projectable; the dispatch drops the verdict of an unmeasurable `printf x >`)."""
    target = str(repo / rel).replace("\\", "/")
    command = f"cat > {target} <<'EOF'\nx = 1\nEOF"
    raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "session_id": SID, "cwd": str(repo)})
    return (_dispatch.evaluate_payload_json(raw) or {}).get("hookSpecificOutput", {})


def _judged(out: dict) -> bool:
    """True when the verdict carries the xs-lane budget verdict (a deny or its advice)."""
    text = " ".join(str(out.get(key) or "") for key in ("permissionDecisionReason", "additionalContext"))
    return out.get("permissionDecision") == "deny" or "xs budget" in text.lower()


def test_the_bound_paths_pass_the_dispatch_and_only_they_do(world: dict) -> None:
    repo = _conflicted_clone(world["scratch"])
    _open_spent_lane(repo)
    for rel in (*BOUND, CLEAN):
        assert _judged(_verdict(repo, rel)), f"{rel} should be judged before the op"

    reply = _bind(repo)
    assert reply["outcome"] == "RECONCILE-CONFLICT-OPEN" and reply["bound"] is True
    assert reply["paths"] == sorted(_git(repo, "diff", "--name-only", "--diff-filter=U").stdout.split()) == BOUND

    for rel in BOUND:
        out = _verdict(repo, rel)
        assert out.get("permissionDecision") != "deny" and not _judged(out), rel
    assert _judged(_verdict(repo, CLEAN)), "a non-conflicted path is judged as without the op"


def test_the_binding_is_void_once_the_merge_aborts(world: dict) -> None:
    repo = _conflicted_clone(world["scratch"])
    _bind(repo)
    assert rm.read(repo) is not None
    _git(repo, "merge", "--abort")
    _open_spent_lane(repo)
    for rel in BOUND:
        assert _judged(_verdict(repo, rel)), rel


def test_a_checkout_outside_scratch_root_is_unchanged(world: dict) -> None:
    repo = _conflicted_clone(world["outside"])
    _open_spent_lane(repo)
    before = {rel: _verdict(repo, rel) for rel in (*BOUND, CLEAN)}
    assert all(_judged(out) for out in before.values())

    reply = _bind(repo)
    assert reply["bound"] is False and reply["outcome"] == "RECONCILE-BIND-NOT-SCRATCH"
    assert rm.read(repo) is None

    rm.write(repo, merge_head=rm.live_merge_head(repo), branch="main", paths=BOUND)
    for rel in (*BOUND, CLEAN):
        assert _judged(_verdict(repo, rel)), f"{rel}: a manifest outside scratch_root exempts nothing"
