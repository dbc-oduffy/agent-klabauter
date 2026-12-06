"""artifact_delivery.deliver: authority validation, copy, record."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import artifact_delivery as ad
from coordinator_core.ops.dispatch_emit import artifact_outputs as ao

SIZING = "state/sizings/s.yaml"
SOURCE = "Put the HTML report on my Desktop at reports/r.html please."
QUOTE = "on my Desktop"


@pytest.fixture
def env(tmp_path):
    repo = tmp_path / "repo"
    (repo / "state/sizings").mkdir(parents=True)
    (repo / SIZING).write_text(yaml.safe_dump({"requirement_register": {"rows": [{"id": "R1", "source_text": SOURCE}]}}))
    run_dir = tmp_path / "run"
    (run_dir / "out").mkdir(parents=True)
    (run_dir / "out/r.html").write_text("<html>hi</html>")
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    return SimpleNamespace(repo=repo, run=run_dir, desktop=desktop, get=lambda k: str(desktop) if k == "paths.desktop_root" else None)


def _row(deliver_to="desktop:reports/r.html", **auth_over):
    auth = {"sizing": SIZING, "row": "R1", "quote": QUOTE, "destination": "desktop:reports/r.html"}
    auth.update(auth_over)
    entry = {"produce": "run_dir:out/r.html", "deliver_to": deliver_to, "authority": auth}
    return SimpleNamespace(id="C9", artifact_outputs=ao.parse("C9", [entry]))


def _code(env, row):
    with pytest.raises(ad.ArtifactDeliveryError) as exc:
        ad.deliver(row, env.run, env.repo, get=env.get)
    return exc.value.code


def test_delivers_and_records(env) -> None:
    (rec,) = ad.deliver(_row(), env.run, env.repo, get=env.get)
    dest = env.desktop / "reports/r.html"
    assert dest.read_text() == "<html>hi</html>"
    assert rec["sha256"] == hashlib.sha256(dest.read_bytes()).hexdigest()
    assert rec["bytes"] == dest.stat().st_size and rec["row"] == "C9"
    assert rec["destination"] == str(dest.resolve())
    assert json.loads((env.run / ad.RECORD_NAME).read_text()) == [rec]
    assert not [p for p in dest.parent.iterdir() if p.suffix == ".tmp"]


def test_no_entries_is_noop(env) -> None:
    assert ad.deliver(SimpleNamespace(id="C9", artifact_outputs=()), env.run, env.repo, get=env.get) == []
    assert not (env.run / ad.RECORD_NAME).exists()


def test_sibling_destination_refused(env) -> None:
    assert _code(env, _row(deliver_to="desktop:reports/r2.html")) == "destination-mismatch"
    assert _code(env, _row(deliver_to="desktop:other/r.html")) == "destination-mismatch"
    assert not (env.desktop / "reports").exists()


def test_mismatched_authority_destination_refused(env) -> None:
    assert _code(env, _row(destination="desktop:reports/other.html")) == "destination-mismatch"


def test_missing_authority_refused(env) -> None:
    row = _row()
    row.artifact_outputs = (row.artifact_outputs[0]._replace(authority=None),)
    assert _code(env, row) == "authority-missing"


def test_absent_row_refused(env) -> None:
    assert _code(env, _row(row="R9")) == "authority-row-absent"


def test_quote_not_in_row_refused(env) -> None:
    assert _code(env, _row(quote="on the PM's Documents")) == "authority-quote-not-in-row"


def test_absent_sizing_refused(env) -> None:
    assert _code(env, _row(sizing="state/sizings/none.yaml")) == "authority-sizing-absent"


def test_unset_desktop_key_refused(env) -> None:
    with pytest.raises(ad.ArtifactDeliveryError) as exc:
        ad.deliver(_row(), env.run, env.repo, get=lambda k: None)
    assert exc.value.code == "settings-key-missing" and "paths.desktop_root" in str(exc.value)


def test_every_refusal_names_the_row(env) -> None:
    refusals = [
        _row(deliver_to="desktop:reports/r2.html"),
        _row(row="R9"),
        _row(),
    ]
    messages = []
    for row in refusals[:2]:
        with pytest.raises(ad.ArtifactDeliveryError) as exc:
            ad.deliver(row, env.run, env.repo, get=env.get)
        messages.append(str(exc.value))
    with pytest.raises(ad.ArtifactDeliveryError) as exc:
        ad.deliver(refusals[2], env.run, env.repo, get=lambda k: None)
    messages.append(str(exc.value))
    (env.run / "out/r.html").unlink()
    with pytest.raises(ad.ArtifactDeliveryError) as exc:
        ad.deliver(_row(), env.run, env.repo, get=env.get)
    messages.append(str(exc.value))
    assert all("row C9:" in m for m in messages), messages


def test_produce_dir_is_read_when_given(env, tmp_path) -> None:
    sidecar = tmp_path / "sidecar"
    (sidecar / "out").mkdir(parents=True)
    (sidecar / "out/r.html").write_text("from sidecar")
    ad.deliver(_row(), env.run, env.repo, get=env.get, produce_dir=sidecar)
    assert (env.desktop / "reports/r.html").read_text() == "from sidecar"


def test_missing_produce_refused(env) -> None:
    (env.run / "out/r.html").unlink()
    assert _code(env, _row()) == "produce-missing"


def test_symlink_escape_refused(env, tmp_path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (env.desktop / "reports").symlink_to(outside, target_is_directory=True)
    assert _code(env, _row()) == "destination-unresolvable"
    assert not list(outside.iterdir())


def test_redelivery_same_sha_idempotent_and_differing_refused(env) -> None:
    ad.deliver(_row(), env.run, env.repo, get=env.get)
    dest = env.desktop / "reports/r.html"
    mtime = dest.stat().st_mtime_ns
    (rec,) = ad.deliver(_row(), env.run, env.repo, get=env.get)
    assert dest.stat().st_mtime_ns == mtime and rec["sha256"] == hashlib.sha256(dest.read_bytes()).hexdigest()
    dest.write_text("PM edited")
    assert _code(env, _row()) == "destination-exists-differs"
    assert dest.read_text() == "PM edited"
