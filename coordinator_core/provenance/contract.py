"""contract -- provenance manifest shape, derived-artifacts config loader and verdict types.

Stdlib only; spawns nothing. A repo opts in with ``.coordinator/derived-artifacts.json``
(``artifact_globs``, ``ephemeral_roots``, ``rosters``); each matching artifact carries a sibling
``<artifact>.provenance.json`` manifest. ``InputKind`` is the closed list of sources an input may
come from; anything else is ``input-source-not-allowed``.
"""
from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

CONFIG_FILE = ".coordinator/derived-artifacts.json"
MANIFEST_SUFFIX = ".provenance.json"
RECEIPT_SUFFIX = ".provenance.receipt.json"
SETTINGS_PREFIX = "settings:"
DEFAULT_EPHEMERAL_ROOTS = ("scratch/", SETTINGS_PREFIX + "paths.build_root")

INPUT_SOURCE_NOT_ALLOWED = "input-source-not-allowed"
INPUT_NOT_DURABLE = "input-not-durable"
INPUT_MISSING = "input-missing"
DIGEST_MISMATCH = "digest-mismatch"
FLOATING_PIN = "floating-pin"
NO_MANIFEST = "no-manifest"
NO_RECEIPT = "no-receipt"
RECEIPT_STALE = "receipt-stale"
NOT_REPRODUCED = "not-reproduced"
EDGE_BROKEN = "edge-broken"

REASON_CODES = frozenset({
    INPUT_SOURCE_NOT_ALLOWED, INPUT_NOT_DURABLE, INPUT_MISSING, DIGEST_MISMATCH, FLOATING_PIN,
    NO_MANIFEST, NO_RECEIPT, RECEIPT_STALE, NOT_REPRODUCED, EDGE_BROKEN,
})


class InputKind(str, Enum):
    """The closed list of places a committed output's input may come from."""

    REPO = "repo"
    PINNED_REPO = "pinned-repo"
    ENGINE = "engine"
    WEIGHTS = "weights"
    PACKAGE = "package"


class VerdictStatus(str, Enum):
    """ok: the artifact passes; refused: it must not land; inert: the check could not or need not run."""

    OK = "ok"
    REFUSED = "refused"
    INERT = "inert"


@dataclass(frozen=True)
class Reason:
    """One refusal reason: a code from ``REASON_CODES``, the subject it names, and a detail line."""

    code: str
    subject: str = ""
    detail: str = ""

    def __post_init__(self) -> None:
        if self.code not in REASON_CODES:
            raise ValueError(f"unknown reason code {self.code!r}")

    def render(self) -> str:
        """One line: ``code: subject (detail)`` with empty parts dropped."""
        text = self.code
        if self.subject:
            text += f": {self.subject}"
        if self.detail:
            text += f" ({self.detail})"
        return text


@dataclass(frozen=True)
class Verdict:
    """Outcome of a provenance check. ``refused`` always carries at least one reason; ``inert``
    carries a note naming why the check did not run (DR-402: allow, and say so)."""

    status: VerdictStatus
    reasons: tuple[Reason, ...] = ()
    note: str = ""

    def __post_init__(self) -> None:
        if self.status is VerdictStatus.REFUSED and not self.reasons:
            raise ValueError("a refused verdict names at least one reason")

    @classmethod
    def ok(cls) -> "Verdict":
        """A passing verdict."""
        return cls(VerdictStatus.OK)

    @classmethod
    def refused(cls, reasons: "list[Reason] | tuple[Reason, ...]") -> "Verdict":
        """A refusing verdict over ``reasons`` (non-empty)."""
        return cls(VerdictStatus.REFUSED, tuple(reasons))

    @classmethod
    def inert(cls, note: str) -> "Verdict":
        """An allowing verdict that says why the check did not run."""
        return cls(VerdictStatus.INERT, note=note)

    def render(self) -> str:
        """Human text: reasons one per line when refused, the note when inert, else ``ok``."""
        if self.status is VerdictStatus.REFUSED:
            return "\n".join(r.render() for r in self.reasons)
        if self.status is VerdictStatus.INERT:
            return f"inert: {self.note}"
        return "ok"


