"""kept_runs: the one reader of a repo's keep list, `<main worktree>/.coordinator-local/kept-runs.json`.

`open_pass` gives a deleter or mover a `KeptPass`; it asks `holds(path)` / `holds_session(sid)` before
each delete or move and puts `report()` in its result. Shape: `{"runs": ["<run id, fire id or ending>"]}`.
Invariant: with no list or an empty list, no run record or session folder is opened; a box-wide pass
reads the head of a candidate's transcript and its owner mark, to find the list of an unregistered repo.
Invariant: every unreadable, malformed or faulting answer keeps. A run or fire record that exists but cannot
be read keeps the whole repo: the sessions and paths it names are unknown.
Check command: `python -m coordinator_core.ops.kept_runs --repo <repo>`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core import engine_failure, owner_mark
from coordinator_core.git import repo_root as git_repo_root
from coordinator_core.session import record_homes
from coordinator_core.session_hub_path import hub_for_common

LIST_REL = (".coordinator-local", "kept-runs.json")

_RUN_HOMES = (
    tuple(record_homes.home_rel("warp").split("/")),
    ("scratch", "warp"),
    tuple(record_homes.home_rel("run-evidence").split("/")),
    (".coordinator-local", "workflow-sidecars", "ask"),
)
_DISPATCH_REPORTS = (".coordinator-local", "subagent-share", "dispatch-reports")
_SHARE = (".coordinator-local", "subagent-share")
_SUFFIXES = (".workflow.mjs", ".emitted.json", ".jsonl", ".json", ".md")
_DATE_TAIL = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_CWD_IN_TRANSCRIPT = re.compile(rb'"cwd"\s*:\s*("(?:[^"\\]|\\.)*")')
_CHUNK = 1 << 20


def _canon(path: str) -> str:
    """Comparison form of an absolute path: parents resolved, the leaf link itself left alone."""
    absolute = os.path.abspath(path)
    head, tail = os.path.split(absolute)
    return os.path.normcase(os.path.join(os.path.realpath(head), tail) if tail else os.path.realpath(absolute))


def _inside(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip(os.sep) + os.sep)


def _main_root(root: str) -> str:
    common = git_repo_root.git_common_dir(root)
    if common and os.path.basename(os.path.normpath(common)) == ".git":
        return os.path.dirname(os.path.normpath(common))
    return root


def _names(directory: str) -> list[str]:
    try:
        return os.listdir(directory)
    except (FileNotFoundError, NotADirectoryError):
        return []


def _json_dict(path: str) -> dict:
    """The object in `path`, {} when there is no such file; one that cannot be read or parsed raises."""
    try:
        with open(path, "rb") as fh:
            data = json.loads(fh.read())
    except (FileNotFoundError, NotADirectoryError):
        return {}
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def _strings(value: object) -> list[str]:
    values = value if isinstance(value, list) else [value]
    return [v for v in values if isinstance(v, str) and v]


def _forms(component: str) -> set[str]:
    """The ids a path component can stand for: itself, with a known suffix or archive date stripped."""
    forms = {component, component.split(".", 1)[0]}
    low = component.lower()
    forms.update(component[: -len(s)] for s in _SUFFIXES if low.endswith(s))
    forms.update(_DATE_TAIL.sub("", f) for f in list(forms))
    forms.discard("")
    return forms


class _Kept:
    def __init__(self) -> None:
        self.runs: set[str] = set()
        self.sessions: set[str] = set()
        self.agents: set[str] = set()
        self.paths: set[str] = set()
        self.matches: dict[str, list[str]] = {}
        self._endings: Optional[tuple[str, ...]] = None

    def names(self, component: str, entries: Iterable[str]) -> bool:
        """True when `component` ends with an entry or a kept id. Call only once resolved."""
        if self._endings is None:
            ids = (*entries, *self.runs, *self.sessions, *self.agents)
            self._endings = tuple({os.path.normcase(i) for i in ids if i})
        return any(os.path.normcase(form).endswith(self._endings) for form in _forms(component))


class _Repo:
    def __init__(self, root: str) -> None:
        given = os.path.abspath(root)
        main = _main_root(given)
        self.main = main
        self.hub = str(hub_for_common(Path(main, ".git")))
        self.bases = list(dict.fromkeys(os.path.realpath(p) for p in (main, given)))
        self.list_path = os.path.join(main, *LIST_REL)
        self.entries: list[str] = []
        self.list_error: Optional[str] = None
        self.fault: Optional[str] = None
        self._kept: Optional[_Kept] = None
        self._load()

    def _load(self) -> None:
        try:
            with open(self.list_path, "rb") as fh:
                data = json.loads(fh.read().decode("utf-8-sig"))
        except (FileNotFoundError, NotADirectoryError):
            return
        except (OSError, ValueError) as exc:
            self.list_error = f"unreadable: {exc}"
            return
        runs = data.get("runs") if isinstance(data, dict) else None
        if not isinstance(runs, list):
            self.list_error = 'not shaped {"runs": [...]}'
        elif not all(isinstance(r, str) and r.strip() for r in runs):
            self.list_error = "an entry is empty or not a string"
        else:
            self.entries = list(dict.fromkeys(r.strip() for r in runs))

    @property
    def active(self) -> bool:
        return bool(self.entries or self.list_error)

    @property
    def error(self) -> Optional[str]:
        """Why everything in this repo is kept, else None. Resolves the entries, when there are any."""
        if self.list_error is None and self.fault is None and self.entries:
            try:
                self.kept()
            except Exception as exc:  # noqa: BLE001 -- an unresolvable list keeps
                self.fault = f"entries cannot be resolved: {exc!r}"
        return self.list_error or self.fault

    def _read(self, path: str) -> dict:
        try:
            return _json_dict(path)
        except (OSError, ValueError) as exc:
            self.fault = self.fault or f"cannot read {path}: {exc}"
            return {}

    def kept(self) -> _Kept:
        if self._kept is None:
            self._kept = self._resolve() if self.entries else _Kept()
        return self._kept

    def _resolve(self) -> _Kept:
        kept = _Kept()
        known: set[str] = set()
        for base in self.bases:
            for parts in _RUN_HOMES:
                for name in _names(os.path.join(base, *parts)):
                    known.add(name.split(".", 1)[0])
            for plan in _names(os.path.join(base, *_DISPATCH_REPORTS)):
                known.add(plan)
                known.update(n.split(".", 1)[0] for n in _names(os.path.join(base, *_DISPATCH_REPORTS, plan)))
        fires_dir = os.path.join(self.hub, "workflow-fires")
        records: dict[str, dict] = {}
        for name in _names(fires_dir):
            if name.endswith(".json"):
                records[name[: -len(".json")]] = self._read(os.path.join(fires_dir, name))
        known.update(records)
        known.update(_names(os.path.join(fires_dir, "headless")))
        known.discard("")

        def matched(ident: str) -> bool:
            hit = False
            for entry in self.entries:
                if os.path.normcase(ident).endswith(os.path.normcase(entry)):
                    kept.matches.setdefault(entry, [])
                    if ident not in kept.matches[entry]:
                        kept.matches[entry].append(ident)
                    hit = True
            return hit

        kept.runs.update(i for i in sorted(known) if matched(i))

        for fire_id, data in records.items():
            run_id = data.get("run_id")
            if isinstance(run_id, str) and run_id and (fire_id in kept.runs or matched(run_id)):
                matched(run_id)
                kept.runs.update((run_id, fire_id))
        for fire_id, data in records.items():
            if fire_id in kept.runs or data.get("run_id") in kept.runs:
                kept.runs.add(fire_id)
                for field in ("driver_session_id", "notify_to"):
                    kept.sessions.update(_strings(data.get(field)))

        for run_id in sorted(kept.runs):
            self._belongings(kept, run_id)
        return kept

    def _belongings(self, kept: _Kept, run_id: str) -> None:
        hub = self.hub
        for base in self.bases:
            candidates = [os.path.join(base, *parts, run_id) for parts in _RUN_HOMES]
            for record in candidates[:2]:
                run = self._read(os.path.join(record, "run.json"))
                stage = self._read(os.path.join(record, "run-stage.json"))
                route = run.get("verified_em_route")
                if isinstance(route, dict):
                    kept.sessions.update(_strings(route.get("session_id")))
                for data in (run, stage):
                    for field in ("session_id", "driver_session_ids", "adopted_from"):
                        kept.sessions.update(_strings(data.get(field)))
                kept.agents.update(self._read(os.path.join(record, "agent_runs.json")))
                ledger = self._read(os.path.join(record, "scratch-ledger.json"))
                keeps = ledger.get("keeps")
                rels = _strings(ledger.get("paths")) + [
                    k["path"] for k in (keeps if isinstance(keeps, list) else [])
                    if isinstance(k, dict) and isinstance(k.get("path"), str)
                ]
                candidates.extend(os.path.join(base, *rel.split("/")) for rel in rels if rel.strip("/."))
            candidates.append(os.path.join(hub, "workflow-fires", f"{run_id}.json"))
            candidates.append(os.path.join(hub, "workflow-fires", "headless", run_id))
            kept.paths.update(_canon(p) for p in candidates if os.path.lexists(p))
        for sid in kept.sessions:
            for folder in [os.path.join(hub, sid), *(os.path.join(b, *_SHARE, sid) for b in self.bases)]:
                if os.path.basename(folder) == sid and os.path.isdir(folder):
                    kept.paths.add(_canon(folder))

    def session_folders(self, sid: str) -> list[str]:
        """The session's (or agent's) folders in the hub, live and archived."""
        hub = self.hub
        found = [os.path.join(hub, sid), os.path.join(hub, ".agents", sid)]
        found += [
            os.path.join(hub, ".archive", name)
            for name in _names(os.path.join(hub, ".archive"))
            if os.path.normcase(_DATE_TAIL.sub("", name))
            in (os.path.normcase(sid), os.path.normcase(f"_agents-{sid}"))
        ]
        return [f for f in found if os.path.isdir(f)]


class KeptPass:
    """One deleter's view of the keep list(s) for one pass. Set `deadline` (a `time.monotonic`
    value) to bound the session-folder reads; folders left unread are kept and listed in `deferred`.
    Ask about session folders oldest first."""

    def __init__(self, repo_root: str, deleter: str, box_wide: bool) -> None:
        self.deleter = deleter
        self.box_wide = box_wide
        self.deadline: Optional[float] = None
        self.deferred: list[str] = []
        self._own = _Repo(repo_root)
        self._repos = [self._own]
        self._folder_verdicts: dict[str, bool] = {}
        self._slugs: Optional[dict[str, _Repo]] = None
        self._by_root: dict[str, _Repo] = {}
        self._by_transcript: dict[str, Optional[_Repo]] = {}
        if box_wide:
            for root in _registry_repo_roots():
                self._add_repo(root)

    def _add_repo(self, root: str) -> _Repo:
        if root not in self._by_root:
            self._by_root[root] = self._find_or_add(root)
        return self._by_root[root]

    def _find_or_add(self, root: str) -> _Repo:
        real = os.path.normcase(os.path.realpath(_main_root(root)))
        for repo in self._repos:
            if os.path.normcase(os.path.realpath(repo.main)) == real:
                return repo
        repo = _Repo(root)
        self._repos.append(repo)
        self._slugs = None
        return repo

    @property
    def keep_all(self) -> bool:
        """This repo's list, or a record needed to resolve it, cannot be read. Always False box-wide, where `holds` judges each path."""
        return not self.box_wide and self._own.error is not None

    @property
    def unmatched(self) -> list[str]:
        found: list[str] = []
        for repo in self._repos:
            if repo.entries:
                try:
                    matches = repo.kept().matches
                except Exception:  # noqa: BLE001 -- an unresolvable entry is an unmatched one
                    matches = {}
                found.extend(e for e in repo.entries if e not in matches and e not in found)
        return found

    def report(self) -> list[str]:
        """Write unmatched entries and unreadable lists or records to stderr and the engine failure log; returns
        the unmatched entries followed by one `<list path>: <fault>` line per such repo."""
        rows = self.unmatched
        messages = [f"kept-runs: entry {e!r} matches no run" for e in rows]
        for repo in self._repos:
            if repo.error:
                rows.append(f"{repo.list_path}: {repo.error}")
                what = "malformed list" if repo.list_error else "unreadable record"
                messages.append(f"kept-runs: {what}, keeping everything: {rows[-1]}")
        for message in messages:
            print(f"{message} (deleter {self.deleter})", file=sys.stderr)
            engine_failure.write_log(self.deleter, engine_failure.REPORTED_ERROR, message)
        return rows

    def holds_session(self, sid: str) -> bool:
        """True when `sid` (a session or agent id) belongs to a kept run."""
        if not any(r.active for r in self._repos):
            return False
        try:
            homes = []
            for repo in self._repos:
                folders = repo.session_folders(sid)
                if folders:
                    homes.append((repo, folders))
                if repo.entries and self._names(repo, sid):
                    return True
            if not homes:
                return self._own.error is not None
            return any(
                repo.error is not None or any(self._folder_names_kept(repo, f) for f in folders)
                for repo, folders in homes
            )
        except Exception:  # noqa: BLE001 -- fail closed to keep
            return True

    def holds(self, path: str | os.PathLike[str]) -> bool:
        """True when `path` belongs to a kept run, or contains something that does."""
        try:
            text = os.fspath(path)
            if not os.path.isabs(text):
                text = os.path.join(self._own.bases[-1], text)
            if self.box_wide:
                self._named_repo(text)
            if not any(r.active for r in self._repos):
                return False
            target = _canon(text)
            repo, base = self._owner_of(text, target)
            if repo is None:
                return any(self._stray_is_kept(r, text) for r in self._repos if r.active)
            if repo.error is not None:
                return True
            for other in self._repos:
                if other is not repo and other.entries:
                    if self._path_is_kept(other, text, None):
                        return True
            return repo.entries != [] and self._path_is_kept(repo, text, base)
        except Exception:  # noqa: BLE001 -- fail closed to keep
            return True

    def _named_repo(self, text: str) -> Optional[_Repo]:
        """The repo a path itself names: by the `cwd` of its session's transcript, else by its owner mark."""
        for transcript in _transcripts_of(text):
            if transcript not in self._by_transcript:
                root = _transcript_repo(transcript)
                self._by_transcript[transcript] = self._add_repo(root) if root else None
            found = self._by_transcript[transcript]
            if found:
                return found
        mark = owner_mark.read_mark(text)
        if mark and mark.get("repo") and os.path.isdir(mark["repo"]):
            return self._add_repo(mark["repo"])
        return None

    def _stray_is_kept(self, repo: _Repo, text: str) -> bool:
        """`repo`'s answer for a path no repo owns: its list names it, or the list is unreadable and
        the path names one of the repo's sessions."""
        if repo.error is None:
            return self._path_is_kept(repo, text, None)
        return any(repo.session_folders(sid) for sid in _UUID.findall(text))

    def _owner_of(self, text: str, target: str) -> tuple[Optional[_Repo], Optional[str]]:
        """`(repo that judges this path, its base holding the path)`. A single-repo pass always
        judges by its own list; box-wide, `(None, None)` means no repo could be found."""
        if self.box_wide and text.endswith(".jsonl"):
            named = self._named_repo(text)
            if named:
                return named, None
        best: tuple[int, Optional[_Repo], Optional[str]] = (-1, None, None)
        for repo in self._repos:
            for base in repo.bases:
                norm = os.path.normcase(base)
                if _inside(target, norm) and len(norm) > best[0]:
                    best = (len(norm), repo, base)
        if best[1] is not None:
            return best[1], best[2]
        if not self.box_wide:
            return self._own, None
        parts = Path(target).parts
        if self._slugs is None:
            from coordinator_core.ops.discover_working_repos import encode_projects_dir_name

            self._slugs = {
                os.path.normcase(encode_projects_dir_name(b)): r for r in self._repos for b in r.bases
            }
        for part in parts:
            if part in self._slugs:
                return self._slugs[part], None
        return self._named_repo(text), None

    def _names(self, repo: _Repo, component: str) -> bool:
        return repo.kept().names(component, repo.entries)

    def _path_is_kept(self, repo: _Repo, text: str, base: Optional[str]) -> bool:
        kept = repo.kept()
        target = _canon(text)
        for member in kept.paths:
            if _inside(target, member) or _inside(member, target):
                return True
        absolute = os.path.abspath(text)
        if base is None:
            parts = list(Path(absolute).parts[1:])
        else:
            head, tail = os.path.split(absolute)
            rel = os.path.relpath(os.path.join(os.path.realpath(head), tail), base)
            parts = [] if rel == os.curdir else list(Path(rel).parts)
        if any(self._names(repo, p) for p in parts):
            return True
        if self._marked_for(repo, os.path.dirname(absolute), depth=3) or self._marked_for(repo, absolute, depth=1):
            return True
        hub = os.path.normcase(os.path.realpath(repo.hub))
        share = os.path.normcase(os.path.realpath(os.path.join(repo.main, *_SHARE)))
        sids = {m for p in parts for m in _UUID.findall(p)}
        for home in (hub, os.path.join(hub, ".archive"), share):
            if target != home and _inside(target, home):
                leaf = target[len(home) + 1:].split(os.sep)[0]
                if not leaf.startswith("."):
                    sids.add(_DATE_TAIL.sub("", leaf))
        for sid in sids:
            if any(self._folder_names_kept(repo, f) for f in repo.session_folders(sid)):
                return True
        if os.path.isdir(absolute) and not os.path.islink(absolute):
            return self._tree_holds(repo, absolute, {hub, os.path.join(hub, ".archive")})
        return False

    def _marked_for(self, repo: _Repo, directory: str, depth: int) -> bool:
        for _ in range(depth):
            mark = owner_mark.read_mark(directory)
            if mark and mark["owner_kind"] != owner_mark.OWNER_PID and self._names(repo, mark["owner_id"]):
                return True
            directory = os.path.dirname(directory)
        return False

    def _tree_holds(self, repo: _Repo, top: str, session_homes: set[str]) -> bool:
        def fail(exc: OSError) -> None:
            raise exc

        junction = getattr(os.path, "isjunction", lambda _p: False)
        for directory, dirs, files in os.walk(top, onerror=fail):
            if any(self._names(repo, name) for name in (*dirs, *files)):
                return True
            if owner_mark.MARK_FILE in files and self._marked_for(repo, directory, depth=1):
                return True
            if os.path.normcase(os.path.realpath(directory)) in session_homes:
                if any(
                    self._folder_names_kept(repo, os.path.join(directory, d))
                    for d in dirs if not d.startswith(".")
                ):
                    return True
            dirs[:] = [d for d in dirs if not junction(os.path.join(directory, d))]
        return False

    def _folder_names_kept(self, repo: _Repo, folder: str) -> bool:
        """True when a top-level file of a session folder names a kept id, or one cannot be read."""
        if not repo.entries:
            return False
        key = os.path.normcase(folder)
        if key in self._folder_verdicts:
            return self._folder_verdicts[key]
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.deferred.append(folder)
            return True
        needles = sorted({n.encode("utf-8") for n in (*repo.entries, *repo.kept().runs)})
        pattern = re.compile(b"(?:" + b"|".join(map(re.escape, needles)) + b")(?![A-Za-z0-9_-])")
        overlap = max(map(len, needles)) + 1
        verdict = False
        try:
            with os.scandir(folder) as listing:
                files = [e.path for e in listing if e.is_file()]
            verdict = any(_file_names(f, pattern, overlap) for f in files)
        except OSError:
            verdict = True
        self._folder_verdicts[key] = verdict
        return verdict


