"""Scope the fleet's optional Claude Code tools to the repos that need them.

Writes, absent-only, Chrome control off in the user `settings.json` and, per fleet repo, claude.ai
connector, Example-Game-Repo plugin and Example-Game-Repo MCP-server switches in `<repo>/.claude/settings.local.json`.
A ledger records exactly what was written so `revert` undoes only that. `python3 -m
coordinator_core.install.need_to_have_tools --check | --apply | --revert`. Stdlib plus in-repo
helpers; no subprocess.

Invariants: a key present in a repo's committed `settings.json`, or in the target file and absent
from the ledger, is the operator's and is never touched; a ledger value that changed or vanished is
an operator takeover and is never written again; `~/.claude.json` and committed settings are never
written.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.install.write_surface import (
    ShapedClause,
    WriteSurfaceDeclaration,
    WriteSurfaceEntry,
)

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="need-to-have-tools",
    source_module="coordinator_core.install.need_to_have_tools",
    clauses=(
        ShapedClause(
            discovered_by="apply (user settings.json plus each fleet repo's .claude/settings.local.json)",
            entry_template=WriteSurfaceEntry(
                kind="structured-file-key",
                path="<settings-target>",
                key="<managed-keys>",
                reason="absent-only tool switches; the ledger records each value written",
            ),
        ),
        ShapedClause(
            discovered_by="apply (the need-to-have-tools ledger under the machine-local dir)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<ledger-path>",
                reason="records every value this writer set so revert undoes only those",
            ),
        ),
        ShapedClause(
            discovered_by="apply (a settings.local.json this writer created in a fleet repo)",
            entry_template=WriteSurfaceEntry(
                kind="line-membership",
                path="<repo>/.git/info/exclude",
                key="<exclude-line>",
                reason="keeps a settings.local.json this writer created out of the repo's untracked list",
            ),
        ),
    ),
)

LEDGER_NAME = "need-to-have-tools.json"
EXCLUDE_LINE = ".claude/settings.local.json"
_CFC_ENV = "CLAUDE_CODE_ENABLE_CFC"
_DISABLE_CONNECTORS = "disableClaudeAiConnectors"

# trap: assembled from fragments, the publish depersonalizer rewrites these codenames as substrings.
_MARKETPLACE = "claude-unreal-" + "holo" + "deck"
_HOLO = "holo" + "deck"
_HOLO_SERVER = _HOLO + "-control"
_EXAMPLE_STORE_REPO = "delp" + "hi_store"

_ABSENT = object()
_RETRIES = 3


class _Unusable(Exception):
    """A settings file or ledger this writer will not touch."""


@dataclass(frozen=True)
class _Item:
    """One managed value: a scalar at `path`, or a `{"serverName": member}` entry of the list at `path[0]`."""

    id: str
    path: tuple[str, ...]
    want: object
    member: str | None = None


def _plugin_keys() -> tuple[str, ...]:
    from coordinator_core.ops import verify_ue_overrides as v

    return tuple(v._EXPECTED_KEYS) + (v._EITHER_VENDOR_GAME_DEV[0],)


def _norm(name: str) -> str:
    return name.strip().lower().replace("-", "_")


def _is_example_store_repo(slug: str, root: Path) -> bool:
    from coordinator_core.install.repo_discovery import remote_repo_name

    names = [slug, remote_repo_name(root)]
    return any(n and _norm(n) == _EXAMPLE_STORE_REPO for n in names)


def _is_ue(root: Path) -> bool:
    from coordinator_core.project_type_check import check_root

    verdict = check_root(root)
    return bool(verdict["markers"]) or verdict["declared_ue"] is True


def _server_entry() -> dict:
    return {"serverName": _HOLO_SERVER}


def _default_repos() -> dict[str, Path]:
    from coordinator_core.install.rag_fleet_registration import fleet_repo_roots

    return fleet_repo_roots()


def _default_config_dir() -> Path:
    from coordinator_core import _settings_home

    return _settings_home.claude_config_dir()


def _default_ledger() -> Path:
    from coordinator_core import _settings_home

    return _settings_home.machine_local_dir() / LEDGER_NAME


def _get(doc: dict, item: _Item) -> object:
    if item.member is not None:
        lst = doc.get(item.path[0], _ABSENT)
        if lst is _ABSENT:
            return _ABSENT
        if not isinstance(lst, list):
            raise _Unusable(f"{item.path[0]} is not a list")
        for entry in lst:
            if isinstance(entry, dict) and entry.get("serverName") == item.member:
                return entry
        return _ABSENT
    node = doc
    for key in item.path[:-1]:
        node = node.get(key, _ABSENT)
        if node is _ABSENT:
            return _ABSENT
        if not isinstance(node, dict):
            raise _Unusable(f"{key} is not an object")
    return node.get(item.path[-1], _ABSENT)


def _set(doc: dict, item: _Item, value: object) -> list[tuple[str, ...]]:
    """Write `value`; return the container paths that did not exist before."""
    created: list[tuple[str, ...]] = []
    if item.member is not None:
        key = item.path[0]
        if key not in doc:
            doc[key] = []
            created.append((key,))
        lst = doc[key]
        for i, entry in enumerate(lst):
            if isinstance(entry, dict) and entry.get("serverName") == item.member:
                lst[i] = copy.deepcopy(value)
                return created
        lst.append(copy.deepcopy(value))
        return created
    node = doc
    for i, key in enumerate(item.path[:-1]):
        if key not in node:
            node[key] = {}
            created.append(item.path[: i + 1])
        node = node[key]
    node[item.path[-1]] = value
    return created


def _remove(doc: dict, item: _Item) -> None:
    if item.member is not None:
        lst = doc.get(item.path[0])
        if isinstance(lst, list):
            for i, entry in enumerate(lst):
                if isinstance(entry, dict) and entry.get("serverName") == item.member:
                    del lst[i]
                    return
        return
    node = doc
    for key in item.path[:-1]:
        node = node.get(key)
        if not isinstance(node, dict):
            return
    node.pop(item.path[-1], None)


def _prune(doc: dict, path: tuple[str, ...]) -> None:
    """Delete the container at `path` when it is empty."""
    node = doc
    for key in path[:-1]:
        node = node.get(key)
        if not isinstance(node, dict):
            return
    leaf = node.get(path[-1])
    if isinstance(leaf, (dict, list)) and not leaf:
        del node[path[-1]]


def _st(value: object) -> dict:
    return {"present": False} if value is _ABSENT else {"present": True, "value": value}


def _matches(cur: object, st: dict) -> bool:
    if not st.get("present"):
        return cur is _ABSENT
    return cur is not _ABSENT and cur == st.get("value")


def _ours(rec: dict, cur: object) -> bool:
    if rec["state"] == "written":
        return _matches(cur, rec["want"])
    return _matches(cur, rec["want"]) or _matches(cur, rec["was"])


def _pending(want: object, was: object) -> dict:
    return {"state": "pending", "want": _st(want), "was": _st(was)}


def _decide(want: object, cur: object, rec: dict | None, committed_has: bool) -> tuple[str, dict | None, str | None]:
    """The merge rule for one value: (status, new ledger record or None, op None|"set"|"remove")."""
    if committed_has:
        return "operator-kept", rec, None
    if rec is None:
        if cur is not _ABSENT:
            return "operator-kept", None, None
        if want is _ABSENT:
            return "exempt", None, None
        return "write", _pending(want, _ABSENT), "set"
    if rec["state"] == "taken_over":
        return "operator-kept", rec, None
    if not _ours(rec, cur):
        return "operator-kept", {**rec, "state": "taken_over"}, None
    if want is _ABSENT:
        if cur is _ABSENT:
            return "exempt", None, None
        return "write", _pending(want, cur), "remove"
    if cur is not _ABSENT and cur == want:
        if rec["state"] == "written":
            return "applied", rec, None
        return "applied", {"state": "written", "want": _st(want), "was": _st(want)}, None
    return "write", _pending(want, cur), "set"


def _read_doc(path: Path) -> tuple[dict, bytes | None]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        raise _Unusable(f"unreadable ({exc})") from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise _Unusable(f"malformed JSON ({exc})") from exc
    if not isinstance(doc, dict):
        raise _Unusable("not a JSON object")
    return doc, raw


def _read_committed(root: Path) -> dict:
    try:
        return _read_doc(root / ".claude" / "settings.json")[0]
    except _Unusable:
        return {}


def _dump(doc: dict) -> bytes:
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _load_ledger(path: Path) -> dict:
    if not path.exists():
        return {"version": 1, "opted_out": False, "targets": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _Unusable(f"ledger {path} unreadable ({exc})") from exc
    if not isinstance(data, dict) or not isinstance(data.get("targets", {}), dict):
        raise _Unusable(f"ledger {path} is not a ledger object")
    data.setdefault("version", 1)
    data.setdefault("opted_out", False)
    data.setdefault("targets", {})
    return data


def _save_ledger(path: Path, ledger: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, _dump(ledger))


def _plugin_operator_true(key: str, committed: dict, doc: dict, trec: dict | None) -> bool:
    item = _Item(f"enabledPlugins.{key}", ("enabledPlugins", key), _ABSENT)
    if _committed_has(committed, item) and _get(committed, item) is True:
        return True
    cur = _get(doc, item)
    if cur is not True:
        return False
    rec = (trec or {}).get("items", {}).get(item.id)
    return not (rec is not None and rec["state"] != "taken_over" and _ours(rec, cur))


def _is_plugin_source(root: Path) -> bool:
    """A plugin-source or publish-mirror clone: its tree is the installed bytes, so a write breaks byte parity."""
    return any((root / name).exists() for name in (".claude-plugin", ".codex-plugin", "PUBLISH_MIRROR"))


def _repo_items(
    slug: str, root: Path, committed: dict, doc: dict, trec: dict | None, box_has_ue: bool = True
) -> list[_Item]:
    ue = _is_ue(root)
    items = [
        _Item(
            _DISABLE_CONNECTORS,
            (_DISABLE_CONNECTORS,),
            _ABSENT if _is_example_store_repo(slug, root) else True,
        )
    ]
    if not box_has_ue:
        return items
    keys = _plugin_keys()
    for key in keys:
        items.append(_Item(f"enabledPlugins.{key}", ("enabledPlugins", key), True if ue else False))
    operator_true = any(_plugin_operator_true(k, committed, doc, trec) for k in keys)
    deny = _ABSENT if ue or operator_true else _server_entry()
    items.append(_Item(f"deniedMcpServers.{_HOLO_SERVER}", ("deniedMcpServers",), deny, member=_HOLO_SERVER))
    return items


def _user_items() -> list[_Item]:
    return [_Item(f"env.{_CFC_ENV}", ("env", _CFC_ENV), "0")]


def _committed_has(committed: dict, item: _Item) -> bool:
    try:
        return _get(committed, item) is not _ABSENT
    except _Unusable:
        return False


def _union(existing: list, extra: list[tuple[str, ...]]) -> list:
    out = [list(p) for p in existing]
    for path in extra:
        if list(path) not in out:
            out.append(list(path))
    return out


def _new_target() -> dict:
    return {"items": {}, "created": [], "created_file": False, "created_dir": False, "exclude": None}


def _exclude_path(root: Path) -> Path | None:
    git = root / ".git"
    return git / "info" / "exclude" if git.is_dir() else None


def _append_exclude(root: Path, trec: dict, touched: list[Path]) -> None:
    path = _exclude_path(root)
    if path is None:
        return
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if EXCLUDE_LINE in text.splitlines():
        return
    trec["exclude"] = {
        "path": str(path),
        "created_file": not path.exists(),
        "created_dir": not path.parent.exists(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    sep = "" if not text or text.endswith("\n") else "\n"
    atomic_write_bytes(path, (text + sep + EXCLUDE_LINE + "\n").encode("utf-8"))
    touched.append(path)


def _desc(item: _Item) -> str:
    return item.id


def _apply_target(
    target: Path,
    items_for,
    committed: dict,
    ledger: dict,
    ledger_path: Path,
    root: Path | None,
    lines: list[str],
    touched: list[Path],
) -> None:
    """Reconcile one settings file against `items_for(doc, trec)`; a failure here is the caller's to report."""
    tkey = str(target)
    for _ in range(_RETRIES):
        doc, raw = _read_doc(target)
        trec = copy.deepcopy(ledger["targets"].get(tkey) or _new_target())
        items = items_for(doc, trec)
        ops: list[tuple[_Item, str]] = []
        recs_changed = False
        for item in items:
            rec = trec["items"].get(item.id)
            cur = _get(doc, item)
            _, new_rec, op = _decide(item.want, cur, rec, _committed_has(committed, item))
            if new_rec != rec:
                recs_changed = True
                if new_rec is None:
                    trec["items"].pop(item.id, None)
                else:
                    trec["items"][item.id] = new_rec
            if op:
                ops.append((item, op))
        if not ops and not recs_changed:
            return
        work = copy.deepcopy(doc)
        created: list[tuple[str, ...]] = []
        for item, op in ops:
            if op == "set":
                created += _set(work, item, item.want)
            else:
                _remove(work, item)
        trec["created"] = _union(trec["created"], created)
        for path in [tuple(p) for p in trec["created"]]:
            _prune(work, path)
        trec["created"] = [p for p in trec["created"] if _get_path(work, tuple(p)) is not _ABSENT]
        creating = raw is None and bool(ops)
        if creating:
            trec["created_file"] = True
            trec["created_dir"] = not target.parent.exists()
        ledger["targets"][tkey] = trec
        _save_ledger(ledger_path, ledger)
        touched.append(ledger_path)
        if not ops:
            return
        _, raw_again = _read_doc(target)
        if raw_again != raw:
            continue
        if creating and root is not None:
            _append_exclude(root, trec, touched)
            _save_ledger(ledger_path, ledger)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, _dump(work))
        touched.append(target)
        for rec_id in list(trec["items"]):
            rec = trec["items"][rec_id]
            if rec["state"] == "pending":
                if rec["want"]["present"]:
                    rec["state"] = "written"
                else:
                    del trec["items"][rec_id]
        _save_ledger(ledger_path, ledger)
        for item, op in ops:
            lines.append(f"{'wrote' if op == 'set' else 'removed'} {target}: {_desc(item)}")
        return
    lines.append(f"skipped {target}: changed while writing")


