#!/usr/bin/env python3
"""Seed DoE doctrine and skills into the Codex and agy host surfaces.

One managed-block implementation serves every marker pair (`split_block`, `seed_block`,
`unseed_block`); the installer's peer-doctrine helpers rebind onto it. Text outside a block's markers
is never touched.

Surfaces: a managed coordinator-doctrine block in a host rules file under a byte cap (Codex
`project_doc_max_bytes` 32768, agy 24000); agy `skills.json` `entries[]` path entries; Codex user
skills at SKILL.md under each skill's folder in the home directory's .agents/skills (not moved by CODEX_HOME), one symlink per skill
(a copy where the symlink is refused) with a sibling `<skill>.coordinator-managed` marker that
uninstall requires before removing anything. `seed_host_skills` serves every host: codex the
core list, any other host every user-invocable skill plus each command converted to a skill.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from functools import cache
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path, PurePosixPath
from typing import NamedTuple

DOCTRINE_BEGIN = "<!-- BEGIN coordinator-doctrine (managed by unimatrix-install; edits inside are overwritten) -->"
DOCTRINE_END = "<!-- END coordinator-doctrine -->"
CODEX_CAP_BYTES = 32768
AGY_CAP_BYTES = 24000
MANAGED_SUFFIX = ".coordinator-managed"
CORE_SKILLS_LIST = "codex-core-skills.txt"
PROJECT_STEER = "<!-- EXAMPLE-RETRIEVAL-REPO-STEER: wording owned by example-retrieval-repo; placeholder until its surface supplies it -->"
PER_PROJECT_STEER = "Project-specific rules belong in that repo's own AGENTS.md, never in this global file."
SEND_STATES = (
    "Send states, furthest observed: `handed to`, `queued, not seen`, `seen at hook` (needs a receiver-written receipt), "
    "`replied`. Check: `unimatrix-send.py --status <id>`."
)
#: The host-neutral global doctrine file every host's rendered path is sourced from; never part of DOCTRINE_SOURCES.
DOCTRINE_SOURCE = "global-doctrine/AGENTS.md"
DOCTRINE_SOURCES = ("global-doctrine/rules/rules.md",)
SOURCE_NAMES = ("AGENTS.md", "CLAUDE.md")


def main(argv) -> int:
    """Library module with no run work: report that and exit 2 (unimatrix-install.py imports it)."""
    print("unimatrix-doctrine-seed: library module imported by unimatrix-install.py; nothing to run", file=sys.stderr)
    return 2


_CREATED = "<!-- unimatrix-install: created rules file -->"
_EXISTING = "<!-- unimatrix-install: existing rules file -->"


def _managed_parts(text, begin, end):
    """Locate one complete standalone marker pair and its optional ownership record."""
    def markers(marker):
        return list(re.finditer(r"(?:^|(?<=^\ufeff)|(?<=[\n\r]))" + re.escape(marker) + r"(?=\r|\n|$)", text))

    starts, stops = markers(begin), markers(end)
    if not starts and not stops:
        return None
    if len(starts) != 1 or len(stops) != 1 or stops[0].start() <= starts[0].start():
        raise ValueError(f"ambiguous or incomplete managed block: {begin}")
    stop = stops[0].end()
    newline = re.match(r"\r\n|[\r\n]", text[stop:stop + 2])
    stop += newline.end() if newline else 0
    tail = text[stop:]
    note = None
    for marker in (_CREATED, _EXISTING):
        if tail.startswith(marker):
            terminator = re.match(r"\r\n|[\r\n]|$", tail[len(marker):])
            if terminator:
                note = marker
                tail = tail[len(marker) + terminator.end():]
                break
    start = starts[0].start()
    return text[:start], text[start:stop], tail, note


def _decode(raw) -> str:
    return raw.decode("utf-8", errors="surrogateescape")


_UNSET = object()


def _write_rules(path, text, expected=_UNSET) -> None:
    """Replace the resolved file atomically (a slot symlink stays a symlink); OSError when it no longer holds `expected` bytes (None: absent)."""
    target = Path(os.path.realpath(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = None
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8", errors="surrogateescape"))
        if mode is None:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
        os.chmod(tmp, mode)
        if expected is not _UNSET:
            try:
                current = target.read_bytes()
            except FileNotFoundError:
                current = None
            if current != expected:
                raise OSError(f"{target} changed while it was being rewritten; left as found")
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def split_block(text, begin, end):
    """Return the original text on each side of one managed block."""
    parts = _managed_parts(text, begin, end)
    return (parts[0], parts[2]) if parts else None


def _outside(before, after, note):
    return (before.removesuffix("\n") if note else before) + after


def seed_block(path, block, begin, end, check=False) -> str:
    """Append after operator rules, or update the existing span in place; check=True returns the status and writes nothing."""
    path = Path(path)
    exists = path.exists()
    raw = path.read_bytes() if exists else None
    text = _decode(raw) if exists else ""
    parts = _managed_parts(text, begin, end)
    if parts is None:
        # invariant: each new block owns one preceding LF and carries the original file's existence.
        note = _CREATED if not exists or _CREATED in text.splitlines() else _EXISTING
        if not check:
            _write_rules(path, text + "\n" + block.rstrip("\r\n") + "\n" + note + "\n", raw)
        return "added" if exists else "created"
    before, managed, _, _ = parts
    eol = re.match(r"\r\n|[\r\n]", managed[len(begin):]).group()
    content = block.rstrip("\r\n").replace("\r\n", "\n").replace("\r", "\n")
    new = content.replace("\n", eol) + managed[managed.rindex(end) + len(end):]
    if new == managed:
        return "present"
    if not check:
        _write_rules(path, before + new + text[len(before) + len(managed):], raw)
    return "updated"


def unmanaged_extent(path, *blocks) -> "tuple[int, int]":
    """Return the count of non-blank lines and the exact byte extent of unmanaged text."""
    path = Path(path)
    if not path.exists():
        return 0, 0
    outside = _decode(path.read_bytes())
    for begin, end in blocks:
        parts = _managed_parts(outside, begin, end)
        if parts:
            before, _, after, note = parts
            outside = _outside(before, after, note)
    return sum(bool(line.strip()) for line in outside.splitlines()), len(outside.encode("utf-8", errors="surrogateescape"))


def unseed_block(path, begin, end) -> str:
    """Remove the managed span and its recorded separator; retain ambiguous legacy whitespace."""
    path = Path(path)
    if not path.exists():
        return "absent"
    raw = path.read_bytes()
    parts = _managed_parts(_decode(raw), begin, end)
    if parts is None:
        return "absent"
    before, _, after, note = parts
    rest = _outside(before, after, note)
    if rest or note != _CREATED:
        _write_rules(path, rest, raw)
    else:
        path.unlink()
    return "removed"


def render_coordinator_doctrine(plugin_root, cap_bytes) -> str:
    """Return the managed block of global-doctrine AGENTS.md (legacy CLAUDE.md when absent) then rules.md; ValueError above cap_bytes UTF-8 bytes."""
    root = Path(plugin_root)
    base = root / "global-doctrine"
    doctrine = next((base / name for name in SOURCE_NAMES if (base / name).is_file()), base / SOURCE_NAMES[0])
    return render_doctrine_block(doctrine.read_text(encoding="utf-8"),
                                 *((root / rel).read_text(encoding="utf-8") for rel in DOCTRINE_SOURCES), cap_bytes)


_SYNC_COMMENT_RE = re.compile(
    r"^\s*<!--\s*(?:coordinator:[A-Za-z0-9_.:-]+|VARIANT:[A-Za-z0-9_.:-]+|host:[A-Za-z0-9_.:-]+|/host\b|ceremony-mandated:(?:start|end)\b)[^>\n]*-->\s*\n?",
    re.MULTILINE,
)


def render_doctrine_block(claude_text, rules_text, cap_bytes) -> str:
    """Return the managed block of the two doctrine texts; ValueError above cap_bytes UTF-8 bytes."""
    body = "\n\n".join(_SYNC_COMMENT_RE.sub("", t).strip("\n") for t in (claude_text, rules_text))
    block = f"{DOCTRINE_BEGIN}\n{body}\n\n{SEND_STATES}\n\n{PER_PROJECT_STEER}\n{PROJECT_STEER}\n{DOCTRINE_END}\n"
    size = len(block.encode("utf-8")) + len(_EXISTING) + 2
    if size > cap_bytes:
        raise ValueError(f"coordinator doctrine block is {size} bytes, over the {cap_bytes}-byte host cap")
    return block


def _load_entries(skills_json):
    path = Path(skills_json)
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8") or "{}")
    return data if isinstance(data, dict) else {}


_SYSTEM_TMP_ROOTS = (("tmp",), ("var", "tmp"), ("private", "tmp"), ("var", "folders"), ("private", "var", "folders"))


def is_scratch_root(path) -> bool:
    """True for a system temp root (/tmp, /var/tmp, /private/tmp, /var/folders, %LOCALAPPDATA%/Temp; the session scratchpad lives under one) or the repo-scratch shape `<repo>/scratch/...`. A `scratchpad` dir outside a temp root is not scratch."""
    parts = [p.lower() for p in PurePosixPath(str(path).replace("\\", "/")).parts]
    rooted = parts[1:] if parts and parts[0] == "/" else parts
    if any(rooted[:len(root)] == list(root) for root in _SYSTEM_TMP_ROOTS):
        return True
    if any(parts[i:i + 3] == ["appdata", "local", "temp"] for i in range(len(parts))):
        return True
    return any(p == "scratch" and 0 < i < len(parts) - 1 for i, p in enumerate(parts))


def _norm(path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _under(path, root) -> bool:
    return path == root or path.startswith(root.rstrip("/\\") + os.sep)


def is_other_profile_path(path, home=None) -> bool:
    """True when path lies under a sibling of the home directory inside the shared profiles root (`Users`, `home`), outside home itself."""
    h = Path(home) if home is not None else Path.home()
    if h.parent == h or h.parent.name.lower() not in ("users", "home"):
        return False
    p = _norm(path)
    return _under(p, _norm(h.parent)) and not _under(p, _norm(h))


def is_dead_path(path, home=None) -> bool:
    """True for a host-registry path that is absent or under another user profile."""
    return not os.path.exists(str(path)) or is_other_profile_path(path, home)


def is_coordinator_skills_tree(path, skills_root=None) -> bool:
    """True for a coordinator skills source: skills_root, or `.../coordinator/skills` and `.../coordinator/<version>/skills` trees."""
    if skills_root is not None and _norm(path) == _norm(skills_root):
        return True
    parts = [p.lower() for p in PurePosixPath(str(path).replace("\\", "/")).parts]
    return len(parts) >= 2 and parts[-1] == "skills" and (parts[-2] == "coordinator" or (len(parts) >= 3 and parts[-3] == "coordinator"))


def prune_dead_entries(entries, home=None) -> list:
    """Return entries without dict items whose string `path` is absent or under another user profile."""
    return [e for e in entries
            if not (isinstance(e, dict) and isinstance(e.get("path"), str) and is_dead_path(e["path"], home))]


def seed_agy_skills(skills_json, skills_root) -> str:
    """Heal agy skills.json: drop scratch/tmp, absent, other-profile and coordinator skills-tree entries; add nothing.

    The coordinator skills reach agy through the generated agy plugin in plugins.json, so skills.json
    carries no coordinator source (a second one loads every skill twice). Returns "present" (unchanged;
    a missing file stays missing) or "pruned".
    """
    path = Path(skills_json)
    if not path.exists():
        return "present"
    data = _load_entries(path)
    entries = data.get("entries")
    if not isinstance(entries, list):
        return "present"
    live = prune_dead_entries(entries)
    kept = [e for e in live
            if not (isinstance(e, dict) and isinstance(e.get("path"), str)
                    and (is_scratch_root(e["path"]) or is_coordinator_skills_tree(e["path"], skills_root)))]
    if len(kept) == len(entries):
        return "present"
    data["entries"] = kept
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return "pruned"


def unseed_agy_skills(skills_json, skills_root) -> str:
    """Remove only our path entry (deleting a file left with no entries and no other keys); return "removed" or "absent"."""
    path = Path(skills_json)
    if not path.exists():
        return "absent"
    data = _load_entries(path)
    entries = data.get("entries")
    wanted = str(skills_root)
    if not isinstance(entries, list) or not any(isinstance(e, dict) and e.get("path") == wanted for e in entries):
        return "absent"
    kept = [e for e in entries if not (isinstance(e, dict) and e.get("path") == wanted)]
    data["entries"] = kept
    if not kept and set(data) == {"entries"}:
        path.unlink()
    else:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return "removed"


def _core_skill_names(skills_root) -> "list[str] | None":
    """Names listed in skills_root/CORE_SKILLS_LIST (one per line; blanks and `#` comments skipped); None when the list is absent."""
    path = Path(skills_root) / CORE_SKILLS_LIST
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"required core skills list unreadable: {path}: {exc}") from exc
    names = [n for n in (ln.split("#", 1)[0].strip() for ln in text.splitlines()) if n]
    bad = [n for n in names if n in (".", "..") or "/" in n or "\\" in n]
    if bad:
        raise ValueError(f"core skills list names must be bare skill dir names: {', '.join(bad)}")
    return names


def _skill_dirs(skills_root, names=None, allow_empty=False) -> list[Path]:
    root = Path(skills_root)
    if not root.is_dir():
        raise ValueError(f"required skills source is not a directory: {root}")
    if names is None:
        sources = sorted(d for d in root.iterdir() if d.is_dir() and os.path.lexists(d / "SKILL.md"))
    else:
        sources = sorted({root / n for n in names if os.path.lexists(root / n)})
        for d in sources:
            if not (d.is_dir() and os.path.lexists(d / "SKILL.md")):
                raise ValueError(f"required skill source has no readable SKILL.md: {d}")
    if not sources and not allow_empty:
        raise ValueError(f"required skills inventory is empty: {root}")
    for source in sources:
        (source / "SKILL.md").read_bytes()

        def unreadable(exc):
            raise exc

        for parent, _dirs, files in os.walk(source, onerror=unreadable):
            for name in files:
                (Path(parent) / name).read_bytes()
    return sources


MANIFEST_RELPATH = Path(".coordinator") / "expected-manifest.json"
_PIN_IGNORED = frozenset({"__pycache__", ".DS_Store"})


class CoreSkillsRefused(ValueError):
    """The pinned core skills cannot be projected; `reason` is one of list-missing, list-empty, manifest-missing,
    unverifiable (no manifest and no git checkout), unpinned, source-missing, hash-mismatch, stale (a required name is not listed), drift (the source differs from the
    verified selection at apply) or failed (generation staging failed; the prior generations are untouched)."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"core skills refused ({reason}): {detail}")
        self.reason = reason
        self.detail = detail


