"""Run publisher code from a pinned commit while the process stays in the live checkout.

`activate(root, sha)` makes every import, read, existence test and listing under `coordinator/`,
`coordinator_core/`, `pyproject.toml` and `setup/*-thin-tests.txt` of `root` answer from the
commit's git objects. A path the commit lacks reads as absent; the checkout is never a fallback.
`__file__` stays the checkout path. `__pycache__` and files this round writes stay live. Python
children of a pinned process stay pinned unless they are a warm engine or judge another tree.
Stdlib only: the doors load this from git before any engine import.
"""

from __future__ import annotations

import atexit
import builtins
import errno
import functools
import hashlib
import importlib.machinery
import importlib.util
import io
import marshal
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import tokenize
import types
from pathlib import Path

LOADER_REL = "coordinator/bin/lib/pinned_source.py"
_ENV_VAR = "COORDINATOR_PINNED_SOURCE"
_STATE_ATTR = "_coordinator_pinned_source"
_HOOK_ATTR = "_coordinator_pinned_source_audit"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TREE_ROOTS = ("coordinator", "coordinator_core", "pyproject.toml", "setup")
_PINNED_DIRS = ("coordinator", "coordinator_core")
_THIN_TESTS_RE = re.compile(r"setup/[^/]*-thin-tests\.txt")
# Top-level packages the pin owns, and the root-relative directory each sits in.
_PREFIXES = {"coordinator_core": "", "coordinator": "", "percolate": "coordinator/lib"}
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_PYTHON_RE = re.compile(r"python(w|\d+(\.\d+)?)?(\.exe)?", re.IGNORECASE)
_PYC_MIN_AGE_SECS = 2

_guard = threading.local()

_real_open = io.open
_real_stat = os.stat
_real_lstat = os.lstat
_real_listdir = os.listdir
_real_scandir = os.scandir
_REAL_PATH = {n: getattr(os.path, n) for n in ("exists", "isfile", "isdir", "lexists")}


class PinnedSourceError(RuntimeError):
    """The pin cannot be made or a read would leave it; the message names the cause."""


class _ReadRefused(PinnedSourceError, OSError):
    """An unpatched read route reached a file whose bytes differ from the pin."""


def load_from_git(root, sha) -> types.ModuleType:
    """Load this module out of commit `sha` of `root`. Self-contained: each door inlines a copy."""
    import subprocess
    import sys
    import types

    path = str(root) + "/coordinator/bin/lib/pinned_source.py"
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), "cat-file", "blob", f"{sha}:coordinator/bin/lib/pinned_source.py"],
        capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"cannot load pinned_source from {sha}: {proc.stderr.decode(errors='replace').strip()}")
    module = types.ModuleType("pinned_source")
    module.__file__ = path
    sys.modules["pinned_source"] = module
    exec(compile(proc.stdout, path, "exec"), module.__dict__)
    return module


def _git(root, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args], capture_output=True, creationflags=_NO_WINDOW
    )


def code_commit(root, sha: str) -> str:
    """The commit that supplies publisher code for a round publishing `sha`: `sha` when it holds
    this loader, else the checkout's HEAD (named on stderr). A foreign repo's `sha` reads as HEAD."""
    if _git(root, "cat-file", "-e", f"{sha}:{LOADER_REL}").returncode == 0:
        return sha
    head = _git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if head.returncode != 0:
        raise PinnedSourceError(f"cannot read HEAD of {root}: {head.stderr.decode(errors='replace').strip()}")
    resolved = head.stdout.decode().strip()
    print(f"{sha[:12]} has no {LOADER_REL}; publisher code comes from HEAD {resolved}", file=sys.stderr)
    return resolved


class _quiet:
    """Marks this thread's own live reads, so the audit hook lets them through."""

    def __enter__(self) -> None:
        self._was = getattr(_guard, "on", False)
        _guard.on = True

    def __exit__(self, *_exc) -> None:
        _guard.on = self._was


def _key(path: str) -> str:
    return os.path.normcase(path)


def _is_pinned_rel(rel: str) -> bool:
    if rel.partition("/")[0] in _PINNED_DIRS:
        return True
    return rel == "pyproject.toml" or _THIN_TESTS_RE.fullmatch(rel) is not None


