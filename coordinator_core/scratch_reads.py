"""Find reads of a fixed input file under a scratch folder in one source file.

A needed file is a fixed path under ``paths.scratch_root`` or any repo's ``scratch`` folder (this one,
``../<repo>/scratch`` or an absolute path) that the reading file does not itself create. Stdlib only; loads on every write, so ``ast`` and ``run_scratch`` are imported where used.
"""

from __future__ import annotations

import os
import re
from typing import Iterator, NamedTuple

__all__ = ["ScratchRead", "scratch_reads", "scannable", "configured_scratch_root", "advisory_line"]


class ScratchRead(NamedTuple):
    """One read of a scratch input: 1-based source line and the "/"-separated path."""

    line: int
    path: str


_PY_SUFFIXES = frozenset({".py", ".pyw"})
_LINE_SUFFIXES = frozenset(
    ".sh .bash .zsh .ps1 .psm1 .js .mjs .cjs .jsx .ts .tsx .c .h .cc .cpp .cxx .hpp .cs .go .rs".split()
)
_HASH_SUFFIXES = frozenset({".sh", ".bash", ".zsh", ".ps1", ".psm1"})
# invariant: "checkout-reuse.noindex" equals checkout_inventory_contract.REUSE_SLOT_RELPATH[1].
_EXEMPT = frozenset({"warp", "checkout-reuse", "checkout-reuse.noindex"})
_TEMP_NAMES = frozenset({"tmp_path", "tmp_path_factory", "tmpdir", "tempfile"})
_TEMP_CALLS = frozenset({"temp_root", "gettempdir", "mkdtemp", "TemporaryDirectory"})
_TEMP_DIRS = frozenset({"tmp", "temp"})
_ANY = None
# The spellings of the home folder that code or a shell expands: "~/x", "$HOME/x", "$env:USERPROFILE/x".
_HOME_HEAD = re.compile(r"(?:~|\$HOME|\$\{HOME\}|\$\{?env:(?:HOME|USERPROFILE)\}?|%USERPROFILE%)(?=/|$)", re.IGNORECASE)
_HOME_VARS = frozenset({"HOME", "USERPROFILE"})


def scannable(rel_path) -> bool:
    """True when ``scratch_reads`` reads this file type, so a caller can skip loading any other."""
    suffix = os.path.splitext(str(rel_path))[1].lower()
    return suffix in _PY_SUFFIXES or suffix in _LINE_SUFFIXES


def configured_scratch_root() -> str | None:
    """The pinned or machine-local ``paths.scratch_root``, or None; never a Temp fallback."""
    try:
        from coordinator_core import run_scratch

        return os.environ.get(run_scratch.SCRATCH_PIN_ENV) or run_scratch.configured("paths.scratch_root")
    except Exception:
        return None


def advisory_line(hits: list[tuple[str, ScratchRead]]) -> str | None:
    """The one-line advisory for ``(file, read)`` hits, or None when there are none."""
    if not hits:
        return None
    name, read = hits[0]
    more = f" (+{len(hits) - 1} more)" if len(hits) > 1 else ""
    return (
        f"[scratch-input] {name}:{read.line} reads {read.path}, and scratch is cleaned automatically. "
        f"Keep it under paths.durable_root, or paths.build_root if it can be rebuilt.{more}"
    )


def scratch_reads(rel_path, text, *, repo_root=None, scratch_root=None) -> list[ScratchRead]:
    """Scratch inputs ``text`` reads. ``scratch_root=None`` resolves the configured root, ``""`` means none.

    Never raises: an unparseable or unsupported file yields ``[]``.
    """
    try:
        if not scannable(rel_path):
            return []
        suffix = os.path.splitext(str(rel_path))[1].lower()
        if scratch_root is None:
            scratch_root = configured_scratch_root()
        roots = _Roots(repo_root, scratch_root)
        if not roots.mentioned(text) or roots.holds_code(str(rel_path)):
            return []
        scan = _scan_python if suffix in _PY_SUFFIXES else _scan_lines
        reads, written = scan(text, roots, suffix, _norm(rel_path))
        found = {
            ScratchRead(line, shown)
            for line, below, shown in reads
            if not any(_covers(made, below) for made in written)
        }
        return sorted(found)
    except Exception:
        return []


def _norm(path) -> str:
    return re.sub(r"/{2,}", "/", str(path).replace("\\", "/"))


