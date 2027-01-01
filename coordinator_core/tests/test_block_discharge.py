from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import block_discharge as bd
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags


class TestFireThenDischargeIsClean:
    def test_fire_then_matching_discharge_both_present(self, tmp_path):
        repo_root = str(tmp_path)
        nonce = bd.record_fire(repo_root, "sess-1", "guard-x", "reason")
        assert nonce is not None

        ok = bd.record_discharge(repo_root, "sess-1", nonce, "did the thing")
        assert ok is True

        records, skipped = bd.read_ledger(repo_root, session_id="sess-1")
        assert skipped == 0
        kinds = [(r.get("kind"), r.get("nonce")) for r in records]
        assert ("fire", nonce) in kinds
        assert ("discharge", nonce) in kinds


class TestFireRecordsResolvedLevel:
    def test_fire_carries_the_level_machine_profile_resolves(self, tmp_path, monkeypatch):
        seen = []
        monkeypatch.setattr(
            "coordinator_core.machine_profile.resolved_level", lambda g, **k: seen.append(g) or "warn"
        )
        bd.record_fire(str(tmp_path), "sess-1", "guard-x", "reason")
        records, _ = bd.read_ledger(str(tmp_path), session_id="sess-1")
        fire = [r for r in records if r.get("kind") == "fire"][0]
        assert fire["level"] == "warn" and seen == ["guard-x"]

    def test_fire_level_is_unknown_when_resolution_raises(self, tmp_path, monkeypatch):
        def boom(g, **k):
            raise RuntimeError("no profile")

        monkeypatch.setattr("coordinator_core.machine_profile.resolved_level", boom)
        bd.record_fire(str(tmp_path), "sess-1", "guard-x", "reason")
        records, _ = bd.read_ledger(str(tmp_path), session_id="sess-1")
        assert records[0]["level"] == "unknown"

    def test_fire_carries_floor_for_a_floor_guard(self, tmp_path):
        bd.record_fire(str(tmp_path), "sess-1", "destructive-rm", "reason")
        records, _ = bd.read_ledger(str(tmp_path), session_id="sess-1")
        assert records[0]["level"] == "floor"


class TestFireAloneDoesNotDischarge:

    def test_fire_only_ledger_has_no_discharge_record(self, tmp_path):
        repo_root = str(tmp_path)
        nonce = bd.record_fire(repo_root, "sess-1", "guard-x", "reason")
        assert nonce is not None

        records, _skipped = bd.read_ledger(repo_root, session_id="sess-1")
        discharge_nonces = {r["nonce"] for r in records if r.get("kind") == "discharge"}
        assert nonce not in discharge_nonces


class TestDischargeMustCarryFiresNonce:

    def test_record_discharge_rejects_unmatched_nonce(self, tmp_path):
        repo_root = str(tmp_path)
        real_nonce = bd.record_fire(repo_root, "sess-1", "guard-x", "reason")
        assert real_nonce is not None

        ok = bd.record_discharge(repo_root, "sess-1", "invented-nonce", "did the thing")
        assert ok is False

        records, _skipped = bd.read_ledger(repo_root, session_id="sess-1")
        discharge_nonces = {r["nonce"] for r in records if r.get("kind") == "discharge"}
        assert real_nonce not in discharge_nonces

    def test_record_discharge_rejects_nonce_from_a_different_fire(self, tmp_path):
        repo_root = str(tmp_path)
        nonce_one = bd.record_fire(repo_root, "sess-1", "guard-x", "reason-one")
        nonce_two = bd.record_fire(repo_root, "sess-1", "guard-y", "reason-two")
        assert nonce_one is not None and nonce_two is not None and nonce_one != nonce_two

        ok = bd.record_discharge(repo_root, "sess-1", nonce_two, "did the thing")
        assert ok is True

        records, _skipped = bd.read_ledger(repo_root, session_id="sess-1")
        discharge_nonces = {r["nonce"] for r in records if r.get("kind") == "discharge"}
        assert nonce_one not in discharge_nonces
        assert nonce_two in discharge_nonces


class TestWriteFailureDoesNotCrash:

    def test_record_fire_returns_none_and_does_not_raise(self, tmp_path):
        repo_root = str(tmp_path)
        session_id = "sess-unwritable"
        ledger_path = Path(bd.ledger_dir()) / f"{session_id}.jsonl"
        ledger_path.mkdir(parents=True)

        nonce = bd.record_fire(repo_root, session_id, "guard-x", "reason")

        assert nonce is None

    def test_read_ledger_over_colliding_directory_does_not_crash(self, tmp_path):
        repo_root = str(tmp_path)
        session_id = "sess-unwritable-2"
        ledger_path = Path(bd.ledger_dir()) / f"{session_id}.jsonl"
        ledger_path.mkdir(parents=True)

        nonce = bd.record_fire(repo_root, session_id, "guard-x", "reason")
        assert nonce is None

        records, skipped = bd.read_ledger(repo_root, session_id=session_id)
        assert records == []
        assert skipped == 0


