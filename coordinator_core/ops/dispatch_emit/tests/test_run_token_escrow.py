"""run_token escrow: written at emit for a launcher child, peeked read-only, dead with the record."""

from __future__ import annotations

import json
import time

import pytest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.testing import git_setup


def _repo(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def _escrow_file(repo, run_id: str = "ask-1"):
    return run_token._record_path(repo, run_id, escrow=True)


def test_escrowed_returns_the_token_for_a_fresh_record(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = run_token.mint(repo, "ask-1", "a.mjs")
    assert run_token.escrowed(repo, "ask-1") is None
    assert run_token.escrow(repo, "ask-1", token)
    assert run_token.escrowed(repo, "ask-1") == token
    assert run_token.escrowed(repo, "ask-1") == token


def test_escrow_refuses_no_git_dir_and_malformed_id(tmp_path: Path) -> None:
    assert not run_token.escrow(tmp_path, "ask-1", "a" * 32)
    repo = _repo(tmp_path)
    assert not run_token.escrow(repo, "../x", "a" * 32)
    assert run_token.escrowed(repo, "../x") is None


def test_claimed_run_does_not_admit_and_release_restores(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = run_token.mint(repo, "ask-1", "a.mjs")
    run_token.escrow(repo, "ask-1", token)
    assert run_token.redeem(repo, "ask-1", token, "a.mjs")
    assert run_token.escrowed(repo, "ask-1") is None
    assert run_token.release(repo, "ask-1", token, "a.mjs")
    assert run_token.escrowed(repo, "ask-1") == token


def test_consume_and_discard_remove_the_escrow(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for remover in (lambda: run_token.consume(repo, "ask-1"), lambda: run_token.discard(repo, "ask-1")):
        token = run_token.mint(repo, "ask-1", "a.mjs")
        run_token.escrow(repo, "ask-1", token)
        assert _escrow_file(repo).exists()
        remover()
        assert not _escrow_file(repo).exists()
        assert run_token.escrowed(repo, "ask-1") is None


def test_mint_unlinks_a_stale_escrow(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    old = run_token.mint(repo, "ask-1", "a.mjs")
    run_token.escrow(repo, "ask-1", old)
    new = run_token.mint(repo, "ask-1", "a.mjs")
    assert not _escrow_file(repo).exists()
    assert run_token.escrowed(repo, "ask-1") is None
    run_token.escrow(repo, "ask-1", new)
    assert run_token.escrowed(repo, "ask-1") == new


def test_launcher_resend_publishes_replacement_escrow_after_mint(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import op

    repo = _repo(tmp_path)
    run_id = "ask-20261202T200418-abcdef"
    script = "scratch/with space/" + run_id + ".workflow.mjs"
    path = repo / script
    path.parent.mkdir(parents=True)
    path.write_text("export const meta = {};", encoding="utf-8")
    ask = "exercise a lost launcher emit reply"
    old = run_token.mint(repo, run_id, script, ask_sha256=op.ask_identity_hash(ask))
    assert run_token.escrow(repo, run_id, old)
    write_escrow = run_token.escrow
    observed = []

    def consume():
        return (
            run_token.escrowed(repo, run_id) is not None,
            run_token.admits(repo, run_id, old, str(path)),
            run_token.admits(repo, run_id, old, str(path.with_name("different.workflow.mjs"))),
        )

    with ThreadPoolExecutor(max_workers=1) as consumer:
        def publish(root, emitted_id, token):
            observed.append(consumer.submit(consume).result(timeout=3))
            return write_escrow(root, emitted_id, token)

        monkeypatch.setattr(run_token, "escrow", publish)
        result = op._dispatch_emit({"ask": ask, "target_root": str(repo), "launcher_child": True})

    assert result.get("deduped") and result["run_id"] == run_id
    returned_token = "runToken" in result["fire_args"]
    assert not returned_token
    assert observed == [(False, True, False)]
    token = run_token.escrowed(repo, run_id)
    rotated = bool(token and token != old)
    assert rotated
    assert run_token.admits(repo, run_id, token, str(path))
    assert run_token.admits(repo, run_id, old, str(path))


def test_aged_record_and_digest_mismatch_and_malformed_token_refuse(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = run_token.mint(repo, "ask-1", "a.mjs")
    run_token.escrow(repo, "ask-1", "b" * 32)
    assert run_token.escrowed(repo, "ask-1") is None
    run_token.escrow(repo, "ask-1", "NOT-A-TOKEN")
    assert run_token.escrowed(repo, "ask-1") is None
    run_token.escrow(repo, "ask-1", token)
    assert run_token.escrowed(repo, "ask-1") == token
    live = run_token._record_path(repo, "ask-1")
    record = json.loads(live.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - run_token.TTL_SECONDS - 10
    live.write_text(json.dumps(record), encoding="utf-8")
    assert run_token.escrowed(repo, "ask-1") is None


def test_escrow_files_are_not_live_or_held_records(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = run_token.mint(repo, "ask-1", "a.mjs")
    run_token.escrow(repo, "ask-1", token)
    assert [r["run_id"] for r in run_token.live_records(repo)] == ["ask-1"]
    run_token.consume(repo, "ask-1")
    run_token.escrow(repo, "ask-1", token)
    assert list(run_token.live_records(repo)) == []
    assert run_token.held_records(repo) == []


def test_sweep_expired_escrows_unlinks_only_the_aged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for rid in ("old", "new"):
        run_token.escrow(repo, rid, "c" * 32)
    now = time.time() + run_token.TTL_SECONDS + 5
    path = _escrow_file(repo, "new")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = now
    path.write_text(json.dumps(record), encoding="utf-8")
    assert run_token.sweep_expired_escrows(repo, now=now) == 1
    assert not _escrow_file(repo, "old").exists()
    assert _escrow_file(repo, "new").exists()
    assert run_token.sweep_expired_escrows(tmp_path / "nowhere") == 0


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_halt_commit_gate_admits_only_the_landing_committed_halt_write(tmp_path):
    """`headless._verified_halt_commit` (the halt-commit exemption from the staged-binding raise)
    driven through the real halt writer: the fresh halt write and its replay are admitted; a sha
    the landing never recorded is refused."""
    import subprocess

    from coordinator_core.ops.dispatch_emit import land_run_halt, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.grind_commit_contract import ALREADY_LANDED_KEY
    from coordinator_core.ops.workflow_fire import headless
    from coordinator_core.win_portability import no_console_creationflags

    def git(*args: str) -> str:
        return git_setup.run(["git", *args], cwd=str(tmp_path), check=True, capture_output=True,
                              text=True, **no_console_creationflags()).stdout

    git("init", "-q")
    git("config", "user.email", "t@t.example")
    git("config", "user.name", "t")
    git("config", "core.autocrlf", "false")
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "docs" / "plans" / "peer.md").write_text("peer\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "seed")
    run_id = "ask-20261203T021500-bbbbbb"
    record = tmp_path / RECORD_DIR_ROOT / run_id / "run.json"
    record.parent.mkdir(parents=True)
    record.write_text("run\n", encoding="utf-8")
    (tmp_path / "run.mjs").write_text("// script\n", encoding="utf-8")
    halted = {"halted": "ledger-check", "reason": "row R1 open"}
    token = run_token.mint(tmp_path, run_id, "run.mjs")
    params = {"run_id": run_id, "run_token": token, "script_path": "run.mjs", HALTED_RECORD_PARAM: halted}

    before = headless._halt_landing_before(tmp_path, params)
    landed = land_run_halt.land(tmp_path, tmp_path, params)
    assert landed.get("committed") is True, landed
    assert headless._verified_halt_commit(tmp_path, params, before, {"committed": True, "sha": landed["sha"]})

    # The replay a worker sends when its halt write already landed: the recorded
    # receipt must match the captured one, and the named commit is still verified.
    before_retry = headless._halt_landing_before(tmp_path, params)
    retry_reply = {"committed": True, "sha": landed["sha"], ALREADY_LANDED_KEY: True}
    assert headless._verified_halt_commit(tmp_path, params, before_retry, retry_reply)
    assert not headless._verified_halt_commit(
        tmp_path, params, before_retry, {"committed": True, "sha": before[1], ALREADY_LANDED_KEY: True})

    # A sha the landing never recorded is refused: the pre-halt tip names no halt
    # commit on the walked chain, and a later unrelated commit never matches the
    # receipt the halt writer recorded.
    forged = {"committed": True, "sha": before[1]}
    assert not headless._verified_halt_commit(tmp_path, params, before, forged)
    (tmp_path / "noise.txt").write_text("noise\n", encoding="utf-8")
    git("add", "noise.txt")
    git("commit", "-q", "-m", "noise")
    noise = git("rev-parse", "HEAD").strip()
    assert noise != landed["sha"]
    assert not headless._verified_halt_commit(tmp_path, params, before, {"committed": True, "sha": noise})


def test_dependents_unstarted_halt_token_admitted(tmp_path: Path) -> None:
    """A halted run's own token is admitted whichever of the run's two engine scripts the halt commit names; another run's script and a foreign token are refused."""
    from coordinator_core.ops.dispatch_emit import land_run_halt
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
    from coordinator_core.ops.dispatch_emit.run_script import RESUME_SCRIPT_FILE

    repo = _repo(tmp_path)
    run_id = "ask-20261215T000000-abcdef"
    scratch = f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs"
    resume = (record_dir(repo, run_id) / RESUME_SCRIPT_FILE).relative_to(repo).as_posix()
    other = f"{RUN_DIR_ROOT}/ask-20261215T000001-fedcba.workflow.mjs"
    token = run_token.mint(repo, run_id, scratch)
    foreign = run_token.mint(repo, "ask-20261215T000002-111111", other)

    assert run_token.halt_own_token(repo, run_id, token, scratch)
    assert run_token.halt_own_token(repo, run_id, token, resume)
    assert not run_token.halt_own_token(repo, run_id, token, other)
    assert not run_token.halt_own_token(repo, run_id, foreign, resume)
    halted = {"halted": "dependents_unstarted", "reason": "dependents held"}
    reply = land_run_halt.land(repo, repo, {"run_id": run_id, "run_token": foreign, "script_path": resume, "halted_by": halted})
    assert reply.get("refused") == "run-token"
