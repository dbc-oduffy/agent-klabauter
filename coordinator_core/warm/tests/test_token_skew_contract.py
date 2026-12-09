"""Token-skew contract: `ENGINE_TOKEN_SKEW`, `legacy_stamp_token`, `build_token_skew_response`, and the client go-cold row."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.warm import client, skew
from coordinator_core.warm.tests.test_client_fallback import (  # noqa: F401  (autouse fixtures)
    _MSG,
    _FakePipe,
    _short_warm_runtime_base,
    _warm_on,
)

HEAD = b"sha:head\n"
STAMP = b"sha:stamp\n"


def _root(tmp_path: Path, *, stamp: bytes = STAMP, head: bytes = HEAD) -> Path:
    core = tmp_path / "coordinator_core"
    core.mkdir()
    (core / "_engine_stamp").write_bytes(stamp)
    (core / "_engine_source_head").write_bytes(head)
    return tmp_path


def test_code_is_distinct_from_every_neighbouring_code() -> None:
    assert client.ENGINE_TOKEN_SKEW == -32011
    assert client.ENGINE_TOKEN_SKEW not in (client.ENGINE_SKEW, ipc.STRUCTURAL_PIN_ERROR)


def test_derivation_names_and_remedy() -> None:
    assert skew.TOKEN_DERIVATION_SOURCE_HEAD == "_engine_source_head"
    assert skew.TOKEN_DERIVATION_LEGACY_STAMP == "_engine_stamp"
    assert skew.TOKEN_SKEW_REMEDY == "re-run the door/forwarder install so the bridge and server come from one build"


def test_legacy_stamp_token_is_the_stamp_derivation_when_it_differs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(skew.HANDOVER_TOKEN_ENV, raising=False)
    root = _root(tmp_path)
    assert skew.legacy_stamp_token(root) == skew.stamp_token(STAMP)
    assert skew.legacy_stamp_token(root) != skew.compute_client_token(root)


def test_legacy_stamp_token_is_none_when_it_matches_the_live_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(skew.HANDOVER_TOKEN_ENV, raising=False)
    root = _root(tmp_path, stamp=HEAD, head=HEAD)
    assert skew.legacy_stamp_token(root) is None


def test_legacy_stamp_token_is_none_for_an_empty_or_missing_stamp(tmp_path: Path) -> None:
    root = _root(tmp_path, stamp=b"")
    assert skew.legacy_stamp_token(root) is None
    assert skew.legacy_stamp_token(tmp_path / "absent") is None


def test_build_token_skew_response_names_both_tokens_derivations_and_remedy() -> None:
    reply = skew.build_token_skew_response(
        7,
        client_token="aaaa",
        server_token="bbbb",
        client_derivation=skew.TOKEN_DERIVATION_LEGACY_STAMP,
        server_derivation=skew.TOKEN_DERIVATION_SOURCE_HEAD,
    )
    assert reply["jsonrpc"] == "2.0" and reply["id"] == 7
    error = reply["error"]
    assert error["code"] == client.ENGINE_TOKEN_SKEW
    assert error["message"].startswith("token-skew:")
    assert error["data"] == {
        "client_token": "aaaa",
        "server_token": "bbbb",
        "client_derivation": "_engine_stamp",
        "server_derivation": "_engine_source_head",
        "remedy": skew.TOKEN_SKEW_REMEDY,
    }


def test_client_goes_cold_on_a_token_skew_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    reply = skew.build_token_skew_response(
        1, client_token="a", server_token="b", client_derivation="_engine_stamp", server_derivation="_engine_source_head"
    )
    payload = json.dumps(reply).encode("utf-8") + b"\n"
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(read_result=payload))
    assert client.try_warm_dispatch(_MSG) is None


def test_client_still_serves_an_ordinary_error_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b'{"jsonrpc":"2.0","id":1,"error":{"code":-32603,"message":"boom"}}\n'
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(read_result=payload))
    assert client.try_warm_dispatch(_MSG)["error"]["code"] == -32603