def _file_names(path: str, pattern: re.Pattern[bytes], overlap: int) -> bool:
    tail = b""
    with open(path, "rb") as fh:
        chunk = fh.read(_CHUNK)
        while chunk:
            following = fh.read(_CHUNK)
            buffer = tail + chunk
            # A match ending at the buffer's edge is judged once the next byte is in view.
            if any(not following or m.end() < len(buffer) for m in pattern.finditer(buffer)):
                return True
            tail = buffer[-overlap:]
            chunk = following
    return False


def _transcripts_of(text: str) -> list[str]:
    """The path itself when it is a transcript, then the transcript beside each session folder on it."""
    found = [text] if text.endswith(".jsonl") else []
    folder = text
    while True:
        parent, leaf = os.path.split(folder)
        if not leaf or parent == folder:
            return found
        if _UUID.fullmatch(leaf):
            found.append(folder + ".jsonl")
        folder = parent


def _transcript_repo(path: str) -> Optional[str]:
    """The git root of the `cwd` recorded near the head of a transcript, else None."""
    try:
        with open(path, "rb") as fh:
            found = _CWD_IN_TRANSCRIPT.search(fh.read(1 << 16))
        cwd = json.loads(found.group(1)) if found else None
    except (OSError, ValueError):
        return None
    current = cwd if isinstance(cwd, str) and os.path.isdir(cwd) else None
    while current:
        if os.path.exists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        current = parent if parent != current else None
    return None


