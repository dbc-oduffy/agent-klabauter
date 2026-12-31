"""Test-home guard for Unimatrix: a pytest settings home resolves no real far box, key path or Run key.

conftest.py marks an isolated settings home with UNIMATRIX_TEST_HOME=1. Code that would reach a real
far box, a key outside that home or the HKCU Run key calls `refuse_real`, which raises under the
marker and is a no-op outside it. Loadable by path (bin scripts load siblings via spec_from_file_location).
"""
from __future__ import annotations

import os
import re
import shutil
from collections.abc import Iterator
from pathlib import Path

MARKER_ENV = "UNIMATRIX_TEST_HOME"
ALLOWED_BOXES_ENV = "UNIMATRIX_TEST_ALLOWED_BOXES"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
KINDS = ("key_path", "far_box", "run_key")

_UNIMATRIX_KEY_LINE = re.compile(r"""^\s*["']?unimatrix\.""")
_UNIMATRIX_TABLE = re.compile(r"^\s*\[+\s*unimatrix\b")
_ANY_TABLE = re.compile(r"^\s*\[")


class TestHomeRefusal(RuntimeError):
    """A test settings home was asked to reach something real; carries `kind` and `value`."""

    __test__ = False  # not a pytest class despite the Test prefix

    def __init__(self, kind: str, value) -> None:
        self.kind = kind
        self.value = value
        super().__init__(f"test home refuses real {kind}: {value!r}")


def is_test_home(env=None) -> bool:
    """True when the environment carries the test-home marker."""
    env = os.environ if env is None else env
    return str(env.get(MARKER_ENV, "")).strip() not in ("", "0")


def strip_unimatrix_keys(text: str) -> str:
    """Registry text without any `unimatrix.*` key line or `[unimatrix...]` table body."""
    out = []
    in_table = False
    for line in text.splitlines(keepends=True):
        if _UNIMATRIX_TABLE.match(line):
            in_table = True
            continue
        if in_table and _ANY_TABLE.match(line):
            in_table = False
        if in_table or _UNIMATRIX_KEY_LINE.match(line):
            continue
        out.append(line)
    return "".join(out)


def _host_of(box: str) -> str:
    host = str(box).strip().rsplit("@", 1)[-1]
    if host.startswith("[") and "]" in host:
        return host[1:host.index("]")]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _inside(path, root) -> bool:
    try:
        Path(os.path.abspath(os.fspath(path))).relative_to(Path(os.path.abspath(os.fspath(root))))
    except ValueError:
        return False
    return True


def refuse_real(kind: str, value, env=None) -> None:
    """Raise TestHomeRefusal when `value` is real and the environment is a test home; else return.

    key_path: refused unless inside COORDINATOR_SETTINGS_HOME (no home set refuses everything).
    far_box: refused unless a loopback host or listed in UNIMATRIX_TEST_ALLOWED_BOXES (space/comma separated).
    run_key: every write refused.
    """
    env = os.environ if env is None else env
    if not is_test_home(env):
        return
    if kind == "run_key":
        raise TestHomeRefusal(kind, value)
    if kind == "key_path":
        home = env.get("COORDINATOR_SETTINGS_HOME")
        if not home or not _inside(value, home):
            raise TestHomeRefusal(kind, value)
        return
    if kind == "far_box":
        allowed = {a for a in re.split(r"[\s,]+", env.get(ALLOWED_BOXES_ENV, "")) if a}
        if str(value) in allowed or _host_of(value) in LOOPBACK_HOSTS | allowed:
            return
        raise TestHomeRefusal(kind, value)
    raise ValueError(f"unknown test-home kind {kind!r}; expected one of {KINDS}")


def _real_host_home_files() -> tuple[Path, ...]:
    home = Path.home()
    codex = Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else home / ".codex"
    grok = Path(os.environ["GROK_HOME"]) if os.environ.get("GROK_HOME") else home / ".grok"
    agy = home / ".gemini" / "config"
    agy_app = Path(os.environ["ANTIGRAVITY_APP_DATA_DIR"]) if os.environ.get("ANTIGRAVITY_APP_DATA_DIR") else home / ".gemini" / "antigravity-cli"
    return (
        codex / "hooks.json",
        codex / "config.toml",
        agy / "hooks.json",
        agy / "plugins.json",
        agy / "config.json",
        agy_app / "settings.json",
        grok / "config.toml",
        grok / "rules" / "unimatrix-peer-doctrine.md",
        grok / "hooks" / "coordinator.json",
        home / ".ssh" / "authorized_keys",
    )


_REAL_HOST_HOME_FILES = _real_host_home_files()  # trap: fixed at import; a test may re-point HOME or CODEX_HOME


def real_host_home_files() -> tuple[Path, ...]:
    """The real host-home files a test must never leave naming an ephemeral path."""
    return _REAL_HOST_HOME_FILES


def _real_claude_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override) if override else Path(os.environ.get("CLAUDE_HOME") or Path.home()) / ".claude"


_REAL_CLAUDE_DIR = _real_claude_dir()  # trap: fixed at import, before isolation points CLAUDE_CONFIG_DIR at scratch


def real_claude_dir_files() -> tuple[Path, ...]:
    """The real claude-dir files a test must never leave naming an ephemeral path."""
    return (_REAL_CLAUDE_DIR / "settings.json",)