def _missing(path) -> FileNotFoundError:
    return FileNotFoundError(errno.ENOENT, "not in the pinned commit", os.fspath(path))


class Pin:
    """One activated commit: `root` (the checkout) and `sha`."""

    def __init__(self, root: Path, sha: str) -> None:
        self.root = Path(os.path.abspath(root))
        self.sha = sha
        forms = {str(self.root), os.path.realpath(self.root)}
        self._prefixes = [(_key(f.rstrip("\\/") + os.sep), len(f.rstrip("\\/")) + 1) for f in forms]
        listing = _git(self.root, "ls-tree", "-r", "-z", sha, "--", *_TREE_ROOTS)
        if listing.returncode != 0:
            raise PinnedSourceError(f"cannot list {sha} in {root}: {listing.stderr.decode(errors='replace').strip()}")
        self.blobs: dict[str, str] = {}
        self.children: dict[str, set[str]] = {}
        for record in listing.stdout.decode("utf-8", "surrogateescape").split("\0"):
            meta, _, rel = record.partition("\t")
            kind, _, blob = meta.partition(" ")[2].partition(" ")
            if kind != "blob" or not _is_pinned_rel(rel):
                continue
            self.blobs[rel] = blob
            directory, _, name = rel.rpartition("/")
            while directory:
                names = self.children.get(directory)
                if names is not None:  # a known directory is already linked to its parents
                    names.add(name)
                    break
                self.children[directory] = {name}
                directory, _, name = directory.rpartition("/")
        if not self.blobs:
            raise PinnedSourceError(f"no publisher code at {sha} in {root}")
        self.written: set[str] = set()
        self.scratch: Path | None = None
        self.owns_scratch = False
        self._clean: dict[str, tuple[int, int]] = {}
        self._fetched: dict[str, bytes] = {}
        self._batch: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self.restore: tuple = ()

    # -- paths ----------------------------------------------------------------

    def rel(self, path) -> str | None:
        """The root-relative pinned location `path` names, or None when it is not under the pin."""
        if isinstance(path, int):
            return None
        try:
            full = os.path.abspath(os.fsdecode(path))
        except (TypeError, ValueError, OSError):
            return None
        folded = _key(full)
        for prefix, length in self._prefixes:
            if folded.startswith(prefix):
                rel = full[length:].replace("\\", "/")
                return rel if _is_pinned_rel(rel) else None
        return None

    def live(self, rel: str) -> bool:
        return rel in self.written or "__pycache__" in rel.split("/")

    def under_root(self, path: str) -> bool:
        folded = _key(os.path.abspath(path).rstrip("\\/") + os.sep)
        return any(folded.startswith(prefix) for prefix, _ in self._prefixes)

    def path_of(self, rel: str) -> str:
        return os.path.join(str(self.root), *rel.split("/"))

    # -- bytes ----------------------------------------------------------------

    def _blob_id(self, data: bytes, like: str) -> str:
        algorithm = hashlib.sha256 if len(like) == 64 else hashlib.sha1
        return algorithm(b"blob %d\0" % len(data) + data).hexdigest()

    def source(self, rel: str) -> tuple[bytes, os.stat_result | None]:
        """(pinned bytes, the checkout file's stat when those bytes came from it, else None)."""
        blob = self.blobs[rel]
        with _quiet():
            try:
                with _real_open(self.path_of(rel), "rb") as handle:
                    before = os.fstat(handle.fileno())
                    data = handle.read()
            except OSError:
                before = data = None
        if data is not None:
            for candidate in (data, data.replace(b"\r\n", b"\n")):
                if self._blob_id(candidate, blob) == blob:
                    self._clean[rel] = (before.st_mtime_ns, before.st_size)
                    return candidate, before
        if rel not in self._fetched:
            self._fetched[rel] = self._cat(blob)
        return self._fetched[rel], None

    def _cat(self, blob: str) -> bytes:
        with self._lock, _quiet():
            if self._batch is None or self._batch.poll() is not None:
                self._batch = subprocess.Popen(
                    ["git", "--no-optional-locks", "-C", str(self.root), "cat-file", "--batch"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=_NO_WINDOW,
                )
            self._batch.stdin.write(blob.encode() + b"\n")
            self._batch.stdin.flush()
            header = self._batch.stdout.readline().split()
            if len(header) != 3:
                raise PinnedSourceError(f"blob {blob} of {self.sha} is not readable in {self.root}")
            size = int(header[2])
            return self._batch.stdout.read(size + 1)[:size]

    def close(self) -> None:
        if self._batch is not None:
            try:
                self._batch.stdin.close()
                self._batch.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                self._batch.kill()
            self._batch.stdout.close()
            self._batch = None
        self.remove_scratch()

    def remove_scratch(self) -> None:
        """Delete the scratch directory when this process made it."""
        if self.owns_scratch and self.scratch is not None:
            shutil.rmtree(self.scratch, ignore_errors=True)

    # -- metadata -------------------------------------------------------------

    def stat(self, rel: str, path, real, kwargs) -> os.stat_result:
        if rel in self.blobs:
            try:
                found = real(path, **kwargs)
                if self._clean.get(rel) == (found.st_mtime_ns, found.st_size):
                    return found
            except OSError:
                found = None
            data, live = self.source(rel)
            if live is not None and found is not None:
                return found
            return os.stat_result((stat.S_IFREG | 0o644, 0, 0, 1, 0, 0, len(data), 0, 0, 0))
        if rel in self.children:
            try:
                found = real(path, **kwargs)
                if stat.S_ISDIR(found.st_mode):
                    return found
            except OSError:
                pass
            return os.stat_result((stat.S_IFDIR | 0o755, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        raise _missing(path)

    def listing(self, rel: str, path) -> list[str]:
        if rel in self.blobs:
            raise NotADirectoryError(errno.ENOTDIR, "not a directory", os.fspath(path))
        names = set(self.children.get(rel, ()))
        prefix = rel + "/"
        names.update(w[len(prefix):] for w in self.written if w.startswith(prefix) and "/" not in w[len(prefix):])
        if _REAL_PATH["isdir"](os.path.join(self.path_of(rel), "__pycache__")):
            names.add("__pycache__")
        if not names and rel not in self.children and not self.live(rel):
            raise _missing(path)
        return sorted(names)


def active() -> Pin | None:
    """The pin in force in this process, shared by every load of this module."""
    return getattr(sys, _STATE_ATTR, None)


def _require() -> Pin:
    pin = active()
    if pin is None:
        raise PinnedSourceError("no pinned source is active")
    return pin


def read_bytes(rel: str) -> bytes:
    """The pinned bytes of root-relative `rel`; FileNotFoundError when the commit lacks it.
    Speculative: no production caller; repo code reads the pin through the patched openers."""
    pin = _require()
    rel = rel.replace("\\", "/")
    if rel not in pin.blobs:
        raise _missing(rel)
    return pin.source(rel)[0]


def list_paths(prefix: str) -> list[str]:
    """Every pinned file at or under root-relative `prefix` ("" for all), sorted.
    Speculative: no production caller; repo code lists the pin through the patched listings."""
    base = prefix.replace("\\", "/").strip("/")
    return sorted(r for r in _require().blobs if not base or r == base or r.startswith(base + "/"))


# -- imports -------------------------------------------------------------------


class _PinnedFinder:
    """First on `sys.meta_path`: answers an import that would resolve under the pinned root."""

    def find_spec(self, fullname, path=None, target=None) -> importlib.machinery.ModuleSpec | None:
        pin = active()
        if pin is None:
            return None
        top, leaf = fullname.split(".", 1)[0], fullname.rpartition(".")[2]
        owned = top in _PREFIXES
        if not owned and (top in sys.stdlib_module_names or top in sys.builtin_module_names):
            return None
        entries = sys.path if path is None else path
        portions: list[str] = []
        under = untracked = False
        for entry in list(entries):
            if not isinstance(entry, str):
                continue
            base = os.path.abspath(entry or os.getcwd())
            directory = os.path.join(base, leaf)
            if path is None and top == "percolate" and pin.under_root(base):
                if not pin.rel(directory) or not directory.replace("\\", "/").endswith(_PREFIXES[top] + "/" + leaf):
                    continue
            rel = pin.rel(directory) if pin.under_root(base) else None
            if rel is None:
                if self._external(directory):
                    return None
                if _REAL_PATH["isdir"](directory):
                    portions.append(directory)
                continue
            under = True
            if f"{rel}/__init__.py" in pin.blobs:
                return self._spec(fullname, f"{directory}{os.sep}__init__.py", directory)
            if f"{rel}.py" in pin.blobs:
                return self._spec(fullname, directory + ".py", None)
            if rel in pin.children:
                portions.append(directory)
                continue
            if any(_REAL_PATH["isfile"](directory + s) for s in (".py", os.sep + "__init__.py")):
                untracked = True
        if portions and under:
            spec = importlib.machinery.ModuleSpec(fullname, None, is_package=True)
            spec.submodule_search_locations = portions
            return spec
        if untracked or (owned and under):
            raise ModuleNotFoundError(
                f"No module named {fullname!r} in the pinned commit {pin.sha[:12]}", name=fullname
            )
        return None

    @staticmethod
    def _external(directory: str) -> bool:
        """True when a tree outside the pin provides a module or regular package at `directory`."""
        suffixes = importlib.machinery.all_suffixes()
        isfile = _REAL_PATH["isfile"]
        return any(isfile(directory + s) or isfile(os.path.join(directory, "__init__" + s)) for s in suffixes)

    @staticmethod
    def _spec(fullname: str, path: str, directory: str | None) -> importlib.machinery.ModuleSpec | None:
        return importlib.util.spec_from_file_location(
            fullname, path, loader=importlib.machinery.SourceFileLoader(fullname, path),
            submodule_search_locations=None if directory is None else [directory],
        )


def _pinned_rel(path) -> tuple[Pin, str] | None:
    """(pin, rel) when `path` must answer from the pin; None for a live path."""
    pin = active()
    if pin is None or getattr(_guard, "on", False):
        return None
    rel = pin.rel(path)
    if rel is None or pin.live(rel):
        return None
    return pin, rel


def _cached_code(pin: Pin, path: str, live: os.stat_result) -> tuple[types.CodeType | None, str | None]:
    """(code from a `.pyc` trustworthy for `live`, or None; the cache path to write)."""
    try:
        cache = importlib.util.cache_from_source(path)
    except NotImplementedError:
        return None, None
    try:
        with _quiet(), _real_open(cache, "rb") as handle:
            age = os.fstat(handle.fileno()).st_mtime - live.st_mtime
            data = handle.read()
    except OSError:
        return None, cache
    header = (
        importlib.util.MAGIC_NUMBER + bytes(4)
        + (int(live.st_mtime) & 0xFFFFFFFF).to_bytes(4, "little")
        + (live.st_size & 0xFFFFFFFF).to_bytes(4, "little")
    )
    if data[:16] != header or age < _PYC_MIN_AGE_SECS:
        return None, cache
    try:
        return marshal.loads(data[16:]), cache
    except (EOFError, ValueError, TypeError):
        return None, cache


_real_get_code = importlib.machinery.SourceFileLoader.get_code
_real_get_data = importlib.machinery.SourceFileLoader.get_data


def _get_code(self, fullname) -> types.CodeType | None:
    path = self.get_filename(fullname)
    found = _pinned_rel(path)
    if found is None:
        return _real_get_code(self, fullname)
    pin, rel = found
    if rel not in pin.blobs:
        raise _missing(path)
    data, live = pin.source(rel)
    code = cache = None
    if live is not None:
        code, cache = _cached_code(pin, path, live)
    if code is None:
        code = self.source_to_code(data, path)
        if cache is not None and not sys.dont_write_bytecode:
            self.set_data(cache, (
                importlib.util.MAGIC_NUMBER + bytes(4)
                + (int(live.st_mtime) & 0xFFFFFFFF).to_bytes(4, "little")
                + (live.st_size & 0xFFFFFFFF).to_bytes(4, "little")
                + marshal.dumps(code)
            ))
    return code


def _get_data(self, path) -> bytes:
    found = _pinned_rel(path)
    if found is None:
        return _real_get_data(self, path)
    pin, rel = found
    if rel not in pin.blobs:
        raise _missing(path)
    return pin.source(rel)[0]


# -- reads and metadata ----------------------------------------------------------


def _open(file, mode="r", buffering=-1, encoding=None, errors=None, newline=None, closefd=True, opener=None) -> io.IOBase:
    found = None if set("wax+") & set(mode) else _pinned_rel(file)
    if found is None or found[1] in found[0].children:
        return _real_open(file, mode, buffering, encoding, errors, newline, closefd, opener)
    pin, rel = found
    if rel not in pin.blobs:
        raise _missing(file)
    buffer = io.BytesIO(pin.source(rel)[0])
    buffer.name = os.fspath(file)
    if "b" in mode:
        return buffer
    return io.TextIOWrapper(buffer, io.text_encoding(encoding), errors, newline)


def _stat_through(real) -> types.FunctionType:
    def pinned_stat(path, *args, **kwargs) -> os.stat_result:
        found = None if args or kwargs.get("dir_fd") is not None else _pinned_rel(path)
        if found is None:
            return real(path, *args, **kwargs)
        return found[0].stat(found[1], path, real, kwargs)

    return pinned_stat


def _test_through(name, accepts) -> types.FunctionType:
    real = _REAL_PATH[name]

    def pinned_test(path) -> bool:
        found = _pinned_rel(path)
        if found is None:
            return real(path)
        pin, rel = found
        is_file, is_dir = rel in pin.blobs, rel in pin.children
        return (is_file and "file" in accepts) or (is_dir and "dir" in accepts)

    return pinned_test


def _listdir(path=".") -> list:
    found = _pinned_rel(path)
    if found is None:
        return _real_listdir(path)
    names = found[0].listing(found[1], path)
    return [os.fsencode(n) for n in names] if isinstance(path, bytes) else names


class _Entry:
    """`os.DirEntry` over a pinned listing."""

    def __init__(self, directory, name) -> None:
        self.name = name
        self.path = os.path.join(directory, name)

    def __fspath__(self) -> str | bytes:
        return self.path

    def __repr__(self) -> str:
        return f"<DirEntry {self.name!r}>"

    def stat(self, *, follow_symlinks=True) -> os.stat_result:
        return os.stat(self.path)

    def is_dir(self, *, follow_symlinks=True) -> bool:
        return os.path.isdir(self.path)

    def is_file(self, *, follow_symlinks=True) -> bool:
        return os.path.isfile(self.path)

    def is_symlink(self) -> bool:
        return False

    def is_junction(self) -> bool:
        return False

    def inode(self) -> int:
        return self.stat().st_ino


class _Entries:
    def __init__(self, entries) -> None:
        self._entries = iter(entries)

    def __iter__(self) -> _Entries:
        return self

    def __next__(self) -> _Entry:
        return next(self._entries)

    def __enter__(self) -> _Entries:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self._entries = iter(())


def _scandir(path=".") -> _Entries:
    found = _pinned_rel(path)
    if found is None:
        return _real_scandir(path)
    directory = os.fspath(path)
    names = found[0].listing(found[1], path)
    if isinstance(directory, bytes):
        names = [os.fsencode(n) for n in names]
    return _Entries(_Entry(directory, n) for n in names)


def _record(pin: Pin, path) -> None:
    rel = pin.rel(path)
    if rel is not None:
        pin.written.add(rel)


def _audit(event: str, args) -> None:
    """Refuse a read the patches missed; remember what the round writes."""
    pin = active()
    if pin is None or getattr(_guard, "on", False):
        return
    if event == "os.mkdir":
        _record(pin, args[0])
        return
    if event in ("os.rename", "os.link", "os.symlink"):
        _record(pin, args[1])
        return
    if event != "open":
        return
    path, mode, flags = args
    if isinstance(mode, str):
        writes = bool(set("wax+") & set(mode))
    else:
        writes = bool((flags or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
    if writes:
        _record(pin, path)
        return
    rel = pin.rel(path)
    if rel is None or pin.live(rel) or rel in pin.children:
        return
    if rel not in pin.blobs:
        raise _missing(path)
    with _quiet():
        if pin.source(rel)[1] is None:
            raise _ReadRefused(f"refused a read of {path}: its bytes differ from the pinned commit {pin.sha[:12]}")


# -- children ----------------------------------------------------------------


def _scratch(pin: Pin) -> Path:
    """The round's scratch directory: the pinned loader, the generated runner and `sitecustomize`.

    A child loads the loader from here, once, and starts git only when it pins itself. A child that
    cannot be pinned ends with exit 1: Python itself would report the error and run the checkout."""
    if pin.scratch is not None:
        return pin.scratch
    if LOADER_REL not in pin.blobs:
        raise PinnedSourceError(f"{pin.sha[:12]} has no {LOADER_REL}; its children cannot be pinned")
    parent = None
    if "coordinator_core/temp_layout.py" in pin.blobs:
        spec = importlib.util.spec_from_file_location(
            "_pinned_source_temp_layout", pin.path_of("coordinator_core/temp_layout.py")
        )
        layout = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = layout
        spec.loader.exec_module(layout)
        parent = layout.managed_tempdir()
    scratch = Path(tempfile.mkdtemp(prefix="pinned-source-", dir=parent))
    config = {"root": str(pin.root), "sha": pin.sha, "scratch": str(scratch)}
    loader = scratch / "pinned_source.py"
    loader.write_bytes(pin.source(LOADER_REL)[0])
    load = (
        "import sys, types\n"
        f"_config = {config!r}\n"
        "_module = sys.modules.get('pinned_source')\n"
        "if _module is None:\n"
        "    _module = types.ModuleType('pinned_source')\n"
        f"    _module.__file__ = {pin.path_of(LOADER_REL)!r}\n"
        "    sys.modules['pinned_source'] = _module\n"
        f"    with open({str(loader)!r}, 'rb') as _handle:\n"
        "        exec(compile(_handle.read(), _module.__file__, 'exec'), _module.__dict__)\n"
    )
    start = (
        "try:\n"
        + textwrap.indent(load + "_module._site_start(_config)\n", "    ")
        + "except BaseException:\n"
        "    import os, traceback\n"
        "    traceback.print_exc()\n"
        "    print('refused: this child could not be pinned', file=sys.stderr, flush=True)\n"
        "    os._exit(1)\n"
    )
    (scratch / "site").mkdir()
    (scratch / "site" / "sitecustomize.py").write_text(start, encoding="utf-8")
    (scratch / "run_pinned.py").write_text(
        load + "_module._run_child(_config, sys.argv[1], sys.argv[2:])\n", encoding="utf-8"
    )
    pin.scratch, pin.owns_scratch = scratch, True
    atexit.register(pin.remove_scratch)
    return scratch


def child_argv(script, args=()) -> list[str]:
    """The argv that runs repo `script` in a pinned child; a plain argv when nothing is pinned."""
    pin = active()
    if pin is None:
        return [sys.executable, str(script), *map(str, args)]
    return [sys.executable, str(_scratch(pin) / "run_pinned.py"), str(script), *map(str, args)]


def child_env(env=None) -> dict:
    """A copy of `env` (default `os.environ`) that pins a Python child to the active commit."""
    result = dict(os.environ if env is None else env)
    pin = active()
    if pin is None:
        return result
    site = str(_scratch(pin) / "site")
    others = [p for p in result.get("PYTHONPATH", "").split(os.pathsep) if p and p != site]
    result["PYTHONPATH"] = os.pathsep.join([site, *others])
    result[_ENV_VAR] = site
    return result


def _unpin_env() -> None:
    site = os.environ.pop(_ENV_VAR, None)
    others = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p and p != site]
    if others:
        os.environ["PYTHONPATH"] = os.pathsep.join(others)
    else:
        os.environ.pop("PYTHONPATH", None)


def _script_index(argv) -> int | None:
    """Index of the script operand in an interpreter argv (argv[0] the interpreter), else None."""
    index = 1
    while index < len(argv):
        arg = str(argv[index])
        if arg in ("-c", "-m", "-") or arg.startswith(("-c", "-m")):
            return None
        if arg in ("-W", "-X", "--check-hash-based-pycs"):
            index += 2
        elif arg.startswith("-"):
            index += 1
        else:
            return index
    return None


def _within(path: str, root: str) -> bool:
    full = _key(os.path.realpath(path).rstrip("\\/") + os.sep)
    return full.startswith(_key(os.path.realpath(root).rstrip("\\/") + os.sep))


def _site_start(config: dict) -> None:
    """Body of the generated `sitecustomize`: chain to the one it shadows, then pin or drop."""
    here = Path(config["scratch"], "site").resolve()
    sys.path[:] = [p for p in sys.path if not p or Path(p).resolve() != here]
    shadow = sys.modules.pop("sitecustomize", None)
    try:
        import sitecustomize  # noqa: F401
    except ModuleNotFoundError as exc:
        if exc.name != "sitecustomize":
            sys.excepthook(*sys.exc_info())
    except Exception:  # Python itself reports a broken sitecustomize and carries on
        sys.excepthook(*sys.exc_info())
    if shadow is not None:
        sys.modules.setdefault("sitecustomize", shadow)
    argv = list(sys.orig_argv)
    index = _script_index(argv)
    script = None if index is None else argv[index]
    if script is not None and _key(os.path.abspath(script)) == _key(os.path.join(config["scratch"], "run_pinned.py")):
        return
    slashed = [a.replace("\\", "/") for a in argv[1:]]
    if (
        any("coordinator_core/warm/" in a or "coordinator_core.warm." in a for a in slashed)
        or (script is not None and not _within(script, config["root"]))
        or not _within(os.getcwd(), config["root"])
    ):
        _unpin_env()
        return
    _activate(config["root"], config["sha"], Path(config["scratch"]))


def _run_main(path: str, data: bytes) -> None:
    """Execute `data` as `__main__` with `__file__` = `path`."""
    module = types.ModuleType("__main__")
    module.__file__ = path
    module.__builtins__ = builtins
    previous = sys.modules.get("__main__")
    sys.modules["__main__"] = module
    try:
        exec(compile(data, path, "exec", dont_inherit=True), module.__dict__)
    finally:
        if previous is not None:
            sys.modules["__main__"] = previous


def _run_child(config: dict, script: str, args: list[str]) -> None:
    """Body of the generated runner: run `script` pinned when it lives under the root."""
    script = os.path.abspath(script)
    sys.argv = [script, *args]
    sys.path[0] = os.path.dirname(script)
    warm = "coordinator_core/warm/" in script.replace("\\", "/")
    if warm or not _within(script, config["root"]):
        deactivate()
        _unpin_env()
        import runpy

        runpy.run_path(script, run_name="__main__")
        return
    pin = _activate(config["root"], config["sha"], Path(config["scratch"]))
    os.environ.update(child_env())
    rel = pin.rel(script)
    if rel is None:
        with _real_open(script, "rb") as handle:
            data = handle.read()
    elif rel in pin.blobs:
        data = pin.source(rel)[0]
    else:
        raise PinnedSourceError(f"{rel} is not in the pinned commit {pin.sha[:12]}")
    _run_main(script, data)


def _popen_through(real) -> types.FunctionType:
    """A directly spawned `python <repo script>` reads the script itself; send it through the runner."""

    @functools.wraps(real)
    def pinned_init(self, *args, **kwargs) -> None:
        pin = active()
        argv = args[0] if args else kwargs.get("args")
        if pin is not None and isinstance(argv, (list, tuple)) and len(argv) > 1 and not kwargs.get("shell"):
            index = _script_index(argv)
            if index is not None and _PYTHON_RE.fullmatch(os.path.basename(str(argv[0]))):
                script = os.path.join(str(kwargs.get("cwd") or os.getcwd()), str(argv[index]))
                rel = pin.rel(script)
                if rel is not None and rel.endswith(".py") and not rel.startswith("coordinator_core/warm/") and not pin.live(rel):
                    if pin.blobs.get(LOADER_REL) is not None:
                        runner = str(_scratch(pin) / "run_pinned.py")
                        argv = [*argv[:index], runner, *argv[index:]]
                        if args:
                            args = (argv, *args[1:])
                        else:
                            kwargs["args"] = argv
        real(self, *args, **kwargs)

    return pinned_init


# -- lifecycle ---------------------------------------------------------------


def _patch(pin: Pin) -> list[tuple[object, str, object]]:
    """Install every interception; returns (owner, name, previous) for `deactivate`."""
    loader = importlib.machinery.SourceFileLoader
    replacements = [
        (loader, "get_code", _get_code),
        (loader, "get_data", _get_data),
        (io, "open", _open),
        (builtins, "open", _open),
        (tokenize, "_builtin_open", _open),
        (os, "stat", _stat_through(_real_stat)),
        (os, "lstat", _stat_through(_real_lstat)),
        (os, "listdir", _listdir),
        (os, "scandir", _scandir),
        (os.path, "exists", _test_through("exists", ("file", "dir"))),
        (os.path, "lexists", _test_through("lexists", ("file", "dir"))),
        (os.path, "isfile", _test_through("isfile", ("file",))),
        (os.path, "isdir", _test_through("isdir", ("dir",))),
        (subprocess.Popen, "__init__", _popen_through(subprocess.Popen.__init__)),
    ]
    undo = []
    for owner, name, value in replacements:
        undo.append((owner, name, owner.__dict__.get(name)))
        setattr(owner, name, value)
    return undo


def _activate(root, sha: str, scratch: Path | None) -> Pin:
    current = active()
    if current is not None:
        if current.sha != sha or _key(str(current.root)) != _key(os.path.abspath(root)):
            raise PinnedSourceError(f"already pinned at {current.sha}; cannot pin {sha}")
        return current
    if not _FULL_SHA_RE.fullmatch(sha):
        raise PinnedSourceError(f"{sha!r} is not a full commit hash")
    pin = Pin(Path(root), sha)
    pin.scratch = scratch
    if not getattr(sys, _HOOK_ATTR, False):
        sys.addaudithook(_audit)
        setattr(sys, _HOOK_ATTR, True)
    finder = _PinnedFinder()
    sys.meta_path.insert(0, finder)
    undo = _patch(pin)
    pin.restore = (finder, undo)
    setattr(sys, _STATE_ATTR, pin)
    importlib.invalidate_caches()
    return pin


def activate(root, sha: str) -> Pin:
    """Pin this process to commit `sha` of checkout `root`; a repeat of the same pin is a no-op."""
    return _activate(root, sha, None)


def deactivate() -> None:
    """Undo `activate`: restore every patched function and remove the round's scratch directory."""
    pin = active()
    if pin is None:
        return
    setattr(sys, _STATE_ATTR, None)
    finder, undo = pin.restore
    if finder in sys.meta_path:
        sys.meta_path.remove(finder)
    for owner, name, previous in reversed(undo):
        if previous is None:
            delattr(owner, name)  # trap: the attribute was inherited, not the owner's own
        else:
            setattr(owner, name, previous)
    pin.close()


def _is_repo_module(name: str, module, pin_root: str) -> bool:
    if name in ("__main__", "pinned_source"):
        return False
    if name.split(".", 1)[0] in _PREFIXES:
        return True
    file = getattr(module, "__file__", None)
    if not isinstance(file, str) or not _within(file, pin_root):
        return False
    rel = os.path.relpath(os.path.realpath(file), os.path.realpath(pin_root)).replace("\\", "/")
    return _is_pinned_rel(rel)


def run_entry(root, sha: str, entry_rel: str, argv) -> int:
    """Run the pinned bytes of `entry_rel` as `__main__`, pinned to `sha`; returns the exit code.
    `argv[0]` is replaced by the entry's checkout path. sys.path, sys.modules, sys.argv, the
    environment and every patch are restored on every exit."""
    owned = active() is None
    saved_path, saved_argv, saved_env = list(sys.path), sys.argv, dict(os.environ)
    root_text = os.path.abspath(root)
    saved_modules = {n: m for n, m in list(sys.modules.items()) if _is_repo_module(n, m, root_text)}
    pin = _activate(root, sha, None)
    try:
        if entry_rel not in pin.blobs:
            raise PinnedSourceError(f"{entry_rel} is not in the commit {sha[:12]}")
        entry = pin.path_of(entry_rel)
        for name in saved_modules:
            sys.modules.pop(name, None)
        sys.path[:0] = [os.path.dirname(entry), str(pin.root)]
        os.environ.update(child_env())
        sys.argv = [entry, *argv[1:]]
        print(f"running from checkout pinned at {sha}", file=sys.stderr)
        try:
            _run_main(entry, pin.source(entry_rel)[0])
        except SystemExit as exc:
            if exc.code is None or isinstance(exc.code, int):
                return exc.code or 0
            print(exc.code, file=sys.stderr)
            return 1
        return 0
    finally:
        for name, module in list(sys.modules.items()):
            if _is_repo_module(name, module, root_text):
                del sys.modules[name]
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path
        sys.argv = saved_argv
        os.environ.clear()
        os.environ.update(saved_env)
        if owned:
            deactivate()
