"""coordinator_core.ops.rag_freshness -- example-retrieval-repo index freshness precondition.

One adapter the session-start, sweep and dispatch sites share: it reads
Example-retrieval-repo's stale-or-absent verdict, and when the index is stale or absent it
queues example-retrieval-repo's own remedy as a detached background spawn. Advisory and
fail-open: no path here raises into a caller or denies work. No fetch or index
code lives here; the remedy's arguments are whatever example-retrieval-repo's verdict names.

Both the verdict and the remedy run the served example-retrieval-repo folder
(``served_rag_root``), which replaces the program part of the remedy argv.
Without a valid served folder the registered root and the reply argv are used.

Invariants:
  * The verdict is read from a cache under the settings home and never computed
    inline: ``project_rag_cli.py freshness-verdict`` costs seconds, so a missing
    or expired cache reads ``unknown`` and queues one detached worker
    (``python -m coordinator_core.ops.rag_freshness --fetch <repo>``) that runs
    the CLI and writes the cache. example_retrieval_repo_core is never imported.
  * Only ``schema_version`` 1, a ``current`` verdict with null reason and action
    ``none``, or a ``stale``/``absent`` verdict with a recognised reason and
    action reads as a known state; anything else reads ``unknown`` (never fresh).
  * Only action ``refresh_from_release``, or ``local_rebuild`` whose argv carries
    ``--semantic-scope none``, ever spawns a remedy; any other ``local_rebuild`` is surfaced, never run.
  * A cached ``current`` verdict whose head_commit differs from the repo HEAD (read
    in-process) is expired. The verdict worker, once it writes the cache, queues the
    remedy the verdict names through the same marker and admission.
  * Dedupe is a timestamped marker under the settings home (never example-retrieval-repo's
    store); an expired marker never suppresses later queues.
  * Every spawn is closed argv, ``shell=False``, detached, and admitted through
    ``admit_before_spawn``. An unresolvable settings home is a typed
    ``FreshnessRefusal`` naming the key, caught at the ``freshness_precondition``
    boundary.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Callable, Optional, Sequence

from coordinator_core.win_portability import lower_child_priority

STATES = ("fresh", "stale", "absent", "unknown")
SCHEMA_VERSION = 1
_RAG_NAME = "project" + "-rag"
KNOWN_REASONS = (
    "no_structural_db",
    "no_structural_stamp",
    "behind_head",
    "sha_not_in_repo",
    "git_budget_exceeded",
    "git_unavailable",
    "unknown_repo",
)
REMEDY_ACTIONS = ("none", "refresh_from_release", "register_publish_repo", "local_rebuild")
MARKER_TTL_SECONDS = 1800
VERDICT_MARKER_TTL_SECONDS = 120
VERDICT_CACHE_TTL_SECONDS = 600
VERDICT_TIMEOUT_SECONDS = 30
SETTINGS_HOME_KEY = "COORDINATOR_SETTINGS_HOME"
MARKER_DIRNAME = "rag-freshness-queue"
REMEDY_ADMISSION_KEY = "rag-freshness-remedy"
REMEDY_PEAK_GIB = 1.0  # base peak of the remedy process before any worker
REMEDY_PER_WORKER_GIB = 1.0  # one extract_structural worker: ~16 GiB clang ceiling over 16 workers
REMEDY_RESERVE_GIB = 8.0  # available RAM left untouched for the box's other jobs
REMEDY_NICE = 10
HOLD_KEY = "rag_freshness.hold"
WORKERS_ENV = "EXAMPLE_RETRIEVAL_REPO_PRODUCER_WORKERS"
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
VERDICT_ADMISSION_KEY = "rag-freshness-verdict"
VERDICT_PEAK_GIB = 0.25

SpawnFn = Callable[[Sequence[str], str], None]


@dataclass(frozen=True)
class FreshnessVerdict:
    """example-retrieval-repo's freshness answer: ``state`` in STATES, ``remedy`` an argv
    (empty when none), ``source`` naming where the verdict came from, ``action``
    the contract's remedy action (``register_publish_repo`` is surfaced, never run)."""

    state: str
    remedy: Sequence[str] = ()
    source: str = ""
    action: str = ""


