"""A run without a record dir is not judged; once a halt makes one, a tracked file it wrote without a journal entry is
held back and named, and the one printed call lands exactly it. Nothing in the tree changes on the way."""

from __future__ import annotations

import json
import re

import pytest

from coordinator_core.ops.dispatch_emit import (
    failed_fire_halt,
    halted_run,
    land_run,
    restore_evicted_op,
    terminal_commit,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo  # noqa: F401
from coordinator_core.ops.workflow_fire import fire

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OLD, NEW = "src/old.py", "src/new.py"
SEED, EDITED, CREATED = "a = 1\nb = 2\n", "a = 1\nb = 3\nc = 4\n", "n = 1\n"
ROUTES = {"land_run": land_run._handler, "terminal_commit": terminal_commit._handler}


def _marker(root) -> None:
    home = record_dir(root, prod.RUN)
    home.mkdir(parents=True)
    halted_run.write_halt_marker(home, halted="run_failed", sizing_rel=None)


def _unstaged_fire(root) -> None:
    stamp = failed_fire_halt.halt_unlanded_fire({
        "fire_id": "fire-1", "state": "exited", "outcome": "not_landed", "exit_code": 0,
        "outcome_basis": "never staged", "driver_session_id": "drv-1", "caller_session_id": prod.SELF,
        "run_id": prod.RUN, "repo_root": str(root),
    })
    assert stamp["runs"] == [prod.RUN], stamp


@pytest.fixture
def written(repo, monkeypatch):  # noqa: F811
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: repo.parent / "fires")
    prod._write(repo, OLD, SEED)
    prod._git(["add", OLD], repo)
    prod._git(["commit", "-qm", "seed file"], repo)
    prod._author(repo, OLD, EDITED)
    prod._author(repo, NEW, CREATED)
    prod._declare(repo, OLD, NEW)
    assert not record_dir(repo, prod.RUN).exists()
    return repo


def _land(root, route: str) -> dict:
    params = {
        "script_path": prod.SCRIPT, "incomplete_chunks": [], "inline_review": dict(prod.REVIEWED),
        "session_id": prod.SELF, "run_id": prod.RUN,
    }
    return ROUTES[route](params, repo_root=root / ".git")


def _landed(root) -> tuple:
    return tuple(prod._git(["show", f"HEAD:{rel}"], root) for rel in (OLD, NEW))


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_without_a_halt_both_files_land(written, route) -> None:
    assert _land(written, route)["committed"] is True
    assert _landed(written) == (EDITED, CREATED)


@pytest.mark.parametrize("halt", [_marker, _unstaged_fire])
@pytest.mark.parametrize("route", sorted(ROUTES))
def test_after_a_halt_the_unrecorded_file_is_named_and_the_printed_call_lands_it(written, route, halt) -> None:
    halt(written)

    out = _land(written, route)

    assert out["unlanded_paths"] == [OLD], out
    assert prod._git(["show", f"HEAD:{OLD}"], written) == SEED
    assert ((written / OLD).read_text(encoding="utf-8"), (written / NEW).read_text(encoding="utf-8")) == (EDITED, CREATED)
    text = out.get("unlanded_remedy") or out["error"]
    assert all(line in text for line in (f"- {OLD}:2: b = 2", f"+ {OLD}:2: b = 3", f"+ {OLD}:3: c = 4")), text

    call = json.loads(re.search(r"dispatch\.restore_evicted '(\{.*\})'", text).group(1))
    assert call["hand_edit_paths"] == [OLD]
    restore_evicted_op._handler(call, repo_root=written)

    assert _land(written, route)["committed"] is True
    assert _landed(written) == (EDITED, CREATED)
