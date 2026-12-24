"""Bytes a run owns without having written them: an EM's hand edit or acceptance of a run-declared path, and the
blob a stage adopted for a path whose stranded lines the run takes over."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

from coordinator_core.atomic_replace import atomic_write_bytes

_LOG = logging.getLogger(__name__)

HAND_EDITS_FILE = "hand-edits.jsonl"
HAND_EDIT_KIND = "em-hand-edit"
ADOPTED_FILE = "adopted-blobs.json"
MISSES_FILE = "own-edit-misses.jsonl"
DELETIONS_FILE = "own-deletions.jsonl"
OVERLAPS_FILE = "shell-overlaps.jsonl"
OFFERS_FILE = "offered-blobs.json"
FOLDERS_FILE = "declared-folders.json"
#: Files listed per declared folder. A larger folder gets no listing, so a file created in it needs a write record.
FOLDER_LISTING_CAP = 5000


def record_hand_edits(
    root: Path, run_id: str, paths: object, session_id: str = "", accept: object = None,
    snapshot_id: object = None, snapshot_run_id: object = None,
) -> dict:
    """Print the current blob of each of `paths` into `run_id`'s `write_prints.json` and `print_log.jsonl`, so
    `own_hunk_candidate` reads those bytes as recorded by the run, and append one `HAND_EDIT_KIND` line per
    path to the run's `hand-edits.jsonl` (engine-friction telemetry). A path outside the run's write set, an
    absent file, a non-list `paths` or an unknown run refuses with nothing recorded. `accept` (`{path: digest}`
    naming exactly `paths`) marks each file's bytes as accepted whole (`accepted_blobs`), and refuses when a
    file no longer has its digest; with it, a path outside the write set is taken too. The digest ``deleted`` accepts
    the absence of a file. A digest may instead be the blob a refusal listed in place of the tree's file
    (`offer_blobs`), or, with `snapshot_id` (and the run that holds it), that frozen blob.
    Returns `{recorded: {path: blob}}` or `{refused: reason}`."""
    from coordinator_core.ops.dispatch_emit import kept_work, measured_rev, run_write_prints, write_proof
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        return {"refused": "hand_edit_paths must be a non-empty list of repo-relative path strings"}
    rd = record_dir(root, run_id)
    if not rd.is_dir():
        return {"refused": f"run {run_id} has no record dir"}
    declared = {run_write_prints._norm(p) for p in measured_rev._run_landing_paths(root, run_id)}
    declared |= {run_write_prints._norm(p) for p in (measured_rev.manifest_declared_paths(root, run_id) or ())}
    keys = [run_write_prints._norm(p) for p in paths]
    # `accept` names the exact bytes, so it may take in a path the run never declared.
    outside = sorted(k for k in keys if k not in declared) if accept is None else []
    if outside:
        return {"refused": f"{', '.join(outside)}: not in run {run_id}'s declared writes; nothing recorded"}
    wanted = {run_write_prints._norm(str(p)): d for p, d in accept.items()} if isinstance(accept, dict) else {}
    frozen: dict = _offered_blobs(rd) if accept is not None else {}
    if isinstance(snapshot_id, str):
        from coordinator_core.ops.dispatch_emit import land_remainder_snapshot

        try:
            held = land_remainder_snapshot.load(root, snapshot_run_id or run_id, snapshot_id)
        except ValueError:
            held = None
        if held is None:
            return {"refused": f"no frozen snapshot {snapshot_id!r} under run {snapshot_run_id or run_id!r}; nothing recorded"}
        frozen = {run_write_prints._norm(p): sha for p, sha in held["blobs"].items()}
    absent = {k for k in keys if wanted.get(k) == write_proof.DELETED and not (Path(root) / k).exists()}
    from_frozen = {k for k in keys if k in wanted and wanted[k] == frozen.get(k)}
    missing = sorted(k for k in keys if k not in absent | from_frozen and not (Path(root) / k).is_file())
    if missing:
        return {"refused": f"{', '.join(missing)}: no such file in the tree; nothing recorded"}
    digests: dict = {}
    if accept is not None:
        if set(wanted) != set(keys):
            return {"refused": "accept_blobs must map each of hand_edit_paths to its listed digest; nothing recorded"}
        changed = sorted(
            k for k in keys
            if k not in absent | from_frozen and kept_work.blob_sha((Path(root) / k).read_bytes()) != wanted[k]
        )
        if changed:
            return {"refused": f"{', '.join(changed)}: changed since the lines were listed; nothing recorded"}
        digests = wanted
    run_write_prints.record(Path(root), run_id, [k for k in keys if k not in from_frozen])
    prints = run_write_prints.read(Path(root), run_id) or {}
    blobs = {k: frozen[k] if k in from_frozen else prints.get(k) for k in keys}
    for k in sorted(absent):
        record_deletion(rd, k, session_id=session_id)
    keys = [k for k in keys if k not in absent]
    with open(rd / HAND_EDITS_FILE, "a", encoding="utf-8", newline="\n") as fh:
        for k in keys:
            row = {"kind": HAND_EDIT_KIND, "path": k, "blob": blobs[k], "at": time.time(), "session_id": session_id}
            if k in digests:
                row["accepted"] = digests[k]
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    return {"recorded": blobs}


def offer_blobs(rd: Path, blobs: dict) -> None:
    """Keep the blob a refusal listed for each path whose landing bytes are not the tree's file, so that accepting it
    works while the file differs. `blobs` replaces the last offer."""
    atomic_write_bytes(Path(rd) / OFFERS_FILE, json.dumps({"blobs": blobs}, sort_keys=True).encode("utf-8"))


def _offered_blobs(rd: Path) -> dict:
    try:
        blobs = json.loads((Path(rd) / OFFERS_FILE).read_text(encoding="utf-8"))["blobs"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return {p: b for p, b in blobs.items() if isinstance(b, str)} if isinstance(blobs, dict) else {}


def record_deletion(rd: Path, path: str, *, agent_id: str = "", session_id: str = "") -> None:
    """Record that the run deleted `path`: seen in one of its own shell windows, or accepted by the EM."""
    from coordinator_core.atomic_append import append_line
    from coordinator_core.ops.dispatch_emit import run_write_prints

    row = {"path": run_write_prints._norm(path), "agent_id": agent_id, "session_id": session_id, "at": time.time()}
    append_line(Path(rd) / DELETIONS_FILE, (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"), wait_secs=None)


def record_overlap(rd: Path, path: str, runs: Iterable[str]) -> None:
    """Record that the run was credited with a shell change of `path` while an opaque command of each of `runs`,
    which neither declares nor names it, was open."""
    from coordinator_core.atomic_append import append_line
    from coordinator_core.ops.dispatch_emit import run_write_prints

    row = {"path": run_write_prints._norm(path), "runs": sorted(runs), "at": time.time()}
    append_line(Path(rd) / OVERLAPS_FILE, (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"), wait_secs=None)


def add_note(reply: dict, key: Optional[str], read: Callable[[], object]) -> None:
    """Set ``reply[key]`` to what ``read`` returns, or merge it when ``key`` is None; an empty note adds nothing.
    invariant: it runs after the commit, so a failing note is logged and the reply still names the commit."""
    try:
        found = read()
        if found:
            reply.update(found if key is None else {key: found})  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 -- the commit stands
        _LOG.warning("commit %s: note %s left out of the reply", reply.get("sha"), key or "", exc_info=True)


def overlap_notes(root: Path, run_id: object, paths: object) -> list:
    """One line per path of `paths` and run that `record_overlap` recorded for the run or its predecessors."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import run_write_prints

    if not isinstance(run_id, str) or not safe_id(run_id):
        return []
    wanted = {run_write_prints._norm(str(p)) for p in paths}
    found: set = set()
    for home in chain_homes(root, run_id):
        try:
            lines = (Path(home) / OVERLAPS_FILE).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("path") in wanted and isinstance(row.get("runs"), list):
                found |= {(row["path"], str(run)) for run in row["runs"]}
    return [f"{path}: overlapped by run {run}, not declared there" for path, run in sorted(found)]