class FreshnessRefusal(Exception):
    """Typed refusal: ``key`` names the settings-home key that is missing."""

    def __init__(self, key: str, detail: str = "") -> None:
        self.key = key
        super().__init__(f"missing settings-home key {key}" + (f": {detail}" if detail else ""))


class ServedRemedyUnavailable(Exception):
    """The remedy argv's program part cannot be told apart from its arguments, or no
    interpreter resolves for the served folder; nothing may be spawned."""


def served_rag_root() -> Optional[Path]:
    """The resolved folder ``<settings-home>/example-retrieval-repo/serve/CURRENT`` names, when it lies
    under ``serve/`` and holds ``project_rag_cli.py``; otherwise None. Never raises."""
    try:
        from coordinator_core._settings_home import settings_home

        serve = Path(settings_home()) / _RAG_NAME / "serve"
        name = (serve / "CURRENT").read_text(encoding="utf-8-sig").strip()
        if not name:
            return None
        root = (serve / name).resolve()
        if serve.resolve() not in root.parents or not (root / "project_rag_cli.py").is_file():
            return None
    except Exception:  # noqa: BLE001 -- any unreadable pointer falls back to the registered root
        return None
    return root


def _remedy_args(argv: Sequence[str]) -> Optional[list[str]]:
    """The arguments following the program part of ``argv``, or None when they cannot be told apart.

    PureWindowsPath splits on both separators, so a path from either OS reads the same."""
    names = [PureWindowsPath(a).name.lower() for a in argv[:2]]
    for i, name in enumerate(names):
        if name == "project_rag_cli.py":
            return list(argv[i + 1:]) or None
    # A single executable is followed directly by a subcommand word; an interpreter is not one.
    if len(argv) < 2 or re.fullmatch(r"(python[\d.]*w?|py)(\.exe)?", names[0]):
        return None
    return list(argv[1:]) if re.fullmatch(r"[a-z][a-z0-9-]*", argv[1]) else None


def _served_remedy(remedy: Sequence[str]) -> list[str]:
    """``remedy`` with its program part run from the served folder; unchanged without one."""
    root = served_rag_root()
    if root is None:
        return list(remedy)
    args = _remedy_args(remedy)
    if args is None:
        raise ServedRemedyUnavailable(f"cannot tell the program from the arguments in {list(remedy)}")
    from coordinator_core.install.rag_fleet_registration import detect_example_retrieval_repo

    rag = detect_example_retrieval_repo()
    if rag is None:
        raise ServedRemedyUnavailable("no example-retrieval-repo interpreter resolves for the served folder")
    return [rag.interpreter, str(root / "project_rag_cli.py"), *args]


def _unknown(source: str) -> FreshnessVerdict:
    return FreshnessVerdict(state="unknown", remedy=(), source=source)


