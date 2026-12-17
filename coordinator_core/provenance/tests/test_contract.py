"""Tests for the provenance contract: config loader, manifest parser, verdicts."""
import json

import pytest

from coordinator_core.provenance import contract as c


def _write_config(root, data):
    (root / ".coordinator").mkdir(exist_ok=True)
    (root / c.CONFIG_FILE).write_text(json.dumps(data), encoding="utf-8")


def _no_settings(key):
    return None


def test_absent_config_is_inert_with_could_not_run_note(tmp_path):
    cfg = c.load_config(tmp_path, _no_settings)
    assert cfg.inert
    assert "could-not-run" in cfg.note
    assert not cfg.is_artifact("a.npz")


def test_config_loads_and_adds_default_ephemeral_roots(tmp_path):
    _write_config(tmp_path, {"artifact_globs": ["data/*.npz"], "rosters": ["roster.json"]})
    cfg = c.load_config(tmp_path, lambda k: "C:/build" if k == "paths.build_root" else None)
    assert not cfg.inert
    assert cfg.is_artifact("data/a.npz") and not cfg.is_artifact("other/a.npz")
    assert cfg.is_ephemeral("scratch/x.bin")
    assert cfg.is_ephemeral("C:/build/out/y")
    assert not cfg.is_ephemeral("docs/research/a.md")
    assert not cfg.is_ephemeral("scratchy/x")


def test_unset_default_build_root_is_skipped(tmp_path):
    _write_config(tmp_path, {"artifact_globs": ["*.npz"]})
    cfg = c.load_config(tmp_path, _no_settings)
    assert cfg.ephemeral_roots == ("scratch/",)


def test_declared_settings_key_missing_is_typed_refusal_naming_key(tmp_path):
    _write_config(tmp_path, {"ephemeral_roots": ["settings:paths.nope"]})
    with pytest.raises(c.ContractError) as exc:
        c.load_config(tmp_path, _no_settings)
    assert exc.value.key == "paths.nope"
    assert exc.value.to_verdict().status is c.VerdictStatus.REFUSED


@pytest.mark.parametrize("bad", ["/abs", "C:/x", "a\\b", "../up"])
def test_unsafe_ephemeral_root_is_refused(tmp_path, bad):
    _write_config(tmp_path, {"ephemeral_roots": [bad]})
    with pytest.raises(c.ContractError):
        c.load_config(tmp_path, _no_settings)


def test_malformed_config_refused(tmp_path):
    (tmp_path / ".coordinator").mkdir()
    (tmp_path / c.CONFIG_FILE).write_text("[1]", encoding="utf-8")
    with pytest.raises(c.ContractError):
        c.load_config(tmp_path, _no_settings)


def _manifest(kind="repo"):
    return {
        "inputs": [{"kind": kind, "path": "a.bin", "digest": "d", "pin": "p"}],
        "rebuild": {"argv": ["python", "build.py"]},
        "consumes": [{"producer": "mica", "roster": "roster.json", "output": "o"}],
        "output_digest": "od",
    }


def test_manifest_parses_every_allowed_kind():
    for kind in c.InputKind:
        m = c.parse_manifest(_manifest(kind.value))
        assert m.inputs[0].kind is kind
    m = c.parse_manifest(_manifest())
    assert m.rebuild_argv == ("python", "build.py")
    assert m.consumes[0].producer == "mica"
    assert m.output_digest == "od"


@pytest.mark.parametrize("kind", ["scratch", "F:", "", None, "REPO"])
def test_kind_outside_closed_enum_is_input_source_not_allowed(kind):
    with pytest.raises(c.ContractError) as exc:
        c.parse_manifest(_manifest(kind))
    assert exc.value.code == c.INPUT_SOURCE_NOT_ALLOWED


def test_missing_kind_key_is_input_source_not_allowed():
    data = _manifest()
    del data["inputs"][0]["kind"]
    with pytest.raises(c.ContractError) as exc:
        c.parse_manifest(data)
    assert exc.value.code == c.INPUT_SOURCE_NOT_ALLOWED


def test_input_without_path_or_ref_refused():
    data = _manifest()
    data["inputs"][0]["path"] = ""
    with pytest.raises(c.ContractError):
        c.parse_manifest(data)


def test_load_manifest_absent_is_no_manifest(tmp_path):
    with pytest.raises(c.ContractError) as exc:
        c.load_manifest(tmp_path / "a.npz.provenance.json")
    assert exc.value.code == c.NO_MANIFEST


def test_load_manifest_round_trip(tmp_path):
    p = tmp_path / "a.npz.provenance.json"
    p.write_text(json.dumps(_manifest("weights")), encoding="utf-8")
    assert c.load_manifest(p).inputs[0].kind is c.InputKind.WEIGHTS


def test_verdict_shapes():
    assert c.Verdict.ok().render() == "ok"
    assert c.Verdict.inert("why").status is c.VerdictStatus.INERT
    v = c.Verdict.refused([c.Reason(c.EDGE_BROKEN, "a", "gone")])
    assert v.render() == "edge-broken: a (gone)"
    with pytest.raises(ValueError):
        c.Verdict.refused([])
    with pytest.raises(ValueError):
        c.Reason("made-up")


def test_reason_codes_are_the_pinned_set():
    assert c.REASON_CODES == {
        "input-source-not-allowed", "input-not-durable", "input-missing", "digest-mismatch",
        "floating-pin", "no-manifest", "no-receipt", "receipt-stale", "not-reproduced", "edge-broken",
    }


def test_sibling_paths():
    assert c.manifest_path_for("d/a.npz") == "d/a.npz.provenance.json"
    assert c.receipt_path_for("d/a.npz") == "d/a.npz.provenance.receipt.json"