def deleted_paths(rd: Path) -> set:
    """The paths the run dir `rd` records as deleted by the run."""
    try:
        raw = (Path(rd) / DELETIONS_FILE).read_text(encoding="utf-8")
    except OSError:
        return set()
    out: set = set()
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("path"), str):
            out.add(row["path"])
    return out


def blobs(rd: Path, path: str) -> set:
    """Blob shas of `path` an EM recorded as a hand edit in the run dir `rd`. invariant: unlike a print, such a blob
    explains lines even when it equals the tree: the EM asserted those bytes as the run's own."""
    return _row_values(rd, path, "blob")


def accepted_blobs(rd: Path, path: str) -> set:
    """Digests (`kept_work.blob_sha` of the file bytes) of `path` the EM accepted whole in the run dir `rd`."""
    return _row_values(rd, path, "accepted")


def _row_values(rd: Path, path: str, field: str) -> set:
    from coordinator_core.ops.dispatch_emit import run_write_prints

    key = run_write_prints._norm(path)
    out: set = set()
    try:
        raw = (Path(rd) / HAND_EDITS_FILE).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("kind") == HAND_EDIT_KIND and run_write_prints._norm(str(row.get("path"))) == key:
            if isinstance(row.get(field), str) and row[field]:
                out.add(row[field])
    return out