def verdict_from_reply(reply: object, slugs: Sequence[str]) -> FreshnessVerdict:
    """Map a example-retrieval-repo ``freshness-verdict`` reply onto a FreshnessVerdict for the
    one row whose slug is in ``slugs``. Anything unrecognised reads ``unknown``."""
    if not isinstance(reply, dict) or type(reply.get("schema_version")) is not int or reply["schema_version"] != SCHEMA_VERSION:
        return _unknown("schema_version")
    rows = reply.get("repos")
    if not isinstance(rows, list):
        return _unknown("malformed")
    matched = [r for r in rows if isinstance(r, dict) and r.get("slug") in slugs]
    if len(matched) != 1:
        return _unknown("row_selection")
    row = matched[0]
    verdict, reason = row.get("verdict"), row.get("reason")
    remedy = row.get("remedy")
    action = remedy.get("action") if isinstance(remedy, dict) else None
    if action not in REMEDY_ACTIONS:
        return _unknown("unrecognised_action")
    if verdict == "current":
        if reason is None and action == "none":
            return FreshnessVerdict("fresh", (), _RAG_NAME, "none")
        return _unknown("current_not_clean")
    if verdict not in ("stale", "absent"):
        return _unknown("verdict_" + str(verdict))
    if reason not in KNOWN_REASONS:
        return _unknown("unrecognised_reason")
    if action == "refresh_from_release":
        argv = remedy.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
            return _unknown("malformed_argv")
        return FreshnessVerdict(verdict, tuple(argv), _RAG_NAME, action)
    if action == "register_publish_repo":
        return FreshnessVerdict(verdict, (), _RAG_NAME, action)
    if action == "local_rebuild":
        argv = remedy.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
            return _unknown("malformed_argv")
        if not _semantic_scope_none(argv):
            return FreshnessVerdict(verdict, (), _RAG_NAME, action)
        return FreshnessVerdict(verdict, tuple(argv), _RAG_NAME, action)
    return _unknown("stale_without_action")


def _semantic_scope_none(argv: Sequence[str]) -> bool:
    """True when ``argv`` carries ``--semantic-scope none`` (or ``--semantic-scope=none``)."""
    if "--semantic-scope=none" in argv:
        return True
    return any(a == "--semantic-scope" and b == "none" for a, b in zip(argv, argv[1:]))


def detach_kwargs(os_name: Optional[str] = None, low_priority: bool = False) -> dict:
    """Popen keyword arguments that detach the child, per platform; ``low_priority``
    adds BELOW_NORMAL_PRIORITY_CLASS on Windows; POSIX is lowered after spawn by
    ``lower_child_priority`` (no preexec_fn: unsafe in the threaded warm server)."""
    if (os_name or os.name) == "nt":
        # Trap: DETACHED_PROCESS must not be ORed in; Win32 then ignores CREATE_NO_WINDOW.
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        if low_priority:
            flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", BELOW_NORMAL_PRIORITY_CLASS)
        return {"creationflags": flags}
    return {"start_new_session": True}


def _hold() -> Optional[tuple[str, str]]:
    """(key, reason) of the first hold on automatic rebuilds: ``rag_freshness.hold``, else an open quiet window."""
    try:
        from coordinator_core import machine_resolver

        value = machine_resolver.registry_get(HOLD_KEY)
    except Exception:  # noqa: BLE001 -- an unreadable registry never holds
        value = None
    if isinstance(value, str) and value.strip():
        return HOLD_KEY, value.strip()
    try:
        from coordinator_core import quiet_window

        text = quiet_window.held("freshness rebuild")
    except Exception:  # noqa: BLE001 -- an unreadable window never holds
        return None
    return (quiet_window.KEY, text) if text else None


def hold_reason() -> Optional[str]:
    """The reason of the machine-local ``rag_freshness.hold`` key, else the open quiet window's line,
    or None (unreadable keys fail open to no hold)."""
    found = _hold()
    return found[1] if found else None


def hold_key() -> str:
    """The key that holds the rebuild now: ``rag_freshness.hold`` unless only the quiet window is open."""
    found = _hold()
    return found[0] if found else HOLD_KEY


def _box_capacity() -> tuple[int, Optional[float]]:
    """(cores, available GiB or None), read in-process: no subprocess."""
    cores = os.cpu_count() or 1
    try:
        from coordinator_core.bash_guards import _heavy_command_class as capacity

        status = capacity._load_box_memory_host().read_memory_status()
        return cores, status.avail_phys / (1024 ** 3)
    except Exception:  # noqa: BLE001 -- unreadable RAM caps on cores alone
        return cores, None


