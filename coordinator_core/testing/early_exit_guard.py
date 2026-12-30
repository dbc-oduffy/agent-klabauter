"""A pytest session ended by ``os._exit(0)`` inside a test exits non-zero.

Code under test (a warm server's eviction, a hook's exit) may call ``os._exit(0)`` in the pytest process. That ends
the session with no summary and exit code 0, which a suite wrapper or merge gate reads as a pass.
"""

from __future__ import annotations

import os
import threading
import traceback

EXIT_CODE = 70

#: The real ``os._exit``, kept on the replacement itself: a session may drop and re-import this module.
_ATTR = "_early_exit_real"


def installed() -> bool:
    return hasattr(os._exit, _ATTR)


def install(config=None) -> None:
    """Make a zero ``os._exit`` from this process exit ``EXIT_CODE`` and name the running test and the caller; forked children keep the real one."""
    if installed():
        return
    real, pid = os._exit, os.getpid()

    def guarded(status: int) -> None:
        if status == 0 and os.getpid() == pid:
            status = EXIT_CODE
            try:
                capture = config.pluginmanager.getplugin("capturemanager") if config is not None else None
                if capture is not None:
                    capture.suspend_global_capture(in_=False)
                test = os.environ.get("PYTEST_CURRENT_TEST", "no test running")
                # The caller is often a thread an earlier test left running, so the running test alone misleads.
                stack = "".join(traceback.format_stack(limit=8)[:-1])
                os.write(2, (f"\n[early-exit] os._exit(0) ended the pytest session before it finished: {test}\n"
                             f"called from thread {threading.current_thread().name!r}:\n{stack}").encode())
            except Exception:  # noqa: BLE001 -- the exit code is the contract, the message is best effort
                pass
        real(status)

    setattr(guarded, _ATTR, real)
    os._exit = guarded


def uninstall() -> None:
    os._exit = getattr(os._exit, _ATTR, os._exit)