def _get_path(doc: dict, path: tuple[str, ...]) -> object:
    node: object = doc
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return _ABSENT
        node = node[key]
    return node


def _targets(repos: dict[str, Path], config_dir: Path) -> Iterator[tuple]:
    """Yield (label, target, root or None, items_for, committed, skip reason)."""
    config_resolved = config_dir.resolve()
    box_has_ue = any(_is_ue(Path(r)) for r in repos.values() if not _is_plugin_source(Path(r)))
    yield (
        "user",
        config_dir / "settings.json",
        None,
        lambda doc, trec: _user_items(),
        {},
        None,
    )
    for slug, root in repos.items():
        root = Path(root)
        if (root / ".claude").resolve() == config_resolved:
            yield slug, root / ".claude" / "settings.local.json", root, None, {}, ".claude is the Claude config directory"
            continue
        if _is_plugin_source(root):
            yield slug, root / ".claude" / "settings.local.json", root, None, {}, "plugin-source or publish-mirror clone"
            continue
        committed = _read_committed(root)
        yield (
            slug,
            root / ".claude" / "settings.local.json",
            root,
            (lambda s, r, c: lambda doc, trec: _repo_items(s, r, c, doc, trec, box_has_ue))(slug, root, committed),
            committed,
            None,
        )


def _journal(touched: list[Path], ledger_path: Path) -> None:
    if not touched:
        return
    from coordinator_core.install import resolution_journal

    seen: list[Path] = []
    for path in touched:
        if path not in seen:
            seen.append(path)
    entries = {0: [], 1: [], 2: []}
    for path in seen:
        if path == ledger_path:
            entries[1].append(WriteSurfaceEntry(kind="file-path", path=str(path)))
        elif path.name == "exclude":
            entries[2].append(WriteSurfaceEntry(kind="line-membership", path=str(path), key=EXCLUDE_LINE))
        else:
            entries[0].append(
                WriteSurfaceEntry(kind="structured-file-key", path=str(path), key="need-to-have-managed-keys")
            )
    for index, group in entries.items():
        if group:
            resolution_journal.record_resolution("need-to-have-tools", index, group)


