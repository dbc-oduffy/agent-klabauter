"""The client token, stall-dump header and boot provenance derive from `_engine_source_head`, never
from the `_engine_stamp`; the make-before-break handover pins and flips the same record."""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

from coordinator_core import engine_version
from coordinator_core.percolate import round as _round
from coordinator_core.warm import breadcrumb, client, front_door, handover, pair_stop, server, skew, supervisor

HEAD_X = b"sha:" + b"x" * 40 + b"\n"
HEAD_Y = b"sha:" + b"y" * 40 + b"\n"
STALE_STAMP = b"sha:" + b"0" * 7 + b"\n"
NEW_STAMP = b"sha:" + b"1" * 7 + b"\n"


def _root(tmp_path: Path, *, stamp: bytes | None, head: bytes | None) -> Path:
    core = tmp_path / "coordinator_core"
    core.mkdir(parents=True, exist_ok=True)
    if stamp is not None:
        (core / skew.ENGINE_STAMP_FILENAME).write_bytes(stamp)
    if head is not None:
        (core / skew.ENGINE_SOURCE_HEAD_FILENAME).write_bytes(head)
    return tmp_path


def test_token_derives_from_source_head_and_ignores_a_stale_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(skew.HANDOVER_TOKEN_ENV, raising=False)
    root = _root(tmp_path, stamp=STALE_STAMP, head=HEAD_X)
    assert skew.compute_client_token(root) == skew.stamp_token(HEAD_X)

    skew.replace_engine_stamp_bytes(root, NEW_STAMP)
    assert skew.compute_client_token(root) == skew.stamp_token(HEAD_X)

    skew.replace_engine_source_head_bytes(root, HEAD_Y)
    assert skew.compute_client_token(root) == skew.stamp_token(HEAD_Y)


def test_a_root_with_no_stamp_is_no_engine_even_with_a_source_head(tmp_path: Path) -> None:
    root = _root(tmp_path, stamp=None, head=HEAD_X)
    with pytest.raises(skew.UnstampedEngineRootError):
        skew.compute_client_token(root)


def test_a_root_with_no_source_head_is_no_engine(tmp_path: Path) -> None:
    root = _root(tmp_path, stamp=STALE_STAMP, head=None)
    with pytest.raises(skew.UnstampedEngineRootError):
        skew.compute_client_token(root)


def test_stall_dump_header_reads_the_source_head_not_the_stale_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _root(tmp_path, stamp=STALE_STAMP, head=HEAD_X)
    monkeypatch.setattr(server, "_engine_clone_root", lambda: root)
    assert server._read_engine_stamp_lines() == f"engine-stamp: sha:{'x' * 40}\nsource-sha: {'x' * 40}\n"


def test_stall_dump_header_says_unstamped_without_a_stamp_and_unknown_without_a_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = _root(tmp_path / "a", stamp=None, head=HEAD_X)
    monkeypatch.setattr(server, "_engine_clone_root", lambda: bare)
    assert server._read_engine_stamp_lines() == f"engine-stamp: unstamped\nsource-sha: {'x' * 40}\n"
    headless = _root(tmp_path / "b", stamp=STALE_STAMP, head=None)
    monkeypatch.setattr(server, "_engine_clone_root", lambda: headless)
    assert server._read_engine_stamp_lines() == "engine-stamp: unstamped\nsource-sha: unknown\n"


def test_boot_provenance_is_the_source_head_resolution_not_the_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _root(tmp_path, stamp=STALE_STAMP, head=HEAD_X)
    monkeypatch.setattr(
        engine_version, "resolve_engine_source_head", lambda *a, **k: engine_version.SourceHead("s" * 40, "mirror-stamp", "e" * 40)
    )
    state = server._BootVersionState(root)
    assert state.server_sha == "e" * 40


