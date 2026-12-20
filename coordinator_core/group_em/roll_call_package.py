"""Browsable roll-call package in the Cockpit standup-brief layout.

``render_brief(model)`` is the one layout function (pure string assembly) shared with
``docs/design/roll-call-output/gen_brief.py``. ``build_package`` writes
``<gem-home>/roll-call/<id>/``: ``index.html``, the Cockpit css copied byte-identical, and the
retained ``source/`` record, receipts and documents. Two builds of one record are byte-identical.
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Any, Optional

from coordinator_core.group_em import roll_call, roll_call_document

E = html.escape

#: trap: stays inside the package; `docs/design` is not published, so an installed engine has no copy there.
CSS_DIR = Path(__file__).resolve().parent / "roll_call_css"
CSS_FILES = (Path("theme.css"), Path("components") / "bundle.css")
DEFAULT_WRITER = "by a read-only subagent"
DEFAULT_CLAUSE = "which the engine assembles from each EM's check-in and scout replies"
TONE = {"achievements": ("success", "Achievements"), "good": ("info", "Good news"), "bad": ("destructive", "Bad news")}
_PHASE_NAMES = {"checkin": "check-in", "scout": "scout"}
_LOCAL_BOX = "local"
_UNKNOWN_BOX = "unknown"
_NONE_TEXT = "None reported."


def _who(uid: str, box: str) -> str:
    return (f'<span style="display: inline-flex; gap: 6px; align-items: baseline; flex-wrap: wrap">'
            f'<span class="ox-mono" style="color: var(--foreground-strong)">{E(uid)}</span>'
            f'<span class="ox-meta">on {E(box)}</span></span>')


def _h2(text: str, n: Optional[int] = None, color: str = "var(--foreground-strong)") -> str:
    count = f'<span class="ox-meta">{n}</span>' if n is not None else ""
    return (f'<div style="display: flex; gap: 10px; align-items: baseline; padding-bottom: 10px; border-bottom: 1px solid var(--border)">'
            f'<h2 class="ox-heading" style="font-size: 18px; color: {color}">{E(text)}</h2>{count}</div>')


def _none() -> str:
    return f'<p class="ox-meta" style="margin: 0; padding: 14px 0">{_NONE_TEXT}</p>'


def _news(model: dict, key: str) -> str:
    tone, title = TONE[key]
    rows = model[key]
    items = "".join(
        f'<li style="display: grid; grid-template-columns: 10px 1fr; gap: 12px; padding: 14px 0; border-bottom: 1px solid var(--border)">'
        f'<span aria-hidden="true" style="width: 8px; height: 8px; margin-top: 8px; border-radius: 99px; background: var(--{tone})"></span>'
        f'<div style="display: grid; gap: 4px"><span style="color: var(--foreground)">{E(t)}</span>{_who(u, b)}</div></li>'
        for u, b, t in rows)
    body = f'<ul style="list-style: none; margin: 0; padding: 0">{items}</ul>' if rows else _none()
    return f'<section aria-label="{title}" style="display: grid; gap: 4px; align-content: start">{_h2(title, len(rows))}{body}</section>'


def _progress(model: dict) -> str:
    rows = []
    for goal, uid, frac, label, ref in model["progress"]:
        if frac is None:
            tone = "destructive" if label == "blocked" else "stale"
            bar = f'<span class="ox-pill ox-pill-{tone}" style="justify-self: start">{E(label.capitalize())}</span>'
        else:
            bar = (f'<div style="display: grid; grid-template-columns: 1fr auto; gap: 10px; align-items: center">'
                   f'<div role="img" aria-label="{int(frac*100)} percent" style="height: 8px; border-radius: 99px; background: var(--secondary); overflow: hidden">'
                   f'<div style="width: {int(frac*100)}%; height: 100%; background: var(--primary)"></div></div>'
                   f'<span class="ox-meta" style="color: var(--foreground)">{E(label)}</span></div>')
        refs = f'<span class="ox-meta">{E(ref)}</span>' if ref else ""
        rows.append(f'<li style="display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 8px 24px; padding: 14px 0; border-bottom: 1px solid var(--border); align-items: center">'
                    f'<div style="display: grid; gap: 4px"><span style="color: var(--foreground-strong); font-weight: 500">{E(goal)}</span>'
                    f'<span class="ox-mono" style="font-size: 12px; color: var(--muted-foreground)">{E(uid)}</span></div>'
                    f'<div style="display: grid; gap: 4px">{bar}{refs}</div></li>')
    body = f'<ul style="list-style: none; margin: 0; padding: 0">{"".join(rows)}</ul>' if rows else _none()
    return f'<section aria-label="Progress" style="display: grid; gap: 4px">{_h2("Progress", len(rows))}{body}</section>'


def _blockers(model: dict) -> str:
    rows = "".join(
        f'<li style="display: grid; gap: 6px; padding: 14px 0; border-bottom: 1px solid var(--border)">'
        f'<div style="display: flex; gap: 10px; align-items: baseline; flex-wrap: wrap"><span style="color: var(--foreground-strong); font-weight: 500">{E(t)}</span>'
        f'<span class="ox-pill ox-pill-warning">{E(impact)}</span></div>'
        f'<div style="display: flex; gap: 6px 16px; flex-wrap: wrap"><span class="ox-meta">Stuck: </span>{_who(u, b)}</div>'
        f'<div style="display: flex; gap: 6px; flex-wrap: wrap; align-items: baseline"><span class="ox-meta">Unblocked by</span><span class="ox-mono" style="color: var(--foreground)">{E(owner)}</span></div></li>'
        for t, u, b, owner, impact in model["blockers"])
    body = f'<ul style="list-style: none; margin: 0; padding: 0">{rows}</ul>' if model["blockers"] else _none()
    return f'<section aria-label="Blockers" style="display: grid; gap: 4px; align-content: start">{_h2("Blockers", len(model["blockers"]))}{body}</section>'


def _nexts(model: dict) -> str:
    by_box: dict = {}
    for u, b, t in model["next"]:
        by_box.setdefault(b, []).append((u, t))
    groups = "".join(
        f'<div style="display: grid; gap: 2px; align-content: start"><span class="ox-eyebrow" style="padding: 12px 0 4px">{E(b)}</span>'
        + "".join(f'<div style="display: grid; gap: 2px; padding: 10px 0; border-bottom: 1px solid var(--border)">'
                  f'<span class="ox-mono" style="font-size: 12px; color: var(--muted-foreground)">{E(u)}</span>'
                  f'<span style="color: var(--foreground)">{E(t)}</span></div>' for u, t in items)
        + '</div>' for b, items in by_box.items())
    body = (f'<div style="display: grid; gap: 0 32px; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr))">{groups}</div>'
            if model["next"] else _none())
    return f'<section aria-label="What is next" style="display: grid; gap: 4px">{_h2("What’s next", len(model["next"]))}{body}</section>'


def _asks(model: dict) -> str:
    def item(i: int, u: str, b: str, q: str, ctx: str) -> str:
        context = f'<span class="ox-desc" style="color: var(--muted-foreground)">{E(ctx)}</span>' if ctx else ""
        return (f'<li style="display: grid; grid-template-columns: 32px 1fr; gap: 14px; padding: 16px 0; border-top: 1px solid var(--glass-border)">'
                f'<span style="font-family: var(--font-heading); font-size: 22px; font-weight: 700; color: var(--primary); line-height: 1.1">{i}</span>'
                f'<div style="display: grid; gap: 6px"><span style="font-size: 17px; font-weight: 500; color: var(--foreground-strong)">{E(q)}</span>'
                f'{context}'
                f'<div style="display: flex; gap: 6px; align-items: baseline; flex-wrap: wrap"><span class="ox-meta">Answer in a message to</span>{_who(u, b)}</div></div></li>')

    items = "".join(item(i, u, b, q, ctx) for i, (u, b, q, ctx) in enumerate(model["asks"], 1))
    body = f'<ol style="list-style: none; margin: 0; padding: 0">{items}</ol>' if model["asks"] else _none()
    return (f'<section aria-label="Asks for the PM" style="display: grid; gap: 6px; padding: 24px 28px 12px; border-radius: var(--radius-panel); background: var(--accent-tint); border: 1px solid var(--primary)">'
            f'<div style="display: flex; gap: 10px; align-items: baseline"><h2 class="ox-heading" style="font-size: 18px; color: var(--primary)">Asks for the PM</h2><span class="ox-meta">{len(model["asks"])}</span></div>'
            f'{body}</section>')


def render_brief(model: dict, width: int = 1280, title: str = "Fleet standup brief", canvas: bool = False) -> str:
    """The standup-brief page for ``model`` (the keys of ``gen_brief.SAMPLE``), HTML-escaped throughout.

    ``canvas`` True wraps the page for the design canvas (``x-dc``); False emits plain HTML whose
    stylesheets resolve under ``ds/cockpit/`` beside it. ``width`` below 600 selects the phone layout.
    Optional model keys ``source`` (default ``<gem-home>/roll-call/<id>.md``), ``writer`` and
    ``source_clause`` shape the footer.
    """
    narrow = width < 600
    pad = "28px 20px 48px" if narrow else "64px 72px 80px"
    hl = "28px" if narrow else "40px"
    cov = "".join(f'<div style="display: grid; gap: 2px"><span style="font-family: var(--font-heading); font-size: {"22px" if narrow else "28px"}; font-weight: 700; color: var(--foreground-strong)">{E(n)}</span>'
                  f'<span class="ox-eyebrow">{E(l)}</span></div>' for n, l in model["coverage"])
    miss = "".join(f'<span class="ox-meta">Missing: <span class="ox-mono">{E(u)}</span> on {E(b)}, {E(why)}.</span>' for u, b, why in model["missing"])
    source = model.get("source") or f'<gem-home>/roll-call/{model["roll_call"]}.md'
    writer = model.get("writer") or DEFAULT_WRITER
    clause = model.get("source_clause") or DEFAULT_CLAUSE
    two = "repeat(auto-fit, minmax(300px, 1fr))"
    if canvas:
        head_extra = '<script src="./support.js"></script>\n'
        style = "<x-dc>\n<helmet>\n<style>\nbody{margin:0;background:var(--background)}\n</style>\n</helmet>\n"
        close = ('</x-dc>\n<script type="text/x-dc" data-dc-script data-props=\'{"$preview":{"width":%d,"height":%d}}\'>\n'
                 'class Component extends DCLogic {\n  renderVals() { return {}; }\n}\n</script>\n' % (width, 4300 if narrow else 2420))
        meta = ""
    else:
        head_extra = ""
        style = ""
        close = ""
        meta = '<meta name="viewport" content="width=device-width, initial-scale=1">\n<style>\nbody{margin:0;background:var(--background)}\n</style>\n'
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
{meta}<title>{E(title)}</title>
{head_extra}<link rel="stylesheet" href="ds/cockpit/theme.css">
<link rel="stylesheet" href="ds/cockpit/components/bundle.css">
</head>
<body>
{style}<div class="ox-app" data-theme="dark" style="{"width: 390px; " if narrow and canvas else ""}min-height: 100vh; background: var(--background)">
<article class="ox-frame" style="max-width: 1180px; margin: 0 auto; box-sizing: border-box; padding: {pad}; display: grid; gap: {"36px" if narrow else "52px"}">
  <header style="display: grid; gap: 14px">
    <span class="ox-eyebrow" style="color: var(--primary)">Fleet standup · {E(model["roll_call"])}</span>
    <h1 style="margin: 0; font-family: var(--font-heading); font-size: {hl}; line-height: 1.12; font-weight: 700; letter-spacing: -0.015em; color: var(--foreground-strong); text-wrap: balance">{E(model["headline"])}</h1>
    <p style="margin: 0; font-size: {"15px" if narrow else "17px"}; line-height: 1.55; color: var(--muted-foreground); max-width: 760px">{E(model["summary"])}</p>
    <span class="ox-meta">{E(model["when"])}</span>
    <div style="display: grid; grid-template-columns: repeat({2 if narrow else 4}, minmax(0, 1fr)); gap: 16px; padding-top: 18px; border-top: 1px solid var(--border)">{cov}</div>
    {miss}
  </header>
  {_asks(model)}
  <div style="display: grid; gap: 40px 48px; grid-template-columns: {two}">{_news(model, "achievements")}{_news(model, "good")}</div>
  <div style="display: grid; gap: 40px 48px; grid-template-columns: {two}">{_news(model, "bad")}{_blockers(model)}</div>
  {_progress(model)}
  {_nexts(model)}
  <footer style="display: grid; gap: 4px; padding-top: 16px; border-top: 1px solid var(--border)">
    <span class="ox-meta">Written for the PM {E(writer)} from <span class="ox-mono">{E(source)}</span>, {E(clause, quote=False)}.</span>
    <span class="ox-meta">Nothing here is clickable on purpose: act by messaging the EM at the Unimatrix ID and machine shown, from wherever you are.</span>
  </footer>
</article>
</div>
{close}</body>
</html>
'''


def _box_of(kind: str, row: dict) -> str:
    if kind == "local":
        return _LOCAL_BOX
    key = row.get("key") or ""
    return str(row.get("box_id") or (key.split(":", 1)[0] if ":" in key else _UNKNOWN_BOX))


def _directory(record: dict) -> tuple:
    """``({id: (label, box)}, [(label, box)])`` for the addressees: ids cover key, name, session id and address."""
    addressees = record.get("addressees", {}) or {}
    by_id: dict = {}
    rows: list = []
    for kind in ("local", "far"):
        for row in addressees.get(kind, []):
            key = row.get("session_id") if kind == "local" else row.get("key")
            label = str(row.get("name") or key or "(unnamed)")
            who = (label, _box_of(kind, row))
            rows.append(who)
            for ident in (key, row.get("name"), row.get("session_id"), row.get("unimatrix_address")):
                if ident:
                    by_id.setdefault(ident, who)
    return by_id, rows


def _phase_gaps(status: dict, by_id: dict) -> list:
    out = []
    for phase in roll_call.PHASES:
        info = (status.get("phases") or {}).get(phase) or {}
        stamp = roll_call_document._iso(info.get("deadline"))
        for row in info.get("missing", []):
            uid, box = by_id.get(row.get("key")) or (str(row.get("name") or row.get("key")), _UNKNOWN_BOX)
            out.append((uid, box, f"no {_PHASE_NAMES[phase]} reply by {stamp}"))
        for key in info.get("late", []):
            uid, box = by_id.get(key) or (str(key), _UNKNOWN_BOX)
            out.append((uid, box, f"{_PHASE_NAMES[phase]} reply arrived after {stamp}"))
    return out


def _blocked(value: Any) -> tuple:
    """``(title, owner, impact)`` of a goal's ``blocked_on`` (text or a what/owner/date mapping)."""
    if isinstance(value, dict):
        return (roll_call_document._text(value.get("what")), roll_call_document._text(value.get("owner")),
                roll_call_document._text(value.get("date")) if value.get("date") else "")
    return roll_call_document._text(value), "unnamed", ""