def shell_edit_note(root: Path, run_id: object, paths: object) -> str:
    """Why a run's own shell edit can lack a record. Names each of `paths` the run's
    `own-edit-misses.jsonl` reports, with the reported reason."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    note = "A shell edit is recorded only when no other writer can have made it."
    try:
        text = (record_dir(root, run_id) / MISSES_FILE).read_text(encoding="utf-8") if isinstance(run_id, str) and safe_id(run_id) else ""
    except (OSError, ValueError):
        return note
    base = Path(root).resolve().as_posix().lower().rstrip("/") + "/"
    wanted = {run_write_prints._norm(str(p)): p for p in paths}
    found: dict = {}
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        named = row.get("path") if isinstance(row, dict) else None
        if not isinstance(named, str):
            continue
        named = named.replace("\\", "/")
        key = run_write_prints._norm(named[len(base):] if named.lower().startswith(base) else named)
        if key in wanted:
            found[wanted[key]] = " ".join(str(row.get(k)) for k in ("tool", "reason") if row.get(k))
    named_paths = "; ".join(f"{p} ({why})" if why else p for p, why in sorted(found.items()))
    return f"{note} {MISSES_FILE} names an unrecorded edit of {named_paths}." if named_paths else note


def chain_homes(root: Path, run_id: str) -> list:
    """The record dirs of `run_id` and its `resumed_from` predecessors, nearest first."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    out = []
    for rid in (run_id, *_resumed_chain(Path(root), run_id)):
        try:
            out.append(record_dir(root, rid))
        except ValueError:
            continue
    return out


def adopted_blobs(root: Path, run_id: str) -> dict:
    """`{path: {"blob": sha | None, "head": sha | None, "entries": n}}`: per path the raw bytes the first stage of
    the run's chain adopted (None: absent), HEAD's blob then, and how many journal entries those bytes already
    hold. {} when no stage recorded one or the record is unreadable."""
    for home in chain_homes(root, run_id):
        try:
            paths = json.loads((home / ADOPTED_FILE).read_text(encoding="utf-8"))["paths"]
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            return {}
        return {p: s for p, s in paths.items() if isinstance(s, dict)} if isinstance(paths, dict) else {}
    return {}


