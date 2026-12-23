"""Whole-session estimated USD from an incremental per-file offset + token-count cache.

Covers the main transcript, `<session>/subagents/agent-*.jsonl` and
`<session>/subagents/workflows/wf_*/agent-*.jsonl`. A render parses only bytes
appended past each file's cached offset, lists the tree at most once per
_RESCAN_AFTER_SEC, and absorbs at most a byte budget of backlog. The cache holds
token counts, not dollars, so every advance() reprices them from price_table.
Stdlib plus price_table only; no subprocess; advance() never raises to the caller.

    python -m coordinator_core.usage.session_cost --check <transcript>
    python -m coordinator_core.usage.session_cost --catch-up <transcript>
"""

from __future__ import annotations

import glob
import json
import os
import re
import stat
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from coordinator_core.usage.price_table import TOKEN_FIELDS, estimate_usd, price_tokens, tier_threshold

_DEDUPE_WINDOW = 32
BYTE_BUDGET = 3 * 1024 * 1024
CATCH_UP_BYTE_BUDGET = 64 * 1024 * 1024
_RESCAN_AFTER_SEC = 10.0
_ORPHAN_TMP_AFTER_SEC = 300.0

_CACHE_VERSION = 2

# Order of a group's count list; the names are price_tokens' keys.
_COUNT_NAMES = ("input", "output", "cache_read", "cache_write", "write_1h", "ttl_12h")
_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._\[\]-]")
_NAME_MAX = 32


def usage_line(raw: str, n: int) -> Optional[tuple]:
    """(key, model, usage, speed) of one transcript line, or None when it carries no usage dict.

    key is (message.id, requestId), else ("line", n); n must be unique within the file.
    """
    if '"usage"' not in raw:
        return None
    try:
        event = json.loads(raw)
    except ValueError:
        return None
    msg = event.get("message") if isinstance(event, dict) else None
    usage = msg.get("usage") if isinstance(msg, dict) else None
    if not isinstance(usage, dict):
        return None
    mid, rid = msg.get("id"), event.get("requestId")
    key = (mid, rid) if mid is not None or rid is not None else ("line", n)
    speed = usage.get("speed")
    return key, msg.get("model"), usage, speed if isinstance(speed, str) else None


def session_files(session_dir: Path) -> list[Path]:
    """Agent transcripts under session_dir: subagents/ and subagents/workflows/wf_*/; never journal.jsonl."""
    return [Path(p) for p in _agent_paths(str(session_dir))]


def _agent_paths(session_dir: str) -> list[str]:
    """session_files as strings: a render over a thousand files cannot afford a Path per file."""
    out: list[str] = []

    def agents_in(directory: str) -> list[str]:
        try:
            with os.scandir(directory) as it:
                return sorted(e.path for e in it
                              if e.name.startswith("agent-") and e.name.endswith(".jsonl"))
        except OSError:
            return []

    sub = os.path.join(session_dir, "subagents")
    out.extend(agents_in(sub))
    try:
        with os.scandir(os.path.join(sub, "workflows")) as it:
            wf_dirs = sorted(e.path for e in it if e.name.startswith("wf_"))
    except OSError:
        wf_dirs = []
    for d in wf_dirs:
        out.extend(agents_in(d))
    return out


def price_note(models: Iterable[str]) -> Optional[str]:
    """`(no price: a, b)` naming at most two models, then ` +N more`; None when there are none."""
    names = list(models)
    if not names:
        return None
    more = f" +{len(names) - 2} more" if len(names) > 2 else ""
    return f"(no price: {', '.join(names[:2])}{more})"


def _model_name(model: str) -> str:
    """Terminal-safe short name of a model id taken from transcript text."""
    return _NAME_UNSAFE.sub("", model.removeprefix("claude-"))[:_NAME_MAX] or "unknown"