def deterministic_model(record: dict, status: dict) -> dict:
    """The brief model derived from the record and status alone: counts, gaps and per-EM evidence."""
    by_id, rows = _directory(record)
    phases = status.get("phases") or {}
    total = len(rows)
    machines = {box for _, box in rows}
    coverage = [(str(total), "EMs"), (str(len(machines)), "machines")]
    for phase in roll_call.PHASES:
        got = total - len((phases.get(phase) or {}).get("missing", []))
        coverage.append((f"{got} / {total}", f"{_PHASE_NAMES[phase]} replies"))
    for box in sorted(machines):
        in_box = sum(1 for _, b in rows if b == box)
        for phase in roll_call.PHASES:
            gone = sum(
                1 for row in (phases.get(phase) or {}).get("missing", [])
                if (by_id.get(row.get("key")) or ("", _UNKNOWN_BOX))[1] == box
            )
            coverage.append((f"{in_box - gone} / {in_box}", f"{_PHASE_NAMES[phase]} replies on {box}"))
    model: dict = {
        "roll_call": str(record.get("roll_call_id")),
        "when": " · ".join(
            [f"Created {roll_call_document._iso(record.get('created'))}"]
            + [f"{_PHASE_NAMES[p]} closes {roll_call_document._iso((phases.get(p) or {}).get('deadline'))}"
               for p in roll_call.PHASES]),
        "headline": f"Roll call {record.get('roll_call_id')}",
        "coverage": coverage,
        "missing": _phase_gaps(status, by_id),
        "asks": [], "achievements": [], "good": [], "bad": [], "progress": [], "blockers": [], "next": [],
    }
    for undelivered in status.get("undelivered", []):
        uid, box = by_id.get(undelivered.get("key")) or (str(undelivered.get("name") or undelivered.get("key")), _UNKNOWN_BOX)
        reason = f": {undelivered['reason']}" if undelivered.get("reason") else ""
        model["bad"].append((uid, box, f"Ask not delivered ({undelivered.get('state')}{reason})."))
    for key, name, entries in roll_call_document._sections(record):
        uid, box = by_id.get(key) or by_id.get(name) or (str(name or key), _UNKNOWN_BOX)
        for goal in (entries.get("checkin") or {}).get("goals", []) or []:
            gid = roll_call_document._text(goal.get("goal_id"))
            blocked = goal.get("blocked_on")
            label = "blocked" if blocked else "unmeasured"
            now = goal.get("measured_now")
            model["progress"].append((f"{gid}: {roll_call_document._text(goal.get('target'))}", uid, None, label,
                                      f"now {roll_call_document._text(now)}" if now is not None else ""))
            if blocked:
                title, owner, impact = _blocked(blocked)
                model["blockers"].append((title, uid, box, owner, impact))
            if goal.get("next_lever"):
                model["next"].append((uid, box, f"{gid}: {roll_call_document._text(goal['next_lever'])}"))
        report = (entries.get("scout") or {}).get("report")
        if isinstance(report, dict):
            if report.get("slice_evidence"):
                model["achievements"].append((uid, box, roll_call_document._text(report["slice_evidence"])))
            if report.get("next_action"):
                model["next"].append((uid, box, roll_call_document._text(report["next_action"])))
    gaps = len(model["missing"])
    model["summary"] = (f"{total} EMs on {len(machines)} machine(s) were asked; "
                        + (f"{gaps} reply gap(s) are named below." if gaps else "every check-in and scout reply is in."))
    return model


