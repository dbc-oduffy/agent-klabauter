"""A deferred emit from a repo at a non-standard depth names its defer-params file by an absolute path."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit import relay_argv


def _baked_params_file(script: Path) -> str:
    match = re.search(r'^const PARAMS_FILE = (".*");$', script.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, "script carries no PARAMS_FILE"
    return json.loads(match.group(1))


def test_a_relative_root_bakes_the_absolute_params_file_found_from_the_parent_cwd(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "ladder-sandboxes" / "w-aef9322d3331"
    repo.mkdir(parents=True)
    monkeypatch.chdir(repo)

    script = des.write_deferred_script(Path("."), {"ask_brief": "x"})

    monkeypatch.chdir(repo.parent)
    params_file = _baked_params_file(script)
    assert os.path.isabs(params_file)
    assert Path(params_file).is_file()
    assert Path(params_file).parent == Path(os.path.abspath(repo)) / "scratch" / "warp"
    assert not (repo.parent / "scratch").exists()
    expect = json.loads(Path(params_file).read_text(encoding="utf-8"))[relay_argv.EXPECT_KEY]
    assert expect["params_file"] == params_file
    assert relay_argv.verify(json.loads(Path(params_file).read_text(encoding="utf-8")), params_file, repo.parent) is None


def test_a_relative_root_makes_target_root_absolute(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "a" / "b" / "repo"
    repo.mkdir(parents=True)
    monkeypatch.chdir(repo)

    script = des.write_deferred_script(Path("."), {"ask_brief": "x"})

    written = json.loads(Path(_baked_params_file(script)).read_text(encoding="utf-8"))
    assert written["target_root"] == Path(os.path.abspath(repo)).as_posix()


def test_an_absolute_root_is_unchanged(tmp_path: Path) -> None:
    script = des.write_deferred_script(tmp_path, {"ask_brief": "x"})
    assert Path(_baked_params_file(script)).parent == tmp_path / "scratch" / "warp"


def test_the_hand_off_spill_and_its_spawn_argv_name_the_same_absolute_root_from_the_parent_cwd(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.hooks import submit_engine_ask as sea
    from coordinator_core.ops.ceremony import detached_spawn

    repo = tmp_path / "ladder-sandboxes" / "w-aef9322d3331"
    repo.mkdir(parents=True)
    monkeypatch.chdir(repo.parent)
    seen: dict = {}

    def _spawn(cwd, script, args):
        seen["cwd"], seen["args"] = cwd, list(args)
        return True

    monkeypatch.setattr(detached_spawn, "spawn_detached", _spawn)

    assert sea._hand_off_emit(Path(os.path.relpath(repo)), {"ask_brief": "x"}, "run-1") is True

    spill = Path(seen["args"][-1])
    assert spill.is_absolute() and spill.is_file()
    assert spill.parent == Path(os.path.abspath(repo)) / "scratch" / "warp"
    assert Path(seen["args"][0]) == Path(os.path.abspath(repo))
    assert not (repo.parent / "scratch").exists()