def worker_cap(cores: int, avail_gib: Optional[float]) -> int:
    """Workers the box can carry: a quarter of the cores and what available RAM
    leaves above REMEDY_RESERVE_GIB at REMEDY_PER_WORKER_GIB each; at least 1."""
    cap = max(1, cores // 4)
    if avail_gib is not None:
        cap = min(cap, max(1, int((avail_gib - REMEDY_RESERVE_GIB) // REMEDY_PER_WORKER_GIB)))
    return cap


def cap_remedy_workers(argv: Sequence[str], cap: int) -> tuple[list[str], int]:
    """``argv`` with ``--workers`` set to at most ``cap`` (added when absent); returns
    (argv, effective workers). An absent flag means example-retrieval-repo's own default, so cap."""
    out = list(argv)
    for i, a in enumerate(out):
        if a == "--workers" and i + 1 < len(out):
            try:
                n = max(1, min(int(out[i + 1]), cap))
            except ValueError:
                n = cap
            out[i + 1] = str(n)
            return out, n
        if a.startswith("--workers="):
            try:
                n = max(1, min(int(a.split("=", 1)[1]), cap))
            except ValueError:
                n = cap
            out[i] = f"--workers={n}"
            return out, n
    return out + ["--workers", str(cap)], cap


def remedy_peak_gib(workers: int) -> float:
    """Honest booked peak: the base process plus one per-worker figure per worker."""
    return REMEDY_PEAK_GIB + workers * REMEDY_PER_WORKER_GIB


def _spawn_admitted(
    key: str,
    peak_gib: float,
    argv: Sequence[str],
    cwd: str,
    env: Optional[dict] = None,
    low_priority: bool = False,
) -> None:
    """Admit, spawn ``argv`` detached (closed argv, shell=False, no stdio) and hand the
    memory reservation to the child. Raises on a held admission or a spawn failure."""
    from coordinator_core.bash_guards import _heavy_command_class as capacity

    host = capacity._load_box_memory_host()
    admission = capacity.admit_before_spawn(key, peak_gib, host=host, register_pid=os.getpid())
    if not admission.admitted:
        raise RuntimeError(f"spawn held: {admission.reason}")
    try:
        from coordinator_core.ops import engine_children

        proc = engine_children.spawn_recorded(
            list(argv),
            engine_children.owner_key(),
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            **detach_kwargs(low_priority=low_priority),
        )
        if low_priority:
            lower_child_priority(proc.pid)
        capacity.register_spawn(key, admission.peak_gib, proc.pid, host)
    finally:
        capacity.release_spawn(key, os.getpid(), host)


def default_spawn_fn(argv: Sequence[str], cwd: str) -> None:
    """Spawn example-retrieval-repo's remedy ``argv`` detached and admitted; do not wait."""
    cores, avail_gib = _box_capacity()
    capped, workers = cap_remedy_workers(argv, worker_cap(cores, avail_gib))
    env = dict(os.environ)
    env[WORKERS_ENV] = str(workers)
    _spawn_admitted(REMEDY_ADMISSION_KEY, remedy_peak_gib(workers), capped, cwd, env, low_priority=True)


def default_verdict_spawn_fn(argv: Sequence[str], cwd: str) -> None:
    """Spawn the verdict-cache worker detached and admitted; do not wait."""
    env = dict(os.environ)
    package_root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_root, env.get("PYTHONPATH")]))
    _spawn_admitted(VERDICT_ADMISSION_KEY, VERDICT_PEAK_GIB, argv, cwd, env, low_priority=True)


def _marker_path(repo_root: str, marker_root: Optional[Path], suffix: str = ".json") -> Path:
    if marker_root is None:
        try:
            from coordinator_core._settings_home import settings_home

            marker_root = Path(settings_home()) / MARKER_DIRNAME
        except Exception as exc:  # noqa: BLE001 -- any resolver failure is the same refusal
            raise FreshnessRefusal(SETTINGS_HOME_KEY, str(exc)) from exc
    digest = hashlib.sha256(os.path.abspath(repo_root).encode("utf-8")).hexdigest()[:16]
    return Path(marker_root) / f"{digest}{suffix}"


def _marker_live(path: Path, now: float, ttl: float = MARKER_TTL_SECONDS) -> bool:
    try:
        stamp = float(json.loads(path.read_text(encoding="utf-8"))["queued_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return 0 <= now - stamp < ttl


def _spawn_once(
    path: Path, argv: Sequence[str], repo_root: str, spawn_fn: SpawnFn, stamp: float, ttl: float
) -> bool:
    """Spawn unless ``path`` holds a live marker; the marker is removed on a spawn failure."""
    if _marker_live(path, stamp, ttl):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"queued_at": stamp, "remedy": list(argv)}), encoding="utf-8")
    try:
        spawn_fn(list(argv), repo_root)
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return True


