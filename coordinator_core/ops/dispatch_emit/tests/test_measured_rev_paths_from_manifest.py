"""`dispatch.measured_rev` and the overlay verify entry take the run's paths from its manifest when none are passed."""
from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit.ask_contract import MEASURED_REV_KEYS, measured_rev_record_path
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "run-m"


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True, **no_console_creationflags())


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "t").mkdir(parents=True)
    (root / "t" / "a.txt").write_text("a\n", encoding="utf-8")
    _git(root.parent, "init", "-q", "-b", "main", str(root))
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / "t" / "a.txt").write_text("edited\n", encoding="utf-8")
    return root


def _manifest(root, body):
    path = measured_rev_record_path(root, RUN).with_name("manifest.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")


def test_handler_with_only_run_id_measures_the_manifest_declared_paths(repo):
    _manifest(repo, {"review_declared_paths": ["t/a.txt"]})

    out = mr._handler({"run_id": RUN}, repo)

    assert tuple(out) == MEASURED_REV_KEYS + ("reach_dirt",)
    assert "t/a.txt" in out["paths"]
    assert json.loads(measured_rev_record_path(repo, RUN).read_text(encoding="utf-8"))["sha"] == out["sha"]


def test_handler_without_paths_or_a_declaring_manifest_is_a_typed_refusal_and_writes_no_record(repo):
    assert mr._handler({"run_id": RUN}, repo)["refused"] == "measured-rev"
    _manifest(repo, {"other": 1})
    assert mr._handler({"run_id": RUN}, repo)["refused"] == "measured-rev"
    assert not measured_rev_record_path(repo, RUN).exists()


def test_explicit_paths_win_over_the_manifest_and_a_malformed_paths_param_still_refuses(repo):
    _manifest(repo, {"review_declared_paths": ["no/such.txt"]})

    out = mr._handler({"run_id": RUN, "paths": ["t/a.txt"]}, repo)

    assert "t/a.txt" in out["paths"] and "refused" not in out
    assert mr._handler({"run_id": RUN, "paths": "t/a.txt"}, repo)["refused"] == "measured-rev"


def test_overlay_verify_without_a_record_measures_from_the_manifest_and_proceeds(repo, monkeypatch):
    _manifest(repo, {"review_declared_paths": ["t/a.txt"]})
    seen = {}

    def fake_verify(root, run_id, sha, seeds, **kw):
        seen["sha"] = sha
        return cov.OverlayVerdict("green", "ok", ())

    monkeypatch.setattr(cov, "verify", fake_verify)

    assert cov.main(["--run-id", RUN, "--repo-root", str(repo)]) == 0
    record = json.loads(measured_rev_record_path(repo, RUN).read_text(encoding="utf-8"))
    assert seen["sha"] == record["sha"]


def test_overlay_verify_without_a_record_or_declared_paths_still_exits_2(repo):
    _manifest(repo, {"other": 1})

    assert cov.main(["--run-id", RUN, "--repo-root", str(repo)]) == 2
    assert not measured_rev_record_path(repo, RUN).exists()
