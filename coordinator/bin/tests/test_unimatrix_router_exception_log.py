"""The router log records uncaught and delivery-stage exceptions with class, errno, filename and traceback, size-bounded."""
import asyncio
import importlib.util
import sys
import threading
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_exc_log", BIN / "unimatrix-peer-router.py")
router = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = router
_spec.loader.exec_module(router)

GONE = "/definitely/gone/dir"


def _router(tmp_path):
    return router.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state", endpoint_dir=tmp_path)


def _log(r):
    return Path(r.log_path).read_text(encoding="utf-8")


class _Reader:
    async def readline(self):
        return b'{"op": "x"}\n'


class _Writer:
    def __init__(self):
        self.data = b""

    def write(self, b):
        self.data += b

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass

    def is_closing(self):
        return False

    def get_extra_info(self, *a, **k):
        return None


def test_delivery_stage_filenotfound_is_logged_with_errno_filename_traceback(tmp_path):
    r = _router(tmp_path)
    Path(r.state_dir).mkdir(parents=True, exist_ok=True)

    async def boom(req):
        open(GONE + "/x")

    r._dispatch = boom
    writer = _Writer()
    asyncio.run(r._serve_ctl(_Reader(), writer))
    text = _log(r)
    assert "EXC ctl-request FileNotFoundError errno=2 filename=" + GONE + "/x" in text
    assert "Traceback (most recent call last)" in text
    assert "boom" in text
    assert b"bad request" in writer.data  # the sender's reply text is unchanged


def test_loop_handler_records_uncaught_task_exception(tmp_path):
    r = _router(tmp_path)
    Path(r.state_dir).mkdir(parents=True, exist_ok=True)

    async def main():
        asyncio.get_running_loop().set_exception_handler(r.loop_exception_handler)

        async def bad():
            raise FileNotFoundError(2, "No such file or directory", GONE)

        t = asyncio.create_task(bad())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        t = None  # an unretrieved task exception is reported when the task is collected
        import gc
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(main())
    text = _log(r)
    assert "EXC loop FileNotFoundError errno=2 filename=" + GONE in text
    assert "Traceback (most recent call last)" in text


def test_loop_handler_leaves_emfile_on_the_alarm_path(tmp_path):
    r = _router(tmp_path)
    Path(r.state_dir).mkdir(parents=True, exist_ok=True)
    alarms = []
    r.fd_budget.alarm = alarms.append
    exc = OSError(router.errno.EMFILE, "Too many open files")
    r.loop_exception_handler(None, {"exception": exc, "message": "accept"})
    assert alarms == [exc]
    assert "EXC" not in (_log(r) if Path(r.log_path).exists() else "")


def test_excepthooks_record_sys_and_thread_exceptions(tmp_path, monkeypatch):
    r = _router(tmp_path)
    Path(r.state_dir).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "excepthook", lambda *a: None)
    monkeypatch.setattr(threading, "excepthook", lambda a: None)
    r.install_excepthooks()
    try:
        raise FileNotFoundError(2, "No such file or directory", GONE)
    except FileNotFoundError as e:
        sys.excepthook(type(e), e, e.__traceback__)

    def worker():
        raise FileNotFoundError(2, "No such file or directory", GONE + "2")

    th = threading.Thread(target=worker, name="w1")
    th.start()
    th.join()
    text = _log(r)
    assert "EXC sys.excepthook FileNotFoundError errno=2 filename=" + GONE in text
    assert "EXC threading.excepthook FileNotFoundError errno=2 filename=" + GONE + "2" in text


def test_log_rotates_one_generation_and_stays_best_effort(tmp_path, monkeypatch):
    r = _router(tmp_path)
    Path(r.state_dir).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(router, "ROUTER_LOG_MAX_BYTES", 200)
    for i in range(30):
        r.log("line", i, "x" * 20)
    assert Path(r.log_path + ".1").exists()
    assert Path(r.log_path).stat().st_size < 400
    r.log_path = str(tmp_path / "missing-dir" / "r.log")
    r.log("no raise")
    r.log_exception("w", ValueError("x"))
