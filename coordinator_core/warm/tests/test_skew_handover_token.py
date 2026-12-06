"""`skew.HANDOVER_TOKEN_ENV`: a handover successor serves its own generation while the live source-head
record is still the superseded one, and the override expires on any other record."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.warm import skew
import pytest

OLD = bytes([115, 104, 97, 58, 111, 108, 100, 10])  # b"sha:old\n"
NEW = bytes([115, 104, 97, 58, 110, 101, 119, 10])  # b"sha:new\n"
OTHER = bytes([115, 104, 97, 58, 111, 116, 104, 10])  # b"sha:oth\n"


def _root(tmp_path: Path, head: bytes) -> Path:
    core = tmp_path / "coordinator_core"
    core.mkdir()
    (core / "_engine_stamp").write_bytes(b"sha:stamp\n")
    (core / "_engine_source_head").write_bytes(head)
    return tmp_path


def test_override_serves_the_successor_token_only_while_the_superseded_record_is_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _root(tmp_path, OLD)
    monkeypatch.setenv(skew.HANDOVER_TOKEN_ENV, f"{skew.stamp_token(NEW)}:{skew.stamp_token(OLD)}")

    assert skew.compute_client_token(root) == skew.stamp_token(NEW)

    skew.replace_engine_source_head_bytes(root, NEW)
    assert skew.compute_client_token(root) == skew.stamp_token(NEW)

    skew.replace_engine_source_head_bytes(root, OTHER)
    assert skew.compute_client_token(root) == skew.stamp_token(OTHER)


def test_without_the_env_the_token_is_the_live_source_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _root(tmp_path, OLD)
    monkeypatch.delenv(skew.HANDOVER_TOKEN_ENV, raising=False)

    assert skew.compute_client_token(root) == skew.stamp_token(OLD)