def _registry_repo_roots() -> list[str]:
    """Every `repos.*` directory in the machine registry; a registry fault raises."""
    from coordinator_core import machine_resolver

    return [
        value for key, value in machine_resolver.merged_flat_registry().items()
        if key.startswith("repos.") and isinstance(value, str) and os.path.isdir(value)
    ]


def open_pass(repo_root: str | os.PathLike[str], deleter: str, box_wide: bool = False) -> KeptPass:
    """One pass of `deleter` over `repo_root`'s keep list; `box_wide` adds every registered repo.
    A registry fault is logged and raised: the caller deletes nothing."""
    try:
        return KeptPass(os.fspath(repo_root), deleter, box_wide)
    except Exception as exc:  # noqa: BLE001
        engine_failure.write_log(
            deleter, engine_failure.REPORTED_ERROR, f"kept-runs: no keep-list pass, nothing deleted: {exc!r}"
        )
        raise


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="kept_runs", description="Print each keep-list entry and its matches.")
    parser.add_argument("--repo", default=os.getcwd())
    repo = _Repo(parser.parse_args(argv).repo)
    if repo.error:
        what = "malformed" if repo.list_error else "unreadable record"
        print(f"{repo.list_path}: {what} ({repo.error}); everything in this repo is kept")
        return 2
    if not repo.entries:
        print(f"{repo.list_path}: no entries; nothing is kept")
        return 0
    matches = repo.kept().matches
    for entry in repo.entries:
        print(f"{entry}: {', '.join(sorted(matches.get(entry, []))) or 'NO MATCH'}")
    return 0 if all(e in matches for e in repo.entries) else 1


if __name__ == "__main__":
    sys.exit(main())
