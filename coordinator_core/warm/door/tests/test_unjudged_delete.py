"""A recursive delete in a git repository that got no verdict in time is refused, by the engine and the launcher alike
(state/apm-rulings/2026-12/2026-12-24-recursive-delete-late-answer.md). Commands are question text; nothing runs them."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Dict, Iterator, List, Optional

import pytest

from coordinator_core import protected_rm_target
from coordinator_core.hooks import _unjudged_work_loss as loss
from coordinator_core.hooks import preuse_bash_dispatch
from coordinator_core.warm.door.tests.test_protected_delete_native_verdict import _REPO
from coordinator_core.warm.door.tests.test_work_loss_without_verdict import selftest  # noqa: F401 -- fixture
from coordinator_core.warm.tests import unjudged_delete_forms as forms
from coordinator_core.warm.tests.storage_root_forms import open_ground
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process, pytest.mark.warm_tier,
    pytest.mark.skipif(_REPO is None, reason="this checkout lies in a scratch folder, where every delete is free"),
]


@pytest.fixture
def places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, str]:
    for folder in forms.FOLDERS:
        (tmp_path / folder).mkdir(parents=True)
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    return {"{repo}": _REPO.as_posix(), "{out}": tmp_path.as_posix()}


def _filled(text: Optional[str], places: Dict[str, str]) -> Optional[str]:
    for name, path in places.items():
        text = text.replace(name, path) if text else text
    return text


def _payload(tool: str, command: str, places: Dict[str, str], **more: object) -> dict:
    return {"hook_event_name": "PreToolUse", "session_id": "s", "tool_name": tool, "cwd": places["{out}"],
            "tool_input": {"command": _filled(command, places)}, "env": {}, **more}


def _launcher(selftest: Path, payloads: List[dict]) -> List[str]:  # noqa: F811
    proc = subprocess.run([str(selftest), "--work-loss"], input="".join(json.dumps(p) + "\n" for p in payloads).encode(),
                          capture_output=True, timeout=60, **no_console_creationflags())
    return proc.stdout.decode("utf-8").replace("\r", "").split("\n")[:-1]


def test_the_engine_names_the_target(places: Dict[str, str]) -> None:
    wrong = []
    for tool, command, target in forms.ROWS:
        said = loss.refusal(_payload(tool, command, places))
        want = loss.DELETE_REFUSAL % _filled(target, places) if target else None
        wrong += [] if said == want else [(command, want, said)]
    assert wrong == []


def test_the_launcher_says_the_same(selftest: Path, places: Dict[str, str]) -> None:  # noqa: F811
    payloads = [_payload(tool, command, places) for tool, command, _target in forms.ROWS]
    want = [f"1 {loss.DELETE}\t{said}" if (said := loss.refusal(p)) else "0 " for p in payloads]
    got = _launcher(selftest, payloads)
    assert [(p["tool_input"]["command"], g, w) for p, g, w in zip(payloads, got, want, strict=True) if g != w] == []


def test_overrides_count_per_command(selftest: Path, places: Dict[str, str]) -> None:  # noqa: F811
    both = "git clean -fd; rm -rf {repo}/coordinator_core/warm"
    rm, clean = {"COORDINATOR_ALLOW_RM": "1"}, {"COORDINATOR_OVERRIDE_GIT_CLEAN": "1"}
    payloads = [_payload("Bash", both, places, env=env) for env in ({}, rm, clean, {**rm, **clean})]
    assert [line.split("\t")[0] for line in _launcher(selftest, payloads)] == [
        "1 git clean -f", "1 git clean -f", f"1 {loss.DELETE}", "2 git clean -f"]
    said = [loss.refusal(p) for p in payloads]
    assert said[:2] == [loss.REFUSAL] * 2 and said[2].startswith(loss.LATE_START + " on ") and said[3] is None


@pytest.mark.parametrize("marker", ["scratch", "registry"])
def test_scratch_folders_never_cause_it(places: Dict[str, str], monkeypatch: pytest.MonkeyPatch, marker: str) -> None:
    target = f"rm -rf {places['{repo}']}/coordinator_core/warm"
    if marker == "scratch":
        monkeypatch.setattr(protected_rm_target, "_SCRATCH_NAMES", frozenset({"coordinator_core"}))
    else:
        (Path(places["{out}"]) / "registry" / "registry.local.toml").write_text(
            f"\"paths.scratch_root\" = '{places['{repo}']}/coordinator_core'\n", encoding="utf-8")
    assert protected_rm_target.repository_target(target, places["{out}"]) is None


@pytest.mark.parametrize("command", ["rm -rf {out}/bare", "rm -rf {out}/bare/", "rm -rf {out}/bare/*"])
def test_a_bare_repository_is_named_as_one(places: Dict[str, str], monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    for name in ("objects", "refs"):
        (Path(places["{out}"]) / "bare" / name).mkdir(parents=True)
    asked = _payload("Bash", command, places)
    (Path(places["{out}"]) / "bare" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert loss.refusal(asked) is None, "a temp folder is free"
    monkeypatch.setattr(protected_rm_target, "_maybe_scratch", lambda *_a: False)
    assert loss.refusal(asked) == loss.BARE_REFUSAL % _filled(command, places).split()[-1]


def test_each_folder_is_looked_at_once(places: Dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    looked: List[str] = []
    real = protected_rm_target.os.path.lexists
    monkeypatch.setattr(protected_rm_target.os.path, "lexists", lambda p: looked.append(p) or (real(p) and not p.endswith("/.git")))
    many = " ".join([f"{places['{repo}']}/coordinator_core/{name}" for name in ("warm", "hooks", "ops", "bash_guards")] * 12)
    assert protected_rm_target.repository_target(f"rm -rf {many}", places["{out}"]) is None
    asked = [p for p in looked if p.endswith("/.git")]
    assert len(asked) == len(set(asked)) and len(asked) > 4


def test_a_retry_that_is_judged_is_counted(places: Dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loss, "_waiting", {})
    asked = _payload("Bash", "rm -rf {repo}/coordinator_core/warm", places)
    said, event, form = loss.settle(asked, None, loss.LOST)
    assert said.startswith("The guard's worker stopped") and (event, form) == ("worker-lost-refused", loss.DELETE)
    assert loss.settle(asked, None, loss.LATE)[1] == "retry-refused"
    assert loss.settle(asked, None, loss.JUDGED) == (None, "retry-judged", loss.DELETE)
    assert loss.settle(asked, None, loss.JUDGED) == (None, None, "")
    assert loss.settle(asked, None, loss.BROKEN) == (None, "broken-allowed", loss.DELETE)
    assert loss.settle({**asked, "env": {"COORDINATOR_ALLOW_RM": "1"}}, None, loss.LATE) == (None, "allowed", loss.DELETE)


def test_an_unread_record_folder_is_told_and_not_refused(places: Dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bash_guards import dispatch

    monkeypatch.setattr(dispatch, "evaluate_payload_json", lambda *_a, **_k: None)
    monkeypatch.setattr(dispatch, "lookup_unanswered", lambda: False)
    monkeypatch.setattr(dispatch, "records_unread", lambda: True)
    monkeypatch.setattr(preuse_bash_dispatch, "log_unjudged", lambda *_a: None)
    monkeypatch.setattr(preuse_bash_dispatch, "_after_chain", lambda _params, out: out)
    out = preuse_bash_dispatch._run_chain(_payload("Bash", "rm -rf {repo}/state", places))
    assert preuse_bash_dispatch.RECORDS_NOTICE in out["systemMessage"] and "deny" not in json.dumps(out)
    assert preuse_bash_dispatch.NO_VERDICT_NOTICE not in json.dumps(out)


@pytest.fixture
def world(places: Dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with open_ground(tmp_path, monkeypatch) as ground:
        yield _built(ground / "w")


def _built(w: Path) -> Path:
    for folder in forms.WORLD_FOLDERS:
        (w / folder).mkdir(parents=True, exist_ok=True)
    for file in forms.WORLD_FILES:
        (w / file).write_text("x", encoding="utf-8")
    if os.name != "nt":
        for link, to in forms.WORLD_LINKS:
            (w / link).symlink_to(w / to, target_is_directory=True)
    return w


def test_the_world_gets_its_answers_from_both(selftest: Path, places: Dict[str, str], world: Path) -> None:  # noqa: F811
    (Path(places["{out}"]) / "registry" / "registry.local.toml").write_text(
        f"\"paths.build_root\" = '{world.as_posix()}/builds'\n", encoding="utf-8")
    rows = forms.WORLD_ROWS + (forms.WORLD_LINK_ROWS if os.name != "nt" else [])
    payloads = [{**_payload("Bash", command.replace("{w}", world.as_posix()), places), "cwd": (world / cwd).as_posix()}
                for command, cwd, _refused in rows]
    got = [(command, loss.refusal(p) is not None, line.startswith(f"1 {loss.DELETE}"))
           for (command, _cwd, _refused), p, line in zip(rows, payloads, _launcher(selftest, payloads), strict=True)]
    assert [row for row, (_command, _cwd, refused) in zip(got, rows) if row[1:] != (refused, refused)] == []