_BULLET = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(.*\S)\s*$")
_SECTION_KEYS = {
    "asks for the pm": "asks", "asks": "asks", "achievements": "achievements", "good news": "good", "good": "good",
    "bad news": "bad", "bad": "bad", "blockers": "blockers", "progress": "progress",
    "whats next": "next", "what is next": "next", "next": "next",
}
_TRAIL_DASH = re.compile(r"^(.*?)\s*(?:—|–|--|\s-\s)\s*(\S+) on (\S+?)\s*$")
_TRAIL_PAREN = re.compile(r"^(.*?)\s*\((\S+) on ([^\s()]+)\)\s*$")


def _attributed(text: str) -> tuple:
    """``(text, uid, box)``; an unattributed bullet names itself as such."""
    for pattern in (_TRAIL_DASH, _TRAIL_PAREN):
        match = pattern.match(text)
        if match:
            return match.group(1), match.group(2), match.group(3)
    return text, "(unattributed)", _UNKNOWN_BOX


def _frac(text: str) -> Optional[float]:
    token = text.strip()
    try:
        value = float(token[:-1]) / 100 if token.endswith("%") else float(token)
    except ValueError:
        return None
    return value if 0.0 <= value <= 1.0 else None


def _pipes(text: str, n: int) -> list:
    parts = [p.strip() for p in text.split("|")]
    return (parts + [""] * n)[:n]