class ContractError(ValueError):
    """A manifest or config problem; ``code`` is a reason code or ``config`` and ``key`` names the
    offending JSON key or settings key."""

    def __init__(self, code: str, key: str, message: str) -> None:
        self.code = code
        self.key = key
        super().__init__(f"{code}: {key}: {message}")

    def to_verdict(self) -> Verdict:
        """The refusal this error stands for; a config error with no reason code maps to ``input-not-durable``."""
        code = self.code if self.code in REASON_CODES else INPUT_NOT_DURABLE
        return Verdict.refused([Reason(code, self.key, str(self))])


@dataclass(frozen=True)
class InputRef:
    """One declared input. ``path`` names a file for ``repo`` inputs; ``ref`` names the thing for
    the other kinds. ``digest`` is the content digest; ``pin`` the immutable pin (commit sha,
    exact version, sha256 or lockfile entry)."""

    kind: InputKind
    path: str = ""
    ref: str = ""
    digest: str = ""
    pin: str = ""

    @property
    def subject(self) -> str:
        """The path or ref this input is known by."""
        return self.path or self.ref


@dataclass(frozen=True)
class ConsumesEdge:
    """``this artifact consumes <producer>'s <output>``; ``roster`` is the roster file naming the producer."""

    producer: str
    roster: str
    output: str


@dataclass(frozen=True)
class Manifest:
    """A parsed ``<artifact>.provenance.json``."""

    inputs: tuple[InputRef, ...]
    rebuild_argv: tuple[str, ...]
    consumes: tuple[ConsumesEdge, ...]
    output_digest: str


@dataclass(frozen=True)
class Config:
    """A repo's derived-artifacts declaration. ``inert`` configs (file absent) carry a ``note``;
    ``ephemeral_roots`` are repo-relative prefixes with settings-key roots already resolved."""

    artifact_globs: tuple[str, ...] = ()
    ephemeral_roots: tuple[str, ...] = ()
    rosters: tuple[str, ...] = ()
    inert: bool = False
    note: str = ""

    def is_artifact(self, rel_path: str) -> bool:
        """True when ``rel_path`` (repo-relative, POSIX) matches an artifact glob."""
        p = rel_path.replace("\\", "/")
        return any(fnmatch.fnmatchcase(p, g) for g in self.artifact_globs)

    def is_ephemeral(self, rel_or_abs_path: str) -> bool:
        """True when the path sits under an ephemeral root."""
        p = rel_or_abs_path.replace("\\", "/").rstrip("/")
        for root in self.ephemeral_roots:
            r = root.replace("\\", "/").rstrip("/")
            if r and (p == r or p.startswith(r + "/")):
                return True
        return False


SettingsResolver = Callable[[str], Optional[str]]


def default_settings_resolver(key: str) -> Optional[str]:
    """The machine-local value of settings-home ``key``, None when unset."""
    from coordinator_core import run_scratch

    return run_scratch.configured(key)


def manifest_path_for(artifact: str) -> str:
    """The sibling manifest path of ``artifact``."""
    return artifact + MANIFEST_SUFFIX


def receipt_path_for(artifact: str) -> str:
    """The sibling receipt path of ``artifact``."""
    return artifact + RECEIPT_SUFFIX