def queue_refresh(
    repo_root: str,
    remedy: Sequence[str],
    *,
    spawn_fn: Optional[SpawnFn] = None,
    marker_root: Optional[Path] = None,
    now: Optional[float] = None,
) -> bool:
    """Spawn ``remedy``, run from the served folder when one is valid, detached unless a
    live marker exists. Returns True when a spawn happened. Raises FreshnessRefusal on an
    unresolvable settings home, ServedRemedyUnavailable when the served folder cannot be
    applied, and lets a spawn failure propagate (the marker is removed first)."""
    if not remedy:
        return False
    held = hold_reason()
    if held:
        print(f"{_RAG_NAME} refresh held by machine-local {hold_key()}: {held}", file=sys.stderr)
        return False
    stamp = time.time() if now is None else now
    path = _marker_path(repo_root, marker_root)
    # Checked before the rewrite: _served_remedy loads example-retrieval-repo's pin reader in-process.
    if _marker_live(path, stamp):
        return False
    return _spawn_once(
        path, _served_remedy(remedy), repo_root, spawn_fn or default_spawn_fn, stamp, MARKER_TTL_SECONDS
    )


def _slugs_for(repo_root: str) -> list[str]:
    """Every machine-local ``repos.<slug>`` key naming ``repo_root`` (aliases included:
    example-retrieval-repo may answer under any of them)."""
    from coordinator_core import machine_resolver
    from coordinator_core.install.rag_fleet_registration import _canon

    target = _canon(repo_root)
    return [
        key[6:]
        for key, value in machine_resolver.merged_flat_registry().items()
        if key.startswith("repos.") and "." not in key[6:] and isinstance(value, str) and value.strip()
        and _canon(value.strip()) == target
    ]