def _expand_home(path: str, home: str) -> str:
    head = _HOME_HEAD.match(path) if home else None
    return home + path[head.end() :] if head else path


def _is_abs(path: str) -> bool:
    return path.startswith("/") or bool(re.match(r"[A-Za-z]:/", path))


def _split(path: str) -> list:
    return [part for part in path.split("/") if part not in ("", ".")]


def _collapse(parts: list) -> list:
    out: list = []
    for part in parts:
        if part == ".." and out and out[-1] not in ("..", _ANY):
            out.pop()
        else:
            out.append(part)
    return out


def _is_temp(dirs: list) -> bool:
    if dirs[:2] == ["var", "folders"]:
        return True
    return any(d is not _ANY and d.casefold() in _TEMP_DIRS for d in dirs)


def _relative_to(path: str, root: str) -> list | None:
    """Segments of ``path`` below ``root``, or None; case folds only for drive-letter roots."""
    head, base = _split(path), _split(root)
    if len(head) < len(base):
        return None
    if re.match(r"[A-Za-z]:", root):
        same = [p.casefold() for p in head[: len(base)]] == [p.casefold() for p in base]
    else:
        same = head[: len(base)] == base
    return head[len(base) :] if same else None


def _covers(made: tuple, below: tuple) -> bool:
    """True when creating ``made`` (at least one level below scratch) also creates ``below``."""
    # trap: a computed name matches a fixed one only at equal depth, else `open(f"scratch/a/{n}", "w")` hides `a/b/c`.
    same_depth = len(made) == len(below)
    return 0 < len(made) <= len(below) and all(m == b or (m is _ANY and same_depth) for m, b in zip(made, below))


class _Roots:
    def __init__(self, repo_root, scratch_root) -> None:
        self.repo = _norm(repo_root).rstrip("/") if repo_root else ""
        self.scratch = _norm(scratch_root).rstrip("/") if scratch_root else ""
        home = _norm(os.path.expanduser("~")).rstrip("/")
        self.home = home if _is_abs(home) else ""

    def mentioned(self, text: str) -> bool:
        if "scratch" in text:
            return True
        if not self.scratch:
            return False
        names = [self.scratch]
        if self.home and (below_home := _relative_to(self.scratch, self.home)):
            names.append("/".join(below_home))
        spellings = [n.replace("/", sep) for n in names for sep in ("/", "\\", "\\\\")]
        if re.match(r"[A-Za-z]:", self.scratch):
            folded = text.casefold()
            return any(s.casefold() in folded for s in spellings)
        return any(s in text for s in spellings)

    def holds_code(self, rel_path: str) -> bool:
        path = _norm(rel_path)
        if _is_abs(path):
            if self.scratch and _relative_to(path, self.scratch) is not None:
                return True
            if self.repo:
                inside = _relative_to(path, self.repo)
                if inside is not None:
                    return "scratch" in inside[:-1]
        return "scratch" in _split(path)[:-1]

    def classify(self, base: str, parts: list) -> tuple[tuple, str] | None:
        """``(segments below scratch, shown path)`` for a fixed scratch path, else None.

        ``base`` is "rel", "abs", "expr" (computed root), "sroot" (the scratch root) or "temp".
        """
        parts = list(parts)
        foreign = ""
        if base == "temp":
            return None
        if base == "sroot":
            below, prefix = parts, self.scratch or "paths.scratch_root"
        elif base == "abs":
            parts = _collapse(parts)
            full = "/".join("*" if p is _ANY else p for p in parts)
            full = full if re.match(r"[A-Za-z]:", full) else "/" + full
            below, prefix = None, ""
            if self.scratch:
                below, prefix = _relative_to(full, self.scratch), self.scratch
            if below is None and self.repo:
                below, prefix = _relative_to(full, self.repo + "/scratch"), self.repo + "/scratch"
            if below is None:
                # Another repo's scratch: a "scratch" folder below at least one named directory.
                drive = 1 if re.match(r"[A-Za-z]:", full) else 0
                if (self.repo and _relative_to(full, self.repo) is not None) or "scratch" not in parts:
                    return None
                at = parts.index("scratch")
                if at <= drive or _is_temp(parts[:at]):
                    return None
                below = parts[at + 1 :]
                head = "/".join("*" if p is _ANY else p for p in parts[: at + 1])
                prefix = foreign = head if drive else "/" + head
            below = [_ANY if p == "*" else p for p in below]
        else:
            ups = 0
            while ups < len(parts) and parts[ups] == "..":
                ups += 1
            rest = parts[ups:]
            # "../<repo>/scratch" is a sibling; "../scratch" is a scratch folder above this file.
            at = 1 if ups and len(rest) > 1 and rest[0] != "scratch" else 0
            if len(rest) <= at or rest[at] != "scratch" or _is_temp(rest[:at]):
                return None
            below = rest[at + 1 :]
            prefix = "/".join(["*" if p is _ANY else p for p in parts[: ups + at + 1]])
            if ups:
                foreign = prefix
        if not below or below[0] is _ANY or below[0] in _EXEMPT or below[0] == "..":
            return None
        shown = "/".join([prefix, *("*" if p is _ANY else p for p in below)])
        # trap: another folder's key carries its prefix, else writing own scratch silences reading a sibling's.
        key = (foreign, *below) if foreign else tuple(below)
        return key, shown


