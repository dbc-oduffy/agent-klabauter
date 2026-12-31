"""The sweep's last write after a launch attempt must not be lost to a short lock wait."""
import time

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.hooks.tests.test_handoff_start import (  # noqa: F401
    ask_contract, ordinary, private, ready, repo, _sweep,
)
from coordinator_core.ops.dispatch_emit import handoff_start


@pytest.mark.parametrize("failed", [False, True])
def test_a_busy_lock_after_the_launch_leaves_no_stuck_reservation(repo, ordinary, failed):
    import threading

    rd = ask_contract.record_dir(repo, ordinary)
    taken, threads = threading.Event(), []

    def holder():
        with ask_contract.run_stage_section(rd):
            taken.set()
            time.sleep(0.4)

    def fire(*args):
        t = threading.Thread(target=holder)
        threads.append(t)
        t.start()
        taken.wait(2)
        if failed:
            raise OSError("fixture")
        return {"state": "running", "fire_id": "first"}

    try:
        _sweep(repo, fire)
    except Exception as exc:  # noqa: BLE001
        print("RAISED", type(exc).__name__, exc)
    for t in threads:
        t.join()
    state = handoff_start.recovery(rd)
    if failed:
        assert state.get("starting") != "recovery" and state.get("fire_failed"), str(state)
    else:
        assert state.get("fired") == "first", str(state)