def test_the_hold_pins_the_source_head_mid_copy_and_records_the_copys_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(skew.HANDOVER_TOKEN_ENV, raising=False)
    root = _root(tmp_path, stamp=STALE_STAMP, head=HEAD_X)
    old_token = skew.compute_client_token(root)
    with _round.hold_stamp_through_copy(root, STALE_STAMP) as hold:
        skew.replace_engine_stamp_bytes(root, NEW_STAMP)
        skew.replace_engine_source_head_bytes(root, HEAD_Y)
        hold.stop()
        assert skew.compute_client_token(root) == old_token
    assert hold.new_source_head == HEAD_Y
    assert hold.new_stamp == NEW_STAMP
    assert skew.read_engine_source_head_bytes(root) == HEAD_X


def _stub_handover(monkeypatch: pytest.MonkeyPatch, root: Path, *, answers: bool) -> dict:
    seen: dict = {"spawn_env": None, "token_at_answer": None}
    (root / client.SERVER_ENTRY_SCRIPT).parent.mkdir(parents=True, exist_ok=True)
    (root / client.SERVER_ENTRY_SCRIPT).write_text("", encoding="utf-8")
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda r: {})
    monkeypatch.setattr(breadcrumb, "holder_successor_spawn", lambda: contextlib.nullcontext())
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda r=None: root / "svc")

    def _spawn(path, script, env_extra=None):
        seen["spawn_env"] = dict(env_extra or {})

    def _wait(r, token, superseded_pid, max_secs):
        seen["token_at_answer"] = skew.compute_client_token(root)
        seen["wait_token"] = token
        return {"pid": 4242} if answers else None

    monkeypatch.setattr(client, "spawn_detached", _spawn)
    monkeypatch.setattr(breadcrumb, "wait_for_successor_answer", _wait)
    monkeypatch.setattr(pair_stop, "find_pair_processes", lambda r: [])
    monkeypatch.setattr(pair_stop, "reap_pairs_outside", lambda r, keep: [])
    monkeypatch.setattr(
        pair_stop, "stop_warm_pair", lambda *a, **k: type("R", (), {"ok": lambda s: True, "render_survivors": lambda s: ""})()
    )
    monkeypatch.setattr(supervisor, "ensure_listener", lambda r: None)
    monkeypatch.setattr(front_door, "ensure_front_door", lambda r: object())
    monkeypatch.setattr(handover, "_drain_fail_open_friction", lambda r: None)
    return seen


def test_the_successor_spawns_on_the_new_source_head_token_and_the_flip_lands_after_it_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(skew.HANDOVER_TOKEN_ENV, raising=False)
    root = _root(tmp_path, stamp=STALE_STAMP, head=HEAD_X)
    old_token = skew.compute_client_token(root)
    seen = _stub_handover(monkeypatch, root, answers=True)

    with _round.hold_stamp_through_copy(root, STALE_STAMP) as hold:
        skew.replace_engine_stamp_bytes(root, NEW_STAMP)
        skew.replace_engine_source_head_bytes(root, HEAD_Y)
    assert skew.compute_client_token(root) == old_token

    ok = handover.start_successor_pair_in_hold(
        root,
        old_stamp=STALE_STAMP,
        new_stamp=hold.new_stamp,
        old_source_head=hold.old_source_head,
        new_source_head=hold.new_source_head,
    )

    assert ok is True
    new_token = skew.stamp_token(HEAD_Y)
    assert seen["wait_token"] == new_token
    assert seen["spawn_env"][skew.HANDOVER_TOKEN_ENV] == f"{new_token}:{old_token}"
    assert seen["token_at_answer"] == old_token
    assert skew.compute_client_token(root) == new_token
    assert skew.read_engine_stamp_bytes(root) == NEW_STAMP


def test_a_successor_that_does_not_answer_leaves_the_old_records_on_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(skew.HANDOVER_TOKEN_ENV, raising=False)
    root = _root(tmp_path, stamp=STALE_STAMP, head=HEAD_X)
    _stub_handover(monkeypatch, root, answers=False)

    ok = handover.start_successor_pair_in_hold(
        root, old_stamp=STALE_STAMP, new_stamp=NEW_STAMP, old_source_head=HEAD_X, new_source_head=HEAD_Y
    )

    assert ok is False
    assert skew.read_engine_source_head_bytes(root) == HEAD_X
    assert skew.read_engine_stamp_bytes(root) == STALE_STAMP