def _row_for(key: str, text: str) -> Optional[tuple]:
    if key in ("achievements", "good", "bad"):
        body, uid, box = _attributed(text)
        return (uid, box, body)
    if key == "next":
        body, uid, box = _attributed(text)
        return (uid, box, body)
    if key == "asks":
        question, uid_box, context = _pipes(text, 3)
        body, uid, box = _attributed(question if not uid_box else f"{question} — {uid_box}")
        return (uid, box, body, context)
    if key == "blockers":
        title, uid_box, owner, impact = _pipes(text, 4)
        _, uid, box = _attributed(f"x — {uid_box}") if " on " in uid_box else ("", uid_box or "(unattributed)", _UNKNOWN_BOX)
        return (title, uid, box, owner or "unnamed", impact)
    goal, uid, frac, label, ref = _pipes(text, 5)
    value = _frac(frac)
    return (goal, uid or "(unattributed)", value, label or ("unmeasured" if value is None else ""), ref)


def parse_exec(text: str) -> dict:
    """Overrides from an executive rewrite: ``headline``, ``summary`` and per-section row lists.

    ``# title`` is the headline; text before the first ``##`` is the summary; each ``## <section>``
    (asks, achievements, good news, bad news, blockers, progress, what's next) takes its bullets.
    Bullets read ``text — <id> on <machine>``; asks, blockers and progress rows are ``|``-separated.
    Absent or empty parts are left out so the deterministic model fills them.
    """
    out: dict = {}
    section: Optional[str] = None
    summary: list = []
    for line in text.splitlines():
        if line.startswith("## "):
            name = re.sub(r"[^a-z ]", "", line[3:].lower().replace("’", "")).strip()
            section = _SECTION_KEYS.get(name, "")
            continue
        if line.startswith("# ") and not out.get("headline") and section is None:
            out["headline"] = line[2:].strip()
            continue
        if section is None:
            if line.strip():
                summary.append(line.strip())
            continue
        match = _BULLET.match(line)
        if section and match:
            out.setdefault(section, []).append(_row_for(section, match.group(1)))
    if summary:
        out["summary"] = " ".join(summary)
    return {k: v for k, v in out.items() if v}


