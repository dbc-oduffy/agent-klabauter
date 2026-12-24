"""Tests for coordinator_core.ops.state_commit_policy."""
from __future__ import annotations

import gzip

import pytest

from coordinator_core.ops import state_commit_policy as p


def test_constants():
    assert p.CROSS_BOX_RECORD_FILES == frozenset({
        "run.json", "manifest.json", "requirements.md", "pm-intent.md", "ask.md", "relayed-ask.md",
        "run-outcome.json", "halted.json", "kept.json", "returns.json",
    })
    assert p.PERMANENT_RUN_FILES == frozenset({"ask.md", "relayed-ask.md", "pm-intent.md", "requirements.md"})
    assert p.PERMANENT_RUN_FILES <= p.CROSS_BOX_RECORD_FILES
    assert p.CROSS_BOX_RECORD_FILES == frozenset(p.CROSS_BOX_RECORD_READERS)
    assert p.STATE_BLOB_MAX_BYTES == 262144
    assert p.STATE_RUN_RETENTION_SECONDS == 14 * 86400


@pytest.mark.parametrize(
    "rel",
    ["state/warp/r1/halted.json", "state/warp/r1/kept.json", "state\\warp\\r1\\halted.json"],
)
def test_cross_box_accepts(rel):
    assert p.is_cross_box_record(rel)


def test_manifest_and_returns_are_cross_box():
    assert p.is_cross_box_record("state/warp/r1/manifest.json")
    assert p.is_cross_box_record("state/warp/r1/returns.json")


def test_every_allowlisted_file_names_an_existing_reader():
    import importlib

    for name, reader in p.CROSS_BOX_RECORD_READERS.items():
        if ":" in reader:
            repo, path = reader.split(":", 1)
            assert repo.startswith("project-") and path, (name, reader)
            continue
        module, func = reader.rsplit(".", 1)
        if not module.startswith("coordinator_core."):
            module = f"coordinator_core.ops.dispatch_emit.{module}"
        assert callable(getattr(importlib.import_module(module), func)), (name, reader)


@pytest.mark.parametrize("name", sorted(p.PERMANENT_RUN_FILES))
def test_permanent_run_file(name):
    assert p.is_permanent_run_file(f"state/warp/r1/{name}")
    assert p.is_permanent_run_file(f"state\\warp\\r1\\{name}")
    assert not p.is_permanent_run_file(f"state/warp/r1/sub/{name}")
    assert not p.is_permanent_run_file(f"state/other/r1/{name}")


def test_kept_but_not_permanent():
    assert not p.is_permanent_run_file("state/warp/r1/run.json")


@pytest.mark.parametrize(
    "rel",
    [
        "state/warp/r1/landed.json",
        "state/warp/r1/withheld-own-delta.json",
        "state/warp/r1/halted.json.pre-ruling",
        "state/warp/r1/run-stage.json",
        "state/warp/r1/sub/halted.json",
        "state/warp/halted.json",
        "state/other/r1/halted.json",
        "halted.json",
    ],
)
def test_cross_box_refuses(rel):
    assert not p.is_cross_box_record(rel)


def test_blob_binary_and_oversize_and_clean():
    blobs = {
        "state/a.bin": b"ab\x00cd",
        "state/big.txt": b"x" * (p.STATE_BLOB_MAX_BYTES + 1),
        "state/ok.txt": b"x" * p.STATE_BLOB_MAX_BYTES,
        "state/late-nul.txt": b"x" * 8000 + b"\x00",
        "src/bin.dat": b"\x00",
    }
    got = p.state_blob_violations(list(blobs) + ["state/missing"], lambda q: blobs.get(q))
    assert got == [
        "state/a.bin: binary",
        f"state/big.txt: {p.STATE_BLOB_MAX_BYTES + 1} bytes > STATE_BLOB_MAX_BYTES",
    ]


def test_oversize_blob_no_larger_than_head_is_grandfathered():
    size = p.STATE_BLOB_MAX_BYTES + 100
    blobs = {"state/a.txt": b"x" * size, "state/b.txt": b"x" * (size - 5)}
    kept: list[str] = []
    got = p.state_blob_violations(list(blobs), lambda q: blobs[q], head_size=lambda q: size, grandfathered=kept)
    assert got == []
    assert kept == ["state/a.txt", "state/b.txt"]


