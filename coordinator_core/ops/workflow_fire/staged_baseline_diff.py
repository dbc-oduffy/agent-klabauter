"""Row- and field-level diff of a staged fire's writes against the retained baseline blobs (read-only).

One bounded question: which rows and fields of each staged write differ from the baseline's blob at HEAD. A loss of
local evidence is flagged `regression: local-evidence-loss`, needing owner disposition; nothing here writes, lands or
reconciles. A write that does not parse as row data is left to the blob-prefix line the staged stop already carries.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

BLOB_CAP = 16 * 1024 * 1024
REGRESSION = 'local-evidence-loss'
_ID_KEYS = ('id', 'reqId', 'req_id', 'requirement', 'key', 'name', 'row')
_LOCAL_EVIDENCE = re.compile(r'local|walk', re.IGNORECASE)
_SHOWN_PLAIN_CHANGES = 40
_BATCH = 200
SOURCES_FILE = 'write_sources.json'
UNKNOWN = {'root': None, 'pin': None, 'scope': 'unknown'}


def scope_of(source: Any) -> dict[str, Any]:
    """`{root, pin, scope}` from a write's recorded generation/custody source (`{root, pin, scope?}`), never from its destination path.

    `scope` is the record's own when given, else `archive` when the source root names an archive, else `deploy`;
    no record (or none naming a root) reads `unknown`.
    """
    if not isinstance(source, dict) or not source.get('root'):
        return dict(UNKNOWN)
    root = str(source['root'])
    declared = source.get('scope')
    archived = any(p.lower().startswith('archive') for p in root.replace('\\', '/').split('/') if p)
    scope = declared if isinstance(declared, str) and declared else ('archive' if archived else 'deploy')
    pin = source.get('pin')
    return {'root': root, 'pin': str(pin) if pin else None, 'scope': scope}


def read_sources(repo: Path, run_id: str, paths: list[str], default: Any = None) -> dict[str, Any]:
    """Per-path source records of the run: `write_sources.json` in its record dir (`{path: {root, pin}}`), else the run-level `default`
    (the fire record's declared `--root` and pin) for paths with no entry; a path with neither is absent (scope unknown)."""
    recorded: dict[str, Any] = {}
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        data = json.loads((record_dir(Path(repo), run_id) / SOURCES_FILE).read_text(encoding='utf-8'))
        if isinstance(data, dict):
            recorded = {str(k).replace('\\', '/'): v for k, v in data.items()}
    except (OSError, ValueError):
        pass
    return {p: recorded.get(p, default) for p in paths if recorded.get(p, default)}


def _batch_read(repo: Path, names: list[str]) -> dict[str, bytes | None]:
    """`git cat-file --batch` over `names` (revision expressions), in chunks: name -> blob bytes, None when missing or oversized."""
    from coordinator_core.git.run import run_git

    out: dict[str, bytes | None] = {}
    for start in range(0, len(names), _BATCH):
        chunk = names[start:start + _BATCH]
        result = run_git(['cat-file', '--batch'], cwd=str(repo), input=('\n'.join(chunk) + '\n').encode('utf-8'), binary=True)
        data, pos = result.stdout_bytes, 0
        for name in chunk:
            end = data.find(b'\n', pos)
            if end < 0:
                out[name] = None
                continue
            header = data[pos:end].split(b' ')
            pos = end + 1
            if len(header) != 3 or header[1] != b'blob':
                out[name] = None
                continue
            size = int(header[2])
            out[name] = data[pos:pos + size] if size <= BLOB_CAP else None
            pos += size + 1
    return out


def _parse(path: str, blob: bytes | None) -> Any:
    """The blob parsed as JSON (or YAML for a `.yaml`/`.yml` path); raises ValueError when it is neither."""
    if blob is None:
        raise ValueError('blob unreadable')
    text = blob.decode('utf-8-sig')
    if path.lower().endswith(('.yaml', '.yml')):
        import yaml

        return yaml.safe_load(text)
    return json.loads(text)


def _row_id(row: dict) -> str | None:
    for key in _ID_KEYS:
        if isinstance(row.get(key), (str, int)) and not isinstance(row.get(key), bool):
            return str(row[key])
    return None


def _row_collection(doc: Any) -> tuple[str, dict[str, dict]] | None:
    """The largest id-keyed collection of dict rows in `doc` (a list of rows, or a dict of row dicts), with its key path."""
    best: tuple[str, dict[str, dict]] | None = None

    def consider(where: str, rows: dict[str, dict]) -> None:
        nonlocal best
        if rows and (best is None or len(rows) > len(best[1])):
            best = (where, rows)

    def walk(node: Any, where: str, depth: int) -> None:
        if depth > 4:
            return
        if isinstance(node, list) and node and all(isinstance(r, dict) for r in node):
            ids = [str(_row_id(r)) for r in node if _row_id(r) is not None]
            if len(ids) == len(node) and len(set(ids)) == len(ids):
                consider(where, dict(zip(ids, node)))
        elif isinstance(node, dict):
            kids = list(node.items())
            if len(kids) >= 2 and all(isinstance(v, dict) for _, v in kids) and not any(isinstance(v, (list,)) for v in node.values()):
                consider(where, {str(k): v for k, v in kids})
            for key, value in kids:
                if isinstance(value, (list, dict)):
                    walk(value, f'{where}.{key}' if where else str(key), depth + 1)

    walk(doc, '', 0)
    return best


def _flatten(node: Any, prefix: str = '') -> dict[str, Any]:
    """Leaf values of nested dicts under dotted keys; lists and non-dict nodes are leaves."""
    if not isinstance(node, dict):
        return {prefix: node}
    flat: dict[str, Any] = {}
    for key, value in node.items():
        flat.update(_flatten(value, f'{prefix}.{key}' if prefix else str(key)))
    return flat


def _loses_local_evidence(field: str, old: Any, new: Any) -> bool:
    """True for a local-evidence field going from a truthy value to false/absent, or a count decreasing."""
    if not _LOCAL_EVIDENCE.search(field.rsplit('.', 1)[-1]):
        return False
    if isinstance(old, bool):
        return old and not (new is True)
    if isinstance(old, (int, float)) and old:
        return not isinstance(new, (int, float)) or isinstance(new, bool) or new < old
    return bool(old) and not new


def _field_changes(row: str | None, old: dict, new: dict) -> list[dict]:
    before, after = _flatten(old), _flatten(new)
    changes = []
    for field in sorted(set(before) | set(after)):
        if before.get(field) == after.get(field) and (field in before) == (field in after):
            continue
        change = {'row': row, 'field': field or '$', 'old': before.get(field), 'new': after.get(field)}
        if _loses_local_evidence(field, before.get(field), after.get(field)):
            change['regression'] = REGRESSION
            change['owner_disposition'] = 'required'
        changes.append(change)
    return changes


def diff_documents(path: str, baseline: Any, staged: Any, source: Any = None) -> dict:
    """Changes of `staged` against `baseline`: per-row field changes keyed by row id plus the non-row fields, regressions first."""
    base_rows, new_rows = _row_collection(baseline), _row_collection(staged)
    changes: list[dict] = []
    if base_rows and new_rows and base_rows[0] == new_rows[0]:
        old_by_id, new_by_id = base_rows[1], new_rows[1]
        for rid in sorted(set(old_by_id) | set(new_by_id)):
            if rid not in new_by_id:
                changes.append({'row': rid, 'field': '(row)', 'old': 'present', 'new': 'removed'})
            elif rid not in old_by_id:
                changes.append({'row': rid, 'field': '(row)', 'old': 'absent', 'new': 'added'})
            else:
                changes.extend(_field_changes(rid, old_by_id[rid], new_by_id[rid]))
        shell_old, shell_new = _strip(baseline, base_rows[0]), _strip(staged, base_rows[0])
        changes.extend(_field_changes(None, shell_old, shell_new))
    elif isinstance(baseline, dict) and isinstance(staged, dict):
        changes.extend(_field_changes(None, baseline, staged))
    else:
        raise ValueError('no comparable row or field structure')
    changes.sort(key=lambda c: 0 if c.get('regression') else 1)
    return {'path': path, **scope_of(source), 'changes': changes, 'regressions': sum(1 for c in changes if c.get('regression'))}


def _strip(doc: Any, where: str) -> dict:
    """`doc` with the row collection at key path `where` removed, so the remaining top-level fields diff on their own."""
    if not isinstance(doc, dict):
        return {}
    keys = where.split('.') if where else []
    clone = json.loads(json.dumps(doc, default=str))
    node = clone
    for key in keys[:-1]:
        node = node.get(key, {}) if isinstance(node, dict) else {}
    if keys and isinstance(node, dict):
        node.pop(keys[-1], None)
    return clone


def diff_writes(repo: Path, prints: dict[str, str | None], sources: dict[str, Any] | None = None) -> list[dict]:
    """One entry per written path: its diff against the baseline blob at HEAD, or `{path, unparsed: reason}` when it cannot be compared."""
    paths = sorted(prints)
    names = [f'HEAD:{p}' for p in paths] + [sha for p in paths if (sha := prints[p])]
    blobs = _batch_read(Path(repo), names)
    entries = []
    for path in paths:
        sha = prints[path]
        try:
            if not sha:
                raise ValueError('deleted by the run')
            if blobs.get(f'HEAD:{path}') is None:
                raise ValueError('no baseline blob at HEAD')
            entries.append(diff_documents(path, _parse(path, blobs[f'HEAD:{path}']), _parse(path, blobs.get(sha)), (sources or {}).get(path)))
        except Exception as exc:  # noqa: BLE001 -- an unparseable write falls back to the blob-prefix line
            entries.append({'path': path, **scope_of((sources or {}).get(path)), 'unparsed': str(exc)[:120]})
    return entries


def render(entries: list[dict]) -> str:
    """Report text: every regression by row id and field, each write's tally under its own scope, never merged across scopes."""
    lines = []
    for entry in entries:
        if 'unparsed' in entry:
            continue
        pin = f", pin {entry['pin']}" if entry.get('pin') else ''
        head = (f"{entry['path']} [source root {entry['root'] or 'unrecorded'}{pin}, scope {entry['scope']}]: {len(entry['changes'])} field change(s), "
                f"{entry['regressions']} regression(s) scoped to this {entry['scope']} write only")
        lines.append(head)
        plain = 0
        for change in entry['changes']:
            where = f"row {change['row']}" if change['row'] is not None else 'document'
            text = f"  {where} {change['field']}: {change['old']!r} -> {change['new']!r}"
            if change.get('regression'):
                lines.append(f"{text} regression: {REGRESSION}, owner disposition required")
            elif plain < _SHOWN_PLAIN_CHANGES:
                lines.append(text)
                plain += 1
        if plain >= _SHOWN_PLAIN_CHANGES:
            lines.append('  (further non-regression changes omitted)')
    return '\n'.join(lines)
