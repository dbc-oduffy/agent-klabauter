"""Tests for the reproduction runner: real rebuilds in a temp git repo, receipt, cleanup, refusals."""
import json
import subprocess

import pytest

from coordinator_core.provenance import contract as c
from coordinator_core.testing import git_setup
from coordinator_core.provenance import reproduce as rp
from coordinator_core.provenance import resolve as r

ART = "data/head.npz"
ANCHOR = "anchors/a.bin"
BUILD = "build.py"


def _git(root, *args):
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _no_settings(key):
    return None


def _write(root, rel, data):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))


def _build_script(payload):
    return (
        "import pathlib\n"
        "pathlib.Path('data').mkdir(exist_ok=True)\n"
        f"pathlib.Path('data/head.npz').write_bytes(pathlib.Path('anchors/a.bin').read_bytes() + {payload.encode()!r})\n"
    )


def _make_repo(root, *, payload=b"+built", expected=b"anchor+built", track_anchor=True):
    _git(root, "init", "-q")
    _write(root, c.CONFIG_FILE, json.dumps({"artifact_globs": ["data/*.npz"]}))
    script = _build_script(payload.decode())
    _write(root, BUILD, script)
    _write(root, ANCHOR, b"anchor")
    _git(root, "add", "--", BUILD, c.CONFIG_FILE, *([ANCHOR] if track_anchor else []))
    _git(root, "commit", "-q", "-m", "base")
    _write(root, ART, expected)
    manifest = {
        "inputs": [
            {"kind": "repo", "path": BUILD, "digest": r.sha256_digest(script.encode()), "pin": ""},
            {"kind": "repo", "path": ANCHOR, "digest": r.sha256_digest(b"anchor"), "pin": ""},
        ],
        "rebuild": {"argv": ["python", BUILD]}, "consumes": [], "output_digest": r.sha256_digest(expected),
    }
    _write(root, c.manifest_path_for(ART), json.dumps(manifest))
    return manifest


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    return root


@pytest.fixture
def base(tmp_path):
    return tmp_path / "scratch" / "provenance-verify"


def _run(root, base, **kw):
    return rp.reproduce_artifact(root, ART, resolver=_no_settings, base=base, **kw)


def test_matching_rebuild_writes_receipt_and_cleans_up(repo, base):
    manifest = _make_repo(repo)
    res = _run(repo, base)
    assert res.verdict.status is c.VerdictStatus.OK
    receipt = json.loads((repo / c.receipt_path_for(ART)).read_text(encoding="utf-8"))
    parsed = c.parse_manifest(manifest)
    assert receipt["output_digest"] == r.sha256_digest(b"anchor+built")
    assert receipt["inputs_digest"] == r.inputs_digest(parsed)
    assert receipt["rebuild_argv_digest"] == r.rebuild_argv_digest(parsed.rebuild_argv)
    assert receipt["verified_at"]
    assert list(base.iterdir()) == []


def test_written_receipt_satisfies_the_spawn_free_gate(repo, base):
    _make_repo(repo)
    assert _run(repo, base).verdict.status is c.VerdictStatus.OK
    assembled = {}
    for rel in (ART, c.manifest_path_for(ART), c.receipt_path_for(ART)):
        assembled[rel] = ("100644", _git(repo, "hash-object", "-w", "--", rel))
    assert r.derived_artifact_refusal(repo, assembled, _no_settings) is None


def test_rebuild_with_different_digest_is_not_reproduced_and_writes_no_receipt(repo, base):
    _make_repo(repo, payload=b"+drifted", expected=b"anchor+built")
    res = _run(repo, base)
    assert res.verdict.status is c.VerdictStatus.REFUSED
    assert [x.code for x in res.verdict.reasons] == [c.NOT_REPRODUCED]
    assert not (repo / c.receipt_path_for(ART)).exists()
    assert list(base.iterdir()) == []


def test_untracked_input_refuses_before_any_spawn(repo, base):
    _make_repo(repo, track_anchor=False)

    def boom(*a, **k):
        raise AssertionError("rebuild must not run when an input is not durable")

    res = _run(repo, base, runner=boom)
    assert [x.code for x in res.verdict.reasons] == [c.INPUT_NOT_DURABLE]


def test_disallowed_input_kind_refuses(repo, base):
    manifest = _make_repo(repo)
    manifest["inputs"].append({"kind": "scratch", "path": "x", "digest": "", "pin": ""})
    _write(repo, c.manifest_path_for(ART), json.dumps(manifest))
    res = _run(repo, base)
    assert [x.code for x in res.verdict.reasons] == [c.INPUT_SOURCE_NOT_ALLOWED]


def test_timeout_is_not_reproduced_and_uses_the_named_constant(repo, base):
    _make_repo(repo)
    seen = {}

    def slow(argv, **kw):
        seen.update(kw)
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    res = _run(repo, base, runner=slow)
    assert seen["timeout"] == rp.REBUILD_TIMEOUT_S
    assert [x.code for x in res.verdict.reasons] == [c.NOT_REPRODUCED]
    assert list(base.iterdir()) == []


def test_failing_rebuild_is_not_reproduced(repo, base):
    manifest = _make_repo(repo)
    manifest["rebuild"]["argv"] = ["python", "-c", "raise SystemExit(3)"]
    _write(repo, c.manifest_path_for(ART), json.dumps(manifest))
    res = _run(repo, base)
    assert [x.code for x in res.verdict.reasons] == [c.NOT_REPRODUCED]
    assert "exited 3" in res.verdict.reasons[0].detail


def test_artifact_on_disk_differing_from_manifest_is_digest_mismatch(repo, base):
    _make_repo(repo)
    _write(repo, ART, b"tampered")
    res = _run(repo, base)
    assert [x.code for x in res.verdict.reasons] == [c.DIGEST_MISMATCH]


def test_missing_manifest_refuses(repo, base):
    _make_repo(repo)
    (repo / c.manifest_path_for(ART)).unlink()
    assert [x.code for x in _run(repo, base).verdict.reasons] == [c.NO_MANIFEST]


def test_repo_without_config_is_inert(tmp_path, base):
    res = rp.reproduce_artifact(tmp_path, ART, resolver=_no_settings, base=base)
    assert res.verdict.status is c.VerdictStatus.INERT


def test_unset_scratch_key_is_a_typed_refusal_naming_the_key(repo, monkeypatch):
    _make_repo(repo)
    monkeypatch.delenv(rp.run_scratch.SCRATCH_PIN_ENV, raising=False)
    with pytest.raises(c.ContractError) as exc:
        rp.reproduce_artifact(repo, ART, resolver=_no_settings)
    assert exc.value.key == rp.SCRATCH_KEY


def test_scratch_base_honours_the_pin_env(tmp_path, monkeypatch):
    monkeypatch.setenv(rp.run_scratch.SCRATCH_PIN_ENV, str(tmp_path))
    assert rp.scratch_base(_no_settings) == tmp_path / rp.SCRATCH_SUBDIR