def test_oversize_blob_grown_past_head_is_refused():
    size = p.STATE_BLOB_MAX_BYTES + 100
    kept: list[str] = []
    got = p.state_blob_violations(
        ["state/a.txt"], lambda q: b"x" * (size + 1), head_size=lambda q: size, grandfathered=kept
    )
    assert got == [f"state/a.txt: {size + 1} bytes > STATE_BLOB_MAX_BYTES"]
    assert kept == []


def test_new_oversize_blob_is_refused_when_untracked():
    size = p.STATE_BLOB_MAX_BYTES + 1
    got = p.state_blob_violations(["state/a.txt"], lambda q: b"x" * size, head_size=lambda q: None)
    assert got == [f"state/a.txt: {size} bytes > STATE_BLOB_MAX_BYTES"]


def test_binary_is_refused_even_when_tracked_at_head():
    kept: list[str] = []
    got = p.state_blob_violations(
        ["state/a.bin"], lambda q: b"\x00" * (p.STATE_BLOB_MAX_BYTES + 1),
        head_size=lambda q: p.STATE_BLOB_MAX_BYTES + 1, grandfathered=kept,
    )
    assert got == ["state/a.bin: binary"]
    assert kept == []


def test_blob_paths_normalised_and_deduped():
    got = p.state_blob_violations(["state\\x.bin", "state/x.bin"], lambda q: b"\x00")
    assert got == ["state/x.bin: binary"]


def test_genuine_gzip_is_admitted_in_run_evidence_only():
    gz = gzip.compress(b"evidence\n" * 100)
    big = b"\x1f\x8b" + b"\x00" * p.STATE_BLOB_MAX_BYTES
    blobs = {
        "state/run-evidence/t/a.gz": gz,
        "state\\run-evidence\\t\\b.gz": gz,
        "state/audits/a.gz": gz,
        "state/run-evidence/../audits/a.gz": gz,
        "state/run-evidence/t/a.bin": gz,
        "state/run-evidence/t/fake.gz": b"ab\x00cd",
        "state/run-evidence/t/big.gz": big,
    }
    by_posix = {k.replace("\\", "/"): v for k, v in blobs.items()}
    assert p.state_blob_violations(list(blobs), by_posix.__getitem__) == [
        "state/audits/a.gz: binary",
        "state/run-evidence/../audits/a.gz: binary",
        "state/run-evidence/t/a.bin: binary",
        "state/run-evidence/t/fake.gz: binary",
        "state/run-evidence/t/big.gz: binary",
    ]


def test_remedy_separates_evidence_from_throwaway():
    for needle in ("state/run-evidence/<topic>/", "split", "gzip", "throwaway", "paths.scratch_root", "paths.build_root"):
        assert needle in p.STATE_BLOB_REMEDY


def test_oversize_returns_json_is_refused_though_a_cross_box_record():
    rel = "state/warp/run-1/returns.json"
    assert p.is_cross_box_record(rel)
    size = p.STATE_BLOB_MAX_BYTES + 1
    got = p.state_blob_violations([rel], lambda q: b"x" * size, head_size=lambda q: None)
    assert got == [f"{rel}: {size} bytes > STATE_BLOB_MAX_BYTES"]


def test_reference_text_has_its_own_limit_and_stays_text_only():
    blobs = {
        "state/reference/docs/page.md": b"x" * p.STATE_REFERENCE_BLOB_MAX_BYTES,
        "state/reference/docs/huge.md": b"x" * (p.STATE_REFERENCE_BLOB_MAX_BYTES + 1),
        "state/reference/docs/pic.png": b"\x89P\x00",
        "state/reference/../warp/r/big.txt": b"x" * (p.STATE_BLOB_MAX_BYTES + 1),
        "state/referenced.md": b"x" * (p.STATE_BLOB_MAX_BYTES + 1),
    }
    assert p.state_blob_violations(list(blobs), lambda q: blobs[q]) == [
        f"state/reference/docs/huge.md: {p.STATE_REFERENCE_BLOB_MAX_BYTES + 1} bytes > STATE_REFERENCE_BLOB_MAX_BYTES",
        "state/reference/docs/pic.png: binary",
        f"state/reference/../warp/r/big.txt: {p.STATE_BLOB_MAX_BYTES + 1} bytes > STATE_BLOB_MAX_BYTES",
        f"state/referenced.md: {p.STATE_BLOB_MAX_BYTES + 1} bytes > STATE_BLOB_MAX_BYTES",
    ]
