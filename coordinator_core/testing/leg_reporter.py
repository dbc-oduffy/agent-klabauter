"""pytest plugin for the reverify test leg: one JSON line per event, appended as it happens.

`--junitxml` is written only at pytest's exit, so a leg killed at its deadline loses every result.
This reporter flushes each event as it occurs, so the parent credits every test that finished.
Inert unless `TEST_LEG_RESULTS` names a file.

Lines: `{"k":"collected","ids":[...]}`, `{"k":"start","id","t"}`, `{"k":"done","id","outcome","dur","msg"}`
(`dur` sums setup, call and teardown; `outcome` is passed, failed or skipped), and
`{"k":"missing","ids":[...]}` naming the requested node ids, as handed, that match no collected test.
"""
from __future__ import annotations

import functools
import json
import os
import time

RESULTS_ENV = "TEST_LEG_RESULTS"

_out = None
_state: dict[str, dict] = {}
_seen: list[str] = []
_uncollected: list[str] = []
_refused: list[str] = []
_session = None


def _emit(rec: dict) -> None:
    if _out is not None:
        _out.write(json.dumps(rec) + "\n")
        _out.flush()


@functools.lru_cache(maxsize=None)
def _real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _at(base, node: str) -> tuple[str, str]:
    """`(real path, name after the first "::")` of `node`, its path read from `base`."""
    path, _, name = str(node).replace("\\", "/").partition("::")
    return _real(os.path.join(str(base), path)), name


def _missing(session) -> list[str]:
    """The requested ids pytest collected nothing for. pytest folds `T::gone T` into `T` without a word, so its
    exit code never says so. A file whose collection failed or was skipped answers for none of its ids."""
    config = session.config
    if config.pluginmanager.hasplugin("dsession"):
        return []
    here = config.invocation_params.dir
    asked = {a: _at(here, a) for a in map(str, config.args) if "::" in a}
    if _refused:
        gone = {_at(here, a) for a in _refused}
        return [a for a, key in asked.items() if key in gone]
    held: dict[str, list[str]] = {}
    for node in _seen if asked else ():
        path, name = _at(config.rootpath, node)
        held.setdefault(path, []).append(name)
    unread = {_at(config.rootpath, n)[0] for n in _uncollected}

    def found(path: str, name: str) -> bool:
        # Trap: an id cut inside its parameters by a shell space still names its function's cases.
        cut = "[" in name and not name.endswith("]")
        return any(n == name or n.startswith((name + "[", name + "::")) or (cut and n.startswith(name))
                   for n in held.get(path, ()))

    return [a for a, (path, name) in asked.items()
            if not found(path, name) and not any(path == u or path.startswith(u + os.sep) for u in unread)]


def pytest_sessionstart(session) -> None:
    global _session
    _session = session


def pytest_itemcollected(item) -> None:
    _seen.append(item.nodeid)


def pytest_collection_finish(session) -> None:
    missing = _missing(session)
    if missing:
        _emit({"k": "missing", "ids": missing})


def pytest_collectreport(report) -> None:
    if not report.passed:
        _uncollected.append(report.nodeid)
    # Trap: pytest raises its "not found" usage error right after this report and forgets the list.
    _refused.extend(str(arg) for arg, _ in getattr(_session, "_notfound", None) or () if not report.nodeid)


def pytest_configure(config) -> None:
    global _out
    path = os.environ.get(RESULTS_ENV)
    _out = open(path, "a", encoding="utf-8") if path else None
    _state.clear()
    _seen.clear()
    _uncollected.clear()
    _refused.clear()


def pytest_unconfigure(config) -> None:
    global _out
    if _out is not None:
        _out.close()
        _out = None


def pytest_collection_modifyitems(items) -> None:
    _emit({"k": "collected", "ids": [i.nodeid for i in items]})


def pytest_runtest_logstart(nodeid, location) -> None:
    _emit({"k": "start", "id": nodeid, "t": time.time()})


def pytest_runtest_logreport(report) -> None:
    st = _state.setdefault(report.nodeid, {"dur": 0.0, "outcome": "passed", "msg": ""})
    st["dur"] += float(getattr(report, "duration", 0.0) or 0.0)
    if report.failed:
        st["outcome"] = "failed"
        crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
        st["msg"] = st["msg"] or str(getattr(crash, "message", "") or report.longreprtext[-300:])
    elif report.skipped and st["outcome"] == "passed":
        st["outcome"] = "skipped"
    if report.when == "teardown":
        done = _state.pop(report.nodeid)
        _emit({"k": "done", "id": report.nodeid, "outcome": done["outcome"], "dur": round(done["dur"], 4),
               "msg": done["msg"]})