def _json_text(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _receipts(record: dict, status: dict) -> dict:
    deliveries = status.get("deliveries") or {}
    legs = []
    addressees = record.get("addressees", {}) or {}
    for kind in ("local", "far"):
        for row in addressees.get(kind, []):
            key = row.get("session_id") if kind == "local" else row.get("key")
            legs.append({"key": key, "name": row.get("name"), "side": kind,
                         "delivery": deliveries.get(key) or {"state": "unsent"}})
    legs.sort(key=lambda leg: (leg["side"], str(leg["key"])))
    return {"roll_call_id": record.get("roll_call_id"), "legs": legs, "undelivered": status.get("undelivered", [])}


def _find_ds(ds_dir: Optional[Path]) -> Path:
    if ds_dir is not None:
        return Path(ds_dir)
    return CSS_DIR


def _write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists() or target.read_bytes() != data:
        target.write_bytes(data)


def package_dir(roll_call_id: str, home: Optional[Path] = None) -> Path:
    """``<gem-home>/roll-call/<id>/``."""
    return roll_call.record_path(roll_call_id, home).with_suffix("")


def build_package(roll_call_id: str, home: Optional[Path] = None, ds_dir: Optional[Path] = None) -> Path:
    """Write the browsable package for ``roll_call_id`` and return its ``index.html``.

    Sections come from the stored executive rewrite (``<id>.exec.md``) when it has them, else from
    the record; coverage and per-phase gaps always come from the record. ValueError for an unknown
    or unsafe id; FileNotFoundError when the Cockpit css is not under ``ds_dir``.
    """
    record, status = roll_call_document._load(roll_call_id, home)
    ds = _find_ds(ds_dir)
    css = {rel: (ds / rel) for rel in CSS_FILES}
    for path in css.values():
        if not path.is_file():
            raise FileNotFoundError(f"Cockpit stylesheet not found: {path}")
    out = package_dir(roll_call_id, home)
    model = deterministic_model(record, status)
    exec_file = roll_call_document.exec_path(roll_call_id, home)
    has_exec = exec_file.is_file()
    if has_exec:
        model.update(parse_exec(exec_file.read_text(encoding="utf-8")))
    model["source"] = "source/record.json"
    model["source_clause"] = "the retained roll-call record; delivery receipts are in source/receipts.json"
    model["writer"] = DEFAULT_WRITER if has_exec else "deterministically"
    roll_call_document._write_text_atomic(
        out / "index.html", render_brief(model, 1280, f"Fleet standup brief {roll_call_id}"))
    for rel, path in css.items():
        _write_bytes(out / "ds" / "cockpit" / rel, path.read_bytes())
    roll_call_document._write_text_atomic(out / "source" / "record.json", _json_text(record))
    roll_call_document._write_text_atomic(out / "source" / "receipts.json", _json_text(_receipts(record, status)))
    for retained in (roll_call_document.document_path(roll_call_id, home), exec_file):
        if retained.is_file():
            roll_call_document._write_text_atomic(out / "source" / retained.name, retained.read_text(encoding="utf-8"))
    return out / "index.html"
