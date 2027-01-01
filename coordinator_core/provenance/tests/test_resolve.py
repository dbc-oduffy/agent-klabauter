"""Tests for the durable-resolution and receipt check against real git objects in a temp repo."""
import json
import subprocess

import pytest

from coordinator_core.provenance import contract as c
from coordinator_core.testing import git_setup
from coordinator_core.provenance import resolve as r

ART = "data/head.npz"
ANCHOR = "anchors/a.bin"
SHA = "a" * 40
W256 = "b" * 64


def _git(root, *args):
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _no_settings(key):
    return None


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / ".coordinator").mkdir()
    (tmp_path / c.CONFIG_FILE).write_text(json.dumps({"artifact_globs": ["data/*.npz"]}), encoding="utf-8")
    return tmp_path


def _put(root, rel, data, commit=False):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = data if isinstance(data, bytes) else data.encode("utf-8")
    p.write_bytes(raw)
    if commit:
        _git(root, "add", "--", rel)
    return rel, ("100644", _git(root, "hash-object", "-w", "--", rel))


def _commit_all(root):
    _git(root, "commit", "-q", "-m", "base", "--allow-empty")


def _manifest(inputs, output=b"OUT", argv=("python", "build.py")):
    return {"inputs": inputs, "rebuild": {"argv": list(argv)}, "consumes": [], "output_digest": r.sha256_digest(output)}


def _receipt(manifest_dict, **over):
    m = c.parse_manifest(manifest_dict)
    rec = {
        "output_digest": m.output_digest, "inputs_digest": r.inputs_digest(m),
        "rebuild_argv_digest": r.rebuild_argv_digest(m.rebuild_argv), "verified_at": "2026-12-11T00:00:00Z",
    }
    rec.update(over)
    return rec


def _stage(repo, inputs, receipt=True, receipt_over=None, output=b"OUT"):
    md = _manifest(inputs, output)
    assembled = dict([_put(repo, ART, output)])
    assembled.update([_put(repo, c.manifest_path_for(ART), json.dumps(md))])
    if receipt:
        assembled.update([_put(repo, c.receipt_path_for(ART), json.dumps(_receipt(md, **(receipt_over or {}))))])
    return assembled


def _repo_input(path=ANCHOR, data=b"anchor", **over):
    d = {"kind": "repo", "path": path, "digest": r.sha256_digest(data), "pin": ""}
    d.update(over)
    return d


def _codes(msg):
    return [ln.split(": ", 2)[1] for ln in (msg or "").splitlines() if ln.startswith(ART + ": ")]


def test_matching_tracked_inputs_and_receipt_is_ok(repo):
    _put(repo, ANCHOR, b"anchor", commit=True)
    _commit_all(repo)
    assert r.derived_artifact_refusal(repo, _stage(repo, [_repo_input()]), _no_settings) is None


def test_inert_without_config(tmp_path):
    _git(tmp_path, "init", "-q")
    assert r.derived_artifact_refusal(tmp_path, {ART: ("100644", "0" * 40)}, _no_settings) is None


def test_kind_outside_closed_list_is_refused(repo):
    _put(repo, ANCHOR, b"anchor", commit=True)
    _commit_all(repo)
    md = _manifest([_repo_input(kind="url")])
    staged = dict([_put(repo, ART, b"OUT"), _put(repo, c.manifest_path_for(ART), json.dumps(md))])
    assert _codes(r.derived_artifact_refusal(repo, staged, _no_settings)) == [c.INPUT_SOURCE_NOT_ALLOWED]


def test_input_under_scratch_is_not_durable(repo):
    _put(repo, "scratch/a.bin", b"anchor", commit=True)
    _commit_all(repo)
    msg = r.derived_artifact_refusal(repo, _stage(repo, [_repo_input(path="scratch/a.bin")]), _no_settings)
    assert c.INPUT_NOT_DURABLE in _codes(msg)


def test_input_under_settings_build_root_is_not_durable(repo):
    msg = r.derived_artifact_refusal(
        repo, _stage(repo, [_repo_input(path="C:/build/a.bin")]),
        lambda k: "C:/build" if k == "paths.build_root" else None,
    )
    assert c.INPUT_NOT_DURABLE in _codes(msg)


