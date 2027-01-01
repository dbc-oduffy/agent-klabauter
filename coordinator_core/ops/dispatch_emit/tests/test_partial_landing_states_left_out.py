"""dispatch.land_run: a normal landing that leaves a declared code file out says so in its title, body and reply
(`left_out`, `rows_left`, `holds`) while the same files land as before; a landing that leaves nothing out keeps its
title and body; the halt-record recogniser accepts a record title with a left-out suffix."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_declared_settle, land_run, landing_integrity, peer_hunk_gate, run_token
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RUN_DIR_ROOT,
    StageManifest,
    halted_run_id,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.session import core as session_core
from coordinator_core.session import scope as session_scope
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SELF = "5e1f0000-0000-4000-8000-0000000000c4"
RUN = "ask-20261113T110000-c4c4c4"
PEER = "ask-20261113T100000-aaaaaa"
SIZING = "state/sizings/20260101-a.yaml"
DLV = "dlv-alpha-aaaaaa"
PLAN = "docs/plans/p.md"
CODE_ONE = "coordinator_core/one.py"
CODE_TWO = "coordinator_core/two.py"
CODE_THREE = "coordinator_core/three.py"
DOC = "docs/" "wiki/note.md"
VERDICT = {"items": [{"id": "R1", "status": "met", "met_by": "a.py", "wired": True}]}
MET = {"status": "met", "observation": "obs", "sidecar": "j.md"}


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _author(root: Path, rel: str, text: str) -> None:
    _write(root, rel, text)
    session_scope.touch(SELF, rel, cwd=str(root))
    touch_record.append_event(
        touch_record.sink_path(session_dir_for(root / ".git", SELF)),
        session_id=SELF, agent_id=None, verb="T", path=rel,
        content_hash=touch_record.compute_content_hash(root / rel), kind="w",
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.autocrlf", "false")
    _write(root, ".gitignore", "scratch/\n.coordinator-local/\n")
    _write(root, "README.md", "seed\n")
    for rel in (CODE_ONE, CODE_TWO, CODE_THREE):
        _write(root, rel, "x = 0\n")
    _write(
        root, SIZING,
        "schema: sizing-object\nintent: Test intent, verbatim.\nestimate:\n  tshirt: XS\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship it\n",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    _write(
        root, PLAN,
        f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  disposition: open\n  body: |\n    b\n"
        "- id: C2\n  title: t\n  disposition: open\n  body: |\n    b\n```\n",
    )
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    return root


def _hold_late(monkeypatch, held: str) -> None:
    real = land_run._integrity

    def integrity(*args, **kwargs):
        findings = real(*args, **kwargs)
        return [
            *findings,
            landing_integrity.Finding(held, peer_hunk_gate.PEER_HUNKS_CO_DECLARED, f"{PEER}: also declared by that unlanded run"),
        ]

    monkeypatch.setattr(land_run, "_integrity", integrity)
    monkeypatch.setattr(co_declared_settle, "sibling_halted", lambda root, sibling: False)


def _land(
    root: Path, monkeypatch, *, c1_paths=(CODE_ONE, CODE_TWO), c2_paths=(CODE_THREE,), changed=(CODE_ONE, CODE_TWO),
    held: str = "", incomplete=(),
) -> dict:
    """C1 declares ``c1_paths`` and C2 ``c2_paths``; every path in ``changed`` is the session's own dirty write."""
    _write(root, "reports/C1.md", "DONE: C1\n")
    _write(root, "reports/C2.md", "BLOCKED: C2 did not finish\n" if incomplete else "DONE: C2\n")
    _author(root, DOC, "doc\n")
    for rel in changed:
        _author(root, rel, "x = 100\n")
    request = CommitRequest(
        chunks=(
            ChunkCommit(id="C1", title="t", paths=(DOC, *c1_paths), report="reports/C1.md"),
            ChunkCommit(id="C2", title="t", paths=tuple(c2_paths), report="reports/C2.md"),
        ),
        deliverable_id=DLV, plan_path=PLAN,
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(), review_code_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt",
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, f"{RUN}.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/{RUN}/manifest.json\n")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING)
    token = run_token.mint(root, RUN, f"{RUN}.mjs", session_id=SELF)
    if held:
        _hold_late(monkeypatch, held)
    return land_run._handler(
        {
            "script_path": f"{RUN}.mjs", "incomplete_chunks": list(incomplete),
            "inline_review": {**reviewed(), "integration_stem": "s", "criterion": dict(MET)},
            "session_id": SELF, "run_id": RUN, "run_token": token,
            "ledger_verdict": VERDICT,
        },
        repo_root=root / ".git",
    )


