import asyncio
import contextlib
import importlib.util
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _proc():
    spec = importlib.util.spec_from_file_location("codex_batch_liveness", BIN / "unimatrix-liveness.py")
    facade = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(facade)
    return facade._proc()


@pytest.mark.spawns_process
@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="POSIX holder survey")
def test_one_real_process_survey_for_fifty_held_threads(tmp_path, monkeypatch):
    import fcntl

    proc = _proc()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    lock_dir = tmp_path / "thread-writer-locks"
    lock_dir.mkdir()
    binary = shutil.which("node")
    if binary is None:
        pytest.skip("fixture uses the supported Codex Node launcher shape")
    script = tmp_path / "codex.js"
    script.write_text("process.stdout.write('ready\\n'); process.stdin.resume();")
    # The daemon is a native `codex` image, not a second node: a test file may start node once.
    daemon = tmp_path / "codex"
    daemon.symlink_to(sys.executable)
    daemon_code = "import sys; print('ready', flush=True); sys.stdin.read()"
    holders = [(range(49), [binary, str(script), "tui"]), ([49], [str(daemon), "-c", daemon_code, "app-server"])]
    rows = {str(i): {"vendor": "codex", "target": str(i)} for i in range(52)}
    survey_name = "_mac_lock_holders" if sys.platform == "darwin" else "_linux_lock_holders"
    survey = getattr(proc, survey_name)
    calls = []

    def counted(paths):
        calls.append(len(paths))
        return survey(paths)

    monkeypatch.setattr(proc, survey_name, counted)
    with contextlib.ExitStack() as cleanup:
        for targets, argv in holders:
            files = []
            for target in targets:
                f = (lock_dir / f"{target}.lock").open("wb")
                fcntl.flock(f, fcntl.LOCK_EX)
                files.append(f)
            child = subprocess.Popen(argv, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, pass_fds=tuple(f.fileno() for f in files))
            for f in files:
                f.close()
            cleanup.callback(child.wait)
            cleanup.callback(child.kill)
            assert child.stdout.readline() == b"ready\n"
        (lock_dir / "50.lock").touch()
        start = time.process_time()
        old = {k: proc.codex_holder_live(v) for k, v in rows.items()}
        old_ms = (time.process_time() - start) * 1000
        assert old == {str(i): i < 49 for i in range(52)}
        assert calls == [1] * 50
        calls.clear()
        start = time.process_time()
        assert proc.codex_holders_live(rows) == old
        print(f"50 individual surveys {old_ms:.2f} ms CPU, batched {(time.process_time() - start) * 1000:.2f} ms CPU")
        assert calls == [50]
        child.kill()
        child.wait()
        calls.clear()
        assert proc.codex_holders_live({"daemon": rows["49"], "missing": rows["51"]}) == {
            "daemon": False, "missing": False}
        assert not calls


def test_single_unknown_and_stale_sets_need_no_survey(tmp_path, monkeypatch):
    proc = _proc()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    def fail(paths):
        pytest.fail(f"unexpected survey for {paths}")

    monkeypatch.setattr(proc, "_linux_lock_holders", fail)
    monkeypatch.setattr(proc, "_mac_lock_holders", fail)
    rows = {"unknown": {}, "stale": {"vendor": "codex", "target": "missing"}}
    assert proc.codex_holders_live(rows) == {"unknown": None, "stale": False}
    assert proc.codex_holders_live({}) == {}
    assert proc.codex_holders_live({"unknown": {}}) == {"unknown": None}

def test_router_maintenance_and_readiness_use_operation_scoped_holder_results(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("codex_batch_router", BIN / "unimatrix-peer-router.py")
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    peers = [{"name": n, "vendor": "codex", "target": n} for n in ("a", "b", "child", "discovered")]
    metadata = {p["target"]: {"source": "cli", "thread_source": "user"} for p in peers}
    monkeypatch.setattr(router, "codex_thread_metadata", lambda *_: metadata)
    hub = router.Router(peers, sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state")
    hub.discovered.add("discovered")
    calls = []

    def holders(rows):
        calls.append(set(rows))
        return {n: n != "b" for n in rows}

    monkeypatch.setattr(router._liveness(), "codex_holders_live", holders)
    metadata.pop("child")
    assert hub.peer_readiness() == {"a": True, "b": False, "child": False, "discovered": True}
    asyncio.run(hub._drop_dead_holders())
    assert hub.dead_holders == {"b"}
    assert calls == [{"a", "b", "discovered"}, {"a", "b", "child"}]