def _stat_sig(path: Path) -> tuple[bool, int, int]:
    try:
        st = path.stat()
    except OSError:
        return (False, 0, 0)
    return (True, st.st_mtime_ns, st.st_size)


def _canon(text: str) -> str:
    return re.sub(r"/{2,}", "/", text.replace("\\", "/")).lower()


def _ephemeral_roots(request) -> list[str]:
    import tempfile  # noqa: PLC0415

    roots = {tempfile.gettempdir(), os.path.realpath(tempfile.gettempdir())}
    try:
        roots.add(str(request.getfixturevalue("tmp_path_factory").getbasetemp()))
    except Exception:  # noqa: BLE001 (no pytest tmp factory resolvable: the temp root still guards)
        pass
    return [c for c in (_canon(r).rstrip("/") for r in roots) if c]


def real_home_tripwire(request) -> Iterator[None]:
    """Autouse-fixture body: fail the test that left an ephemeral path in a real host-home file."""
    if request.node.get_closest_marker("real_home"):
        yield
        return
    files = tuple(real_host_home_files()) + tuple(real_claude_dir_files())
    roots = _ephemeral_roots(request)
    before = {p: _stat_sig(p) for p in files}
    yield
    for path in files:
        sig = _stat_sig(path)
        if sig == before[path]:
            continue
        hits = _ephemeral_hits(path, roots)
        prior_sig, prior_hits = _SEEN_HITS.get(path, (None, frozenset()))
        _SEEN_HITS[path] = (sig, hits)
        new = hits - (prior_hits if prior_sig == before[path] else frozenset())
        assert not new, f"{request.node.nodeid} left an ephemeral path ({sorted(new)[0]}) in the real host file {path}"


_SEEN_HITS: dict[Path, tuple[tuple[bool, int, int], frozenset[str]]] = {}  # invariant: ephemeral hits last read per file, valid only while its stat sig matches


def _ephemeral_hits(path: Path, roots: list[str]) -> frozenset[str]:
    try:
        content = _canon(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return frozenset()
    return frozenset(r for r in roots if r + "/" in content or content.rstrip().rstrip("\"',").endswith(r))


def _read_bytes_shared(path: Path) -> bytes:
    """Registry bytes without blocking a concurrent replace; plain read only where no engine is importable (a mirror)."""
    try:
        from coordinator_core.shared_read import read_bytes_shared
    except ImportError:
        return path.read_bytes()
    return read_bytes_shared(path)


def settings_home_copy(tmp_path_factory) -> Path:
    """A new settings home with registry.toml and a unimatrix-stripped registry.local.toml from the live one."""
    new, legacy = Path.home() / ".agent-coordinator-settings", Path.home() / ".coordinator-claude-settings"
    live = Path(os.environ.get("COORDINATOR_SETTINGS_HOME") or (legacy if legacy.exists() and not new.exists() else new))
    iso = tmp_path_factory.mktemp("settings-home")
    # The engine-root pointer is the only rung that resolves the engine for a test's subprocess in a mirror
    # (no coordinator_core beside it, so self-location misses); without it cc_invoke reports every rung missed.
    for name in ("registry.toml", "registry.local.toml", ".agent-klabauter-root"):
        src = live / "machine-local" / name
        if src.is_file():
            (iso / "machine-local").mkdir(exist_ok=True)
            data = _read_bytes_shared(src)
            if name == "registry.local.toml":
                data = strip_unimatrix_keys(data.decode("utf-8")).encode("utf-8")
            (iso / "machine-local" / name).write_bytes(data)
    return iso


def isolated_settings_home(tmp_path_factory) -> Iterator[Path]:
    """Generator for an autouse pytest fixture: a private settings home that reaches nothing real.

    The one body behind the conftests that isolate the hosts' homes as well (the engine's root, and
    coordinator/bin/tests, which ships to klabauter and its mirrors). Sets COORDINATOR_SETTINGS_HOME to a
    `settings_home_copy`, CLAUDE_CONFIG_DIR, the test-home marker and AGY_BRAIN_DIR.
    A private MonkeyPatch, never the shared `monkeypatch` fixture: sharing it would defer a test's own
    delenv/setenv undo past every containment check's teardown.
    """
    import pytest  # noqa: PLC0415 (only a pytest caller reaches this)

    mp = pytest.MonkeyPatch()
    iso = settings_home_copy(tmp_path_factory)
    mp.setenv("COORDINATOR_SETTINGS_HOME", str(iso))
    mp.setenv(MARKER_ENV, "1")
    mp.setenv("CLAUDE_CONFIG_DIR", str(iso / "claude"))
    mp.delenv("COORDINATOR_SESSION_ID", raising=False)
    mp.setenv("CODEX_HOME", str(iso / "codex"))
    mp.setenv("GROK_HOME", str(iso / "grok"))
    # default_presence_dir() is Path(AGY_BRAIN_DIR).parent / "presence"; unset it falls back to ~/.gemini.
    mp.setenv("AGY_BRAIN_DIR", str(iso / "agy" / "brain"))
    mp.setenv("ANTIGRAVITY_APP_DATA_DIR", str(iso / "agy" / "antigravity-cli"))
    try:
        yield iso
    finally:
        mp.undo()
        shutil.rmtree(iso, ignore_errors=True)