_INPUT_NAMES = frozenset(
    "model_asset_path model_path weights weights_path checkpoint checkpoint_path ckpt ckpt_path "
    "input input_path input_file input_dir config config_path config_file data_path".split()
)
_OUTPUT_NAMES = frozenset("output output_path output_file output_dir out out_path out_dir dest dst destination save_path".split())
_READ_ARG0 = frozenset(
    "load load_model load_file load_dataset read_csv read_json read_parquet imread from_file from_pretrained "
    "InferenceSession CDLL listdir scandir".split()
)
_READ_METHODS = frozenset("read_text read_bytes iterdir glob rglob".split())
_MAKE_METHODS = frozenset("write_text write_bytes mkdir touch".split())
_COPIES = frozenset("copy copy2 copyfile copytree move rename renames replace".split())
_WRITE_ARG0 = frozenset("makedirs mkdir imwrite savez savez_compressed to_csv to_json to_parquet extractall".split())
_PASSTHROUGH = frozenset("resolve absolute expanduser".split())
# A name holding one of these words is taken as somewhere the code writes, not a needed input.
_OUTPUT_WORDS = frozenset(
    "out output outputs dest dst destination save work workdir tmp temp log logs cache report reports result results "
    "run runs scratch write writes export exports dump build receipt lock".split()
)
_TEST_FILE = re.compile(r"(?:^|/)(?:tests?/|conftest\.py$|test_[^/]*$|[^/]*_test\.py$)")
_PATH_CTORS = frozenset("Path PurePath PosixPath WindowsPath PurePosixPath PureWindowsPath".split())


