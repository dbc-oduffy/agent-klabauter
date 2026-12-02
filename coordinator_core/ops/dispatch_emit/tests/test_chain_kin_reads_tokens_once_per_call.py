"""`chain_kin` reads the held-token set at most once per call scope, and not at all with no candidates.

`co_tenant_owner.owner_of` calls it once per path of a landing; reading every token per path made a
few-hundred-path joint land overrun its 30s warm budget."""
from pathlib import Path

from coordinator_core.git.call_io_scope import call_io_scope
from coordinator_core.ops.dispatch_emit import run_lineage, run_token


def _counting(monkeypatch):
    reads = []
    monkeypatch.setattr(run_token, "held_records", lambda root: reads.append(root) or [])
    return reads


def test_no_candidates_reads_no_tokens(monkeypatch, tmp_path):
    reads = _counting(monkeypatch)
    assert run_lineage.chain_kin(tmp_path, "warp-x-20261202T000000-aaaaaa", []) == set()
    assert reads == []


def test_many_calls_in_one_scope_read_tokens_once(monkeypatch, tmp_path):
    reads = _counting(monkeypatch)
    with call_io_scope():
        for i in range(50):
            run_lineage.chain_kin(tmp_path, "warp-x-20261202T000000-aaaaaa", [f"warp-y-20261202T00000{i % 10}-bbbbbb"])
    assert len(reads) == 1


def test_a_caller_supplied_token_list_is_used_and_not_cached(monkeypatch, tmp_path):
    reads = _counting(monkeypatch)
    with call_io_scope():
        run_lineage.chain_kin(tmp_path, "warp-x-20261202T000000-aaaaaa", ["warp-y-20261202T000000-bbbbbb"], held_records=[])
        assert reads == []
        run_lineage.chain_kin(tmp_path, "warp-x-20261202T000000-aaaaaa", ["warp-y-20261202T000000-bbbbbb"])
    assert len(reads) == 1