def _ranked_names(tokens_by_model: dict[str, float]) -> list[str]:
    """Names of the models holding tokens, largest first."""
    named: dict[str, float] = {}
    for model, tokens in tokens_by_model.items():
        if tokens:
            name = _model_name(model)
            named[name] = named.get(name, 0) + tokens
    return sorted(named, key=lambda n: (-named[n], n))


def _num(mapping: dict, field: str) -> float:
    v = mapping.get(field)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def _counts(usage: dict) -> list:
    """One message's counts in _COUNT_NAMES order, subsets clamped so that they stay summable."""
    cache_write = _num(usage, "cache_creation_input_tokens")
    long_writes = usage.get("ttl_12h_tokens", 0)
    if type(long_writes) is not int or not 0 <= long_writes <= cache_write:
        long_writes = 0
    split = usage.get("cache_creation")
    hour = _num(split, "ephemeral_1h_input_tokens") if isinstance(split, dict) else 0
    return [_num(usage, "input_tokens"), _num(usage, "output_tokens"),
            _num(usage, "cache_read_input_tokens"), cache_write,
            max(0, min(hour, cache_write - long_writes)), long_writes]


def _add(groups: dict[str, list], gkey: str, counts: list, sign: int = 1) -> None:
    """Add (or with sign=-1 subtract) counts into groups[gkey]; a group left all zero is dropped."""
    total = groups.get(gkey)
    if total is None:
        total = groups[gkey] = [0] * len(_COUNT_NAMES)
    for i, c in enumerate(counts):
        if c:
            total[i] += sign * c
    if not any(total):
        del groups[gkey]


def _empty_cache(session_id: str) -> dict[str, Any]:
    return {"version": _CACHE_VERSION, "session_id": session_id, "scanned_at": 0.0,
            "usd_total": 0.0, "unpriced_tokens": 0, "unpriced_models": [], "cost_note": None,
            "complete": False, "tiers": {}, "groups": {}, "files": {}}


def _load_cache(cache_path: Path, session_id: str) -> dict[str, Any]:
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_cache(session_id)
    if (not isinstance(data, dict) or data.get("version") != _CACHE_VERSION
            or data.get("session_id") != session_id or not isinstance(data.get("files"), dict)
            or not isinstance(data.get("groups"), dict) or not isinstance(data.get("tiers"), dict)):
        return _empty_cache(session_id)
    return data


def _write_cache(cache_path: Path, record: dict[str, Any], sweep: bool = True) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, cache_path)
    if sweep:
        _sweep_orphan_tmp(cache_path)


def _sweep_orphan_tmp(cache_path: Path) -> None:
    """Unlink sibling `{name}.*.tmp` files older than _ORPHAN_TMP_AFTER_SEC; never probes pid liveness."""
    cutoff = time.time() - _ORPHAN_TMP_AFTER_SEC
    try:
        for orphan in cache_path.parent.glob(f"{glob.escape(cache_path.name)}.*.tmp"):
            try:
                if orphan.stat().st_mtime < cutoff:
                    orphan.unlink()
            except OSError:
                continue
    except OSError:
        return


def _apply(cache: dict[str, Any], entry: dict[str, Any], chunk: bytes, base: int) -> None:
    """Fold the complete lines of chunk (starting at absolute offset base) into entry and cache."""
    window: dict[str, list] = entry["window"]
    tiers: dict[str, Optional[int]] = cache["tiers"]
    delta: dict[str, list] = {}  # folded once into the file's and the session's groups
    gkeys: dict[tuple, str] = {}
    pos = 0
    for line in chunk.split(b"\n"):
        start = base + pos
        pos += len(line) + 1
        if not line:
            continue
        parsed = usage_line(line.decode("utf-8", errors="replace"), start)
        if parsed is None:
            continue
        key, model, usage, speed = parsed
        model = model if isinstance(model, str) else ""
        if model not in tiers:
            tiers[model] = tier_threshold(model)
        counts = _counts(usage)
        # The tier is decided per message: prompt = input + cache_read + cache_write.
        over = tiers[model] is not None and counts[0] + counts[2] + counts[3] > tiers[model]
        # A 12h write can make its whole group unpriced, so it never shares a group with other messages.
        parts = (model, speed, over, bool(counts[5]))
        gkey = gkeys.get(parts)
        if gkey is None:
            gkey = gkeys[parts] = json.dumps(parts, separators=(",", ":"))
        if key[0] != "line":
            skey = f"{key[0]}\n{key[1]}"
            prior = window.pop(skey, None)
            if prior is not None:
                _add(delta, prior[0], prior[1], -1)
            window[skey] = [gkey, counts]
            if len(window) > _DEDUPE_WINDOW:
                del window[next(iter(window))]
        _add(delta, gkey, counts)
    for gkey, counts in delta.items():
        _add(entry["groups"], gkey, counts)
        _add(cache["groups"], gkey, counts)


