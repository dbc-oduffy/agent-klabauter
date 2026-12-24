"""The stray top-level folders on each drive root: kept in a list file until they are gone.

`python -m coordinator_core.hooks.drive_root_strays enrol|accept <path>...`

invariant: a stray never enters the baseline; only `accept`, or a turn with the override set, puts a new name there.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

from coordinator_core._settings_home import settings_home
from coordinator_core.write_guards._drive_root import (
    _is_pinned_general_work,
    configured_drive_roots,
    documented_homes,
    is_checkout_or_link,
    is_documented_home,
)

_LIST_NAME = "drive-root-strays.json"


def baseline_path() -> Path:
    """The drive-root baseline file; `COORDINATOR_DRIVE_ROOT_BASELINE` moves it and the strays list beside it."""
    env = os.environ.get("COORDINATOR_DRIVE_ROOT_BASELINE")
    return Path(env) if env else settings_home() / "state" / "drive-root-baseline.json"


def _strays_path() -> Path:
    return baseline_path().with_name(_LIST_NAME)


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, list)} if isinstance(data, dict) else {}


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _store(strays: dict, baseline: dict, old_strays: dict, old_baseline: dict) -> None:
    """Write what changed, the strays list first."""
    if strays != old_strays:
        _save(_strays_path(), strays)
    if baseline != old_baseline:
        _save(baseline_path(), baseline)


def _top_level_dir_names(root: str) -> set:
    try:
        with os.scandir(root) as it:
            return {e.name for e in it if e.is_dir(follow_symlinks=False)}
    except OSError:
        return set()


def _exempt(path: str, homes: Tuple[str, ...]) -> bool:
    if is_checkout_or_link(path) or is_documented_home(os.path, path, homes):
        return True
    try:
        return _is_pinned_general_work(os.path, path)
    except Exception:
        return False


def update(roots: Iterable[str], *, absorb_new: bool = False) -> Tuple[List[str], List[str]]:
    """(full paths of every stray still present under `roots`, those listed for the first time).

    A root with no baseline is seeded silently; a root listing empty or unreadable changes nothing.
    `absorb_new` puts new unlisted folders into the baseline instead of naming them.
    """
    old_baseline, old_strays = _load(baseline_path()), _load(_strays_path())
    baseline, strays = dict(old_baseline), dict(old_strays)
    homes: Optional[Tuple[str, ...]] = None
    present: List[str] = []
    first: List[str] = []
    for root in roots:
        current = _top_level_dir_names(root)
        if not current:
            continue
        listed = set(strays.get(root, ()))
        known = set(baseline[root]) if root in baseline else current - listed
        new = current - known - listed
        keep = known & current
        candidates = new | (listed & current)
        if candidates and homes is None:
            try:
                homes = documented_homes()
            except Exception:
                homes = ()
        found = {n for n in candidates if not _exempt(os.path.join(root, n), homes or ())}
        if absorb_new:
            keep |= found & new
            found -= new
        baseline[root] = sorted(keep)
        if found:
            strays[root] = sorted(found)
        else:
            strays.pop(root, None)
        present.extend(os.path.join(root, n) for n in sorted(found))
        first.extend(os.path.join(root, n) for n in sorted(found - listed))
    _store(strays, baseline, old_strays, old_baseline)
    return present, first


def _split(raw: str, *tables: dict) -> Tuple[str, str]:
    """(root key, name) of an existing folder directly under a drive root; ValueError otherwise."""
    path = os.path.abspath(raw)
    root, name = os.path.split(path)
    configured = configured_drive_roots()
    if configured:
        under_root = os.path.normcase(root) in {os.path.normcase(os.path.abspath(r)) for r in configured}
    else:
        under_root = os.path.dirname(root) == root
    if not name or not under_root:
        raise ValueError("not directly under a drive root")
    if not os.path.isdir(path):
        raise ValueError("no such folder")
    wanted = os.path.normcase(os.path.abspath(root))
    for key in (*configured, *(k for table in tables for k in table)):
        if os.path.normcase(os.path.abspath(key)) == wanted:
            return key, name
    drive, tail = os.path.splitdrive(root)
    return drive.upper() + tail, name


def main(argv: Optional[Sequence[str]] = None) -> int:
    """`enrol` lists existing folders as strays; `accept` moves PM-named folders into the baseline."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2 or args[0] not in ("enrol", "accept"):
        print("usage: drive_root_strays enrol|accept <path>...", file=sys.stderr)
        return 2
    verb = args[0]
    old_baseline, old_strays = _load(baseline_path()), _load(_strays_path())
    baseline, strays = dict(old_baseline), dict(old_strays)
    targets = []
    for raw in args[1:]:
        try:
            root, name = _split(raw, old_baseline, old_strays)
            if verb == "enrol" and is_checkout_or_link(os.path.join(root, name)):
                raise ValueError("a checkout or link is never a stray")
        except ValueError as exc:
            print(f"refused: {raw}: {exc}", file=sys.stderr)
            return 2
        targets.append((root, name))
    for root, name in targets:
        listed = set(strays.get(root, ()))
        if verb == "enrol":
            listed.add(name)
        else:
            # trap: an unseeded root needs the full seed; a one-name baseline makes every other folder a stray.
            known = set(baseline[root]) if root in baseline else _top_level_dir_names(root) - listed
            baseline[root] = sorted(known | {name})
            listed.discard(name)
        if listed:
            strays[root] = sorted(listed)
        else:
            strays.pop(root, None)
        print(f"{verb}: {os.path.join(root, name)}")
    _store(strays, baseline, old_strays, old_baseline)
    return 0


if __name__ == "__main__":
    sys.exit(main())