def _read_cache(path: Path, now: float) -> Optional[object]:
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
        stamp = float(blob["fetched_at"])
        reply = blob["reply"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return reply if 0 <= now - stamp < VERDICT_CACHE_TTL_SECONDS else None


def _cache_head(path: Path) -> Optional[str]:
    """The repo HEAD the worker recorded when it wrote the cache, or None."""
    try:
        head = json.loads(path.read_text(encoding="utf-8")).get("head")
    except (OSError, ValueError, AttributeError):
        return None
    return head if isinstance(head, str) and head else None


def _head_moved(reply: object, slugs: Sequence[str], repo_root: str, fetched_head: Optional[str] = None) -> bool:
    """True when a cached ``current`` row predates the repo HEAD, read in-process (no git spawn).

    Compared against the HEAD the worker recorded at fetch (``fetched_head``) so a example-retrieval-repo
    ``head_commit`` that never equals HEAD expires once, not on every read; a cache without it
    falls back to the row's head_commit. Unreadable HEAD or no comparand is not moved."""
    if not isinstance(reply, dict) or not isinstance(reply.get("repos"), list):
        return False
    rows = [r for r in reply["repos"] if isinstance(r, dict) and r.get("slug") in slugs]
    if len(rows) != 1 or rows[0].get("verdict") != "current":
        return False
    cached = fetched_head or rows[0].get("head_commit")
    if not isinstance(cached, str) or not cached:
        return False
    try:
        from coordinator_core.git import git_state

        head = git_state.head_sha(repo_root, fresh=True)
    except Exception:  # noqa: BLE001 -- unreadable HEAD never expires the cache
        return False
    return bool(head) and not (head.startswith(cached) or cached.startswith(head))


def queue_cached_remedy(
    repo_root: str,
    *,
    spawn_fn: Optional[SpawnFn] = None,
    marker_root: Optional[Path] = None,
    now: Optional[float] = None,
) -> bool:
    """Worker tail: read the cache just written and queue the remedy it names through
    ``queue_refresh`` (same marker and admission). Never raises; True when a spawn happened."""
    stamp = time.time() if now is None else now
    try:
        reply = _read_cache(_marker_path(repo_root, marker_root, ".verdict.json"), stamp)
        slugs = _slugs_for(repo_root)
        if reply is None or not slugs:
            return False
        verdict = verdict_from_reply(reply, slugs)
        if verdict.state not in ("stale", "absent"):
            return False
        return queue_refresh(repo_root, verdict.remedy, spawn_fn=spawn_fn, marker_root=marker_root, now=stamp)
    except ServedRemedyUnavailable as exc:
        print(f"{_RAG_NAME} refresh not queued: {exc}", file=sys.stderr)
        return False
    except Exception:  # noqa: BLE001 -- fail open
        return False


def _worker_argv(repo_root: str) -> list[str]:
    return [sys.executable, "-P", "-m", "coordinator_core.ops.rag_freshness", "--fetch", repo_root]


def default_verdict_fn(
    repo_root: str,
    *,
    marker_root: Optional[Path] = None,
    now: Optional[float] = None,
    verdict_spawn_fn: Optional[SpawnFn] = None,
) -> FreshnessVerdict:
    """Read the cached example-retrieval-repo verdict for ``repo_root``. A missing or expired cache,
    or a ``current`` verdict whose head_commit no longer matches the repo HEAD, reads
    ``unknown`` and queues at most one detached worker that rewrites the cache and
    queues the remedy it names; the verdict CLI is never run inline."""
    stamp = time.time() if now is None else now
    cache = _marker_path(repo_root, marker_root, ".verdict.json")
    reply = _read_cache(cache, stamp)
    if reply is not None:
        slugs = _slugs_for(repo_root)
        if not slugs:
            return _unknown("unregistered_repo")
        if not _head_moved(reply, slugs, repo_root, _cache_head(cache)):
            return verdict_from_reply(reply, slugs)
    from coordinator_core import quiet_window

    if quiet_window.held("freshness verdict worker"):
        return _unknown("quiet_window")
    from coordinator_core.install.rag_fleet_registration import detect_example_retrieval_repo

    if detect_example_retrieval_repo() is None:
        return _unknown("cli_unresolved")
    queued = _marker_path(repo_root, marker_root, ".verdict-queued.json")
    try:
        _spawn_once(
            queued, _worker_argv(repo_root), repo_root, verdict_spawn_fn or default_verdict_spawn_fn,
            stamp, VERDICT_MARKER_TTL_SECONDS,
        )
    except Exception:  # noqa: BLE001 -- fail open: no cache yet
        return _unknown("verdict_spawn_failed")
    return _unknown("cache_miss")


def fetch_and_cache(
    repo_root: str,
    *,
    marker_root: Optional[Path] = None,
    run_fn: Optional[Callable[..., "subprocess.CompletedProcess"]] = None,
    now: Optional[float] = None,
) -> str:
    """Worker body: run ``project_rag_cli.py freshness-verdict --cwd <repo>`` from the served
    folder, else the registered root (closed argv, shell=False) and atomically write the
    reply to the cache. Returns ``written`` or a ``failed: ...`` reason; a nonzero exit or
    non-JSON stdout writes nothing."""
    from coordinator_core.install.rag_fleet_registration import detect_example_retrieval_repo

    rag = detect_example_retrieval_repo()
    if rag is None:
        return "failed: cli_unresolved"
    cache = _marker_path(repo_root, marker_root, ".verdict.json")
    root = served_rag_root() or rag.root
    argv = [rag.interpreter, str(root / "project_rag_cli.py"), "freshness-verdict", "--cwd", repo_root]
    kwargs: dict = {"stdin": subprocess.DEVNULL, "capture_output": True, "text": True, "cwd": str(root),
                    "timeout": VERDICT_TIMEOUT_SECONDS, "shell": False}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = (run_fn or subprocess.run)(argv, **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"failed: {type(exc).__name__}"
    if proc.returncode != 0:
        return f"failed: exit {proc.returncode}"
    try:
        reply = json.loads(proc.stdout)
    except ValueError:
        return "failed: non-json stdout"
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_name(cache.name + f".{os.getpid()}.tmp")
    blob = {"fetched_at": time.time() if now is None else now, "reply": reply}
    try:
        from coordinator_core.git import git_state

        blob["head"] = git_state.head_sha(repo_root, fresh=True) or None
    except Exception:  # noqa: BLE001 -- no recorded HEAD falls back to the row's head_commit
        pass
    tmp.write_text(json.dumps(blob), encoding="utf-8")
    os.replace(tmp, cache)
    return "written"


def freshness_precondition(
    repo_root: str,
    *,
    verdict_fn: Optional[Callable[[str], FreshnessVerdict]] = None,
    spawn_fn: Optional[SpawnFn] = None,
    marker_root: Optional[Path] = None,
    now: Optional[float] = None,
    verdict_spawn_fn: Optional[SpawnFn] = None,
) -> dict:
    """Return ``{state, refresh_queued, message}``. Never raises: a verdict,
    refusal or spawn failure yields ``refresh_queued`` False and a message."""
    try:
        if verdict_fn is None:
            verdict = default_verdict_fn(repo_root, marker_root=marker_root, now=now, verdict_spawn_fn=verdict_spawn_fn)
        else:
            verdict = verdict_fn(repo_root)
    except Exception as exc:  # noqa: BLE001 -- fail open
        return {"state": "unknown", "refresh_queued": False, "message": f"{_RAG_NAME} verdict unavailable: {exc}"}
    state = verdict.state if verdict.state in STATES else "unknown"
    if state not in ("stale", "absent"):
        return {"state": state, "refresh_queued": False, "message": f"{_RAG_NAME} index {state}"}
    try:
        queued = queue_refresh(repo_root, verdict.remedy, spawn_fn=spawn_fn, marker_root=marker_root, now=now)
    except (FreshnessRefusal, ServedRemedyUnavailable) as exc:
        return {"state": state, "refresh_queued": False, "message": f"{_RAG_NAME} index {state}; refresh not queued: {exc}"}
    except Exception as exc:  # noqa: BLE001 -- spawn failure fails open
        return {"state": state, "refresh_queued": False, "message": f"{_RAG_NAME} index {state}; refresh spawn failed: {exc}"}
    if queued:
        message = f"{_RAG_NAME} index {state}; refresh queued"
    elif verdict.remedy and hold_reason():
        message = f"{_RAG_NAME} index {state}; refresh held by {hold_key()}: {hold_reason()}"
    elif verdict.remedy:
        message = f"{_RAG_NAME} index {state}; refresh already queued"
    elif verdict.action == "register_publish_repo":
        message = f"{_RAG_NAME} index {state}; no publish target registered (set-publish-repo)"
    else:
        message = f"{_RAG_NAME} index {state}; verdict names no remedy"
    return {"state": state, "refresh_queued": queued, "message": message}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Worker entry: ``--fetch <repo_root>`` refreshes the verdict cache."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2 or args[0] != "--fetch":
        print("usage: python -m coordinator_core.ops.rag_freshness --fetch <repo_root>", file=sys.stderr)
        return 2
    try:
        result = fetch_and_cache(args[1])
    except FreshnessRefusal as exc:
        print(str(exc), file=sys.stderr)
        return 3
    if result != "written":
        return 1
    queue_cached_remedy(args[1])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