def apply(
    *,
    repos: dict[str, Path] | None = None,
    config_dir: Path | None = None,
    ledger: Path | None = None,
) -> list[str]:
    """Write the absent managed keys; return one line per value written or removed, plus a `skipped ...` line per
    file or repo left untouched. Writes nothing once the operator has reverted (`opted_out`)."""
    repos = _default_repos() if repos is None else repos
    config_dir = _default_config_dir() if config_dir is None else Path(config_dir)
    ledger_path = _default_ledger() if ledger is None else Path(ledger)
    try:
        led = _load_ledger(ledger_path)
    except _Unusable as exc:
        return [f"skipped everything: {exc}"]
    if led["opted_out"]:
        return []
    lines: list[str] = []
    touched: list[Path] = []
    for label, target, root, items_for, committed, skip in _targets(repos, config_dir):
        if skip:
            lines.append(f"skipped {label}: {skip}")
            continue
        try:
            _apply_target(target, items_for, committed, led, ledger_path, root, lines, touched)
        except _Unusable as exc:
            lines.append(f"skipped {label} {target}: {exc}")
        except OSError as exc:
            lines.append(f"skipped {label} {target}: {exc}")
    _journal(touched, ledger_path)
    return lines


def check(
    *,
    repos: dict[str, Path] | None = None,
    config_dir: Path | None = None,
    ledger: Path | None = None,
) -> tuple[bool, list[str]]:
    """Read-only verdict: (True when every managed key is applied, operator-kept or exempt, one line per target)."""
    repos = _default_repos() if repos is None else repos
    config_dir = _default_config_dir() if config_dir is None else Path(config_dir)
    ledger_path = _default_ledger() if ledger is None else Path(ledger)
    try:
        led = _load_ledger(ledger_path)
    except _Unusable as exc:
        return False, [f"ledger: {exc}"]
    if led["opted_out"]:
        return True, ["opted out: run --apply to resume"]
    ok = True
    lines: list[str] = []
    for label, target, root, items_for, committed, skip in _targets(repos, config_dir):
        if skip:
            lines.append(f"{label}: exempt ({skip})")
            continue
        try:
            doc, _ = _read_doc(target)
            trec = led["targets"].get(str(target))
            parts = []
            for item in items_for(doc, trec):
                rec = (trec or {}).get("items", {}).get(item.id)
                status, _, op = _decide(item.want, _get(doc, item), rec, _committed_has(committed, item))
                if status == "write":
                    status = "missing" if rec is None else "stale"
                    ok = False
                parts.append(f"{item.id}={status}")
            lines.append(f"{label}: " + ", ".join(parts))
        except _Unusable as exc:
            ok = False
            lines.append(f"{label}: unreadable {target}: {exc}")
    return ok, lines


