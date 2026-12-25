"""door.c keeps no mutable static outside the per-call context, and door_core.c keeps none
beyond its host pointer: both run on many threads at once. Source-level, so it runs on every OS."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_DOOR_DIR = Path(__file__).resolve().parents[1]

_ALLOWED = {
    # The one-shot context, what a thread knows of itself, the serve loop's own state, and the
    # per-process binding. `held` (read here as `struct`) and `count` are `wait_running`'s.
    "door.c": {
        "door_call_one_shot", "door_call_current", "door_role", "door_act_depth", "door_serve", "g_private",
        "struct", "count",
    },
    # The host pointer, three tables whose pointers are never reassigned, and `dw_file_holds`'s `buf`.
    "door_core.c": {"dc_host", "hexd", "keys", "PREFIX", "buf"},
}

# What only `--wait` touches: a process of its own on one thread, never a served request.
_WAIT_ONLY = {"door.c": {"held": "wait_running", "count": "wait_running"}, "door_core.c": {"buf": "dw_file_holds"}}

_NOISE = re.compile(r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""", re.S)


def _code(source: str) -> str:
    text = _NOISE.sub(lambda m: m.group(0)[0] * 2 if m.group(0)[0] in "\"'" else " ", source)
    text = re.sub(r"^[ \t]*#(?:[^\n]*\\\n)*[^\n]*", "", text, flags=re.M)
    text = re.sub(r"__declspec\s*\([^()]*\)|__attribute__\s*\(\([^()]*\)\)", " ", text)
    return re.sub(r"\[[^\][]*\]", "[]", text)


def _mutable_statics(source: str) -> set[str]:
    found = set()
    code = _code(source)
    for match in re.finditer(r"\bstatic\b", code):
        rest = code[match.start():]
        end = re.search(r"[;={(]", rest)
        decl = rest[: end.start()]
        if end.group(0) == "(":
            pointer = re.match(r"\(\s*\*\s*(?:const\s+)?(\w+)", rest[end.start():])
            if pointer and "const" not in pointer.group(0).split():
                found.add(pointer.group(1))
            continue
        stars = decl.split("*")
        if re.search(r"\bconst\b", decl) and (len(stars) == 1 or re.match(r"\s*const\b", stars[-1])):
            continue
        found.add(re.findall(r"\w+", decl)[-1])
    return found


@pytest.mark.parametrize("name", sorted(_ALLOWED))
def test_no_mutable_static_outside_the_call_context(name: str) -> None:
    source = (_DOOR_DIR / name).read_text(encoding="utf-8")

    assert _mutable_statics(source) - _ALLOWED[name] == set()


@pytest.mark.parametrize(
    "added",
    [
        "static int added;",
        "static int added = 1;",
        "static wchar_t added[4096];",
        "static const char *added = NULL;",
        "static volatile LONG added = 0;",
        "static buf_t added;",
        "static int (*added)(void);",
        "static void f(void) { static char added[8]; }",
    ],
)
@pytest.mark.parametrize("name", sorted(_ALLOWED))
def test_an_added_mutable_static_is_caught(name: str, added: str) -> None:
    source = (_DOOR_DIR / name).read_text(encoding="utf-8")

    assert "added" in _mutable_statics(source + "\n" + added + "\n")


@pytest.mark.parametrize("name", sorted(_WAIT_ONLY))
def test_the_wait_statics_stay_in_the_wait_functions(name: str) -> None:
    code = _code((_DOOR_DIR / name).read_text(encoding="utf-8"))

    for variable, function in _WAIT_ONLY[name].items():
        found = [line for line in code.splitlines() if re.search(rf"\bstatic\b.*\b{variable}(?:\[\])?;", line)]
        body = re.search(rf"\b{function}\([^)]*\) \{{.*?^\}}", code, re.S | re.M)
        assert len(found) == 1 and body and found[0] in body.group(0), variable


def test_only_the_wait_command_reaches_the_wait_functions() -> None:
    code = _code((_DOOR_DIR / "door.c").read_text(encoding="utf-8"))
    entry = code[re.search(r"^int main\(void\)", code, re.M).start():]

    assert len(re.findall(r"\bdoor_wait_main\(", code)) == 2
    assert "return door_wait_main(" in entry


def test_constants_and_functions_are_not_state() -> None:
    source = """
    static const int a = 1;
    static const char b[] = "static int quoted;";
    static const char *const c[] = { "x" };
    static DWORD WINAPI d(LPVOID unused);
    /* static int commented; */
    """

    assert _mutable_statics(source) == set()


_BEGIN, _END = "/* BEGIN door call wrappers", "/* END door call wrappers */"