def _scan_python(text: str, roots: _Roots, _suffix: str, rel_path: str) -> tuple[list, list]:
    import ast

    tree = ast.parse(text)
    stores: dict[str, int] = {}
    bound: dict[str, object] = {}
    calls = []
    named: list = []
    loads: dict[str, int] = {}
    printed: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            spec = node.args
            positional = [*spec.posonlyargs, *spec.args]
            pairs = [*zip(positional[len(positional) - len(spec.defaults) :], spec.defaults), *zip(spec.kwonlyargs, spec.kw_defaults)]
            named.extend((arg.arg, default) for arg, default in pairs if default is not None)
        if isinstance(node, ast.Call):
            calls.append(node)
            if getattr(node.func, "id", "") == "print":
                for arg in node.args:
                    if isinstance(arg, ast.Name):
                        printed[arg.id] = printed.get(arg.id, 0) + 1
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            loads[node.id] = loads.get(node.id, 0) + 1
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            stores[node.id] = stores.get(node.id, 0) + 1
        elif isinstance(node, ast.arg):
            stores[node.arg] = stores.get(node.arg, 0) + 1
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            bound[node.targets[0].id] = node.value
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and isinstance(node.target, ast.Name) and node.value:
            bound[node.target.id] = node.value
        elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
            bound[node.optional_vars.id] = node.context_expr

    def dotted(node) -> list:
        names = []
        while isinstance(node, (ast.Attribute, ast.Call)):
            if isinstance(node, ast.Attribute):
                names.append(node.attr)
                node = node.value
            else:
                node = node.func
        if isinstance(node, ast.Name):
            names.append(node.id)
        return names[::-1]

    def from_string(value: str) -> tuple | None:
        if "\n" in value or len(value) > 1024:
            return None
        value = _expand_home(_norm(value), roots.home)
        return ("abs" if _is_abs(value) else "rel"), [_ANY if "\x00" in p else p for p in _split(value)]

    def home() -> tuple | None:
        return ("abs", _split(roots.home)) if roots.home else None

    def join(nodes, seen) -> tuple:
        base, parts = ev(nodes[0], seen) or ("expr", [])
        for node in nodes[1:]:
            tail = ev(node, seen)
            if tail is None or tail[0] == "expr":
                parts = parts + [_ANY]
            elif tail[0] == "rel":
                parts = parts + tail[1]
            else:
                base, parts = tail
        return base, parts

    def ev(node, seen=frozenset()) -> tuple | None:
        if isinstance(node, ast.Constant):
            return from_string(node.value) if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            if node.id in _TEMP_NAMES:
                return "temp", []
            if stores.get(node.id) == 1 and node.id in bound and node.id not in seen:
                return ev(bound[node.id], seen | {node.id})
            return None
        if isinstance(node, ast.JoinedStr):
            head, text_parts = None, []
            for index, piece in enumerate(node.values):
                if not isinstance(piece, ast.FormattedValue):
                    text_parts.append(str(getattr(piece, "value", "")))
                    continue
                inner = ev(piece.value, seen)
                if index == 0 and inner is not None:
                    head = inner
                else:
                    text_parts.append("\x00")
            tail = from_string("".join(text_parts))
            if tail is None:
                return None
            if head is not None:
                return head[0], head[1] + tail[1]
            if tail[1] and tail[1][0] is _ANY and len(node.values) > 1:
                first = "".join(text_parts)
                if first.startswith("\x00/"):
                    return "expr", tail[1][1:]
            return tail
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return join([node.left, node.right], seen)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = ev(node.left, seen), ev(node.right, seen)
            if left and right and isinstance(node.right, ast.Constant) and str(node.right.value).startswith(("/", "\\")):
                return left[0], left[1] + right[1]
            return None
        if isinstance(node, ast.Subscript):
            key = node.slice.value if isinstance(node.slice, ast.Constant) else None
            return home() if key in _HOME_VARS and dotted(node.value)[-1:] == ["environ"] else None
        if isinstance(node, ast.Attribute):
            if dotted(node)[:1] and dotted(node)[0] in _TEMP_NAMES:
                return "temp", []
            if node.attr == "parent":
                inner = ev(node.value, seen)
                return (inner[0], inner[1][:-1]) if inner else None
            return None
        if isinstance(node, ast.Call):
            names = dotted(node.func)
            if not names:
                return None
            name, args = names[-1], node.args
            if names[0] in _TEMP_NAMES or name in _TEMP_CALLS:
                return "temp", []
            if name == "home" and not args and names[-2:-1] and names[-2] in _PATH_CTORS:
                return home()
            if (name == "getenv" or names[-2:] == ["environ", "get"]) and args and isinstance(args[0], ast.Constant):
                return home() if args[0].value in _HOME_VARS else None
            if name == "scratch_root":
                return "sroot", []
            if name in ("configured", "registry_get") and args and isinstance(args[0], ast.Constant):
                return {"paths.scratch_root": ("sroot", []), "paths.temp_root": ("temp", [])}.get(args[0].value)
            if name in _PATH_CTORS or (name == "join" and names[-2:-1] == ["path"]):
                return join(args, seen) if args else None
            if name == "joinpath" and isinstance(node.func, ast.Attribute):
                return join([node.func.value, *args], seen)
            if name in _PASSTHROUGH and isinstance(node.func, ast.Attribute) and not args:
                return ev(node.func.value, seen)
            if name in ("str", "fspath", "abspath", "realpath", "expanduser", "expandvars", "normpath") and args:
                return ev(args[0], seen)
        return None

    reads: list = []
    written: list = []

    def read(node, line) -> None:
        value = ev(node) if node is not None else None
        hit = roots.classify(*value) if value else None
        if hit:
            reads.append((line, *hit))

    def make(node) -> None:
        value = ev(node) if node is not None else None
        hit = roots.classify(*value) if value else None
        if hit:
            written.append(hit[0])

    for call in calls:
        func, args = call.func, call.args
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        receiver = func.value if isinstance(func, ast.Attribute) else None
        owner = (dotted(receiver)[-1:] or [""])[0] if receiver is not None else ""
        arg0 = args[0] if args else None
        keywords = {k.arg: k.value for k in call.keywords if k.arg}
        line = call.lineno

        if name == "open":
            # trap: `Image.open(path)` and `tarfile.open(path)` take the path as an argument, not as the receiver.
            method = receiver is not None and ev(receiver) is not None
            # trap: os.open takes integer flags, so its read/write direction is unknown here.
            target = None if owner == "os" else receiver if method else arg0
            index = 0 if method else 1
            mode = keywords.get("mode", args[index] if len(args) > index else None)
            mode = mode.value if isinstance(mode, ast.Constant) and isinstance(mode.value, str) else "r"
            if set(mode) & set("wax"):
                make(target)
            else:
                read(target, line)
        elif receiver is not None and name in _READ_METHODS and owner != "glob":
            read(receiver, line)
        elif name == "glob" and owner == "glob":
            read(arg0, line)
        elif owner in ("shutil", "os") and name in _COPIES and len(args) > 1:
            read(arg0, line)
            make(args[1])
        elif receiver is not None and name in ("rename", "replace") and len(args) == 1:
            make(arg0)
        elif owner == "os" and name in _WRITE_ARG0:
            make(arg0)
        elif receiver is not None and name in _MAKE_METHODS:
            make(receiver)
        elif name == "urlretrieve" and len(args) > 1:
            make(args[1])
        elif name == "save" and args:
            make(args[1] if owner == "torch" and len(args) > 1 else arg0)
        elif name in _WRITE_ARG0:
            make(arg0)
        elif name in ("mkdtemp", "mkstemp", "NamedTemporaryFile", "TemporaryDirectory"):
            make(keywords.get("dir"))
        elif name in _READ_ARG0:
            read(arg0, line)

        if name == "add_argument":
            options = [a.value for a in args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            if "dest" in keywords and isinstance(keywords["dest"], ast.Constant):
                options.append(str(keywords["dest"].value))
            if any(o.lstrip("-").replace("-", "_") in _INPUT_NAMES for o in options):
                read(keywords.get("default"), line)
        for keyword, value in keywords.items():
            if keyword in _INPUT_NAMES:
                read(value, value.lineno)
            elif keyword in _OUTPUT_NAMES:
                make(value)
        if name == "add_argument" and "default" in keywords:
            named.append((next((o for o in options if o.startswith("--")), ""), keywords["default"]))

    if not _TEST_FILE.search(rel_path):
        named.extend(
            (name, value) for name, value in bound.items()
            if stores.get(name) == 1 and not (name in printed and printed[name] == loads.get(name))
        )
        direct = {below for _line, below, _shown in reads}
        for name, value in named:
            if _OUTPUT_WORDS & set(re.split(r"[^a-z0-9]+", name.lower())):
                continue
            for node in _alternatives(value):
                if isinstance(node, ast.Name):
                    continue  # reported where that name is set
                found = ev(node)
                hit = roots.classify(*found) if found else None
                # trap: writing below a named folder fills it, though the folder itself is never "made"; a computed
                # last segment (`f"{stamp}.json"`) is this run's own file.
                if hit and hit[0][-1] is not _ANY and hit[0] not in direct and not any(made[: len(hit[0])] == hit[0] for made in written):
                    reads.append((node.lineno, *hit))
    return reads, written


def _alternatives(node) -> Iterator:
    """The values an expression can fall back to: `a or b`, `b if c else d`, `environ.get(k, b)`, `Path(...)` of these."""
    import ast

    if isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _alternatives(value)
    elif isinstance(node, ast.IfExp):
        yield from _alternatives(node.body)
        yield from _alternatives(node.orelse)
    elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("get", "getenv") and len(node.args) == 2:
        yield from _alternatives(node.args[1])
    elif isinstance(node, ast.Call) and len(node.args) == 1 and isinstance(node.args[0], (ast.Call, ast.BoolOp, ast.IfExp)):
        yield from _alternatives(node.args[0])
    else:
        yield node


_TOKEN = re.compile(r"""[^\s"'`()<>|;&=,\[\]]+""")
_READ_LINE = re.compile(
    r"""(?:(?:^\s*|[;&|(]\s*)(?:cat|source|\.|head|tail|grep|jq|cp|mv|gc)\s)
    |\b(?:Get-Content|Import-Csv|Import-Module|Copy-Item|Move-Item)\b
    |\b(?:readFile|readFileSync|createReadStream|require|fopen|ifstream|LoadFileToString|LoadFileToArray)\b
    |\bimport\s*(?:\(|.*\bfrom\b)
    |\bFile\.(?:Read\w*|Open\w*)\b|\bStreamReader\b
    |\b(?:os|ioutil)\.(?:Open|ReadFile)\b
    |\bFile::open\b|\bfs::read\w*|\bread_to_string\b|\binclude_(?:str|bytes)!
    |--(?:model[-_]asset[-_]path|model[-_]path|weights(?:[-_]path)?|checkpoint(?:[-_]path)?
        |input(?:[-_](?:path|file|dir))?|config(?:[-_](?:path|file))?)[\s=]
    |\b(?:model_asset_path|model_path|weights|checkpoint|input_path|config_path)["']?\s*[:=]""",
    re.VERBOSE | re.IGNORECASE,
)
_WRITE_LINE = re.compile(
    r"""\b(?:mkdir|touch|tee|New-Item|Set-Content|Add-Content|Out-File|writeFile|writeFileSync|appendFile|appendFileSync
    |mkdirSync|createWriteStream|ofstream|SaveStringToFile|SaveArrayToFile|CreateDirectory|MkdirAll|Mkdir|WriteFile
    |create_dir|create_dir_all)\b
    |\bFile\.(?:Write\w*|Append\w*|Create\w*)\b|\bos\.Create\b|\bFile::create\b|\bfs::write\b
    |\bfopen\s*\([^,]*,\s*["'][wa]""",
    re.VERBOSE,
)
_COPY_LINE = re.compile(r"(?:^\s*|[;&|(]\s*)(?:cp|mv)\s|\b(?:Copy-Item|Move-Item|copyFile|copyFileSync)\b")
_MADE_BEFORE = re.compile(r"""(?:>|\s-o|\s-O|--output(?:[-_]\w+)?|--out|-Destination|-OutFile)[\s=]*["']?$""")
_FED_BEFORE = re.compile(r"""(?<![<\w])<\s*["']?$""")


def _strip_comments(text: str, suffix: str) -> Iterator[tuple[int, str]]:
    hashes = suffix in _HASH_SUFFIXES
    closer = None
    for number, line in enumerate(text.splitlines(), 1):
        out, quote, i = [], None, 0
        while i < len(line):
            two, ch = line[i : i + 2], line[i]
            if closer:
                if two == closer:
                    closer, i = None, i + 2
                else:
                    i += 1
                continue
            if quote:
                if ch == "\\" and i + 1 < len(line):
                    out.append(two)
                    i += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in "\"'`":
                quote = ch
            elif hashes and two == "<#":
                closer, i = "#>", i + 2
                continue
            elif hashes and ch == "#" and (i == 0 or line[i - 1] in " \t;"):
                break
            elif not hashes and two == "//":
                break
            elif not hashes and two == "/*":
                closer, i = "*/", i + 2
                continue
            out.append(ch)
            i += 1
        yield number, "".join(out)


def _token_path(token: str, roots: _Roots) -> tuple | None:
    token = _expand_home(_norm(token).rstrip(":"), roots.home)
    parts = _split(token)
    if not parts:
        return None
    computed = re.compile(r"\$|%\w+%|\{")
    base = "abs" if _is_abs(token) else "rel"
    if base == "rel" and computed.search(parts[0]):
        if re.search(r"te?mp", parts[0], re.IGNORECASE):
            return None
        base, parts = "expr", parts[1:]
    return roots.classify(base, [_ANY if computed.search(p) else p for p in parts])


def _scan_lines(text: str, roots: _Roots, suffix: str, _rel_path: str) -> tuple[list, list]:
    reads: list = []
    written: list = []
    for number, code in _strip_comments(text, suffix):
        hits = [(m, hit) for m in _TOKEN.finditer(code) if (hit := _token_path(m.group(), roots))]
        if not hits:
            continue
        copies = _COPY_LINE.search(code)
        makes = _WRITE_LINE.search(code)
        reading = _READ_LINE.search(code)
        for match, (below, shown) in hits:
            rest = code[match.end() :].lstrip(" \t\"')")
            if _MADE_BEFORE.search(code[: match.start()]):
                written.append(below)
            elif copies:
                if not rest or rest[0] in ";|&,":
                    written.append(below)
                else:
                    reads.append((number, below, shown))
            elif makes:
                written.append(below)
            elif reading or _FED_BEFORE.search(code[: match.start()]):
                reads.append((number, below, shown))
    return reads, written