def _str_list(data: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ContractError("config", key, "must be a list of non-empty strings")
    return tuple(value)


def _check_relative(value: str, key: str) -> str:
    if "\\" in value or value.startswith("/") or (len(value) > 1 and value[1] == ":"):
        raise ContractError("config", key, f"must be a repo-relative POSIX path, got {value!r}")
    if ".." in value.split("/"):
        raise ContractError("config", key, f"carries a '..' segment: {value!r}")
    return value


def load_config(root: Path, resolver: Optional[SettingsResolver] = None) -> Config:
    """Load ``<root>/.coordinator/derived-artifacts.json``.

    A missing file returns an inert Config with a could-not-run note. Entries of
    ``ephemeral_roots`` are repo-relative paths or ``settings:<key>`` references; a declared
    ``settings:`` key that is unset raises ``ContractError`` naming that key. The defaults
    (``scratch/`` and ``settings:paths.build_root``) are added to every declared list, and an
    unset default key is skipped rather than refused. Raises ``ContractError`` for an unreadable or
    malformed file or an absolute, backslashed or ``..`` path.
    """
    get = resolver or default_settings_resolver
    path = Path(root) / CONFIG_FILE
    if not path.is_file():
        return Config(inert=True, note=f"could-not-run: {CONFIG_FILE} is absent; derived-artifact checks are off")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ContractError("config", "file", f"unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise ContractError("config", "file", "must be a JSON object")
    globs = _str_list(data, "artifact_globs")
    rosters = tuple(_check_relative(r, "rosters") for r in _str_list(data, "rosters"))
    declared = _str_list(data, "ephemeral_roots")
    roots: list[str] = []
    for entry in declared:
        if entry.startswith(SETTINGS_PREFIX):
            key = entry[len(SETTINGS_PREFIX):]
            value = get(key)
            if not value:
                raise ContractError("config", key, f"settings-home key {key!r} named by ephemeral_roots is unset")
            roots.append(value.replace("\\", "/"))
        else:
            roots.append(_check_relative(entry, "ephemeral_roots"))
    for entry in DEFAULT_EPHEMERAL_ROOTS:
        if entry in declared:
            continue
        if entry.startswith(SETTINGS_PREFIX):
            value = get(entry[len(SETTINGS_PREFIX):])
            if value:
                roots.append(value.replace("\\", "/"))
        else:
            roots.append(entry)
    return Config(artifact_globs=globs, ephemeral_roots=tuple(dict.fromkeys(roots)), rosters=rosters)


def _req_str(obj: Mapping[str, Any], key: str, where: str) -> str:
    value = obj.get(key, "")
    if not isinstance(value, str):
        raise ContractError("manifest", f"{where}.{key}", "must be a string")
    return value


def parse_manifest(data: object) -> Manifest:
    """Parse manifest JSON data into a Manifest.

    An input whose ``kind`` is missing or outside ``InputKind`` raises ``ContractError`` with code
    ``input-source-not-allowed``; other shape problems raise code ``manifest``.
    """
    if not isinstance(data, dict):
        raise ContractError("manifest", "file", "must be a JSON object")
    raw_inputs = data.get("inputs", [])
    if not isinstance(raw_inputs, list):
        raise ContractError("manifest", "inputs", "must be a list")
    inputs: list[InputRef] = []
    for i, raw in enumerate(raw_inputs):
        where = f"inputs[{i}]"
        if not isinstance(raw, dict):
            raise ContractError("manifest", where, "must be an object")
        kind_text = raw.get("kind")
        try:
            kind = InputKind(kind_text)
        except ValueError:
            raise ContractError(
                INPUT_SOURCE_NOT_ALLOWED, where,
                f"kind {kind_text!r} is not one of {[k.value for k in InputKind]}",
            ) from None
        ref = InputRef(
            kind=kind, path=_req_str(raw, "path", where), ref=_req_str(raw, "ref", where),
            digest=_req_str(raw, "digest", where), pin=_req_str(raw, "pin", where),
        )
        if not ref.subject:
            raise ContractError("manifest", where, "needs a path or ref")
        inputs.append(ref)
    rebuild = data.get("rebuild", {})
    argv = rebuild.get("argv", []) if isinstance(rebuild, dict) else None
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise ContractError("manifest", "rebuild.argv", "must be a list of strings")
    raw_edges = data.get("consumes", [])
    if not isinstance(raw_edges, list):
        raise ContractError("manifest", "consumes", "must be a list")
    edges: list[ConsumesEdge] = []
    for i, raw in enumerate(raw_edges):
        where = f"consumes[{i}]"
        if not isinstance(raw, dict):
            raise ContractError("manifest", where, "must be an object")
        edge = ConsumesEdge(
            producer=_req_str(raw, "producer", where), roster=_req_str(raw, "roster", where),
            output=_req_str(raw, "output", where),
        )
        if not edge.producer or not edge.roster:
            raise ContractError("manifest", where, "needs producer and roster")
        edges.append(edge)
    return Manifest(
        inputs=tuple(inputs), rebuild_argv=tuple(argv), consumes=tuple(edges),
        output_digest=_req_str(data, "output_digest", "manifest"),
    )


def load_manifest(path: Path) -> Manifest:
    """Read and parse the manifest at ``path``; raises ``ContractError`` (code ``no-manifest`` when
    the file is absent) for a missing, unreadable or malformed file."""
    p = Path(path)
    if not p.is_file():
        raise ContractError(NO_MANIFEST, str(p.name), "manifest file is absent")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ContractError("manifest", "file", f"unreadable: {exc}") from exc
    return parse_manifest(data)
