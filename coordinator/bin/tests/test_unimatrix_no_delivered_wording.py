"""Sweep: no unimatrix surface renders delivered/reached/injected as an observed-state claim.

AST walk of string literals in the unimatrix sources. Docstrings, dict keys, subscript
indexes, `.get`/`.pop` key arguments and comparison operands are wire-read positions and
are skipped; every other literal containing the banned words must be allow-listed.
"""
import ast
import re
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent
BANNED = re.compile(r"\b(delivered|reached|injected)\b", re.IGNORECASE)

# (file name, literal substring) -> one-line reason.
ALLOW = {
    ("unimatrix-peer-router.py", "[unimatrix-peer-agy] not delivered"):
        "legacy refusal prefix kept in NOT_HANDED_PREFIXES for older-build peers",
    ("unimatrix-passphrase.py", "cannot be reached"):
        "network/CLI reachability, not a delivery claim",
    ("unimatrix-inbound-gate.py", "reached at "):
        "network reachability of the gate peer",
    ("unimatrix-peer-router.py", "transport capacity reached: "):
        "capacity limit, not a delivery claim",
    ("unimatrix-peer-router.py", " reached ("):
        "the cap that capacity refusal names, not a delivery claim",
    ("unimatrix-peer-router.py", "TRANSPORT-REPLY-ALREADY-DELIVERED"):
        "router log tag, never rendered to a sender",
    ("unimatrix-peer-router.py", "INJECTED"):
        "router log tag, never rendered to a sender",
    ("unimatrix-peer-router.py", "injected"):
        "internal echo-state tag mapped to the observed words before any render",
    ("unimatrix-peer-codex.py", "not re-delivered"):
        "peer log kind for a receipt line, never a sender-facing state",
    ("unimatrix-peer-codex.py", "delivered"):
        "withdraw_native result value the router compares, never rendered",
    ("unimatrix-peer-router.py", "queued-late-after-timeout"):
        "router LATE_OUTCOME wire value in the outcomes map, matched by the sender by prefix",
    ("unimatrix-send.py", "session: a registered Claude session reached over its own socket"):
        "legend describes the socket route taken, not an observed state",
    ("unimatrix-send.py", "the message may have reached it, check before resending"):
        "hedged unconfirmed notice, makes no delivery claim",
    ("muse.py", "delivered-native"):
        "Muse wire value read from receipts older builds wrote",
    ("muse.py", "delivered"):
        "legacy custody directory name older builds wrote",
    ("muse.py", ".delivered"):
        "file suffix of a finished custody record, never rendered",
    ("message_status.py", "delivered"):
        "legacy custody name, tuple LEGACY_CUSTODY",
    ("message_status.py", "injected"):
        "Codex event wire name, mapped to queued",
    ("unimatrix-codex-held-drain.py", "delivered-hook"):
        "router outcome wire value written by the hook drain, read by prefix",
    ("unimatrix-peer-router.py", "delivered-hook"):
        "router outcome wire value for a hook-drain handoff",
    ("unimatrix-peer-router.py", "delivered-after-timeout"):
        "router DELIVERED_LATE_OUTCOME wire value",
    ("unimatrix-peer-router.py", "could not be delivered; not sent"):
        "refusal: states the reply was not sent, makes no delivery claim",
    ("unimatrix-send.py", "delivered"):
        "outcome-prefix wire constant matched against router outcomes",
    ("unimatrix-send.py", "delivered-after-timeout"):
        "router DELIVERED_LATE_OUTCOME wire value",
    ("unimatrix-send.py", "INJECTED"):
        "router log tag matched when reading evidence, never rendered",
    ("unimatrix-send.py", "a late echo reads delivered"):
        "help text naming the router echo wire word",
    ("unimatrix-send.py", " is dormant, delivered at its next turn; hold expires "):
        "held message: follows `not yet read` and says when it will be handed over",
    ("unimatrix-send.py", "lost, not delivered; "):
        "lost-outcome notice: negative claim",
    ("unimatrix-send.py", "delivered late to "):
        "late echo evidence rendered from a router echo row, not an inferred state",
    ("message_status.py", "INJECTED"):
        "router log event name, mapped to queued",
    ("message_status.py", "never delivered"):
        "lost-outcome description: negative claim",
    ("message_status.py", "delivered to "):
        "describe renders a delivery proved by router-log evidence",
}


EXACT = {("muse.py", "delivered-native"), ("muse.py", "delivered"), ("muse.py", ".delivered"), ("message_status.py", "delivered"),
         ("unimatrix-peer-router.py", "queued-late-after-timeout"),
         ("unimatrix-peer-router.py", "injected"), ("unimatrix-peer-router.py", "INJECTED"),
         ("message_status.py", "injected"), ("message_status.py", "INJECTED"),
         ("unimatrix-send.py", "delivered"), ("unimatrix-send.py", "INJECTED"),
         ("unimatrix-peer-codex.py", "delivered")}


def _allowed(name, value):
    return any(name == f and (value == lit if (f, lit) in EXACT else lit in value) for (f, lit) in ALLOW)


def _sources():
    files = sorted(BIN.glob("unimatrix-*.py")) + [BIN / "muse-coordinator.py"]
    files += sorted((BIN / "_unimatrix").rglob("*.py"))
    return [f for f in files if f.is_file()]


def _skipped_ids(tree):
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                skip.add(id(body[0].value))
        elif isinstance(node, ast.Dict):
            skip.update(id(k) for k in node.keys if k is not None)
        elif isinstance(node, ast.Subscript):
            skip.add(id(node.slice))
        elif isinstance(node, ast.Compare):
            skip.update(id(n) for n in [node.left, *node.comparators])
            for n in [node.left, *node.comparators]:
                if isinstance(n, (ast.Tuple, ast.List, ast.Set)):
                    skip.update(id(e) for e in n.elts)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"get", "pop", "setdefault"} and node.args:
                skip.add(id(node.args[0]))
    return skip


def _offenders():
    found = []
    for path in _sources():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        skip = _skipped_ids(tree)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            if id(node) in skip or not BANNED.search(node.value):
                continue
            if _allowed(path.name, node.value):
                continue
            found.append(f"{path.name}:{node.lineno}: {node.value[:90]!r}")
    return found


def test_sources_are_found():
    names = {p.name for p in _sources()}
    assert "unimatrix-send.py" in names and "message_status.py" in names


def test_no_surface_renders_delivered_reached_injected():
    assert _offenders() == []


def test_allow_list_entries_still_exist():
    for (fname, lit), reason in ALLOW.items():
        assert reason
        matches = [p for p in _sources() if p.name == fname]
        assert matches, fname
        literals = [n.value for p in matches for n in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
                    if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        assert any(lit in v for v in literals), (fname, lit)


def test_sweep_refuses_a_rendered_claim():
    tree = ast.parse("print('Message delivered to x')")
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.Constant))
    assert id(node) not in _skipped_ids(tree) and BANNED.search(node.value)


def test_sweep_skips_wire_read_positions():
    tree = ast.parse('d = {"reached": 1}\nx = r.get("reached")\nif s == "injected":\n    pass\n')
    skip = _skipped_ids(tree)
    consts = [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert consts and all(id(n) in skip for n in consts)
