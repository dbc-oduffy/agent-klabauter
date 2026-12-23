/*
 * door.c -- the native fast path to an already-running warm engine.
 *
 * Spec backlink: state/handoffs/2026-08-21_103635_reaching-the-warm-engine.md
 *
 * WHAT THIS IS. The warm server (coordinator_core/warm/server.py) already
 * runs the op in well under a millisecond once reached. What costs 121ms
 * of process time on the operator path is the DOOR to it: a fresh cmd.exe
 * plus a fresh Python interpreter plus client module imports, paid on
 * every single invocation, to relay one line of JSON over a named pipe
 * and print back what comes out. This program IS that relay, with no
 * interpreter start and no imports -- a throwaway C spike measured this
 * shape at 2.34ms of process time, cheaper than `cmd /c exit`.
 *
 * WHAT THIS IS NOT. It does not parse the CLI surface, does not know any
 * op's semantics, and does not implement retry/backoff/spawn logic. It
 * relays argv to the server's `invoke.from_argv` op and lets the server
 * -- which already owns argparse -- do the translation. If the server is
 * not there, this program's only move is to fall through to the existing
 * Python client, which already owns spawning one.
 *
 * THE SAFETY PROPERTY, and the reason most of this file is fallback
 * plumbing rather than pipe I/O: this is a fast path ONLY. On any doubt
 * whatsoever -- no resolvable engine root, unreadable stamp, pipe not
 * found, pipe busy, SID lookup failure, short read, malformed response, a
 * response missing any of the three result fields, an error envelope,
 * anything unanticipated -- it falls through to the original argv against
 * the existing Python entrypoint, unchanged, so behaviour can never
 * regress, only speed changes. A fallback is normal operation, not an
 * error, so the ordinary fallback path prints nothing -- see
 * `fall_through()`.
 *
 * TWO ROUTES ARE DECIDED PRE-DELIVERY, NEVER SERVED WARM (step 0a below,
 * both gated out of hook mode -- its stdin is already drained above and
 * its own fall-through is a deny envelope, not a cold spawn): argv
 * declaring the stdin params-file flag (`door_argv_declares_params_stdin_w`,
 * over DOOR_PARAMS_FILE_FLAG; door_core.h's own docstring has the full
 * incident and spells the flag once, where it is defined) and the invoked
 * entrypoint's own basename being one of the ones that reads stdin
 * directly (`door_basename_declares_stdin_read_w`, over C2's shared table
 * in door_core.c) -- both because a warm pool worker's `sys.stdin`
 * is `None` (`warm/server.py :: _suppress_pool_worker_consoles`) and
 * nothing this door forwards across the wire can stand in for the
 * caller's own piped bytes. One exception to the second: a name
 * `door_basename_relays_stdin` accepts has its stdin drained, sent warm and
 * re-fed to the cold child.
 *
 * PM RULING (2026-08-21): a live op must never silently execute the authoring engine
 * (the live working tree) -- the published engine, or a loud failure, are
 * the only two acceptable outcomes; a slow-but-working degrade to the
 * wrong engine is worse than an outright error because it hides the
 * engine's real state. This file's fallback satisfies that by construction
 * (see `fall_through()`'s own comment): it
 * spawns the SAME entrypoint (`coordinator-invoke.py`, via
 * `cc_invoke.require_dispatch_engine_on_path()`) that already owns this
 * policy for every other cold caller, rather than deriving a second
 * answer to "which engine" in C.
 *
 * WHY SHA-1 IS HAND-ROLLED rather than calling into bcrypt.dll: loading a
 * DLL neither already mapped into this process nor needed for anything else
 * on the fast path costs more than the ~50-line hash it would compute.
 * `sha1_hex16` is the well-known public-domain shape (Steve Reid / Wei Dai
 * lineage), operating on a byte buffer and emitting a raw 20-byte digest;
 * only the first 8 bytes (16 hex chars) of it are ever used, matching
 * Python's `hashlib.sha1(...).hexdigest()[:16]`. It lives in `door_core.c`
 * now, not below -- see the `#include "door_core.h"` note.
 *
 * WHY THE ENGINE ROOT IS RESOLVED AT RUNTIME FROM A SIDECAR FILE, not
 * baked into the binary: baking it (this file's own earlier shape) meant
 * the binary could only be produced BY compiling ON the target machine,
 * which would make clang or MSVC an install-chain dependency on every box
 * that installs coordinator. `resolve_engine_root()` instead reads a
 * single line from `door.engine-root.txt` next to this executable (see
 * that function's docstring for the exact contract and the env-var
 * override), so ONE binary, built once, ships to every box. The
 * canonicalisation authority stays exactly what it always was --
 * `Path(engine_root).resolve()` -- because the sidecar's WRITER
 * (`build.py`) is the one Python-side place that resolves it, and this
 * file only ever consumes an already-resolved string. No C-side path
 * canonicalisation exists anywhere in this file; the clone-hash input is
 * therefore still guaranteed byte-identical to `election.pipe_name`'s own
 * computation by construction, not by a parallel reimplementation of
 * `Path.resolve()`'s Windows semantics.
 *
 * WHAT THE FALLBACK RUNS, AND WHY IT IS NEVER A BARE `-m`: `fall_through()`
 * spawns `{python} {engine_root}\coordinator\bin\<this image's own resolved
 * basename>.py <argv>` (C0: name-aware, see `door_entrypoint_basename()` --
 * `coordinator-invoke.py` for a door installed under the default name,
 * FAILING CLOSED for any other name whose script does not exist) -- a
 * SCRIPT PATH, one whose own trampoline calls
 * `cc_invoke.require_dispatch_engine_on_path()` to resolve the engine
 * it runs against. An earlier revision of this file spawned a bare
 * `python -m coordinator_core.invoke <argv>` instead, specifically so the
 * fallback would need no resolved engine root at all -- that was a
 * correctness regression, caught before it shipped: verified directly
 * that a bare `-m` on this box resolves `coordinator_core` through the
 * ambient editable-install `sys.meta_path` pin, which points at the LIVE
 * working tree, not a published engine (DR-315 §2). Per PM ruling
 * (2026-08-21): a live op must never silently fall back to executing
 * the authoring engine's live tree -- it must run the published engine, or fail loudly.
 * Spawning the SCRIPT (not the bare module) is what buys that: the
 * script's own self-location-first resolution
 * (the colocated-root resolver's contract) agrees with whatever root
 * THIS file already validated as a real, stamped engine (see
 * `resolve_engine_root()` below) -- it is never
 * handed an unvalidated path to resolve from. `engine_root` -- from
 * `resolve_engine_root()` -- is therefore load-bearing for the fallback, not optional the way the
 * retired `-m` design needed it to be. If NEITHER source names a script
 * that still exists on disk, `CreateProcessW` still succeeds (`python.exe`
 * itself is a real binary) but the spawned interpreter fails to open the
 * missing script and exits nonzero with its own "can't open file" message
 * on stderr -- a loud failure, never a silent wrong-engine run, and never
 * this file printing a success envelope for it. A missing/invalid sidecar
 * therefore still falls through SILENTLY at THIS layer (module
 * docstring's safety property is about the DOOR's own doubt, not about
 * the entrypoint it hands off to) -- what happens next is the spawned
 * `coordinator-invoke.py`'s own resolution and its own fail-loud
 * contract, unchanged and un-duplicated here.
 *
 * The engine TOKEN, by contrast, is deliberately NOT cached anywhere
 * (sidecar or otherwise): it is a generation stamp over
 * `coordinator_core/_engine_stamp`'s bytes and rotates on every publish
 * round (`skew.compute_client_token`). This program re-reads that file
 * and re-hashes it on every invocation, the same way
 * `warm.client.engine_token()` does -- caching it would let this binary
 * silently address a stale generation's pipe forever.
 */

#include <windows.h>
#include <shellapi.h>
#include <sddl.h>
#include <errno.h>
#include <fcntl.h>
#include <io.h>
#include <sys/stat.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <wchar.h>
#include <wctype.h>

/* Suppresses the AppStarting busy cursor a child launch would otherwise
 * raise; absent from older SDK headers. */
#ifndef STARTF_FORCEOFFFEEDBACK
#define STARTF_FORCEOFFFEEDBACK 0x00000080
#endif

/* THE OS-AGNOSTIC HALF LIVES HERE, and used to live in this file. SHA-1,
 * the growable `buf_t`, the JSON envelope reader, and -- the load-bearing
 * one -- `is_provably_undispatched()` are shared verbatim with the POSIX
 * door (`door_posix.c`) rather than existing as two copies that a future
 * edit could silently desynchronise. That mattered most for the safety
 * classification: it is the one function whose whole job is preventing the
 * 2026-08-19 double-execution, and it must not be possible to fix it on one
 * platform and not the other.
 *
 * `door_core.c` is compiled and linked alongside this file -- see
 * `build.py :: _compile`, which passes the door directory as an include
 * path and both sources to the compiler. */
#include "door_core.h"

/* THE DECLARED ENV FORWARDING SET's names, X-macro'd -- generated from
 * `coordinator_core/warm/env_forwarding.py`'s `FORWARDING_SET`, shared
 * verbatim with `door_posix.c` (see `door_env_set.h`'s own docstring).
 * This leg's `X` expands each name into a `wchar_t*` literal, consumed by
 * the `_env` loop further down. */
#include "door_env_set.h"

/* THE COLD-LEG INTERPRETER IS NEVER COMPILED IN. It is resolved at run time
 * by `python_exe_w()` (below): `door.python.txt` beside this executable, else
 * the `py -3` launcher. A path baked at build time named the build box's
 * interpreter, absent everywhere else (exit 127 on every cold fall-through). */
#define PYTHON_SIDECAR_FILENAME L"door.python.txt"
#define PYTHON_LAUNCHER_W L"py"
#define PYTHON_LAUNCHER_ARG_W L"-3"


#ifndef DOOR_PRIVATE_REQUIRED
#define DOOR_PRIVATE_REQUIRED 0
#endif
#if DOOR_PRIVATE_REQUIRED
static int private_not_delivered(const char *reason);
#endif

#define ENGINE_ROOT_SIDECAR_FILENAME L"door.engine-root.txt"

/* Must equal election.OWNER_SID_RECORD_NAME. One line: the SID of the user
 * that owns the warm engine; it names the pipe, so a client running as another
 * user (the codex sandbox) dials the owner's pipe. */
#define OWNER_SID_SIDECAR_FILENAME L"door.owner-sid.txt"

/* Debug/advanced override, checked before the sidecar. Documented in
 * README.md -- NOT part of the normal install-chain contract, and NOT a
 * substitute for it: a value set here is used VERBATIM, with the same
 * "must already be `Path(...).resolve()`-canonical" requirement the
 * sidecar carries, because this file still performs no path
 * canonicalisation of its own (module docstring). Exists for pointing a
 * single door.exe at a second engine clone during development without a
 * rebuild or a second sidecar file. */
#define ENGINE_ROOT_ENV_OVERRIDE L"COORDINATOR_DOOR_ENGINE_ROOT"

/* THE MULTI-NAME NATIVE-INVOCATION SURFACE (C0, docs/research/spike-verdicts/
 * 2026-08-27-multi-name-native-invocation-surface.md). This binary's image is
 * name-agnostic today -- a hardlink installed as e.g. `cross-repo-memo.exe`
 * dispatches correctly on the WARM hit, but on a MISS its cold fallback
 * (`fall_through`, below) used to hardcode `coordinator-invoke.py`
 * unconditionally, mis-dispatching under the wrong CLI's argument grammar
 * (a renamed door's miss is the COMMON path -- median server lifetime 5.7
 * minutes -- not a corner case). The fix: resolve THIS image's own basename
 * (via `GetModuleFileNameW`, never `argv[0]` -- see `get_own_directory`'s own
 * comment on why) and use it for BOTH legs -- the cold fallback's script
 * name AND the warm request's `entrypoint` field -- from the SAME single
 * resolution (`resolve_own_basename`, called once from `main`), so the two
 * legs cannot silently diverge on what "this image's name" means.
 *
 * `DOOR_DEFAULT_ENTRYPOINT_W` is the one name this file ever compares the
 * resolved basename against -- a self-identity check ("is this image
 * installed under the name the server has always assumed"), never a
 * translation table: no argv is mapped to an op, no name is mapped to a
 * different name. When the resolved basename equals this constant, the wire
 * request omits `entrypoint` entirely (BACKWARD COMPATIBILITY IS AN AC: a
 * door installed under its current single name must produce a request the
 * current server handles identically to before this field existed) and the
 * cold fallback's script path is `coordinator-invoke.py`, byte-identical to
 * the pre-C0 hardcoded literal. Any OTHER resolved basename includes
 * `entrypoint` on the wire and targets `<that-basename>.py` cold -- FAILING
 * CLOSED (a diagnostic naming the image and the missing script, no process
 * spawned) if no such script exists, rather than ever substituting
 * `coordinator-invoke.py` for it. */
#define DOOR_DEFAULT_ENTRYPOINT_W L"coordinator-invoke"

/* Token-pastes `L` onto a narrow string-literal MACRO's expansion, rather
 * than a hand-duplicated `L"..."` literal -- so the two doors' shared
 * env-var/value names (`door_core.h`'s `DOOR_STDIN_MODE_ENV_NAME` /
 * `DOOR_STDIN_MODE_HOOK_VALUE`) have exactly one spelling each, never a
 * Windows-wide copy that could drift from the POSIX narrow one. The
 * indirection through `DOOR_WIDEN` (rather than pasting `DOOR_WIDEN2`
 * directly) is required for `L##x` to see `x` already macro-expanded. */
#define DOOR_WIDEN2(x) L##x
#define DOOR_WIDEN(x) DOOR_WIDEN2(x)


static char *wide_to_utf8(const wchar_t *w, int *out_len) {
    int needed = WideCharToMultiByte(CP_UTF8, 0, w, -1, NULL, 0, NULL, NULL);
    if (needed <= 0) return NULL;
    char *out = (char *)malloc((size_t)needed);
    if (!out) return NULL;
    WideCharToMultiByte(CP_UTF8, 0, w, -1, out, needed, NULL, NULL);
    if (out_len) *out_len = needed - 1; 
    return out;
}


static int door_engine_address_w(const wchar_t *engine_root_w, const char *engine_root_u8,
                                 size_t engine_root_u8_len, const wchar_t *sid_w,
                                 char engine_token[17], char clone_hash[17], wchar_t pipe_name[512]);

static int env_pair_append_w(buf_t *pairs, const wchar_t *name, const wchar_t *value) {
    int name_len, val_len;
    char *name_u8 = wide_to_utf8(name, &name_len);
    char *val_u8 = name_u8 ? wide_to_utf8(value, &val_len) : NULL;
    int ok = name_u8 != NULL && val_u8 != NULL;
    if (ok) {
        ok &= buf_append_cstr(pairs, pairs->len > 0 ? ",\"" : "\"");
        ok &= buf_append_json_escaped(pairs, name_u8, (size_t)name_len);
        ok &= buf_append_cstr(pairs, "\":\"");
        ok &= buf_append_json_escaped(pairs, val_u8, (size_t)val_len);
        ok &= buf_append_cstr(pairs, "\"");
    }
    free(name_u8);
    free(val_u8);
    return ok;
}

static wchar_t *utf8_to_wide(const char *u8) {
    int needed = MultiByteToWideChar(CP_UTF8, 0, u8, -1, NULL, 0);
    if (needed <= 0) return NULL;
    wchar_t *out = (wchar_t *)malloc((size_t)needed * sizeof(wchar_t));
    if (!out) return NULL;
    MultiByteToWideChar(CP_UTF8, 0, u8, -1, out, needed);
    return out;
}


static wchar_t *current_user_sid_w(void) {
    HANDLE token = NULL;
    wchar_t *result = NULL;

    if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token)) {
        return NULL;
    }

    DWORD needed = 0;
    GetTokenInformation(token, TokenUser, NULL, 0, &needed);
    if (needed == 0) {
        CloseHandle(token);
        return NULL;
    }
    unsigned char *buf = (unsigned char *)malloc(needed);
    if (!buf) {
        CloseHandle(token);
        return NULL;
    }
    if (!GetTokenInformation(token, TokenUser, buf, needed, &needed)) {
        free(buf);
        CloseHandle(token);
        return NULL;
    }

    TOKEN_USER *tu = (TOKEN_USER *)buf;
    LPWSTR sid_str = NULL;
    /* The security-identifier member of Win32's `TOKEN_USER` collides with a
     * reviewer persona name the publish transform scrubs. Both halves are
     * handled: `percolate/substitute.py :: _is_member_access` stops the
     * transform rewriting the field (it once shipped a `door.c` whose call
     * below read `tu->User.the Game Dev Reviewer`, which cannot compile), and
     * the line escape below stops the mirror's own identity checker flagging
     * the surviving literal. Renaming is not available: the field spelling is
     * Microsoft's. This comment deliberately does NOT write that member name
     * as prose -- prose is exactly what the transform is right to rewrite,
     * and an earlier version of this comment scrubbed itself into a finding. */
    if (ConvertSidToStringSidW(tu->User.Sid, &sid_str)) {  /* noqa: identity-names */
        size_t chars = wcslen(sid_str) + 1;
        result = (wchar_t *)malloc(chars * sizeof(wchar_t));
        if (result) memcpy(result, sid_str, chars * sizeof(wchar_t));
        LocalFree(sid_str);
    }

    free(buf);
    CloseHandle(token);
    return result;
}

/* =========================================================================
 * Engine root resolution -- read at runtime, never baked. See the module
 * docstring's "WHY THE ENGINE ROOT IS RESOLVED AT RUNTIME" note.
 * ========================================================================= */


static int get_own_directory(wchar_t *out, DWORD out_chars) {
    wchar_t full_path[MAX_PATH * 2];
    DWORD len = GetModuleFileNameW(NULL, full_path, MAX_PATH * 2);
    if (len == 0 || len >= MAX_PATH * 2) return 0;
    wchar_t *last_sep = wcsrchr(full_path, L'\\');
    if (!last_sep) return 0;
    size_t dir_len = (size_t)(last_sep - full_path) + 1; 
    if (dir_len >= out_chars) return 0;
    memcpy(out, full_path, dir_len * sizeof(wchar_t));
    out[dir_len] = L'\0';
    return 1;
}

/* THE ONE RESOLUTION both legs read this image's own name from -- see
 * `DOOR_DEFAULT_ENTRYPOINT_W`'s own comment. A file-static rather than a
 * value threaded through every `fall_through`/`fall_through_and_free` call
 * site: this door is single-threaded and single-shot (one process, one
 * request, then exit), so a process-wide "what is my own name" fact costs
 * nothing to hold globally and avoids widening every existing fallback call
 * site's signature for a value that never varies within one run.
 *
 * `g_own_basename_ok` is 0 until `resolve_own_basename()` (called once, near
 * the top of `main`) succeeds; every reader must check it before trusting
 * `g_own_basename_w`. On the rare failure of `GetModuleFileNameW` itself
 * (this file's other callers of it already treat that as fall-through-worthy
 * doubt), `fall_through` falls back to `DOOR_DEFAULT_ENTRYPOINT_W` -- the
 * exact literal this file always spawned before C0, so an unresolvable
 * image name degrades to the pre-C0 behaviour rather than refusing outright
 * for a failure this file has never otherwise treated as fatal. */
static wchar_t g_own_basename_w[MAX_PATH];
static int g_own_basename_ok = 0;


static void resolve_own_basename(void) {
    wchar_t full_path[MAX_PATH * 2];
    DWORD len = GetModuleFileNameW(NULL, full_path, MAX_PATH * 2);
    if (len == 0 || len >= MAX_PATH * 2) return;

    wchar_t *last_sep = wcsrchr(full_path, L'\\');
    wchar_t *name_start = last_sep ? last_sep + 1 : full_path;

    wchar_t *dot = wcsrchr(name_start, L'.');
    size_t name_len = dot ? (size_t)(dot - name_start) : wcslen(name_start);
    if (name_len == 0 || name_len >= MAX_PATH) return;

    memcpy(g_own_basename_w, name_start, name_len * sizeof(wchar_t));
    g_own_basename_w[name_len] = L'\0';
    g_own_basename_ok = 1;
}


static const wchar_t *door_entrypoint_basename(void) {
    return g_own_basename_ok ? g_own_basename_w : DOOR_DEFAULT_ENTRYPOINT_W;
}


/* Why a ladder rung yielded no candidate. Reported per rung by the refusal. */
enum { RUNG_UNSET = 0, RUNG_ABSENT, RUNG_UNREADABLE, RUNG_REJECTED };

/* Reads a small file, trims trailing whitespace. On NULL, `*why` is
 * RUNG_ABSENT (no such file) or RUNG_UNREADABLE (present but empty,
 * oversized, or unreadable). */
static char *read_trimmed_file_utf8(const wchar_t *path, size_t *out_len, int *why) {
    HANDLE h = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL,
                            OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) {
        DWORD err = GetLastError();
        *why = (err == ERROR_FILE_NOT_FOUND || err == ERROR_PATH_NOT_FOUND)
                   ? RUNG_ABSENT : RUNG_UNREADABLE;
        return NULL;
    }
    *why = RUNG_UNREADABLE;

    LARGE_INTEGER size;
    if (!GetFileSizeEx(h, &size) || size.QuadPart <= 0 || size.QuadPart > 4096) {
        CloseHandle(h);
        return NULL;
    }
    size_t len = (size_t)size.QuadPart;
    char *buf = (char *)malloc(len + 1);
    if (!buf) { CloseHandle(h); return NULL; }
    DWORD got = 0;
    BOOL ok = ReadFile(h, buf, (DWORD)len, &got, NULL);
    CloseHandle(h);
    if (!ok || got != len) { free(buf); return NULL; }
    buf[len] = '\0';

    len = trim_sidecar_trailing(buf, len);
    if (len == 0) { free(buf); return NULL; }
    *out_len = len;
    return buf;
}

static char *read_sidecar_utf8(const wchar_t *own_dir, size_t *out_len, int *why) {
    wchar_t sidecar_path[MAX_PATH * 2];
    if (swprintf(sidecar_path, MAX_PATH * 2, L"%s%s", own_dir,
                 ENGINE_ROOT_SIDECAR_FILENAME) < 0) {
        *why = RUNG_UNREADABLE;
        return NULL;
    }
    return read_trimmed_file_utf8(sidecar_path, out_len, why);
}

/* SID that names the warm pipe: the owner-SID record beside this executable
 * when it holds `S-1-` followed by digits and hyphens only, else the caller's
 * own SID (no record, unreadable, or malformed). Malloc'd; NULL when neither
 * resolves. */
static wchar_t *owner_sid_w(void) {
    wchar_t own_dir[MAX_PATH * 2];
    wchar_t record_path[MAX_PATH * 2];
    if (get_own_directory(own_dir, MAX_PATH * 2) &&
        swprintf(record_path, MAX_PATH * 2, L"%s%s", own_dir, OWNER_SID_SIDECAR_FILENAME) >= 0) {
        size_t len = 0;
        int why = RUNG_UNREADABLE;
        char *text = read_trimmed_file_utf8(record_path, &len, &why);
        if (text) {
            int well_formed = len > 4 && len < 256 && strncmp(text, "S-1-", 4) == 0;
            for (size_t i = 4; well_formed && i < len; i++) {
                if (!((text[i] >= '0' && text[i] <= '9') || text[i] == '-')) well_formed = 0;
            }
            wchar_t *sid = NULL;
            if (well_formed) {
                sid = (wchar_t *)malloc((len + 1) * sizeof(wchar_t));
                if (sid) {
                    for (size_t i = 0; i < len; i++) sid[i] = (wchar_t)text[i];
                    sid[len] = L'\0';
                }
            }
            free(text);
            if (sid) return sid;
        }
    }
    return current_user_sid_w();
}

/* Interpreter for every cold spawn (fall-through, script-path spawn, server
 * spawn). Ladder, resolved once per process:
 *   1. the single line of `door.python.txt` next to this executable, when it
 *      names an existing file (a stale or empty record falls through);
 *   2. the `py -3` launcher, located by `CreateProcessW`'s own PATH search.
 * `python_launcher_arg_w()` is the extra argument rung 2 needs, else NULL. */
static wchar_t g_python_exe_w[MAX_PATH * 2];
static int g_python_resolved = 0;
static int g_python_is_launcher = 1;

static const wchar_t *python_exe_w(void) {
    if (g_python_resolved) return g_python_exe_w;
    g_python_resolved = 1;
    wcscpy(g_python_exe_w, PYTHON_LAUNCHER_W);

    wchar_t own_dir[MAX_PATH * 2];
    wchar_t sidecar_path[MAX_PATH * 2];
    if (!get_own_directory(own_dir, MAX_PATH * 2) ||
        swprintf(sidecar_path, MAX_PATH * 2, L"%s%s", own_dir, PYTHON_SIDECAR_FILENAME) < 0) {
        return g_python_exe_w;
    }
    size_t len = 0;
    int why = RUNG_UNREADABLE;
    char *path_u8 = read_trimmed_file_utf8(sidecar_path, &len, &why);
    if (!path_u8) return g_python_exe_w;
    wchar_t *path_w = utf8_to_wide(path_u8);
    free(path_u8);
    if (!path_w) return g_python_exe_w;
    WIN32_FILE_ATTRIBUTE_DATA attrs;
    if (wcslen(path_w) < MAX_PATH * 2 &&
        GetFileAttributesExW(path_w, GetFileExInfoStandard, &attrs) &&
        !(attrs.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY)) {
        wcscpy(g_python_exe_w, path_w);
        g_python_is_launcher = 0;
    }
    free(path_w);
    return g_python_exe_w;
}

static const wchar_t *python_launcher_arg_w(void) {
    python_exe_w();
    return g_python_is_launcher ? PYTHON_LAUNCHER_ARG_W : NULL;
}

/* True iff `root_w` carries a real, non-empty `coordinator_core\
 * _engine_stamp` (mirroring `warm.engine_root.is_engine_root`'s own
 * readable-and-non-empty check, reimplemented here rather than imported
 * because this file has no Python to import from). Shared by
 * `resolve_engine_root()` (validating the sidecar/env-supplied root) --
 * ONE validation, since a
 * root failing this check is exactly the kind of doubt the safety
 * property exists for regardless of which source produced
 * it. */
static int is_valid_engine_root_w(const wchar_t *root_w) {
    wchar_t stamp_path[MAX_PATH * 2];
    if (swprintf(stamp_path, MAX_PATH * 2, L"%s\\coordinator_core\\_engine_stamp", root_w) < 0) {
        return 0;
    }
    WIN32_FILE_ATTRIBUTE_DATA stamp_attrs;
    if (!GetFileAttributesExW(stamp_path, GetFileExInfoStandard, &stamp_attrs) ||
        (stamp_attrs.nFileSizeHigh == 0 && stamp_attrs.nFileSizeLow == 0)) {
        return 0;
    }
    return 1;
}

/* THE PER-INVOCATION ESCAPE HATCH -- see door_core.h's own doc comment on
 * `door_env_value_is_falsy` for the full contract. Reads the wide env var
 * once, converts it to UTF-8 (the same `wide_to_utf8` every other env-value
 * read in this file already uses), and hands it to the shared predicate so
 * this door cannot recognise a different falsy-token set than door_posix.c
 * or the Python client. An unset or oversized value is not falsy -- the
 * escape hatch has no opinion, not a default. */