def revert(
    *,
    repos: dict[str, Path] | None = None,
    config_dir: Path | None = None,
    ledger: Path | None = None,
) -> list[str]:
    """Remove every ledger value still equal to what was written, prune what was created, and opt out."""
    ledger_path = _default_ledger() if ledger is None else Path(ledger)
    try:
        led = _load_ledger(ledger_path)
    except _Unusable as exc:
        return [f"skipped everything: {exc}"]
    lines: list[str] = []
    touched: list[Path] = []
    for tkey in list(led["targets"]):
        trec = led["targets"][tkey]
        target = Path(tkey)
        try:
            doc, raw = _read_doc(target)
        except _Unusable as exc:
            lines.append(f"skipped {target}: {exc}")
            continue
        work = copy.deepcopy(doc)
        for rec_id, rec in trec["items"].items():
            item = _item_from_id(rec_id, rec)
            if rec["state"] == "taken_over":
                continue
            if _matches(_get(work, item), rec["want"]):
                _remove(work, item)
                lines.append(f"removed {target}: {rec_id}")
        for path in trec.get("created", []):
            _prune(work, tuple(path))
        if raw is not None and work != doc:
            atomic_write_bytes(target, _dump(work))
            touched.append(target)
        if raw is not None and not work and trec.get("created_file"):
            target.unlink()
            if trec.get("created_dir"):
                _rmdir_if_empty(target.parent)
            touched.append(target)
        exclude = trec.get("exclude")
        if exclude:
            _revert_exclude(exclude, lines, touched)
        del led["targets"][tkey]
        _save_ledger(ledger_path, led)
    led["opted_out"] = True
    _save_ledger(ledger_path, led)
    touched.append(ledger_path)
    _journal(touched, ledger_path)
    return lines