def _blob_sha1(data: bytes) -> str:
    import hashlib

    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _pinned_files(skills_root, name) -> "dict[str, bytes]":
    base = Path(skills_root) / name
    found = {}
    for parent, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in _PIN_IGNORED)
        for fname in sorted(files):
            if fname not in _PIN_IGNORED:
                path = Path(parent) / fname
                found[PurePosixPath(Path(skills_root).name, name, *path.relative_to(base).parts).as_posix()] = path.read_bytes()
    return found


def _engine_run_git() -> "object | None":
    """`coordinator_core.git.run.run_git` with the engine on sys.path, or None when no engine resolves."""
    try:
        from coordinator_core.git.run import run_git
        return run_git
    except ImportError:
        pass
    try:
        bin_dir = Path(__file__).resolve().parent
        if str(bin_dir) not in sys.path:
            sys.path.insert(0, str(bin_dir))
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import ensure_engine_on_path

        ensure_engine_on_path(str(bin_dir / "unimatrix-doctrine-seed.py"))
        from coordinator_core.git.run import run_git
        return run_git
    except Exception:
        return None


def _git_checkout_pins(root) -> "dict[str, str] | None":
    """Blob pins of the tracked files under `root` from one `git ls-files -s`, keyed `<root name>/<rel>`; None when
    git is unavailable or `root` is not inside a work tree. Untracked files get no pin."""
    run_git = _engine_run_git()
    if run_git is None:
        return None
    done = run_git(["-C", str(root), "ls-files", "-s", "-z", "--", "."], timeout=30, binary=True)
    if done.returncode != 0:
        return None
    pins = {}
    for entry in done.stdout_bytes.decode("utf-8", "surrogateescape").split("\0"):
        meta, _, rel = entry.partition("\t")
        fields = meta.split()
        if rel and len(fields) == 3:
            pins[PurePosixPath(Path(root).name, *PurePosixPath(rel).parts).as_posix()] = fields[1]
    return pins