static int door_env_warm_is_falsy(void) {
    wchar_t value[32];
    DWORD got = GetEnvironmentVariableW(L"COORDINATOR_WARM", value, 32);
    if (got == 0 || got >= 32) return 0;
    int len;
    char *value_u8 = wide_to_utf8(value, &len);
    if (!value_u8) return 0;
    int falsy = door_env_value_is_falsy(value_u8);
    free(value_u8);
    return falsy;
}

/* Per-rung verdicts of the last `resolve_engine_root()` run, in ladder order
 * (override, sidecar, pointer); `fall_through` prints them in its refusal. An
 * empty slot means that rung was never consulted. */
static wchar_t g_rung_note[3][MAX_PATH * 2 + 96];

static void note_rung(int rung, const wchar_t *label, int why, const wchar_t *path) {
    const wchar_t *verdict;
    switch (why) {
        case RUNG_UNSET:      verdict = L"unset"; break;
        case RUNG_ABSENT:     verdict = L"absent"; break;
        case RUNG_UNREADABLE: verdict = L"unreadable"; break;
        default:              verdict = L"is not a stamped engine root"; break;
    }
    if (path != NULL) {
        swprintf(g_rung_note[rung], MAX_PATH * 2 + 96, L"%s %s %s", label, path, verdict);
    } else {
        swprintf(g_rung_note[rung], MAX_PATH * 2 + 96, L"%s %s", label, verdict);
    }
}

/* Settings home, porting the zero-spawn rungs of
 * `coordinator_core._settings_home.settings_home`: COORDINATOR_SETTINGS_HOME
 * verbatim (an override equal to <base>\<legacy> while <base>\<new> exists is
 * the stale default and resolves to <new>), else <CLAUDE_HOME or USERPROFILE>\<new>
 * when it exists, else <legacy> when it exists, else <new>. No memo. */
#define SETTINGS_DIR_NAME_W L".agent-coordinator-settings"
#define LEGACY_SETTINGS_DIR_NAME_W L".coordinator-claude-settings"

static int settings_dir_exists_w(const wchar_t *base, const wchar_t *name) {
    wchar_t p[MAX_PATH * 2 + 64];
    if (swprintf(p, sizeof p / sizeof p[0], L"%s\\%s", base, name) < 0) return 0;
    return GetFileAttributesW(p) != INVALID_FILE_ATTRIBUTES;
}

/* Lexical equality: case-insensitive, `/` equals `\`, trailing separators ignored. */
static int settings_path_equal_w(const wchar_t *a, const wchar_t *b) {
    size_t la = wcslen(a), lb = wcslen(b);
    while (la > 1 && (a[la - 1] == L'\\' || a[la - 1] == L'/')) la--;
    while (lb > 1 && (b[lb - 1] == L'\\' || b[lb - 1] == L'/')) lb--;
    if (la != lb) return 0;
    for (size_t i = 0; i < la; i++) {
        wchar_t x = a[i], y = b[i];
        if (x == L'/') x = L'\\';
        if (y == L'/') y = L'\\';
        if (towlower(x) != towlower(y)) return 0;
    }
    return 1;
}

static int settings_home_w(wchar_t *out, DWORD out_chars) {
    wchar_t base[MAX_PATH * 2];
    int have_base = 0;
    DWORD got = GetEnvironmentVariableW(L"CLAUDE_HOME", base, MAX_PATH * 2);
    if (!(got > 0 && got < MAX_PATH * 2)) {
        got = GetEnvironmentVariableW(L"USERPROFILE", base, MAX_PATH * 2);
        have_base = got > 0 && got < MAX_PATH * 2;
    } else {
        have_base = 1;
    }
    got = GetEnvironmentVariableW(L"COORDINATOR_SETTINGS_HOME", out, out_chars);
    if (got > 0 && got < out_chars) {
        if (have_base && settings_dir_exists_w(base, SETTINGS_DIR_NAME_W)) {
            wchar_t legacy[MAX_PATH * 2 + 64];
            if (swprintf(legacy, sizeof legacy / sizeof legacy[0], L"%s\\%s", base,
                         LEGACY_SETTINGS_DIR_NAME_W) >= 0 &&
                settings_path_equal_w(out, legacy)) {
                return swprintf(out, out_chars, L"%s\\%s", base, SETTINGS_DIR_NAME_W) >= 0;
            }
        }
        return 1;
    }
    if (!have_base) return 0;
    const wchar_t *name = SETTINGS_DIR_NAME_W;
    if (!settings_dir_exists_w(base, SETTINGS_DIR_NAME_W) &&
        settings_dir_exists_w(base, LEGACY_SETTINGS_DIR_NAME_W))
        name = LEGACY_SETTINGS_DIR_NAME_W;
    return swprintf(out, out_chars, L"%s\\%s", base, name) >= 0;
}

/* Takes ownership of `root_u8`. On a stamped root fills the outputs and
 * returns 1; otherwise frees it, records the rejection against `rung`, and
 * returns 0 so the caller falls to the next rung. */
static int accept_candidate(char *root_u8, size_t root_u8_len, int rung, const wchar_t *label,
                            wchar_t **out_w, char **out_u8, size_t *out_u8_len) {
    wchar_t *root_w = utf8_to_wide(root_u8);
    if (!root_w) { free(root_u8); note_rung(rung, label, RUNG_UNREADABLE, NULL); return 0; }
    if (!is_valid_engine_root_w(root_w)) {
        note_rung(rung, label, RUNG_REJECTED, root_w);
        free(root_u8); free(root_w);
        return 0;
    }
    *out_w = root_w;
    *out_u8 = root_u8;
    *out_u8_len = root_u8_len;
    return 1;
}

/* Resolves the engine root this invocation should target. Ladder, first
 * stamped candidate wins (an unstamped one falls to the next rung):
 *   1. env-var override (`ENGINE_ROOT_ENV_OVERRIDE`)
 *   2. the sidecar file next to this executable
 *   3. <settings-home>\machine-local\.agent-klabauter-root
 * No rung resolving means `build_fallback_cmdline` refuses.
 *
 * On success, fills `*out_w` (malloc'd wide string, for CreateFileW) and
 * `*out_u8`/`*out_u8_len` (malloc'd UTF-8 bytes, NOT NUL-assumed by the
 * caller -- length is authoritative -- for the clone-hash SHA-1 input)
 * and returns 1. Returns 0 on ANY failure, at which point neither output
 * pointer is written -- callers must not read them. This function itself
 * never prints anything; `g_rung_note` carries the per-rung verdicts. */
static int resolve_engine_root(wchar_t **out_w, char **out_u8, size_t *out_u8_len) {
    static const wchar_t *const labels[3] = {
        L"override COORDINATOR_DOOR_ENGINE_ROOT", L"sidecar", L"pointer" };
    for (int i = 0; i < 3; i++) g_rung_note[i][0] = L'\0';

    wchar_t env_buf[MAX_PATH * 2];
    DWORD env_len = GetEnvironmentVariableW(ENGINE_ROOT_ENV_OVERRIDE, env_buf, MAX_PATH * 2);
    if (env_len > 0 && env_len < MAX_PATH * 2) {
        for (DWORD i = 0; i < env_len; i++) if (env_buf[i] == L'/') env_buf[i] = L'\\';
        int u8_len;
        char *root_u8 = wide_to_utf8(env_buf, &u8_len);
        if (root_u8 &&
            accept_candidate(root_u8, (size_t)u8_len, 0, labels[0], out_w, out_u8, out_u8_len)) {
            return 1;
        }
    } else {
        note_rung(0, labels[0], RUNG_UNSET, NULL);
    }

    wchar_t own_dir[MAX_PATH * 2];
    if (get_own_directory(own_dir, MAX_PATH * 2)) {
        size_t len = 0;
        int why = RUNG_UNREADABLE;
        char *root_u8 = read_sidecar_utf8(own_dir, &len, &why);
        if (root_u8) {
            if (accept_candidate(root_u8, len, 1, labels[1], out_w, out_u8, out_u8_len)) return 1;
        } else {
            note_rung(1, labels[1], why, NULL);
        }
    } else {
        note_rung(1, labels[1], RUNG_UNREADABLE, NULL);
    }

    wchar_t pointer_path[MAX_PATH * 2];
    wchar_t home_w[MAX_PATH * 2];
    if (settings_home_w(home_w, MAX_PATH * 2) &&
        swprintf(pointer_path, MAX_PATH * 2, L"%s\\machine-local\\.agent-klabauter-root", home_w) >= 0) {
        size_t len = 0;
        int why = RUNG_UNREADABLE;
        char *root_u8 = read_trimmed_file_utf8(pointer_path, &len, &why);
        if (root_u8) {
            for (size_t i = 0; i < len; i++) if (root_u8[i] == '/') root_u8[i] = '\\';
            if (accept_candidate(root_u8, len, 2, labels[2], out_w, out_u8, out_u8_len)) return 1;
        } else {
            note_rung(2, labels[2], why, pointer_path);
        }
    } else {
        note_rung(2, labels[2], RUNG_UNSET, NULL);
    }
    return 0;
}


static int quote_arg_w(buf_t *out_u8, const wchar_t *arg) {
    
    int arg_len_bytes;
    char *arg_u8 = wide_to_utf8(arg, &arg_len_bytes);
    if (!arg_u8) return 0;

    int needs_quotes = (arg_len_bytes == 0);
    for (int i = 0; i < arg_len_bytes && !needs_quotes; i++) {
        char c = arg_u8[i];
        if (c == ' ' || c == '\t' || c == '"') needs_quotes = 1;
    }

    if (!needs_quotes) {
        int ok = buf_append(out_u8, arg_u8, (size_t)arg_len_bytes);
        free(arg_u8);
        return ok;
    }

    if (!buf_append(out_u8, "\"", 1)) { free(arg_u8); return 0; }
    int backslashes = 0;
    for (int i = 0; i < arg_len_bytes; i++) {
        char c = arg_u8[i];
        if (c == '\\') {
            backslashes++;
            continue;
        }
        if (c == '"') {
            for (int k = 0; k < backslashes * 2 + 1; k++) {
                if (!buf_append(out_u8, "\\", 1)) { free(arg_u8); return 0; }
            }
            if (!buf_append(out_u8, "\"", 1)) { free(arg_u8); return 0; }
            backslashes = 0;
            continue;
        }
        for (int k = 0; k < backslashes; k++) {
            if (!buf_append(out_u8, "\\", 1)) { free(arg_u8); return 0; }
        }
        backslashes = 0;
        if (!buf_append(out_u8, &c, 1)) { free(arg_u8); return 0; }
    }
    for (int k = 0; k < backslashes * 2; k++) {
        if (!buf_append(out_u8, "\\", 1)) { free(arg_u8); return 0; }
    }
    int ok = buf_append(out_u8, "\"", 1);
    free(arg_u8);
    return ok;
}


/* Set once, at the very top of `main`, from the caller's own declaration
 * (`DOOR_STDIN_MODE_ENV_NAME`) -- never sniffed from the pipe handle (see
 * door_core.h for why). `fall_through`, below, reads this flag as its
 * FIRST statement precisely because it is the single choke point every
 * pre-delivery doubt and the one post-delivery `is_provably_undispatched`
 * jump in this file already funnels through (directly, or via
 * `fall_through_and_free`) -- so gating there, once, covers every existing
 * call site and any added later without a second edit. */
static int g_door_hook_mode = 0;

/* Set once stdin has been drained for a relayed name (door_core.h ::
 * door_basename_relays_stdin). Every cold exit after that must re-feed these
 * bytes, and nothing but a rendered line may reach stdout. */
static int g_relay_mode = 0;
static const char *g_relay_payload = NULL;
static size_t g_relay_payload_len = 0;

/* Set once in `main` from argv (`--advisory` anywhere, per `door_argv_declares_advisory`); the
 * argv forwarded onward has its leading door flags stripped, so this is the only record. */
static int g_door_advisory = 0;

/* True iff the caller declared hook mode.`GetEnvironmentVariableW` mirrors
 * the read shape this file already uses for `COORDINATOR_SETTINGS_HOME`/
 * session-id lookups (see those sites) rather than introducing `_wgetenv`
 * (deprecated by the UCRT). A value that does not fit `value` or does not
 * match exactly is "not hook mode" -- there is no third state. */
static int door_stdin_mode_is_hook(void) {
    wchar_t value[32];
    DWORD got = GetEnvironmentVariableW(
        DOOR_WIDEN(DOOR_STDIN_MODE_ENV_NAME), value, 32);
    if (got == 0 || got >= 32) return 0;
    return wcscmp(value, DOOR_WIDEN(DOOR_STDIN_MODE_HOOK_VALUE)) == 0;
}

/* `door_stdin_reader_t` for the Windows standard-input handle. Reaching
 * this callback at all means hook mode was declared -- an ordinary
 * blocking `ReadFile` is correct here (door_core.h's own docs on why the
 * NO-mode-declared case must never reach a read call at all, not this
 * one). `ERROR_BROKEN_PIPE` is the writer closing its end -- true
 * end-of-stream for a pipe, mapped to the same `0` a POSIX `read()` returns
 * at EOF so `door_drain_stdin_bounded`'s shared loop needs no platform
 * branch. */
static long door_stdin_read_chunk(void *reader_ctx, char *buf, size_t cap) {
    (void)reader_ctx;
    HANDLE h = GetStdHandle(STD_INPUT_HANDLE);
    if (h == NULL || h == INVALID_HANDLE_VALUE) return -1;
    DWORD got = 0;
    if (!ReadFile(h, buf, (DWORD)cap, &got, NULL)) {
        return (GetLastError() == ERROR_BROKEN_PIPE) ? 0 : -1;
    }
    return (long)got;
}


static int door_argv_declares_params_stdin_w(int argc, wchar_t **wargv) {
    if (argc <= 1 || wargv == NULL) return 0;
    const char **argv_u8 = (const char **)calloc((size_t)argc, sizeof(char *));
    if (!argv_u8) return 0;
    int declared = 0;
    int converted = 1;
    for (int i = 1; i < argc; i++) {
        int len = 0;
        argv_u8[i] = wide_to_utf8(wargv[i], &len);
        if (!argv_u8[i]) { converted = 0; break; }
    }
    if (converted) {
        declared = door_argv_declares_params_stdin(argc, argv_u8);
    }
    for (int i = 1; i < argc; i++) free((void *)argv_u8[i]);
    free(argv_u8);
    return declared;
}


/* Reads the door's own flags off argv and strips the leading run in place (shifting the
 * pointers; the array's allocation is unchanged for LocalFree). `*stdin_hook` / `*advisory`
 * are written only when non-NULL. Safe on NULL or an unconvertible argv: nothing stripped. */
static void door_take_flags_w(int *argc, wchar_t **wargv, int *stdin_hook, int *advisory) {
    if (stdin_hook) *stdin_hook = 0;
    if (advisory) *advisory = 0;
    if (!argc || *argc <= 1 || wargv == NULL) return;
    const char **argv_u8 = (const char **)calloc((size_t)*argc, sizeof(char *));
    if (!argv_u8) return;
    const int orig_argc = *argc;
    int converted = 1;
    for (int i = 1; i < orig_argc; i++) {
        int len = 0;
        argv_u8[i] = wide_to_utf8(wargv[i], &len);
        if (!argv_u8[i]) { converted = 0; break; }
    }
    if (converted) {
        if (stdin_hook) *stdin_hook = door_argv_declares_stdin_hook(*argc, argv_u8);
        if (advisory) *advisory = door_argv_declares_advisory(*argc, argv_u8);
        int n = door_leading_flag_count(*argc, argv_u8);
        if (n > 0) {
            for (int i = 1; i + n < *argc; i++) wargv[i] = wargv[i + n];
            *argc -= n;
            wargv[*argc] = NULL;
        }
    }
    for (int i = 1; i < orig_argc; i++) free((void *)argv_u8[i]);
    free(argv_u8);
}

/* Wide-basename adapter over `door_basename_declares_stdin_read`
 * (door_core.c) -- mirrors `door_argv_declares_params_stdin_w` immediately
 * above, including that predicate's own reason for reusing the shared
 * char* table rather than hand-rolling a second wcscmp list: C2's table
 * is the one place the stdin-reading basenames are named, and the two
 * doors must not be able to disagree about it.
 *
 * FAIL DIRECTION IS THE OPPOSITE of the argv gate's. `basename` here is
 * always `door_entrypoint_basename()`'s result, which is never NULL, so a
 * conversion failure is the only "can't tell" case this function itself
 * sees -- and it returns 1 (cold), not 0 (warm): an entrypoint this door
 * cannot even render the name of cannot be proven safe to serve warm, and
 * one slow cold spawn beats a guaranteed crash. (The other "can't tell"
 * case -- `resolve_own_basename()` itself failing, `g_own_basename_ok ==
 * 0` -- is handled at the call site, not here: this function is never
 * told whether the name it was given is the real one or the pre-C0
 * default.) */
static int door_basename_declares_stdin_read_w(
    const wchar_t *basename, int argc, wchar_t **wargv
) {
    int len = 0;
    char *basename_u8 = wide_to_utf8(basename, &len);
    if (!basename_u8) return 1;
    int declared;
    if (argc >= 2 && wargv != NULL) {
        /* Every slot up to argc: the dash-flag scan walks the whole argv, so a
         * shorter array read with the real argc is out of bounds. A slot that
         * fails conversion stays NULL, which the predicate reads as cold. */
        char **argv_u8 = (char **)calloc((size_t)argc, sizeof(char *));
        if (!argv_u8) { free(basename_u8); return 1; }
        for (int i = 1; i < argc; i++) argv_u8[i] = wide_to_utf8(wargv[i], &len);
        if (!argv_u8[1]) declared = 1;
        else declared = door_invocation_declares_stdin_read(
            basename_u8, argc, (const char *const *)argv_u8);
        for (int i = 1; i < argc; i++) free(argv_u8[i]);
        free(argv_u8);
    } else {
        declared = door_invocation_declares_stdin_read(basename_u8, argc, NULL);
    }
    free(basename_u8);
    return declared;
}


/* 1 when `<basename> <argv[1]>` is a replay-safe invocation; 0 on any
 * conversion failure (fail closed). */
static int door_invocation_is_replay_safe_w(
    const wchar_t *basename, int argc, wchar_t **wargv
) {
    if (argc < 2 || wargv == NULL || wargv[1] == NULL) return 0;
    char *basename_u8 = wide_to_utf8(basename, NULL);
    char *sub_u8 = wide_to_utf8(wargv[1], NULL);
    int safe = 0;
    if (basename_u8 && sub_u8) {
        const char *argv_u8[2] = { "", sub_u8 };
        safe = door_invocation_is_replay_safe(basename_u8, 2, argv_u8);
    }
    free(basename_u8);
    free(sub_u8);
    return safe;
}


static int door_basename_is_install_class_w(const wchar_t *basename) {
    int len = 0;
    char *basename_u8 = wide_to_utf8(basename, &len);
    if (!basename_u8) return 1;
    int is_install_class = door_basename_is_install_class(basename_u8);
    free(basename_u8);
    return is_install_class;
}


static int write_all(HANDLE h, const char *data, size_t len);


static const char *g_hook_payload = NULL;
static size_t g_hook_payload_len = 0;
static char g_hook_op[128] = "";


#define DOOR_SUBMIT_ASK_OP "hooks.submit_engine_ask"

/* Hook-mode read bounds, defined ahead of their first use below. */
#define DOOR_HOOK_READ_DEADLINE_MS 500
/* The one hook op that does real work in-line (mints and emits runs); every
 * other hook read is a guard verdict held to the 500ms bar. */
#define DOOR_HOOK_SUBMIT_READ_DEADLINE_MS 8000
/* One clock for every leg of the submit door (drain, dial, delivery, read), started at call entry; the
 * answer must be on stdout inside it. Below the harness's 12s hook timeout, which kills a door silently. */
#define DOOR_HOOK_SUBMIT_TOTAL_MS 10000

static int door_hook_read_deadline_ms(void) {
    return door_hook_op_is_submit(g_hook_op) ? DOOR_HOOK_SUBMIT_READ_DEADLINE_MS
                                             : DOOR_HOOK_READ_DEADLINE_MS;
}

typedef char door_hook_bounds_match_core_h[
    (DOOR_HOOK_READ_DEADLINE_MS == DOOR_HOOK_PROBE_MS &&
     DOOR_HOOK_SUBMIT_READ_DEADLINE_MS == DOOR_HOOK_LIVE_READ_MS) ? 1 : -1];

/* Total ms the hook read actually allowed, set once the plan is known; 0 until then. */
static DWORD g_hook_read_total_ms = 0;

static ULONGLONG g_call_started_ticks = 0;
/* The warm-call leg in flight (connect, deliver, read; "-" before the pipe is touched) and when
 * it began; door_log_fail_open reports both so a freeze names its leg. */
static const char *g_leg = "-";
/* `door_submission_kind` of the payload in `g_hook_payload`. */
static int g_submission_kind = DOOR_SUBMISSION_NONE;
static int door_wd_emit_submission(int delivered);
static ULONGLONG g_leg_started_ticks = 0;
static void door_enter_leg(const char *leg) { g_leg = leg; g_leg_started_ticks = GetTickCount64(); }
static int door_read_deadline_ms_for_mode(void);

/* ---- Whole-call watchdog, twin of door_posix.c's. One thread bounds every leg before a cold child
 * exists (DOOR_CALL_DEADLINE_S); it is disarmed before CreateProcessW, so it never ends a door that
 * owns a child. Expiry names the leg and ExitProcess-es: undelivered says the op did not run,
 * delivered without a full reply keeps the -32004 indeterminate wording, a fully read reply blocked
 * on stdout says the op finished. A test build reads its deadlines from the environment. */
enum { DOOR_WD_OFF = 0, DOOR_WD_ARMED = 1, DOOR_WD_FIRED = 2 };
static volatile LONG g_wd_state = DOOR_WD_OFF;
static volatile LONG g_wd_delivered = 0;
static volatile LONG g_wd_reply_read = 0;
static volatile LONGLONG g_wd_deadline_ticks = 0;
static unsigned g_wd_budget_s = 0;
static HANDLE g_wd_wake = NULL;

static unsigned door_wd_seconds(const char *test_env, unsigned production) {
#ifdef DOOR_TEST_BUILD
    const char *v = getenv(test_env);
    if (v && v[0]) {
        long n = strtol(v, NULL, 10);
        if (n > 0 && n < 100000) return (unsigned)n;
    }
#else
    (void)test_env;
#endif
    return production;
}

static void door_wd_put(HANDLE h, const char *s) {
    DWORD written = 0;
    if (h != NULL && h != INVALID_HANDLE_VALUE) WriteFile(h, s, (DWORD)strlen(s), &written, NULL);
}

static void door_wd_expire(void) {
    const char *leg = g_leg ? g_leg : "-";
    HANDLE herr = GetStdHandle(STD_ERROR_HANDLE);
    HANDLE hout = GetStdHandle(STD_OUTPUT_HANDLE);
    char msg[1536];
    if (g_wd_reply_read) {
        snprintf(msg, sizeof msg,
                 "door: stopped in the %s leg after %us. The op finished; its reply was read but "
                 "not fully written to stdout.\n", leg, g_wd_budget_s);
        door_wd_put(herr, msg);
        ExitProcess(g_door_hook_mode ? 1 : DOOR_DEADLINE_EXIT_CODE);
    }
    if (g_door_hook_mode && !g_relay_mode) {
        char delete_reason[640];
        buf_t deny;
        if (g_hook_payload && door_protected_delete_verdict(g_hook_payload, g_hook_payload_len, delete_reason,
                                                            sizeof delete_reason) &&
            buf_init(&deny, 512) && build_hook_deny_envelope(&deny, delete_reason)) {
            write_all(hout, deny.data, deny.len);
            ExitProcess(0);
        }
    }
    if (door_wd_emit_submission((int)g_wd_delivered)) ExitProcess(0);
    if (g_wd_delivered) {
        if (g_relay_mode) ExitProcess(0);
        if (g_door_hook_mode) {
            snprintf(msg, sizeof msg,
                     "door: stopped in the %s leg after the request was delivered; the op may have "
                     "completed.\n", leg);
            door_wd_put(herr, msg);
            ExitProcess(1);
        }
        snprintf(msg, sizeof msg,
                 "{\"jsonrpc\":\"2.0\",\"id\":1,\"error\":{\"code\":-32004,\"message\":\""
                 DOOR_INDETERMINATE_PREFIX "door stopped in the %s leg after %us; the door stopped "
                 "waiting, the engine did not stop working)\"}}\n", leg, g_wd_budget_s);
        door_wd_put(hout, msg);
        ExitProcess(1);
    }
    snprintf(msg, sizeof msg, "door: stopped in the %s leg after %us. The op did not run.\n",
             leg, g_wd_budget_s);
    door_wd_put(herr, msg);
    ExitProcess(g_door_hook_mode ? 1 : DOOR_DEADLINE_EXIT_CODE);
}

static DWORD WINAPI door_wd_thread(LPVOID unused) {
    (void)unused;
    for (;;) {
        LONG state = g_wd_state;
        if (state == DOOR_WD_ARMED) {
            LONGLONG deadline = InterlockedCompareExchange64(&g_wd_deadline_ticks, 0, 0);
            LONGLONG now = (LONGLONG)GetTickCount64();
            if (now >= deadline) {
                if (InterlockedCompareExchange(&g_wd_state, DOOR_WD_FIRED, DOOR_WD_ARMED) ==
                    DOOR_WD_ARMED) {
                    door_wd_expire();
                }
                continue;
            }
            LONGLONG left = deadline - now;
            WaitForSingleObject(g_wd_wake, left > 0x7FFFFFFF ? 0x7FFFFFFF : (DWORD)left);
        } else if (state == DOOR_WD_FIRED) {
            Sleep(INFINITE);
        } else {
            WaitForSingleObject(g_wd_wake, INFINITE);
        }
    }
    return 0;
}

static void door_wd_arm(unsigned seconds) {
    g_wd_budget_s = seconds;
    InterlockedExchange64(&g_wd_deadline_ticks, (LONGLONG)GetTickCount64() + (LONGLONG)seconds * 1000);
    if (InterlockedCompareExchange(&g_wd_state, DOOR_WD_ARMED, DOOR_WD_OFF) == DOOR_WD_FIRED) {
        Sleep(INFINITE);
    }
    if (g_wd_wake == NULL) {
        g_wd_wake = CreateEventW(NULL, FALSE, FALSE, NULL);
        if (g_wd_wake != NULL) {
            HANDLE thread = CreateThread(NULL, 0, door_wd_thread, NULL, 0, NULL);
            if (thread != NULL) {
                CloseHandle(thread);
            } else {
                InterlockedExchange(&g_wd_state, DOOR_WD_OFF);
                CloseHandle(g_wd_wake);
                g_wd_wake = NULL;
            }
        }
    } else {
        SetEvent(g_wd_wake);
    }
}

static void door_wd_disarm(void) {
    if (InterlockedCompareExchange(&g_wd_state, DOOR_WD_OFF, DOOR_WD_ARMED) == DOOR_WD_FIRED) {
        Sleep(INFINITE);
    }
}

/* Appends one line per fail-open to <settings>\state\door-fail-open.log so a
 * stall names its cause. Twin of door_posix.c's; every failure is silent --
 * the log never changes the verdict. Engine pid/start time are unknown to
 * the door and logged as "-". */
