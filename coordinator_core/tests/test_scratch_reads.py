"""coordinator_core.scratch_reads: one case per row of the design table, both sides of each decision."""

from __future__ import annotations

import pytest

from coordinator_core import scratch_reads as mod
from coordinator_core.ops.fleet.checkout_inventory_contract import REUSE_SLOT_RELPATH

ROOT = "/srv/sroot"
MODEL = "scratch/likeness/models/face_landmarker.task"


def paths(text, rel="pkg/a.py", repo_root="/srv/repo", scratch_root=ROOT):
    return [r.path for r in mod.scratch_reads(rel, text, repo_root=repo_root, scratch_root=scratch_root)]


@pytest.mark.parametrize(
    "text, expected",
    [
        (f"Path('{MODEL}').read_bytes()", MODEL),
        (f"open('{MODEL}', 'rb')", MODEL),
        (f"P = '{MODEL}'\nopen(P)", MODEL),
        ("(repo / 'scratch' / 'likeness' / 'm.bin').read_bytes()", "scratch/likeness/m.bin"),
        ("open(os.path.join(ROOT, 'scratch', 'likeness'))", "scratch/likeness"),
        ("open(f'{root}/scratch/likeness/x')", "scratch/likeness/x"),
        ("open('scratch\\\\likeness\\\\x')", "scratch/likeness/x"),
        (f"open('{ROOT}/likeness/x')", f"{ROOT}/likeness/x"),
        ("(scratch_root() / 'likeness').read_text()", f"{ROOT}/likeness"),
        ("open(Path(configured('paths.scratch_root'), 'likeness'))", f"{ROOT}/likeness"),
        ("open('/srv/repo/scratch/likeness/x')", "/srv/repo/scratch/likeness/x"),
        (f"Image.open('{MODEL}')", MODEL),
        (f"tarfile.open('{MODEL}')", MODEL),
        (f"Path('{MODEL}').open()", MODEL),
    ],
)
def test_read_of_fixed_scratch_path_warns(text, expected):
    assert paths(text) == [expected]


@pytest.mark.parametrize(
    "text",
    [
        f"Options(model_asset_path='{MODEL}')",
        f"f(weights='{MODEL}')",
        f"f(checkpoint='{MODEL}')",
        f"f(input_path='{MODEL}')",
        f"f(config_path='{MODEL}')",
        f"p.add_argument('--weights', default='{MODEL}')",
    ],
)
def test_input_named_argument_warns(text):
    assert paths(text) == [MODEL]


def test_non_input_names_are_silent():
    assert paths(f"f(label='{MODEL}')\np.add_argument('--out', default='{MODEL}')") == []


@pytest.mark.parametrize(
    "make",
    [
        f"open('{MODEL}', 'wb').write(b'')",
        f"Path('{MODEL}').write_bytes(b'')",
        f"shutil.copy(src, '{MODEL}')",
        "Path('scratch/likeness').mkdir(parents=True)",
        "os.makedirs('scratch/likeness/models')",
        f"Path('{MODEL}').parent.mkdir()",
    ],
)
def test_self_created_path_is_silent(make):
    assert paths(f"{make}\nopen('{MODEL}')") == []


def test_creating_scratch_itself_or_a_sibling_does_not_silence():
    text = f"Path('scratch').mkdir()\nPath('scratch/other').mkdir()\nopen('{MODEL}')"
    assert paths(text) == [MODEL]


