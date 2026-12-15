"""Ratchet: every handler module tracked at HEAD that binds an op key is registered on all surfaces at HEAD."""

from __future__ import annotations

import subprocess
from pathlib import Path

from coordinator_core.authz.registration_quad_static import registration_violations
from coordinator_core.win_portability import no_console_creationflags

_REPO_ROOT = Path(__file__).resolve().parents[3]

CLS = "coordinator_core/authz/classification.py"
SCOPE = "coordinator_core/op_scopes.py"
MAP = "coordinator_core/ops/_registry_map.py"
EAGER = "coordinator_core/ops/__init__.py"
LEDGER = "coordinator_core/authz/registration_quad.py"
HANDLER = "coordinator_core/ops/x/ops.py"


def _head_blobs() -> dict[str, bytes]:
    """HEAD blob bytes of every `.py` under coordinator_core: one ls-tree, one cat-file --batch."""
    listing = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "ls-tree", "-r", "--name-only", "HEAD", "--", "coordinator_core"],
        capture_output=True,
        text=True,
        **no_console_creationflags(),
    )
    assert listing.returncode == 0, f"git ls-tree failed: {listing.stderr!r}"
    paths = [p for p in listing.stdout.splitlines() if p.endswith(".py")]
    batch = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "cat-file", "--batch"],
        input="".join(f"HEAD:{p}\n" for p in paths).encode(),
        capture_output=True,
        **no_console_creationflags(),
    )
    assert batch.returncode == 0, f"git cat-file failed: {batch.stderr!r}"
    out, pos, blobs = batch.stdout, 0, {}
    for path in paths:
        eol = out.index(b"\n", pos)
        header = out[pos:eol].split()
        assert header[1:2] == [b"blob"], f"{path} is not a blob at HEAD: {out[pos:eol]!r}"
        size = int(header[2])
        blobs[path] = out[eol + 1 : eol + 1 + size]
        pos = eol + 1 + size + 1
    return blobs


def _is_handler_candidate(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return "/tests/" not in path and not name.startswith("test_")


def test_every_head_handler_op_key_is_registered_on_all_surfaces_at_head():
    blobs = _head_blobs()
    verdict = registration_violations(blobs.get, [p for p in blobs if _is_handler_candidate(p)])
    assert verdict.outcome == "pass", f"{verdict.outcome}: {verdict.reason}"


def _surfaces(registered: tuple[str, ...] = ()) -> dict[str, bytes]:
    cls = ",\n".join(f'    "{k}": 1' for k in registered)
    scope = ",\n".join(f'    "{k}": "s"' for k in registered)
    mp = ",\n".join(f'    "{k}": "pkg.mod"' for k in registered)
    return {
        CLS: f"OP_CLASSIFICATION = {{\n{cls}\n}}\n".encode(),
        SCOPE: f"_OP_KEY_SCOPE = {{\n{scope}\n}}\n".encode(),
        MAP: f"OP_MODULE_MAP = {{\n{mp}\n}}\n".encode(),
        EAGER: b'_EAGER_OP_MODULES = [\n    ("pkg.mod", "note"),\n]\n',
        LEDGER: b"_KNOWN_UNCLASSIFIED_OPS_DEBT = frozenset()\n_KNOWN_INCOMPLETE_REGISTRATIONS = {\n}\n",
    }


_HANDLER_SRC = b'OP_NAME = "x.y"\n\n@register_op(OP_NAME)\ndef h(): ...\n'


def test_constant_registered_unmapped_op_fails():
    files = {**_surfaces(), HANDLER: _HANDLER_SRC}
    verdict = registration_violations(files.get, [HANDLER])
    assert verdict.outcome == "refuse"
    assert [v.op_key for v in verdict.violations] == ["x.y"]


def test_constant_registered_mapped_op_passes():
    files = {**_surfaces(("x.y",)), HANDLER: _HANDLER_SRC}
    assert registration_violations(files.get, [HANDLER]).outcome == "pass"


def test_handler_absent_from_head_listing_is_not_demanded():
    # The handler's bytes exist in the working tree but its path is not in the HEAD listing.
    files = {**_surfaces(), HANDLER: _HANDLER_SRC}
    head_listing = [CLS, SCOPE, MAP, EAGER, LEDGER]
    verdict = registration_violations(files.get, [p for p in head_listing if _is_handler_candidate(p)])
    assert verdict.outcome == "pass"