static char g_fail_log_path[MAX_PATH * 4];
static char g_looked_in[MAX_PATH * 4];
static int g_fail_logged[DOOR_FAIL_COUNT];

/* Fills `note` for a failure envelope: the log path, where the engine was sought, and whether this
 * session already saw this cause (the log's last 16KB; unreadable reads as "not a repeat"). Call
 * after door_log_fail_open(detail). Twin of door_posix.c's. */
static void door_fail_note_fill(door_fail_note_t *note, const char *detail) {
    note->repeat = 0;
    note->where = g_looked_in[0] ? g_looked_in : NULL;
    note->log_path = g_fail_log_path[0] ? g_fail_log_path : NULL;
    if (!g_fail_log_path[0] || !g_hook_payload) return;
    char session[72];
    door_hook_session_token(g_hook_payload, g_hook_payload_len, session, sizeof session);
    if (!session[0]) return;
    wchar_t *wpath = utf8_to_wide(g_fail_log_path);
    if (!wpath) return;
    HANDLE h = CreateFileW(wpath, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL,
                           OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    free(wpath);
    if (h == INVALID_HANDLE_VALUE) return;
    LARGE_INTEGER size;
    char tail[16384];
    DWORD got = 0;
    if (GetFileSizeEx(h, &size)) {
        LARGE_INTEGER from;
        from.QuadPart = size.QuadPart > (LONGLONG)sizeof tail ? size.QuadPart - (LONGLONG)sizeof tail : 0;
        if (SetFilePointerEx(h, from, NULL, FILE_BEGIN)) ReadFile(h, tail, (DWORD)sizeof tail, &got, NULL);
    }
    CloseHandle(h);
    if (got == 0) return;
    int kind = door_hook_failure_kind(detail);
    note->repeat = door_hook_failure_repeats(tail, (size_t)got, session, kind, g_fail_logged[kind]);
}

static void door_note_looked_in(const wchar_t *engine_root_w) {
    if (!engine_root_w) return;
    char *u8 = wide_to_utf8(engine_root_w, NULL);
    if (!u8) return;
    snprintf(g_looked_in, sizeof g_looked_in, "%s", u8);
    free(u8);
}

/* Set by a caller that is about to DENY an irreversible-shaped payload: the fail-open line is
 * still classed irreversible, but the "allowed UNCHECKED" stderr warning would be false. */
static int g_fail_open_denied;

static void door_log_fail_open(const char *cause) {
    wchar_t path[MAX_PATH * 2 + 40];
    if (!settings_home_w(path, MAX_PATH * 2)) return;
    size_t home_len = wcslen(path);
    if (home_len + 32 >= MAX_PATH * 2 + 40) return;
    wcscpy(path + home_len, L"\\state");
    (void)CreateDirectoryW(path, NULL);
    wcscpy(path + home_len, L"\\state\\door-fail-open.log");
    {
        char *u8 = wide_to_utf8(path, NULL);
        if (u8) {
            snprintf(g_fail_log_path, sizeof g_fail_log_path, "%s", u8);
            free(u8);
        }
    }
    HANDLE h = CreateFileW(path, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL,
                           OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return;
    /* First line of <settings>\state\warm-stall-dir.txt (written by the engine); "unknown" if absent or empty. */
    char stall_dir[384] = "unknown";
    wcscpy(path + home_len, L"\\state\\warm-stall-dir.txt");
    HANDLE ph = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL,
                            OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (ph != INVALID_HANDLE_VALUE) {
        char raw[sizeof stall_dir];
        DWORD got = 0;
        if (ReadFile(ph, raw, (DWORD)sizeof raw - 1, &got, NULL) && got > 0) {
            size_t len = 0;
            while (len < got && raw[len] != '\n' && raw[len] != '\r') len++;
            if (len > 0) { memcpy(stall_dir, raw, len); stall_dir[len] = '\0'; }
        }
        CloseHandle(ph);
    }
    SYSTEMTIME st;
    GetSystemTime(&st);
    unsigned long long elapsed = g_call_started_ticks ? (unsigned long long)(GetTickCount64() - g_call_started_ticks) : 0;
    unsigned long long leg_ms = g_leg_started_ticks ? (unsigned long long)(GetTickCount64() - g_leg_started_ticks) : 0;
    char session[72];
    if (g_hook_payload) door_hook_session_token(g_hook_payload, g_hook_payload_len, session, sizeof session);
    else door_hook_session_token(g_relay_payload, g_relay_payload_len, session, sizeof session);
    char op_fields[192];
    char *entrypoint = g_hook_op[0] || !g_own_basename_ok ? NULL : wide_to_utf8(door_entrypoint_basename(), NULL);
    door_log_op_fields(op_fields, sizeof op_fields, g_hook_op[0] ? g_hook_op : entrypoint, g_door_hook_mode,
                       g_relay_mode,
                       GetEnvironmentVariableA(DOOR_TEST_ENV_CURRENT, NULL, 0) > 1 ||
                           GetEnvironmentVariableA(DOOR_TEST_ENV_SUITE, NULL, 0) > 1);
    free(entrypoint);
    int kind = door_hook_failure_kind(cause);
    g_fail_logged[kind]++;
    /* class= is irreversible when the payload is an irreversible-shaped Bash/PowerShell call. */
    char irr_command[240];
    irr_command[0] = '\0';
    int irreversible = g_hook_payload &&
                       door_payload_irreversible_command(g_hook_payload, g_hook_payload_len,
                                                         irr_command, sizeof irr_command);
    /* detail= carries the whole cause when cause= clips it at 160. */
    char whole[DOOR_SERVER_ERROR_DETAIL_CAP * 2 + 16];
    char detail_field[sizeof whole + 16] = "";
    door_log_oneline(whole, sizeof whole, cause ? cause : "-");
    if (strlen(whole) > 160) snprintf(detail_field, sizeof detail_field, "detail=%s ", whole);
    char line[sizeof detail_field + 1200];
    int n = snprintf(line, sizeof line,
                     "ts=%04u-%02u-%02uT%02u:%02u:%02uZ session=%s kind=%s deadline_ms=%d elapsed_ms=%llu %s door_pid=%lu class=%s leg=%s leg_ms=%llu %scause=%.160s stall_dir=%.380s\n",
                     (unsigned)st.wYear, (unsigned)st.wMonth, (unsigned)st.wDay,
                     (unsigned)st.wHour, (unsigned)st.wMinute, (unsigned)st.wSecond,
                     session[0] ? session : "-", door_hook_failure_kind_name(kind),
                     door_read_deadline_ms_for_mode(),
                     elapsed, op_fields, (unsigned long)GetCurrentProcessId(),
                     irreversible ? "irreversible" : "recoverable", g_leg, leg_ms,
                     detail_field, whole, stall_dir);
    if (n > 0) {
        if ((size_t)n >= sizeof line) { n = (int)sizeof line - 1; line[n - 1] = '\n'; }
        DWORD wrote = 0;
        WriteFile(h, line, (DWORD)n, &wrote, NULL);
    }
    CloseHandle(h);
    if (irreversible && !g_fail_open_denied) {
        char warning[640];
        door_irreversible_unchecked_reason(warning, sizeof warning, whole,
                                           irr_command[0] ? irr_command : NULL);
        fprintf(stderr, "%s\n", warning);
    }
}

static char g_clone_hash[17];
static int door_svc_dir_w(wchar_t *out, size_t cap, const char *clone_hash);
static int door_ensure_dir_recursive_w(wchar_t *path);

/* Appends one `hook_timeout` row to <svc dir>\degrade.jsonl per cold-leg kill, in the shape of
 * telemetry.py :: record_degrade; read back by telemetry.py :: door_cold_leg_kill_rows.
 * Twin of door_posix.c's; every failure is silent -- the row never changes the verdict or a spawn. */
static void door_log_cold_leg_kill(int irreversible_shaped) {
    if (!g_clone_hash[0]) return;
    wchar_t path[MAX_PATH * 2 + 40];
    if (!door_svc_dir_w(path, MAX_PATH * 2, g_clone_hash)) return;
    if (!door_ensure_dir_recursive_w(path)) return;
    size_t dir_len = wcslen(path);
    if (dir_len + 16 >= MAX_PATH * 2 + 40) return;
    wcscpy(path + dir_len, L"\\degrade.jsonl");
    HANDLE h = CreateFileW(path, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL,
                           OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return;
    SYSTEMTIME st;
    GetSystemTime(&st);
    char line[192];
    int n = snprintf(line, sizeof line,
                     "{\"ts\": \"%04u-%02u-%02uT%02u:%02u:%02uZ\", \"kind\": \"hook_timeout\", "
                     "\"cause\": \"door.cold_leg_kill: irreversible_shaped=%s\"}\n",
                     (unsigned)st.wYear, (unsigned)st.wMonth, (unsigned)st.wDay,
                     (unsigned)st.wHour, (unsigned)st.wMinute, (unsigned)st.wSecond,
                     irreversible_shaped ? "true" : "false");
    if (n > 0 && (size_t)n < sizeof line) {
        DWORD wrote = 0;
        WriteFile(h, line, (DWORD)n, &wrote, NULL);
    }
    CloseHandle(h);
}

/* Windows twin of `door_core.c :: door_spool_hook_payload` (whose _WIN32 leg is a stub): same
 * record bytes, id and path, layout pinned by docs/reference/ask-spool.md. Owner-only access is
 * the per-user default ACL under the repo, not a mode bit. 1 created, 2 already spooled, 0 failed;
 * no partial entry is left. Keep the record builder in step with the POSIX one by hand: no test
 * builds this file on Windows. */
static int spool_payload_w(const char *root, const char *reason, char out_id[17]) {
    out_id[0] = '\0';
    const char *payload = g_hook_payload;
    size_t len = g_hook_payload_len;
    buf_t session, tool, idin, body;
    int result = 0;
    int b_session = buf_init(&session, 64), b_tool = buf_init(&tool, 64);
    int b_idin = buf_init(&idin, 256), b_body = buf_init(&body, len + 512);
    wchar_t *wpath = NULL;
    if (!(b_session && b_tool && b_idin && b_body)) goto done;
    if (!door_json_top_string(payload, len, "session_id", &session)) session.len = 0;
    if (!door_json_top_string(payload, len, "tool_use_id", &tool)) tool.len = 0;
    size_t sess_n = session.len ? session.len - 1 : 0;
    size_t tool_n = tool.len ? tool.len - 1 : 0;
    if (!buf_append(&idin, session.data, sess_n)) goto done;
    if (tool_n ? !buf_append(&idin, tool.data, tool_n) : !buf_append(&idin, payload, len)) goto done;
    sha1_hex16((const unsigned char *)idin.data, idin.len, out_id);

    char header_tail[48];
    snprintf(header_tail, sizeof header_tail, ",\"spooled_at\":%lld,\"session_id\":\"", (long long)time(NULL));
    int ok = buf_append_cstr(&body, "{\"spool_id\":\"") && buf_append_cstr(&body, out_id) &&
        buf_append_cstr(&body, "\",\"op\":\"" DOOR_SUBMIT_ASK_OP "\",\"reason\":\"") &&
        buf_append_json_escaped(&body, reason, strlen(reason)) &&
        buf_append_cstr(&body, "\"") && buf_append_cstr(&body, header_tail) &&
        buf_append_json_escaped(&body, session.data, sess_n) &&
        buf_append_cstr(&body, "\",\"repo_root\":\"") && buf_append_json_escaped(&body, root, strlen(root)) &&
        buf_append_cstr(&body, "\"}\n") && buf_append(&body, payload, len);
    if (!ok) goto done;

    char dir[4096 + 64], path[4096 + 96];
    if (strlen(root) > 4096) goto done;
    snprintf(dir, sizeof dir, "%s/.coordinator-local", root);
    wchar_t *wdir = utf8_to_wide(dir);
    if (!wdir) goto done;
    int made = CreateDirectoryW(wdir, NULL) || GetLastError() == ERROR_ALREADY_EXISTS;
    free(wdir);
    if (!made) goto done;
    snprintf(dir, sizeof dir, "%s/.coordinator-local/ask-spool", root);
    wdir = utf8_to_wide(dir);
    if (!wdir) goto done;
    made = CreateDirectoryW(wdir, NULL) || GetLastError() == ERROR_ALREADY_EXISTS;
    free(wdir);
    if (!made) goto done;
    snprintf(path, sizeof path, "%s/%s.json", dir, out_id);
    wpath = utf8_to_wide(path);
    if (!wpath) goto done;
    int fd = _wopen(wpath, _O_WRONLY | _O_CREAT | _O_EXCL | _O_BINARY, _S_IREAD | _S_IWRITE);
    if (fd < 0) {
        result = (errno == EEXIST) ? 2 : 0;
        goto done;
    }
    size_t off = 0;
    while (off < body.len) {
        int w = _write(fd, body.data + off, (unsigned)(body.len - off));
        if (w <= 0) break;
        off += (size_t)w;
    }
    int closed = _close(fd) == 0;
    if (off == body.len && closed) {
        result = 1;
    } else {
        _wunlink(wpath);
    }
done:
    free(wpath);
    if (b_session) free(session.data);
    if (b_tool) free(tool.data);
    if (b_idin) free(idin.data);
    if (b_body) free(body.data);
    return result;
}

/* An engine-ask submission the engine could not take is kept on disk, no engine call.
 * 1 = spooled (id in `id`), 0 = not an ask or the write failed. */
static int hook_op_is_submit_ask(void) {
    return strcmp(g_hook_op, DOOR_SUBMIT_ASK_OP) == 0 || g_submission_kind == DOOR_SUBMISSION_ASK;
}

static int hook_op_is_submit_bug_blitz(void) {
    return strcmp(g_hook_op, DOOR_HOOK_OP_SUBMIT_BUG_BLITZ) == 0 ||
           g_submission_kind == DOOR_SUBMISSION_BUG_BLITZ;
}

static int spool_submit_ask(const char *reason, char id[17]) {
    if (!g_hook_payload || !hook_op_is_submit_ask()) return 0;
    buf_t root;
    if (!buf_init(&root, 256)) return 0;
    int got = door_hook_spool_root(g_hook_payload, g_hook_payload_len, &root);
    int r = got ? spool_payload_w(root.data, reason, id) : 0;
    free(root.data);
    if (r == 0) fwprintf(stderr, L"door: could not spool the ask\n");
    return r != 0;
}

/* Set on a path where an unanswered ask is never denied: `--advisory` before delivery, or an exit
 * code with no output. The watchdog never denies at all. */
static int g_submit_deny_off = 0;

/* An unanswered ask is denied only when the call named the submit op itself. A payload recognised
 * on any other route is told the same text. */
static int submit_ask_may_deny(void) {
    return !g_submit_deny_off && strcmp(g_hook_op, DOOR_SUBMIT_ASK_OP) == 0;
}

/* A submit-ask the engine did not take and the spool did not keep is answered with a PreToolUse
 * deny naming NOT SPOOLED, so the engine-ask stub never runs and a retry is known safe (authority:
 * the registered `submit-engine-ask` guard class in coordinator_core/deny_registry.py): static
 * bytes, no heap, so no allocation failure can leave stdout empty. */
#define DOOR_SUBMIT_UNSPOOLED_ADVISORY \
    "{\"systemMessage\":\"coordinator: NOT SPOOLED: the engine gave no answer and the ask could not be spooled; " \
    "nothing was minted - list recent runs under state/warp, then re-submit if none.\",\"suppressOutput\":false," \
    "\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"deny\"," \
    "\"permissionDecisionReason\":\"coordinator: NOT SPOOLED: the engine gave no answer and the ask could " \
    "not be spooled; nothing was minted - list recent runs under state/warp, then re-submit if none.\"}}\n"

/* The NOT SPOOLED text without a deny. */
#define DOOR_SUBMIT_UNSPOOLED_TOLD \
    "{\"systemMessage\":\"coordinator: NOT SPOOLED: the engine gave no answer and the ask could not be spooled; " \
    "nothing was minted - list recent runs under state/warp, then re-submit if none.\",\"suppressOutput\":false," \
    "\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"," \
    "\"additionalContext\":\"coordinator: NOT SPOOLED: the engine gave no answer and the ask could " \
    "not be spooled; nothing was minted - list recent runs under state/warp, then re-submit if none.\"}}\n"

static void emit_submit_unspooled_advisory(void) {
    if (submit_ask_may_deny()) {
        write_all(GetStdHandle(STD_OUTPUT_HANDLE), DOOR_SUBMIT_UNSPOOLED_ADVISORY,
                  sizeof DOOR_SUBMIT_UNSPOOLED_ADVISORY - 1);
    } else {
        write_all(GetStdHandle(STD_OUTPUT_HANDLE), DOOR_SUBMIT_UNSPOOLED_TOLD,
                  sizeof DOOR_SUBMIT_UNSPOOLED_TOLD - 1);
    }
}

/* A bug-blitz submit the engine gave no answer for: the op may have minted rows, so the remedy is
 * an identical re-submit. Static bytes, recoverable (never a deny). */
#define DOOR_SUBMIT_BUG_BLITZ_ADVISORY \
    "{\"systemMessage\":\"coordinator: the engine gave no answer in time for the bug-blitz submit; " \
    "rows may be minted under state/scratch/bug-blitz - re-submit the identical call from the same session, it reuses an unfired mint, else it mints afresh.\"," \
    "\"suppressOutput\":false,\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"," \
    "\"additionalContext\":\"coordinator: the engine gave no answer in time for the bug-blitz submit; " \
    "rows may be minted under state/scratch/bug-blitz - re-submit the identical call from the same session, it reuses an unfired mint, else it mints afresh.\"}}\n"

static void emit_submit_bug_blitz_advisory(void) {
    write_all(GetStdHandle(STD_OUTPUT_HANDLE), DOOR_SUBMIT_BUG_BLITZ_ADVISORY,
              sizeof DOOR_SUBMIT_BUG_BLITZ_ADVISORY - 1);
}

/* An ask delivered to an engine that never answered: the run may already be minted. */
#define DOOR_SUBMIT_CUT_OFF_ADVISORY \
    "{\"systemMessage\":\"coordinator: the engine gave no answer for the engine-ask submit; list recent runs " \
    "under state/warp before re-submitting.\",\"suppressOutput\":false," \
    "\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"," \
    "\"additionalContext\":\"coordinator: the engine gave no answer for the engine-ask submit; " \
    "the run may be minted - list recent runs under state/warp before re-submitting.\"}}\n"

/* A spooled ask whose spooled envelope could not be built: stack-only deny naming the spool id. */
#define DOOR_SUBMIT_SPOOLED_ADVISORY \
    "{\"systemMessage\":\"coordinator: SPOOLED as %s: do not resubmit.\"," \
    "\"suppressOutput\":false,\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"," \
    "\"permissionDecision\":\"deny\",\"permissionDecisionReason\":\"coordinator: SPOOLED as %s: " \
    "do not resubmit.\"}}\n"

/* The SPOOLED text without a deny. */
#define DOOR_SUBMIT_SPOOLED_TOLD \
    "{\"systemMessage\":\"coordinator: SPOOLED as %s: do not resubmit.\"," \
    "\"suppressOutput\":false,\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"," \
    "\"additionalContext\":\"coordinator: SPOOLED as %s: do not resubmit.\"}}\n"

static void emit_submit_spooled_advisory(const char *id) {
    char line[384];
    int n = submit_ask_may_deny()
        ? snprintf(line, sizeof line, DOOR_SUBMIT_SPOOLED_ADVISORY, id, id)
        : snprintf(line, sizeof line, DOOR_SUBMIT_SPOOLED_TOLD, id, id);
    if (n <= 0 || (size_t)n >= sizeof line) return;
    write_all(GetStdHandle(STD_OUTPUT_HANDLE), line, (size_t)n);
}

/* Cuts the deny members `build_hook_spooled_envelope` writes last inside hookSpecificOutput. */
static void drop_submit_deny(buf_t *out) {
    static const char cut[] = ",\"permissionDecision\":";
    size_t n = sizeof cut - 1;
    for (size_t i = 0; i + n <= out->len; i++) {
        if (memcmp(out->data + i, cut, n) != 0) continue;
        out->len = i;
        buf_append_cstr(out, "}}\n");
        return;
    }
}

/* Longest the watchdog waits for its spool write before answering without it. */
#define DOOR_WD_SPOOL_WAIT_MS 1000

static char g_wd_spool_id[17];
static volatile LONG g_wd_spooled = 0;

static DWORD WINAPI door_wd_spool_thread(LPVOID unused) {
    (void)unused;
    if (spool_submit_ask("coordinator-door: stopped before the ask was delivered", g_wd_spool_id)) {
        InterlockedExchange(&g_wd_spooled, 1);
    }
    return 0;
}

/* The watchdog's answer for a submission, never a deny; 0 when the call is not one. An ask that was
 * not delivered is spooled first, on a thread it stops waiting for. */
static int door_wd_emit_submission(int delivered) {
    if (!g_door_hook_mode) return 0;
    if (hook_op_is_submit_bug_blitz()) {
        emit_submit_bug_blitz_advisory();
        return 1;
    }
    if (!hook_op_is_submit_ask()) return 0;
    g_submit_deny_off = 1;
    if (delivered) {
        write_all(GetStdHandle(STD_OUTPUT_HANDLE), DOOR_SUBMIT_CUT_OFF_ADVISORY,
                  sizeof DOOR_SUBMIT_CUT_OFF_ADVISORY - 1);
        return 1;
    }
    HANDLE spool = CreateThread(NULL, 0, door_wd_spool_thread, NULL, 0, NULL);
    if (spool) WaitForSingleObject(spool, DOOR_WD_SPOOL_WAIT_MS);
    if (g_wd_spooled) emit_submit_spooled_advisory(g_wd_spool_id);
    else emit_submit_unspooled_advisory();
    return 1;
}

static int emit_hook_pass_loudly(const char *reason) {
    door_log_fail_open(reason);
    buf_t event, out;
    const char *event_name = NULL;
    char spool_id[17] = "";
    int have_event = buf_init(&event, 32);
    if (have_event && g_hook_payload &&
        door_hook_event_name(g_hook_payload, g_hook_payload_len, &event)) {
        event_name = event.data;
    }
    int spooled = spool_submit_ask(reason, spool_id);
    if (!spooled && hook_op_is_submit_ask()) {
        if (have_event) free(event.data);
        emit_submit_unspooled_advisory();
        return 0;
    }
    if (!spooled && hook_op_is_submit_bug_blitz()) {
        if (have_event) free(event.data);
        emit_submit_bug_blitz_advisory();
        return 0;
    }
    door_fail_note_t note;
    door_fail_note_fill(&note, reason);
    int built = buf_init(&out, 1024) &&
        (spooled ? build_hook_spooled_envelope(&out, spool_id, event_name)
                 : build_hook_pass_loudly_envelope(&out, reason, event_name, &note));
    if (built && spooled && !submit_ask_may_deny()) drop_submit_deny(&out);
    if (have_event) free(event.data);
    if (!built) {
        if (spooled) emit_submit_spooled_advisory(spool_id);
        else fwprintf(stderr, L"door: guard did not run: %hs\n", reason);
        free(out.data);
        return 0;
    }
    write_all(GetStdHandle(STD_OUTPUT_HANDLE), out.data, out.len);
    free(out.data);
    return 0;
}

static int emit_hook_deny(const char *reason);

/* An irreversible-shaped payload no verdict covered: denied, naming detail and command.
 * Callers log the engine-friction row. */
static int emit_hook_irreversible_unchecked(const char *detail) {
    char command[240], reason[640];
    door_payload_irreversible_command(g_hook_payload, g_hook_payload_len, command, sizeof command);
    snprintf(reason, sizeof reason,
             "coordinator-door: irreversible-shaped command DENIED, no engine verdict (%s): %s; retry once the engine answers",
             (detail && *detail) ? detail : "no detail",
             command[0] ? command : "(command not captured)");
    return emit_hook_deny(reason);
}


/* HOOK-MODE REPO-ROOT PRE-CHECK, entrypoint `hooks.preuse_bash_dispatch` only.
 * `door_core.c :: door_repo_root_search_precheck_payload` answers the
 * repo-root recursive-search rewrite from the payload alone, so a starved or
 * absent engine cannot drop it. The result is held in `g_precheck_env` and
 * emitted only when the engine's own answer does not arrive: a busy or absent
 * pipe (`hook_fall_through`) or a post-delivery failure / deadline
 * (`emit_post_delivery_failure`). A warm answer in time always wins.
 * Declared here, not in door_core.h. */
int door_repo_root_search_precheck_payload(const char *payload, size_t plen, buf_t *out);

#define DOOR_PRECHECK_ENTRYPOINT_W L"hooks.preuse_bash_dispatch"
static int g_precheck_armed = 0;
static buf_t g_precheck_env;

static void hook_precheck_prepare(void) {
    g_precheck_env.len = 0;
    if (!g_hook_payload || !buf_init(&g_precheck_env, 1024)) return;
    if (door_repo_root_search_precheck_payload(g_hook_payload, g_hook_payload_len, &g_precheck_env) != 1) {
        g_precheck_env.len = 0;
    }
}

static int emit_precheck_if_matched(void) {
    if (!g_precheck_armed || g_precheck_env.len == 0) return 0;
    write_all(GetStdHandle(STD_OUTPUT_HANDLE), g_precheck_env.data, g_precheck_env.len);
    return 1;
}

static int emit_hook_deny(const char *reason) {
#if DOOR_PRIVATE_REQUIRED
    (void)reason;
    return private_not_delivered("required hook input rejected before delivery");
#endif
    buf_t out;
    if (!buf_init(&out, 512) || !build_hook_deny_envelope(&out, reason)) {
        fwprintf(stderr, L"door: hook-mode deny (could not build the envelope)\n");
        free(out.data);
        return g_door_advisory ? 0 : 2;
    }
    HANDLE hout = GetStdHandle(STD_OUTPUT_HANDLE);
    write_all(hout, out.data, out.len);
    free(out.data);
    return 0;
}

/* Ends a non-hook failure text with the log pointer; call after door_log_fail_open(detail). */
static void door_print_log_pointer(void) {
    if (g_fail_log_path[0]) fputws(L"Detail: <settings-home>/state/door-fail-open.log\n", stderr);
}

/* =========================================================================
 * Fallback -- the one path that must never fail to at least try. Spawns
 * the original Python entrypoint with the original argv, unchanged, and
 * propagates its exit code. A fallback IS normal operation and the exit
 * code stays the dispatched CLI's own -- but every ordinary degrade to
 * cold now prints ONE line to stderr before spawning (see the "PM ruling:
 * a degrade must not go unnoticed" comment just above the spawn below for
 * why, and why stdout/telemetry were both rejected as the venue). This
 * function's other two stderr messages predate that ruling and cover the
 * two genuinely fatal cases -- no published engine resolvable, no Python
 * interpreter reachable at all -- where the warn below never gets a
 * chance to print because the function has already returned.
 *
 * Spawns `{python_exe_w()} {engine_root}\coordinator\bin\coordinator-invoke.py
 * <argv>` -- a SCRIPT PATH, deliberately never a bare `-m
 * coordinator_core.invoke` module invocation (a bare `-m` resolves through
 * this box's ambient editable-install pin, silently executing the LIVE
 * working tree instead of a published engine -- DR-315 §2 violated
 * through a side door). `engine_root_w` is the caller's already-resolved
 * root (from `resolve_engine_root()`); with none, the function refuses. */
/* Resolves the cold entrypoint (`<engine>\\coordinator\\bin\\<own basename>.py`,
 * or the extensionless sibling) into `script_path_w` (`MAX_PATH * 2` wide
 * chars) and returns the full interpreter command line, heap-allocated, or
 * NULL after printing the one diagnostic that names why. Shared by both
 * fall-through legs so a hook-mode fall-through can never resolve a
 * different CLI than an ordinary one. */
static wchar_t *build_fallback_cmdline(int argc, wchar_t **wargv, const wchar_t *engine_root_w,
                                       wchar_t *script_path_w) {
    /* Pre-resolution cold legs (escape hatch, install-class, no argv) arrive
     * with no root: climb the ladder here so they reach this machine's
     * pointer. Freed by process exit. */
    if (engine_root_w == NULL) {
        wchar_t *ladder_w = NULL;
        char *ladder_u8 = NULL;
        size_t ladder_u8_len = 0;
        if (resolve_engine_root(&ladder_w, &ladder_u8, &ladder_u8_len)) {
            free(ladder_u8);
            engine_root_w = ladder_w;
        }
    }
    /* `engine_root_w`, when supplied, was already validated by
     * `resolve_engine_root()`. No resolved root refuses outright -- no
     * process is started at all -- never "run whatever Python can
     * import" (a bare `-m` resolves through the ambient editable-install
     * pin and would execute the live working tree). */
    if (engine_root_w == NULL) {
        const wchar_t *notes[3];
        for (int i = 0; i < 3; i++) {
            notes[i] = g_rung_note[i][0] ? g_rung_note[i] : L"not consulted";
        }
        if (g_door_hook_mode) {
            fwprintf(stderr,
                L"door: no stamped engine root: %s; %s; %s. Write the "
                L"door.engine-root.txt sidecar beside this executable "
                L"(coordinator_core/install/door_install.py) or set "
                L"COORDINATOR_DOOR_ENGINE_ROOT.\n",
                notes[0], notes[1], notes[2]);
            return NULL;
        }
        wchar_t detail_w[3 * (MAX_PATH * 2 + 96) + 64];
        swprintf(detail_w, sizeof detail_w / sizeof detail_w[0],
                 L"no stamped engine root: %s; %s; %s", notes[0], notes[1], notes[2]);
        char *detail_u8 = wide_to_utf8(detail_w, NULL);
        door_log_fail_open(detail_u8 ? detail_u8 : "no stamped engine root");
        free(detail_u8);
        fwprintf(stderr,
            L"door: %s did not run because the coordinator engine was not found "
            L"(looked at: COORDINATOR_DOOR_ENGINE_ROOT, the engine-root sidecar beside "
            L"this executable and the settings-home pointer file).\n"
            L"The work did not run.\n"
            L"Run `python3 <engine repo>\\scripts\\setup.py` (cloud: "
            L"`python3 <engine repo>\\scripts\\cloud_setup.py`), or set "
            L"COORDINATOR_DOOR_ENGINE_ROOT to the engine folder.\n",
            door_entrypoint_basename());
        door_print_log_pointer();
        return NULL;
    }
    const wchar_t *root = engine_root_w;

    /* THE NAME-AWARE COLD LEG (C0). Resolves against THIS image's own
     * basename (`door_entrypoint_basename()`, the SAME single resolution the
     * warm request's `entrypoint` field reads -- see that function's own
     * comment), never the hardcoded `coordinator-invoke.py` literal this
     * file used before. For a door installed under the default name this is
     * byte-identical to the pre-C0 path (BACKWARD COMPATIBILITY IS AN AC).
     * For any other name, FAIL CLOSED: refuse outright, no process spawned
     * at all, rather than ever substituting `coordinator-invoke.py`'s
     * grammar for a name it was never built to parse -- that substitution
     * is the exact mis-dispatch this leg exists to kill (module docstring's
     * "THE COLD LEG IS PART OF THIS CHUNK" note). */
    const wchar_t *entrypoint_basename = door_entrypoint_basename();

    /* TWO-CANDIDATE RESOLUTION, `.py` FIRST -- parity with the Python-side
     * `_resolve_entrypoint_script` (coordinator_core/ops/invoke_from_argv.py).
     * The extensionless candidate exists for names whose only shipped image
     * is `coordinator/bin/<name>` with no `.py` sibling (the twelve); a name
     * carrying both keeps dispatching to the `.py`, matching every existing
     * caller's assumption. `GetFileAttributesExW` alone would treat a
     * directory as present, so a directory attribute (`FILE_ATTRIBUTE_
     * DIRECTORY`) is rejected at each candidate exactly like the Python
     * side's `is_file()` check. */
    if (swprintf(script_path_w, MAX_PATH * 2,
                 L"%s\\coordinator\\bin\\%s.py", root, entrypoint_basename) < 0) {
        return NULL;
    }

    wchar_t extensionless_path_w[MAX_PATH * 2];
    if (swprintf(extensionless_path_w, MAX_PATH * 2,
                 L"%s\\coordinator\\bin\\%s", root, entrypoint_basename) < 0) {
        return NULL;
    }

    WIN32_FILE_ATTRIBUTE_DATA script_attrs;
    int py_ok = GetFileAttributesExW(script_path_w, GetFileExInfoStandard, &script_attrs) &&
                !(script_attrs.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY);

    if (!py_ok) {
        WIN32_FILE_ATTRIBUTE_DATA ext_attrs;
        int ext_ok = GetFileAttributesExW(extensionless_path_w, GetFileExInfoStandard, &ext_attrs) &&
                     !(ext_attrs.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY);
        if (ext_ok) {
            memcpy(script_path_w, extensionless_path_w, sizeof(extensionless_path_w));
        } else {
            if (g_door_hook_mode) {
                fwprintf(stderr,
                    L"door: this image is named %s, and no matching coordinator/bin "
                    L"CLI exists at %s or %s -- refusing to fall through to a "
                    L"different CLI's argument grammar rather than mis-dispatching "
                    L"silently. Remediation: install a coordinator/bin/%s.py (or "
                    L"extensionless coordinator/bin/%s) for this name, or reinstall "
                    L"the door under a name that already has one.\n",
                    entrypoint_basename, script_path_w, extensionless_path_w,
                    entrypoint_basename, entrypoint_basename);
                return NULL;
            }
            wchar_t detail_w[MAX_PATH * 4 + 256];
            swprintf(detail_w, sizeof detail_w / sizeof detail_w[0],
                     L"no matching coordinator/bin CLI for image %s at %s or %s",
                     entrypoint_basename, script_path_w, extensionless_path_w);
            char *detail_u8 = wide_to_utf8(detail_w, NULL);
            door_log_fail_open(detail_u8 ? detail_u8 : "no matching coordinator/bin CLI");
            free(detail_u8);
            fwprintf(stderr,
                L"door: %s did not run because the engine has no CLI of that name.\n"
                L"The work did not run.\n"
                L"Install coordinator/bin/%s.py for this name, or reinstall the door "
                L"under a name that already has one.\n",
                entrypoint_basename, entrypoint_basename);
            door_print_log_pointer();
            return NULL;
        }
    }

    buf_t cmdline;
    if (!buf_init(&cmdline, 4096)) return NULL;

    if (!quote_arg_w(&cmdline, python_exe_w())) return NULL;
    if (!buf_append(&cmdline, " ", 1)) return NULL;
    const wchar_t *python_arg_w = python_launcher_arg_w();
    if (python_arg_w != NULL) {
        if (!quote_arg_w(&cmdline, python_arg_w)) return NULL;
        if (!buf_append(&cmdline, " ", 1)) return NULL;
    }

    if (!quote_arg_w(&cmdline, script_path_w)) return NULL;

    for (int i = 1; i < argc; i++) {
        if (!buf_append(&cmdline, " ", 1)) return NULL;
        if (!quote_arg_w(&cmdline, wargv[i])) return NULL;
    }

    char *cmdline_nul = (char *)malloc(cmdline.len + 1);
    if (!cmdline_nul) return NULL;
    memcpy(cmdline_nul, cmdline.data, cmdline.len);
    cmdline_nul[cmdline.len] = '\0';
    wchar_t *cmdline_w = utf8_to_wide(cmdline_nul);
    free(cmdline_nul);
    if (!cmdline_w) return NULL;

    /* PM ruling: a degrade to cold must not go unnoticed. The door relays
     * the dispatched CLI's stdout, stderr, and exit code as its own --
     * stdout is off the table outright (it would corrupt a programmatic
     * consumer parsing the relayed CLI's own stdout as data), and the exit
     * code is off the table by explicit AC (cold succeeds; a warn is not a
     * failure). That leaves stderr as the only venue that does not require
     * inventing a new channel. Telemetry (`op_latency`) was considered and
     * rejected, not merely weaker: `door_route_signal.py`'s own docstring
     * records that `op_latency._write_entry` resolves its sink under
     * `git_common_dir(repo_root)` derived from `_origin_worktree`/
     * `_caller_cwd`, and the door protocol carries neither, so a
     * door-routed degrade recorded there lands wherever the EXECUTING
     * process's cwd happens to resolve the sink to -- not somewhere the
     * operator watching stderr can find. It could only discharge this
     * requirement once the door carries caller context, which is not in
     * this plan. Surveyed callers most likely to see new stderr bytes on
     * this common path: `door_route_signal.read_door_route` (captures
     * stderr via `subprocess.run` but never asserts it empty --
     * unaffected), `coordinator_core/install/tests/test_install_surface_
     * live.py` (does not invoke the door at all -- unaffected), and every
     * door-invoking test in `coordinator_core/warm/tests/` (none assert
     * stderr is empty or fold it into stdout -- unaffected). This is not a
     * rate limiter or a once-per-session suppression: every degrade prints,
     * on purpose. */
    return cmdline_w;
}

static int write_all(HANDLE h, const char *data, size_t len);


/* HOOK MODE'S FALL-THROUGH: run the guard cold, never skip it. The Windows
 * half of `door_posix.c :: hook_fall_through` -- see that function for the
 * full rationale. Every `fall_through` call site is pre-delivery or provably
 * undispatched, so the guard runs cold with the payload on its stdin and its
 * verdict is relayed; stdout is captured, and a nonzero exit or an empty
 * stdout still denies, because a hook that did not answer must never read as
 * one that allowed. */
static int emit_hook_post_delivery(const char *full_detail);

/* `budget_ms` bounds the cold child's run. `post_detail` is NULL on the
 * pre-delivery path; non-NULL marks the post-delivery re-verdict of a delivered
 * call: the child then runs in the guard chain's verdict-only mode
 * (COORDINATOR_GUARD_VERDICT_ONLY=1, so a re-run appends no bookkeeping) and
 * every no-verdict exit reports the post-delivery cause instead. */
static void door_restart_engine_async(const wchar_t *engine_root_w);

static int hook_fall_through(int argc, wchar_t **wargv, const wchar_t *engine_root_w,
                             DWORD budget_ms, const char *post_detail) {
    if (!post_detail && g_hook_payload) {
        char native_reason[640];
        if (door_native_guard_verdict(g_hook_payload, g_hook_payload_len, native_reason,
                                      sizeof native_reason)) {
            return emit_hook_deny(native_reason);
        }
    }
    if (emit_precheck_if_matched()) return 0;

    (void)argc;
    /* A submission is never advisory: silence would run the bare stub. */
    int advisory = g_door_advisory && !g_submission_kind;
    if (g_door_advisory && !post_detail) g_submit_deny_off = 1;
    if (budget_ms > (DWORD)door_hook_read_deadline_ms()) budget_ms = (DWORD)door_hook_read_deadline_ms();
    door_note_looked_in(engine_root_w);

    wchar_t script_path_w[MAX_PATH * 2];
    wchar_t *cmdline_w = build_fallback_cmdline(argc, wargv, engine_root_w, script_path_w);
    if (!cmdline_w) {
        if (post_detail) return emit_hook_post_delivery(post_detail);
        if (advisory) { door_log_fail_open("advisory hook: cold guard path gave no verdict"); return 0; }
        return emit_hook_pass_loudly("coordinator-door: engine unreachable and no cold entrypoint resolved");
    }
    if (post_detail) SetEnvironmentVariableW(L"COORDINATOR_GUARD_VERDICT_ONLY", L"1");

    SECURITY_ATTRIBUTES sa;
    ZeroMemory(&sa, sizeof(sa));
    sa.nLength = sizeof(sa);
    sa.bInheritHandle = TRUE;
    HANDLE in_r = NULL, in_w = NULL, out_r = NULL, out_w = NULL;
    if (!CreatePipe(&in_r, &in_w, &sa, 0) || !CreatePipe(&out_r, &out_w, &sa, 1u << 20)) {
        if (in_r) CloseHandle(in_r);
        if (in_w) CloseHandle(in_w);
        free(cmdline_w);
        if (post_detail) return emit_hook_post_delivery(post_detail);
        if (advisory) { door_log_fail_open("advisory hook: cold guard path gave no verdict"); return 0; }
        return emit_hook_pass_loudly("coordinator-door: engine unreachable and the cold guard could not be started");
    }

    SetHandleInformation(in_w, HANDLE_FLAG_INHERIT, 0);
    SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0);

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES | STARTF_FORCEOFFFEEDBACK;
    si.hStdInput = in_r;
    si.hStdOutput = out_w;
    si.hStdError = GetStdHandle(STD_ERROR_HANDLE);
    ZeroMemory(&pi, sizeof(pi));

    door_wd_disarm();
    BOOL spawned = CreateProcessW(
        NULL, cmdline_w, NULL, NULL, TRUE, CREATE_NO_WINDOW, NULL, NULL, &si, &pi);
    free(cmdline_w);
    CloseHandle(in_r);
    CloseHandle(out_w);
    if (!spawned) {
        CloseHandle(in_w);
        CloseHandle(out_r);
        if (post_detail) return emit_hook_post_delivery(post_detail);
        if (advisory) { door_log_fail_open("advisory hook: cold guard path gave no verdict"); return 0; }
        return emit_hook_pass_loudly("coordinator-door: engine unreachable and the cold guard could not be started");
    }

    
    if (g_hook_payload_len > 0) write_all(in_w, g_hook_payload, g_hook_payload_len);
    CloseHandle(in_w);

    /* The cold guard gets the hook deadline, no more: the verdict is read only
     * after the child exits (the out pipe holds up to 1MB), so a child that
     * outlives the bound is killed and the call passes loudly. */
    if (WaitForSingleObject(pi.hProcess, budget_ms) == WAIT_TIMEOUT) {
        TerminateProcess(pi.hProcess, 1);
        CloseHandle(pi.hProcess);
        CloseHandle(pi.hThread);
        CloseHandle(out_r);
        int irreversible = g_hook_payload &&
                           door_payload_is_irreversible(g_hook_payload, g_hook_payload_len);
        door_log_cold_leg_kill(irreversible);
        door_restart_engine_async(engine_root_w);
        if (irreversible) {
            g_fail_open_denied = 1;
            door_log_fail_open("cold guard gave no verdict within the hook deadline");
            return emit_hook_irreversible_unchecked("cold guard gave no verdict within the hook deadline");
        }
        if (post_detail) return emit_hook_post_delivery(post_detail);
        if (advisory) { door_log_fail_open("cold guard gave no verdict within the hook deadline"); return 0; }
        return emit_hook_pass_loudly("coordinator-door: engine unreachable and the cold guard returned no verdict in time");
    }

    buf_t verdict;
    int verdict_ok = buf_init(&verdict, 4096);
    char chunk[4096];
    for (;;) {
        DWORD got = 0;
        if (!ReadFile(out_r, chunk, sizeof(chunk), &got, NULL) || got == 0) break;
        if (verdict_ok) verdict_ok = buf_append(&verdict, chunk, (size_t)got);
    }
    CloseHandle(out_r);

    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD exit_code = 1;
    GetExitCodeProcess(pi.hProcess, &exit_code);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);

    int answered = verdict_ok && exit_code == 0;
    size_t i = 0;
    while (answered && i < verdict.len && (verdict.data[i] == ' ' || verdict.data[i] == '\n' ||
                                           verdict.data[i] == '\r' || verdict.data[i] == '\t')) {
        i++;
    }
    if (!answered || i == verdict.len) {
        if (verdict_ok) free(verdict.data);
        if (post_detail) return emit_hook_post_delivery(post_detail);
        if (advisory) { door_log_fail_open("advisory hook: cold guard path gave no verdict"); return 0; }
        return emit_hook_pass_loudly("coordinator-door: engine unreachable and the cold guard returned no verdict");
    }
    write_all(GetStdHandle(STD_OUTPUT_HANDLE), verdict.data, verdict.len);
    free(verdict.data);
    return 0;
}

/* WHY the cold leg is being taken, named on the fall-through line so the
 * cause reads off the symptom. `g_fall_code != 0` is the JSON-RPC error code
 * of a delivered request the server rejected as provably undispatched
 * (`do_fallback`); otherwise `g_fall_reason` names the pre-delivery gate, and
 * the default covers the remaining pre-delivery doubts (no engine root, no
 * pipe, stamp unreadable, escape hatch). */
static long g_fall_code = 0;
static const wchar_t *g_fall_reason = L"pre-delivery doubt (engine root, pipe, stamp, or escape hatch)";

static int fall_through(int argc, wchar_t **wargv, const wchar_t *engine_root_w) {
#if DOOR_PRIVATE_REQUIRED
    (void)argc; (void)wargv; (void)engine_root_w;
    return private_not_delivered("required warm route unavailable; no cold replay");
#endif
    if (g_door_hook_mode) {
        return hook_fall_through(argc, wargv, engine_root_w,
                                 (DWORD)door_hook_read_deadline_ms(), NULL);
    }

    wchar_t script_path_w[MAX_PATH * 2];
    wchar_t *cmdline_w = build_fallback_cmdline(argc, wargv, engine_root_w, script_path_w);
    if (!cmdline_w) return 1;

    /* Silent unless COORDINATOR_DOOR_DEBUG is set: the cold leg is a success
     * path, and any native stderr line is a terminating NativeCommandError
     * under Windows PowerShell 5.1, even with 2>$null. */
    int debug = GetEnvironmentVariableW(L"COORDINATOR_DOOR_DEBUG", NULL, 0) != 0;
    if (debug && g_fall_code != 0) {
        fwprintf(stderr,
            L"door: falling through to the cold entrypoint (%s) "
            L"[server rejected the request, JSON-RPC code %ld]\n",
            script_path_w, g_fall_code);
    } else if (debug) {
        fwprintf(stderr,
            L"door: falling through to the cold entrypoint (%s) [%s]\n",
            script_path_w, g_fall_reason);
    }

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    /* STARTF_USESTDHANDLES: without it, CreateProcessW does NOT propagate
     * THIS process's own (possibly redirected-to-a-pipe) std handles to the
     * child -- a console child with no inherited console instead attaches a
     * NEW one, so a caller capturing this door's output via redirection
     * (`coordinator-install.exe *> file`) got a 0-byte file while the
     * child's own diagnostics appeared on a console nobody was redirecting.
     * Explicit here, matching `hook_fall_through`'s own STARTF_USESTDHANDLES
     * block a few dozen lines up -- that leg always got this right; this
     * one, the ordinary (non-hook) cold fall-through every install-class CLI
     * takes, did not. */
    si.dwFlags = STARTF_USESTDHANDLES | STARTF_FORCEOFFFEEDBACK;
    si.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
    si.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
    si.hStdError = GetStdHandle(STD_ERROR_HANDLE);
    ZeroMemory(&pi, sizeof(pi));

    /* Stdin is already drained in relay mode: the child reads it from a pipe.
     * The write end stays uninherited, or the child never sees EOF. */
    HANDLE relay_r = NULL, relay_w = NULL;
    if (g_relay_mode) {
        SECURITY_ATTRIBUTES sa;
        ZeroMemory(&sa, sizeof(sa));
        sa.nLength = sizeof(sa);
        sa.bInheritHandle = TRUE;
        if (!CreatePipe(&relay_r, &relay_w, &sa, 0)) {
            door_log_fail_open("could not create the cold child's stdin pipe");
            free(cmdline_w);
            return 1;
        }
        SetHandleInformation(relay_w, HANDLE_FLAG_INHERIT, 0);
        si.hStdInput = relay_r;
    }

    /* An interactive launcher (agy-coordinator, grok-coordinator, ...) execs a
     * TUI that must draw on THIS console: CREATE_NO_WINDOW would hand the
     * child a private hidden conhost the TUI renders into, invisible to the
     * user. Keep CREATE_NO_WINDOW only for a windowless parent (hooks, detached
     * callers), where it prevents a console flash. */
    DWORD cold_flags = GetConsoleWindow() != NULL ? 0 : CREATE_NO_WINDOW;
    door_wd_disarm();
    BOOL spawned = CreateProcessW(
        NULL, cmdline_w, NULL, NULL, TRUE, cold_flags, NULL, NULL, &si, &pi);
    free(cmdline_w);
    if (relay_r) CloseHandle(relay_r);
    if (relay_w) {
        /* After the spawn: a payload larger than the pipe buffer needs a reader.
         * A child that exits early fails this write, which is not an error. */
        if (spawned && g_relay_payload_len > 0) {
            (void)write_all(relay_w, g_relay_payload, g_relay_payload_len);
        }
        CloseHandle(relay_w);
    }

    if (!spawned) {

        wchar_t detail_w[MAX_PATH * 4 + 256];
        swprintf(detail_w, sizeof detail_w / sizeof detail_w[0],
                 L"could not launch the fallback (python=%s, script=%s)",
                 python_exe_w(), script_path_w);
        char *detail_u8 = wide_to_utf8(detail_w, NULL);
        door_log_fail_open(detail_u8 ? detail_u8 : "could not launch the fallback");
        free(detail_u8);
        fwprintf(stderr,
                 L"door: %s did not run because the Python interpreter could not be started.\n"
                 L"The work did not run.\n"
                 L"Put python3 on PATH or reinstall the door with `python3 <engine repo>\\scripts\\setup.py`.\n",
                 door_entrypoint_basename());
        door_print_log_pointer();
        return 127;
    }

    char *own_basename_u8 = wide_to_utf8(door_entrypoint_basename(), NULL);
    char *first_arg_u8 = argc > 1 ? wide_to_utf8(wargv[1], NULL) : NULL;
    int child_is_short = door_cold_route_is_short(own_basename_u8, argc, first_arg_u8);
    free(first_arg_u8);
    free(own_basename_u8);
    unsigned child_budget_s = 0;
    DWORD child_wait_ms = INFINITE;
    if (child_is_short) {
        child_budget_s = door_wd_seconds("COORDINATOR_DOOR_TEST_CHILD_S", DOOR_COLD_CHILD_DEADLINE_S);
        child_wait_ms = (DWORD)(child_budget_s * 1000u);
    }
    if (WaitForSingleObject(pi.hProcess, child_wait_ms) == WAIT_TIMEOUT) {
        DWORD child_pid = GetProcessId(pi.hProcess);
        TerminateProcess(pi.hProcess, 1);
        WaitForSingleObject(pi.hProcess, DOOR_COLD_CHILD_TERM_GRACE_S * 1000);
        CloseHandle(pi.hProcess);
        CloseHandle(pi.hThread);
        fprintf(stderr,
                "door: cold child pid %lu did not exit within %us and was stopped. "
                "The work may have partly run.\n",
                (unsigned long)child_pid, child_budget_s);
        return DOOR_DEADLINE_EXIT_CODE;
    }
    DWORD exit_code = 1;
    GetExitCodeProcess(pi.hProcess, &exit_code);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return (int)exit_code;
}


static int fall_through_and_free(int argc, wchar_t **wargv, wchar_t *engine_root_w) {
    int rc = fall_through(argc, wargv, engine_root_w);
    LocalFree(wargv);
    free(engine_root_w);
    return rc;
}


/* =========================================================================
 * BOUNDED PIPE I/O
 *
 * WHY THIS EXISTS. Until 2026-08-21, step 8 below was a bare blocking
 * `ReadFile` loop on a synchronous handle: against a warm server that
 * ACCEPTS a connection and then never answers it, `door.exe` blocked
 * forever. Not hypothetical -- a resident server on this box was observed
 * with zero live `_worker_loop` threads, enqueueing connections nothing
 * ever dequeued, and a K=20 batched measurement of `door.exe ping` against
 * it produced not one result in over seven minutes. The Python client this
 * door exists to outrun has always had a deadline
 * (`warm/client.py :: READ_DEADLINE_SECS`) and gives up at 2s; a door with
 * none is strictly worse than the path it replaces, which is why the
 * install of this binary as the operator surface was blocked on this.
 *
 * MECHANISM: overlapped I/O plus `WaitForSingleObject`, chosen over the
 * two alternatives rather than by default.
 *   - `SetNamedPipeHandleState` is the wrong knob entirely. Its
 *     `nMaxCollectionCount`/`nCollectDataTimeout` pair governs how long a
 *     client BUFFERS OUTBOUND bytes before transmitting them to a REMOTE
 *     server, and is ignored outright for a local pipe. It bounds no read
 *     on any handle, local or otherwise.
 *   - a timed `PeekNamedPipe` loop polls. It burns CPU on a box already
 *     carrying ~50 concurrent sessions (CLAUDE.md's load norm: "the load
 *     is us"), and its real resolution is the scheduler tick -- ~15.6ms,
 *     measured, `coordinator_core/benchmarks/process_time.py` -- which
 *     would be added to EVERY fast-path round trip, twice this door's
 *     entire measured 7.8ms success cost, paid to guard a failure that
 *     almost never fires.
 * Overlapped I/O costs nothing on the fast path (the wait returns the
 * instant the server answers; there is no polling interval to round up
 * to) and costs one blocked, zero-CPU thread on the slow one. Both
 * deadlines below are three orders of magnitude above that ~15.6ms tick
 * floor, so both are numbers the kernel can actually honour rather than
 * precision the scheduler would round away.
 * ========================================================================= */

/* PRE-delivery bound, applied to the write. Deliberately the same 2s
 * `warm/client.py :: READ_DEADLINE_SECS` uses, because it is asked for the
 * same reason: "is the server alive enough to take my bytes?" A frame that
 * has not FULLY landed within it is, by `write_frame_bounded`'s contract
 * below, one the server's own `_parse_frame` cannot dispatch -- so this
 * expiry falls through exactly like a refused connection does, and
 * inherits the client's liveness number because it is the client's
 * liveness question. */
#define DOOR_WRITE_DEADLINE_MS 2000

/* POST-delivery bound, applied to the read. Deliberately NOT
 * `READ_DEADLINE_SECS`. That 2s is a LIVENESS PROBE the Python client can
 * afford to abandon because it knows the method and asks `_op_may_mutate`
 * whether going cold is safe. This door never parses the method out of its
 * own request (module docstring) and so can never make that call: its only
 * post-delivery move is `emit_indeterminate`, which FAILS the invocation
 * outright. A deadline shorter than the server's own budget would
 * therefore manufacture -32004 refusals for ops the server was going to
 * answer correctly -- strictly worse than waiting.
 *
 * So this is sized as the client's OTHER deadline: the mutation arm,
 * `_mutation_deadline_for` -> `ipc._timeout_for(method)`, whose MAXIMUM
 * over every op is the global runaway guard `ipc.DISPATCH_TIMEOUT_SECS`
 * (30s; `ceremony.*` clamps BELOW it at `CEREMONY_BUDGET_SECS` and needs
 * no separate row here). Past that guard the server stops waiting on its
 * own and answers with an error envelope, so 30s is the ceiling on how
 * long a DISPATCHED request can legitimately stay silent. The +10s is
 * `cc_invoke.py::_op_timeout_ceiling`'s own MARGIN, which makes this the
 * identical `max(FLOOR, engine_budget + MARGIN)` = 40s ceiling the COLD
 * client has always applied to an op whose budget it cannot narrow. Warm
 * and cold therefore agree on how long an operator waits before being told
 * something is wrong, rather than the door inventing a third number.
 *
 * This bounds the DOOR, never the engine: the server does not stop when
 * this expires. That is exactly why the expiry is `emit_indeterminate` and
 * never a fall-through. */
#define DOOR_READ_DEADLINE_MS 40000

/* Hook-mode read: PROBE first (door_hook_first_read_ms), extended by door_hook_read_plan only
 * while the pipe is open and the server process alive; both sit under DoE `hooks.json`'s
 * `"timeout": 15`. DOOR_READ_DEADLINE_MS stays for every non-hook caller. */
static int door_read_deadline_ms_for_mode(void) {
    if (!g_door_hook_mode) return g_relay_mode ? DOOR_RELAY_READ_DEADLINE_MS : DOOR_READ_DEADLINE_MS;
    return g_hook_read_total_ms ? (int)g_hook_read_total_ms : door_hook_read_deadline_ms();
}


static DWORD remaining_ms(ULONGLONG started_ticks, DWORD total_ms) {
    ULONGLONG elapsed = GetTickCount64() - started_ticks;
    if (elapsed >= (ULONGLONG)total_ms) return 0;
    return (DWORD)((ULONGLONG)total_ms - elapsed);
}

/* Ms the submit op may still spend before its answer is due; unbounded (0xFFFFFFFF) for every other op,
 * which keeps its per-leg bounds. */
static DWORD door_hook_total_left_ms(void) {
    if (!g_door_hook_mode || !door_hook_op_is_submit(g_hook_op) || !g_call_started_ticks) {
        return 0xFFFFFFFFu;
    }
    return remaining_ms(g_call_started_ticks, DOOR_HOOK_SUBMIT_TOTAL_MS);
}

static DWORD door_hook_clamp_to_total(DWORD want_ms) {
    DWORD left = door_hook_total_left_ms();
    return want_ms < left ? want_ms : left;
}

/* Waits for one ALREADY-ISSUED overlapped operation to finish, or for
 * `timeout_ms` to expire. `started_ok`/`started_err` are `ReadFile`'s or
 * `WriteFile`'s own return value and `GetLastError()`, captured by the
 * caller before anything else could clobber the thread's error state.
 *
 * Returns 1 (completed), 0 (deadline expired) or -1 (failed). In EVERY
 * case `*transferred` is filled with the byte count that actually crossed.
 * That is load-bearing on the write side, not bookkeeping: an operation
 * cancelled at the deadline may still have completed in the race, and this
 * door's delivery invariant turns on how many bytes really landed, never
 * on which branch reported it.
 *
 * On any non-completing exit this cancels the I/O and then BLOCKS until
 * the cancel retires it. That final wait is not optional: `ov` and the
 * buffer it points at are the caller's stack frame, and the kernel may
 * still be writing into both until the operation is genuinely off the
 * queue. */
static int await_overlapped(HANDLE h, OVERLAPPED *ov, BOOL started_ok,
                            DWORD started_err, DWORD timeout_ms,
                            DWORD *transferred) {
    *transferred = 0;
    if (started_ok) {
        return GetOverlappedResult(h, ov, transferred, FALSE) ? 1 : -1;
    }
    if (started_err != ERROR_IO_PENDING) return -1;

    DWORD waited = WaitForSingleObject(ov->hEvent, timeout_ms);
    if (waited == WAIT_OBJECT_0) {
        return GetOverlappedResult(h, ov, transferred, FALSE) ? 1 : -1;
    }

    CancelIoEx(h, ov);
    GetOverlappedResult(h, ov, transferred, TRUE);
    return (waited == WAIT_TIMEOUT) ? 0 : -1;
}

/* Non-consuming: 0 only when the server end is gone (broken pipe). Any other peek error is "open". */
static int hook_pipe_open(HANDLE pipe) {
    DWORD avail = 0;
    if (PeekNamedPipe(pipe, NULL, 0, NULL, &avail, NULL)) return 1;
    DWORD err = GetLastError();
    return !(err == ERROR_BROKEN_PIPE || err == ERROR_PIPE_NOT_CONNECTED || err == ERROR_NO_DATA);
}

/* The pipe server's process still running. An unreadable server pid answers 1 (pipe-open alone). */
static int hook_engine_alive(HANDLE pipe) {
    ULONG pid = 0;
    if (!GetNamedPipeServerProcessId(pipe, &pid) || pid == 0) return 1;
    HANDLE proc = OpenProcess(SYNCHRONIZE, FALSE, pid);
    if (!proc) return GetLastError() == ERROR_ACCESS_DENIED;
    int alive = WaitForSingleObject(proc, 0) == WAIT_TIMEOUT;
    CloseHandle(proc);
    return alive;
}

/* Sends the request frame on the OVERLAPPED pipe handle under
 * `DOOR_WRITE_DEADLINE_MS`. Returns 1 iff EVERY byte was written -- which
 * is what "delivered" means, and the only return value the caller may read
 * as having crossed the delivery line.
 *
 * A short, failed, or timed-out write leaves a truncated frame the
 * server's own `_parse_frame` cannot dispatch, so it stays safe to treat
 * exactly like never having connected at all -- the same contract the
 * synchronous `write_all` carried before this handle became overlapped,
 * unchanged by the deadline. The verdict is taken from the byte count, not
 * from which branch produced it, precisely because a cancel can lose the
 * race against a completing write. */
static int write_frame_bounded(HANDLE h, HANDLE ev, const char *data, size_t len) {
    ULONGLONG started = GetTickCount64();
    size_t off = 0;
    while (off < len) {
        DWORD budget = door_hook_clamp_to_total(remaining_ms(started, DOOR_WRITE_DEADLINE_MS));
        if (budget == 0) return 0;

        OVERLAPPED ov;
        ZeroMemory(&ov, sizeof(ov));
        ov.hEvent = ev;
        ResetEvent(ev);

        BOOL ok = WriteFile(h, data + off, (DWORD)(len - off), NULL, &ov);
        DWORD err = GetLastError();
        DWORD written = 0;
        int state = await_overlapped(h, &ov, ok, err, budget, &written);
        off += written;
        if (state == 1 && written > 0) continue;
        return off == len;
    }
    return 1;
}


static int write_all(HANDLE h, const char *data, size_t len) {
    size_t off = 0;
    while (off < len) {
        DWORD written = 0;
        if (!WriteFile(h, data + off, (DWORD)(len - off), &written, NULL) || written == 0) {
            return 0;
        }
        off += written;
    }
    return 1;
}

/* The JSONRPC_* codes and `is_provably_undispatched()` -- the
 * classification deciding whether a DELIVERED request may be re-run
 * cold -- now live in `door_core.h`/`door_core.c`, shared verbatim with
 * the POSIX door. That sharing is the point: it is the one function
 * whose whole job is preventing the 2026-08-19 double-execution, and it
 * must not be possible to fix it on one platform and not the other. The
 * full source trail for every included and every DELIBERATELY EXCLUDED
 * code (-32602 and -32603 in particular) is in `door_core.h`. */

/* THE INVARIANT THIS FUNCTION EXISTS TO HOLD -- mirrors
 * `warm.client._try_warm_dispatch_inner`'s own "THE INVARIANT THIS BLOCK
 * EXISTS TO HOLD" comment verbatim in spirit: once a request has been
 * fully WRITTEN to the pipe, the server may already be executing it, and
 * re-running it cold through the Python fallback can DOUBLE-EXECUTE a
 * mutation. 2026-08-19 incident: a `git commit` outran a client deadline,
 * the client went cold, the cold engine committed nothing (paths were
 * already committed by the warm server, still finishing), and the
 * operator was told "no commit landed" about a commit that existed, under
 * a different Commit-Token because the second execution minted its own.
 *
 * Emits a JSON-RPC error envelope to STDOUT (the shape a caller already
 * knows how to read a response from) and returns a nonzero exit code,
 * instead of falling through. Called for every post-write failure this
 * door cannot prove was undispatched -- see `is_provably_undispatched`. */
static int emit_indeterminate(const char *detail) {
    buf_t out;
    if (!buf_init(&out, 512)) return 1;
    
    if (build_indeterminate_envelope(&out, detail)) {
        HANDLE hout = GetStdHandle(STD_OUTPUT_HANDLE);
        write_all(hout, out.data, out.len);
    }
    free(out.data);
    return 1;
}

/* One-line allow advisory for a post-delivery engine failure of a
 * non-irreversible payload; never carries a permissionDecision. */
static int door_engine_failure_allow_envelope(buf_t *out, const char *detail, const char *event_name) {
    door_fail_note_t note;
    door_fail_note_fill(&note, detail);
    return build_hook_engine_failure_allow_envelope(out, detail, event_name, &note);
}

/* Hook mode, non-irreversible payload: an engine-ask is spooled, anything else
 * gets the one-line engine-failure allow advisory, never the JSON-RPC body. */
static int emit_hook_post_delivery(const char *full_detail) {
    if (hook_op_is_submit_bug_blitz()) {
        emit_submit_bug_blitz_advisory();
        return 0;
    }
    buf_t event, out;
    const char *detail = full_detail ? full_detail : "";
    const char *event_name = NULL;
    int have_event = buf_init(&event, 32);
    if (have_event && g_hook_payload &&
        door_hook_event_name(g_hook_payload, g_hook_payload_len, &event)) {
        event_name = event.data;
    }
    char spool_id[17] = "";
    int spooled = spool_submit_ask("coordinator-door: engine gave no answer in time", spool_id);
    if (!spooled && hook_op_is_submit_ask()) {
        if (have_event) free(event.data);
        emit_submit_unspooled_advisory();
        return 0;
    }
    int built = buf_init(&out, 1024) &&
        (spooled ? build_hook_spooled_envelope(&out, spool_id, event_name)
                 : door_engine_failure_allow_envelope(&out, detail, event_name));
    if (built && spooled && !submit_ask_may_deny()) drop_submit_deny(&out);
    if (have_event) free(event.data);
    if (!built) {
        if (spooled) {
            emit_submit_spooled_advisory(spool_id);
            free(out.data);
            return 0;
        }
        fwprintf(stderr, L"door: engine gave no answer in time: %hs\n", g_hook_op);
        free(out.data);
        return 1;
    }
    write_all(GetStdHandle(STD_OUTPUT_HANDLE), out.data, out.len);
    free(out.data);
    return 0;
}

/* Every post-delivery failure of the warm read. Hook mode: an irreversible
 * payload is denied and one engine-friction row lands; else the pre-check's rewrite when it matched; else the
 * one-line allow advisory. Any other caller keeps the indeterminate refusal
 * (it may have mutated). */
static int emit_post_delivery_failure(const char *detail, int argc, wchar_t **wargv,
                                      const wchar_t *engine_root_w) {
    g_fail_open_denied = g_door_hook_mode && g_hook_payload &&
                         door_payload_is_irreversible(g_hook_payload, g_hook_payload_len);
    door_log_fail_open(detail);
    door_note_looked_in(engine_root_w);
    /* A repeat render is harmless, so relay mode goes cold rather than refusing. */
    if (g_relay_mode) return fall_through(argc, wargv, engine_root_w);
    if (g_door_hook_mode && g_hook_payload) {
        char delete_reason[640];
        if (door_protected_delete_verdict(g_hook_payload, g_hook_payload_len, delete_reason, sizeof delete_reason)) {
            return emit_hook_deny(delete_reason);
        }
    }
    if (g_door_hook_mode && g_hook_payload &&
        door_payload_is_irreversible(g_hook_payload, g_hook_payload_len)) {
        door_log_cold_leg_kill(1);
        return emit_hook_irreversible_unchecked(detail);
    }
    if (g_precheck_armed && emit_precheck_if_matched()) return 0;
    if (g_door_hook_mode && door_hook_call_reverdicts_cold(g_hook_op, g_hook_payload, g_hook_payload_len)) {
        DWORD left = remaining_ms(g_call_started_ticks, DOOR_HOOK_LIVE_READ_MS);
        if (left > 0) {
            door_log_fail_open("re-verdict cold after a delivered call with no usable answer");
            return hook_fall_through(argc, wargv, engine_root_w, left, detail);
        }
    }
    if (g_door_hook_mode) return emit_hook_post_delivery(detail);
    if (door_invocation_is_replay_safe_w(door_entrypoint_basename(), argc, wargv)) {
        fwprintf(stderr,
                 L"[door] %ls %ls got no usable warm response (%hs); re-running cold once (replay-safe)\n",
                 door_entrypoint_basename(), wargv[1], detail);
        return fall_through(argc, wargv, engine_root_w);
    }
    return emit_indeterminate(detail);
}

/* =========================================================================
 * RESPAWN ON MISS -- the no-server branch only, never on busy/timeout.
 *
 * Mirrors `warm/client.py :: _spawn_once` (called only on the pipe-absent
 * trigger, ERROR_FILE_NOT_FOUND -- see the caller below; ERROR_PIPE_BUSY
 * and every other CreateFileW failure never reach this function) and its
 * rate limit, `warm/breadcrumb.py :: should_spawn` / `try_claim_boot`.
 *
 * NOT A BYTE-FOR-BYTE PORT of `try_claim_boot`'s full stamp-and-lock
 * machinery: that primitive assumes its CLAIMING process stays alive for
 * the whole boot window it vouches for (a long-lived server/forwarder);
 * this door's own process lifetime is milliseconds, so a lock it held
 * would already be released by the time a debounce actually mattered. This
 * function instead shares the exact file `try_claim_boot` locks
 * (`<svc_dir>/warm.json.boot.lock`, `breadcrumb.boot_lock_path`) as a
 * plain TIMESTAMP debounce: a stamp younger than `DOOR_SPAWN_DEBOUNCE_SECS`
 * (breadcrumb.py's own `SPAWN_DEBOUNCE_SECS`) means a spawn was attempted
 * very recently by ANY process (this door or the Python client), so this
 * call skips; otherwise it re-stamps and spawns. Sharing the file rather
 * than inventing a second one means a door-triggered spawn also debounces
 * a Python-side `should_spawn` caller's `try_claim_boot` read for the same
 * window, and vice versa.
 *
 * NEVER BLOCKS, NEVER WAITS ON THE CHILD: `CreateProcessW` then an
 * immediate `CloseHandle` of both returned handles, no
 * `WaitForSingleObject`. Brightline: this function's own cost is a handful
 * of small file ops plus one `CreateProcessW` -- no retry, no polling loop
 * -- so it cannot push the door's own process time toward the 50ms floor.
 * Fully detached: `bInheritHandles=FALSE`, `CREATE_NO_WINDOW |
 * CREATE_NEW_PROCESS_GROUP` (never `DETACHED_PROCESS` -- see
 * `ops/ceremony/detached_spawn.py :: _windows_detached_flags`'s own
 * docstring for the measured console-window-storm this combination avoids).
 *
 * Best-effort throughout: any failure (env var absent, directory
 * uncreatable, lock file unopenable, spawn itself failing) is swallowed
 * silently and this function returns -- exactly `_spawn_once`'s own "never
 * raise, never affect the caller's own verdict" contract. */
#define DOOR_SPAWN_DEBOUNCE_SECS 2.0

static int door_ensure_dir_recursive_w(wchar_t *path) {
    if (CreateDirectoryW(path, NULL) || GetLastError() == ERROR_ALREADY_EXISTS) return 1;
    wchar_t *sep = wcsrchr(path, L'\\');
    if (!sep || sep == path) return 0;
    wchar_t saved = *sep;
    *sep = L'\0';
    int ok = door_ensure_dir_recursive_w(path);
    *sep = saved;
    if (!ok) return 0;
    return CreateDirectoryW(path, NULL) || GetLastError() == ERROR_ALREADY_EXISTS;
}

/* PUBLISH DRAIN GATE -- mirrors `warm/breadcrumb.py :: publish_marker_held` /
 * `wait_for_publish_release`. A publisher holds `<svc_dir>\publish.marker`
 * for the copy window; while it is fresh (mtime within
 * `PUBLISH_MARKER_MAX_AGE_SECS`) this door spawns no warm server and queues
 * behind it for at most `DOOR_DRAIN_WAIT_MS` (`breadcrumb.DRAIN_WAIT_SECS`),
 * then retries the pipe once. Stat only: no spawn, no unlink, no holder-pid
 * liveness probe (a crashed publisher's marker costs a missing-pipe caller
 * the bounded wait until it ages out). Any error reads "not held". */
#define DOOR_PUBLISH_MARKER_W L"publish.marker"
#define DOOR_PUBLISH_MARKER_MAX_AGE_SECS 3600.0
#define DOOR_DRAIN_WAIT_MS 500
#define DOOR_DRAIN_POLL_MS 20

/* RESTART GATE -- `<svc_dir>\restart.marker` (`warm/handover.py ::
 * RESTART_MARKER_NAME`), a zero-byte file the handover holds across the pair
 * swap. Fresh (mtime within `DOOR_RESTART_MARKER_MAX_AGE_SECS`) means a
 * successor is about to listen: a missing-pipe caller queues for at most
 * `DOOR_RESTART_WAIT_MS` (clamped by `door_hook_clamp_to_total`), spawns
 * nothing meanwhile, and retries the pipe once on release. Twin of
 * door_posix.c. */
#define DOOR_RESTART_MARKER_W L"restart.marker"
#define DOOR_RESTART_MARKER_MAX_AGE_SECS 10.0
#define DOOR_RESTART_WAIT_MS 10000

/* DEAD-ENGINE NON-HOOK COLD LEG. After RESPAWN ON MISS the cold child (which
 * inherits this process's environment: CreateProcessW lpEnvironment NULL) is
 * handed `DOOR_COLD_BOOT_WAIT_ENV_W=DOOR_COLD_BOOT_WAIT_SECS_W`: it answers
 * the op at once, loudly, instead of sleeping for the booting server. Billed
 * budget of that wait: 0 (`invoke/warm_miss.py :: WARM_BOOT_WAIT_SECS`). A
 * caller-set value wins. Twin of door_posix.c. */
#define DOOR_COLD_BOOT_WAIT_ENV_W L"COORDINATOR_WARM_BOOT_WAIT_SECS"
#define DOOR_COLD_BOOT_WAIT_SECS_W L"0"

static int door_svc_dir_w(wchar_t *out, size_t cap, const char *clone_hash) {
    wchar_t base[MAX_PATH];
    DWORD n = GetEnvironmentVariableW(L"COORDINATOR_WARM_RUNTIME_BASE", base, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) {
        /* Rung 2: settings-home machine-local/.coordinator-warm-runtime-base
         * (breadcrumb.RUNTIME_BASE_KEY_FILE); absolute drive or UNC path only. */
        int keyed = 0;
        wchar_t home_w[MAX_PATH * 2];
        wchar_t key_path[MAX_PATH * 2];
        if (settings_home_w(home_w, MAX_PATH * 2) &&
            swprintf(key_path, MAX_PATH * 2, L"%s\\machine-local\\.coordinator-warm-runtime-base", home_w) >= 0) {
            size_t len = 0;
            int why = RUNG_UNREADABLE;
            char *u8 = read_trimmed_file_utf8(key_path, &len, &why);
            if (u8) {
                wchar_t *w = utf8_to_wide(u8);
                free(u8);
                if (w) {
                    size_t wl = wcslen(w);
                    int absolute = wl >= 3 && ((w[1] == L':' && (w[2] == L'\\' || w[2] == L'/')) ||
                                               (w[0] == L'\\' && w[1] == L'\\'));
                    if (absolute && wl < MAX_PATH) {
                        for (size_t i = 0; i <= wl; i++) base[i] = (w[i] == L'/') ? L'\\' : w[i];
                        keyed = 1;
                    }
                    free(w);
                }
            }
        }
        if (!keyed) {
            n = GetEnvironmentVariableW(L"LOCALAPPDATA", base, MAX_PATH);
            if (n == 0 || n >= MAX_PATH) return 0;
        }
    }

    wchar_t clone_hash_w[17];
    for (int i = 0; i < 16; i++) clone_hash_w[i] = (wchar_t)(unsigned char)clone_hash[i];
    clone_hash_w[16] = L'\0';

    return swprintf(out, cap, L"%s\\coordinator\\warm\\%s", base, clone_hash_w) >= 0;
}

static int door_marker_fresh_w(const wchar_t *svc_dir, const wchar_t *name, double max_age) {
    wchar_t marker[MAX_PATH * 2 + 32];
    if (swprintf(marker, MAX_PATH * 2 + 32, L"%s\\%s", svc_dir, name) < 0) return 0;
    WIN32_FILE_ATTRIBUTE_DATA info;
    if (!GetFileAttributesExW(marker, GetFileExInfoStandard, &info)) return 0;
    ULARGE_INTEGER ft;
    ft.LowPart = info.ftLastWriteTime.dwLowDateTime;
    ft.HighPart = info.ftLastWriteTime.dwHighDateTime;
    double mtime = (double)(ft.QuadPart - 116444736000000000ULL) / 10000000.0;
    double age = (double)time(NULL) - mtime;
    return age > -max_age && age < max_age;
}

static int door_publish_marker_held_w(const wchar_t *svc_dir) {
    return door_marker_fresh_w(svc_dir, DOOR_PUBLISH_MARKER_W, DOOR_PUBLISH_MARKER_MAX_AGE_SECS);
}

static int door_restart_marker_held_w(const wchar_t *svc_dir) {
    return door_marker_fresh_w(svc_dir, DOOR_RESTART_MARKER_W, DOOR_RESTART_MARKER_MAX_AGE_SECS);
}

/* 1 iff publish.marker or restart.marker was held on entry and both released
 * within the wait budget (the caller retries the pipe once); 0 if neither was
 * held or one is still held at the deadline. */
static int door_drain_publish_hold(const char *clone_hash) {
    wchar_t svc_dir[MAX_PATH * 2];
    if (!door_svc_dir_w(svc_dir, MAX_PATH * 2, clone_hash)) return 0;
    int publish = door_publish_marker_held_w(svc_dir);
    int restart = door_restart_marker_held_w(svc_dir);
    if (!publish && !restart) return 0;
    ULONGLONG deadline = GetTickCount64() +
        door_hook_clamp_to_total(restart ? DOOR_RESTART_WAIT_MS : DOOR_DRAIN_WAIT_MS);
    for (;;) {
        Sleep(DOOR_DRAIN_POLL_MS);
        if (!door_publish_marker_held_w(svc_dir) && !door_restart_marker_held_w(svc_dir)) return 1;
        if (GetTickCount64() >= deadline) return 0;
    }
}

static int door_claim_spawn_stamp(const char *clone_hash, int spawn_if_unstampable);
static void door_spawn_detached_python(const wchar_t *engine_root_w, const wchar_t *script,
                                       const wchar_t *extra_arg);

static void door_maybe_spawn_server(const wchar_t *engine_root_w, const char *clone_hash) {
    if (!door_claim_spawn_stamp(clone_hash, 1)) return;
    wchar_t server_script[MAX_PATH * 2];
    if (swprintf(server_script, MAX_PATH * 2,
                 L"%s\\coordinator_core\\warm\\server.py", engine_root_w) < 0) {
        return;
    }
    door_spawn_detached_python(engine_root_w, server_script, NULL);
}

/* 1 iff this call claimed the boot stamp: no publish hold and no stamp younger than the debounce.
 * One stamp serves the server spawn and the restart spawn, so one of them is in flight per root.
 * A stamp that cannot be written (svc dir or lock file unavailable) returns spawn_if_unstampable: the
 * server spawn goes ahead unstamped, since a dead engine left dead is worse than a debounce miss. */
static int door_claim_spawn_stamp(const char *clone_hash, int spawn_if_unstampable) {
    wchar_t svc_dir[MAX_PATH * 2];
    if (!door_svc_dir_w(svc_dir, MAX_PATH * 2, clone_hash)) return 0;
    if (door_publish_marker_held_w(svc_dir) || door_restart_marker_held_w(svc_dir)) return 0;
    if (!door_ensure_dir_recursive_w(svc_dir)) return spawn_if_unstampable;

    wchar_t lock_path[MAX_PATH * 2 + 32];
    if (swprintf(lock_path, MAX_PATH * 2 + 32, L"%s\\warm.json.boot.lock", svc_dir) < 0) return 0;

    HANDLE h = CreateFileW(lock_path, GENERIC_READ | GENERIC_WRITE,
                            FILE_SHARE_READ | FILE_SHARE_WRITE, NULL,
                            OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return spawn_if_unstampable;

    /* Stamp lives at byte offset 1, matching `breadcrumb.py ::
     * _CLAIM_STAMP_OFFSET` -- byte 0 is reserved there for a lock byte this
     * door never takes; kept at the same offset so a Python reader of this
     * same file (a denied `try_claim_boot` caller) parses it identically. */
    char stamp_buf[32];
    ZeroMemory(stamp_buf, sizeof(stamp_buf));
    DWORD got = 0;
    LARGE_INTEGER off; off.QuadPart = 1;
    SetFilePointerEx(h, off, NULL, FILE_BEGIN);
    ReadFile(h, stamp_buf, sizeof(stamp_buf) - 1, &got, NULL);

    double now = (double)time(NULL);
    double stamp = -1.0;
    if (got > 0) stamp = strtod(stamp_buf, NULL);
    double age = now - stamp;
    if (stamp > 0.0 && age > -DOOR_SPAWN_DEBOUNCE_SECS && age < DOOR_SPAWN_DEBOUNCE_SECS) {

        CloseHandle(h);
        return 0;
    }

    char new_stamp[32];
    int stamp_len = snprintf(new_stamp, sizeof(new_stamp), "%.3f\n", now);
    if (stamp_len > 0) {
        SetFilePointerEx(h, off, NULL, FILE_BEGIN);
        DWORD wrote = 0;
        WriteFile(h, new_stamp, (DWORD)stamp_len, &wrote, NULL);
    }
    CloseHandle(h);
    return 1;
}

/* Spawns `<python> <script> [extra_arg]` fully detached with PYTHONPATH=<engine_root> prepended.
 * Never waits; any failure is swallowed. */
static void door_spawn_detached_python(const wchar_t *engine_root_w, const wchar_t *script,
                                       const wchar_t *extra_arg) {
    wchar_t cmdline[MAX_PATH * 4];
    const wchar_t *server_python_arg_w = python_launcher_arg_w();
    if (swprintf(cmdline, MAX_PATH * 4, L"\"%s\" %s%s\"%s\"%s%s", python_exe_w(),
                 server_python_arg_w ? server_python_arg_w : L"",
                 server_python_arg_w ? L" " : L"", script,
                 extra_arg ? L" " : L"", extra_arg ? extra_arg : L"") < 0) {
        return;
    }

    /* PYTHONPATH=<engine_root>, PREPENDED ahead of this process's own
     * environment -- mirrors `ops/ceremony/detached_spawn.py :: _child_env`,
     * whose own docstring names the exact failure this closes: a script
     * spawned by resolved path alone (no `-m`) puts only its own containing
     * directory on `sys.path[0]`, so `import coordinator_core` inside the
     * child resolves via whichever finder answers first once that comes up
     * empty -- on a box with an ambient editable install, the LIVE working
     * tree, not this validated engine root (DR-315 s2). Built as a fresh
     * block (copy of this process's own environment, plus one prepended
     * variable) rather than mutating this process's real environment, which
     * would leak into every later child this SAME door process might still
     * spawn. */
    LPWCH env_block = GetEnvironmentStringsW();
    wchar_t *new_env = NULL;
    if (env_block) {
        size_t prefix_len = wcslen(L"PYTHONPATH=") + wcslen(engine_root_w) + 1; 
        size_t total = prefix_len;
        for (LPWCH p = env_block; *p; ) {
            size_t seg_len = wcslen(p);
            total += seg_len + 1;
            p += seg_len + 1;
        }
        total += 1; 
        new_env = (wchar_t *)malloc(total * sizeof(wchar_t));
        if (new_env) {
            wchar_t *w = new_env;
            int n2 = swprintf(w, prefix_len, L"PYTHONPATH=%s", engine_root_w);
            w += (n2 > 0 ? (size_t)n2 : 0) + 1;
            for (LPWCH p = env_block; *p; ) {
                size_t seg_len = wcslen(p);
                memcpy(w, p, (seg_len + 1) * sizeof(wchar_t));
                w += seg_len + 1;
                p += seg_len + 1;
            }
            *w = L'\0';
        }
        FreeEnvironmentStringsW(env_block);
    }

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_FORCEOFFFEEDBACK;
    ZeroMemory(&pi, sizeof(pi));

    DWORD flags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_UNICODE_ENVIRONMENT;
    BOOL spawned = CreateProcessW(
        NULL, cmdline, NULL, NULL, FALSE, flags, new_env, engine_root_w, &si, &pi);
    free(new_env);
    if (!spawned) return;

    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
}

/* Make-before-break restart (`warm-engine-stop.py --restart`) of a dead or wedged engine, in the
 * background. An engine root without the script spawns nothing. */
static void door_restart_engine_async(const wchar_t *engine_root_w) {
    if (!engine_root_w || !g_clone_hash[0]) return;
    wchar_t script[MAX_PATH * 2];
    if (swprintf(script, MAX_PATH * 2, L"%s\\coordinator\\bin\\warm-engine-stop.py",
                 engine_root_w) < 0) {
        return;
    }
    if (GetFileAttributesW(script) == INVALID_FILE_ATTRIBUTES) return;
    if (!door_claim_spawn_stamp(g_clone_hash, 0)) return;
    door_spawn_detached_python(engine_root_w, script, L"--restart");
}


#if DOOR_PRIVATE_REQUIRED
static door_private_binding_t g_private;
static int private_not_delivered(const char *reason) {
    fprintf(stderr, "{\"state\":\"not-delivered\",\"reason\":\"%s\"}\n", reason);
    return 78;
}
/* Required mode accepts only ordinary canonical local-drive paths. Every
 * ancestor is checked, including .git and the binding/private-bin chain. */
static int private_path(const char *text, int directory) {
    int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text, -1, NULL, 0);
    if (count <= 3 || count >= DOOR_PRIVATE_PATH_CAP) return 0;
    wchar_t w[DOOR_PRIVATE_PATH_CAP], full[DOOR_PRIVATE_PATH_CAP], final[DOOR_PRIVATE_PATH_CAP];
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text, -1, w, count)) return 0;
    size_t len = wcslen(w);
    if (!((w[0] >= L'A' && w[0] <= L'Z') || (w[0] >= L'a' && w[0] <= L'z')) ||
        w[1] != L':' || w[2] != L'\\' || wcschr(w, L'/') || (len > 3 && w[len-1] == L'\\')) return 0;
    DWORD n = GetFullPathNameW(w, DOOR_PRIVATE_PATH_CAP, full, NULL);
    if (!n || n >= DOOR_PRIVATE_PATH_CAP || _wcsicmp(w, full)) return 0;
    wchar_t drive[4] = {w[0], L':', L'\\', 0};
    DWORD drive_attributes = GetFileAttributesW(drive);
    if (drive_attributes == INVALID_FILE_ATTRIBUTES ||
        !(drive_attributes & FILE_ATTRIBUTE_DIRECTORY) || (drive_attributes & FILE_ATTRIBUTE_REPARSE_POINT)) return 0;
    for (size_t i = 3; i <= len; i++) {
        if (i != len && w[i] != L'\\') continue;
        wchar_t saved = w[i]; w[i] = 0;
        DWORD attributes = GetFileAttributesW(w);
        w[i] = saved;
        if (attributes == INVALID_FILE_ATTRIBUTES || (attributes & FILE_ATTRIBUTE_REPARSE_POINT)) return 0;
        if (i < len && !(attributes & FILE_ATTRIBUTE_DIRECTORY)) return 0;
        if (i == len && (!!(attributes & FILE_ATTRIBUTE_DIRECTORY) != !!directory)) return 0;
    }
    HANDLE h = CreateFileW(w, FILE_READ_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                          NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    if (h == INVALID_HANDLE_VALUE) return 0;
    n = GetFinalPathNameByHandleW(h, final, DOOR_PRIVATE_PATH_CAP, FILE_NAME_NORMALIZED);
    CloseHandle(h);
    if (!n || n >= DOOR_PRIVATE_PATH_CAP) return 0;
    const wchar_t *canonical = wcsncmp(final, L"\\\\?\\", 4) == 0 ? final + 4 : final;
    return _wcsicmp(w, canonical) == 0;
}
static int private_file(const wchar_t *path, char **data, size_t *length) {
    HANDLE h = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return 0;
    LARGE_INTEGER size;
    if (!GetFileSizeEx(h, &size) || size.QuadPart <= 0 || size.QuadPart > 65536) { CloseHandle(h); return 0; }
    *length = (size_t)size.QuadPart;
    *data = (char *)malloc(*length + 1);
    DWORD got = 0;
    int ok = *data && ReadFile(h, *data, (DWORD)*length, &got, NULL) && got == *length;
    CloseHandle(h);
    if (!ok) { free(*data); *data = NULL; return 0; }
    (*data)[*length] = 0;
    return 1;
}
static int private_load(void) {
    wchar_t own[MAX_PATH * 2], path[MAX_PATH * 2];
    if (!get_own_directory(own, MAX_PATH * 2)) return 0;
    if (swprintf(path, MAX_PATH * 2, L"%sdoor.private.json", own) < 0) return 0;
    char *data = NULL; size_t length = 0;
    if (!private_file(path, &data, &length)) return 0;
    int ok = door_parse_private_binding(data, length, &g_private);
    free(data);
    if (!ok || !private_path(g_private.engine_root, 1) || !private_path(g_private.settings_home, 1) ||
        !private_path(g_private.repo_root, 1) || !private_path(g_private.bindings_path, 0)) return 0;
    wchar_t cwd[DOOR_PRIVATE_PATH_CAP];
    DWORD cwd_n = GetCurrentDirectoryW(DOOR_PRIVATE_PATH_CAP, cwd);
    int cwd_bytes = 0;
    char *cwd_u8 = cwd_n && cwd_n < DOOR_PRIVATE_PATH_CAP ? wide_to_utf8(cwd, &cwd_bytes) : NULL;
    size_t repo_n = strlen(g_private.repo_root);
    int cwd_ok = cwd_u8 && private_path(cwd_u8, 1) &&
        _strnicmp(cwd_u8, g_private.repo_root, repo_n) == 0 &&
        (cwd_u8[repo_n] == 0 || cwd_u8[repo_n] == '\\');
    free(cwd_u8);
    if (!cwd_ok) return 0;
    int count; char *own_json = wide_to_utf8(path, &count);
    ok = own_json && private_path(own_json, 0); free(own_json);
    if (!ok) return 0;
    char expected[DOOR_PRIVATE_PATH_CAP];
    int n = snprintf(expected, sizeof expected, "%s\\.git\\coordinator-sessions\\workflow-fires\\headless\\%s\\worker-bindings.json",
                     g_private.repo_root, g_private.fire_id);
    if (n < 0 || (size_t)n >= sizeof expected || strcmp(expected, g_private.bindings_path)) return 0;
    n = snprintf(expected, sizeof expected, "%s\\.git\\coordinator-sessions\\workflow-fires\\headless\\%s\\private-bin",
                 g_private.repo_root, g_private.fire_id);
    if (n < 0 || (size_t)n >= sizeof expected || !private_path(expected, 1)) return 0;
    wchar_t *expected_w = utf8_to_wide(expected);
    size_t own_len = wcslen(own);
    if (own_len && own[own_len-1] == L'\\') own[--own_len] = 0;
    ok = expected_w && _wcsicmp(expected_w, own) == 0; free(expected_w);
    if (!ok) return 0;
    /* The adjacent root is mandatory. Env overrides and registry ladders are
     * never candidates for a REQUIRED binary. */
    if (swprintf(path, MAX_PATH * 2, L"%s\\door.engine-root.txt", own) < 0 || !private_file(path, &data, &length)) return 0;
    if (memchr(data, 0, length)) { free(data); return 0; }
    length = trim_sidecar_trailing(data, length); data[length] = 0;
    ok = length == strlen(g_private.engine_root) && strcmp(data, g_private.engine_root) == 0; free(data);
    char *sidecar_u8 = wide_to_utf8(path, &count);
    ok = ok && sidecar_u8 && private_path(sidecar_u8, 0); free(sidecar_u8);
    wchar_t *engine = utf8_to_wide(g_private.engine_root);
    ok = ok && engine && is_valid_engine_root_w(engine); free(engine);
    return ok;
}
static int private_server(HANDLE pipe) {
    ULONG pid = 0;
    if (!GetNamedPipeServerProcessId(pipe, &pid) || pid != g_private.server_pid) return 0;
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, pid);
    if (!process) return 0;
    FILETIME created = {0}, exited, kernel, user;
    int ok = GetProcessTimes(process, &created, &exited, &kernel, &user) &&
             WaitForSingleObject(process, 0) == WAIT_TIMEOUT;
    uint64_t raw = ((uint64_t)created.dwHighDateTime << 32) | created.dwLowDateTime;
    CloseHandle(process);
    return ok && raw == g_private.server_creation_time_ft;
}
#endif

