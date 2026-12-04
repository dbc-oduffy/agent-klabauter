"""dispatch.restore_retired_mint: exact restore of a wrongly retired never-started mint."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ipc import get_op_handler
from coordinator_core.ops.dispatch_emit import ask_contract, release_run_token, restore_retired_mint, run_token

SIZING = "state/sizings/s.yaml"
ASK = "a" * 64


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _mint(repo: Path, run_id: str = "ask-1", **kw) -> str:
    kw.setdefault("session_id", "s1")
    kw.setdefault("sizing_rel", SIZING)
    kw.setdefault("ask_sha256", ASK)
    return run_token.mint(repo, run_id, f"scratch/warp/{run_id}.workflow.mjs", **kw)


def _release(repo: Path, run_id: str = "ask-1") -> None:
    assert release_run_token._handler({"run_id": run_id}, repo_root=repo)["released"] is True


def _restore(repo: Path, run_id: str = "ask-1") -> dict:
    return restore_retired_mint._handler({"run_id": run_id}, repo_root=repo)


def _live(repo: Path, run_id: str = "ask-1") -> dict:
    return json.loads(run_token._record_path(repo, run_id).read_text(encoding="utf-8"))


def test_registered_op() -> None:
    assert get_op_handler("dispatch.restore_retired_mint") is restore_retired_mint._handler


def test_restore_returns_same_digest_script_and_notes_intact(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = _mint(repo)
    before = _live(repo)
    run_dir = repo / ask_contract.RECORD_DIR_ROOT / "ask-1"
    run_dir.mkdir(parents=True)
    notes = run_dir / "notes.jsonl"
    notes.write_bytes(b'{"note": "C12 amendment"}\n')
    _release(repo)
    assert not run_token.is_live(repo, "ask-1")

    reply = _restore(repo)

    assert reply["ok"] is True and reply["restored"] is True and reply["sha256"] == before["sha256"]
    after = _live(repo)
    for key in ("sha256", "script_path", "minted_at", "session_id", "sizing_rel", "kind", "ask_sha256"):
        assert after[key] == before[key]
    assert "restored_at" in after
    assert run_token.is_live(repo, "ask-1")
    assert run_token.admits(repo, "ask-1", token, "scratch/warp/ask-1.workflow.mjs")
    assert notes.read_bytes() == b'{"note": "C12 amendment"}\n'


def test_second_call_refused_live_record_present(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    _release(repo)
    assert _restore(repo)["ok"] is True
    again = _restore(repo)
    assert again["ok"] is False and again["reason"] == "live record present"


def test_no_retired_receipt_refused(tmp_path: Path) -> None:
    reply = _restore(_repo(tmp_path), "ask-9")
    assert reply["ok"] is False and reply["reason"] == "no retired receipt"


def test_claimed_record_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = _mint(repo)
    _release(repo)
    claimed = run_token._record_path(repo, "ask-1", claimed=True)
    claimed.parent.mkdir(parents=True, exist_ok=True)
    claimed.write_text("{}", encoding="utf-8")
    reply = _restore(repo)
    assert reply["ok"] is False and reply["reason"] == "claimed record present"
    assert token and not run_token._record_path(repo, "ask-1").exists()


def test_same_ask_live_record_refused_and_different_ask_allowed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    _release(repo)
    _mint(repo, "ask-2", sizing_rel="state/sizings/other.yaml")
    refused = _restore(repo)
    assert refused["ok"] is False and "ask-2" in refused["reason"]
    _release(repo, "ask-2")
    _mint(repo, "ask-3", sizing_rel="state/sizings/other.yaml", ask_sha256="b" * 64)
    assert _restore(repo)["ok"] is True


def test_started_run_dir_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    _release(repo)
    run_dir = repo / ask_contract.RECORD_DIR_ROOT / "ask-1"
    run_dir.mkdir(parents=True)
    (run_dir / ask_contract.RUN_STAGE_FILE).write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    reply = _restore(repo)
    assert reply["ok"] is False and reply["reason"].startswith("run already started")
    (run_dir / ask_contract.RUN_STAGE_FILE).write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    assert _restore(repo)["ok"] is True


def test_emit_receipt_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    _release(repo)
    run_dir = repo / ask_contract.RECORD_DIR_ROOT / "ask-1"
    run_dir.mkdir(parents=True)
    (run_dir / "w.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    reply = _restore(repo)
    assert reply["ok"] is False and reply["reason"].startswith("run already started")


def test_legacy_shape_receipt_restores_with_keys_present(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = _mint(repo)
    digest = _live(repo)["sha256"]
    _release(repo)
    receipt_path = run_token._record_path(repo, "ask-1", retired=True)
    legacy = {k: v for k, v in json.loads(receipt_path.read_text(encoding="utf-8")).items()
              if k in ("run_id", "sha256", "script_path", "minted_at", "retired_at")}
    receipt_path.write_text(json.dumps(legacy), encoding="utf-8")

    reply = _restore(repo)

    assert reply["ok"] is True and reply["sha256"] == digest
    after = _live(repo)
    assert not {"session_id", "sizing_rel", "kind", "ask_sha256"} & set(after)
    assert run_token.admits(repo, "ask-1", token, "scratch/warp/ask-1.workflow.mjs")


def test_incomplete_receipt_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    _release(repo)
    receipt_path = run_token._record_path(repo, "ask-1", retired=True)
    receipt_path.write_text(json.dumps({"run_id": "ask-1", "sha256": "x"}), encoding="utf-8")
    reply = _restore(repo)
    assert reply["ok"] is False and reply["reason"].startswith("receipt lacks")


def test_bad_params(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert restore_retired_mint._handler({}, repo_root=repo)["ok"] is False
    assert restore_retired_mint._handler({"run_id": "x"}, repo_root=None)["ok"] is False
    assert _restore(repo, "../x")["ok"] is False


def test_restore_preserves_two_other_live_mints_byte_for_byte(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = _mint(repo)
    _release(repo)
    others = {}
    for run_id, key in (("ask-2", "b"), ("ask-3", "c")):
        _mint(repo, run_id, sizing_rel=f"state/sizings/{run_id}.yaml", ask_sha256=key * 64)
        path = run_token._record_path(repo, run_id)
        others[path] = path.read_bytes()
    assert _restore(repo)["ok"] is True
    assert run_token.admits(repo, "ask-1", token, "scratch/warp/ask-1.workflow.mjs")
    assert {path: path.read_bytes() for path in others} == others


def test_restore_refuses_inner_script_on_disk(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    _release(repo)
    script = repo / "scratch/warp/ask-1.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("// emitted", encoding="utf-8")
    assert _restore(repo)["reason"] == f"run already started: {script.name}"


def test_restore_refuses_receipt_for_another_run(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    _release(repo)
    path = run_token._record_path(repo, "ask-1", retired=True)
    receipt = json.loads(path.read_bytes())
    receipt["run_id"] = "ask-2"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    assert _restore(repo)["reason"] == "retired receipt identity mismatch"


def test_restore_refuses_exact_sizing_supersession(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    run_token.consume(
        repo, "ask-1", retired_cause={"by_run_id": "ask-2", "matching_key": f"sizing_rel:{SIZING}"}
    )
    assert _restore(repo)["reason"] == "receipt records a supersession or claim"