_HASH_BATCH = 200


def _canonical_files(root, pins, files) -> "dict[str, bytes]":
    """`files` with CRLF bytes replaced by their LF form where git itself cleans that path to its index blob.

    For pins read from a git checkout only: a text-normalised checkout holds CRLF for an LF blob. A path is converted
    only when its LF bytes hash to the pin and `git hash-object` (attributes and core.autocrlf applied) agrees, so
    `-text` paths and changed content keep their raw bytes. One git spawn per _HASH_BATCH converted paths, none when
    every raw hash matches."""
    lf = {}
    for key, data in files.items():
        if key in pins and b"\r\n" in data and _blob_sha1(data) != pins[key]:
            canonical = data.replace(b"\r\n", b"\n")
            if _blob_sha1(canonical) == pins[key]:
                lf[key] = canonical
    run_git = _engine_run_git() if lf else None
    if run_git is None:
        return files
    strip = len(Path(root).name) + 1
    keys = list(lf)
    shas = []
    # trap: `--stdin-paths` reads names relative to the work tree top, not to -C; argv names follow -C.
    for at in range(0, len(keys), _HASH_BATCH):
        names = [key[strip:] for key in keys[at:at + _HASH_BATCH]]
        done = run_git(["-C", str(root), "hash-object", "--", *names], timeout=30)
        got = done.stdout.split() if done.returncode == 0 else []
        if len(got) != len(names):
            return files
        shas.extend(got)
    return {**files, **{key: lf[key] for key, sha in zip(keys, shas) if sha == pins[key]}}