class TestOrderingIsByNonceNotFileOrder:
    def test_discharge_before_fire_in_file_still_joins(self, tmp_path):
        repo_root = str(tmp_path)
        nonce = bd.record_fire(repo_root, "sess-1", "guard-x", "reason")
        assert nonce is not None
        ok = bd.record_discharge(repo_root, "sess-1", nonce, "did the thing")
        assert ok is True

        records, _skipped = bd.read_ledger(repo_root, session_id="sess-1")
        kinds_in_order = [r["kind"] for r in records]
        assert kinds_in_order == ["fire", "discharge"]


class TestTruncatedFinalLineIsSkippedNotFatal:
    def test_read_ledger_yields_wellformed_records_plus_skip_count(self, tmp_path):
        repo_root = str(tmp_path)
        session_id = "sess-truncated"
        ledger_path = Path(bd.ledger_dir()) / f"{session_id}.jsonl"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        nonce = bd.record_fire(repo_root, session_id, "guard-x", "reason")
        assert nonce is not None
        assert bd.record_discharge(repo_root, session_id, nonce, "did the thing")
        with open(ledger_path, "a", encoding="utf-8") as handle:
            handle.write('{"kind": "fire", "nonce": "trunc')

        records, skipped = bd.read_ledger(repo_root, session_id=session_id)

        assert skipped >= 1
        kinds = [(r.get("kind"), r.get("nonce")) for r in records]
        assert ("fire", nonce) in kinds
        assert ("discharge", nonce) in kinds


class TestReadLedgerAggregatesAcrossSessions:
    def test_session_id_none_reads_every_session(self, tmp_path):
        repo_root = str(tmp_path)
        nonce_a = bd.record_fire(repo_root, "sess-a", "guard-x", "reason-a")
        nonce_b = bd.record_fire(repo_root, "sess-b", "guard-y", "reason-b")
        assert nonce_a is not None and nonce_b is not None

        records, skipped = bd.read_ledger(repo_root, session_id=None)

        assert skipped == 0
        nonces = {r["nonce"] for r in records if r.get("kind") == "fire"}
        assert nonces == {nonce_a, nonce_b}

    def test_missing_directory_is_clean_not_an_error(self, tmp_path):
        repo_root = str(tmp_path)
        records, skipped = bd.read_ledger(repo_root, session_id=None)
        assert records == []
        assert skipped == 0


class TestWriterNeverStages:
    @pytest.mark.spawns_process
    @pytest.mark.cadence
    def test_fire_and_discharge_leave_the_index_untouched_and_ledger_untracked(self, tmp_path):
        import subprocess

        def git(*args):
            return git_setup.run(
                ["git", *args], cwd=str(tmp_path), capture_output=True, text=True, check=True, **no_console_creationflags()
            ).stdout

        git("init", "-q", "-b", "work/p")
        git("config", "user.email", "t@local")
        git("config", "user.name", "t")
        git("config", "commit.gpgsign", "false")
        (tmp_path / "seed.txt").write_text("x\n", encoding="utf-8", newline="\n")
        git("add", "seed.txt")
        git("commit", "-q", "-m", "seed")
        index_before = (tmp_path / ".git" / "index").read_bytes()

        nonce = bd.record_fire(str(tmp_path), "sess-idx", "guard-x", "reason")
        assert nonce is not None
        assert bd.record_discharge(str(tmp_path), "sess-idx", nonce, "did the thing")

        assert (tmp_path / ".git" / "index").read_bytes() == index_before
        assert git("diff", "--cached", "--name-only").strip() == ""
        assert git("status", "--porcelain").strip() == ""
        assert not (tmp_path / "state").exists()
        assert (Path(bd.ledger_dir()) / "sess-idx.jsonl").is_file()


class TestStoreIsMachineLocal:
    def test_ledger_dir_is_under_machine_local_and_fire_carries_repo(self, tmp_path):
        from coordinator_core import _settings_home

        expected = Path(_settings_home.machine_local_dir()) / "block-discharge"
        assert Path(bd.ledger_dir()) == expected

        repo_root = str(tmp_path / "some-repo")
        nonce = bd.record_fire(repo_root, "sess-repo", "guard-x", "reason")
        assert nonce is not None
        assert (expected / "sess-repo.jsonl").is_file()
        assert not (tmp_path / "some-repo").exists()

        records, _ = bd.read_ledger("anywhere-else", session_id="sess-repo")
        fires = [r for r in records if r.get("kind") == "fire"]
        assert fires and fires[0]["repo"] == repo_root


class TestLedgerWriteIsLfOnly:
    """coordinator-python-writers-emit-crlf-on-windows: plain os.open(..., O_APPEND)
    on Windows text-translates '\\n' to '\\r\\n' even for already-encoded bytes.
    The ledger must stay LF-only on every platform, since a git checkout with
    core.autocrlf=true only normalizes what git itself writes -- not bytes this
    module appends into an existing working-tree file."""

    def test_fire_and_discharge_records_are_lf_only(self, tmp_path):
        repo_root = str(tmp_path)
        nonce = bd.record_fire(repo_root, "sess-crlf", "guard-x", "reason")
        assert nonce is not None
        assert bd.record_discharge(repo_root, "sess-crlf", nonce, "did the thing")

        ledger_path = Path(bd.ledger_dir()) / "sess-crlf.jsonl"
        raw = ledger_path.read_bytes()
        assert b"\r\n" not in raw
