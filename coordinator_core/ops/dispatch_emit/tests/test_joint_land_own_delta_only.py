"""A joint land composes a shared path from per-run own deltas only, never from a run's worktree print."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_cycle, halted_run, halted_run_landed, halted_withheld_index
from coordinator_core.ops.dispatch_emit import joint_leg_verdict as jlv
from coordinator_core.ops.dispatch_emit import land_run_joint as joint
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

A = "ask-20261202T100000-aaaaaa"
B = "ask-20261202T101000-bbbbbb"
SHARED = "bin/shared.py"
BASE = "".join(f"line{i}\n" for i in range(1, 9))
A_ONLY = "def helper_a():\n    return 1\n"
B_ONLY = "def helper_b():\n    return 2\n"


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    done = subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, input=stdin, **no_console_creationflags(),
    )
    return done.stdout.decode("utf-8")


def _blob(repo: Path, text: str) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", stdin=text.encode("utf-8")).strip()


def _edit(text: str, line: int, to: str) -> str:
    rows = text.splitlines(keepends=True)
    rows[line - 1] = to + "\n"
    return "".join(rows)


def _put(root: Path, rel: str, text: str) -> None:
    (root / rel).write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "t")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "t@t")
    monkeypatch.setattr(halted_run_landed, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(joint, "run_leg", lambda *a, **k: (_ for _ in ()).throw(AssertionError("leg ran in the op")))
    monkeypatch.setattr(jlv, "launch", lambda root, ids, key, spawn=None: True)
    real_key = jlv.leg_key

    def keyed(head_sha, ids, union, composed, root, seeds):
        key = real_key(head_sha, ids, union, composed, root, seeds)
        jlv._write_record(root, ids, {"key": key, "verdict": "green", "detail": "detail"})
        return key

    monkeypatch.setattr(jlv, "leg_key", keyed)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "bin").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    _put(root, SHARED, BASE)
    _put(root, "a.py", "a0\n")
    _put(root, "b.py", "b0\n")
    _git(root, "add", "--", SHARED, "a.py", "b.py")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _halt(root: Path, run_id: str, own: dict, own_delta: dict, prints: dict) -> None:
    """A halted co_tenant_wait run withholding every path of `own` (its worktree text) and `own_delta`
    (path -> HEAD plus only this run's hunks), with `prints` as its withheld-prints record."""
    rd = root / "state/warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    head = _git(root, "rev-parse", "HEAD").strip()
    halted_run.write_halt_marker(rd, halted="co_tenant_wait", sizing_rel=None, run_base_sha=head)
    withheld = sorted({*own, *own_delta})
    halted_run.record_withheld(rd, {p: "hunks" for p in withheld})
    kept = {p: _blob(root, t) for p, t in own.items()}
    (rd / "kept.json").write_text(json.dumps({"chunks": {"X1": {"paths": kept}}, "plan_gate": None}), encoding="utf-8")
    baseline = {p: _blob(root, _git(root, "show", f"HEAD:{p}")) for p in withheld if (root / p).exists()
                and _git(root, "ls-files", "--", p).strip()}
    (rd / "manifest.json").write_text(json.dumps({"write_baseline": baseline}), encoding="utf-8")
    deltas = {p: {"blob": _blob(root, t)} for p, t in own_delta.items()}
    (rd / WITHHELD_OWN_DELTA_FILE).write_text(json.dumps({"paths": deltas}), encoding="utf-8")
    (rd / "withheld-prints.json").write_text(json.dumps({p: _blob(root, t) for p, t in prints.items()}), encoding="utf-8")
    halted_withheld_index.add_run(root, run_id, withheld)


def _shared_pair(root: Path) -> tuple:
    """Runs A and B share SHARED; the worktree and A's print carry both hunks plus a foreign one."""
    a_text, b_text = _edit(BASE, 1, "A-ONE"), _edit(BASE, 8, "B-EIGHT")
    both = _edit(a_text, 8, "B-EIGHT")
    foreign = _edit(both, 4, "FOREIGN")
    _halt(root, A, {"a.py": "a1\n", SHARED: foreign}, {"a.py": "a1\n", SHARED: a_text},
          {"a.py": "a1\n", SHARED: foreign})
    _halt(root, B, {"b.py": "b1\n", SHARED: b_text}, {"b.py": "b1\n", SHARED: b_text},
          {"b.py": "b1\n", SHARED: b_text})
    _put(root, SHARED, foreign)
    _put(root, "a.py", "a1\n")
    _put(root, "b.py", "b1\n")
    return a_text, b_text, both


def _drop_own_delta(root: Path, run_id: str, path: str) -> None:
    target = record_dir(root, run_id) / WITHHELD_OWN_DELTA_FILE
    doc = json.loads(target.read_text(encoding="utf-8"))
    doc["paths"].pop(path)
    target.write_text(json.dumps(doc), encoding="utf-8")


def test_the_joint_composes_head_plus_each_own_hunk_once_and_never_a_foreign_hunk(repo):
    _a, _b, both = _shared_pair(repo)

    reply = joint.land_now(repo, repo, {"joint": [A, B]})

    assert reply["committed"] is True, reply
    committed = _git(repo, "show", f"HEAD:{SHARED}").replace("\r\n", "\n")
    assert committed == both
    assert committed.count("A-ONE") == 1 and committed.count("B-EIGHT") == 1 and "FOREIGN" not in committed


def test_a_run_with_no_own_delta_for_the_path_refuses_rather_than_take_its_print(repo):
    _shared_pair(repo)
    _drop_own_delta(repo, A, SHARED)
    head = _git(repo, "rev-parse", "HEAD").strip()

    reply = joint.land_now(repo, repo, {"joint": [A, B]})

    assert reply["committed"] is False and reply["refused"] == joint.REFUSED_COMPOSE, reply
    assert SHARED in reply["error"] and A in reply["error"]
    assert _git(repo, "rev-parse", "HEAD").strip() == head


def test_joint_needs_finds_a_dependency_from_own_delta_content_with_no_shared_path(repo):
    _put(repo, "a.py", "def keep():\n    return 0\n")
    _put(repo, "b.py", "def other():\n    return 0\n")
    _git(repo, "add", "--", "a.py", "b.py")
    _git(repo, "commit", "-q", "-m", "py")
    head_a, head_b = _git(repo, "show", "HEAD:a.py"), _git(repo, "show", "HEAD:b.py")
    a_delta = head_a + "\n\ndef use_it():\n    return helper_b()\n"
    b_delta = head_b + "\n\n" + B_ONLY
    _halt(repo, A, {"a.py": a_delta}, {"a.py": a_delta}, {"a.py": a_delta})
    _halt(repo, B, {"b.py": b_delta}, {"b.py": b_delta}, {"b.py": b_delta})

    assert co_tenant_cycle.joint_needs(repo, A, [A, B]) == (B,)
    assert co_tenant_cycle.joint_needs(repo, B, [A, B]) == ()


def test_joint_needs_ignores_a_name_no_own_delta_defines(repo):
    _put(repo, "a.py", "def keep():\n    return 0\n")
    _git(repo, "add", "--", "a.py")
    _git(repo, "commit", "-q", "-m", "py")
    a_delta = _git(repo, "show", "HEAD:a.py") + "\n\n" + A_ONLY + "\ndef use_it():\n    return helper_a()\n"
    _halt(repo, A, {"a.py": a_delta}, {"a.py": a_delta}, {"a.py": a_delta})
    _halt(repo, B, {"b.py": "b1\n"}, {"b.py": "b1\n"}, {"b.py": "b1\n"})

    assert co_tenant_cycle.joint_needs(repo, A, [A, B]) == ()
