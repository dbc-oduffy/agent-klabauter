"""dispatch.land_run on two live ledger-bearing sibling ask runs that declare one product file: the
junior is refused while the senior holds the path, the senior lands it whole, the junior's re-fire
lands its own rows with the ledger met, and a ledger landing that withholds a product path for a
non-sibling reason is reported as not landed."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_run, live_run_writes, own_edit_journal, peer_hunk_gate, run_token
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import shared_path_landing
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER, RECORD_DIR_ROOT, RUN_DIR_ROOT, ManifestRow, StageManifest, record_dir,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.session import core as session_core
from coordinator_core.session import scope as session_scope
from coordinator_core.session import touch_record
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SELF = "5e1f0000-0000-4000-8000-0000000000c3"
SENIOR_SESSION = "5e1f0000-0000-4000-8000-0000000000c4"  # a landing session is never its own holder (test_replay_preg4_halted_claims_successor_lands)


def _run_id(seconds_ago: int, tag: str) -> str:
    # trap: a run whose id is dated long ago reads as over, and an ended run's records claim no line
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - seconds_ago))}-{tag}"


SENIOR = _run_id(62, "aaaaaa")
JUNIOR = _run_id(61, "bbbbbb")
SOLO = _run_id(60, "cccccc")
SIZING = "state/sizings/20260101-a.yaml"
JUNIOR_SIZING = "state/sizings/20260101-b.yaml"
F = "pkg/shared.py"
T = "tests/test_junior.py"
REVIEWED = reviewed()
VERDICT = {"items": [{"id": "R1", "status": "met", "wired": True, "evidence": "fixture: the landed file holds the hunk"}]}
DLV = "dlv-alpha-aaaaaa"
PLAN = "docs/plans/p.md"
NODE = "tests/test_a.py::test_x"
CLOSED: list = []
BASE = "base = 0\n"
BOTH_HUNKS = "base = 0\nsenior = 1\njunior = 1\n"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _author(root: Path, rel: str, text: str) -> None:
    """Write ``rel`` as the run session would: a claim plus a recorded hash of the bytes written."""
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
    _write(root, F, BASE)
    _write(
        root, SIZING,
        "schema: sizing-object\nintent: Test intent, verbatim.\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship shared.py\n",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    _write(
        root, PLAN,
        f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\nprime_exit_criterion:\n"
        f"  statement: done\n  falsifier:\n    how: pytest {NODE} -q\n    expected_when_true: passes\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  disposition: open\n  body: |\n    b\n```\n",
    )
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    # SENIOR_SESSION has no session dir, and SELF's meta carries the running harness's stable_pid (the
    # registry shows it serving another session when the suite runs inside Claude Code): both read dead.
    monkeypatch.setattr(touch_record, "session_live", lambda sid, cwd=None: True)
    CLOSED.clear()
    real_close = land_run._close_job

    def capture(r, ctx):
        CLOSED.append(dict(ctx["inputs"]))
        return real_close(r, ctx)

    monkeypatch.setattr(land_run, "_close_job", capture)
    return root


def _declare_run(root: Path, run_id: str, paths: tuple, session: str = SELF, sizing: str = SIZING) -> str:
    """A live ledger-bearing ask run of ``session`` declaring ``paths`` in one chunk; returns its minted run token."""
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=paths),), deliverable_id=DLV, plan_path=PLAN)
    _write(root, f"{RUN_DIR_ROOT}/{run_id}/commit-request.txt", render_marker(request) + "\n")
    manifest = StageManifest(
        run_dir=f"{RECORD_DIR_ROOT}/{run_id}", rows=(ManifestRow(
            id="C1", agent_type="x", model="m", brief_path="b", writes=paths, wave=0, register_rows=("R1",),
        ),), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{run_id}/commit-request.txt",
    )
    staged = {**manifest.to_json(), "head_sha": _head(root)}
    _write(root, f"{RECORD_DIR_ROOT}/{run_id}/manifest.json", json.dumps(staged))
    _write(root, f"{run_id}.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{RECORD_DIR_ROOT}/{run_id}/manifest.json\n")
    rl.start(root, run_id, all_of_pm_ask=False)
    rl.bind(root, run_id, sizing)
    token = run_token.mint(root, run_id, f"{run_id}.mjs", session_id=session)
    live_run_writes.index_stage(root, run_id, staged)
    return token


def _land(root: Path, run_id: str, token: str, **extra) -> dict:
    params = {
        "script_path": f"{run_id}.mjs", "incomplete_chunks": [], "inline_review": dict(REVIEWED),
        "session_id": SELF, "run_id": run_id, "run_token": token, "ledger_verdict": VERDICT, **extra,
    }
    return land_run._handler(params, repo_root=root / ".git")


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD").strip()


def _landed_since(root: Path, base: str) -> set:
    """Paths the commits after ``base`` changed; the run's own record may follow its product in a commit of its own."""
    return set(_git(root, "diff", "--name-only", base, "HEAD").split())


def _dirty(root: Path) -> set:
    return {ln[3:] for ln in _git(root, "status", "--porcelain", "-uall").splitlines()}