def _keep_newest(entry: dict[str, Any]) -> bool:
    """Shrink a caught-up agent file's window to its newest key, whose message may still gain a row."""
    window = entry["window"]
    if len(window) <= 1:
        return False
    newest = next(reversed(window))
    entry["window"] = {newest: window[newest]}
    return True


def _reset(cache: dict[str, Any], entry: dict[str, Any]) -> None:
    for gkey, counts in entry["groups"].items():
        _add(cache["groups"], gkey, counts, -1)
    entry.update(offset=0, window={}, groups={})


def _reprice(cache: dict[str, Any]) -> bool:
    """Price the session-wide groups at the current table; True when the total or unpriced names changed."""
    usd = 0.0
    unpriced: dict[str, float] = {}
    for gkey, counts in cache["groups"].items():
        model, speed, over = json.loads(gkey)[:3]
        cost = price_tokens(model or None, dict(zip(_COUNT_NAMES, counts)), over_tier=over, speed=speed)
        if cost is None:
            unpriced[model] = unpriced.get(model, 0) + sum(counts[: len(TOKEN_FIELDS)])
        else:
            usd += cost
    names = _ranked_names(unpriced)
    changed = usd != cache.get("usd_total") or names != cache.get("unpriced_models")
    cache.update(usd_total=usd, unpriced_tokens=int(sum(unpriced.values())),
                 unpriced_models=names, cost_note=price_note(names))
    return changed


