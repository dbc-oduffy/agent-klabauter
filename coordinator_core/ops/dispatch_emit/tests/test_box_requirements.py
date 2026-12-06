"""box_requirements.parse/check: unmet keys withhold, met keys pass, an unverifiable registry allows with an advisory."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import box_requirements as br


def _row(**decl):
    return {"id": "X", "box_requires": decl}


def test_parse_absent_and_empty():
    assert br.parse({"id": "X"}) is None
    assert br.parse({"box_requires": {}}) is None
    assert br.parse({"box_requires": "nope"}) is None


def test_parse_shape():
    req = br.parse(_row(settings_keys=["a.b", "c.*"], serve_token="s.tok"))
    assert req == br.BoxRequires(("a.b", "c.*"), "s.tok")


def test_plain_key_unmet_withholds_and_names_key():
    res = br.check(_row(settings_keys=["a.b"]), flat={})
    assert res.advisory is None
    reason, detail = res.withhold
    assert reason == "box-env-unmet"
    assert detail.startswith("EM STEP")
    assert "a.b" in detail and "machine-local set" in detail


def test_plain_key_empty_value_is_unmet():
    assert br.check(_row(settings_keys=["a.b"]), flat={"a.b": ""}).withhold is not None


def test_plain_key_met_dispatches():
    assert br.check(_row(settings_keys=["a.b"]), flat={"a.b": "v"}) == br.BoxCheck(None, None)


def test_glob_unmet_and_met():
    assert br.check(_row(settings_keys=["m.bank.*"]), flat={"m.other": "v", "m.bank.": "x"}).withhold is None
    unmet = br.check(_row(settings_keys=["m.bank.*"]), flat={"m.banker": "v", "m.bank.x": ""})
    assert unmet.withhold is not None and "m.bank.*" in unmet.withhold[1]
    assert br.check(_row(settings_keys=["m.bank.*"]), flat={"m.bank.x": "v"}).withhold is None


def test_serve_token_unmet_and_met():
    assert br.check(_row(serve_token="serve.token"), flat={}).withhold is not None
    assert br.check(_row(serve_token="serve.token"), flat={"serve.token": "t"}).withhold is None


def test_detail_never_carries_a_value():
    res = br.check(_row(settings_keys=["a", "b"]), flat={"a": "SECRET-VALUE"})
    assert "SECRET-VALUE" not in res.withhold[1]
    assert "b" in res.withhold[1]


def test_no_declaration_never_reads_registry(monkeypatch):
    def boom():
        raise AssertionError("registry read")

    monkeypatch.setattr(br, "_read_strict", boom)
    assert br.check({"id": "X"}) == br.BoxCheck(None, None)


def test_registry_read_raising_allows_with_advisory(monkeypatch):
    def boom():
        raise OSError("disk")

    monkeypatch.setattr(br, "_read_strict", boom)
    res = br.check(_row(settings_keys=["a.b"]))
    assert res.withhold is None and "not verified" in res.advisory


def test_unreadable_registry_file_allows_with_advisory(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    (tmp_path / "registry.local.toml").write_bytes(b"\xff\xfe not = [toml")
    res = br.check(_row(settings_keys=["a.b"]))
    assert res.withhold is None and "unreadable" in res.advisory


def test_real_registry_files_met_and_unmet(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    (tmp_path / "registry.toml").write_text('"a.b" = "base"\n"c.d" = ""\n', encoding="utf-8")
    (tmp_path / "registry.local.toml").write_text('"c.d" = "local"\n[m.bank]\nx = "1"\n', encoding="utf-8")
    ok = br.check(_row(settings_keys=["a.b", "c.d", "m.bank.*"]))
    assert ok == br.BoxCheck(None, None)
    unmet = br.check(_row(settings_keys=["a.b", "never.set.*"]))
    assert unmet.withhold is not None and "never.set.*" in unmet.withhold[1]
    assert "a.b" not in unmet.withhold[1].split("lacks", 1)[1].split(";", 1)[0]