# Calls with a wrapper, and the ones that would go around it. door.c must use the wrapped name.
_WRAPPED = {
    "GetEnvironmentVariableW", "SetEnvironmentVariableW", "GetEnvironmentStringsW", "FreeEnvironmentStringsW",
    "getenv", "GetCurrentDirectoryW", "CreateFileW", "CreateDirectoryW", "GetFileAttributesW",
    "GetFileAttributesExW", "FindFirstFileW", "GetTempPathW", "GetTempFileNameW", "_wopen", "_wunlink",
    "GetStdHandle", "ReadFile", "WriteFile", "fprintf", "fwprintf", "fputs", "fputws", "CommandLineToArgvW",
    "malloc", "calloc", "free", "LocalFree", "CloseHandle", "CreateEventW", "CreatePipe", "CreateThread",
    "CreateProcessW", "GetExitCodeProcess", "TerminateProcess", "ExitProcess", "Sleep",
    "buf_init", "buf_append", "buf_append_cstr", "buf_append_json_escaped",
}
_BYPASS = re.compile(
    r"\b(?:GetEnvironmentVariableA|GetEnvironmentStrings|SetEnvironmentVariableA|_wgetenv|_dupenv_s|_wdupenv_s|"
    r"getenv_s|_putenv\w*|_wputenv\w*|GetCurrentDirectoryA|SetCurrentDirectory[AW]|_w?getcwd|_w?chdir|"
    r"CreateFileA|CreateFile2|CreateDirectoryA|_w?mkdir|GetFileAttributes(?:Ex)?A|FindFirstFile(?:A|Ex[AW])|"
    r"DeleteFile[AW]|MoveFile\w*|CopyFile\w*|ReplaceFile[AW]|GetTempPath(?:A|2[AW])|_w?fopen\w*|fopen\w*|_open|"
    r"_wsopen\w*|_w?remove|_w?rename|_w?stat\w*|printf|wprintf|puts|_putws|putchar|fputc|fputwc|putc|fwrite|"
    r"vfprintf|vfwprintf|WriteConsole[AW]|WriteFileEx|ReadFileEx|fread|fgets|getchar|scanf|realloc|_strdup|_wcsdup|"
    r"strdup|LocalAlloc|HeapAlloc|exit|_exit|abort|ExitThread|_beginthread\w*|SleepConditionVariable\w*|CreateEventA|"
    r"CreateNamedPipe[AW]|CreateProcess(?:A|AsUser\w*|With\w*)|ShellExecute\w*|WinExec|system|_wsystem|"
    r"_w?spawn\w*|_w?exec[lv]\w*)\s*\("
)
# The serve loop belongs to the process, not to a request: its wait and its stdin are real.
_LOOP_ONLY = {"SleepConditionVariableCS"}


def _split() -> tuple[str, str, str]:
    source = (_DOOR_DIR / "door.c").read_text(encoding="utf-8")
    before, rest = source.split(_BEGIN)
    block, after = rest.split(_END)
    return _code(before), block, _code(after)


def _bypasses(code: str) -> set[str]:
    return {m.group(0).rstrip("( \t\n") for m in _BYPASS.finditer(code)}


def _around(code: str) -> set[str]:
    """Wrapped names named without calling the macro: `(CreateFileW)(..)`, or a pointer to one."""
    return {name for name in _WRAPPED if re.search(rf"\b{name}\b(?!\s*\()", code)}


def test_every_wrapped_call_has_its_macro() -> None:
    _, block, _ = _split()

    assert set(re.findall(r"^#define (\w+)\(", block, flags=re.M)) == _WRAPPED


def test_no_wrapped_call_is_made_outside_the_wrapper_block() -> None:
    before, _, after = _split()
    source = (_DOOR_DIR / "door.c").read_text(encoding="utf-8")

    assert not [name for name in _WRAPPED if re.search(rf"\b{name}\s*\(", before)]
    assert _bypasses(before) == set()
    assert _bypasses(after) - _LOOP_ONLY == set()
    assert _around(after) == set()
    assert not re.search(rf"^[ \t]*#[ \t]*undef[ \t]+(?:{'|'.join(_WRAPPED)})\b", source, flags=re.M)


@pytest.mark.parametrize(
    "added",
    ["_wgetenv(L\"X\");", "SetCurrentDirectoryW(p);", "CreateFileA(p);", "_wfopen(p, m);", "DeleteFileW(p);",
     "printf(s);", "fwrite(p, 1, 1, f);", "GetCurrentDirectoryA(1, p);", "CreateProcessA(p);", "_exit(1);"],
)
def test_a_call_around_the_wrappers_is_caught(added: str) -> None:
    assert _bypasses(_code("void f(void) { " + added + " }"))


@pytest.mark.parametrize("added", ["(ExitProcess)(1);", "run = CreateProcessW;", "(Sleep)(INFINITE);"])
def test_a_wrapped_name_that_skips_its_macro_is_caught(added: str) -> None:
    assert _around(_code("void f(void) { " + added + " }"))


def test_every_door_thread_is_given_its_owners_context() -> None:
    _, _, after = _split()
    arguments = [call.split(",")[3].strip() for call in re.findall(r"\bCreateThread\(([^;]*);", after)]

    # `job` is the request itself; its first member is its context.
    assert arguments and set(arguments) == {"door_call()", "job"}


def test_an_engine_is_started_only_through_the_go_between() -> None:
    _, block, after = _split()
    spawn = after[after.index("static int door_spawn_detached_python(const wchar_t *engine_root_w, const wchar_t *script,\n"
                              "                                      const wchar_t *extra_arg) {"):]
    spawn = spawn[: spawn.index("\n}\n")]
    start = _code(block[block.index("static int door_start_go_between("):])
    start = start[: start.index("\n}\n")]

    # In serve the first statement leaves; the direct start below it is one-shot's.
    first = spawn[spawn.index("{") + 1:].strip()
    assert first.startswith("if (door_start_go_between(") and first.split(";")[0].endswith("return 1")
    assert "if (!door_io()) return 0;" in start and "return 0" not in start.split("return 0;", 1)[1]
    assert "DOOR_START_DETACHED_ARG_W" in start