def advance(transcript_path: str, cache_path: Path, *, now: float, byte_budget: int,
            relist: bool = False) -> dict:
    """Fold bytes appended since the last read into the cache and reprice it.

    Returns {"usd", "complete", "unpriced_tokens", "unpriced_models", "cost_note", "files"}.
    Lists the tree only when the cache is older than _RESCAN_AFTER_SEC or `relist`
    is set; while a backlog remains it keeps reading the already-known files without
    relisting. files is the count of transcripts known (0 = nothing readable).
    """
    result = {"usd": 0.0, "complete": False, "unpriced_tokens": 0, "unpriced_models": [],
              "cost_note": None, "files": 0}
    if not transcript_path:
        return result
    try:
        main = Path(transcript_path)
        cache = _load_cache(cache_path, main.stem)
        # A changed tier threshold invalidates every stored over-tier flag.
        if any(tier_threshold(m) != t for m, t in cache["tiers"].items()):
            cache = _empty_cache(main.stem)
        base = main.parent
        files: dict[str, dict] = cache["files"]
        rescan = relist or now - cache["scanned_at"] >= _RESCAN_AFTER_SEC
        dirty = False
        base_str = str(base)
        prefix = "" if base_str == "." else os.path.join(base_str, "")
        sizes: dict[str, int] = {}
        if rescan:
            for p in (str(main), *_agent_paths(str(main.with_suffix("")))):
                try:
                    info = os.stat(p)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                rel = p[len(prefix):].replace(os.sep, "/") if p.startswith(prefix) else os.path.basename(p)
                sizes[rel] = info.st_size
                if rel not in files:
                    files[rel] = {"offset": 0, "size": 0, "window": {}, "groups": {}}
            cache["scanned_at"] = now
            # Read by statusline's no-engine fast path: before this instant a complete
            # cache needs no advance(), so the render skips importing the engine.
            cache["fresh_until"] = now + _RESCAN_AFTER_SEC
            dirty = True
        elif cache["complete"] and _main_unchanged(cache, main):
            if _reprice(cache):
                _write_cache(cache_path, cache, sweep=False)
            return _summary(cache)
        remaining = max(0, byte_budget)
        complete = True
        for rel, entry in files.items():
            if rescan:
                size = sizes.get(rel)
                if size is None:
                    continue
            elif rel == main.name or entry["size"] > entry["offset"]:
                try:
                    size = os.stat(prefix + rel).st_size
                except OSError:
                    continue
            else:
                size = entry["size"]
            entry["size"] = size
            if size < entry["offset"]:
                _reset(cache, entry)
                dirty = True
            if size <= entry["offset"]:
                if rel != main.name and _keep_newest(entry):
                    dirty = True
                continue
            want = size - entry["offset"]
            if remaining < want:
                complete = False
            if remaining <= 0:
                continue
            with open(prefix + rel, "rb") as handle:
                handle.seek(entry["offset"])
                chunk = handle.read(min(want, remaining))
            cut = chunk.rfind(b"\n")
            if cut < 0:
                # A line longer than the whole budget is never absorbed; the count stays incomplete.
                # A leftover too small for the next line ends this pass instead of opening
                # every remaining file to read nothing from it.
                if len(chunk) < want and remaining < byte_budget:
                    remaining = 0
                continue
            chunk = chunk[:cut + 1]
            _apply(cache, entry, chunk, entry["offset"])
            entry["offset"] += len(chunk)
            remaining -= len(chunk)
            if rel != main.name and entry["offset"] >= size:
                _keep_newest(entry)
            dirty = True
        main_entry = files.get(main.name)
        if main_entry is not None and cache.get("main_size") != main_entry["size"]:
            cache["main_size"] = main_entry["size"]
            dirty = True
        if cache["complete"] != complete:
            dirty = True
        cache["complete"] = complete
        if _reprice(cache):
            dirty = True
        if dirty:
            _write_cache(cache_path, cache, sweep=rescan)
        return _summary(cache)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return result


def _main_unchanged(cache: dict[str, Any], main: Path) -> bool:
    """One stat: the main transcript is still the size the cache's `main_size` recorded."""
    try:
        return os.stat(main).st_size == cache.get("main_size")
    except OSError:
        return True


def _summary(cache: dict[str, Any]) -> dict:
    return {"usd": max(0.0, cache["usd_total"]), "complete": bool(cache["complete"]),
            "unpriced_tokens": max(0, cache["unpriced_tokens"]),
            "unpriced_models": list(cache["unpriced_models"]), "cost_note": cache["cost_note"],
            "files": len(cache["files"])}


def render(result: Optional[dict]) -> Optional[str]:
    """`~$N.NN`, then the cost note; None when nothing was readable."""
    if not result or not result.get("files"):
        return None
    note = result.get("cost_note")
    return f"~${result['usd']:.2f}" + (f" {note}" if note else "")


def _cache_path_for(transcript: Path) -> Path:
    """The status line's cache file for this transcript; the settings home resolves as statusline.py does."""
    new, legacy = (Path.home() / n for n in (".agent-coordinator-settings", ".coordinator-claude-settings"))
    override = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if override and not (new.exists() and os.path.normcase(os.path.normpath(override))
                         == os.path.normcase(os.path.normpath(str(legacy)))):
        home = Path(override)
    else:
        home = legacy if legacy.exists() and not new.exists() else new
    stem = "".join(c for c in transcript.stem if c.isalnum() or c in "-_")
    return home / "state" / "session-cost" / f"{stem}.json"


