"""The pickup brief's not-found reply names every branch or remote ref that carries the missing baton."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import coordinator_core.pickup_brief as pb
from coordinator_core.pickup_assemble.tests._git_harness import git as _git, init_repo as _init_repo
from coordinator_core.session_ceremonies import native_invocation

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_NOT_FOUND = "not found at the passed path and not in any of "
_BATON = "2026-11-30-grind-the-posix-exec-baseline-to-zero.md"
_REL = f"state/handoffs/2026-11/{_BATON}"


def _commit_baton(repo: Path, rel: str) -> str:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '---\ntitle: "Baton"\ncreated: 2026-11-30\nstatus: open\npredecessor: "none"\n'
        "deployment_state: active\n---\n\n# Baton\n",
        encoding="utf-8",
    )
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", "baton")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _repo_with_baton_on_branch(tmp_path: Path, branch: str, rel: str = _REL) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    _init_repo(repo)
    base = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    _git(repo, "checkout", "-b", branch)
    sha = _commit_baton(repo, rel)
    _git(repo, "checkout", base)
    assert not (repo / rel).exists()
    return repo, sha


def _pickup_brief(repo: Path, monkeypatch, capsys, path: str) -> tuple[int, dict]:
    entrypoint, argv = native_invocation({
        "ceremony": "pickup", "phase": "brief", "artifact_path": path, "session_id": "s",
    })
    assert entrypoint == "pickup-assemble"
    monkeypatch.chdir(repo)
    code = pb.main(argv)
    return code, json.loads(capsys.readouterr().out)


def _names_everywhere(obj: dict, needle: str) -> None:
    assert needle in obj["error"]
    assert needle in obj["narration"]
    assert needle in obj["next_move"]


def test_local_branch_is_named_with_its_path(tmp_path, monkeypatch, capsys):
    repo, _ = _repo_with_baton_on_branch(tmp_path, "machine-a/grind")
    code, obj = _pickup_brief(repo, monkeypatch, capsys, _REL)
    assert code == pb.EXIT_BUSINESS_FAIL
    assert _NOT_FOUND in obj["error"]
    _names_everywhere(obj, "local branch 'machine-a/grind'")
    _names_everywhere(obj, _REL)


def test_basename_finds_the_month_shard_on_another_branch(tmp_path, monkeypatch, capsys):
    repo, _ = _repo_with_baton_on_branch(tmp_path, "machine-a/grind")
    code, obj = _pickup_brief(repo, monkeypatch, capsys, _BATON)
    assert code == pb.EXIT_BUSINESS_FAIL
    _names_everywhere(obj, "local branch 'machine-a/grind'")
    _names_everywhere(obj, _REL)
    code, obj = _pickup_brief(repo, monkeypatch, capsys, _BATON[: -len(".md")])
    _names_everywhere(obj, "local branch 'machine-a/grind'")


def test_archive_dir_on_another_branch_is_found_by_basename(tmp_path, monkeypatch, capsys):
    rel = f"archive/handoffs/{_BATON}"
    repo, _ = _repo_with_baton_on_branch(tmp_path, "keeper", rel)
    _, obj = _pickup_brief(repo, monkeypatch, capsys, _BATON)
    _names_everywhere(obj, rel)


@pytest.mark.parametrize("packed", [False, True])
def test_remote_ref_with_the_local_branch_gone_is_named(tmp_path, monkeypatch, capsys, packed):
    repo, sha = _repo_with_baton_on_branch(tmp_path, "machine-a/grind")
    _git(repo, "update-ref", "refs/remotes/origin/machine-a/grind", sha)
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/machine-a/grind")
    _git(repo, "branch", "-D", "machine-a/grind")
    if packed:
        _git(repo, "pack-refs", "--all")
    code, obj = _pickup_brief(repo, monkeypatch, capsys, _REL)
    assert code == pb.EXIT_BUSINESS_FAIL
    _names_everywhere(obj, "remote ref 'origin/machine-a/grind'")
    assert "local branch" not in obj["error"]
    assert "origin/HEAD" not in obj["error"]


def test_several_carriers_are_all_named_up_to_the_cap_with_the_rest_counted(tmp_path, monkeypatch, capsys):
    repo, sha = _repo_with_baton_on_branch(tmp_path, "b0")
    for i in range(1, 7):
        _git(repo, "branch", f"b{i}", sha)
    _, obj = _pickup_brief(repo, monkeypatch, capsys, _REL)
    for i in range(pb._REF_CARRIER_CAP):
        assert f"local branch 'b{i}'" in obj["error"]
    assert f"local branch 'b{pb._REF_CARRIER_CAP}'" not in obj["error"]
    assert f"and {7 - pb._REF_CARRIER_CAP} more refs" in obj["error"]


def test_no_carrier_leaves_todays_reply(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "branch", "other")
    code, obj = _pickup_brief(repo, monkeypatch, capsys, _REL)
    assert code == pb.EXIT_BUSINESS_FAIL
    assert obj["error"].endswith(")") and "(basenames tried: " in obj["error"]
    assert "another ref" not in obj["error"]
    assert obj["next_move"].startswith("Confirm the path or basename, then retry")


def test_unreadable_refs_never_replace_the_not_found_reply(tmp_path, monkeypatch, capsys):
    repo, _ = _repo_with_baton_on_branch(tmp_path, "machine-a/grind")

    def _boom(*_a, **_k):
        raise OSError("refs unreadable")

    monkeypatch.setattr(pb, "_branch_ref_tips", _boom)
    code, obj = _pickup_brief(repo, monkeypatch, capsys, _REL)
    assert code == pb.EXIT_BUSINESS_FAIL
    assert _NOT_FOUND in obj["error"]
    assert "another ref" not in obj["error"]


def test_a_baton_in_the_checkout_runs_no_ref_lookup(tmp_path, monkeypatch, capsys):
    repo, _ = _repo_with_baton_on_branch(tmp_path, "machine-a/grind")
    _commit_baton(repo, _REL)

    def _forbidden(*_a, **_k):
        raise AssertionError("ref lookup ran on the found path")

    monkeypatch.setattr(pb, "_ref_carriers", _forbidden)
    code, obj = _pickup_brief(repo, monkeypatch, capsys, _REL)
    assert code != pb.EXIT_TRANSPORT_FAIL
    assert "error" not in obj
