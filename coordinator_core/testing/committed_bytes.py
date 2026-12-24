"""What a test leg's child read, and named files served to it at other bytes than the working tree's.

Loaded by file path in the leg's interpreter, which may belong to another repo: standard library only.
A served file is served to imports and to `open`/`io.open`/`Path.read_*` in that process. A Python process it starts
reads the working tree; the report says that one was started. `os.stat` and `exists` still see the working tree.
"""
import atexit
import builtins
import importlib.machinery
import importlib.util
import io
import json
import linecache
import os
import sys

PLUGIN_FILE = os.path.abspath(__file__)
#: Suffix, after the leg's id file, of `{"root", "report", "served": {path: file holding its bytes, or null for absent}}`.
PLAN_SUFFIX = ".bytes.json"


def _key(path):
    return os.path.normcase(os.path.realpath(path))


def _read(path):
    with io.open(path, "rb") as handle:
        return handle.read()


class _Loader(importlib.machinery.SourceFileLoader):
    def __init__(self, name, path, data):
        super().__init__(name, path)
        self._data = data

    def get_data(self, path):
        return self._data if path == self.path else super().get_data(path)

    def path_stats(self, path):
        raise OSError("no bytecode cache: the source is not the file on disk")


class _Finder:
    def __init__(self, served):
        self._served = served

    def find_spec(self, name, path=None, target=None):
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        origin = getattr(spec, "origin", None)
        if not origin or _key(origin) not in self._served:
            return None
        held = self._served[_key(origin)]
        if held is None:
            raise ModuleNotFoundError(f"No module named {name!r} (not committed: {origin})", name=name)
        return importlib.util.spec_from_file_location(
            name, origin, loader=_Loader(name, origin, _read(held)),
            submodule_search_locations=spec.submodule_search_locations)

    def pytest_load_initial_conftests(self):
        """trap: pytest puts its assertion-rewriting hook first and would read a served test module from disk."""
        sys.meta_path.remove(self)
        sys.meta_path.insert(0, self)


def _serve_reads(served):
    real = io.open
    names = {os.path.basename(p) for p in served}

    def opened(file, mode="r", *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and not set(mode) & set("wax+"):
            text = os.fspath(file)
            if isinstance(text, str) and os.path.normcase(os.path.basename(text)) in names and _key(text) in served:
                held = served[_key(text)]
                if held is None:
                    raise FileNotFoundError(2, "No such file or directory (not committed)", text)
                file = held
        return real(file, mode, *args, **kwargs)

    io.open = builtins.open = opened


#: Loaded by `multiprocessing` only when it starts a fresh interpreter, which raises no `subprocess.Popen` event.
_FRESH_INTERPRETER = tuple(f"multiprocessing.popen_{kind}" for kind in ("spawn_posix", "forkserver", "spawn_win32"))
_STARTS = ("subprocess.Popen", "os.posix_spawn", "os.exec", "os.system")


def _report_reads(root, report):
    seen, python = set(), []

    def audit(event, args):
        if event == "open" and isinstance(args[0], str):
            seen.add(args[0])
        elif event in _STARTS and not python:
            argv = args[1] if len(args) > 1 and isinstance(args[1], (list, tuple)) else args[1:2]
            if "python" in " ".join(os.fsdecode(a) if isinstance(a, bytes) else str(a)
                                    for a in (args[0], *argv)).lower():
                python.append(True)

    start = os.getcwd()
    owner = os.getpid()

    def write():
        if os.getpid() != owner:
            return
        files = seen | {f for m in list(sys.modules.values()) if isinstance(f := getattr(m, "__file__", None), str)}
        inside = _key(root) + os.sep
        paths = {os.path.realpath(os.path.join(start, f)) for f in files if not f.endswith((".pyc", ".pyo"))}
        read = sorted(p[len(inside):].replace(os.sep, "/") for p in paths if os.path.normcase(p).startswith(inside))
        with io.open(report, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "read": read, "python": bool(python) or any(m in sys.modules for m in _FRESH_INTERPRETER)}) + "\n")

    atexit.register(write)
    sys.addaudithook(audit)


def install(id_file):
    """Apply the plan beside `id_file`; the pytest plugins to run with, none when it serves nothing."""
    try:
        plan = json.loads(_read(id_file + PLAN_SUFFIX))
    except FileNotFoundError:
        return []
    _report_reads(plan["root"], plan["report"])
    if not plan["served"]:
        return []
    served = {_key(p): held for p, held in plan["served"].items()}
    finder = _Finder(served)
    sys.meta_path.insert(0, finder)
    _serve_reads(served)
    lines = linecache.getlines
    linecache.getlines = lambda filename, module_globals=None: (
        _read(served[_key(filename)]).decode("utf-8", "replace").splitlines(True) if served.get(_key(filename))
        else lines(filename, module_globals))
    return [finder]