class Selection(NamedTuple):
    """The verified core-skill selection: `names` in list order, `root` the real source skills dir, `source` and
    `manifest_arg` as the caller gave them, `hashes` the sorted (`<name>/<rel>` or the list file, blob sha) pairs, `contents`
    the bytes read once at verify time, and `pin` the digest of `hashes` that names the generation directory."""

    names: tuple
    root: str
    source: str
    manifest_arg: "str | None"
    pin: str
    hashes: tuple
    contents: tuple


def _selection_pin(hashes) -> str:
    import hashlib

    return hashlib.sha1("".join(f"{rel}\t{sha}\n" for rel, sha in sorted(hashes)).encode("utf-8")).hexdigest()


def _load_pins(root, manifest_path) -> "tuple[dict[str, str], Path, bool]":
    """The pins, the manifest path, and True when the pins came from the git index instead of a manifest."""
    manifest = Path(manifest_path) if manifest_path else root.parent / MANIFEST_RELPATH
    try:
        return json.loads(manifest.read_text(encoding="utf-8"))["paths"], manifest, False
    except FileNotFoundError as exc:
        pins = _git_checkout_pins(root) if root.is_dir() else None
        if pins is None:
            raise CoreSkillsRefused("unverifiable", f"no manifest {manifest} and no git checkout to pin from: {exc}") from exc
        return pins, manifest, True
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CoreSkillsRefused("manifest-missing", f"{manifest}: {exc}") from exc


def verify_core_skill_pins(skills_root, manifest_path=None, required=()) -> Selection:
    """Check the CORE_SKILLS_LIST file and every file of each listed skill tree against the manifest's git blob pins.

    `manifest_path` defaults to `<plugin root>/.coordinator/expected-manifest.json`. Returns the frozen Selection
    (each file read once); raises CoreSkillsRefused for an absent list or manifest, a listed skill with no SKILL.md or
    a pinned file gone from disk, a file with no pin, a file whose blob hash differs from its pin, or (`stale`) a
    `required` name the list lacks. No file is written.
    A manifest file that is absent (not malformed) inside a git work tree pins from the tracked blobs instead,
    comparing text-normalised files in their LF form (`_canonical_files`); with no manifest and no git work
    tree the source is `unverifiable` (a list alone proves nothing),
    distinct from a malformed manifest (manifest-missing) or a failed pin.
    """
    root = Path(skills_root)
    pins, manifest, from_git = _load_pins(root, manifest_path)
    names = _core_skill_names(root)
    if names is None:
        raise CoreSkillsRefused("list-missing", str(root / CORE_SKILLS_LIST))
    if not names:
        raise CoreSkillsRefused("list-empty", str(root / CORE_SKILLS_LIST))
    absent = [n for n in required if n not in names]
    if absent:
        raise CoreSkillsRefused("stale", f"{root / CORE_SKILLS_LIST} lacks required skills: {', '.join(absent)}")
    list_key = f"{root.name}/{CORE_SKILLS_LIST}"
    expected = {list_key: (root / CORE_SKILLS_LIST).read_bytes()}
    for name in names:
        if not os.path.lexists(root / name / "SKILL.md"):
            raise CoreSkillsRefused("source-missing", str(root / name / "SKILL.md"))
        expected.update(_pinned_files(root, name))
    if from_git:
        expected = _canonical_files(root, pins, expected)
    for key, data in expected.items():
        if key not in pins:
            raise CoreSkillsRefused("unpinned", f"{key} has no pin in {manifest}")
        if _blob_sha1(data) != pins[key]:
            raise CoreSkillsRefused("hash-mismatch", f"{key}: {_blob_sha1(data)} != pin {pins[key]}")
    for name in names:
        prefix = f"{root.name}/{name}/"
        gone = sorted(k for k in pins if k.startswith(prefix) and k not in expected)
        if gone:
            raise CoreSkillsRefused("source-missing", f"{gone[0]} is pinned but absent from {root}")
    strip = len(root.name) + 1
    contents = tuple(sorted((key[strip:], data) for key, data in expected.items()))
    hashes = tuple((rel, _blob_sha1(data)) for rel, data in contents)
    return Selection(
        tuple(names), os.path.realpath(root), str(skills_root),
        None if manifest_path is None else str(manifest_path), _selection_pin(hashes), hashes, contents,
    )


GENERATIONS_DIRNAME = ".gen"


