"""The same ask submitted again must not hand out a second start of a run whose start is taken."""
import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool.tests.test_native_handoff_watch import _fires  # noqa: F401
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks.tests.test_handoff_start import (
    SID, _owner_start, _sweep, ask_contract, private, ready, repo,  # noqa: F401
)
from coordinator_core.hooks.tests.test_submit_engine_ask_sizing_defers_emit import _payload
from coordinator_core.ops.dispatch_emit import handoff_start
from coordinator_core.ops.dispatch_emit.tests.test_mint_only_seam import REL
from coordinator_core.session.caller_env import bind_caller_env


def _again(repo, run_id, session=SID):
    """(what the second submission may run, the whole answer)."""
    payload = {**_payload(repo, REL), "tool_use_id": "toolu_2", "session_id": session}
    with bind_caller_env({}):
        answer = hook._handler(payload, repo_root=repo)
    out = answer["hookSpecificOutput"]
    script = (out.get("updatedInput") or {}).get("scriptPath") or ""
    starts = out.get("permissionDecision") == "allow" and script and not Path(script).name.startswith("minted-notice-")
    return bool(starts and run_id in (script + Path(script).read_text(encoding="utf-8"))), json.dumps(answer)[:900]


@pytest.mark.parametrize("taken", ["recovery", "fired", "owner", "nobody"])
def test_a_second_submission_gives_no_second_start(repo, ready, taken):
    seen = []
    if taken == "recovery":
        _sweep(repo, lambda *a: seen.append(_again(repo, ready)) or {"fire_id": "x", "state": "running"})
    elif taken == "fired":
        assert _sweep(repo, lambda *a: {"fire_id": "x", "state": "running"})["refired"] == 1
        seen.append(_again(repo, ready))
    elif taken == "owner":
        assert _owner_start(repo, ready)["ok"]
        seen.append(_again(repo, ready))
    else:
        seen.append(_again(repo, ready))
    state = handoff_start.recovery(ask_contract.record_dir(repo, ready))
    (starts, answer), = seen
    print("ANSWER", taken, starts, answer, state)
    if taken == "nobody":
        return
    assert not starts, answer