def _latest_rows(path: Path, end: int) -> dict:
    """{key: (model, usage, speed)} of the complete lines below `end`; the last row of a key wins."""
    latest: dict = {}
    pos = 0
    try:
        with open(path, "rb") as handle:
            for line in handle:
                start, pos = pos, pos + len(line)
                if pos > end:
                    break
                parsed = usage_line(line.decode("utf-8", errors="replace"), start)
                if parsed is not None:
                    latest[parsed[0]] = parsed[1:]
    except OSError:
        return latest
    return latest


def check(transcript: Path, cache_path: Path) -> Optional[dict]:
    """Compare the cached figure with a full per-message count of the same bytes; None without a cache.

    A separate count from _apply: it rereads the whole session, so it is run by hand only.
    """
    cache = _load_cache(cache_path, transcript.stem)
    if not cache["files"]:
        return None
    base = transcript.parent
    offsets = {rel: entry["offset"] for rel, entry in cache["files"].items()}
    for path in (transcript, *session_files(transcript.with_suffix(""))):
        if path.is_file():
            rel = path.relative_to(base).as_posix() if path.is_relative_to(base) else path.name
            offsets.setdefault(rel, 0)
    full = duplicate_usd = 0.0
    uncounted = us_only = searches = 0
    by_model: dict[str, dict] = {}
    unpriced: dict[str, float] = {}
    seen: set = set()
    duplicates: set = set()
    for rel, offset in offsets.items():
        try:
            uncounted += max(0, os.stat(base / rel).st_size - offset)
        except OSError:
            continue
        for key, (model, usage, speed) in _latest_rows(base / rel, offset).items():
            model = model if isinstance(model, str) else ""
            usd = estimate_usd(model, usage, speed) if model else None
            tokens = int(sum(_num(usage, f) for f in TOKEN_FIELDS))
            row = by_model.setdefault(model or "unknown", {"usd": None, "messages": 0, "tokens": 0})
            row["messages"] += 1
            row["tokens"] += tokens
            if usd is None:
                unpriced[model] = unpriced.get(model, 0) + tokens
            else:
                row["usd"] = (row["usd"] or 0.0) + usd
                full += usd
            us_only += usage.get("inference_geo") == "us"
            server = usage.get("server_tool_use")
            searches += int(_num(server, "web_search_requests")) if isinstance(server, dict) else 0
            if key[0] != "line":
                if key in seen:
                    duplicates.add(key)
                    duplicate_usd += usd or 0.0
                seen.add(key)
    shown = max(0.0, cache["usd_total"])
    return {"shown_usd": shown, "full_usd": full,
            "equal": round(shown, 2) == round(full, 2) or abs(shown - full) < 0.005,
            "by_model": by_model, "unpriced_models": _ranked_names(unpriced),
            "uncounted_bytes": uncounted,
            "cross_file_duplicates": {"count": len(duplicates), "usd": duplicate_usd},
            "us_only_messages": us_only, "web_searches": searches}


def main(argv: Optional[list[str]] = None) -> int:
    """`--check` prints one JSON object; `--catch-up` exits 3 while bytes remain. Exit 2: nothing to read."""
    import argparse

    parser = argparse.ArgumentParser(prog="coordinator_core.usage.session_cost")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", metavar="TRANSCRIPT")
    action.add_argument("--catch-up", metavar="TRANSCRIPT")
    args = parser.parse_args(argv)
    transcript = Path(args.check or args.catch_up)
    cache_path = _cache_path_for(transcript)
    if args.check:
        report = check(transcript, cache_path)
        if report is None:
            print(f"no cost cache for session {transcript.stem}: {cache_path}", file=sys.stderr)
            return 2
        print(json.dumps(report))
        return 0
    result = advance(str(transcript), cache_path, now=time.time(),
                     byte_budget=CATCH_UP_BYTE_BUDGET, relist=True)
    if not result["files"]:
        print(f"nothing readable at {transcript}", file=sys.stderr)
        return 2
    left = sum(max(0, e["size"] - e["offset"])
               for e in _load_cache(cache_path, transcript.stem)["files"].values())
    print(f"bytes left: {left}")
    return 0 if result["complete"] else 3


if __name__ == "__main__":
    sys.exit(main())
