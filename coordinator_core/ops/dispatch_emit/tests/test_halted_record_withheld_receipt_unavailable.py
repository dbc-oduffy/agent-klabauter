"""A halt names withheld-own-delta.json only when it was written and committed; else receipt unavailable, with the reason."""

from __future__ import annotations

import json

import pytest

from coordinator_core import atomic_replace
from coordinator_core.ops.dispatch_emit import halt_refire, halted_record_commit, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.conftest import records_only_halt
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    RUN,
    _git,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SHARED = "src/shared.py"
RECORD = f"{RECORD_DIR_ROOT}/{RUN}"
REL = f"{RECORD}/{halt_refire.WITHHELD_OWN_DELTA_FILE}"


def _text(edits: dict) -> bytes:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11)).encode("utf-8")


def _put(root, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _halted_run(root) -> None:
    _put(root, SHARED, _text({}))
    _git(["add", SHARED], root)
    _git(["commit", "-q", "-m", "shared"], root)
    _put(root, SHARED, _text({2: "PEER"}))
    blob = _git(["hash-object", "-w", "--no-filters", SHARED], root).strip()
    _put(root, SHARED, _text({2: "PEER", 8: "OWN"}).replace(b"\n", b"\r\n"))
    _put(root, f"{RECORD}/halted.json", json.dumps({
        "status": "halted", "halted": "ledger-check",
        "run_artifacts": {"withheld": {SHARED: "halt-record-only"}},
    }).encode("utf-8"))
    _put(root, f"{RECORD}/manifest.json", json.dumps({"rows": [], "write_baseline": {SHARED: blob}}).encode("utf-8"))


def _land(root) -> dict:
    return terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: LEDGER}, repo_root=root / ".git")


def _track_run_state(root, monkeypatch) -> None:
    """Run state tracked, and the receipt on the cross-box allowlist the halt commit lands from."""
    (root / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")
    real = halted_record_commit.is_cross_box_record
    monkeypatch.setattr(
        halted_record_commit, "is_cross_box_record",
        lambda rel: real(rel) or str(rel).endswith(halt_refire.WITHHELD_OWN_DELTA_FILE),
    )


def test_a_written_and_committed_receipt_is_named_and_in_the_commit(repo, monkeypatch) -> None:
    _track_run_state(repo, monkeypatch)
    _halted_run(repo)

    out = _land(repo)

    records_only_halt(out, SHARED)
    assert out.get("withheld_own_delta") == REL, out["run_artifacts"]
    assert REL in out["halt_commit"]["paths"]
    assert "withheld_own_delta_receipt" not in out
    assert REL in _git(["show", "--name-only", "--format=", "HEAD"], repo).split()


def test_a_written_receipt_the_commit_never_staged_is_not_named(repo) -> None:
    _halted_run(repo)

    out = _land(repo)

    assert (repo / REL).is_file()
    assert REL not in out["paths"]
    assert "withheld_own_delta" not in out
    assert out["withheld_own_delta_receipt"] == {"receipt": "unavailable", "reason": "not staged in the halt commit"}


def test_a_failed_artifact_write_states_receipt_unavailable_with_the_write_error(repo, monkeypatch) -> None:
    _halted_run(repo)
    real = atomic_replace.atomic_write_bytes

    def refuse(path, data, *a, **k):
        if str(path).endswith(halt_refire.WITHHELD_OWN_DELTA_FILE):
            raise OSError("disk full")
        return real(path, data, *a, **k)

    monkeypatch.setattr(atomic_replace, "atomic_write_bytes", refuse)

    out = _land(repo)

    assert "withheld_own_delta" not in out
    assert out["withheld_own_delta_receipt"]["receipt"] == "unavailable"
    assert "write error: disk full" in out["withheld_own_delta_receipt"]["reason"]
    assert REL not in out["paths"]


def test_a_failed_commit_publish_states_receipt_unavailable_with_the_publish_failure(repo, monkeypatch) -> None:
    _track_run_state(repo, monkeypatch)
    _halted_run(repo)
    monkeypatch.setattr(halted_record_commit, "_commit_v2_retrying_ref_cas", lambda *a, **k: {"error": "ref moved"})

    out = _land(repo)

    assert "withheld_own_delta" not in out
    assert out["withheld_own_delta_receipt"] == {
        "receipt": "unavailable", "reason": "publish failure: ref moved",
    }


def test_a_no_op_halt_whose_write_fails_states_receipt_unavailable(repo, monkeypatch) -> None:
    _halted_run(repo)
    _land(repo)
    (repo / REL).unlink()
    real = atomic_replace.atomic_write_bytes

    def refuse(path, data, *a, **k):
        if str(path).endswith(halt_refire.WITHHELD_OWN_DELTA_FILE):
            raise OSError("read-only")
        return real(path, data, *a, **k)

    monkeypatch.setattr(atomic_replace, "atomic_write_bytes", refuse)

    out = _land(repo)

    assert out["nothing_to_commit"] is True
    assert "withheld_own_delta" not in out
    assert "write error: read-only" in out["withheld_own_delta_receipt"]["reason"]


def test_the_receipt_reply_names_the_file_only_when_written_staged_and_published() -> None:
    reply = halted_record_commit.own_delta_receipt_reply
    assert reply("r", written=True, write_error=None, committed=True) == {"withheld_own_delta": "r"}
    assert reply("r", written=False, write_error=None, committed=False) == {}
    assert reply("r", written=True, write_error=None, committed=False)["withheld_own_delta_receipt"]["reason"] == (
        "not staged in the halt commit"
    )
    assert "withheld_own_delta" not in reply("r", written=True, write_error=None, committed=True, publish_error="x")
    assert "withheld_own_delta" not in reply("r", written=False, write_error="write error: e", committed=False)