@pytest.mark.parametrize(
    "text",
    [
        "open(f'scratch/{run_id}/x')",
        "open(root / 'scratch' / name / 'x')",
        "open(tmp_path / 'scratch' / 'a' / 'x')",
        "open(tmp_path_factory.mktemp('a') / 'scratch' / 'a')",
        "open(tmpdir / 'scratch' / 'a')",
        "open(os.path.join(tempfile.gettempdir(), 'scratch', 'a'))",
        "with tempfile.TemporaryDirectory() as d:\n    open(Path(d) / 'scratch' / 'a')",
        "open(Path(configured('paths.temp_root')) / 'scratch' / 'a')",
        "open('scratch/warp/x')",
        "open('scratch/checkout-reuse/x')",
        f"open('{ROOT}/warp/x')",
        "(scratch_root() / 'checkout-reuse').read_text()",
        f"# open('{MODEL}')",
        f'"""open(\'{MODEL}\')"""',
        f"MSG = '{MODEL}'\nprint(MSG)",
        "open('src/scratchpad/x')",
        f"open('{MODEL}'",
        f"os.open('{MODEL}', os.O_WRONLY | os.O_CREAT)",
        f"tarfile.open('{MODEL}', 'w:gz')",
    ],
)
def test_silent_cases(text):
    assert paths(text) == []


def test_code_under_scratch_is_silent():
    text = f"open('{MODEL}')"
    assert paths(text, rel="scratch/tools/a.py") == []
    assert paths(text, rel=f"{ROOT}/a.py") == []
    assert paths(text, rel="/srv/repo/scratch/a.py") == []
    assert paths(text, rel="/srv/repo/pkg/a.py") == [MODEL]


def test_exempt_reuse_segment_matches_the_inventory_contract():
    assert REUSE_SLOT_RELPATH[1] in mod._EXEMPT


@pytest.mark.parametrize(
    "rel, line",
    [
        ("a.sh", f"cat {MODEL}"),
        ("a.sh", f'python run.py --weights "$REPO/{MODEL}"'),
        ("a.sh", f"cp {MODEL} /opt/x"),
        ("a.ps1", "Get-Content scratch\\likeness\\models\\face_landmarker.task"),
        ("a.ts", f"fs.readFileSync('{MODEL}')"),
        ("a.cpp", f'fopen("{MODEL}", "rb");'),
        ("a.cs", f'File.ReadAllBytes("{MODEL}");'),
        ("a.go", f'os.ReadFile("{MODEL}")'),
        ("a.rs", f'File::open("{MODEL}")?;'),
        ("a.sh", f"wc -l < {MODEL}"),
    ],
)
def test_line_matcher_warns(rel, line):
    assert paths(line, rel=rel) == [MODEL]


@pytest.mark.parametrize(
    "rel, text",
    [
        ("a.sh", f"# cat {MODEL}"),
        ("a.ts", f"/* readFileSync('{MODEL}') */"),
        ("a.ts", f"const m = 1 // readFileSync('{MODEL}')"),
        ("a.sh", f"echo hi > {MODEL}\ncat {MODEL}"),
        ("a.sh", f"mkdir -p scratch/likeness\ncat {MODEL}"),
        ("a.sh", f"cp /opt/x {MODEL}"),
        ("a.sh", "cat scratch/$RUN/x"),
        ("a.sh", "cat scratch/warp/x"),
        ("a.sh", "cat $TMPDIR/scratch/a/x"),
        ("a.md", f"cat {MODEL}"),
        ("a.ts", f"if (n < 3) log('{MODEL}')"),
    ],
)
def test_line_matcher_silent(rel, text):
    assert paths(text, rel=rel) == []


@pytest.mark.parametrize("line", [f"    cat {MODEL}", f"\tcp {MODEL} /opt/x"])
def test_indented_shell_command_warns(line) -> None:
    assert paths(line, rel="a.sh") == [MODEL]


def test_computed_write_name_does_not_silence_a_deeper_read() -> None:
    assert paths(f"open(f'scratch/likeness/{{n}}', 'w')\nopen('{MODEL}')") == [MODEL]


@pytest.mark.parametrize(
    "text",
    [
        "with TemporaryDirectory() as d:\n    open(Path(d) / 'scratch' / 'a')",
        "open(os.path.join(mkdtemp(), 'scratch', 'a'))",
        "open(os.path.join(gettempdir(), 'scratch', 'a'))",
    ],
)
def test_directly_imported_temp_calls_are_silent(text) -> None:
    assert paths(text) == []


