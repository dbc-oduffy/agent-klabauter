"""A retired receipt records its cause (caller path, superseding run, matching key) and the full mint identity."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import run_token


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _receipt(repo: Path, run_id: str) -> dict:
    path = run_token._record_path(repo, run_id, retired=True)
    return json.loads(path.read_text(encoding="utf-8"))


def _mint(repo: Path, run_id: str = "ask-1") -> str:
    return run_token.mint(
        repo, run_id, "/s.js", session_id="sess", sizing_rel="state/sizings/x.yaml", kind="ask", ask_sha256="abc"
    )


def _caller_mint_replace(repo: Path, **kw) -> None:
    run_token.mint(repo, "ask-1", "/s.js", **kw)


def _caller_consume(repo: Path, **kw) -> None:
    run_token.consume(repo, "ask-1", **kw)


def _caller_discard(repo: Path, **kw) -> None:
    run_token.discard(repo, "ask-1", **kw)


def test_mint_replace_receipt_names_caller_cause_and_identity(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    _caller_mint_replace(repo, retired_cause={"by_run_id": "ask-2", "matching_key": "ask_sha256"})
    receipt = _receipt(repo, "ask-1")
    assert receipt["retired_cause"] == {
        "path": f"{__name__}:_caller_mint_replace",
        "by_run_id": "ask-2",
        "matching_key": "ask_sha256",
    }
    assert (receipt["session_id"], receipt["sizing_rel"], receipt["kind"], receipt["ask_sha256"]) == (
        "sess", "state/sizings/x.yaml", "ask", "abc")
    assert receipt["retired_at"].endswith("Z")
    assert set(run_token._RECEIPT_KEYS[:4]) <= set(receipt)


def test_consume_receipt_names_caller_path(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    _caller_consume(repo)
    cause = _receipt(repo, "ask-1")["retired_cause"]
    assert cause == {"path": f"{__name__}:_caller_consume"}


def test_discard_receipt_names_caller_path_and_given_cause(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    _caller_discard(repo, retired_cause={"by_run_id": "ask-9", "matching_key": "sizing_rel"})
    receipt = _receipt(repo, "ask-1")
    assert receipt["retired_cause"]["path"] == f"{__name__}:_caller_discard"
    assert receipt["retired_cause"]["by_run_id"] == "ask-9"
    assert receipt["retired_cause"]["matching_key"] == "sizing_rel"


def test_absent_identity_keys_are_not_written(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    run_token.mint(repo, "ask-1", "/s.js")
    _caller_discard(repo)
    receipt = _receipt(repo, "ask-1")
    assert "ask_sha256" not in receipt and "sizing_rel" not in receipt
    assert receipt["kind"] == "ask"


def test_spent_receipt_keeps_only_receipt_keys(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    run_token.consume(repo, "ask-1", landed={"sha": "deadbeef", "rows": [], "paths": []})
    spent = json.loads(run_token._record_path(repo, "ask-1", spent=True).read_text(encoding="utf-8"))
    assert "retired_cause" not in spent and "session_id" not in spent