@pytest.fixture
def siblings(repo):
    """SENIOR then JUNIOR, minted in that order, both declaring F; JUNIOR also T. F carries both hunks."""
    senior_token = _declare_run(repo, SENIOR, (F,), session=SENIOR_SESSION)
    time.sleep(0.05)
    # trap: two runs of one sizing are a run and its refire, and a refire is never held by its predecessor
    _write(repo, JUNIOR_SIZING, (repo / SIZING).read_text(encoding="utf-8"))
    junior_token = _declare_run(repo, JUNIOR, (F, T), sizing=JUNIOR_SIZING)
    # trap: each anchored on HEAD's line, so either hunk replays without the other
    own_edit_journal.append(record_dir(repo, SENIOR), F, "edit", BASE, BASE + "senior = 1\n")
    own_edit_journal.append(record_dir(repo, JUNIOR), F, "edit", BASE, BASE + "junior = 1\n")
    _author(repo, F, BOTH_HUNKS)
    journaled_write(repo, JUNIOR, T, "def test_junior():\n    assert True\n")
    _author(repo, T, "def test_junior():\n    assert True\n")
    return repo, senior_token, junior_token


def test_the_junior_is_refused_while_the_senior_holds_the_shared_path(siblings):
    repo, senior_token, junior_token = siblings
    head = _head(repo)

    out = _land(repo, JUNIOR, junior_token)

    assert out.get("refused") == shared_path_landing.SHARED_PATH_SIBLING_HELD, out
    assert out.get("committed") is not True
    assert F in out["error"] and f"held by {SENIOR}" in out["error"], out
    assert out["peer_held_left"] == [{"path": F, "sessions": [SENIOR_SESSION]}], out
    assert not {F, T} & _landed_since(repo, head), "neither the product nor its test"
    assert T in _dirty(repo) and F in _dirty(repo)
    assert run_token.admits(repo, JUNIOR, junior_token, f"{JUNIOR}.mjs")
    assert not CLOSED


def test_a_hold_seen_only_after_the_credit_gate_refuses_before_the_commit(siblings, monkeypatch):
    repo, _senior_token, junior_token = siblings
    head, real, calls = _head(repo), land_run._unlanded_pairs, []

    def late(*args, **kwargs):
        calls.append(1)
        return [] if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(land_run, "_unlanded_pairs", late)
    out = _land(repo, JUNIOR, junior_token)

    assert len(calls) > 1, "the hold was not looked for again"
    assert out.get("refused") == shared_path_landing.SHARED_PATH_SIBLING_HELD, out
    assert F in out["error"] and f"held by {SENIOR}" in out["error"], out
    assert not {F, T} & _landed_since(repo, head), "a test landed without its product"
    assert run_token.admits(repo, JUNIOR, junior_token, f"{JUNIOR}.mjs")


def test_the_senior_lands_its_own_line_of_the_shared_file_past_the_junior_declaration(siblings):
    repo, senior_token, junior_token = siblings

    head = _head(repo)
    out = _land(repo, SENIOR, senior_token)

    assert out["committed"] is True, out
    assert out.get("refused") != peer_hunk_gate.PEER_HUNKS_CO_DECLARED, out
    assert F in _landed_since(repo, head)
    assert _git(repo, "show", f"HEAD:{F}") == BASE + "senior = 1\n"
    assert F in _dirty(repo), "the junior's line stays in the tree"
    assert T in _dirty(repo)
    assert CLOSED and CLOSED[-1].get("ledger_met")


def test_the_junior_refire_after_the_senior_landed_lands_its_rows_with_the_ledger_met(siblings):
    repo, senior_token, junior_token = siblings
    refused = _land(repo, JUNIOR, junior_token)
    assert refused.get("refused") == shared_path_landing.SHARED_PATH_SIBLING_HELD, refused
    assert _land(repo, SENIOR, senior_token)["committed"] is True

    head = _head(repo)
    out = _land(repo, JUNIOR, junior_token)

    assert out["committed"] is True, out
    assert out.get("refused") is None, out
    assert T in _landed_since(repo, head)
    assert _git(repo, "show", f"HEAD:{F}") == BOTH_HUNKS
    assert F not in {p for ps in (out.get("stranded") or {}).values() for p in ps}
    assert F not in _dirty(repo) and T not in _dirty(repo)
    inputs = CLOSED[-1]
    assert inputs.get("ledger_met") and "unlanded" not in inputs, inputs
    assert shared_path_landing.LEDGER_WITHHELD_PRODUCT not in out


def test_a_ledger_landing_whose_only_product_path_is_withheld_is_not_landed(repo):
    token = _declare_run(repo, SOLO, (F, T))
    journaled_write(repo, SOLO, F, BOTH_HUNKS)
    _author(repo, F, BOTH_HUNKS)
    journaled_write(repo, SOLO, T, "def test_solo():\n    assert True\n")
    _author(repo, T, "def test_solo():\n    assert True\n")

    head = _head(repo)
    out = _land(repo, SOLO, token, withhold_paths=[{"path": F, "reason": "em keeps it"}])

    assert out.get("committed") is not True and out["refused"] == "land-not-landed", out
    assert f"unlanded: {F}" in out["error"], out
    assert T in _landed_since(repo, head) and F not in _landed_since(repo, head)
    assert F in _dirty(repo)
    assert not any(c.get("ledger_met") for c in CLOSED)