def _assert_no_drift(selection) -> None:
    """Re-read the source and raise CoreSkillsRefused("drift") when its list, root, pins or file bytes differ from `selection`."""
    root = Path(selection.source)

    def drift(what) -> "NoReturn":
        raise CoreSkillsRefused("drift", f"{what} changed after verify: {root}")

    try:
        if os.path.realpath(root) != selection.root:
            drift("source root")
        pins, _manifest, from_git = _load_pins(root, selection.manifest_arg)
        names = _core_skill_names(root)
        if names is None or tuple(names) != selection.names:
            drift("core skills list")
        strip = len(root.name) + 1
        files = {f"{root.name}/{CORE_SKILLS_LIST}": (root / CORE_SKILLS_LIST).read_bytes()}
        for name in names:
            files.update(_pinned_files(root, name))
        if from_git:
            files = _canonical_files(root, pins, files)
        now = {key[strip:]: _blob_sha1(data) for key, data in files.items()}
    except CoreSkillsRefused as exc:
        if exc.reason == "drift":
            raise
        raise CoreSkillsRefused("drift", f"pins changed after verify: {exc.detail}") from exc
    except (OSError, ValueError) as exc:
        raise CoreSkillsRefused("drift", f"source unreadable after verify: {exc}") from exc
    if now != dict(selection.hashes):
        drift("file bytes")
    if any(pins.get(f"{root.name}/{rel}") != sha for rel, sha in now.items()):
        drift("pins")