def _message(root: Path) -> str:
    return _git(root, "log", "-1", "--format=%B")


def _committed(root: Path) -> list:
    return _git(root, "show", "--name-only", "--format=", "HEAD").split()


def test_a_declared_file_held_late_is_named_in_title_body_and_reply_while_the_other_lands(repo, monkeypatch):
    out = _land(repo, monkeypatch, held=CODE_TWO)

    message = _message(repo)
    assert out["committed"] is True, out
    assert CODE_ONE in _committed(repo) and CODE_TWO not in _committed(repo), out
    assert message.splitlines()[0].startswith(f"C1 (left out: {CODE_TWO}: "), message
    assert any(line.startswith(f"Left-Out: {CODE_TWO}: ") for line in message.splitlines()), message
    assert out["holds"] == "code", out
    assert list(out["left_out"]) == [CODE_TWO], out
    assert "C1" in out["rows_left"], out


def test_an_unfinished_row_with_a_changed_code_file_is_left_out_and_the_finished_row_lands(repo, monkeypatch):
    out = _land(
        repo, monkeypatch, c1_paths=(CODE_ONE,), c2_paths=(CODE_TWO,), changed=(CODE_ONE, CODE_TWO), incomplete=["C2"],
    )

    message = _message(repo)
    assert out["committed"] is True, out
    assert CODE_ONE in _committed(repo) and CODE_TWO not in _committed(repo), out
    assert out["left_out"] == {CODE_TWO: "row C2 did not finish"}, out
    assert "C2" in out["rows_left"], out
    assert f"Left-Out: {CODE_TWO}: row C2 did not finish" in message.splitlines(), message
    assert "Row-Left: C2: " in message, message
    assert message.splitlines()[0].startswith(f"C1 (left out: {CODE_TWO}: row C2 did not finish): "), message


def test_an_unfinished_row_that_changed_nothing_leaves_the_title_alone_but_is_named_in_rows_left(repo, monkeypatch):
    out = _land(
        repo, monkeypatch, c1_paths=(CODE_ONE,), c2_paths=(CODE_TWO,), changed=(CODE_ONE,), incomplete=["C2"],
    )

    message = _message(repo)
    assert out["committed"] is True, out
    assert message.splitlines()[0] == "C1: t", message
    assert out["left_out"] == {}, out
    assert "C2" in out["rows_left"], out


def test_a_landing_that_leaves_nothing_out_keeps_its_title_and_body(repo, monkeypatch):
    out = _land(repo, monkeypatch, c1_paths=(CODE_ONE,), c2_paths=(CODE_TWO,), changed=(CODE_ONE, CODE_TWO))

    message = _message(repo)
    assert out["committed"] is True, out
    assert message.splitlines()[0] == "C1, C2: t; t", message
    assert "Left-Out:" not in message and "Row-Left:" not in message and "Holds:" not in message, message
    assert out["holds"] == "code", out
    assert out["left_out"] == {}, out
    assert out["rows_left"] == {}, out


def test_the_halt_record_recogniser_accepts_a_record_title_with_a_left_out_suffix(repo, monkeypatch):
    run_id = "ask-20261113T110000-c4c4c4"
    title = f"warp: record halted {run_id} run artifacts (records only; left out: a.py: peer-held)"
    assert halted_run_id(title) == run_id
    assert halted_run_id(f"warp: record halted {run_id} run artifacts") == run_id

    calls = []
    from coordinator_core.git import commit_walk
    from coordinator_core.ops.dispatch_emit import land_run_halt

    monkeypatch.setattr(commit_walk, "commit_meta", lambda *a, **k: {"message": title + "\n\nbody"})
    monkeypatch.setattr(land_run_halt, "_reconcile_landing", lambda *a, **k: calls.append("reconcile") or {"x": 1})
    monkeypatch.setattr(land_run_halt, "resend_reply", lambda root, params, reply: {"resend": reply})
    from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM

    head = "a" * 40
    params = {"run_id": run_id, "run_token": "t", "script_path": "s.mjs", HALTED_RECORD_PARAM: {"k": 1}}
    assert land_run._halt_commit_on_head(repo, params, head) == {"resend": {"x": 1}}
    assert calls == ["reconcile"]

    monkeypatch.setattr(commit_walk, "commit_meta", lambda *a, **k: {"message": "warp: record halted other-run run artifacts"})
    assert land_run._halt_commit_on_head(repo, params, head) is None