@pytest.mark.parametrize("pin", ["latest", "^1.2.0", "5.8.*", "main", ""])
def test_floating_pin_is_refused(repo, pin):
    inp = {"kind": "engine", "ref": "UnrealEngine", "digest": "", "pin": pin}
    assert c.FLOATING_PIN in _codes(r.derived_artifact_refusal(repo, _stage(repo, [inp]), _no_settings))


def test_immutable_pins_per_kind_are_not_floating():
    assert not r.pin_is_floating(c.InputKind.ENGINE, "5.8.3")
    assert not r.pin_is_floating(c.InputKind.PINNED_REPO, SHA)
    assert not r.pin_is_floating(c.InputKind.WEIGHTS, "sha256:" + W256)
    assert not r.pin_is_floating(c.InputKind.PACKAGE, "numpy==1.26.4")
    assert r.pin_is_floating(c.InputKind.PINNED_REPO, "abc123")
    assert r.pin_is_floating(c.InputKind.WEIGHTS, "abc")


def test_allowed_non_repo_kinds_with_exact_pins_pass(repo):
    inputs = [
        {"kind": "engine", "ref": "UnrealEngine", "digest": "", "pin": "5.8.3"},
        {"kind": "pinned-repo", "ref": "other", "digest": "", "pin": SHA},
        {"kind": "weights", "ref": "w.pt", "digest": "", "pin": W256},
        {"kind": "package", "ref": "numpy", "digest": "", "pin": "numpy==1.26.4"},
    ]
    assert r.derived_artifact_refusal(repo, _stage(repo, inputs), _no_settings) is None


def test_untracked_input_is_not_durable(repo):
    _put(repo, ANCHOR, b"anchor")  # on disk, never added or committed
    _commit_all(repo)
    msg = r.derived_artifact_refusal(repo, _stage(repo, [_repo_input()]), _no_settings)
    assert c.INPUT_NOT_DURABLE in _codes(msg)


def test_digest_drift_is_refused(repo):
    _put(repo, ANCHOR, b"anchor", commit=True)
    _commit_all(repo)
    inp = _repo_input(digest=r.sha256_digest(b"older bytes"))
    assert c.DIGEST_MISMATCH in _codes(r.derived_artifact_refusal(repo, _stage(repo, [inp]), _no_settings))


def test_missing_receipt_is_refused(repo):
    _put(repo, ANCHOR, b"anchor", commit=True)
    _commit_all(repo)
    msg = r.derived_artifact_refusal(repo, _stage(repo, [_repo_input()], receipt=False), _no_settings)
    assert _codes(msg) == [c.NO_RECEIPT]


def test_receipt_for_other_inputs_is_stale(repo):
    _put(repo, ANCHOR, b"anchor", commit=True)
    _commit_all(repo)
    staged = _stage(repo, [_repo_input()], receipt_over={"inputs_digest": "0" * 64})
    assert _codes(r.derived_artifact_refusal(repo, staged, _no_settings)) == [c.RECEIPT_STALE]


def test_receipt_with_other_output_is_not_reproduced(repo):
    _put(repo, ANCHOR, b"anchor", commit=True)
    _commit_all(repo)
    staged = _stage(repo, [_repo_input()], receipt_over={"output_digest": "1" * 64})
    assert _codes(r.derived_artifact_refusal(repo, staged, _no_settings)) == [c.NOT_REPRODUCED]


def test_artifact_without_manifest_is_refused(repo):
    msg = r.derived_artifact_refusal(repo, dict([_put(repo, ART, b"OUT")]), _no_settings)
    assert _codes(msg) == [c.NO_MANIFEST]


def test_non_artifact_commit_is_untouched(repo):
    assert r.derived_artifact_refusal(repo, dict([_put(repo, "src/a.py", b"x")]), _no_settings) is None


def test_unset_declared_settings_key_refuses_naming_key(repo):
    (repo / c.CONFIG_FILE).write_text(json.dumps({"ephemeral_roots": ["settings:paths.nope"]}), encoding="utf-8")
    msg = r.derived_artifact_refusal(repo, {ART: ("100644", "0" * 40)}, _no_settings)
    assert msg and "paths.nope" in msg


def test_plumbing_failure_allows(repo):
    bad = {ART: ("100644", "0" * 40), c.manifest_path_for(ART): ("100644", "0" * 40)}
    assert r.derived_artifact_refusal(repo, bad, _no_settings) is None
