"""The round's commit repeats publish's trailers from the RoundManifest stamp,
and only when the manifest carries a `stamp_source_head`."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.git.git_state import parse_publish_trailers

from . import test_percolate_round as base

_mod = base._mod

SHA_A = "a" * 40
SHA_B = "b" * 40


@pytest.fixture(autouse=True)
def _no_origin_slot(monkeypatch):
    monkeypatch.setattr(_mod._publish_slot, "slot_remote", lambda repo_root: None)


def _drive(
    tmp_path, monkeypatch, *, stamp_source_head="", stamp_signature="", stamp_shipped_head="",
    source_sha="",
):
    def _stub(mp, spy):
        def _read(repo_root, not_before):
            return _mod._RoundManifest(
                round_id="round-xyz",
                added_or_updated=frozenset({"added-file.md"}),
                declared_payload=frozenset({"added-file.md"}),
                source_sha=source_sha,
                stamp_source_head=stamp_source_head,
                stamp_shipped_head=stamp_shipped_head,
                stamp_signature=stamp_signature,
            )

        mp.setattr(_mod, "_read_fresh_round_manifest", _read)

    monkeypatch.setattr(base, "_install_manifest_stub", _stub)
    calls = base._install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, out, spy, dest = base._run_round(tmp_path, monkeypatch, no_publish=True)
    assert rc == _mod._EXIT_OK
    assert len(calls) == 1
    args, _kwargs = calls[0]
    return args[2], spy


def test_stamped_manifest_appends_all_three_trailers(tmp_path, monkeypatch):
    message, _ = _drive(
        tmp_path, monkeypatch, stamp_source_head=SHA_A, stamp_signature=SHA_B
    )
    parsed = parse_publish_trailers(message)
    assert (parsed.round_id, parsed.source_head, parsed.signature) == (
        "round-xyz", SHA_A, SHA_B,
    )


def test_stamp_source_head_without_signature_omits_signature(tmp_path, monkeypatch):
    message, _ = _drive(tmp_path, monkeypatch, stamp_source_head=SHA_A)
    parsed = parse_publish_trailers(message)
    assert parsed.source_head == SHA_A
    assert parsed.signature is None


def test_withholding_round_commits_shipped_head_trailer_and_stamp_subject(tmp_path, monkeypatch):
    message, _ = _drive(
        tmp_path, monkeypatch, stamp_source_head=SHA_A, stamp_shipped_head=SHA_B,
        stamp_signature=SHA_B, source_sha="c" * 40,
    )
    parsed = parse_publish_trailers(message)
    assert (parsed.source_head, parsed.shipped_head) == (SHA_A, SHA_B)
    assert f"[source-head {SHA_A[:12]}]" in message.splitlines()[0]
    assert "c" * 12 not in message


def test_publisher_head_trailer_follows_the_stamped_round_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(_mod, "_publisher_head", lambda: SHA_B)
    message, _ = _drive(tmp_path, monkeypatch, stamp_source_head=SHA_A)
    assert parse_publish_trailers(message).publisher_head == SHA_B
    assert f"Publisher-Head: {SHA_B}" in message


def test_no_publisher_head_trailer_when_the_round_ran_from_no_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(_mod, "_publisher_head", lambda: "")
    message, _ = _drive(tmp_path, monkeypatch, stamp_source_head=SHA_A)
    assert parse_publish_trailers(message).publisher_head is None
    assert "Publisher-Head" not in message


def test_unstamped_manifest_subject_carries_no_pin_or_head_stamp(tmp_path, monkeypatch):
    message, _ = _drive(tmp_path, monkeypatch, source_sha="c" * 40)
    assert "[source-head" not in message.splitlines()[0]


def test_unstamped_manifest_adds_no_trailers(tmp_path, monkeypatch):
    message, _ = _drive(tmp_path, monkeypatch)
    assert "Percolate-" not in message


def test_round_spawns_no_run_all_checks(tmp_path, monkeypatch):
    _, spy = _drive(tmp_path, monkeypatch, stamp_source_head=SHA_A)
    assert not [c for c in spy.calls if "run-all-checks.py" in " ".join(map(str, c))]