def test_drive_letter_scratch_root_folds_case_and_posix_does_not():
    assert paths("open(r'd:\\Scr\\likeness\\x')", scratch_root="D:/scr") == ["D:/scr/likeness/x"]  # abs-path-ok: key=paths.scratch_root
    assert paths("open('/SRV/sroot/likeness/x')") == []


def test_prefilter_miss_does_not_parse(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("parsed")

    monkeypatch.setattr(mod, "_scan_python", boom)
    assert paths("open('data/x')") == []


def test_line_numbers_and_configured_default(monkeypatch):
    monkeypatch.setenv("COORDINATOR_SCRATCH_ROOT_PIN", ROOT)
    assert mod.configured_scratch_root() == ROOT
    got = mod.scratch_reads("a.py", f"x = 1\nopen('{ROOT}/likeness/x')")
    assert got == [mod.ScratchRead(2, f"{ROOT}/likeness/x")]


def test_advisory_line():
    assert mod.advisory_line([]) is None
    hit = ("a.py", mod.ScratchRead(3, MODEL))
    one = mod.advisory_line([hit])
    assert one == (
        f"[scratch-input] a.py:3 reads {MODEL}, and scratch is cleaned automatically. "
        "Keep it under paths.durable_root, or paths.build_root if it can be rebuilt."
    )
    assert mod.advisory_line([hit, hit, hit]) == one + " (+2 more)"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("open('/abs/other-repo/scratch/x/m')", "/abs/other-repo/scratch/x/m"),
        ("open('../Other/scratch/x/m')", "../Other/scratch/x/m"),
        ("open('../../Other/scratch/x/m')", "../../Other/scratch/x/m"),
        ("open(os.path.join('..', 'Other', 'scratch', 'x', 'm'))", "../Other/scratch/x/m"),
        ("open('/srv/repo/../Other/scratch/x/m')", "/srv/Other/scratch/x/m"),
        ("open('../scratch/x/m')", "../scratch/x/m"),
    ],
)
def test_read_of_another_repos_scratch_warns(text, expected):
    assert paths(text) == [expected]


@pytest.mark.parametrize("path", ["/abs/other-repo/scratch/x/m", "../Other/scratch/x/m"])
def test_line_matcher_warns_for_another_repos_scratch(path):
    assert paths(f"cat {path}", rel="a.sh") == [path]


@pytest.mark.parametrize(
    "path",
    [
        "/abs/other-repo/scratch/warp/m",
        "/abs/other-repo/scratch/checkout-reuse/m",
        "../Other/scratch/warp/m",
        "../Other/scratch/checkout-reuse/m",
        "/tmp/job/scratch/x/m",
        "/var/folders/ab/T/scratch/x/m",
        "C:/Users/u/AppData/Local/Temp/j/scratch/x/m",  # abs-path-ok: drive-letter fixture
        "../tmp/scratch/x/m",
        "/abs/other-repo/scratch",
        "/srv/repo/pkg/scratch/x/m",
        "../Other/src/scratch/x/m",
        "https://host/repo/scratch/x/m",
    ],
)
def test_other_repo_silent_cases(path):
    assert paths(f"open('{path}')") == []


def test_own_scratch_write_does_not_silence_another_repos_read():
    text = "open('scratch/x/m', 'w')\nopen('../Other/scratch/x/m')"
    assert paths(text) == ["../Other/scratch/x/m"]


def test_self_created_path_in_another_repo_is_silent():
    assert paths("os.makedirs('../Other/scratch/x')\nopen('../Other/scratch/x/m')") == []


@pytest.fixture
def home(monkeypatch):
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, "/home/someone")