/* The engine token, clone hash and pipe name of the engine at `engine_root_w`; 0 when the stamp
 * cannot be read.
 * invariant: mirrors skew.compute_client_token -- the token hashes `_engine_source_head`; the
 * `_engine_stamp` presence probe stays in is_valid_engine_root_w. */
static int door_engine_address_w(const wchar_t *engine_root_w, const char *engine_root_u8,
                                 size_t engine_root_u8_len, const wchar_t *sid_w,
                                 char engine_token[17], char clone_hash[17], wchar_t pipe_name[512]) {
    wchar_t stamp_path[MAX_PATH * 2];
    if (swprintf(stamp_path, MAX_PATH * 2, L"%s\\coordinator_core\\_engine_source_head",
                 engine_root_w) < 0) {
        return 0;
    }
    door_enter_leg("stamp-read");
    HANDLE stamp_h = CreateFileW(stamp_path, GENERIC_READ, FILE_SHARE_READ, NULL,
                                 OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (stamp_h == INVALID_HANDLE_VALUE) return 0;
    LARGE_INTEGER stamp_size;
    if (!GetFileSizeEx(stamp_h, &stamp_size) || stamp_size.QuadPart <= 0 ||
        stamp_size.QuadPart > (1 << 20)) {
        CloseHandle(stamp_h);
        return 0;
    }
    size_t stamp_len = (size_t)stamp_size.QuadPart;
    unsigned char *stamp_bytes = (unsigned char *)malloc(stamp_len);
    DWORD stamp_read = 0;
    BOOL stamp_ok = stamp_bytes && ReadFile(stamp_h, stamp_bytes, (DWORD)stamp_len, &stamp_read, NULL);
    CloseHandle(stamp_h);
    buf_t token_input;
    if (!stamp_ok || stamp_read != stamp_len || !buf_init(&token_input, stamp_len + 16) ||
        !buf_append_cstr(&token_input, "engine-stamp:") ||
        !buf_append(&token_input, (const char *)stamp_bytes, stamp_len)) {
        free(stamp_bytes);
        return 0;
    }
    free(stamp_bytes);
    sha1_hex16((const unsigned char *)token_input.data, token_input.len, engine_token);
    free(token_input.data);
    sha1_hex16((const unsigned char *)engine_root_u8, engine_root_u8_len, clone_hash);
    memcpy(g_clone_hash, clone_hash, sizeof g_clone_hash);
    return swprintf(pipe_name, 512, L"\\\\.\\pipe\\coordinator-core.%s.%hs.%hs",
                    sid_w, clone_hash, engine_token) >= 0;
}

#define DOOR_WHEN_APPLIES_PREFIX_W L"--when-applies="

#if !DOOR_PRIVATE_REQUIRED
#define DOOR_PATH_LIMIT_W 248

static int door_missing_error(DWORD e) { return e == ERROR_FILE_NOT_FOUND || e == ERROR_PATH_NOT_FOUND; }

/* The door_files_t callbacks. A path near MAX_PATH reads as missing when it exists, so it is doubt. */
static int door_file_kind(const char *path) {
    wchar_t *w = utf8_to_wide(path);
    if (!w) return -1;
    int r = -1;
    if (wcslen(w) < DOOR_PATH_LIMIT_W) {
        DWORD attrs = GetFileAttributesW(w);
        if (attrs != INVALID_FILE_ATTRIBUTES) r = (attrs & FILE_ATTRIBUTE_DIRECTORY) ? 2 : 1;
        else if (door_missing_error(GetLastError())) r = 0;
    }
    free(w);
    return r;
}

static int door_file_read(const char *path, size_t cap, buf_t *out) {
    wchar_t *w = utf8_to_wide(path);
    if (!w) return 0;
    HANDLE h = CreateFileW(w, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL,
                           OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    free(w);
    if (h == INVALID_HANDLE_VALUE) return 0;
    int ok = GetFileType(h) == FILE_TYPE_DISK;
    char chunk[4096];
    DWORD got = 0;
    while (ok) {
        if (!ReadFile(h, chunk, sizeof chunk, &got, NULL)) ok = 0;
        else if (!got) break;
        else ok = out->len + got <= cap && buf_append(out, chunk, got);
    }
    CloseHandle(h);
    return ok;
}

static int door_file_find(const char *dir, const char *pattern) {
    buf_t q;
    if (!buf_init(&q, 256)) return -1;
    size_t dn = strlen(dir);
    int joined = buf_append_cstr(&q, dir) &&
                 ((dn && (dir[dn - 1] == '\\' || dir[dn - 1] == '/')) || buf_append_cstr(&q, "\\")) &&
                 buf_append_cstr(&q, pattern) && buf_append(&q, "", 1);
    wchar_t *w = joined ? utf8_to_wide(q.data) : NULL;
    free(q.data);
    if (!w) return -1;
    int r = -1;
    if (wcslen(w) < DOOR_PATH_LIMIT_W) {
        WIN32_FIND_DATAW found;
        HANDLE h = FindFirstFileW(w, &found);
        if (h != INVALID_HANDLE_VALUE) {
            FindClose(h);
            r = 1;
        } else if (GetLastError() == ERROR_FILE_NOT_FOUND) {
            r = 0;
        }
    }
    free(w);
    return r;
}

static const door_files_t door_files = { door_file_kind, door_file_read, door_file_find };

/* CLAUDE_PROJECT_DIR as UTF-8, NULL when unset or empty; a value that cannot be read is "?", which
 * door_core.c treats as doubt. The result is never freed: one call per process. */
static const char *door_project_dir(void) {
    static wchar_t value[4096];
    DWORD n = GetEnvironmentVariableW(L"CLAUDE_PROJECT_DIR", value, 4096);
    if (n == 0) return NULL;
    char *u8 = n < 4096 ? wide_to_utf8(value, NULL) : NULL;
    return u8 ? u8 : "?";
}

/* `--when-applies=<legs> -- <command> [args]`: starts the command with the original stdin bytes only when
 * door_when_applies says a named leg could apply. Resolves no engine root and never dials the pipe. Returns
 * the command's exit code, 0 for a skipped payload, 1 for a malformed argv. The twin of door_posix.c's
 * door_when_applies_main. */
static int door_when_applies_main(int argc, wchar_t **wargv) {
    if (argc < 4 || wcscmp(wargv[2], L"--") != 0) {
        fputs("coordinator-door: --when-applies needs `-- <command>` after it\n", stderr);
        return 1;
    }
    int legs_len = 0;
    char *legs = wide_to_utf8(wargv[1] + (sizeof(DOOR_WHEN_APPLIES_PREFIX_W) / sizeof(wchar_t)) - 1, &legs_len);

    buf_t payload;
    int have_buf = buf_init(&payload, 4096);
    int complete = have_buf && legs != NULL;
    int at_eof = 0;
    char chunk[8192];
    while (have_buf && payload.len < DOOR_STDIN_MAX_BYTES) {
        long n = door_stdin_read_chunk(NULL, chunk, sizeof chunk);
        if (n < 0) { complete = 0; break; }
        if (n == 0) { at_eof = 1; break; }
        if (!buf_append(&payload, chunk, (size_t)n)) { complete = 0; break; }
    }
    if (!at_eof) complete = 0;

    if (complete && !door_when_applies_with(legs, payload.data, payload.len, door_project_dir(), &door_files)) {
        free(payload.data);
        free(legs);
        return 0;
    }
    free(legs);
    if (have_buf) {
        g_hook_payload = payload.data;
        g_hook_payload_len = payload.len;
        g_submission_kind = door_submission_kind(payload.data, payload.len);
    }

    buf_t cmd_u8;
    if (!buf_init(&cmd_u8, 512)) return emit_hook_pass_loudly("coordinator-door: the --when-applies command could not be started");
    for (int i = 3; i < argc; i++) {
        if ((i > 3 && !buf_append(&cmd_u8, " ", 1)) || !quote_arg_w(&cmd_u8, wargv[i])) {
            free(cmd_u8.data);
            return emit_hook_pass_loudly("coordinator-door: the --when-applies command could not be started");
        }
    }
    wchar_t *cmdline_w = buf_append(&cmd_u8, "", 1) ? utf8_to_wide(cmd_u8.data) : NULL;
    free(cmd_u8.data);
    if (!cmdline_w) return emit_hook_pass_loudly("coordinator-door: the --when-applies command could not be started");

    SECURITY_ATTRIBUTES sa;
    ZeroMemory(&sa, sizeof(sa));
    sa.nLength = sizeof(sa);
    sa.bInheritHandle = TRUE;
    HANDLE in_r = NULL, in_w = NULL;
    if (!CreatePipe(&in_r, &in_w, &sa, 0)) {
        free(cmdline_w);
        return emit_hook_pass_loudly("coordinator-door: the --when-applies command could not be started");
    }
    SetHandleInformation(in_w, HANDLE_FLAG_INHERIT, 0);

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES | STARTF_FORCEOFFFEEDBACK;
    si.hStdInput = in_r;
    si.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
    si.hStdError = GetStdHandle(STD_ERROR_HANDLE);
    ZeroMemory(&pi, sizeof(pi));

    door_wd_disarm();
    BOOL spawned = CreateProcessW(NULL, cmdline_w, NULL, NULL, TRUE, CREATE_NO_WINDOW, NULL, NULL, &si, &pi);
    free(cmdline_w);
    CloseHandle(in_r);
    if (!spawned) {
        CloseHandle(in_w);
        return emit_hook_pass_loudly("coordinator-door: the --when-applies command could not be started");
    }

    int writing = 1;
    if (have_buf && payload.len > 0) writing = write_all(in_w, payload.data, payload.len);
    while (writing && !at_eof) {
        long n = door_stdin_read_chunk(NULL, chunk, sizeof chunk);
        if (n <= 0) break;
        writing = write_all(in_w, chunk, (size_t)n);
    }
    CloseHandle(in_w);

    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD exit_code = 1;
    if (!GetExitCodeProcess(pi.hProcess, &exit_code)) exit_code = 1;
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return (int)exit_code;
}
#endif

#if !DOOR_PRIVATE_REQUIRED
/* ---- hooks.foreign_hook: another plugin's script. The engine's host runs it, or this door starts it
 * itself; every path that is not a delivered answer starts it, and no other door rule answers this
 * op. The twin of door_posix.c's. */
#define DOOR_FOREIGN_HOOK_OP_W L"hooks.foreign_hook"
#define DOOR_FOREIGN_REPLY_MS 5000
#define DOOR_FOREIGN_POLL_FIRST_MS 50
#define DOOR_FOREIGN_POLL_MAX_MS 500

typedef struct {
    int argc;
    wchar_t **words;
    wchar_t *env_block; /* the caller's environment as this door received it */
    buf_t payload;      /* stdin read so far */
    int at_eof;         /* 0: more stdin is still unread */
    const char *extra;  /* bytes read after `payload` that it could not hold */
    size_t extra_len;
} door_foreign_t;

enum { DOOR_ASK_NOT_SENT, DOOR_ASK_CUT, DOOR_ASK_REPLIED };

static const wchar_t *door_foreign_script(const door_foreign_t *f) {
    if (f->argc > 2 && wcscmp(f->words[0], L"--") == 0) return f->words[2];
    return f->argc > 0 && wcscmp(f->words[0], L"--") != 0 ? f->words[0] : NULL;
}

/* 1 iff the command is `<script>` or `-- python[N[.N]] <script> [args]`. Only that form is hosted. */
static int door_foreign_plain(const door_foreign_t *f) {
    if (f->argc < 1) return 0;
    if (wcscmp(f->words[0], L"--") != 0) return f->words[0][0] != L'-';
    if (f->argc < 3 || f->words[2][0] == L'-') return 0;
    const wchar_t *base = f->words[1];
    for (const wchar_t *p = f->words[1]; *p; p++) {
        if (*p == L'/' || *p == L'\\') base = p + 1;
    }
    if (_wcsnicmp(base, L"python", 6) != 0) return 0;
    base += 6;
    while ((*base >= L'0' && *base <= L'9') || (*base == L'.' && _wcsicmp(base, L".exe") != 0)) base++;
    return *base == L'\0' || _wcsicmp(base, L".exe") == 0;
}

static int door_foreign_file_w(const wchar_t *path) {
    DWORD attributes = GetFileAttributesW(path);
    return attributes != INVALID_FILE_ATTRIBUTES && !(attributes & FILE_ATTRIBUTE_DIRECTORY);
}

/* `out` holds a program path of `len` characters, written with a separator. Completes it to a file
 * that exists, trying it as written and with each PATHEXT ending; a dot in the name does not stop the
 * endings. A name with no dot tries `.exe` first. */
static int door_foreign_complete_w(wchar_t *out, DWORD cap, size_t len) {
    wchar_t endings[1024];
    DWORD got = GetEnvironmentVariableW(L"PATHEXT", endings, 1024);
    if (got == 0 || got >= 1024) wcscpy_s(endings, 1024, L".COM;.EXE;.BAT;.CMD");
    const wchar_t *base = out;
    for (const wchar_t *p = out; *p; p++) {
        if (*p == L'/' || *p == L'\\') base = p + 1;
    }
    if (!wcschr(base, L'.') && len + 5 <= cap) {
        wcscpy_s(out + len, cap - len, L".exe");
        if (door_foreign_file_w(out)) return 1;
        out[len] = L'\0';
    }
    if (door_foreign_file_w(out)) return 1;
    for (const wchar_t *e = endings; *e;) {
        size_t elen = wcscspn(e, L";");
        if (elen && len + elen < cap) {
            wmemcpy(out + len, e, elen);
            out[len + elen] = L'\0';
            if (door_foreign_file_w(out)) return 1;
        }
        e += elen + (e[elen] ? 1 : 0);
    }
    out[len] = L'\0';
    return 0;
}

/* A bare command name, looked up on PATH only, as the shell that runs a hook does: never the working
 * directory or this door's folder. Each folder is tried for the name as written and with `.exe` only,
 * so a `.cmd` or `.bat` never wins over a program the hook's shell would run. `*is_script` is set for
 * an extensionless shim. */
static int door_foreign_which_w(const wchar_t *name, wchar_t *out, DWORD cap, int *is_script) {
    DWORD need = GetEnvironmentVariableW(L"PATH", NULL, 0);
    wchar_t *path = need ? (wchar_t *)malloc((size_t)need * sizeof(wchar_t)) : NULL;
    int found = 0;
    *is_script = 0;
    if (path && GetEnvironmentVariableW(L"PATH", path, need) < need) {
        for (const wchar_t *dir = path; *dir && !found;) {
            const wchar_t *end = wcschr(dir, L';');
            size_t len = end ? (size_t)(end - dir) : wcslen(dir);
            const wchar_t *d = dir;
            size_t dlen = len;
            if (dlen >= 2 && d[0] == L'"' && d[dlen - 1] == L'"') { d++; dlen -= 2; }
            if (dlen > 0 && dlen < cap) {
                int w = swprintf(out, cap, L"%.*s\\%s", (int)dlen, d, name);
                int dotted = wcschr(name, L'.') != NULL;
                for (int i = 0; w > 0 && i < 2 && !found; i++) {
                    int exe = dotted ? i == 1 : i == 0;
                    out[w] = L'\0';
                    if (exe && ((DWORD)w + 5 > cap || wcscpy_s(out + w, cap - w, L".exe"))) continue;
                    if (!door_foreign_file_w(out)) continue;
                    found = 1;
                    *is_script = !exe && !dotted;
                }
            }
            dir += len + (end ? 1 : 0);
        }
    }
    free(path);
    return found;
}

/* `python3`, else `python`, from PATH, passing over the Windows store stubs. */
static int door_foreign_interpreter_w(wchar_t *out, DWORD cap) {
    static const wchar_t *const names[] = { L"python3.exe", L"python.exe" };
    DWORD need = GetEnvironmentVariableW(L"PATH", NULL, 0);
    wchar_t *path = need ? (wchar_t *)malloc((size_t)need * sizeof(wchar_t)) : NULL;
    int found = 0;
    if (path && GetEnvironmentVariableW(L"PATH", path, need) < need) {
        for (int n = 0; n < 2 && !found; n++) {
            for (const wchar_t *dir = path; *dir && !found;) {
                const wchar_t *end = wcschr(dir, L';');
                size_t len = end ? (size_t)(end - dir) : wcslen(dir);
                const wchar_t *d = dir;
                size_t dlen = len;
                if (dlen >= 2 && d[0] == L'"' && d[dlen - 1] == L'"') { d++; dlen -= 2; }
                if (dlen > 0 && dlen < cap &&
                    swprintf(out, cap, L"%.*s\\%s", (int)dlen, d, names[n]) > 0 &&
                    !wcsstr(out, L"\\WindowsApps\\") &&
                    GetFileAttributesW(out) != INVALID_FILE_ATTRIBUTES) {
                    found = 1;
                }
                dir += len + (end ? 1 : 0);
            }
        }
    }
    free(path);
    return found;
}

/* A file holding the rest of the caller's stdin, for when no pipe can be made. */
static HANDLE door_foreign_stdin_file(door_foreign_t *f, SECURITY_ATTRIBUTES *sa) {
    wchar_t dir[MAX_PATH + 1], path[MAX_PATH + 1];
    if (!GetTempPathW(MAX_PATH, dir) || !GetTempFileNameW(dir, L"cfh", 0, path)) return INVALID_HANDLE_VALUE;
    HANDLE h = CreateFileW(path, GENERIC_READ | GENERIC_WRITE,
                           FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, sa, CREATE_ALWAYS,
                           FILE_ATTRIBUTE_TEMPORARY | FILE_FLAG_DELETE_ON_CLOSE, NULL);
    if (h == INVALID_HANDLE_VALUE) return h;
    int ok = write_all(h, f->payload.data, f->payload.len) && write_all(h, f->extra, f->extra_len);
    char chunk[8192];
    while (ok && !f->at_eof) {
        long n = door_stdin_read_chunk(NULL, chunk, sizeof chunk);
        if (n <= 0) break;
        ok = write_all(h, chunk, (size_t)n);
    }
    SetFilePointer(h, 0, NULL, FILE_BEGIN);
    return h;
}

/* Starts the registration's command as written, with the caller's stdin, environment, working
 * directory and streams, and returns its exit code. A missing script ends as the interpreter ends
 * it. No job object and no time limit: what the hook leaves running stays running, and the harness
 * stops the hook at the registration's timeout. */
static int door_foreign_start(door_foreign_t *f) {
    door_wd_disarm();
    int first = f->argc > 0 && wcscmp(f->words[0], L"--") == 0;
    if (f->argc <= first) {
        fputs("coordinator-door: hooks.foreign_hook needs a script\n", stderr);
        return 1;
    }
    const wchar_t *named = f->words[first];

    buf_t cmd;
    int ok = buf_init(&cmd, 512);
    wchar_t found[MAX_PATH * 4], shell[MAX_PATH * 4];
    if (!first) {
        const wchar_t *exe = door_foreign_interpreter_w(found, MAX_PATH * 4) ? found : python_exe_w();
        ok = ok && quote_arg_w(&cmd, exe) && buf_append(&cmd, " ", 1) && quote_arg_w(&cmd, f->words[0]);
    } else {
        const wchar_t *exe = named;
        if (wcschr(named, L'\\') || wcschr(named, L'/') || wcschr(named, L':')) {
            int w = swprintf(found, MAX_PATH * 4, L"%s", named);
            if (w > 0 && door_foreign_complete_w(found, MAX_PATH * 4, (size_t)w)) exe = found;
        } else {
            int is_script = 0, unused = 0;
            if (!door_foreign_which_w(named, found, MAX_PATH * 4, &is_script)) {
                fwprintf(stderr, L"coordinator-door: %s: command not found\n", named);
                return 127;
            }
            exe = found;
            if (is_script) {
                DWORD got = GetEnvironmentVariableW(L"CLAUDE_CODE_GIT_BASH_PATH", shell, MAX_PATH * 4);
                if ((got == 0 || got >= MAX_PATH * 4) &&
                    !door_foreign_which_w(L"bash", shell, MAX_PATH * 4, &unused)) {
                    fwprintf(stderr, L"coordinator-door: %s: no shell to run it\n", named);
                    return 127;
                }
                ok = ok && quote_arg_w(&cmd, shell) && buf_append(&cmd, " ", 1);
            }
        }
        ok = ok && quote_arg_w(&cmd, exe);
        for (int i = 2; i < f->argc && ok; i++) {
            ok = buf_append(&cmd, " ", 1) && quote_arg_w(&cmd, f->words[i]);
        }
    }
    wchar_t *cmdline = ok && buf_append(&cmd, "", 1) ? utf8_to_wide(cmd.data) : NULL;

    HANDLE in_r = NULL, in_w = NULL;
    SECURITY_ATTRIBUTES sa;
    ZeroMemory(&sa, sizeof(sa));
    sa.nLength = sizeof(sa);
    sa.bInheritHandle = TRUE;
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    ZeroMemory(&pi, sizeof(pi));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES | STARTF_FORCEOFFFEEDBACK;
    si.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
    si.hStdError = GetStdHandle(STD_ERROR_HANDLE);

    if (CreatePipe(&in_r, &in_w, &sa, 0)) {
        SetHandleInformation(in_w, HANDLE_FLAG_INHERIT, 0);
    } else {
        in_w = NULL;
        in_r = door_foreign_stdin_file(f, &sa);
    }
    si.hStdInput = in_r != INVALID_HANDLE_VALUE ? in_r : GetStdHandle(STD_INPUT_HANDLE);
    BOOL spawned = cmdline &&
        CreateProcessW(NULL, cmdline, NULL, NULL, TRUE, CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT,
                       f->env_block, NULL, &si, &pi);
    if (in_r != INVALID_HANDLE_VALUE) CloseHandle(in_r);
    free(cmdline);
    if (!spawned) {
        if (in_w) CloseHandle(in_w);
        fwprintf(stderr, L"coordinator-door: hook %s could not be started\n", named);
        return 127;
    }

    if (in_w) {
        int writing = write_all(in_w, f->payload.data, f->payload.len) &&
                      write_all(in_w, f->extra, f->extra_len);
        char chunk[8192];
        while (writing && !f->at_eof) {
            long n = door_stdin_read_chunk(NULL, chunk, sizeof chunk);
            if (n <= 0) break;
            writing = write_all(in_w, chunk, (size_t)n);
        }
        CloseHandle(in_w);
    }

    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD exit_code = 1;
    if (!GetExitCodeProcess(pi.hProcess, &exit_code)) exit_code = 1;
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return (int)exit_code;
}

/* The request: the ticket, the command words and the caller's whole environment, for this op only. */
static int door_foreign_request(const door_foreign_t *f, const char *ticket, const char *engine_token,
                                buf_t *req) {
    int ok = buf_init(req, 8192) &&
        buf_append_cstr(req, "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"hooks.foreign_hook\",\"params\":{\"ticket\":\"") &&
        buf_append_cstr(req, ticket) && buf_append_cstr(req, "\",\"words\":[");
    for (int i = 0; i < f->argc && ok; i++) {
        int len = 0;
        char *u8 = wide_to_utf8(f->words[i], &len);
        ok = u8 && buf_append_cstr(req, i ? ",\"" : "\"") &&
             buf_append_json_escaped(req, u8, (size_t)len) && buf_append_cstr(req, "\"");
        free(u8);
    }

    buf_t pairs;
    ok = ok && buf_init(&pairs, 4096);
    for (const wchar_t *entry = f->env_block; ok && *entry; entry += wcslen(entry) + 1) {
        const wchar_t *eq = wcschr(entry + 1, L'=');
        if (entry[0] == L'=' || eq == NULL) continue;
        size_t name_len = (size_t)(eq - entry);
        wchar_t *name = (wchar_t *)malloc((name_len + 1) * sizeof(wchar_t));
        if (!name) { ok = 0; break; }
        wmemcpy(name, entry, name_len);
        name[name_len] = L'\0';
        ok = env_pair_append_w(&pairs, name, eq + 1);
        free(name);
    }
    ok = ok && buf_append_cstr(req, "],\"env\":{") && buf_append(req, pairs.data, pairs.len) &&
         buf_append_cstr(req, "},\"cwd\":\"");

    wchar_t cwd_w[MAX_PATH * 2];
    DWORD cwd_len = GetCurrentDirectoryW(MAX_PATH * 2, cwd_w);
    int cwd_u8_len = 0;
    char *cwd_u8 = cwd_len > 0 && cwd_len < MAX_PATH * 2 ? wide_to_utf8(cwd_w, &cwd_u8_len) : NULL;
    ok = ok && cwd_u8 && buf_append_json_escaped(req, cwd_u8, (size_t)cwd_u8_len) &&
         buf_append_cstr(req, "\",\"stdin\":\"") &&
         buf_append_json_escaped(req, f->payload.data, f->payload.len) &&
         buf_append_cstr(req, "\"},\"_engine_token\":\"") && buf_append_cstr(req, engine_token) &&
         buf_append_cstr(req, "\"");
    free(cwd_u8);

    wchar_t home[MAX_PATH * 2];
    DWORD home_len = GetEnvironmentVariableW(L"COORDINATOR_SETTINGS_HOME", home, MAX_PATH * 2);
    if (ok && home_len > 0 && home_len < MAX_PATH * 2) {
        buf_t claim;
        ok = buf_init(&claim, 256) && env_pair_append_w(&claim, L"COORDINATOR_SETTINGS_HOME", home) &&
             buf_append_cstr(req, ",\"_env\":{") && buf_append(req, claim.data, claim.len) &&
             buf_append_cstr(req, "}");
    }
    char tail[64];
    snprintf(tail, sizeof tail, ",\"_caller\":{\"pid\":\"%lu\"}}\n", (unsigned long)GetCurrentProcessId());
    return ok && buf_append_cstr(req, tail);
}

/* One request on its own connection. `*connect_err` is set when nothing was sent. */
static int door_foreign_ask(const wchar_t *pipe_name, const buf_t *req, buf_t *resp, DWORD *connect_err) {
    *connect_err = 0;
    door_wd_arm(door_wd_seconds("COORDINATOR_DOOR_TEST_CALL_S", DOOR_CALL_DEADLINE_S));
    door_enter_leg("connect");
    HANDLE pipe = CreateFileW(pipe_name, GENERIC_READ | GENERIC_WRITE, 0, NULL,
                              OPEN_EXISTING, FILE_FLAG_OVERLAPPED, NULL);
    if (pipe == INVALID_HANDLE_VALUE) {
        *connect_err = GetLastError();
        return DOOR_ASK_NOT_SENT;
    }
    HANDLE event = CreateEventW(NULL, TRUE, FALSE, NULL);
    door_enter_leg("deliver");
    if (!event || !write_frame_bounded(pipe, event, req->data, req->len)) {
        if (event) CloseHandle(event);
        CloseHandle(pipe);
        return DOOR_ASK_NOT_SENT;
    }
    door_enter_leg("read");
    int outcome = DOOR_ASK_CUT;
    ULONGLONG started = GetTickCount64();
    resp->len = 0;
    for (;;) {
        DWORD budget = remaining_ms(started, DOOR_FOREIGN_REPLY_MS);
        if (budget == 0 || resp->len > (16u << 20)) break;
        char chunk[4096];
        DWORD got = 0;
        OVERLAPPED ov;
        ZeroMemory(&ov, sizeof(ov));
        ov.hEvent = event;
        ResetEvent(event);
        BOOL ok = ReadFile(pipe, chunk, sizeof(chunk), NULL, &ov);
        DWORD err = GetLastError();
        int state = await_overlapped(pipe, &ov, ok, err, budget, &got);
        if (got > 0 && !buf_append(resp, chunk, got)) break;
        if (got > 0 && memchr(chunk, '\n', got) != NULL) { outcome = DOOR_ASK_REPLIED; break; }
        if (state != 1 || got == 0) break;
    }
    CloseHandle(event);
    CloseHandle(pipe);
    return outcome;
}

static int door_foreign_lost(const door_foreign_t *f) {
    const wchar_t *script = door_foreign_script(f);
    fwprintf(stderr, L"coordinator-door: hook %s gave no verdict: its host was lost\n",
             script ? script : L"(none)");
    return 1;
}

static int door_foreign_hook_main(int argc, wchar_t **words) {
    door_foreign_t f;
    ZeroMemory(&f, sizeof f);
    f.argc = argc;
    f.words = words;
    f.env_block = GetEnvironmentStringsW();
    if (!buf_init(&f.payload, 4096)) return door_foreign_start(&f); /* no env block: inherited */
    door_enter_leg("stdin");
    char chunk[8192];
    while (f.payload.len <= DOOR_STDIN_MAX_BYTES) {
        long n = door_stdin_read_chunk(NULL, chunk, sizeof chunk);
        if (n < 0) break;
        if (n == 0) { f.at_eof = 1; break; }
        if (!buf_append(&f.payload, chunk, (size_t)n)) {
            f.extra = chunk;
            f.extra_len = (size_t)n;
            return door_foreign_start(&f);
        }
    }
    /* invariant: only a registration declared --advisory reaches a host. A host can be lost after
     * the script started, which a direct run cannot, so a hook that may block is started here. */
    if (!g_door_advisory || !door_foreign_plain(&f) || !f.at_eof || f.payload.len > DOOR_STDIN_MAX_BYTES || argc < 1 ||
        door_env_warm_is_falsy()) {
        return door_foreign_start(&f);
    }

    resolve_own_basename();
    door_enter_leg("root-resolve");
    wchar_t *root_w = NULL;
    char *root_u8 = NULL;
    size_t root_u8_len = 0;
    if (!resolve_engine_root(&root_w, &root_u8, &root_u8_len)) {
        return door_foreign_start(&f);
    }
    wchar_t *sid_w = owner_sid_w();
    char engine_token[17], clone_hash[17];
    wchar_t pipe_name[512];
    if (!sid_w || !door_engine_address_w(root_w, root_u8, root_u8_len, sid_w,
                                         engine_token, clone_hash, pipe_name)) {
        return door_foreign_start(&f);
    }
    free(sid_w);

    LARGE_INTEGER counter;
    QueryPerformanceCounter(&counter);
    char ticket[33];
    snprintf(ticket, sizeof ticket, "%08lx%08lx%016llx", (unsigned long)GetCurrentProcessId(),
             (unsigned long)GetTickCount(), (unsigned long long)counter.QuadPart);
    buf_t req, resp;
    if (!door_foreign_request(&f, ticket, engine_token, &req) || !buf_init(&resp, 4096)) {
        return door_foreign_start(&f);
    }

    int may_have_started = 0, cut = 0;
    DWORD pause = DOOR_FOREIGN_POLL_FIRST_MS;
    for (;;) {
        DWORD connect_err = 0;
        int sent = door_foreign_ask(pipe_name, &req, &resp, &connect_err);
        if (sent == DOOR_ASK_NOT_SENT) {
            if (!may_have_started) {
                if (connect_err == ERROR_FILE_NOT_FOUND) door_maybe_spawn_server(root_w, clone_hash);
                return door_foreign_start(&f);
            }
            if (connect_err != ERROR_PIPE_BUSY) return door_foreign_lost(&f);
        } else if (sent == DOOR_ASK_CUT) {
            if (cut++) return door_foreign_lost(&f);
            may_have_started = 1;
            continue;
        } else {
            char *nl = (char *)memchr(resp.data, '\n', resp.len);
            result_fields_t rf;
            int have_error = 0;
            long code = 0;
            if (parse_response_envelope(resp.data, nl ? (size_t)(nl - resp.data) : resp.len, &rf,
                                        &have_error, &code)) {
                if (strcmp(rf.state, "done") == 0) {
                    door_wd_disarm();
                    write_all(GetStdHandle(STD_OUTPUT_HANDLE), rf.stdout_buf.data, rf.stdout_buf.len);
                    write_all(GetStdHandle(STD_ERROR_HANDLE), rf.stderr_buf.data, rf.stderr_buf.len);
                    return (int)rf.exit_code;
                }
                int not_started = strcmp(rf.state, "not_started") == 0;
                int running = strcmp(rf.state, "running") == 0;
                int held = strcmp(rf.state, "held") == 0; /* busy engine: this ask ran nothing */
                free(rf.stdout_buf.data);
                free(rf.stderr_buf.data);
                if (not_started || (held && !may_have_started)) return door_foreign_start(&f);
                if (!running && !held) return door_foreign_lost(&f);
                may_have_started = 1;
                cut = 0;
            } else {
                free(rf.stdout_buf.data);
                free(rf.stderr_buf.data);
                if (have_error && is_provably_undispatched(code)) {
                    return may_have_started ? door_foreign_lost(&f) : door_foreign_start(&f);
                }
                if (cut++) return door_foreign_lost(&f);
                may_have_started = 1;
                continue;
            }
        }
        door_wd_disarm();
        Sleep(pause);
        pause = pause * 2 > DOOR_FOREIGN_POLL_MAX_MS ? DOOR_FOREIGN_POLL_MAX_MS : pause * 2;
    }
}
#endif

int main(void) {
    door_enter_leg("start");
    door_wd_arm(door_wd_seconds("COORDINATOR_DOOR_TEST_CALL_S", DOOR_CALL_DEADLINE_S));
#ifdef DOOR_WINDOWLESS
    /* A GUI-subsystem process shows the AppStarting cursor until it first
     * touches its message queue; this peek creates the queue and ends the
     * feedback at once. */
    MSG door_pump_msg;
    PeekMessageW(&door_pump_msg, NULL, 0, 0, PM_NOREMOVE);
#endif
#if DOOR_PRIVATE_REQUIRED
    if (!private_load()) return private_not_delivered("invalid required private binding or protected path");
    wchar_t *private_settings = utf8_to_wide(g_private.settings_home);
    if (!private_settings || !SetEnvironmentVariableW(L"COORDINATOR_SETTINGS_HOME", private_settings)) {
        free(private_settings); return private_not_delivered("required settings profile unavailable");
    }
    free(private_settings);
#endif
    int argc = 0;
    wchar_t **wargv = CommandLineToArgvW(GetCommandLineW(), &argc);

    
    int flag_stdin_hook = 0;
    door_take_flags_w(&argc, wargv, &flag_stdin_hook, &g_door_advisory);
    g_door_hook_mode = flag_stdin_hook || door_stdin_mode_is_hook();
    g_call_started_ticks = GetTickCount64();

    if (wargv && argc >= 2 &&
        wcsncmp(wargv[1], DOOR_WHEN_APPLIES_PREFIX_W, (sizeof(DOOR_WHEN_APPLIES_PREFIX_W) / sizeof(wchar_t)) - 1) == 0) {
#if DOOR_PRIVATE_REQUIRED
        LocalFree(wargv);
        return private_not_delivered("--when-applies is not served by a required-private door");
#else
        int when_rc = door_when_applies_main(argc, wargv);
        LocalFree(wargv);
        return when_rc;
#endif
    }


#if !DOOR_PRIVATE_REQUIRED
    if (g_door_hook_mode && wargv && argc >= 2 && wcscmp(wargv[1], DOOR_FOREIGN_HOOK_OP_W) == 0) {
        int foreign_rc = door_foreign_hook_main(argc - 2, wargv + 2);
        LocalFree(wargv);
        return foreign_rc;
    }
#endif

    buf_t stdin_payload;
    int have_stdin_payload = 0;
    if (g_door_hook_mode) {
        door_enter_leg("stdin");
        if (!buf_init(&stdin_payload, 4096)) {
            LocalFree(wargv);
            return emit_hook_deny("coordinator-door: out of memory reading stdin");
        }
        door_stdin_status_t stdin_status = door_drain_stdin_bounded(
            door_stdin_read_chunk, NULL, &stdin_payload, DOOR_STDIN_MAX_BYTES);
        if (stdin_status != DOOR_STDIN_READ_OK) {
            free(stdin_payload.data);
            LocalFree(wargv);
            return emit_hook_deny(
                stdin_status == DOOR_STDIN_READ_TOO_LARGE
                    ? "coordinator-door: stdin payload exceeded the bound; refusing"
                    : "coordinator-door: stdin read failed; refusing");
        }
        have_stdin_payload = 1;
        g_hook_payload = stdin_payload.data;
        g_hook_payload_len = stdin_payload.len;
        g_submission_kind = door_submission_kind(stdin_payload.data, stdin_payload.len);
    }
    /* From here to the request-build site further below, every pre-delivery
     * fall-through call site frees its own intermediate allocations but not
     * `stdin_payload.data` -- if one of them fires while `have_stdin_payload`
     * is still set, those bytes (at most `DOOR_STDIN_MAX_BYTES`, one
     * allocation) are reclaimed by the process exit that immediately
     * follows every one of those returns, not leaked across calls. */

    if (!wargv) {
        if (have_stdin_payload) free(stdin_payload.data);
        return fall_through(1, NULL, NULL);
    }

    if (g_door_hook_mode && argc >= 2) {
        size_t n = 0;
        for (const wchar_t *w = wargv[1]; *w && n < sizeof g_hook_op - 1; w++) {
            g_hook_op[n++] = (*w > 31 && *w < 127 && *w != '"' && *w != '\\') ? (char)*w : '?';
        }
        g_hook_op[n] = '\0';
    }
    /* A protected delete is still judged below: retiring an op must not drop that refusal. */
    char retired_reason[640];
    if (g_door_hook_mode && g_submission_kind == DOOR_SUBMISSION_NONE && door_hook_op_is_retired(g_hook_op) &&
        !(g_hook_payload && door_protected_delete_verdict(g_hook_payload, g_hook_payload_len, retired_reason,
                                                          sizeof retired_reason))) {
        if (have_stdin_payload) free(stdin_payload.data);
        LocalFree(wargv);
        return 0;
    }
    if (!DOOR_PRIVATE_REQUIRED &&g_door_hook_mode && argc >= 2 && wcscmp(wargv[1], DOOR_PRECHECK_ENTRYPOINT_W) == 0) {
        g_precheck_armed = 1;
        hook_precheck_prepare();
    }

    /* THE ONE RESOLUTION both legs read this image's own name from (C0) --
     * see `resolve_own_basename`'s own comment. Called unconditionally,
     * before engine-root resolution: it is independent of which engine this
     * invocation targets, and both the cold leg (`fall_through`, via
     * `door_entrypoint_basename()`) and the warm request built in step 6
     * below need it available regardless of how far this function gets. */
    resolve_own_basename();

    /* ---- -2. THE INSTALL-CLASS GATE (door_core.h ::
     * door_basename_is_install_class) -- checked immediately after this
     * image's own basename resolves, before engine-root resolution and
     * before any transport dial. An install-class CLI never reaches
     * `door_maybe_spawn_server` or hook mode's logic; it falls straight to
     * the cold entrypoint, matching every other pre-resolution fall-through
     * in this file (`NULL` engine root -- this gate fires before
     * `resolve_engine_root` has run). Not excluded for hook mode: an
     * install-class CLI is never a hook guard, but if one were ever wired
     * as one, running it warm would still be wrong for the same reason.
     * `!g_own_basename_ok` takes the cold leg UNCONDITIONALLY too, the same
     * fail direction the stdin-reading gate below uses and for the same
     * reason: an unresolved image name means `door_entrypoint_basename()`
     * would hand the predicate the pre-C0 default instead of the name
     * actually invoked, which this door cannot prove is not install-class. */
    if (!g_own_basename_ok || door_basename_is_install_class_w(door_entrypoint_basename())) {
        return fall_through_and_free(argc, wargv, NULL);
    }

    /* ---- -1. THE PER-INVOCATION ESCAPE HATCH (COORDINATOR_WARM) -- checked
     * before engine-root resolution and before the pipe dial, matching the
     * Python client's own precedence (warm/client.py ::
     * _cli_is_warm_enabled). Hook mode is excluded: that caller's
     * fall-through is a deny envelope, not a cold spawn, so the escape hatch
     * must not fire there (see every other `!g_door_hook_mode` gate in this
     * function for the same reasoning). `NULL` is passed for the engine
     * root, matching every other pre-resolution fall-through in this file --
     * this gate fires before `resolve_engine_root` has run, so there is no
     * resolved root yet to hand it. */
    if (!DOOR_PRIVATE_REQUIRED && !g_door_hook_mode && door_env_warm_is_falsy()) {
        return fall_through_and_free(argc, wargv, NULL);
    }

    /* ---- 0. engine root -- resolved at runtime, never baked. See
     * `resolve_engine_root`'s own docstring for the sidecar/env-var
     * contract. On failure here `engine_root_w` stays NULL, which
     * `fall_through`/`fall_through_and_free` re-climb the ladder and
     * refuse if it still resolves nothing -- so this is
     * exactly as safe to fall through as every other doubt, and NEVER
     * degrades to the unconditional-`-m` shape this file used to have.
     *
     * `engine_root_w` is kept ALIVE for the rest of this function (not
     * freed early once the pipe-derivation steps are done with it) --
     * every fall-through exit point, including the `do_fallback` tail far
     * below, needs it to build the correct script path. */
    wchar_t *engine_root_w = NULL;
    char *engine_root_u8 = NULL;
    size_t engine_root_u8_len = 0;
#if DOOR_PRIVATE_REQUIRED
    engine_root_w = utf8_to_wide(g_private.engine_root);
    engine_root_u8_len = strlen(g_private.engine_root);
    engine_root_u8 = (char *)malloc(engine_root_u8_len + 1);
    if (!engine_root_w || !engine_root_u8) return private_not_delivered("required root allocation failed");
    memcpy(engine_root_u8, g_private.engine_root, engine_root_u8_len + 1);
#else
    door_enter_leg("root-resolve");
    if (!resolve_engine_root(&engine_root_w, &engine_root_u8, &engine_root_u8_len)) {
        return fall_through_and_free(argc, wargv, NULL);
    }
#endif

    /* ---- 0a. THE STDIN-BOUND PARAMS ROUTE IS DECIDED HERE, PRE-DELIVERY
     * (door_core.h :: door_argv_declares_params_stdin). Placed after the
     * engine root resolves so the cold leg it takes is the SAME validated
     * root every other fall-through in this function uses -- not the
     * build-time default `fall_through(.., NULL)` would fall back to.
     * Hook mode is excluded: that caller's stdin is already drained above,
     * and its disposition on every fall-through is a deny envelope, not a
     * cold spawn. */
    if (!g_door_hook_mode && door_argv_declares_params_stdin_w(argc, wargv)) {
        free(engine_root_u8);
        return fall_through_and_free(argc, wargv, engine_root_w);
    }

    /* A relayed name is the exception to the gate below: its stdin is drained
     * here, after every gate that leaves it untouched for Python, and sent warm
     * in `params.stdin`. A drain error prints nothing. */
    int relays_stdin = 0;
    if (!DOOR_PRIVATE_REQUIRED && !g_door_hook_mode && g_own_basename_ok) {
        char *basename_u8 = wide_to_utf8(door_entrypoint_basename(), NULL);
        relays_stdin = door_basename_relays_stdin(basename_u8);
        free(basename_u8);
    }
    if (relays_stdin) {
        door_enter_leg("stdin");
        if (!buf_init(&stdin_payload, 4096) ||
            door_drain_stdin_bounded(door_stdin_read_chunk, NULL, &stdin_payload,
                                     DOOR_STDIN_MAX_BYTES) != DOOR_STDIN_READ_OK) {
            door_log_fail_open("stdin could not be read for the relay");
            return 0;
        }
        have_stdin_payload = 1;
        g_relay_mode = 1;
        g_relay_payload = stdin_payload.data;
        g_relay_payload_len = stdin_payload.len;
    }

    /* ---- 0a (cont). THE DECLARED-BASENAME STDIN GATE -- C2's shared
     * table (`door_basename_declares_stdin_read`), reached via the wide
     * wrapper immediately above. Same placement reasons as the argv gate
     * just above (validated engine root, hook mode excluded -- its stdin
     * is already drained and its fall-through is a deny envelope, not a
     * cold spawn), plus one more: `!g_own_basename_ok` takes the cold leg
     * UNCONDITIONALLY, the opposite of the argv gate's own-basename-blind
     * degrade. An unresolved image name means `door_entrypoint_basename()`
     * would hand the predicate `DOOR_DEFAULT_ENTRYPOINT_W`, the pre-C0
     * literal, instead of the name actually invoked -- this door cannot
     * prove that invocation safe to serve warm, and one slow cold spawn
     * beats a guaranteed crash. */
    if (!g_door_hook_mode && !relays_stdin &&
        (!g_own_basename_ok ||
         door_basename_declares_stdin_read_w(door_entrypoint_basename(), argc, wargv))) {
        g_fall_reason = L"stdin-reading entrypoint (or unresolved image name) with no stdin relay";
        free(engine_root_u8);
        return fall_through_and_free(argc, wargv, engine_root_w);
    }

    
    wchar_t *sid_w = owner_sid_w();
    if (!sid_w) {
        free(engine_root_u8);
        return fall_through_and_free(argc, wargv, engine_root_w);
    }

    
    char engine_token[17], clone_hash[17];
    wchar_t pipe_name[512];
    int addressed = door_engine_address_w(engine_root_w, engine_root_u8, engine_root_u8_len,
                                          sid_w, engine_token, clone_hash, pipe_name);
#if DOOR_PRIVATE_REQUIRED
    if (addressed && strcmp(engine_token, g_private.engine_token)) {
        return private_not_delivered("required engine token changed");
    }
#endif
    free(engine_root_u8);
    engine_root_u8 = NULL;
    free(sid_w);
    if (!addressed) { return fall_through_and_free(argc, wargv, engine_root_w); }

    /* ---- 5. connect -- no retry, no wait: busy or absent both mean
     * "fall through", per the safety property.
     *
     * `FILE_FLAG_OVERLAPPED` is what makes both deadlines below possible
     * (see the BOUNDED PIPE I/O block's mechanism note): a synchronous
     * handle has no way to abandon a `ReadFile` that never returns. It
     * changes nothing about the protocol or the framing -- only who is
     * allowed to stop waiting. ---- */
    door_enter_leg("connect");
    HANDLE pipe = CreateFileW(pipe_name, GENERIC_READ | GENERIC_WRITE, 0, NULL,
                               OPEN_EXISTING, FILE_FLAG_OVERLAPPED, NULL);
    DWORD pipe_err = (pipe == INVALID_HANDLE_VALUE) ? GetLastError() : 0;
    if (!DOOR_PRIVATE_REQUIRED && pipe_err == ERROR_FILE_NOT_FOUND && door_drain_publish_hold(clone_hash)) {
        pipe = CreateFileW(pipe_name, GENERIC_READ | GENERIC_WRITE, 0, NULL,
                           OPEN_EXISTING, FILE_FLAG_OVERLAPPED, NULL);
        pipe_err = (pipe == INVALID_HANDLE_VALUE) ? GetLastError() : 0;
    }
    if (pipe == INVALID_HANDLE_VALUE) {
#if DOOR_PRIVATE_REQUIRED
        return private_not_delivered("required warm server absent or busy; no bootstrap");
#endif
        /* RESPAWN ON MISS -- the no-server branch only. ERROR_FILE_NOT_FOUND
         * is the exact Windows counterpart of `warm/client.py`'s
         * FileNotFoundError spawn trigger (module docstring's "THE ANTI-
         * STORM TABLE": "THE ONLY SPAWN TRIGGER, then cold"). ERROR_PIPE_BUSY
         * (server up, contended) and every other CreateFileW failure never
         * reach this branch -- spawning on those is the storm the table
         * forbids. Runs in BOTH hook and normal mode, before the loud pass /
         * cold fall-through below, and never changes this call's own
         * verdict or exit code -- see `door_maybe_spawn_server`'s own
         * docstring for the full contract. */
        if (pipe_err == ERROR_FILE_NOT_FOUND) {
            door_maybe_spawn_server(engine_root_w, clone_hash);
            SetLastError(ERROR_SUCCESS);
            if (!g_door_hook_mode &&
                GetEnvironmentVariableW(DOOR_COLD_BOOT_WAIT_ENV_W, NULL, 0) == 0 &&
                GetLastError() == ERROR_ENVVAR_NOT_FOUND) {
                (void)SetEnvironmentVariableW(DOOR_COLD_BOOT_WAIT_ENV_W,
                                              DOOR_COLD_BOOT_WAIT_SECS_W);
            }
        } else if (g_door_hook_mode && pipe_err != ERROR_PIPE_BUSY) {
            /* Engine present but not answering; a busy pipe never restarts. */
            door_restart_engine_async(engine_root_w);
        }
        return fall_through_and_free(argc, wargv, engine_root_w);
    }

    
#if DOOR_PRIVATE_REQUIRED
    /* Kernel server identity is checked before any request byte can be written. */
    if (!private_server(pipe)) { CloseHandle(pipe); return private_not_delivered("required server PID or raw birth mismatch"); }
#endif
    door_enter_leg("deliver");
    HANDLE pipe_event = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (pipe_event == NULL) {
        CloseHandle(pipe);
        return fall_through_and_free(argc, wargv, engine_root_w);
    }

    
    buf_t req;
    if (!buf_init(&req, 4096)) {
        CloseHandle(pipe_event);
        CloseHandle(pipe);
        return fall_through_and_free(argc, wargv, engine_root_w);
    }
    int req_ok = 1;
    req_ok &= buf_append_cstr(&req,
        "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"invoke.from_argv\",\"params\":{\"argv\":[");
    for (int i = 1; i < argc && req_ok; i++) {
        if (i > 1) req_ok &= buf_append_cstr(&req, ",");
        int arg_len;
        char *arg_u8 = wide_to_utf8(wargv[i], &arg_len);
        if (!arg_u8) { req_ok = 0; break; }
        req_ok &= buf_append_cstr(&req, "\"");
        req_ok &= buf_append_json_escaped(&req, arg_u8, (size_t)arg_len);
        req_ok &= buf_append_cstr(&req, "\"");
        free(arg_u8);
    }
    req_ok &= buf_append_cstr(&req, "],\"cwd\":\"");
    if (req_ok) {
        wchar_t cwd_w[MAX_PATH * 2];
        DWORD cwd_len = GetCurrentDirectoryW(MAX_PATH * 2, cwd_w);
        if (cwd_len == 0 || cwd_len >= MAX_PATH * 2) {
            req_ok = 0;
        } else {
            int cwd_u8_len;
            char *cwd_u8 = wide_to_utf8(cwd_w, &cwd_u8_len);
            if (!cwd_u8) { req_ok = 0; }
            else {
                req_ok &= buf_append_json_escaped(&req, cwd_u8, (size_t)cwd_u8_len);
                free(cwd_u8);
            }
        }
    }
    req_ok &= buf_append_cstr(&req, "\"");

    /* THE DRAINED STDIN PAYLOAD, hook mode or relay mode. Inside `params`, sibling of
     * `argv`/`cwd` above -- an OP ARGUMENT, exactly like `entrypoint`
     * below and UNLIKE the envelope-level `_caller`/`_env` fields further
     * down: the payload is what the served op reads to do its job, never
     * transport metadata the server pops before dispatch. */
    if (req_ok && have_stdin_payload) {
        req_ok &= buf_append_cstr(&req, ",\"stdin\":\"");
        if (req_ok) {
            req_ok &= buf_append_json_escaped(
                &req, stdin_payload.data, stdin_payload.len);
        }
        req_ok &= buf_append_cstr(&req, "\"");
    }
    /* `stdin_payload.data` is NOT freed here: `hook_fall_through` still
     * needs it if the delivery below fails, and the process exit that follows
     * every return reclaims it (at most `DOOR_STDIN_MAX_BYTES`). */

    /* ADDITIVE, NOT ALWAYS PRESENT (C0). Omitted entirely when this image's
     * own resolved name is the default `coordinator-invoke` -- the server
     * treats absence as today's `_dispatch_argv` behaviour unchanged, so a
     * door installed under its current single name produces a request the
     * current server handles identically (BACKWARD COMPATIBILITY IS AN AC).
     * Present, carrying the SAME `door_entrypoint_basename()` resolution
     * `fall_through` reads for its own leg, for any other resolved name.
     *
     * INSIDE `params`, AND THE ORDER HERE IS WHY. This block appended AFTER
     * the `}` that closes `params` until 2026-08-27, putting `entrypoint` at
     * the ENVELOPE top level, a sibling of `method` and `_engine_token`.
     * `ops/invoke_from_argv.py :: _invoke_from_argv` reads
     * `params["entrypoint"]`, so it saw nothing, dispatched
     * `coordinator-invoke`'s own `main(argv)`, and returned exit 0 carrying
     * that CLI's output -- a renamed image silently running a different
     * CLI's argument grammar, the exact substitution AC18 forbids. The COLD
     * leg was unaffected (it reads `door_entrypoint_basename()` directly,
     * never the wire), which is why the two legs disagreed and why only an
     * end-to-end warm invocation could catch it: every unit test on either
     * leg alone passed throughout. Keep this append BEFORE the `}` below.
     * Evidence: docs/research/2026-08-27-door-cutover-measurements.md. */
    if (req_ok) {
        const wchar_t *entrypoint_basename = door_entrypoint_basename();
        if (wcscmp(entrypoint_basename, DOOR_DEFAULT_ENTRYPOINT_W) != 0) {
            req_ok &= buf_append_cstr(&req, ",\"entrypoint\":\"");
            if (req_ok) {
                int entrypoint_u8_len;
                char *entrypoint_u8 = wide_to_utf8(entrypoint_basename, &entrypoint_u8_len);
                if (!entrypoint_u8) {
                    req_ok = 0;
                } else {
                    req_ok &= buf_append_json_escaped(&req, entrypoint_u8, (size_t)entrypoint_u8_len);
                    free(entrypoint_u8);
                }
            }
            req_ok &= buf_append_cstr(&req, "\"");
        }
    }

    
    req_ok &= buf_append_cstr(&req, "},\"_engine_token\":\"");
    req_ok &= buf_append_cstr(&req, engine_token);
    req_ok &= buf_append_cstr(&req, "\"");

    /* THE DECLARED ENV FORWARDING SET (C2, docs/plans/2026-09-01-the-warm-
     * door-forwards-a-declared-env-set.md). Replaces the two hand-written
     * blocks this file used to carry separately -- a `_settings_home`
     * single-name block and a `session_env_precedence` three-name,
     * first-non-empty-wins walk -- with ONE loop over `door_env_set.h`'s
     * generated `DOOR_ENV_SET` table
     * (`coordinator_core/warm/env_forwarding.py`'s `FORWARDING_SET` is the
     * SSOT that table is regenerated from; see that module's docstring for
     * why a single generated list ends the two-hand-kept-blocks drift this
     * row exists to close). Emits an envelope-level `_env` object -- sibling
     * of `_engine_token`/`_caller` below, NOT inside `params`: transport
     * metadata the server pops before dispatch (`_serve_line`), never an
     * argument any op reads, same placement rationale `_settings_home` used
     * to carry alone.
     *
     * UNLIKE the retired `session_env_precedence` walk, this is not
     * first-non-empty-wins over a fixed slot -- every declared name that
     * resolves gets its OWN key in `_env`, keyed by its own environment-
     * variable name verbatim (`COORDINATOR_SESSION_ID`, `CLAUDE_SESSION_ID`,
     * and `CLAUDE_CODE_SESSION_ID` can all be present at once; which one
     * wins, if any conflict, is the server-side seam's call, not this
     * door's).
     *
     * BYTE-IDENTICAL ON THE PLAIN PATH (HARD AC). A name absent or empty in
     * the caller's environment is OMITTED from `_env` entirely, never sent
     * as an empty string -- the server reads absence as "this caller has no
     * opinion", exactly as the two retired blocks already behaved. If NO
     * declared name resolves, `_env` itself is omitted rather than sent as
     * `{}`, so a caller with no override set anywhere produces the same
     * wire bytes as before this change.
     *
     * SIZING (HARD AC): the two-call length-probe-then-read pattern the two
     * retired blocks already used, kept and made generic rather than
     * replaced with a single-call read -- a value that will not fit its
     * probed buffer sends NOTHING for that name rather than a truncated
     * one; a truncated path is the worst possible value to stamp (the
     * `_settings_home` block's own prior rationale, unchanged here). */
    if (req_ok) {
        
        buf_t env_pairs;
        req_ok &= buf_init(&env_pairs, 256);

#define X(name) L"" #name,
        static const wchar_t *const kDoorEnvNames[] = { DOOR_ENV_SET(X) };
#undef X
        const size_t kDoorEnvCount = sizeof(kDoorEnvNames) / sizeof(kDoorEnvNames[0]);
        for (size_t i = 0; i < kDoorEnvCount && req_ok; i++) {
            DWORD val_len = GetEnvironmentVariableW(kDoorEnvNames[i], NULL, 0);
            if (val_len <= 1) {
                continue; 
            }
            wchar_t *val_w = (wchar_t *)malloc((size_t)val_len * sizeof(wchar_t));
            if (val_w == NULL) {
                req_ok = 0;
                break;
            }
            DWORD got = GetEnvironmentVariableW(kDoorEnvNames[i], val_w, val_len);
            if (got == 0 || got >= val_len || val_w[0] == L'\0') {
                
                free(val_w);
                continue;
            }
            req_ok &= env_pair_append_w(&env_pairs, kDoorEnvNames[i], val_w);
            free(val_w);
        }

        /* PREFIX RULE -- `DOOR_ENV_PREFIXES`, the per-session guard override
         * namespace (`env_forwarding.CALLER_PREFIXES`); the POSIX leg walks
         * `environ` for the same set. Walked off the environment block
         * because the names are not known in advance: a guard adds a key and
         * the door must carry it with no rebuild. Same omit-empty contract
         * as the declared names; no declared name matches a prefix (pinned
         * Python-side), so no name is sent twice. Windows env names are
         * case-insensitive, so the prefix match is too, and the name crosses
         * upper-cased -- the spelling every guard reads. */
#define X(prefix) L"" #prefix,
        static const wchar_t *const kDoorEnvPrefixes[] = { DOOR_ENV_PREFIXES(X) };
#undef X
        const size_t kDoorEnvPrefixCount =
            sizeof(kDoorEnvPrefixes) / sizeof(kDoorEnvPrefixes[0]);
        wchar_t *env_block = req_ok ? GetEnvironmentStringsW() : NULL;
        for (const wchar_t *entry = env_block; req_ok && entry && *entry;
             entry += wcslen(entry) + 1) {
            const wchar_t *eq = wcschr(entry + 1, L'=');
            if (eq == NULL || eq[1] == L'\0') continue;
            size_t name_len = (size_t)(eq - entry);
            for (size_t p = 0; p < kDoorEnvPrefixCount; p++) {
                size_t plen = wcslen(kDoorEnvPrefixes[p]);
                if (name_len <= plen || _wcsnicmp(entry, kDoorEnvPrefixes[p], plen) != 0) {
                    continue;
                }
                wchar_t *name_w = (wchar_t *)malloc((name_len + 1) * sizeof(wchar_t));
                if (name_w == NULL) {
                    req_ok = 0;
                    break;
                }
                for (size_t k = 0; k < name_len; k++) name_w[k] = towupper(entry[k]);
                name_w[name_len] = L'\0';
                req_ok &= env_pair_append_w(&env_pairs, name_w, eq + 1);
                free(name_w);
                break;
            }
        }
        if (env_block) FreeEnvironmentStringsW(env_block);

        if (req_ok && env_pairs.len > 0) {
            req_ok &= buf_append_cstr(&req, ",\"_env\":{");
            req_ok &= buf_append(&req, env_pairs.data, env_pairs.len);
            req_ok &= buf_append_cstr(&req, "}");
        }
        free(env_pairs.data);
    }

    /* `_caller.pid` (2026-08-30, docs/plans/2026-08-30-every-op-runs-in-
     * the-callers-environment.md § C1b). `pid` IS ALWAYS SENT --
     * `GetCurrentProcessId()` never fails, unlike an environment-sourced
     * value. `harness_registry.self_record()` keys off `CLAUDE_PID`;
     * without this field every self-classification a served op performs
     * attributes to whoever spawned the server, not to this calling
     * process (cohort sweep, `state/audits/2026-08-30-warm-identity-cohort-
     * sweep.md`). The session-id triple this object used to carry
     * (`session_env_precedence`, first-non-empty-wins) moved into `_env`
     * above (C2) -- `_caller` no longer resolves or reads any environment
     * variable itself, only the pid this process already knows. Envelope
     * level, sibling of `_engine_token`/`_env`: transport metadata the
     * server pops before dispatch (`_serve_line`), never an op param. */
    if (req_ok) {
        char pid_u8[32];
        int pid_len = snprintf(pid_u8, sizeof(pid_u8), "%lu",
                                (unsigned long)GetCurrentProcessId());
        if (pid_len <= 0 || (size_t)pid_len >= sizeof(pid_u8)) {
            req_ok = 0;
        }
        if (req_ok) {
            req_ok &= buf_append_cstr(&req, ",\"_caller\":{\"pid\":\"");
            req_ok &= buf_append_cstr(&req, pid_u8);
            req_ok &= buf_append_cstr(&req, "\"}");
        }
    }

    req_ok &= buf_append_cstr(&req, "}\n");

    /* `wargv` is NOT freed here: the post-delivery cold re-verdict
     * (`emit_post_delivery_failure` -> `hook_fall_through`) rebuilds the cold
     * command line from it; process exit reclaims it. */

    if (!req_ok) {
        
        CloseHandle(pipe_event);
        CloseHandle(pipe);
        free(req.data);
        goto do_fallback;
    }

    /* ---- 7. write the request -- THE DELIVERY LINE ----
     * `write_frame_bounded` returning 1 means every byte left this process
     * into the pipe's buffer. From that point on the server may already be
     * executing the request, and this door's OWN safety invariant (see
     * `emit_indeterminate`'s docstring, mirroring `warm.client`'s
     * `_try_warm_dispatch_inner`) applies: never fall through again,
     * except for the specific error codes `is_provably_undispatched`
     * recognises as proof the op never ran. A write failure, partial
     * write, or `DOOR_WRITE_DEADLINE_MS` expiry is the one exception --
     * see `write_frame_bounded`'s own docstring -- and stays pre-delivery,
     * falling through exactly like `!req_ok` above. The deadline does not
     * soften that line: the function reports full delivery by BYTE COUNT,
     * so a write that completed while the cancel was in flight is still
     * correctly counted as delivered. */
    InterlockedExchange(&g_wd_delivered, 1);
    int delivered = write_frame_bounded(pipe, pipe_event, req.data, req.len);
    free(req.data);
    if (!delivered) {
        InterlockedExchange(&g_wd_delivered, 0);
        CloseHandle(pipe_event);
        CloseHandle(pipe);
        goto do_fallback;
    }

    /* ---- 8. read one newline-terminated line back, under
     * `DOOR_READ_DEADLINE_MS` ----
     * Every failure from here on is POST-DELIVERY: `emit_indeterminate`,
     * never `goto do_fallback`. The deadline is one budget across the
     * WHOLE line, not per `ReadFile`, so a server dribbling one byte at a
     * time cannot walk the door past the ceiling a chunk at a time. */
    buf_t resp;
    if (!buf_init(&resp, 4096)) {
        CloseHandle(pipe_event); CloseHandle(pipe);
        return emit_post_delivery_failure("out of memory reading the response",
                                          argc, wargv, engine_root_w);
    }
    door_enter_leg("read");
    ULONGLONG read_started = GetTickCount64();
    DWORD read_total_ms = g_door_hook_mode ? (DWORD)door_hook_first_read_ms(g_hook_op)
                                           : (DWORD)door_read_deadline_ms_for_mode();
    int plan_consulted = 0;
    if (g_door_hook_mode) g_hook_read_total_ms = read_total_ms;
    for (;;) {
        DWORD budget = door_hook_clamp_to_total(remaining_ms(read_started, read_total_ms));
        char chunk[4096];
        DWORD got = 0;
        int state = 0;

        if (budget > 0) {
            OVERLAPPED ov;
            ZeroMemory(&ov, sizeof(ov));
            ov.hEvent = pipe_event;
            ResetEvent(pipe_event);
            BOOL ok = ReadFile(pipe, chunk, sizeof(chunk), NULL, &ov);
            DWORD err = GetLastError();
            state = await_overlapped(pipe, &ov, ok, err, budget, &got);
        }

        if (got > 0 && !buf_append(&resp, chunk, got)) {
            free(resp.data); CloseHandle(pipe_event); CloseHandle(pipe);
            return emit_post_delivery_failure("out of memory reading the response",
                                              argc, wargv, engine_root_w);
        }
        if (got > 0 && memchr(chunk, '\n', got) != NULL) break;

        if (state == 0 && g_door_hook_mode && !plan_consulted) {
            plan_consulted = 1;
            int more = door_hook_read_plan(g_hook_op, hook_pipe_open(pipe), hook_engine_alive(pipe));
            if (more > 0) {
                read_total_ms += (DWORD)more;
                g_hook_read_total_ms = read_total_ms;
                continue;
            }
        }

        if (state != 1 || got == 0) {
            free(resp.data); CloseHandle(pipe_event); CloseHandle(pipe);
            if (state == 1 || state == -1) {
                return emit_post_delivery_failure(
                    "connection closed or read failed after delivery",
                    argc, wargv, engine_root_w);
            }

            char detail[160];
            if (door_hook_total_left_ms() == 0 && remaining_ms(read_started, read_total_ms) > 0) {
                snprintf(detail, sizeof(detail),
                         "no response within the %ums submit budget -- the door stopped "
                         "waiting, the engine did not stop working",
                         (unsigned)DOOR_HOOK_SUBMIT_TOTAL_MS);
            } else {
                snprintf(detail, sizeof(detail),
                         "no response within %ums of delivery -- the door stopped "
                         "waiting, the engine did not stop working",
                         (unsigned)read_total_ms);
            }
            return emit_post_delivery_failure(detail, argc, wargv, engine_root_w);
        }

        if (resp.len > (16u << 20)) {
            free(resp.data); CloseHandle(pipe_event); CloseHandle(pipe);
            return emit_post_delivery_failure("response exceeded the sanity size ceiling",
                                              argc, wargv, engine_root_w);
        }
    }
    CloseHandle(pipe_event);
    CloseHandle(pipe);

    {
        size_t line_len = resp.len;
        char *nl = (char *)memchr(resp.data, '\n', resp.len);
        if (nl) line_len = (size_t)(nl - resp.data);

        result_fields_t rf;
        int have_error = 0;
        long error_code = 0;
        buf_t error_message = {0};
        int have_error_message = buf_init(&error_message, 128);
        int success = parse_response_envelope_msg(resp.data, line_len, &rf, &have_error, &error_code,
                                                  have_error_message ? &error_message : NULL);
        if (success || !have_error || !is_provably_undispatched(error_code)) {
            InterlockedExchange(&g_wd_reply_read, 1);
            door_enter_leg("stdout-write");
        }
        if (!success && have_error && door_relays_server_error(error_code) &&
            !(error_code == JSONRPC_POOL_NOT_STARTED &&
              door_invocation_is_replay_safe_w(door_entrypoint_basename(), argc, wargv)) &&
            !g_precheck_armed && !g_door_hook_mode && !g_relay_mode) {
            HANDLE hout = GetStdHandle(STD_OUTPUT_HANDLE);
            write_all(hout, resp.data, line_len);
            write_all(hout, "\n", 1);
            free(resp.data);
            free(rf.stdout_buf.data);
            free(rf.stderr_buf.data);
            free(error_message.data);
            free(engine_root_w);
            return 1;
        }
        free(resp.data);

        /* A failed render reaches here as a success envelope with no line. */
        if (success && g_relay_mode && rf.exit_code != 0 && rf.stdout_buf.len == 0) {
            free(rf.stdout_buf.data);
            free(rf.stderr_buf.data);
            free(error_message.data);
            g_fall_reason = L"warm render answered with no line";
            int rc = fall_through(argc, wargv, engine_root_w);
            free(engine_root_w);
            return rc;
        }

        /* A reply that failed and printed nothing, or says its guard did not run, is no verdict; exit 2 already blocks. */
        if (success && g_door_hook_mode && !g_relay_mode && g_hook_payload && rf.exit_code != 2 &&
            ((rf.exit_code != 0 && rf.stdout_buf.len == 0) ||
             door_reply_says_guard_did_not_run(rf.stdout_buf.data, rf.stdout_buf.len))) {
            char delete_reason[640];
            if (door_protected_delete_verdict(g_hook_payload, g_hook_payload_len, delete_reason, sizeof delete_reason)) {
                free(rf.stdout_buf.data);
                free(rf.stderr_buf.data);
                free(error_message.data);
                free(engine_root_w);
                return emit_hook_deny(delete_reason);
            }
        }
        /* A submission answered by a bare failing exit code has no verdict. */
        if (success && g_door_hook_mode && !rf.stdout_buf.len && rf.exit_code != 0 && rf.exit_code != 2 &&
            (hook_op_is_submit_ask() || hook_op_is_submit_bug_blitz())) {
            free(rf.stdout_buf.data);
            free(rf.stderr_buf.data);
            free(error_message.data);
            g_submit_deny_off = 1;
            int rc = emit_hook_post_delivery("engine answered with no verdict");
            free(engine_root_w);
            return rc;
        }

        if (success) {
            free(error_message.data);

            free(engine_root_w);
            HANDLE hout = GetStdHandle(STD_OUTPUT_HANDLE);
            HANDLE herr = GetStdHandle(STD_ERROR_HANDLE);
            if (rf.stdout_buf.len) write_all(hout, rf.stdout_buf.data, rf.stdout_buf.len);
            if (rf.stderr_buf.len) write_all(herr, rf.stderr_buf.data, rf.stderr_buf.len);
            free(rf.stdout_buf.data);
            free(rf.stderr_buf.data);
            return (int)rf.exit_code;
        }
        free(rf.stdout_buf.data);
        free(rf.stderr_buf.data);

        if (have_error && is_provably_undispatched(error_code)) {
            if (error_code == JSONRPC_ENGINE_TOKEN_SKEW) {
                char skew_detail[DOOR_SERVER_ERROR_DETAIL_CAP];
                int denied = g_fail_open_denied;
                door_format_token_skew_detail(skew_detail, sizeof skew_detail,
                                              error_message.data ? &error_message : NULL);
                g_fail_open_denied = 1;
                door_log_fail_open(skew_detail);
                g_fail_open_denied = denied;
            }
            free(error_message.data);
            g_fall_code = error_code;
            goto do_fallback;
        }
        {
            char server_detail[DOOR_SERVER_ERROR_DETAIL_CAP];
            if (have_error) {
                door_format_server_error_detail(server_detail, sizeof server_detail, error_code,
                                                error_message.data ? &error_message : NULL);
            }
            int rc = emit_post_delivery_failure(
                have_error
                    ? server_detail
                    : "response was not a well-formed success or recognised error envelope",
                argc, wargv, engine_root_w);
            free(error_message.data);
            free(engine_root_w);
            return rc;
        }
    }

do_fallback: {
        
        int fb_argc = 0;
        wchar_t **fb_argv = CommandLineToArgvW(GetCommandLineW(), &fb_argc);
        if (!fb_argv) { free(engine_root_w); return 1; }
        door_take_flags_w(&fb_argc, fb_argv, NULL, NULL);
        int rc = fall_through(fb_argc, fb_argv, engine_root_w);
        LocalFree(fb_argv);
        free(engine_root_w);
        return rc;
    }
}