def _declared_by_an_earlier_stage(homes: list, key: str = "writes") -> set:
    out: set = set()
    for home in homes:
        try:
            doc = json.loads((home / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        out.update(p for p in doc.get("session_adopted") or () if isinstance(p, str))
        for row in doc.get("rows") or ():
            if isinstance(row, dict):
                out.update(p for p in row.get(key) or () if isinstance(p, str))
    return out


def record_adopted(root: Path, run_id: str, paths: list, sizing_rel: object = None) -> None:
    """Record the present bytes of each of `paths` as adopted by this stage of `run_id`. Call it before the stage
    writes its manifest. A path another run's withheld print holds is not recorded.

    invariant: a path is captured only by the first stage that names it. A later stage of the chain carries the
    recorded blob, and a path an earlier stage declared with no record stays unrecorded: capturing it then would
    adopt what somebody typed in between."""
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit import own_edit_journal, write_baseline

    root = Path(root)
    carried = adopted_blobs(root, run_id)
    homes = chain_homes(root, run_id)
    if not homes:
        return
    fresh = [p for p in dict.fromkeys(paths) if p not in carried]
    if fresh:
        earlier = _declared_by_an_earlier_stage(homes)
        fresh = [p for p in fresh if p not in earlier]
    specs = dict(carried)
    if fresh:
        captured = write_baseline.capture(root, fresh)
        kept = write_baseline.exclude_halted_withheld(root, captured, sizing_rel, run_id)
        head = head_blobs(root, fresh)
        journal = own_edit_journal.entries(homes[0])
        for p in fresh:
            if p in kept:
                specs[p] = {
                    "blob": captured[p], "head": head[p][1] if p in head else None, "entries": len(journal.get(p, ())),
                }
    if specs and (fresh or not (homes[0] / ADOPTED_FILE).is_file()):
        homes[0].mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(homes[0] / ADOPTED_FILE, json.dumps({"paths": specs}, sort_keys=True).encode("utf-8"))


def _files_under(root: Path, folder: str) -> object:
    """Repo-relative files under `folder`, bytecode caches skipped; None past `FOLDER_LISTING_CAP`."""
    out: list = []
    for parent, dirs, names in os.walk(Path(root) / folder):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
        out += [(Path(parent) / n).relative_to(root).as_posix() for n in names]
        if len(out) > FOLDER_LISTING_CAP:
            return None
    return sorted(out)


def _recorded_folders(root: Path, run_id: str) -> dict:
    for home in chain_homes(root, run_id):
        try:
            folders = json.loads((home / FOLDERS_FILE).read_text(encoding="utf-8"))["folders"]
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            return {}
        return folders if isinstance(folders, dict) else {}
    return {}


def record_folders(root: Path, run_id: str, folders: list) -> None:
    """Record the files present under each declared folder. As with `record_adopted`, only the first stage that names
    a folder lists it, and it runs before the stage writes its manifest."""
    homes = chain_homes(root, run_id)
    if not homes:
        return
    listed = dict(_recorded_folders(root, run_id))
    earlier = _declared_by_an_earlier_stage(homes, "writes_under")
    fresh = [f for f in dict.fromkeys(str(f).replace("\\", "/").rstrip("/") for f in folders) if f and f not in listed and f not in earlier]
    listed.update({f: _files_under(Path(root), f) for f in fresh})
    if listed and (fresh or not (homes[0] / FOLDERS_FILE).is_file()):
        homes[0].mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(homes[0] / FOLDERS_FILE, json.dumps({"folders": listed}, sort_keys=True).encode("utf-8"))


def new_in_folders(root: Path, run_id: str, folders: object = None) -> list:
    """The files HEAD lacks that are under a declared folder now and were not when the stage listed it; `folders`
    narrows the answer. A folder with no listing answers nothing."""
    from coordinator_core.authoring_leaks import HeadView

    wanted = None if folders is None else {str(f).replace("\\", "/").rstrip("/") for f in folders}
    found: list = []
    for folder, before in _recorded_folders(root, run_id).items():
        if isinstance(before, list) and (wanted is None or folder in wanted):
            found += sorted(set(_files_under(Path(root), folder) or ()) - set(before))
    found = list(dict.fromkeys(found))
    head = HeadView(Path(root), found) if found else None
    return [p for p in found if head.entry(p) is None]


def held_by_another(root: Path, run_id: str, session_id: object, path: str) -> bool:
    """True when another run's record or another session's write claim, live or not, names `path`, or the claims
    cannot be read."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner
    from coordinator_core.session import claim_index, touch_record

    try:
        if co_tenant_owner.peer_hunk_runs(Path(root), path, exclude_run_id=run_id):
            return True
        found = claim_index.lookup([path], cwd=str(root))
        kinds = (getattr(found, "recorded_kind", None) or {}).get(path, {})
        return any(
            sid != session_id and touch_record.kind_blocks_a_peer_commit(kinds.get(sid)) for sid in found.get(path, ())
        )
    except Exception:  # noqa: BLE001 -- an unreadable claim is not absence of one
        return True