def _item_from_id(rec_id: str, rec: dict) -> _Item:
    if rec_id.startswith("deniedMcpServers."):
        return _Item(rec_id, ("deniedMcpServers",), _ABSENT, member=rec_id.split(".", 1)[1])
    return _Item(rec_id, tuple(_split_id(rec_id)), _ABSENT)


def _split_id(rec_id: str) -> list[str]:
    if rec_id.startswith("enabledPlugins."):
        return ["enabledPlugins", rec_id.split(".", 1)[1]]
    if rec_id.startswith("env."):
        return ["env", rec_id.split(".", 1)[1]]
    return [rec_id]


def _rmdir_if_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


def _revert_exclude(exclude: dict, lines: list[str], touched: list[Path]) -> None:
    path = Path(exclude["path"])
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    kept = [ln for ln in text.splitlines() if ln != EXCLUDE_LINE]
    if len(kept) == len(text.splitlines()):
        return
    if not kept and exclude.get("created_file"):
        path.unlink()
        if exclude.get("created_dir"):
            _rmdir_if_empty(path.parent)
    else:
        atomic_write_bytes(path, ("\n".join(kept) + "\n").encode("utf-8"))
    touched.append(path)
    lines.append(f"removed {path}: {EXCLUDE_LINE}")


def main(argv: list[str] | None = None) -> int:
    """CLI: `--check` exits non-zero on an unexplained missing key; `--apply` and `--revert` honour the machine-mutation switch."""
    parser = argparse.ArgumentParser(prog="need_to_have_tools", description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="report whether every managed key holds")
    group.add_argument("--apply", action="store_true", help="write the absent managed keys (clears a prior opt-out)")
    group.add_argument("--revert", action="store_true", help="undo what this writer wrote and opt out of re-applying")
    args = parser.parse_args(argv)
    if args.check:
        ok, lines = check()
        print("\n".join(lines))
        return 0 if ok else 1
    from coordinator_core.install import substrate

    ledger_path = _default_ledger()
    blocked = substrate._refuse_machine_mutation(
        str(ledger_path), what="write need-to-have tool settings", check_temp_path=False
    )
    if blocked:
        print(f"need_to_have_tools: {blocked}", file=sys.stderr)
        return 2
    if args.revert:
        lines = revert()
    else:
        try:
            led = _load_ledger(ledger_path)
            led["opted_out"] = False
            _save_ledger(ledger_path, led)
        except _Unusable as exc:
            print(f"need_to_have_tools: {exc}", file=sys.stderr)
            return 1
        lines = apply()
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
