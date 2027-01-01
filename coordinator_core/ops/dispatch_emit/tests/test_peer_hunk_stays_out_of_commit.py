"""A peer's recorded hunk in a shared file stays out of the run's commit candidate, at default arguments."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.git import git_objects
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

ME = "ask-20261213T100000-aaaaaa"
PEER = "ask-20261213T100001-bbbbbb"
PATH = "src/shared.py"


def _text(edits: dict) -> bytes:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 21)).encode()


def _git(root, *args):
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True, **no_console_creationflags())


@pytest.mark.parametrize("peer_recorded", [True, False], ids=["peer-recorded", "unrecorded"])
def test_commit_candidate_drops_a_hunk_only_on_a_peer_record(tmp_path, peer_recorded):
    _git(tmp_path, "init", "-q")
    for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("core.autocrlf", "false")):
        _git(tmp_path, "config", key, value)
    (tmp_path / "src").mkdir()
    (tmp_path / PATH).write_bytes(_text({}))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    tree = _text({3: "OWN", 15: "PEER"})
    (tmp_path / PATH).write_bytes(tree)
    common = resolve_git_common_dir(tmp_path)

    def record(run: str, name: str, doc) -> None:
        d = tmp_path / "state" / "warp" / run
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(json.dumps(doc), encoding="utf-8")

    def kept(run: str, data: bytes) -> None:
        sha = git_objects.write_object(common, b"blob", data)
        record(run, "kept.json", {"chunks": {"C1": {"paths": {PATH: sha}}}})

    record(ME, "manifest.json", {"rows": [{"writes": [PATH]}], "review_declared_paths": [PATH]})
    kept(ME, _text({3: "OWN"}))
    if peer_recorded:
        kept(PEER, _text({15: "PEER"}))

    got = ohc.candidate(tmp_path, ME, PATH, _text({}), tree)

    if peer_recorded:
        assert got["bytes"] == _text({3: "OWN"})
        assert [e["owner"] for e in got["excluded"]] == [PEER]
    else:
        assert got == {"bytes": tree, "excluded": []}
