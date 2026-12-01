"""Page the live Group EM about every unfired reviewed baton past `baton_index.PAGE_AFTER_S`.

`tick(root, now)` is called by the warm idle tick (`stranded_wait.on_idle_tick`). At most every `INTERVAL_S`
per repo it refreshes the baton index and, when any overdue baton has not been paged yet, sends the overdue
list, oldest first and uncapped, split across messages by size and never truncated. The send stamps
`.coordinator-local/baton-page.json` only after every message was handed off, so a missing Group EM retries on
the next interval. A baton that stops being overdue drops its stamp, so it pages again if it returns.

A list longer than `BACKLOG_MAX` never floods the Group EM: the first sweep of a repo pages one message of the
oldest `BACKLOG_MAX` plus the count, and every later page lists only the newly overdue batons plus the count
already paged. The session brief lists every unfired baton either way.

File reads and one atomic write; no git, no spawn beyond `send_live_gem`'s own.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core import baton_index
from coordinator_core.atomic_replace import atomic_write_bytes

#: Minimum seconds between ticks per repo.
INTERVAL_S = 300.0

#: Characters per message before the list continues in the next one.
MESSAGE_CHARS = 3000

#: Overdue batons beyond which a page lists only what is new (and the first sweep one message of the oldest).
BACKLOG_MAX = 25

STATE_REL = Path(".coordinator-local") / "baton-page.json"

_last_tick: dict[str, float] = {}


def reset() -> None:
    """Forget the per-repo tick clock (tests)."""
    _last_tick.clear()


def _read_state(root: Path) -> tuple[dict, bool]:
    """`(paged stamps, seeded)`; `seeded` is False until the first page or sweep wrote the state file."""
    try:
        data = json.loads((root / STATE_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, False
    paged = data.get("paged") if isinstance(data, dict) else None
    return (dict(paged) if isinstance(paged, dict) else {}), True


def _write_paged(root: Path, paged: dict) -> None:
    try:
        atomic_write_bytes(
            root / STATE_REL, json.dumps({"paged": paged}, separators=(",", ":")).encode("utf-8"), preserve_mode=False
        )
    except OSError:
        return


def _line(item: baton_index.Unfired) -> str:
    return f"- {item.rel} | {item.title} | plan {item.plan} | overdue since {item.overdue_at}"


def messages(overdue: list, *, earlier: int = 0) -> list[str]:
    """The page text for `overdue` (oldest first): one message per `MESSAGE_CHARS` of lines, every baton in exactly one.
    *earlier* counts overdue batons already paged and not listed."""
    chunks: list[list[str]] = [[]]
    size = 0
    for item in overdue:
        line = _line(item)
        if chunks[-1] and size + len(line) + 1 > MESSAGE_CHARS:
            chunks.append([])
            size = 0
        chunks[-1].append(line)
        size += len(line) + 1
    total = len(chunks)
    head = f"{len(overdue)} reviewed ready batons unfired past {baton_index.PAGE_AFTER_S // 3600}h, oldest first"
    if earlier:
        head += f"; {earlier} earlier overdue batons already paged, all listed in the session brief"
    return [
        f"{head}{f' (part {n}/{total})' if total > 1 else ''}:\n" + "\n".join(lines)
        for n, lines in enumerate(chunks, 1)
    ]


def tick(root: Path, now: Optional[float] = None) -> list:
    """One page pass over `root`; the actions taken (`page`), `[]` when nothing was newly overdue, the interval
    has not elapsed or a send failed. Never raises."""
    moment = time.time() if now is None else now
    try:
        return _tick(Path(root), moment)
    except Exception:  # noqa: BLE001 -- the idle tick must survive a page failure; the next interval retries
        return []


def _tick(root: Path, now: float) -> list:
    from coordinator_core.ops.dispatch_emit import halt_split_tree

    key = str(root)
    last = _last_tick.get(key)
    if last is not None and 0 <= now - last < INTERVAL_S:
        return []
    _last_tick[key] = now
    when = datetime.fromtimestamp(now, timezone.utc)
    overdue = [u for u in baton_index.unfired(root, baton_index.refresh(root, when), when) if u.overdue]
    paged, seeded = _read_state(root)
    overdue_names = {u.name for u in overdue}
    kept = {name: stamp for name, stamp in paged.items() if name in overdue_names}
    new = [u for u in overdue if u.name not in paged]
    if not new:
        if kept != paged or not seeded:
            _write_paged(root, kept)
        return []
    if len(overdue) <= BACKLOG_MAX:
        listed, texts = overdue, messages(overdue)
    elif not seeded and len(new) > BACKLOG_MAX:
        listed = overdue[:BACKLOG_MAX]
        texts = messages(listed)
        texts[0] = (
            f"{len(overdue)} reviewed ready batons unfired past {baton_index.PAGE_AFTER_S // 3600}h at the first "
            f"sweep, all listed in the session brief; the oldest {BACKLOG_MAX}:\n" + texts[0].split("\n", 1)[1]
        )
    else:
        listed, texts = new, messages(new, earlier=len(overdue) - len(new))
    for text in texts:
        if not halt_split_tree.send_live_gem(root, text):
            return []
    _write_paged(root, {**kept, **{u.name: now for u in new}})
    return [{"action": "page", "batons": [u.name for u in listed]}]