def _write_synced(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _tree_hashes(base) -> "dict[str, str] | None":
    """`{rel posix path: blob sha}` of every file under `base`, None when `base` is not a real directory or holds a link."""
    base = Path(base)
    if _is_link(base) or not base.is_dir():
        return None
    found = {}
    for parent, dirs, files in os.walk(base):
        if any(_is_link(Path(parent) / d) for d in dirs):
            return None
        for fname in files:
            path = Path(parent) / fname
            if path.is_symlink():
                return None
            found[path.relative_to(base).as_posix()] = _blob_sha1(path.read_bytes())
    return found


def _generation_holds(gen, selection) -> bool:
    try:
        return _tree_hashes(gen) == dict(selection.hashes)
    except OSError:
        return False


def _drop_tree(path) -> None:
    try:
        _remove_entry(Path(path))
    except OSError:
        pass


def apply_core_selection(dest, selection, wait_seconds=30.0) -> Path:
    """Write `selection`'s captured bytes once into `dest/.gen/<pin>/` and return that generation directory.

    A source that differs from the selection (list, root, pins, bytes), checked before and again after any lock
    wait, raises CoreSkillsRefused("drift") with nothing written. The generation is staged in a sibling tmp dir,
    verified against its blob pins, then made visible by one directory rename; an existing complete generation is reused
    and never rewritten. A failure while staging removes the tmp dir, leaves every other generation untouched and
    raises CoreSkillsRefused("failed"). No link into the source is made and no shared pointer is re-pointed, so a
    running worker's generation path never changes. A caller that meets a held lock retries until `wait_seconds`,
    then raises the lock's OSError.
    """
    import time

    dest_root = Path(dest).resolve()
    gen = dest_root / GENERATIONS_DIRNAME / selection.pin
    deadline = time.monotonic() + wait_seconds
    _assert_no_drift(selection)
    if _generation_holds(gen, selection):
        return gen
    while True:
        try:
            with _skill_refresh_lock(dest_root):
                _assert_no_drift(selection)
                if _generation_holds(gen, selection):
                    return gen
                return _stage_generation(dest_root, gen, selection)
        except OSError as exc:
            if "refresh in progress" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _stage_generation(dest_root, gen, selection) -> Path:
    gens = gen.parent
    try:
        gens.mkdir(parents=True, exist_ok=True)
        for leftover in gens.glob("*.tmp-*"):
            _drop_tree(leftover)
        if os.path.lexists(gen):
            raise OSError(f"generation exists but does not hold the verified bytes: {gen}")
    except OSError as exc:
        raise CoreSkillsRefused("failed", f"generation staging failed: {exc}") from exc
    tmp = gens / f"{selection.pin}.tmp-{os.getpid()}"
    try:
        for rel, data in selection.contents:
            _write_synced(tmp.joinpath(*rel.split("/")), data)
        if _tree_hashes(tmp) != dict(selection.hashes):
            raise OSError(f"staged generation does not match the pinned blobs: {tmp}")
        try:
            os.replace(tmp, gen)
        except OSError:
            if not _generation_holds(gen, selection):
                raise
    except BaseException as exc:
        _drop_tree(tmp)
        if not isinstance(exc, Exception):
            raise
        raise CoreSkillsRefused("failed", f"generation staging failed: {exc}") from exc
    _drop_tree(tmp)
    return gen


def seed_pinned_core_skills(dest, skills_root, manifest_path=None, wait_seconds=30.0, required=()) -> "list[str]":
    """verify_core_skill_pins, then apply_core_selection under `dest`/.gen/<pin>: the pinned core names or a CoreSkillsRefused.

    Applies the selection verified here and nothing re-read from the source. Safe for overlapping callers on one dest.
    """
    selection = verify_core_skill_pins(skills_root, manifest_path, required)
    apply_core_selection(dest, selection, wait_seconds)
    return list(selection.names)


def last_verified_generation(dest) -> "Path | None":
    """The newest complete generation under `dest`/.gen whose bytes still hash to its directory-name pin, else None."""
    gens = Path(dest).resolve() / GENERATIONS_DIRNAME
    try:
        candidates = sorted((d for d in gens.iterdir() if ".tmp-" not in d.name), key=lambda d: d.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for gen in candidates:
        try:
            tree = _tree_hashes(gen)
        except OSError:
            continue
        if tree and _selection_pin(tuple(tree.items())) == gen.name:
            return gen
    return None


def reap_core_generations(dest, in_use=()) -> "list[str]":
    """Best effort: remove each `dest`/.gen generation whose name or path is not in `in_use`; never blocks on a held lock."""
    dest_root = Path(dest).resolve()
    keep = {Path(str(g)).name for g in in_use}
    reaped = []
    try:
        with _skill_refresh_lock(dest_root):
            for gen in sorted((dest_root / GENERATIONS_DIRNAME).glob("*")):
                if gen.name not in keep:
                    _drop_tree(gen)
                    reaped.append(gen.name)
    except OSError:
        pass
    return reaped


def _marker(dest):
    return dest.with_name(dest.name + MANAGED_SUFFIX)


_MARKER_TEXT = "managed by unimatrix-install\n"
_MARKER_BYTES = (b"managed by unimatrix-install\n", b"managed by unimatrix-install\r\n")
_TOKEN_RE = re.compile(r"\$\{CLAUDE_PLUGIN_ROOT\}|\$CLAUDE_PLUGIN_ROOT\b")
_REL_REF_RE = re.compile(r"(?<![\w./~-])((?:\.\./)+[\w.-][\w./-]*)")
_FRONTMATTER_RE = re.compile(r"\A\ufeff?---\r?\n(.*?)\r?\n---", re.S)
_NOT_INVOCABLE_RE = re.compile(r"^user-invocable:\s*[\"']?false[\"']?\s*$", re.M | re.I)
CODEX_HOST = "codex"
_PLUGIN_GEN = None


def _is_junction(path) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


def _is_link(path) -> bool:
    return path.is_symlink() or _is_junction(path)


def _remove_entry(dest) -> None:
    if _is_junction(dest):
        os.rmdir(dest)
    elif dest.is_symlink() or dest.is_file():
        dest.unlink()
    elif dest.is_dir():
        shutil.rmtree(dest)


def _prefers_junction() -> bool:
    return os.name == "nt"


def _make_junction(src, dest) -> None:
    import _winapi
    _winapi.CreateJunction(str(src), str(dest))


def _link_dir(src, dest) -> bool:
    """Link dest to the src directory (a junction first on Windows, then a symlink); False when neither is possible."""
    if _prefers_junction():
        try:
            _make_junction(src, dest)
            return True
        except (OSError, ImportError, AttributeError):
            pass
    try:
        os.symlink(src, dest, target_is_directory=True)
        return True
    except OSError:
        return False


def _absolutize(text, base, plugin_root) -> str:
    """Replace plugin-root tokens with plugin_root and `../` references that resolve from base with their absolute path."""
    def relative(m) -> str:
        ref = m.group(1)
        trimmed = ref.rstrip(".")
        target = os.path.normpath(os.path.join(base, trimmed))
        if trimmed and os.path.lexists(target):
            return Path(os.path.abspath(target)).as_posix() + ref[len(trimmed):]
        return ref

    return _REL_REF_RE.sub(relative, _TOKEN_RE.sub(lambda _m: plugin_root, text))


def _copied_skill_bytes(raw, base, plugin_root) -> bytes:
    """A skill file's bytes with references absolute; non-UTF-8 (binary) content is returned unchanged."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    return _absolutize(text, base, plugin_root).encode("utf-8")


def _physical_skill_files(src, plugin_root) -> "dict[str, bytes]":
    """`{rel path: bytes}` for every file under the skill dir src, references made absolute."""
    return {
        path.relative_to(src).as_posix(): _copied_skill_bytes(path.read_bytes(), path.parent, plugin_root)
        for path in sorted(Path(src).rglob("*"))
        if path.is_file()
    }


def _rewrite_copy(src, dest, plugin_root) -> None:
    """Make a copied skill's plugin-root and `../` references absolute; they only resolved from the linked source."""
    for path in sorted(p for p in Path(dest).rglob("*") if p.is_file()):
        raw = path.read_bytes()
        new = _copied_skill_bytes(raw, Path(src) / path.relative_to(dest).parent, plugin_root)
        if new != raw:
            path.write_bytes(new)


def _is_invocable(data) -> bool:
    head = _FRONTMATTER_RE.match(data.decode("utf-8", errors="replace"))
    return not (head and _NOT_INVOCABLE_RE.search(head.group(1)))


def _plugin_gen() -> "object":
    global _PLUGIN_GEN
    if _PLUGIN_GEN is None:
        import importlib.util
        path = Path(__file__).with_name("unimatrix-plugin-gen.py")
        spec = importlib.util.spec_from_file_location("unimatrix_plugin_gen_for_seed", path)
        if spec is None or spec.loader is None or not path.is_file():
            raise ValueError(f"command conversion unavailable: {path} not found")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _PLUGIN_GEN = mod
    return _PLUGIN_GEN


def _command_skill_files(skills_root, plugin_root) -> "dict[str, dict[str, bytes]]":
    """`{skill name: {rel path: bytes}}` for each invocable plugin command, converted by the agy generator's command-to-skill step."""
    commands = Path(skills_root).parent / "commands"
    if not commands.is_dir():
        return {}
    gen = _plugin_gen()
    cfg = dict(gen.load_table()["agy"])
    cfg.update(plugin_root_token="${CLAUDE_PLUGIN_ROOT}", max_text_bytes=10 ** 9)
    plan = gen._Plan(cfg, ())
    plan.host = "seed"
    gen._command_skills(plan, commands.parent)
    out = {}
    for rel, data in sorted(plan.files.items()):
        _skills, name, inner = rel.split("/", 2)
        text = _absolutize(data.decode("utf-8"), commands, plugin_root)
        out.setdefault(name, {})[inner] = text.encode("utf-8")
    return {n: f for n, f in out.items() if _is_invocable(f.get("SKILL.md", b""))}


def _host_entries(skills_root, plugin_root) -> "tuple[list, set[str]]":
    """(name, source dir | None, generated files | None) for every user-invocable skill and command; skills win a name clash."""
    sources = _skill_dirs(skills_root, allow_empty=True)
    entries = [(d.name, d, None) for d in sources if _is_invocable((d / "SKILL.md").read_bytes())]
    taken = {d.name for d in sources}
    for name, files in _command_skill_files(skills_root, plugin_root).items():
        if name not in taken:
            entries.append((name, None, files))
    if not entries:
        raise ValueError(f"required skills inventory is empty: {skills_root}")
    return sorted(entries, key=lambda e: e[0]), taken


def _plugin_root_of(skills_root) -> str:
    return Path(os.path.abspath(Path(skills_root).parent)).as_posix()


def _resident_entries(skills_root, entries, host) -> list:
    if host not in ("muse", "agy"):
        return entries
    gen = _plugin_gen()
    wanted = gen.resident_core_names(skills_root)
    gen.validate_core_sources(skills_root, wanted, (name for name, _src, _files in entries))
    return [entry for entry in entries if entry[0] in wanted]


def host_skill_names(skills_root, host) -> "list[str] | None":
    """Resident skill and command names for a host; Muse and Agy require the installed core list."""
    if host == CODEX_HOST:
        return _core_skill_names(skills_root)
    entries, _known = _host_entries(skills_root, _plugin_root_of(skills_root))
    return [name for name, _src, _files in _resident_entries(skills_root, entries, host)]


def _files_current(dest, files) -> bool:
    if _is_link(dest) or not dest.is_dir():
        return False
    have = {p.relative_to(dest).as_posix(): p.read_bytes() for p in dest.rglob("*") if p.is_file()}
    return have == files


_SKILL_STAGE = ".unimatrix-skill-"
_SKILL_INTENT = "intent.json"


@cache
def _skill_transport():
    path = Path(__file__).with_name("_unimatrix") / "transport.py"
    spec = spec_from_file_location("unimatrix_skill_transport", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def _skill_refresh_lock(root):
    root.parent.mkdir(parents=True, exist_ok=True)
    path = root.with_name(f".{root.name}.unimatrix-skill.lock")
    if _is_link(path):
        raise OSError(f"managed skill refresh lock is a link: {path}")
    flags = (os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise OSError(f"managed skill refresh lock is not a regular file: {path}")
        transport = _skill_transport()
        # trap: the lock is a real OS call; sys.platform can be faked to win32 while os.name stays posix.
        if not transport.lock_file(lock, windows=os.name == "nt"):
            raise OSError(f"managed skill refresh in progress: {root}")
        try:
            yield
        finally:
            transport.unlock_file(lock, windows=os.name == "nt")


def _skill_entry_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not info.st_ino:
        raise OSError(f"managed skill refresh cannot verify file identity: {path}")
    return [info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), getattr(info, "st_birthtime_ns", None)]


def _discard_skill_stage(stage):
    _remove_entry(stage / "prepared")
    _remove_entry(stage / "previous")
    shutil.rmtree(stage)


def _recover_skill_stage(root, stage):
    intent = json.loads((stage / _SKILL_INTENT).read_bytes())
    name = intent["name"]
    if (not isinstance(name, str) or not name or name in (".", "..")
            or any(char in name for char in ("/", "\\", ":")) or intent["destination"] != str(root / name)
            or intent["stage"] != _skill_entry_identity(stage)):
        raise ValueError(f"invalid managed skill refresh intent: {stage}")
    if intent["phase"] == "preparing" and not os.path.lexists(stage / "previous"):
        _discard_skill_stage(stage)
        return
    if intent["phase"] != "promoting":
        raise ValueError(f"invalid managed skill refresh phase: {stage}")
    target = root / name
    marker = _marker(target)
    prepared, previous = stage / "prepared", stage / "previous"
    old, new = intent["old"], intent["new"]
    prior, replacement = _skill_entry_identity(previous), _skill_entry_identity(prepared)
    current, current_marker = _skill_entry_identity(target), _skill_entry_identity(marker)
    conflict = f"managed skill refresh recovery found different entries: {target}"
    if new is None or intent["new_marker"] is None or prior not in (None, old) or replacement not in (None, new):
        raise OSError(conflict)
    if current_marker == intent["new_marker"]:
        if current != new or replacement is not None or marker.read_bytes() not in _MARKER_BYTES:
            raise OSError(conflict)
    else:
        if current_marker != intent["old_marker"]:
            raise OSError(conflict)
        if current == new:
            if replacement is not None or prior != old:
                raise OSError(conflict)
            os.replace(target, prepared)
            current = None
        if prior is not None:
            if current is not None:
                raise OSError(conflict)
            os.replace(previous, target)
        elif current != old:
            raise OSError(conflict)
    _discard_skill_stage(stage)


def _recover_skill_refreshes(root):
    for stage in root.glob(_SKILL_STAGE + "*"):
        if stage.is_dir() and not _is_link(stage):
            intent = stage / _SKILL_INTENT
            if intent.is_file() and not intent.is_symlink():
                _recover_skill_stage(root, stage)


def _replace_skill_entry(root, target, src, files, plugin_root, adoptable) -> None:
    marker = _marker(target)
    stage = Path(tempfile.mkdtemp(prefix=_SKILL_STAGE, dir=root))
    prepared, previous, staged_marker = stage / "prepared", stage / "previous", stage / "marker"
    intent = stage / _SKILL_INTENT
    try:
        witness = {"name": target.name, "destination": str(target), "stage": _skill_entry_identity(stage)}
        preparing = json.dumps({**witness, "phase": "preparing"})
        _write_rules(intent, preparing, expected=None)
        if files is not None:
            for rel, data in files.items():
                path = prepared.joinpath(*rel.split("/"))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        elif not _link_dir(src.absolute(), prepared):
            shutil.copytree(src, prepared)
            _rewrite_copy(src, prepared, plugin_root)
        staged_marker.write_text(_MARKER_TEXT, encoding="utf-8")
        old = _skill_entry_identity(target)
        if old is not None and not adoptable(target, src):
            raise ValueError(f"retryable drift: foreign skill destination appeared: {target}")
        _write_rules(intent, json.dumps({
            **witness, "phase": "promoting", "old": old, "new": _skill_entry_identity(prepared),
            "old_marker": _skill_entry_identity(marker), "new_marker": _skill_entry_identity(staged_marker),
        }), expected=preparing.encode("utf-8"))
        if old is not None:
            os.replace(target, previous)
        os.replace(prepared, target)
        os.replace(staged_marker, marker)
    except BaseException:
        if intent.is_file():
            _recover_skill_stage(root, stage)
        else:
            _discard_skill_stage(stage)
        raise
    _discard_skill_stage(stage)


def seed_host_skills(dest, skills_root, host) -> list[str]:
    """Expose `host`'s skill set (see host_skill_names) under dest; return the names seeded.

    On Windows the Codex host gets physical skill dirs whose plugin-root and `../` references are
    absolute; any other skill dir is linked (junction on Windows, symlink, else a copy with the
    same rewrite); a command becomes a generated skill dir. Every entry carries a
    `<name>.coordinator-managed` marker; an existing marker, or a link already pointing at the
    source, is adopted. Sources and foreign collisions are validated before any mutation, and a
    valid inventory prunes managed entries it no longer lists. A codex core list restricts the set
    to its names (a listed name with no skill dir is ignored; a listed dir without a readable
    SKILL.md raises).
    """
    dest_root = Path(dest).resolve()
    plugin_root = _plugin_root_of(skills_root)
    if host == CODEX_HOST:
        core = _core_skill_names(skills_root)
        sources = _skill_dirs(skills_root, core)
        entries = [
            (src.name, src, _physical_skill_files(src, plugin_root) if _prefers_junction() else None)
            for src in sources
        ]
        known = {src.name for src in sources} if core is None else None
        label = "Codex"
    else:
        entries, known = _host_entries(skills_root, plugin_root)
        known = known | {name for name, _s, _f in entries}
        entries = _resident_entries(skills_root, entries, host)
        label = host
    if not entries and not dest_root.is_dir():
        return []
    with _skill_refresh_lock(dest_root):
        _recover_skill_refreshes(dest_root)
        return _seed_skill_entries(dest_root, skills_root, plugin_root, entries, known, label)


def _seed_skill_entries(dest_root, skills_root, plugin_root, entries, known, label) -> list[str]:
    live = {name for name, _src, _files in entries}
    if known is not None:
        for marker in dest_root.glob("*" + MANAGED_SUFFIX):
            name = marker.name[: -len(MANAGED_SUFFIX)]
            if name not in known and os.path.lexists(Path(skills_root) / name):
                raise ValueError(f"required skill source has no readable SKILL.md: {Path(skills_root) / name}")

    def adoptable(dest_path, src) -> bool:
        return _marker(dest_path).is_file() or (
            src is not None and _is_link(dest_path) and dest_path.is_dir() and dest_path.samefile(src))

    conflicts = [name for name, src, _files in entries
                 if os.path.lexists(dest_root / name) and not adoptable(dest_root / name, src)]
    if conflicts:
        raise ValueError(f"required {label} skills unresolved (foreign destinations): {', '.join(conflicts)}")
    seeded = []
    if dest_root.is_dir():
        for marker in sorted(dest_root.glob("*" + MANAGED_SUFFIX)):
            name = marker.name[: -len(MANAGED_SUFFIX)]
            if name not in live:
                _remove_entry(dest_root / name)
                marker.unlink()
    for name, src, files in entries:
        target = dest_root / name
        marker = _marker(target)
        if os.path.lexists(target) and not adoptable(target, src):
            raise ValueError(f"retryable drift: foreign skill destination appeared: {target}")
        marked = marker.is_file() and marker.read_bytes() in _MARKER_BYTES
        if marked and ((files is None and src is not None and _is_link(target) and target.is_dir() and target.samefile(src))
                       or (files is not None and _files_current(target, files))):
            seeded.append(name)
            continue
        dest_root.mkdir(parents=True, exist_ok=True)
        _replace_skill_entry(dest_root, target, src, files, plugin_root, adoptable)
        seeded.append(name)
    return seeded


def seed_codex_skills(agents_skills_dir, skills_root) -> list[str]:
    """seed_host_skills for codex: skills_root/CORE_SKILLS_LIST restricts the set; absent, every skill seeds."""
    return seed_host_skills(agents_skills_dir, skills_root, CODEX_HOST)


def unseed_codex_skills(agents_skills_dir):
    """Remove only marker-carrying skill entries (and their markers); return the names removed."""
    dest_root = Path(agents_skills_dir).resolve()
    if not dest_root.is_dir():
        return []
    with _skill_refresh_lock(dest_root):
        _recover_skill_refreshes(dest_root)
        removed = []
        for marker in sorted(dest_root.glob("*" + MANAGED_SUFFIX)):
            dest = dest_root / marker.name[: -len(MANAGED_SUFFIX)]
            _remove_entry(dest)
            marker.unlink()
            removed.append(dest.name)
        return removed


if __name__ == "__main__":
    if any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        print("usage: unimatrix-doctrine-seed [-h]\nseed doctrine into a host tree")
        raise SystemExit(0)
    sys.exit(main(sys.argv[1:]))
