"""`write_provenance` (both builders) must record `image_sha256` -- the
sha256 of the binary it sits beside -- not just its inputs.

Spec backlink: state/bug-backlog/2026-08-30-installed-door-provenance-sidecar-describes-a-binary-that-is-not-there.yaml

Neither test shells out to a compiler: a fake output file stands in for a
real build, since `write_provenance` only ever reads bytes off disk, never
invokes the compiler itself.
"""

from __future__ import annotations

import hashlib
import json
import os

import pytest

from coordinator_core.warm.door import build as door_build
from coordinator_core.warm.door import build_posix as door_build_posix
from pathlib import Path


@pytest.fixture(autouse=True)
def clean_builder_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

    for key in SESSION_ENV_PRECEDENCE:
        monkeypatch.delenv(key, raising=False)


def test_codex_builder_and_warm_caller_provenance(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm.entry_seam import per_request_state

    builder = '00000000-0000-4000-8000-0000000000b1'
    monkeypatch.setenv('CODEX_THREAD_ID', builder)
    assert door_build.build_attribution()['builder'] == builder
    sid = '00000000-0000-4000-8000-000000000001'
    with per_request_state(warm_served=True, isolated=False, env={'COORDINATOR_SESSION_ID': sid}):
        assert door_build.build_attribution()['builder'] == sid
    with per_request_state(warm_served=True, isolated=False, env={}):
        assert door_build.build_attribution()['builder'] is None


def test_write_provenance_records_image_sha256_matching_the_output_exe(tmp_path: Path) -> None:
    output_exe = tmp_path / "door.exe"
    output_exe.write_bytes(b"stand-in compiled binary bytes")

    # write_provenance reads door.c/door_core.c/.h off the real module
    # location (_SOURCE / _CORE_SOURCE / _CORE_HEADER) -- those are real,
    # checked-in files, so no stand-in source is needed.
    provenance_path = door_build.write_provenance(
        output_exe, "clang", "clang", tmp_path
    )

    record = json.loads(provenance_path.read_text(encoding="utf-8"))
    assert record["image_sha256"] == hashlib.sha256(output_exe.read_bytes()).hexdigest()
    # Existing fields stay load-bearing -- unchanged by this addition.
    assert record["door_c_sha256"] == door_build.source_sha256(door_build._SOURCE)


def test_write_provenance_posix_records_image_sha256_matching_the_output(tmp_path: Path) -> None:
    output = tmp_path / "door"
    output.write_bytes(b"stand-in posix compiled binary bytes")

    provenance_path = door_build_posix.write_provenance(output, "clang", tmp_path)

    record = json.loads(provenance_path.read_text(encoding="utf-8"))
    assert record["image_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()



def test_provenance_names_the_builder_session_and_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-123")
    output_exe = tmp_path / "door.exe"
    output_exe.write_bytes(b"x")
    record = json.loads(
        door_build.write_provenance(output_exe, "clang", "clang", tmp_path).read_text(encoding="utf-8")
    )
    assert record["builder"] == "sess-123"
    assert isinstance(record["command"], list) and record["command"]

    output = tmp_path / "door"
    output.write_bytes(b"y")
    posix = json.loads(door_build_posix.write_provenance(output, "clang", tmp_path).read_text(encoding="utf-8"))
    assert posix["builder"] == "sess-123"


def test_provenance_records_an_unattributed_build_as_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    output_exe = tmp_path / "door.exe"
    output_exe.write_bytes(b"x")
    record = json.loads(
        door_build.write_provenance(output_exe, "clang", "clang", tmp_path).read_text(encoding="utf-8")
    )
    assert record["builder"] is None

def test_source_sha256_is_line_ending_blind(tmp_path: Path) -> None:
    lf = tmp_path / "lf.c"
    crlf = tmp_path / "crlf.c"
    lf.write_bytes(b"int a;\nint b;\n")
    crlf.write_bytes(b"int a;\r\nint b;\r\n")
    assert door_build.source_sha256(lf) == door_build.source_sha256(crlf)
    assert door_build.source_sha256(lf) == hashlib.sha256(b"int a;\nint b;\n").hexdigest()


def test_verifier_accepts_crlf_copy_of_recorded_source(tmp_path: Path) -> None:
    from coordinator_core.install import door_install

    src = tmp_path / "door.c"
    src.write_bytes(door_build._SOURCE.read_bytes().replace(b"\r", b"").replace(b"\n", b"\r\n"))
    recorded = door_build.source_sha256(door_build._SOURCE)
    assert door_install._source_matches_recorded(src, recorded)


@pytest.mark.skipif(os.name != "nt", reason="the owner-SID record is a Windows pipe-name input")
def test_write_sidecar_records_the_owner_sid_beside_the_exe(tmp_path: Path) -> None:
    from coordinator_core.warm import election

    door_build.write_sidecar(tmp_path / "door.exe", tmp_path)

    record = tmp_path / election.OWNER_SID_RECORD_NAME
    assert door_build.OWNER_SID_SIDECAR_FILENAME == election.OWNER_SID_RECORD_NAME
    assert record.read_text(encoding="utf-8").strip() == election.current_user_sid()


@pytest.mark.skipif(os.name != "nt", reason="the owner-SID record is a Windows pipe-name input")
def test_write_sidecar_refuses_another_accounts_owner_record_and_writes_nothing(tmp_path: Path) -> None:
    from coordinator_core.warm import election
    from coordinator_core.warm.door.sidecar_guard import DoorSidecarRefused

    record = tmp_path / election.OWNER_SID_RECORD_NAME
    record.write_text("S-1-5-21-9-9-9-1001\n", encoding="utf-8")

    with pytest.raises(DoorSidecarRefused, match="S-1-5-21-9-9-9-1001") as refused:
        door_build.write_sidecar(tmp_path / "door.exe", tmp_path)

    assert str(record) in str(refused.value) and "--replace-owner" in str(refused.value)
    assert record.read_text(encoding="utf-8") == "S-1-5-21-9-9-9-1001\n"
    assert [p.name for p in tmp_path.iterdir()] == [record.name]


@pytest.mark.skipif(os.name != "nt", reason="the owner-SID record is a Windows pipe-name input")
@pytest.mark.parametrize(
    "stale, replace", [("S-1-5-21-9-9-9-1001\n", True), ("not-a-sid\n", False)], ids=["told-to", "malformed"]
)
def test_write_sidecar_replaces_an_owner_record_and_leaves_no_temp(tmp_path: Path, stale: str, replace: bool) -> None:
    from coordinator_core.warm import election

    record = tmp_path / election.OWNER_SID_RECORD_NAME
    record.write_text(stale, encoding="utf-8")

    door_build.write_sidecar(tmp_path / "door.exe", tmp_path, replace_owner=replace)

    assert record.read_text(encoding="utf-8").strip() == election.current_user_sid()
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX names its socket without a SID")
def test_write_sidecar_writes_no_owner_sid_record_on_posix(tmp_path: Path) -> None:
    door_build.write_sidecar(tmp_path / "door.exe", tmp_path)

    assert not (tmp_path / door_build.OWNER_SID_SIDECAR_FILENAME).exists()


def test_owner_sid_record_is_gitignored() -> None:
    gitignore = (door_build._SOURCE.parents[3] / ".gitignore").read_text(encoding="utf-8")
    assert f"coordinator_core/warm/door/{door_build.OWNER_SID_SIDECAR_FILENAME}" in gitignore.splitlines()


def test_no_door_c_or_h_source_names_the_authoring_engine() -> None:
    door_dir = door_build._SOURCE.parent
    offenders = [
        p.name
        for p in [*door_dir.glob("*.c"), *door_dir.glob("*.h")]
        if b"agent-klabauter" in p.read_bytes().lower()
    ]
    assert offenders == []