@pytest.mark.parametrize(
    "text",
    [
        "open(os.path.expanduser('~/dev/other/scratch/x/m'))",
        "Path('~/dev/other/scratch/x/m').expanduser().read_text()",
        "open(os.path.expandvars('$HOME/dev/other/scratch/x/m'))",
        "(Path.home() / 'dev/other/scratch' / 'x' / 'm').read_bytes()",
        "open(pathlib.Path.home().joinpath('dev', 'other', 'scratch', 'x', 'm'))",
        "open(f'{Path.home()}/dev/other/scratch/x/m')",
        "open(os.environ['HOME'] + '/dev/other/scratch/x/m')",
        "open(os.path.join(os.environ.get('USERPROFILE'), 'dev/other/scratch/x/m'))",
        "open(os.path.join(os.getenv('HOME'), 'dev/other/scratch/x/m'))",
    ],
)
def test_home_relative_read_warns(home, text) -> None:
    assert paths(text) == ["/home/someone/dev/other/scratch/x/m"]


@pytest.mark.parametrize(
    "rel, line",
    [
        ("a.sh", "cat ~/dev/other/scratch/x/m"),
        ("a.sh", 'cat "$HOME/dev/other/scratch/x/m"'),
        ("a.sh", 'cat "${HOME}/dev/other/scratch/x/m"'),
        ("a.ps1", 'Get-Content "$env:USERPROFILE\\dev\\other\\scratch\\x\\m"'),
    ],
)
def test_line_matcher_warns_for_a_home_relative_read(home, rel, line) -> None:
    assert paths(line, rel=rel) == ["/home/someone/dev/other/scratch/x/m"]


def test_home_relative_spelling_of_the_configured_root_and_own_repo_warns(home) -> None:
    assert paths("open(Path.home() / 'bulk/x/m')", scratch_root="/home/someone/bulk") == ["/home/someone/bulk/x/m"]
    own = "open(os.path.expanduser('~/dev/repo/scratch/x/m'))"
    assert paths(own, repo_root="/home/someone/dev/repo") == ["/home/someone/dev/repo/scratch/x/m"]


@pytest.mark.parametrize(
    "text",
    [
        "p = Path.home() / 'dev/other/scratch/x/m'\np.write_text('')\nopen(os.path.expanduser('~/dev/other/scratch/x/m'))",
        "open(Path.home() / 'durable/x/m')  # not scratch",
        "open(Path.home() / '.cache/tmp/scratch/x/m')",
        "open(os.path.expanduser('~/dev/other/scratch/warp/m'))",
        "open(os.path.expanduser('~someone/dev/other/scratch/x/m'))",
    ],
)
def test_home_relative_silent_cases(home, text) -> None:
    assert paths(text) == []


@pytest.mark.parametrize(
    "text",
    [
        f"DEFAULT_MODEL = '{MODEL}'\nap.add_argument('--model', default=DEFAULT_MODEL)",
        f"MODEL = ROOT / '{MODEL}'\nuse(MODEL)",
        f"MODEL = Path(os.environ.get('MODEL', REPO / '{MODEL}'))",
        f"chosen = Path(arg) if arg else REPO / '{MODEL}'\nuse(chosen)",
        f"found = args.model or (root / '{MODEL}')",
        f"def fit(model='{MODEL}'): ...",
        f"def fit(*, model=Path('{MODEL}')): ...",
        f"ap.add_argument('--model', default='{MODEL}')",
    ],
)
def test_named_input_read_through_another_function_warns_once(text) -> None:
    assert [p.removeprefix("*/") for p in paths(text)] == [MODEL]


@pytest.mark.parametrize(
    "text",
    [
        "OUT_DIR = REPO / 'scratch/fit/r1'\nrun(OUT_DIR)",
        "def fit(work_dir='scratch/fit/r1'): ...",
        "ROOT = REPO / 'scratch/fit/r1'\n(ROOT / 'a.json').write_text('')\nuse(ROOT)",
        "target = root / 'scratch/fit' / f'{stamp}.json'\nuse(target)",
    ],
)
def test_named_output_is_silent(text) -> None:
    assert paths(text) == []


def test_named_path_in_a_test_file_is_silent_but_a_direct_read_is_not() -> None:
    assert paths(f"SAMPLE = '{MODEL}'\ncheck(SAMPLE)", rel="pkg/tests/test_a.py") == []
    assert paths(f"open('{MODEL}')", rel="pkg/tests/test_a.py") == [MODEL]
